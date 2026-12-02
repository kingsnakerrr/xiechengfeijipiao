#!/usr/bin/env bash
set -euo pipefail

# ==========================================================
# 携程低价机票监控系统 - GitHub 一键安装脚本 (Linux systemd)
# 用法:
#   bash <(curl -fsSL https://raw.githubusercontent.com/kingsnakerrr/xiechengfeijipiao/main/install.sh)
# 卸载:
#   bash install.sh --uninstall
# ==========================================================

REPO_URL="${REPO_URL:-https://github.com/kingsnakerrr/xiechengfeijipiao.git}"
BRANCH="${BRANCH:-main}"
INSTALL_DIR="${INSTALL_DIR:-/opt/ctrip-flight-monitor}"
PORT="${PORT:-8088}"
SERVICE_NAME="ctrip-monitor"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_err()  { echo -e "${RED}[ERROR]${NC} $1"; }

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  log_err "请使用 root 权限运行此脚本（例如: sudo bash install.sh）"
  exit 1
fi

if [[ "${1:-}" == "--uninstall" ]]; then
  log_warn "正在停止并卸载 ${SERVICE_NAME}..."
  systemctl stop "${SERVICE_NAME}" 2>/dev/null || true
  systemctl disable "${SERVICE_NAME}" 2>/dev/null || true
  rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
  systemctl daemon-reload
  rm -rf "${INSTALL_DIR}"
  log_info "已卸载完成。"
  exit 0
fi

log_info "1/5 检测并安装系统依赖 (git, python3, venv)..."
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y git python3 python3-venv python3-pip curl
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y git python3 python3-pip curl
elif command -v yum >/dev/null 2>&1; then
  yum install -y git python3 python3-pip curl
else
  log_warn "未识别的包管理器，请确保已安装 git 和 python3。"
fi

log_info "2/5 拉取项目代码到 ${INSTALL_DIR}..."
if [[ -d "${INSTALL_DIR}/.git" ]]; then
  cd "${INSTALL_DIR}"
  git fetch origin "${BRANCH}"
  git reset --hard "origin/${BRANCH}"
else
  rm -rf "${INSTALL_DIR}"
  git clone --branch "${BRANCH}" --depth 1 "${REPO_URL}" "${INSTALL_DIR}"
  cd "${INSTALL_DIR}"
fi

log_info "3/5 创建 Python 虚拟环境并安装依赖与无头浏览器 (Playwright Chromium)..."
python3 -m venv "${INSTALL_DIR}/.venv"
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip
"${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt"
"${INSTALL_DIR}/.venv/bin/playwright" install chromium --with-deps || "${INSTALL_DIR}/.venv/bin/playwright" install chromium

if ! command -v sing-box >/dev/null 2>&1; then
  log_info "安装 sing-box（用于直接识别 ss:// / SS-2022 代理节点）..."
  ARCH="$(uname -m)"
  case "${ARCH}" in
    x86_64|amd64) SB_ARCH="amd64" ;;
    aarch64|arm64) SB_ARCH="arm64" ;;
    *) SB_ARCH="amd64" ;;
  esac
  SB_VER="1.11.4"
  curl -fsSL "https://github.com/SagerNet/sing-box/releases/download/v${SB_VER}/sing-box-${SB_VER}-linux-${SB_ARCH}.tar.gz" -o /tmp/sing-box.tar.gz \
    && tar -xzf /tmp/sing-box.tar.gz -C /tmp \
    && mv "/tmp/sing-box-${SB_VER}-linux-${SB_ARCH}/sing-box" /usr/local/bin/sing-box \
    && chmod +x /usr/local/bin/sing-box \
    && rm -rf /tmp/sing-box.tar.gz "/tmp/sing-box-${SB_VER}-linux-${SB_ARCH}" \
    || log_warn "sing-box 自动安装失败，如需使用 ss:// 节点请手动安装 sing-box"
fi

log_info "4/5 配置 systemd 后台常驻服务 (${SERVICE_NAME})..."
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=Ctrip Low-Price Flight Monitor Web Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
Environment=HOST=0.0.0.0
Environment=PORT=${PORT}
Environment=DATA_DIR=${INSTALL_DIR}/data
ExecStart=${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/run.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}"
systemctl restart "${SERVICE_NAME}"

log_info "5/5 等待服务启动并读取初始随机账号密码..."
sleep 3

SERVER_IP="$(curl -fsS --max-time 4 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
CRED_FILE="${INSTALL_DIR}/data/initial_credentials.txt"

echo ""
echo "================================================================"
echo -e "${GREEN}✅ 携程低价机票监控系统安装并启动成功！${NC}"
echo "----------------------------------------------------------------"
echo "🌐 Web 管理地址: http://${SERVER_IP}:${PORT}"
echo "📂 安装目录:     ${INSTALL_DIR}"
echo "🛠 常用管理命令:"
echo "   查看状态: systemctl status ${SERVICE_NAME}"
echo "   查看日志: journalctl -u ${SERVICE_NAME} -f"
echo "   重启服务: systemctl restart ${SERVICE_NAME}"
echo "----------------------------------------------------------------"
if [[ -f "${CRED_FILE}" ]]; then
  cat "${CRED_FILE}"
else
  echo "请运行 journalctl -u ${SERVICE_NAME} -n 30 查看初始账号密码。"
fi
echo "================================================================"
