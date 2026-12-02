# jenkins_tunnel_sync.py

定时抓取 cpolar 隧道列表，把名字含 `jenkins` 的隧道 URL 上报给 Worker，由 Worker 写入 Cloudflare KV。

Worker 端部署、鉴权与接口说明见 [cf-worker-tunnel](https://github.com/Lawwaikit/cf-worker-tunnel)

## 工作流程

1. 登录 cpolar 控制台，抓取隧道列表页并解析。
2. 写入本地隧道清单文件（默认 `tunnels.json`）。
3. 找到名字含 `jenkins` 的隧道，取其公网 URL。
4. `POST /update-tunnel` 上报给 Worker（key 固定为 `JENKINS_TUNNEL`）。
5. 休眠 `--interval` 秒后重复；`--once` 只跑一轮。

输出的隧道 URL 通常是 cpolar 的根地址（如 `http://abc.r12.cpolar.top`），Worker 会自动补上 `/github-webhook/` 再转发给 Jenkins，脚本侧不用改。

## 依赖与运行

需要 `requests` 和 `beautifulsoup4`：

```bash
python -m pip install requests beautifulsoup4
```

```bash
# 每 60 秒同步一次（默认）
python jenkins_tunnel_sync.py

# 只跑一轮（调试用）
python jenkins_tunnel_sync.py --once

# 每 5 分钟同步一次
python jenkins_tunnel_sync.py --interval 300

# 指定 Worker 地址（脚本内已填线上地址，一般不用传）
python jenkins_tunnel_sync.py --update-base-url https://cf-worker-tunnel.lawwaikit.workers.dev
```

## 参数

| 参数                          | 默认值                            | 说明                  |
| --------------------------- | ------------------------------ | ------------------- |
| `--interval`                | 60                             | 同步间隔（秒），必须大于 0      |
| `--once`                    | 关闭                             | 只执行一次，不进入循环         |
| `--output`                  | `tunnels.json`                 | 隧道清单输出文件            |
| `--username` / `--password` | 无                              | cpolar 凭据，优先级高于环境变量 |
| `--cpolar-base-url`         | `https://dashboard.cpolar.com` | cpolar 控制台地址        |
| `--update-base-url`         | 线上 Worker 地址                   | 上报接口的 base URL      |
| `--dump-html`               | 无                              | 把抓取的 HTML 落盘，排查解析问题 |

## 凭据与 token

脚本**没有硬编码账号密码**。cpolar 凭据读取顺序：

1. 命令行 `--username` / `--password`
2. 环境变量 `CPOLAR_USERNAME` / `CPOLAR_PASSWORD`

二者都找不到时直接报错退出。

`UPDATE_TUNNEL_TOKEN` 从环境变量读取，非空时自动给 `/update-tunnel` 加 `Authorization: Bearer` 头。它必须和 Worker 上的 `UPDATE_TUNNEL_TOKEN` secret 一致，否则上报会被 401 拒绝。Worker 未配置该 secret 时，脚本不设此变量即可。

## 后台持续运行

脚本是长驻进程，关掉终端后仍需继续运行。脚本默认从当前工作目录写 `tunnels.json`，建议放到专属目录（下例用 `/opt/cf-worker-tunnel/`）。

### Linux：systemd（推荐）

假设 Jenkins 的 systemd 单元名为 `jenkins.service`（用 `systemctl status jenkins` 确认；若不同请替换下面的名字）。

1. 准备目录与依赖：

```bash
sudo mkdir -p /opt/cf-worker-tunnel
sudo cp jenkins_tunnel_sync.py /opt/cf-worker-tunnel/
cd /opt/cf-worker-tunnel
python3 -m venv .venv
.venv/bin/pip install requests beautifulsoup4
```

2. 把凭据放进仅 root 可读的文件，避免写进 service 文件泄露：

```bash
sudo tee /etc/jenkins-tunnel-sync.env >/dev/null <<'EOF'
CPOLAR_USERNAME=你的cpolar账号
CPOLAR_PASSWORD=你的cpolar密码
UPDATE_TUNNEL_TOKEN=你的token
EOF
sudo chmod 600 /etc/jenkins-tunnel-sync.env
```

3. 如果机器需要代理访问 cpolar / workers.dev，把**手动运行成功时**的代理变量按同样格式追加进 `/etc/jenkins-tunnel-sync.env`：

```dotenv
HTTP_PROXY=http://127.0.0.1:7890
HTTPS_PROXY=http://127.0.0.1:7890
NO_PROXY=localhost,127.0.0.1
```


4. 创建 service。`Requires=jenkins.service` + `After=jenkins.service` 保证 Jenkins 启动之后脚本才启动；Jenkins 被停止时脚本也会跟着停止：

```bash
sudo tee /etc/systemd/system/jenkins-tunnel-sync.service >/dev/null <<'EOF'
[Unit]
Description=Jenkins tunnel URL sync
Requires=jenkins.service
After=jenkins.service network-online.target
Wants=network-online.target

[Service]
Type=simple
User=你的用户名
WorkingDirectory=/opt/cf-worker-tunnel
EnvironmentFile=/etc/jenkins-tunnel-sync.env
ExecStart=/opt/cf-worker-tunnel/.venv/bin/python /opt/cf-worker-tunnel/jenkins_tunnel_sync.py --interval 60
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now jenkins-tunnel-sync
```

5. 管理命令：

```bash
systemctl status jenkins-tunnel-sync
journalctl -u jenkins-tunnel-sync -f
sudo systemctl restart jenkins-tunnel-sync
sudo systemctl stop jenkins-tunnel-sync
sudo systemctl disable --now jenkins-tunnel-sync
```

`Requires` 是硬依赖：Jenkins 重启时脚本也会重启。若希望 Jenkins 停止后脚本仍继续上报，把 `Requires=` 改成 `Wants=`（只保证启动顺序，不强绑定）。

### Linux：nohup（临时跑）

```bash
cd /opt/cf-worker-tunnel
export CPOLAR_USERNAME='你的cpolar账号'
export CPOLAR_PASSWORD='你的cpolar密码'
export UPDATE_TUNNEL_TOKEN='你的token'
nohup .venv/bin/python jenkins_tunnel_sync.py --interval 60 > sync.out.log 2>&1 &
echo $! > sync.pid
```

停止：`kill $(cat /opt/cf-worker-tunnel/sync.pid)`。注销或重启后需重新执行。

### Windows（未验证）



## 常见错误

| 现象                                                           | 原因 / 处理                                                                  |
| ------------------------------------------------------------ | ------------------------------------------------------------------------ |
| `本轮失败: 无法打开登录页 ... ProxyError('Unable to connect to proxy')` | 代理地址/端口写错，或代理软件未启动；对比手动 shell 的代理变量并用 `ss -ltnp` 确认端口在监听                 |
| `401 Unauthorized`（上报时）                                      | 脚本的 `UPDATE_TUNNEL_TOKEN` 与 Worker secret 不一致，或 Worker 配了 token 而脚本没设    |
| `400 tunnel_url 必须是合法的 http(s) URL`（上报时）                     | 抓到的隧道 URL 异常，用 `--dump-html` 检查 cpolar 页面解析                              |
| 找不到 Jenkins 隧道                                               | 隧道名需含 `jenkins`；检查 `tunnels.json` 是否抓到正确条目                               |
| 手动成功、systemd 服务失败                                            | systemd 不继承 shell 的代理变量；检查 `/etc/jenkins-tunnel-sync.env` 的变量名、端口和服务启动顺序 |
