#!/usr/bin/env python3
"""定时抓取 cpolar 隧道列表 -> 写入文件 -> 上报 Jenkins 隧道 URL。

单文件、独立运行，只依赖 requests 和 beautifulsoup4；不再硬编码账号密码。

用法：
    # 凭据仅从命令行参数或环境变量读取（命令行优先）
    export CPOLAR_USERNAME='your-username'
    export CPOLAR_PASSWORD='your-password'
    export UPDATE_TUNNEL_TOKEN='<与 Worker secret 相同>'
    # 或用 --username / --password 传入；未配置凭据会直接报错退出

    python jenkins_tunnel_sync.py                 # 每 60 秒同步一次
    python jenkins_tunnel_sync.py --once          # 只跑一轮（调试用）
    python jenkins_tunnel_sync.py --interval 300  # 每 5 分钟同步一次

需要修改的其他配置集中在下面「配置区」。
"""

import argparse
import json
import logging
import os
import re
import sys
import time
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

# 上报接口地址；也可用 --update-base-url 在运行时覆盖
UPDATE_API_BASE_URL = "https://cf-worker-tunnel.lawwaikit.workers.dev"
UPDATE_TUNNEL_PATH = "/update-tunnel"

# POST 参数：tunnel_name 固定，tunnel_url 取隧道名含 jenkins 的那条隧道的 URL
TUNNEL_NAME_PARAM = "JENKINS_TUNNEL"
TUNNEL_KEYWORD = "jenkins"  # 隧道名包含该关键字（忽略大小写），必须唯一

# 每轮抓取到的全部隧道写入此文件（默认放在脚本同目录）
OUTPUT_FILE = Path(__file__).resolve().parent / "tunnels.json"

DEFAULT_INTERVAL = 60  # 同步间隔（秒）

# ---------------------------------------------------------------------------

logger = logging.getLogger("jenkins-tunnel-sync")

# cpolar 状态页上的隧道可能是 tcp://、http://、https:// 等任意 scheme，
# 不能只认 tcp://（实际页面常见的是 HTTP/HTTPS 隧道）。
TUNNEL_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://\S+$")

# 同一条隧道会同时列出 http / https（甚至 tcp）两个变体，按此优先级选一个
SCHEME_PRIORITY = {"https": 0, "http": 1, "tcp": 2}


class SyncError(Exception):
    """本脚本的可预期错误。"""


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
# 隧道抓取：与 tunnel.py 中 _parse_tcp_tunnels 的逻辑一致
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
    """抓取状态页上的全部隧道（tcp/http/https 等）。"""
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
            url = cells[1].get_text(strip=True)
            if not TUNNEL_URL_RE.match(url):
                continue  # 不是隧道 URL
            local_addr = cells[3].get_text(strip=True) if len(cells) >= 5 else ""
            tunnels.append(
                {
                    "name": cells[0].get_text(strip=True),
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
            / f"jenkins_sync_status_{datetime.now():%Y%m%d-%H%M%S}.html"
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


def _tunnel_host(url: str) -> str:
    """同一条隧道的 http/https 变体主机名相同，用它来去重。"""
    return (urlparse(url).hostname or url).lower()


def find_jenkins_tunnel(tunnels: List[Dict[str, Any]]) -> Dict[str, Any]:
    """找出隧道名包含 jenkins 的隧道。

    cpolar 会把同一条隧道的 http / https 变体各列一行、名字相同；
    按主机名归并后必须是唯一一条隧道，否则报错。
    """
    matches = [
        tunnel
        for tunnel in tunnels
        if TUNNEL_KEYWORD.lower() in tunnel["name"].lower()
    ]
    if not matches:
        raise SyncError(
            f"没有找到名称包含 {TUNNEL_KEYWORD!r} 的隧道；"
            f"当前隧道: {[t['name'] for t in tunnels]}"
        )

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for tunnel in matches:
        groups.setdefault(_tunnel_host(tunnel["url"]), []).append(tunnel)
    if len(groups) > 1:
        raise SyncError(
            f"找到 {len(matches)} 条名称包含 {TUNNEL_KEYWORD!r} 的隧道，"
            f"且分属不同地址，不唯一: {[t['url'] for t in matches]}"
        )

    variants = next(iter(groups.values()))
    # 同一地址的多个协议变体：优先 https，其次 http，最后 tcp
    chosen = sorted(
        variants,
        key=lambda t: (
            SCHEME_PRIORITY.get(urlparse(t["url"]).scheme.lower(), 99),
            t["url"],
        ),
    )[0]
    if len(variants) > 1:
        logger.info(
            "Jenkins 隧道有多个协议变体，选用 %s（其余: %s）",
            chosen["url"],
            [t["url"] for t in variants if t is not chosen],
        )
    return chosen


# ---------------------------------------------------------------------------
# 上报 Jenkins 隧道地址
# ---------------------------------------------------------------------------


def update_tunnel(
    session: requests.Session, update_base_url: str, tunnel_url: str
) -> None:
    """POST /update-tunnel。base_url 为空时只告警、跳过，方便先跑通抓取。"""
    if not update_base_url.strip():
        logger.warning(
            "UPDATE_API_BASE_URL 未配置，跳过上报（待填）: "
            "tunnel_name=%s tunnel_url=%s",
            TUNNEL_NAME_PARAM,
            tunnel_url,
        )
        return

    endpoint = f"{update_base_url.rstrip('/')}{UPDATE_TUNNEL_PATH}"
    data = {
        "tunnel_name": TUNNEL_NAME_PARAM,
        "tunnel_url": tunnel_url,
    }
    headers = {"Content-Type": "application/json"}
    # Worker 配置 UPDATE_TUNNEL_TOKEN secret 后必须带 Bearer；未配置时留空即可。
    token = os.getenv("UPDATE_TUNNEL_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        # Worker 使用 chanfana 的 contentJson，要求 application/json；
        # 用 data= 会发成 x-www-form-urlencoded，必然被校验成 400。
        response = session.post(endpoint, json=data, headers=headers, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise SyncError(f"上报 {endpoint} 失败: {exc}") from exc
    logger.info("上报成功: %s -> %s", TUNNEL_NAME_PARAM, tunnel_url)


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
    dump_html: Optional[Path] = None,
) -> None:
    """执行一轮：登录(如需要) -> 抓隧道 -> 写文件 -> 找 Jenkins -> 上报。"""
    status_url = f"{base_url.rstrip('/')}/status"
    if not is_logged_in(session, status_url):
        login(session, base_url, username, password)

    tunnels = fetch_tunnels(session, base_url, dump_html)
    write_tunnels(tunnels, output_file)

    jenkins_tunnel = find_jenkins_tunnel(tunnels)
    logger.info(
        "找到 Jenkins 隧道: name=%s url=%s",
        jenkins_tunnel["name"],
        jenkins_tunnel["url"],
    )
    update_tunnel(session, update_base_url, jenkins_tunnel["url"])


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        help=f"同步间隔秒数（默认 {DEFAULT_INTERVAL}）",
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
        help="POST /update-tunnel 接口的 base_url（默认取脚本里的配置）",
    )
    parser.add_argument(
        "--dump-html",
        type=Path,
        help="把状态页原文保存到指定文件（排查解析问题用）",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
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

    session = new_session()
    logger.info(
        "开始同步：间隔 %ss，输出 %s，上报接口 %s",
        args.interval,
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
