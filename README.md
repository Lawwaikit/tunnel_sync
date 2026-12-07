# tunnel-sync

定时抓取 cpolar 的**全部**隧道，把「隧道名大写 → 域名」批量写入 [tunnel-api](https://github.com/Lawwaikit/tunnel-api) Worker 的 KV；GitHub Webhook 按隧道名查 KV，转发到对应地址。

```text
cpolar 全部隧道 ──tunnel_sync.py──> POST /update-tunnels ──> KV (EXAMPLE_TUNNEL -> https://tunnel.example.com)
GitHub Webhook ──> POST /github-webhook/example_tunnel ──> Worker ──读 KV──> 对应域名 (/github-webhook/)
```

Worker 端部署、鉴权与接口说明见 [tunnel-api](https://github.com/Lawwaikit/tunnel-api)。

## 上报规则

- **所有在线隧道都上报**，不再只筛名字含 `jenkins` 的那条。
- KV key = 隧道名去首尾空白、中间空白折叠为 `_`、转全大写：`example_tunnel` → `EXAMPLE_TUNNEL`。Worker 内部用同一套规则，所以 webhook 路径大小写随意。
- KV value = cpolar 给出的域名，如 `https://tunnel.example.com`。TCP 隧道（`tcp://...:1234`）也会写入，但不能作为 webhook 转发目标。
- **同名 http / https 双隧道**（cpolar 常见）：主 key 选 https；同时额外写 `<NAME>_HTTP` 和 `<NAME>_HTTPS`，需要按协议精确转发时直接用这两个 key。
- 每次上报带 `expiration_ttl = SYNC_INTERVAL`（脚本 `--interval`）。Cloudflare KV 的 TTL 下限是 **60 秒**，间隔小于 60 秒时按 60 上报并打 WARNING。TTL 等于同步间隔意味着旧值会在下一轮更新前后过期，符合“隧道下线后地址自动失效”的预期。

## 项目结构

```text
tunnel_sync.py      同步脚本（单文件）
deploy.sh           systemd 部署脚本，在部署目录内运行
.env.example        配置模板，首次运行 deploy.sh 时复制为 .env
.env                本地配置（不要提交；deploy.sh 设为 600）
tunnels.json        每轮抓取结果（自动生成，已 gitignore）
.venv/              Python 虚拟环境（自动生成，已 gitignore）
```

## 手动运行（不走 systemd）

需要 `requests` 和 `beautifulsoup4`：

```bash
python3 -m pip install requests beautifulsoup4
export CPOLAR_USERNAME='你的cpolar账号'
export CPOLAR_PASSWORD='你的cpolar密码'
export UPDATE_API_BASE_URL='https://<你的-worker地址>'
# 可选：Worker 配了 UPDATE_TUNNEL_TOKEN secret 时也要设置
export UPDATE_TUNNEL_TOKEN='你的token'

python tunnel_sync.py --once          # 只跑一轮（调试用）
python tunnel_sync.py                 # 每 60 秒同步一次，KV TTL 也是 60 秒
python tunnel_sync.py --interval 300  # 每 5 分钟同步一次，KV TTL 也是 300 秒
```

参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--interval` | 60 | 同步间隔秒数，同时作为 KV 过期时间 |
| `--ttl` | 等于 `--interval` | 单独覆盖 KV 过期时间（最小 60 秒） |
| `--once` | 关闭 | 只跑一轮就退出 |
| `--output` | 脚本同目录的 `tunnels.json` | 隧道清单输出文件 |
| `--username` / `--password` | 无 | cpolar 凭据，优先级高于环境变量 |
| `--cpolar-base-url` | `https://dashboard.cpolar.com` | cpolar 控制台地址 |
| `--update-base-url` | 环境变量 `UPDATE_API_BASE_URL` | 上报接口 base URL；未配置则只抓取、不上报 |
| `--dump-html` | 无 | 把状态页原文落盘，排查解析问题 |

脚本没有硬编码账号密码；凭据只从命令行参数或环境变量读取，命令行优先。

## systemd 部署（推荐）

`deploy.sh` 以**自身所在目录**为部署目录，放到哪个文件夹就在哪个文件夹运行，不需要在仓库根目录操作。

### 1. 准备部署目录

```bash
mkdir -p ~/tunnel-sync
cp deploy.sh tunnel_sync.py .env.example ~/tunnel-sync/
cd ~/tunnel-sync
chmod +x deploy.sh
```

直接从仓库克隆后在该目录运行也可以：`git clone https://github.com/Lawwaikit/tunnel_sync.git ~/tunnel-sync && cd ~/tunnel-sync`。

### 2. 首次运行：生成 .env

```bash
./deploy.sh
```

脚本发现没有 `.env` 时，会从 `.env.example` 复制一份并退出。填写里面的值：

```dotenv
CPOLAR_USERNAME=你的cpolar账号
CPOLAR_PASSWORD=你的cpolar密码
UPDATE_API_BASE_URL=https://<你的-worker地址>
UPDATE_TUNNEL_TOKEN=你的token        # Worker 未配置 secret 时留空
SYNC_INTERVAL=60                     # 同时决定 KV 过期时间，最小 60
```

需要代理才能访问 cpolar / workers.dev 时，取消 `.env` 里 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` 的注释并填实际值。`.env` 权限会被脚本设为 `600`。

### 3. 再次运行：安装依赖并启动服务

```bash
./deploy.sh
```

脚本会做这些事：

- 在当前目录创建 `.venv` 并安装 `requests`、`beautifulsoup4`（不用 sudo，目录和文件都归当前用户）；
- 写入 `/etc/systemd/system/tunnel-sync.service`，服务以**当前用户**运行；
- 服务名 `tunnel-sync.service`，只依赖 `network-online.target`，**不依赖 `jenkins.service`**；
- `ExecStart` 使用 `SYNC_INTERVAL` 作为 `--interval`；
- 执行 `systemctl daemon-reload` 和 `enable --now`，随后打印服务状态。

### 4. 改配置之后

- 只改 `.env` 里的凭据 / token：`sudo systemctl restart tunnel-sync.service`
- 改 `SYNC_INTERVAL`：重新运行 `./deploy.sh`（会重写 systemd 单元）再 `sudo systemctl restart tunnel-sync.service`
- 只要改了脚本逻辑：重新运行 `./deploy.sh` 并重启服务

## systemctl 管理

```bash
sudo systemctl status tunnel-sync.service --no-pager   # 查看状态
sudo journalctl -u tunnel-sync.service -f              # 实时日志
sudo systemctl restart tunnel-sync.service             # 重启
sudo systemctl stop tunnel-sync.service                # 停止
sudo systemctl start tunnel-sync.service               # 启动
sudo systemctl disable --now tunnel-sync.service       # 取消开机自启并停止
```

## 验证上报结果

```bash
journalctl -u tunnel-sync.service -n 50 --no-pager     # 看 "上报成功：N 条隧道"
cat tunnels.json                                        # 看抓到的原始隧道清单
curl https://<your-worker>/openapi.json                 # 确认 /update-tunnels 已部署
```

GitHub Webhook 的 Payload URL 填 `https://<your-worker>/github-webhook/<隧道名>`，例如 `example_tunnel` 对应 `EXAMPLE_TUNNEL` 这个 KV key。

## 常见错误

| 现象 | 原因 / 处理 |
| --- | --- |
| `本轮失败: 无法打开登录页 ... ProxyError` | 代理地址/端口写错或代理没启动；对比手动运行成功的代理变量，用 `ss -ltnp` 确认端口在监听 |
| `401 Unauthorized`（上报时） | `.env` 的 `UPDATE_TUNNEL_TOKEN` 与 Worker secret 不一致，或 Worker 配了 token 而你没设 |
| `400 ... expiration_ttl 最小为 60 秒` | Worker 版本较旧或脚本被改过；确认脚本上报的 TTL ≥ 60，并重新部署 Worker |
| `状态页上解析到 0 条隧道` | cpolar 没有在线隧道，或页面结构变化；用 `--dump-html` 存原文检查 |
| 手动成功、systemd 服务失败 | systemd 不继承 shell 的代理变量；检查部署目录里 `.env` 的代理配置和启动顺序 |
| `systemctl status` 显示 failed | 先看 `journalctl -u tunnel-sync.service -n 50 --no-pager`，通常是凭据或网络问题 |
