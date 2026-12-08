# tunnel-sync 项目指引

## 项目是什么

定时抓取 cpolar 控制台的**全部**在线隧道，把「隧道名大写 → 域名」批量上报到 [tunnel-api](https://github.com/Lawwaikit/tunnel-api) Worker 的 KV。GitHub Webhook 再按隧道名查 KV 转发到对应内网服务。两个仓库的分工：

```text
cpolar 控制台 ──tunnel_sync.py──> POST /update-tunnels ──> Worker KV
GitHub Webhook ──> POST /github-webhook/<tunnel_name> ──> Worker ──读 KV──> 内网服务
```

- 本仓库（`tunnel_sync`）：Python 同步脚本 + Linux systemd 部署脚本。
- 独立仓库（`tunnel-api`）：Cloudflare Worker，负责接口、KV、webhook 转发与日志。

技术栈：单文件 Python 3 脚本，只依赖 `requests` 和 `beautifulsoup4`；Docker 以外的部署走 systemd（`deploy.sh` 生成单元并以当前用户运行服务）。

用户说明与操作步骤见 [README.md](README.md)；Worker 侧的接口契约见 [tunnel-api 仓库](https://github.com/Lawwaikit/tunnel-api)。

## 硬性规则

1. **隧道名规范化必须与 Worker 完全一致**：`normalize_tunnel_name()` = 去首尾空白 → 中间空白折叠为 `_` → 全大写。改这里必须同步改 Worker 的 `src/tunnelName.ts`，反过来也一样。
2. **不硬编码任何凭据**：账号、密码、Worker token 只从命令行参数或环境变量（`.env`）读取，命令行优先。仓库里只能出现占位符。
3. **不设置 KV 过期时间**：上报 payload 只含 `tunnels`，不传 `expiration_ttl`；Worker 按 KV 默认策略保存（永不过期）。这样同步偶发延迟时 key 不会失效。同一 key 每秒最多写 1 次，Worker 端已按 key 去重。
4. **`--interval` 只控制同步频率**：不再与过期时间绑定。隧道下线后旧 key 会残留，需要时手动清理或靠下次上报覆盖。
5. **`.env`、`tunnels.json`、`sync.*.log`、`.venv/` 都必须保持 gitignore**：`deploy.sh` 会把 `.env` 权限设为 600。
6. **只上报「有协议 + 有主机」的地址**：`TUNNEL_URL_RE` 接受 http/https/tcp 等；同名 http/https 双隧道要写主 key 和 `<NAME>_HTTP` / `<NAME>_HTTPS` 变体，主 key 选 https。
7. **systemd 单元里的路径不加引号**：`WorkingDirectory` / `EnvironmentFile` / `ExecStart` 加引号会被 systemd 当成路径的一部分导致服务失败。`deploy.sh` 已按无引号写，改动时不要加回去。
8. **`deploy.sh` 以自身所在目录为部署目录**：从任何路径调用都只在脚本所在目录建 `.venv`、生成 `.env`。首次运行生成 `.env` 后**不退出**，继续创建服务，最后提示用户完善配置并重启。
9. **上报失败不要静默吞掉**：登录、抓取、上报各阶段用 `logging` 打点；`--dump-html` 用于排查 cpolar 页面结构变化。

## 项目结构

```text
tunnel_sync.py      同步脚本（单文件：登录、抓取、规范化、批量上报）
deploy.sh           systemd 部署脚本（Linux，当前用户运行 tunnel-sync.service）
.env.example        配置模板；首次运行 deploy.sh 复制为 .env
.env                本地配置（gitignore，权限 600）
tunnels.json        每轮抓取结果（自动生成，gitignore）
tunnels.json / sync.*.log / .venv/   均为运行时产物，不要提交
```

脚本内部关键函数：

| 函数 | 作用 |
|---|---|
| `normalize_tunnel_name()` | 与 Worker 一致的隧道名规范化 |
| `login()` / `get_csrf_token()` | cpolar 登录与 CSRF 处理 |
| `fetch_tunnels()` | 解析状态页，返回全部隧道 |
| `build_kv_entries()` | 规范化 + 去重 + http/https 变体，生成上报条目 |
| `update_tunnels()` | POST `/update-tunnels`，带 Bearer token |
| `run_once()` / `main()` | 单轮执行与定时循环 |

## 常用命令

```bash
python3 -m pip install requests beautifulsoup4

python tunnel_sync.py --once          # 只跑一轮（调试）
python tunnel_sync.py                 # 每 60 秒同步一次
python tunnel_sync.py --interval 300  # 每 5 分钟同步一次（不影响 KV 过期策略）
./deploy.sh                           # systemd 部署（Linux，需 sudo）
```

完整环境变量与参数见 [README.md](README.md)；硬性规则见上文。

## 部署流程（`deploy.sh`）

1. 把 `deploy.sh`、`tunnel_sync.py`、`.env.example` 放到同一目录并 `chmod +x deploy.sh`。
2. 运行 `./deploy.sh`：没有 `.env` 时从模板复制一份，**然后继续**建 `.venv`、装依赖、写 `/etc/systemd/system/tunnel-sync.service`、`enable --now`，最后打印服务状态与待办提示。
3. 按提示编辑 `.env` 填凭据，再 `sudo systemctl restart tunnel-sync.service`。
4. `sudo journalctl -u tunnel-sync.service -f` 看日志确认上报成功。

服务单元要点：`User/Group` = 当前用户；`After/Wants=network-online.target`，**不依赖 `jenkins.service`**；`ExecStart` 用 `SYNC_INTERVAL` 作为 `--interval`。

## 排障速查

| 现象 | 处理 |
|---|---|
| `ProxyError` / 打不开 cpolar 登录页 | 检查 `.env` 代理变量；systemd 不继承 shell 代理，必须写进 `.env` |
| 上报 `401 Unauthorized` | `.env` 的 `UPDATE_TUNNEL_TOKEN` 与 Worker secret 不一致 |
| 解析到 0 条隧道 | cpolar 无在线隧道或页面结构变化；用 `--dump-html` 存原文比对 |
| 手动跑成功、systemd 失败 | 环境变量差异；核对 `.env` 与 `EnvironmentFile` 路径 |
| 服务起不来、`status` 显示 failed | 先看 `journalctl -u tunnel-sync.service -n 50 --no-pager`；确认单元里路径无引号 |

## 通用约束

- 本仓库不引入数据库、队列、框架或其他服务；保持单文件脚本 + systemd 的最小形态。
- 文档和示例里只用占位符（`<your-worker>`、`你的cpolar账号` 等），不要写真实隧道名、域名或个人 Worker 地址。
- 改脚本后优先用 `--once` 做本地验证，再走 systemd 部署；Worker 侧接口有变动时同步更新本仓库的上报路径和字段。
