# ✈️ 携程低价机票监控系统 (Ctrip Flight Monitor)

一个轻量级、支持后台持续刷新的携程低价机票监控与 Telegram 频道推送工具，内置 Web 管理后台。

## ✨ 核心功能

- **出发地 / 目的地自由选择**：内置国内及热门国际城市三字码（IATA），同时支持自定义任意机场三字码。
- **特定日期 & 时间段监控**：支持监控某一个具体出发日期，或监控一段日期区间（自动找出区间内最低价）。
- **过境签智能过滤**：新建任务**默认不需要过境签**（自动排除标注「需过境签/过境签证」的中转低价票），也可按需切换为「同时包含有过境签的机票」，并在 TG 提醒中明确标出过境签状态。
- **携程网页渐进刷新等待策略**：内置 Playwright 无头浏览器引擎，每轮自动新开页面并持续监听本页供应商分批加载的低价数据，直到页面加载完成且连续 N 秒无更低价出现（或达到最长等待秒数）才取值；下一轮自动重新加载页面，彻底避免携程网页静置几分钟后停止刷新的问题。
- **低价阈值提醒**：为每个任务设置「低于多少钱通知」（如 `≤ ¥500`），低于目标价自动触发告警；支持通知冷却时间，且若价格继续跌破上次通知价会立即二次提醒。
- **Telegram 机器人 & 频道推送**：
  - Web 端直接配置 **Bot Token**、**Bot ID**、**频道 ID (Channel ID)**、**管理员 ID (Admin ID)**。
  - 一键测试 Bot 连通性并向频道发送测试消息。
  - 支持管理员在 Telegram 中向机器人发送 `/status`、`/list` 查询监控状态（仅响应配置的 Admin ID）。
- **默认随机账号密码登录**：首次启动自动生成随机管理员账号与强密码，输出到控制台并保存至 `data/initial_credentials.txt`，登录后可在 Web 端修改。
- **模拟测试模式**：内置 Demo 模式开关，无需等待真实降价即可测试完整的监控与 Telegram 频道通知流程。

---

## 🚀 GitHub 一键安装（Linux VPS）

在 Ubuntu / Debian / CentOS 服务器以 `root` 执行下方命令即可一键安装并配置为 `systemd` 后台常驻服务：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/kingsnakerrr/xiechengfeijipiao/main/install.sh)
```

> 可选环境变量：
> - `PORT=8088`：自定义 Web 访问端口
> - `INSTALL_DIR=/opt/ctrip-flight-monitor`：自定义安装目录

卸载命令：
```bash
sudo bash /opt/ctrip-flight-monitor/install.sh --uninstall
```

---

## 🐳 Docker 一键部署

```bash
docker compose up -d --build
# 查看首次生成的随机登录账号密码
docker compose logs -f
```

---

## 💻 本地直接运行（Windows / macOS / Linux）

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux / macOS:
# source .venv/bin/activate

pip install -r requirements.txt
python run.py
```

启动后访问：`http://127.0.0.1:8088`  
首次启动会在终端打印随机生成的登录账号与密码（同时保存在 `data/initial_credentials.txt`）。

---

## 🤖 Telegram 配置说明

1. 在 Telegram 搜索 `@BotFather`，发送 `/newbot` 创建机器人，获取 **Bot Token**（冒号前的数字即为 **Bot ID**）。
2. 创建一个 Telegram 频道，将你的机器人添加到频道并授予**发送消息管理员权限**。
3. 获取频道 ID（私有频道通常是 `-100xxxxxxxxxx`，公开频道可直接填 `@频道用户名`），以及你自己的用户 ID（可通过 `@userinfobot` 获取）作为 **Admin ID**。
4. 登录 Web 后台 → **TG 机器人 & 设置** → 填入上述信息并点击「验证 Bot 并发送测试消息到频道」。

---

## ⚠️ 注意事项

- 建议将单个任务的后台刷新间隔设为 **180~600 秒**，避免过于频繁请求导致携程接口触发频率限制。
- 如果服务器 IP 访问携程接口受限，可在 Web 端「TG 机器人 & 设置」中配置 HTTP/SOCKS 代理或自定义 Cookie。
