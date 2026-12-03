"""
Telegram Bot notifier and optional Admin command handler.
"""

import asyncio
import html
import logging
from typing import Any, Dict, Optional, Tuple

import httpx

from .cities import resolve_city_name
from .ctrip import build_ctrip_booking_url
from .database import get_all_settings, list_tasks

logger = logging.getLogger("telegram_bot")


def extract_bot_id_from_token(token: str) -> str:
    token = (token or "").strip()
    if ":" in token:
        prefix = token.split(":", 1)[0].strip()
        if prefix.isdigit():
            return prefix
    return ""


async def verify_bot_token(bot_token: str, proxy: str = "") -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    token = (bot_token or "").strip()
    if not token:
        return False, "未填写 Telegram Bot Token", None
    url = f"https://api.telegram.org/bot{token}/getMe"
    kwargs: Dict[str, Any] = {"timeout": 15.0}
    if proxy.strip():
        kwargs["proxy"] = proxy.strip()
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.get(url)
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                return True, "Bot Token 验证成功", data.get("result")
            return False, f"验证失败: {data.get('description', resp.text)}", None
    except Exception as exc:
        return False, f"请求 Telegram API 失败: {exc}", None


async def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    proxy: str = "",
) -> Tuple[bool, str]:
    token = (bot_token or "").strip()
    chat_id = str(chat_id or "").strip()
    if not token:
        return False, "未配置 Telegram Bot Token"
    if not chat_id:
        return False, "未配置接收频道/Chat ID"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    kwargs: Dict[str, Any] = {"timeout": 15.0}
    if proxy.strip():
        kwargs["proxy"] = proxy.strip()

    try:
        async with httpx.AsyncClient(**kwargs) as client:
            resp = await client.post(url, json=payload)
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                return True, "发送成功"
            return False, f"Telegram 返回错误: {data.get('description', resp.text)}"
    except Exception as exc:
        return False, f"发送失败: {exc}"


def format_price_alert_message(
    task: Dict[str, Any],
    flight_date: str,
    price: int,
    airline: str = "",
    flight_no: str = "",
    source: str = "ctrip",
    transit_visa: bool = False,
    book_url: str = "",
) -> str:
    from_cn = resolve_city_name(task["from_code"], task["from_city"])
    to_cn = resolve_city_name(task["to_code"], task["to_city"])
    route = f"{html.escape(from_cn)} ({task['from_code']}) ✈️ {html.escape(to_cn)} ({task['to_code']})"
    booking_url = (book_url or "").strip() or build_ctrip_booking_url(task["from_code"], task["to_code"], flight_date)
    diff = int(task["target_price"]) - int(price)
    tag = "🧪 [模拟测试] " if source == "demo" else "🔥 "
    visa_status = "⚠️ 需过境签" if transit_visa else "✅ 无需过境签"
    visa_policy = "包含过境签机票" if task.get("include_transit_visa") else "仅限无需过境签"

    lines = [
        f"{tag}<b>携程低价机票提醒！</b>",
        "",
        f"📍 <b>航线</b>: {route}",
        f"📅 <b>出发日期</b>: <code>{html.escape(flight_date)}</code>",
        f"💰 <b>当前最低价</b>: <b>¥{price}</b>  (低于目标 ¥{task['target_price']}，省 ¥{diff})",
        f"🛂 <b>过境签状态</b>: {visa_status}（任务设置：{visa_policy}）",
    ]
    if airline or flight_no:
        lines.append(f"🛫 <b>航班信息</b>: {html.escape(airline)} {html.escape(flight_no)}".strip())
    if task.get("date_mode") == "range":
        lines.append(f"🗓 <b>监控区间</b>: {task['start_date']} ~ {task['end_date']}")
    lines.append("")
    lines.append(f"🔗 <a href=\"{booking_url}\">点击前往携程查看 / 订票</a>")
    return "\n".join(lines)


def format_periodic_report_message(
    task: Dict[str, Any],
    flight_date: str,
    price: int,
    airline: str = "",
    flight_no: str = "",
    source: str = "ctrip",
    transit_visa: bool = False,
    book_url: str = "",
) -> str:
    from_cn = resolve_city_name(task["from_code"], task["from_city"])
    to_cn = resolve_city_name(task["to_code"], task["to_city"])
    route = f"{html.escape(from_cn)} ({task['from_code']}) ✈️ {html.escape(to_cn)} ({task['to_code']})"
    booking_url = (book_url or "").strip() or build_ctrip_booking_url(task["from_code"], task["to_code"], flight_date)
    target = int(task["target_price"])
    if price <= target:
        diff_text = f"已低于目标 ¥{target}（省 ¥{target - price}）"
    else:
        diff_text = f"高于目标 ¥{target}（还差 ¥{price - target}）"
    tag = "🧪 [模拟测试] " if source == "demo" else "📊 "
    visa_status = "⚠️ 需过境签" if transit_visa else "✅ 无需过境签"
    visa_policy = "包含过境签机票" if task.get("include_transit_visa") else "仅限无需过境签"

    lines = [
        f"{tag}<b>携程机票实时最新低价播报</b>",
        "",
        f"📍 <b>航线</b>: {route}",
        f"📅 <b>出发日期</b>: <code>{html.escape(flight_date)}</code>",
        f"💰 <b>当前最低价</b>: <b>¥{price}</b>  ({diff_text})",
        f"🛂 <b>过境签状态</b>: {visa_status}（任务设置：{visa_policy}）",
    ]
    if airline or flight_no:
        lines.append(f"🛫 <b>航班信息</b>: {html.escape(airline)} {html.escape(flight_no)}".strip())
    if task.get("date_mode") == "range":
        lines.append(f"🗓 <b>监控区间</b>: {task['start_date']} ~ {task['end_date']}")
    lines.append("")
    lines.append(f"🔗 <a href=\"{booking_url}\">点击前往携程查看 / 订票</a>")
    return "\n".join(lines)


class TelegramCommandPoller:
    """
    Lightweight Telegram long-polling loop so the configured Admin ID
    can query monitor status directly via /status and /list.
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._offset = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run(), name="tg-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                settings = get_all_settings()
                token = settings.get("tg_bot_token", "").strip()
                admin_id = settings.get("tg_admin_id", "").strip()
                enabled = settings.get("tg_enable_bot_commands", "1") == "1"
                proxy = settings.get("tg_proxy", "").strip()

                if not token or not admin_id or not enabled:
                    await asyncio.sleep(5)
                    continue

                kwargs: Dict[str, Any] = {"timeout": 35.0}
                if proxy:
                    kwargs["proxy"] = proxy

                url = f"https://api.telegram.org/bot{token}/getUpdates"
                params = {"timeout": 20, "offset": self._offset}

                async with httpx.AsyncClient(**kwargs) as client:
                    resp = await client.get(url, params=params)
                    if resp.status_code != 200:
                        await asyncio.sleep(5)
                        continue
                    data = resp.json()
                    if not data.get("ok"):
                        await asyncio.sleep(5)
                        continue

                    for upd in data.get("result", []):
                        self._offset = max(self._offset, int(upd["update_id"]) + 1)
                        msg = upd.get("message") or {}
                        chat = msg.get("chat") or {}
                        from_user = msg.get("from") or {}
                        text = (msg.get("text") or "").strip()

                        sender_id = str(from_user.get("id", ""))
                        chat_id = str(chat.get("id", ""))

                        # Only respond to configured Admin Telegram ID
                        allowed_admins = {a.strip() for a in admin_id.split(",") if a.strip()}
                        if sender_id not in allowed_admins:
                            continue

                        if text.startswith("/start") or text.startswith("/help"):
                            reply = (
                                "✈️ <b>携程低价机票监控机器人</b>\n\n"
                                "可用管理员命令：\n"
                                "/status - 查看监控运行概况\n"
                                "/list - 查看所有监控任务及最新最低价"
                            )
                            await send_telegram_message(token, chat_id, reply, proxy)
                        elif text.startswith("/status"):
                            tasks = list_tasks()
                            active = sum(1 for t in tasks if t["enabled"])
                            reply = (
                                f"📊 <b>监控系统状态</b>\n"
                                f"• 总任务数: {len(tasks)}\n"
                                f"• 运行中: {active}\n"
                                f"• 频道 ID: <code>{html.escape(settings.get('tg_channel_id', '未设置'))}</code>"
                            )
                            await send_telegram_message(token, chat_id, reply, proxy)
                        elif text.startswith("/list"):
                            tasks = list_tasks()
                            if not tasks:
                                reply = "暂无监控任务，请登录 Web 管理端添加。"
                            else:
                                lines = ["📋 <b>当前监控任务列表</b>\n"]
                                for t in tasks[:15]:
                                    st = "🟢" if t["enabled"] else "⏸"
                                    low = f"¥{t['last_lowest_price']} ({t['last_lowest_date']})" if t["last_lowest_price"] else "暂无"
                                    d_range = t["start_date"] if t["date_mode"] == "single" else f"{t['start_date']}~{t['end_date']}"
                                    lines.append(
                                        f"{st} <b>{html.escape(t['from_city'])}→{html.escape(t['to_city'])}</b>\n"
                                        f"   日期: {d_range} | 目标: ≤¥{t['target_price']} | 最新最低: {low}"
                                    )
                                reply = "\n".join(lines)
                            await send_telegram_message(token, chat_id, reply, proxy)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("TG poller error: %s", exc)
                await asyncio.sleep(8)
