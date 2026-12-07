#!/usr/bin/env bash
# tunnel-sync 部署脚本（Linux + systemd）
#
# 用法：把 deploy.sh、tunnel_sync.py、.env.example 放到同一个文件夹，
#       在该文件夹运行 ./deploy.sh 即可。脚本始终以自身所在目录为部署目录，
#       从任何路径调用都不会装错地方。
set -euo pipefail

DEPLOY_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_NAME="tunnel_sync.py"
ENV_EXAMPLE="$DEPLOY_DIR/.env.example"
ENV_FILE="$DEPLOY_DIR/.env"
VENV_DIR="$DEPLOY_DIR/.venv"
PYTHON="$VENV_DIR/bin/python"
SERVICE="tunnel-sync.service"
UNIT="/etc/systemd/system/$SERVICE"

log()  { printf '[tunnel-sync] %s\n' "$*"; }
die()  { printf '[tunnel-sync] 错误: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
用法: ./deploy.sh [选项]

把 deploy.sh、tunnel_sync.py、.env.example 放在同一个文件夹后运行：
  1. 首次运行会从 .env.example 生成 .env，然后继续完成部署（创建并启动服务）。
  2. 部署完成后按提示编辑 .env 填写凭据，再重启服务即可。

选项:
  -h, --help    显示帮助

部署目录固定为 deploy.sh 所在目录；systemd 服务以当前用户运行，
服务名 tunnel-sync.service，不依赖 jenkins.service。
EOF
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  "") ;;
  *) die "未知参数: $1（用 --help 查看用法）" ;;
esac

[[ -f "$DEPLOY_DIR/$SCRIPT_NAME" ]] || die "在 $DEPLOY_DIR 找不到 $SCRIPT_NAME"
command -v python3 >/dev/null 2>&1 || die "需要 python3"
command -v systemctl >/dev/null 2>&1 || die "需要 systemd / systemctl"
command -v sudo >/dev/null 2>&1 || die "需要 sudo 来写 systemd 单元"

# ---------- 1. 准备 .env ----------
NEW_ENV=0
if [[ ! -f "$ENV_FILE" ]]; then
  [[ -f "$ENV_EXAMPLE" ]] || die "缺少 $ENV_EXAMPLE"
  cp "$ENV_EXAMPLE" "$ENV_FILE"
  NEW_ENV=1
  log "已从 $ENV_EXAMPLE 生成 $ENV_FILE（脚本会继续部署，稍后按提示完善）"
fi
chmod 600 "$ENV_FILE"

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

NEED_CREDENTIALS=0
if [[ -z "${CPOLAR_USERNAME:-}" || -z "${CPOLAR_PASSWORD:-}" \
      || -z "${UPDATE_API_BASE_URL:-}" \
      || "${CPOLAR_USERNAME}" == *"你的cpolar账号"* \
      || "${UPDATE_API_BASE_URL}" == *"<your-worker>"* ]]; then
  NEED_CREDENTIALS=1
fi

INTERVAL="${SYNC_INTERVAL:-60}"
[[ "$INTERVAL" =~ ^[1-9][0-9]*$ ]] || die "SYNC_INTERVAL 必须是正整数"

CURRENT_USER="$(id -un)"
CURRENT_GROUP="$(id -gn 2>/dev/null || printf '%s' "$CURRENT_USER")"
CURRENT_GROUP="${CURRENT_GROUP%%$'\n'*}"   # 只取第一行，避免多行组名写坏单元

# ---------- 2. 虚拟环境与依赖（全部由当前用户创建，不用 sudo） ----------
if [[ ! -x "$PYTHON" ]]; then
  log "创建虚拟环境 $VENV_DIR"
  python3 -m venv "$VENV_DIR"
fi

log "检查依赖 requests / beautifulsoup4"
"$VENV_DIR/bin/pip" install --quiet requests beautifulsoup4
"$PYTHON" "$DEPLOY_DIR/$SCRIPT_NAME" --help >/dev/null \
  || die "依赖检查失败，请查看上面的 pip 输出"

# ---------- 3. 写入 systemd 单元 ----------
if ! sudo -n true 2>/dev/null; then
  log "接下来可能需要输入 sudo 密码（仅用于写 systemd 单元和服务管理）"
fi

log "写入 $UNIT"
# 注意：systemd 单元里的路径值不要加引号，加了引号会被当成路径的一部分导致服务报错。
sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=tunnel-sync (cpolar tunnel URL sync)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$CURRENT_USER
Group=$CURRENT_GROUP
WorkingDirectory=$DEPLOY_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$PYTHON $DEPLOY_DIR/$SCRIPT_NAME --interval $INTERVAL
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now "$SERVICE"

log "部署完成，服务名：$SERVICE"
log "查看状态：sudo systemctl status $SERVICE --no-pager"
log "查看日志：sudo journalctl -u $SERVICE -f"
log "重启服务：sudo systemctl restart $SERVICE"
sudo systemctl status "$SERVICE" --no-pager || true

# ---------- 4. 部署完成后提示完善 .env ----------
if [[ $NEW_ENV -eq 1 || $NEED_CREDENTIALS -eq 1 ]]; then
  echo
  log "服务已创建，但 .env 里的配置还需要完善："
  log "  1) 编辑 $ENV_FILE，填写 CPOLAR_USERNAME、CPOLAR_PASSWORD、UPDATE_API_BASE_URL"
  log "  2) 执行 sudo systemctl restart $SERVICE 使配置生效"
  log "  3) 查看日志确认同步正常：sudo journalctl -u $SERVICE -f"
fi
