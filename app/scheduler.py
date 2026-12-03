"""
Background flight price monitoring scheduler.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from .ctrip import fetch_ctrip_lowest_prices
from .database import (
    add_alert_log,
    add_price_records,
    get_all_settings,
    get_task,
    list_tasks,
    update_task,
)
from .proxy_manager import proxy_manager
from .telegram_bot import (
    format_periodic_report_message,
    format_price_alert_message,
    send_telegram_message,
)

logger = logging.getLogger("monitor_scheduler")


class MonitorScheduler:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._running_task_ids: set[int] = set()
        self._event_queues: set[asyncio.Queue] = set()

    def subscribe_events(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=20)
        self._event_queues.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue) -> None:
        self._event_queues.discard(q)

    def broadcast_update(self, task_id: Optional[int] = None) -> None:
        payload = f'{{"type":"tasks_updated","task_id":{task_id if task_id is not None else "null"}}}'
        for q in list(self._event_queues):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="flight-monitor-loop")
            logger.info("Background flight monitor scheduler started.")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            logger.info("Background flight monitor scheduler stopped.")

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                tasks = list_tasks()
                now = datetime.now()
                for t in tasks:
                    if not t["enabled"]:
                        continue
                    if t["id"] in self._running_task_ids:
                        continue

                    due = False
                    last_checked = t.get("last_checked_at") or ""
                    if not last_checked:
                        due = True
                    else:
                        try:
                            last_dt = datetime.fromisoformat(last_checked)
                            if (now - last_dt).total_seconds() >= int(t["interval_seconds"]):
                                due = True
                        except ValueError:
                            due = True

                    if due:
                        asyncio.create_task(self.check_task(t["id"]))
            except Exception as exc:
                logger.exception("Scheduler loop error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def check_task(self, task_id: int, force_notify: bool = False) -> Dict[str, Any]:
        if task_id in self._running_task_ids:
            return {"ok": False, "message": "该任务正在刷新中，请稍候"}

        task = get_task(task_id)
        if not task:
            return {"ok": False, "message": "任务不存在"}

        self._running_task_ids.add(task_id)
        try:
            settings = get_all_settings()
            cookie = settings.get("ctrip_cookie", "")
            raw_proxy = settings.get("ctrip_proxy", "")
            tg_proxy = settings.get("tg_proxy", "").strip()
            try:
                proxy = await proxy_manager.resolve_proxy_url(raw_proxy)
            except Exception as proxy_exc:
                now_iso = datetime.now().isoformat(timespec="seconds")
                msg = f"代理初始化失败: {proxy_exc}"
                update_task(task_id, {"last_checked_at": now_iso, "last_status": "error", "last_message": msg})
                return {"ok": False, "status": "error", "message": msg}
            demo_mode = settings.get("demo_mode", "0") == "1"
            fetch_engine = settings.get("fetch_engine", "browser")
            browser_max_wait = int(settings.get("browser_max_wait_seconds", "35") or "35")
            browser_stable = int(settings.get("browser_stable_seconds", "8") or "8")
            include_transit_visa = bool(task.get("include_transit_visa", 0))

            start_date = task["start_date"]
            end_date = task["end_date"] if task["date_mode"] == "range" else task["start_date"]

            status, message, records = await fetch_ctrip_lowest_prices(
                from_code=task["from_code"],
                to_code=task["to_code"],
                start_date=start_date,
                end_date=end_date,
                cookie=cookie,
                proxy=proxy,
                demo_mode=demo_mode,
                fetch_engine=fetch_engine,
                include_transit_visa=include_transit_visa,
                browser_max_wait_seconds=browser_max_wait,
                browser_stable_seconds=browser_stable,
            )

            now_iso = datetime.now().isoformat(timespec="seconds")
            updates: Dict[str, Any] = {
                "last_checked_at": now_iso,
                "last_status": status,
                "last_message": message,
            }

            notified = False
            notify_detail = ""

            if records:
                add_price_records(task_id, records)
                best = records[0]
                best_price = int(best["price"])
                best_date = best["flight_date"]
                best_book_url = (best.get("book_url") or "").strip()
                updates["last_lowest_price"] = best_price
                updates["last_lowest_date"] = best_date
                if best_book_url:
                    updates["last_booking_url"] = best_book_url

                # Track all-time lowest price since task creation
                prev_min = task.get("min_ever_price")
                if prev_min is None or best_price <= int(prev_min):
                    updates["min_ever_price"] = best_price
                    updates["min_ever_at"] = now_iso
                    updates["min_ever_date"] = best_date
                    if best_book_url:
                        updates["min_ever_booking_url"] = best_book_url

                notify_hit_enabled = settings.get("tg_notify_hit", "1") == "1"
                notify_periodic_enabled = settings.get("tg_notify_periodic", "1") == "1"

                # Check price threshold
                target_price = int(task["target_price"])
                if best_price <= target_price:
                    updates["last_hit_price"] = best_price
                    updates["last_hit_at"] = now_iso
                    updates["last_hit_date"] = best_date
                    if best_book_url:
                        updates["last_hit_booking_url"] = best_book_url
                    should_notify = force_notify and notify_hit_enabled
                    if not should_notify and notify_hit_enabled:
                        last_notified_at = task.get("last_notified_at") or ""
                        last_notified_price = task.get("last_notified_price")
                        if not last_notified_at:
                            should_notify = True
                        elif last_notified_price is not None and best_price < int(last_notified_price):
                            # Price dropped even lower than last notified price!
                            should_notify = True
                        else:
                            try:
                                last_n_dt = datetime.fromisoformat(last_notified_at)
                                cooldown = timedelta(minutes=int(task.get("cooldown_minutes", 60)))
                                if datetime.now() - last_n_dt >= cooldown:
                                    should_notify = True
                            except ValueError:
                                should_notify = True

                    if should_notify:
                        bot_token = settings.get("tg_bot_token", "").strip()
                        channel_id = settings.get("tg_channel_id", "").strip()
                        if bot_token and channel_id:
                            text = format_price_alert_message(
                                task=task,
                                flight_date=best_date,
                                price=best_price,
                                airline=best.get("airline", ""),
                                flight_no=best.get("flight_no", ""),
                                source=best.get("source", "ctrip"),
                                transit_visa=bool(best.get("transit_visa", False)),
                                book_url=best_book_url,
                            )
                            ok, detail = await send_telegram_message(bot_token, channel_id, text, tg_proxy)
                            notified = ok
                            notify_detail = detail
                            add_alert_log(
                                task_id=task_id,
                                flight_date=best_date,
                                price=best_price,
                                target_price=target_price,
                                channel_id=channel_id,
                                status="sent" if ok else "failed",
                                detail=detail,
                            )
                            if ok:
                                updates["last_notified_at"] = now_iso
                                updates["last_notified_price"] = best_price
                                updates["last_reported_at"] = now_iso
                        else:
                            notify_detail = "触发低价阈值但尚未配置 Telegram Bot Token 或频道 ID"
                            add_alert_log(
                                task_id=task_id,
                                flight_date=best_date,
                                price=best_price,
                                target_price=target_price,
                                channel_id=channel_id or "(未配置)",
                                status="skipped",
                                detail=notify_detail,
                            )

                # Periodic lowest-price report (even if price > target_price)
                report_interval = int(task.get("report_interval_minutes") or 0)
                if not notified and notify_periodic_enabled and report_interval > 0:
                    should_report = False
                    last_reported_at = task.get("last_reported_at") or ""
                    if not last_reported_at:
                        should_report = True
                    else:
                        try:
                            last_r_dt = datetime.fromisoformat(last_reported_at)
                            if datetime.now() - last_r_dt >= timedelta(minutes=report_interval):
                                should_report = True
                        except ValueError:
                            should_report = True

                    if should_report:
                        bot_token = settings.get("tg_bot_token", "").strip()
                        channel_id = settings.get("tg_channel_id", "").strip()
                        if bot_token and channel_id:
                            rep_text = format_periodic_report_message(
                                task=task,
                                flight_date=best_date,
                                price=best_price,
                                airline=best.get("airline", ""),
                                flight_no=best.get("flight_no", ""),
                                source=best.get("source", "ctrip"),
                                transit_visa=bool(best.get("transit_visa", False)),
                                book_url=best_book_url,
                            )
                            ok_rep, rep_detail = await send_telegram_message(bot_token, channel_id, rep_text, tg_proxy)
                            notified = ok_rep
                            notify_detail = f"定时播报: {rep_detail}"
                            add_alert_log(
                                task_id=task_id,
                                flight_date=best_date,
                                price=best_price,
                                target_price=target_price,
                                channel_id=channel_id,
                                status="sent" if ok_rep else "failed",
                                detail=notify_detail,
                            )
                            if ok_rep:
                                updates["last_reported_at"] = now_iso

            update_task(task_id, updates)
            self.broadcast_update(task_id)
            return {
                "ok": status == "ok",
                "status": status,
                "message": message,
                "count": len(records),
                "lowest": records[0] if records else None,
                "notified": notified,
                "notify_detail": notify_detail,
            }
        finally:
            self._running_task_ids.discard(task_id)
