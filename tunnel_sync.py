#!/usr/bin/env python3
"""定时抓取 cpolar 全部隧道 -> 写文件 -> 批量上报到 tunnel-api Worker。

上报规则：
  * 所有在线隧道都上报，不再只筛含 jenkins 的那条；
  * KV key = 隧道名去首尾空白、空白折叠为下划线、转全大写（example_tunnel -> EXAMPLE_TUNNEL）；
  * KV value = 隧道域名，例如 https://tunnel.example.com；
  * 同名隧道若有 http / https 两个变体，主 key 选 https，并额外写
    <NAME>_HTTP / <NAME>_HTTPS，方便按协议精确转发；
  * 每次上报带 expiration_ttl = 同步间隔（KV 最小 60 秒，不足会按 60 上报并告警）。

单文件、独立运行，只依赖 requests 和 beautifulsoup4；不硬编码账号密码。

用法：
    export CPOLAR_USERNAME='your-username'
    export CPOLAR_PASSWORD='your-password'
    export UPDATE_API_BASE_URL='https://<your-worker>'
    export UPDATE_TUNNEL_TOKEN='<与 Worker secret 相同>'

    python tunnel_sync.py                 # 每 60 秒同步一次
    python tunnel_sync.py --once          # 只跑一轮（调试用）
    python tunnel_sync.py --interval 300  # 每 5 分钟同步一次，KV TTL 也是 300 秒

凭据仅从命令行参数或环境变量读取，命令行优先。
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# 配置区（按需编辑）
# ---------------------------------------------------------------------------

# cpolar 官网地址，登录 / 状态页都从它派生
CPOLAR_BASE_URL = "https://dashboard.cpolar.com"

# 上报接口地址：从环境变量 / .env 读取；也可用 --update-base-url 覆盖。
# 未配置时只抓取、跳过上报并在日志里告警。
UPDATE_API_BASE_URL = os.getenv("UPDATE_API_BASE_URL", "").strip()
UPDATE_TUNNELS_PATH = "/update-tunnels"

# 每轮抓取到的全部隧道写入此文件（默认放在脚本同目录）
OUTPUT_FILE = Path(__file__).resolve().parent / "tunnels.json"

DEFAULT_INTERVAL = 60  # 同步间隔（秒）

# Cloudflare KV 的 expirationTtl 下限
KV_MIN_TTL = 60

# ---------------------------------------------------------------------------

logger = logging.getLogger("tunnel-sync")

# cpolar 状态页上的隧道可能是 tcp://、http://、https:// 等任意 scheme，
# 不能只认 tcp://（实际页面常见的是 HTTP/HTTPS 隧道）。
TUNNEL_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://\S+$")

# 同名多变体时选主 key 的协议优先级：https > http > tcp > 其他
SCHEME_PRIORITY = {"https": 0, "http": 1, "tcp": 2}


class SyncError(Exception):
    """本脚本的可预期错误。"""


# ---------------------------------------------------------------------------
# 隧道名规范化（必须与 Worker 的 normalizeTunnelName 保持一致）
# ---------------------------------------------------------------------------


def normalize_tunnel_name(raw: str) -> str:
    """去首尾空白、把中间空白折叠为下划线、转全大写。"""
    return re.sub(r"\s+", "_", raw.strip()).upper()


def effective_ttl(interval: int, ttl_override: Optional[int]) -> int:
    """上报给 Worker 的 KV 过期时间；KV 不接受小于 60 秒的值。"""
    ttl = interval if ttl_override is None else ttl_override
    if ttl < KV_MIN_TTL:
        logger.warning(
            "INTERVAL/TTL=%ss 小于 Cloudflare KV 下限 %ss，按 %ss 上报",
            ttl,
            KV_MIN_TTL,
            KV_MIN_TTL,
        )
        return KV_MIN_TTL
    return ttl


# ---------------------------------------------------------------------------
# 登录：与 auth.py 中 CpolarAuth 的逻辑一致
# ---------------------------------------------------------------------------


def new_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36"
            )
        }
    )
    return session


def get_csrf_token(session: requests.Session, login_url: str) -> str:
    """从登录页抓取 csrf_token（兼容 input 与 meta 两种形式）。"""
    try:
        response = session.get(login_url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SyncError(f"无法打开登录页 {login_url}: {exc}") from exc

    soup = BeautifulSoup(response.text, "html.parser")
    csrf_input = soup.find("input", {"name": "csrf_token"})
    if csrf_input:
        token = csrf_input.get("value", "")
        if token:
            return token

    meta_csrf = soup.find("meta", {"name": "csrf-token"})
    if meta_csrf:
        token = meta_csrf.get("content", "")
        if token:
            return token

    raise SyncError("登录页未找到 csrf_token")


def login(
    session: requests.Session, base_url: str, username: str, password: str
) -> None:
    """提交登录表单并验证成功（成功 = 被重定向离开 /login）。"""
    login_url = f"{base_url.rstrip('/')}/login"
    csrf_token = get_csrf_token(session, login_url)

    login_data = {
        "login": username,  # cpolar 使用的字段名
        "password": password,
        "csrf_token": csrf_token,
    }

    try:
        response = session.post(
            login_url,
            data=login_data,
            timeout=10,
            allow_redirects=False,  # 手动处理重定向，与 auth.py 一致
        )
        if response.status_code in (302, 303):
            redirect_url = response.headers.get("Location", "")
            response = session.get(
                redirect_url
                if redirect_url.startswith("http")
                else f"{base_url.rstrip('/')}{redirect_url}",
                timeout=10,
            )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SyncError(f"登录请求失败: {exc}") from exc

    if "/login" in response.url:
        raise SyncError("登录失败：提交后仍停留在 /login（用户名或密码可能不对）")

    logger.info("已登录 cpolar: %s", username)


def is_logged_in(session: requests.Session, status_url: str) -> bool:
    """用状态页检查会话是否仍然有效，失效则自动重新登录。"""
    try:
        response = session.get(status_url, timeout=10, allow_redirects=True)
        return "/login" not in response.url and response.status_code == 200
    except requests.RequestException as exc:
        logger.debug("会话检查失败: %s", exc)
        return False


# ---------------------------------------------------------------------------
# 隧道抓取
# ---------------------------------------------------------------------------


def save_debug_html(html: str, path: Path) -> None:
    """把状态页原文存下来，便于页面结构变化时排查。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")
        logger.info("状态页原文已保存到 %s", path)
    except OSError as exc:
        logger.warning("无法保存调试页面 %s: %s", path, exc)


def fetch_tunnels(
    session: requests.Session, base_url: str, dump_html: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """抓取状态页上的全部隧道（tcp/http/https 等），附带规范化 key 和协议。"""
    status_url = f"{base_url.rstrip('/')}/status"
    try:
        response = session.get(status_url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SyncError(f"获取隧道状态页失败: {exc}") from exc

    if "/login" in response.url:
        raise SyncError("会话已过期：状态页跳转到了 /login")

    if dump_html is not None:
        save_debug_html(response.text, dump_html)

    soup = BeautifulSoup(response.text, "html.parser")
    tunnels: List[Dict[str, Any]] = []
    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if len(cells) < 2 or cells[0].name != "td":
                continue  # 表头行
            name = cells[0].get_text(strip=True)
            url = cells[1].get_text(strip=True)
            if not name or not TUNNEL_URL_RE.match(url):
                continue  # 不是隧道 URL
            local_addr = cells[3].get_text(strip=True) if len(cells) >= 5 else ""
            tunnels.append(
                {
                    "name": name,
                    "key": normalize_tunnel_name(name),
                    "scheme": urlparse(url).scheme.lower(),
                    "url": url,
                    "local_address": local_addr,
                }
            )

    if not tunnels:
        # 页面结构变化或没有在线隧道时，留下原文供排查
        debug_file = dump_html or (
            Path.home()
            / ".cpolar_connect"
            / "logs"
            / f"tunnel_sync_status_{datetime.now():%Y%m%d-%H%M%S}.html"
        )
        save_debug_html(response.text, debug_file)
        raise SyncError(
            f"状态页上解析到 0 条隧道（原文已存到 {debug_file}）；"
            "请检查页面是否在线隧道，或表格结构是否变化"
        )
    return tunnels


def write_tunnels(tunnels: List[Dict[str, Any]], output_file: Path) -> None:
    """把全部隧道原子写入 JSON 文件（避免读者看到半截内容）。"""
    output_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "count": len(tunnels),
        "tunnels": tunnels,
    }
    temp_file = output_file.with_name(output_file.name + ".tmp")
    with open(temp_file, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temp_file.replace(output_file)
    logger.info("已写入 %d 条隧道到 %s", len(tunnels), output_file)


# ---------------------------------------------------------------------------
# 构造 KV 上报条目
# ---------------------------------------------------------------------------


def build_kv_entries(
    tunnels: List[Dict[str, Any]],
) -> List[Dict[str, str]]:
    """把所有隧道转换成 {tunnel_name, tunnel_url} 列表。

    同名隧道（cpolar 会把 http / https 各列一行）合并成一个主 key：
      - 主 key 选 https > http > tcp；
      - http/https 两个变体都存在时，额外写 <KEY>_HTTP / <KEY>_HTTPS。
    """
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for tunnel in tunnels:
        groups[tunnel["key"]].append(tunnel)

    entries: List[Dict[str, str]] = []
    for key, items in sorted(groups.items()):
        # 完全相同的 URL 可能是页面重复行，先按 URL 去重（也避免 KV 429）
        by_url: Dict[str, Dict[str, Any]] = {}
        for item in items:
            by_url.setdefault(item["url"], item)
        variants = list(by_url.values())

        if len(variants) == 1:
            entries.append({"tunnel_name": key, "tunnel_url": variants[0]["url"]})
            continue

        # 同名多地址：每个协议保留一个（URL 字典序最小者），主 key 按协议优先级选
        by_scheme: Dict[str, str] = {}
        for item in sorted(variants, key=lambda x: x["url"]):
            scheme = item["scheme"]
            if scheme in by_scheme:
                logger.warning(
                    "隧道 %s 的 %s 协议有多个地址，选用 %s（忽略 %s）",
                    key,
                    scheme,
                    by_scheme[scheme],
                    item["url"],
                )
            else:
                by_scheme[scheme] = item["url"]

        primary_scheme, primary_url = sorted(
            by_scheme.items(),
            key=lambda pair: (SCHEME_PRIORITY.get(pair[0], 99), pair[1]),
        )[0]
        entries.append({"tunnel_name": key, "tunnel_url": primary_url})

        extras: List[str] = []
        for scheme, url in by_scheme.items():
            if scheme in ("http", "https") and url != primary_url:
                variant_key = f"{key}_{scheme.upper()}"
                entries.append({"tunnel_name": variant_key, "tunnel_url": url})
                extras.append(f"{variant_key}={url}")

        logger.info(
            "隧道 %s 有 %d 个协议变体，主 key 用 %s(%s)%s",
            key,
            len(variants),
            primary_url,
            primary_scheme,
            f"，额外写入 {', '.join(extras)}" if extras else "",
        )

    return entries


# ---------------------------------------------------------------------------
# 上报全部隧道
# ---------------------------------------------------------------------------


def update_tunnels(
    session: requests.Session,
    update_base_url: str,
    entries: List[Dict[str, str]],
    ttl: int,
) -> None:
    """POST /update-tunnels；base_url 为空时只告警、跳过，方便先跑通抓取。"""
    if not update_base_url.strip():
        logger.warning(
            "UPDATE_API_BASE_URL 未配置，跳过上报（%d 条隧道待上报）", len(entries)
        )
        return

    endpoint = f"{update_base_url.rstrip('/')}{UPDATE_TUNNELS_PATH}"
    data = {"tunnels": entries, "expiration_ttl": ttl}
    headers = {"Content-Type": "application/json"}
    # Worker 配置 UPDATE_TUNNEL_TOKEN secret 后必须带 Bearer；未配置时留空即可。
    token = os.getenv("UPDATE_TUNNEL_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        # Worker 使用 chanfana 的 contentJson，要求 application/json；
        # 用 data= 会发成 x-www-form-urlencoded，必然被校验成 400。
        response = session.post(endpoint, json=data, headers=headers, timeout=15)
        response.raise_for_status()
    except requests.RequestException as exc:
        detail = ""
        upstream = getattr(exc, "response", None)
        if upstream is not None:
            detail = f"（HTTP {upstream.status_code}: {upstream.text[:300]}）"
        raise SyncError(f"上报 {endpoint} 失败: {exc}{detail}") from exc

    result = response.json()
    logger.info(
        "上报成功：%d 条隧道 -> %d 个 KV key，TTL=%ss",
        len(entries),
        result.get("count", len(entries)),
        ttl,
    )


# ---------------------------------------------------------------------------
# 凭据 / 主循环
# ---------------------------------------------------------------------------


def resolve_credentials(cli_username: Optional[str], cli_password: Optional[str]):
    """只从命令行参数或环境变量读取凭据，命令行优先。"""
    username = cli_username or os.getenv("CPOLAR_USERNAME")
    password = cli_password or os.getenv("CPOLAR_PASSWORD")

    if not (username and password):
        raise SyncError(
            "缺少 cpolar 凭据：请设置 CPOLAR_USERNAME / CPOLAR_PASSWORD "
            "环境变量，或用 --username / --password 传入"
        )
    return username, password


def run_once(
    session: requests.Session,
    base_url: str,
    username: str,
    password: str,
    output_file: Path,
    update_base_url: str,
    ttl: int,
    dump_html: Optional[Path] = None,
) -> None:
    """执行一轮：登录(如需要) -> 抓全部隧道 -> 写文件 -> 批量上报。"""
    status_url = f"{base_url.rstrip('/')}/status"
    if not is_logged_in(session, status_url):
        login(session, base_url, username, password)

    tunnels = fetch_tunnels(session, base_url, dump_html)
    write_tunnels(tunnels, output_file)

    entries = build_kv_entries(tunnels)
    logger.info(
        "准备上报 %d 条：%s",
        len(entries),
        ", ".join(f"{e['tunnel_name']}={e['tunnel_url']}" for e in entries),
    )
    update_tunnels(session, update_base_url, entries, ttl)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        help=f"同步间隔秒数（默认 {DEFAULT_INTERVAL}），也是 KV 过期时间",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=None,
        help=f"覆盖 KV 过期时间秒数（默认等于 --interval，最小 {KV_MIN_TTL}）",
    )
    parser.add_argument(
        "--once", action="store_true", help="只执行一次，不进入定时循环"
    )
    parser.add_argument("--output", type=Path, default=OUTPUT_FILE, help="隧道输出文件")
    parser.add_argument("--username", help="cpolar 用户名（默认读环境变量 CPOLAR_USERNAME）")
    parser.add_argument("--password", help="cpolar 密码（默认读环境变量 CPOLAR_PASSWORD）")
    parser.add_argument(
        "--cpolar-base-url", default=CPOLAR_BASE_URL, help="cpolar 官网地址"
    )
    parser.add_argument(
        "--update-base-url",
        default=UPDATE_API_BASE_URL,
        help="POST /update-tunnels 接口的 base_url（默认取脚本里的配置）",
    )
    parser.add_argument(
        "--dump-html",
        type=Path,
        help="把状态页原文保存到指定文件（排查解析问题用）",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
    if args.ttl is not None and args.ttl <= 0:
        parser.error("--ttl 必须大于 0")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    args = parse_args(argv)

    try:
        username, password = resolve_credentials(args.username, args.password)
    except SyncError as exc:
        logger.error("%s", exc)
        return 1

    ttl = effective_ttl(args.interval, args.ttl)
    session = new_session()
    logger.info(
        "开始同步：间隔 %ss，KV TTL %ss，输出 %s，上报接口 %s",
        args.interval,
        ttl,
        args.output,
        args.update_base_url or "(未配置，仅抓取)",
    )

    while True:
        succeeded = False
        try:
            run_once(
                session,
                args.cpolar_base_url,
                username,
                password,
                args.output,
                args.update_base_url,
                ttl,
                args.dump_html,
            )
            succeeded = True
        except KeyboardInterrupt:
            logger.info("已手动停止")
            return 0
        except SyncError as exc:
            logger.error("本轮失败: %s", exc)
        except Exception as exc:  # 定时脚本不能因单轮异常退出
            logger.exception("本轮出现未预期错误: %s", exc)

        if args.once:
            return 0 if succeeded else 1
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            logger.info("已手动停止")
            return 0


if __name__ == "__main__":
    sys.exit(main())
