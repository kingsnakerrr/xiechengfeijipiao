"""
FastAPI web server for Ctrip Low-Price Flight Monitor.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Cookie, Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .cities import CITIES, resolve_city_name
from .ctrip import build_ctrip_booking_url
from .database import (
    INIT_CRED_FILE,
    create_session_token,
    create_task,
    delete_task,
    get_all_settings,
    get_price_records,
    get_setting,
    get_task,
    hash_password,
    init_db,
    list_alert_logs,
    list_tasks,
    update_settings,
    update_task,
    verify_password,
    verify_session_token,
)
from .proxy_manager import proxy_manager
from .scheduler import MonitorScheduler
from .telegram_bot import (
    TelegramCommandPoller,
    extract_bot_id_from_token,
    send_telegram_message,
    verify_bot_token,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ctrip_monitor")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

scheduler = MonitorScheduler()
tg_poller = TelegramCommandPoller()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    created_creds = init_db()
    if created_creds:
        rand_user, rand_pass = created_creds
        banner = (
            "\n" + "=" * 64 + "\n"
            "  ✈️  携程低价机票监控系统 - 首次启动初始随机登录凭据\n"
            + "-" * 64 + "\n"
            f"  默认账号: {rand_user}\n"
            f"  默认密码: {rand_pass}\n"
            f"  凭据文件: {INIT_CRED_FILE}\n"
            "  提示: 请登录后在「系统设置」中修改密码。\n"
            + "=" * 64 + "\n"
        )
        print(banner, flush=True)
        logger.info("Initial random credentials generated and saved to %s", INIT_CRED_FILE)
    else:
        logger.info("Loaded existing database and admin credentials.")

    scheduler.start()
    tg_poller.start()
    try:
        yield
    finally:
        await scheduler.stop()
        await tg_poller.stop()
        await proxy_manager.stop()


app = FastAPI(title="携程低价机票监控系统", lifespan=lifespan)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------- Auth Dependency ----------

def require_auth(session_token: Optional[str] = Cookie(default=None)) -> str:
    username = verify_session_token(session_token)
    if not username:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return username


# ---------- Pydantic Models ----------

class LoginRequest(BaseModel):
    username: str
    password: str


class TaskCreateRequest(BaseModel):
    name: str = ""
    from_city: str
    from_code: str = Field(..., min_length=3, max_length=4)
    to_city: str
    to_code: str = Field(..., min_length=3, max_length=4)
    date_mode: str = Field("single", pattern="^(single|range)$")
    start_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: Optional[str] = None
    target_price: int = Field(..., ge=1, le=999999)
    interval_seconds: int = Field(70, ge=30, le=86400)
    cooldown_minutes: int = Field(60, ge=1, le=10080)
    report_interval_minutes: int = Field(0, ge=0, le=10080)
    include_transit_visa: bool = False
    notify_hit: bool = True
    notify_periodic: bool = True
    enabled: bool = True


class TaskUpdateRequest(BaseModel):
    name: Optional[str] = None
    from_city: Optional[str] = None
    from_code: Optional[str] = None
    to_city: Optional[str] = None
    to_code: Optional[str] = None
    date_mode: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    target_price: Optional[int] = None
    interval_seconds: Optional[int] = None
    cooldown_minutes: Optional[int] = None
    report_interval_minutes: Optional[int] = Field(default=None, ge=0, le=10080)
    include_transit_visa: Optional[bool] = None
    notify_hit: Optional[bool] = None
    notify_periodic: Optional[bool] = None
    enabled: Optional[bool] = None


class SettingsUpdateRequest(BaseModel):
    tg_bot_token: Optional[str] = None
    tg_bot_id: Optional[str] = None
    tg_channel_id: Optional[str] = None
    tg_admin_id: Optional[str] = None
    tg_enable_bot_commands: Optional[bool] = None
    tg_notify_hit: Optional[bool] = None
    tg_notify_periodic: Optional[bool] = None
    tg_proxy: Optional[str] = None
    ctrip_cookie: Optional[str] = None
    ctrip_proxy: Optional[str] = None
    fetch_engine: Optional[str] = Field(default=None, pattern="^(browser|api)$")
    browser_max_wait_seconds: Optional[int] = Field(default=None, ge=15, le=300)
    browser_stable_seconds: Optional[int] = Field(default=None, ge=3, le=120)
    demo_mode: Optional[bool] = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_username: Optional[str] = None
    new_password: str = Field(..., min_length=6, max_length=128)


class TestTelegramRequest(BaseModel):
    tg_bot_token: Optional[str] = None
    tg_channel_id: Optional[str] = None
    tg_admin_id: Optional[str] = None
    tg_proxy: Optional[str] = None


class TestProxyRequest(BaseModel):
    ctrip_proxy: Optional[str] = None


# ---------- Routes ----------

@app.get("/")
async def index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return JSONResponse({"error": "Frontend index.html not found"}, status_code=404)
    return FileResponse(str(index_file))


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/public/tasks")
async def api_public_tasks():
    """Public read-only flight monitor board (no login required, no secrets)."""
    tasks = list_tasks()
    public_list = []
    for t in tasks:
        d = t.get("last_lowest_date") or t["start_date"]
        from_cn = resolve_city_name(t["from_code"], t["from_city"])
        to_cn = resolve_city_name(t["to_code"], t["to_city"])
        public_list.append(
            {
                "id": t["id"],
                "name": t["name"],
                "from_city": from_cn,
                "from_code": t["from_code"],
                "to_city": to_cn,
                "to_code": t["to_code"],
                "date_mode": t["date_mode"],
                "start_date": t["start_date"],
                "end_date": t["end_date"],
                "target_price": t["target_price"],
                "include_transit_visa": bool(t.get("include_transit_visa", 0)),
                "interval_seconds": t["interval_seconds"],
                "report_interval_minutes": t.get("report_interval_minutes", 0),
                "enabled": bool(t["enabled"]),
                "created_at": t.get("created_at") or "",
                "last_checked_at": t.get("last_checked_at") or "",
                "last_status": t.get("last_status") or "idle",
                "last_message": t.get("last_message") or "",
                "last_lowest_price": t.get("last_lowest_price"),
                "last_lowest_date": t.get("last_lowest_date") or "",
                "last_hit_price": t.get("last_hit_price"),
                "last_hit_at": t.get("last_hit_at") or "",
                "last_hit_date": t.get("last_hit_date") or "",
                "min_ever_price": t.get("min_ever_price"),
                "min_ever_at": t.get("min_ever_at") or "",
                "min_ever_date": t.get("min_ever_date") or "",
                "booking_url": (t.get("last_booking_url") or "").strip() or build_ctrip_booking_url(t["from_code"], t["to_code"], d),
                "hit_booking_url": (
                    (t.get("last_hit_booking_url") or "").strip()
                    or build_ctrip_booking_url(t["from_code"], t["to_code"], t.get("last_hit_date") or t["start_date"])
                    if t.get("last_hit_price") is not None
                    else ""
                ),
                "min_ever_booking_url": (
                    (t.get("min_ever_booking_url") or "").strip()
                    or build_ctrip_booking_url(t["from_code"], t["to_code"], t.get("min_ever_date") or t["start_date"])
                    if t.get("min_ever_price") is not None
                    else ""
                ),
            }
        )
    return {"tasks": public_list}


@app.get("/api/public/events")
async def api_public_events():
    """Server-Sent Events stream: notifies frontend immediately when any task finishes refreshing."""
    q = scheduler.subscribe_events()

    async def event_stream():
        try:
            yield "data: {\"type\":\"connected\"}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=25.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            scheduler.unsubscribe_events(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/public/tasks/{task_id}/prices")
async def api_public_task_prices(task_id: int, limit: int = 50):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    recs = get_price_records(task_id, limit=min(limit, 100))
    for r in recs:
        if not (r.get("book_url") or "").strip():
            r["book_url"] = build_ctrip_booking_url(task["from_code"], task["to_code"], r["flight_date"])
    return {"records": recs, "target_price": task["target_price"]}


@app.post("/api/login")
async def login(req: LoginRequest, response: Response):
    stored_user = get_setting("admin_username")
    stored_hash = get_setting("admin_password_hash")
    if req.username.strip() != stored_user or not verify_password(req.password, stored_hash):
        raise HTTPException(status_code=401, detail="账号或密码错误")

    token = create_session_token(stored_user)
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,
    )
    return {"ok": True, "username": stored_user}


@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie("session_token")
    return {"ok": True}


@app.get("/api/me")
async def me(username: str = Depends(require_auth)):
    return {"username": username}


@app.get("/api/cities")
async def get_cities(_user: str = Depends(require_auth)):
    return {"cities": CITIES}


@app.get("/api/tasks")
async def api_list_tasks(_user: str = Depends(require_auth)):
    tasks = list_tasks()
    for t in tasks:
        d = t.get("last_lowest_date") or t["start_date"]
        t["from_city"] = resolve_city_name(t["from_code"], t["from_city"])
        t["to_city"] = resolve_city_name(t["to_code"], t["to_city"])
        t["booking_url"] = build_ctrip_booking_url(t["from_code"], t["to_code"], d)
    return {"tasks": tasks}


@app.post("/api/tasks")
async def api_create_task(req: TaskCreateRequest, _user: str = Depends(require_auth)):
    data = req.model_dump()
    if data["date_mode"] == "single" or not data.get("end_date"):
        data["end_date"] = data["start_date"]
    task_id = create_task(data)
    scheduler.broadcast_update(task_id)
    return {"ok": True, "id": task_id, "task": get_task(task_id)}


@app.put("/api/tasks/{task_id}")
async def api_update_task(task_id: int, req: TaskUpdateRequest, _user: str = Depends(require_auth)):
    existing = get_task(task_id)
    if not existing:
        raise HTTPException(status_code=404, detail="任务不存在")
    updates: Dict[str, Any] = {k: v for k, v in req.model_dump().items() if v is not None}
    if "enabled" in updates:
        updates["enabled"] = 1 if updates["enabled"] else 0
    if "include_transit_visa" in updates:
        updates["include_transit_visa"] = 1 if updates["include_transit_visa"] else 0
    if "notify_hit" in updates:
        updates["notify_hit"] = 1 if updates["notify_hit"] else 0
    if "notify_periodic" in updates:
        updates["notify_periodic"] = 1 if updates["notify_periodic"] else 0
    if "from_code" in updates:
        updates["from_code"] = updates["from_code"].upper()
    if "to_code" in updates:
        updates["to_code"] = updates["to_code"].upper()
    if updates.get("date_mode") == "single":
        updates["end_date"] = updates.get("start_date", existing["start_date"])
    update_task(task_id, updates)
    scheduler.broadcast_update(task_id)
    return {"ok": True, "task": get_task(task_id)}


@app.delete("/api/tasks/{task_id}")
async def api_delete_task(task_id: int, _user: str = Depends(require_auth)):
    if not delete_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    scheduler.broadcast_update(task_id)
    return {"ok": True}


@app.post("/api/tasks/{task_id}/check")
async def api_check_task(task_id: int, force_notify: bool = False, _user: str = Depends(require_auth)):
    if not get_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    result = await scheduler.check_task(task_id, force_notify=force_notify)
    return result


@app.get("/api/tasks/{task_id}/prices")
async def api_task_prices(task_id: int, limit: int = 100, _user: str = Depends(require_auth)):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    recs = get_price_records(task_id, limit=min(limit, 300))
    for r in recs:
        if not (r.get("book_url") or "").strip():
            r["book_url"] = build_ctrip_booking_url(task["from_code"], task["to_code"], r["flight_date"])
    return {"records": recs, "target_price": task["target_price"]}


@app.get("/api/alerts")
async def api_list_alerts(limit: int = 50, _user: str = Depends(require_auth)):
    return {"alerts": list_alert_logs(limit=min(limit, 200))}


@app.get("/api/settings")
async def api_get_settings(_user: str = Depends(require_auth)):
    s = get_all_settings()
    return {
        "admin_username": s.get("admin_username", ""),
        "tg_bot_token": s.get("tg_bot_token", ""),
        "tg_bot_id": s.get("tg_bot_id", ""),
        "tg_channel_id": s.get("tg_channel_id", ""),
        "tg_admin_id": s.get("tg_admin_id", ""),
        "tg_enable_bot_commands": s.get("tg_enable_bot_commands", "1") == "1",
        "tg_notify_hit": s.get("tg_notify_hit", "1") == "1",
        "tg_notify_periodic": s.get("tg_notify_periodic", "1") == "1",
        "tg_proxy": s.get("tg_proxy", ""),
        "ctrip_cookie": s.get("ctrip_cookie", ""),
        "ctrip_cookie_status": s.get("ctrip_cookie_status", "unknown"),
        "ctrip_proxy": s.get("ctrip_proxy", ""),
        "fetch_engine": s.get("fetch_engine", "browser"),
        "browser_max_wait_seconds": int(s.get("browser_max_wait_seconds", "35") or "35"),
        "browser_stable_seconds": int(s.get("browser_stable_seconds", "8") or "8"),
        "demo_mode": s.get("demo_mode", "0") == "1",
    }


@app.put("/api/settings")
async def api_update_settings(req: SettingsUpdateRequest, _user: str = Depends(require_auth)):
    updates: Dict[str, str] = {}
    if req.tg_bot_token is not None:
        token = req.tg_bot_token.strip()
        updates["tg_bot_token"] = token
        extracted_id = extract_bot_id_from_token(token)
        if extracted_id and not (req.tg_bot_id and req.tg_bot_id.strip()):
            updates["tg_bot_id"] = extracted_id
    if req.tg_bot_id is not None and req.tg_bot_id.strip():
        updates["tg_bot_id"] = req.tg_bot_id.strip()
    if req.tg_channel_id is not None:
        updates["tg_channel_id"] = req.tg_channel_id.strip()
    if req.tg_admin_id is not None:
        updates["tg_admin_id"] = req.tg_admin_id.strip()
    if req.tg_enable_bot_commands is not None:
        updates["tg_enable_bot_commands"] = "1" if req.tg_enable_bot_commands else "0"
    if req.tg_notify_hit is not None:
        updates["tg_notify_hit"] = "1" if req.tg_notify_hit else "0"
    if req.tg_notify_periodic is not None:
        updates["tg_notify_periodic"] = "1" if req.tg_notify_periodic else "0"
    if req.tg_proxy is not None:
        updates["tg_proxy"] = req.tg_proxy.strip()
    if req.ctrip_cookie is not None:
        new_cookie = req.ctrip_cookie.strip()
        updates["ctrip_cookie"] = new_cookie
        updates["ctrip_cookie_status"] = "unknown" if new_cookie else "none"
        updates["ctrip_cookie_alerted"] = "0"
    if req.ctrip_proxy is not None:
        updates["ctrip_proxy"] = req.ctrip_proxy.strip()
    if req.fetch_engine is not None:
        updates["fetch_engine"] = req.fetch_engine
    if req.browser_max_wait_seconds is not None:
        updates["browser_max_wait_seconds"] = str(req.browser_max_wait_seconds)
    if req.browser_stable_seconds is not None:
        updates["browser_stable_seconds"] = str(req.browser_stable_seconds)
    if req.demo_mode is not None:
        updates["demo_mode"] = "1" if req.demo_mode else "0"

    if updates:
        update_settings(updates)
    return {"ok": True, "saved": list(updates.keys())}


@app.post("/api/settings/test-telegram")
async def api_test_telegram(req: TestTelegramRequest, _user: str = Depends(require_auth)):
    s = get_all_settings()
    token = (req.tg_bot_token if req.tg_bot_token is not None else s.get("tg_bot_token", "")).strip()
    channel_id = (req.tg_channel_id if req.tg_channel_id is not None else s.get("tg_channel_id", "")).strip()
    admin_id = (req.tg_admin_id if req.tg_admin_id is not None else s.get("tg_admin_id", "")).strip()
    proxy = (req.tg_proxy if req.tg_proxy is not None else s.get("tg_proxy", "")).strip()

    ok_bot, bot_msg, bot_info = await verify_bot_token(token, proxy)
    if not ok_bot:
        return {"ok": False, "message": bot_msg}

    bot_id = str(bot_info.get("id", "")) if bot_info else extract_bot_id_from_token(token)
    bot_username = bot_info.get("username", "") if bot_info else ""
    if bot_id:
        update_settings({"tg_bot_id": bot_id})

    test_text = (
        "✅ <b>携程低价机票监控 - 测试通知</b>\n\n"
        f"🤖 机器人: @{bot_username} (ID: <code>{bot_id}</code>)\n"
        f"📢 接收频道: <code>{channel_id}</code>\n"
        f"👤 管理员 ID: <code>{admin_id or '未设置'}</code>\n"
        "当监控到低于目标价格的机票时，系统会自动推送消息到此频道！"
    )

    ok_send, send_msg = await send_telegram_message(token, channel_id, test_text, proxy)
    return {
        "ok": ok_send,
        "message": f"Bot 验证成功 (@{bot_username})；频道消息：{send_msg}",
        "bot_id": bot_id,
        "bot_username": bot_username,
    }


@app.post("/api/settings/test-proxy")
async def api_test_proxy(req: TestProxyRequest, _user: str = Depends(require_auth)):
    import httpx

    s = get_all_settings()
    raw_proxy = (req.ctrip_proxy if req.ctrip_proxy is not None else s.get("ctrip_proxy", "")).strip()
    if not raw_proxy:
        return {"ok": False, "message": "请先填写代理地址（支持 ss://、socks5://、http://）"}

    try:
        proxy = await proxy_manager.resolve_proxy_url(raw_proxy)
    except Exception as exc:
        return {"ok": False, "message": f"代理节点解析/启动失败: {exc}"}

    kwargs: Dict[str, Any] = {
        "proxy": proxy,
        "timeout": httpx.Timeout(15.0, connect=10.0),
        "follow_redirects": True,
        "headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            ip_resp = await client.get("https://api.ipify.org?format=json")
            exit_ip = ip_resp.json().get("ip", "未知") if ip_resp.status_code == 200 else f"HTTP {ip_resp.status_code}"

            ctrip_resp = await client.get("https://flights.ctrip.com/online/list/oneway-bjs-sha")
            body_low = (ctrip_resp.text or "")[:1500].lower()
            if ctrip_resp.status_code in (403, 429, 432) or "whaleguard" in body_low or "blockid" in body_low:
                return {
                    "ok": False,
                    "message": f"代理连通 (出口 IP: {exit_ip})，但该 IP 被携程防火墙拦截 (HTTP {ctrip_resp.status_code} WhaleGuard)，请更换国内/住宅代理",
                }
            return {
                "ok": True,
                "message": f"代理连通正常！出口 IP: {exit_ip}；携程机票页访问正常 (HTTP {ctrip_resp.status_code})",
            }
    except ImportError:
        return {
            "ok": False,
            "message": "缺少 SOCKS 依赖，请在服务器执行 .venv/bin/pip install httpx[socks] 后重启服务",
        }
    except Exception as exc:
        return {"ok": False, "message": f"代理连接失败: {exc}"}


@app.post("/api/settings/change-password")
async def api_change_password(
    req: ChangePasswordRequest,
    response: Response,
    current_user: str = Depends(require_auth),
):
    stored_hash = get_setting("admin_password_hash")
    if not verify_password(req.current_password, stored_hash):
        raise HTTPException(status_code=400, detail="当前密码不正确")

    new_user = (req.new_username or current_user).strip()
    if len(new_user) < 3:
        raise HTTPException(status_code=400, detail="用户名长度不能少于 3 个字符")

    update_settings(
        {
            "admin_username": new_user,
            "admin_password_hash": hash_password(req.new_password),
        }
    )
    # Re-issue session cookie for updated username
    token = create_session_token(new_user)
    response.set_cookie(
        key="session_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,
    )
    return {"ok": True, "username": new_user}
