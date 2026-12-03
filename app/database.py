"""
Database and security/authentication module for Ctrip Flight Monitor.
Uses SQLite for zero-dependency persistence and PBKDF2-HMAC-SHA256 for password hashing.
"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "monitor.db"
INIT_CRED_FILE = DATA_DIR / "initial_credentials.txt"


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_db():
    ensure_data_dir()
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def hash_password(password: str, salt: Optional[str] = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, hex_hash = stored_hash.split("$", 1)
        expected = hash_password(password, salt)
        return hmac.compare_digest(expected, stored_hash)
    except Exception:
        return False


def _get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, datetime.now().isoformat(timespec="seconds")),
    )


def init_db() -> Optional[Tuple[str, str]]:
    """
    Initialize SQLite schema.
    Returns (username, password) ONLY when generating default random credentials on first run.
    """
    ensure_data_dir()
    created_creds: Optional[Tuple[str, str]] = None

    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '',
                from_city TEXT NOT NULL,
                from_code TEXT NOT NULL,
                to_city TEXT NOT NULL,
                to_code TEXT NOT NULL,
                date_mode TEXT NOT NULL DEFAULT 'single',
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                target_price INTEGER NOT NULL,
                interval_seconds INTEGER NOT NULL DEFAULT 70,
                cooldown_minutes INTEGER NOT NULL DEFAULT 60,
                report_interval_minutes INTEGER NOT NULL DEFAULT 0,
                include_transit_visa INTEGER NOT NULL DEFAULT 0,
                notify_hit INTEGER NOT NULL DEFAULT 1,
                notify_periodic INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_checked_at TEXT DEFAULT '',
                last_status TEXT DEFAULT 'idle',
                last_message TEXT DEFAULT '',
                last_lowest_price INTEGER DEFAULT NULL,
                last_lowest_date TEXT DEFAULT '',
                last_notified_at TEXT DEFAULT '',
                last_notified_price INTEGER DEFAULT NULL,
                last_reported_at TEXT DEFAULT '',
                last_hit_price INTEGER DEFAULT NULL,
                last_hit_at TEXT DEFAULT '',
                last_hit_date TEXT DEFAULT '',
                last_booking_url TEXT DEFAULT '',
                last_hit_booking_url TEXT DEFAULT '',
                min_ever_price INTEGER DEFAULT NULL,
                min_ever_at TEXT DEFAULT '',
                min_ever_date TEXT DEFAULT '',
                min_ever_booking_url TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS price_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                flight_date TEXT NOT NULL,
                price INTEGER NOT NULL,
                airline TEXT DEFAULT '',
                flight_no TEXT DEFAULT '',
                transit_visa INTEGER NOT NULL DEFAULT 0,
                book_url TEXT DEFAULT '',
                source TEXT DEFAULT 'ctrip',
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS alert_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                flight_date TEXT NOT NULL,
                price INTEGER NOT NULL,
                target_price INTEGER NOT NULL,
                channel_id TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_price_records_task ON price_records(task_id, recorded_at DESC);
            CREATE INDEX IF NOT EXISTS idx_alert_logs_created ON alert_logs(created_at DESC);
            """
        )

        # Safe migrations for existing databases
        for alter_sql in (
            "ALTER TABLE tasks ADD COLUMN include_transit_visa INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN notify_hit INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE tasks ADD COLUMN notify_periodic INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE tasks ADD COLUMN report_interval_minutes INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN last_reported_at TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN last_hit_price INTEGER DEFAULT NULL",
            "ALTER TABLE tasks ADD COLUMN last_hit_at TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN last_hit_date TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN last_booking_url TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN last_hit_booking_url TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN min_ever_price INTEGER DEFAULT NULL",
            "ALTER TABLE tasks ADD COLUMN min_ever_at TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN min_ever_date TEXT DEFAULT ''",
            "ALTER TABLE tasks ADD COLUMN min_ever_booking_url TEXT DEFAULT ''",
            "ALTER TABLE price_records ADD COLUMN transit_visa INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE price_records ADD COLUMN book_url TEXT DEFAULT ''",
        ):
            try:
                conn.execute(alter_sql)
            except sqlite3.OperationalError:
                pass

        # Backfill last_hit from historical last_notified if present
        conn.execute(
            """
            UPDATE tasks
            SET last_hit_price = last_notified_price,
                last_hit_at = last_notified_at,
                last_hit_date = COALESCE(NULLIF(last_lowest_date, ''), start_date)
            WHERE last_hit_price IS NULL AND last_notified_price IS NOT NULL
            """
        )
        # Backfill min_ever from last_lowest if present
        conn.execute(
            """
            UPDATE tasks
            SET min_ever_price = last_lowest_price,
                min_ever_at = last_checked_at,
                min_ever_date = COALESCE(NULLIF(last_lowest_date, ''), start_date),
                min_ever_booking_url = last_booking_url
            WHERE min_ever_price IS NULL AND last_lowest_price IS NOT NULL
            """
        )

        # Ensure session secret exists
        if not _get_setting(conn, "session_secret"):
            _set_setting(conn, "session_secret", secrets.token_hex(32))

        # Ensure default random admin credentials exist
        if not _get_setting(conn, "admin_username"):
            rand_user = f"admin_{secrets.token_hex(3)}"
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%"
            rand_pass = "".join(secrets.choice(alphabet) for _ in range(14))

            _set_setting(conn, "admin_username", rand_user)
            _set_setting(conn, "admin_password_hash", hash_password(rand_pass))
            created_creds = (rand_user, rand_pass)

            # Persist initial credentials so user can check them via CLI / installer
            try:
                INIT_CRED_FILE.write_text(
                    f"Web 管理后台初始随机账号密码 (首次启动自动生成)\n"
                    f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"账号: {rand_user}\n"
                    f"密码: {rand_pass}\n"
                    f"提示: 登录后请在 Web 端「系统设置」中修改密码，并可删除此文件。\n",
                    encoding="utf-8",
                )
                if os.name != "nt":
                    os.chmod(INIT_CRED_FILE, 0o600)
            except OSError:
                pass

        # Default Telegram & fetcher settings
        defaults = {
            "tg_bot_token": "",
            "tg_bot_id": "",
            "tg_channel_id": "",
            "tg_admin_id": "",
            "tg_enable_bot_commands": "1",
            "tg_notify_hit": "1",
            "tg_notify_periodic": "1",
            "tg_proxy": "",
            "ctrip_cookie": "",
            "ctrip_cookie_status": "unknown",
            "ctrip_cookie_alerted": "0",
            "ctrip_proxy": "",
            "fetch_engine": "browser",
            "browser_max_wait_seconds": "60",
            "browser_stable_seconds": "15",
            "demo_mode": "0",
        }
        for k, v in defaults.items():
            if conn.execute("SELECT 1 FROM settings WHERE key = ?", (k,)).fetchone() is None:
                _set_setting(conn, k, v)

    return created_creds


def get_all_settings() -> Dict[str, str]:
    with get_db() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}


def update_settings(updates: Dict[str, str]) -> None:
    with get_db() as conn:
        for k, v in updates.items():
            _set_setting(conn, k, str(v))


def get_setting(key: str, default: str = "") -> str:
    with get_db() as conn:
        return _get_setting(conn, key, default)


# ---------- Session Token Helpers ----------

def create_session_token(username: str, ttl_seconds: int = 86400 * 7) -> str:
    secret = get_setting("session_secret")
    exp = int(time.time()) + ttl_seconds
    payload = f"{username}|{exp}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def verify_session_token(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    parts = token.split("|")
    if len(parts) != 3:
        return None
    username, exp_str, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    secret = get_setting("session_secret")
    expected_sig = hmac.new(
        secret.encode("utf-8"), f"{username}|{exp_str}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    current_admin = get_setting("admin_username")
    if username != current_admin:
        return None
    return username


# ---------- Task CRUD ----------

def list_tasks() -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def get_task(task_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def create_task(data: Dict[str, Any]) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (
                name, from_city, from_code, to_city, to_code,
                date_mode, start_date, end_date, target_price,
                interval_seconds, cooldown_minutes, report_interval_minutes,
                include_transit_visa, notify_hit, notify_periodic, enabled, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.get("name") or f"{data['from_city']} → {data['to_city']}",
                data["from_city"],
                data["from_code"].upper(),
                data["to_city"],
                data["to_code"].upper(),
                data.get("date_mode", "single"),
                data["start_date"],
                data.get("end_date") or data["start_date"],
                int(data["target_price"]),
                max(30, int(data.get("interval_seconds", 70))),
                max(1, int(data.get("cooldown_minutes", 60))),
                max(0, int(data.get("report_interval_minutes", 0))),
                1 if data.get("include_transit_visa", False) else 0,
                1 if data.get("notify_hit", True) else 0,
                1 if data.get("notify_periodic", True) else 0,
                1 if data.get("enabled", True) else 0,
                now,
            ),
        )
        return int(cur.lastrowid)


def update_task(task_id: int, fields: Dict[str, Any]) -> bool:
    allowed = {
        "name", "from_city", "from_code", "to_city", "to_code",
        "date_mode", "start_date", "end_date", "target_price",
        "interval_seconds", "cooldown_minutes", "report_interval_minutes",
        "include_transit_visa", "notify_hit", "notify_periodic", "enabled",
        "last_checked_at", "last_status", "last_message",
        "last_lowest_price", "last_lowest_date",
        "last_notified_at", "last_notified_price", "last_reported_at",
        "last_hit_price", "last_hit_at", "last_hit_date",
        "last_booking_url", "last_hit_booking_url",
        "min_ever_price", "min_ever_at", "min_ever_date", "min_ever_booking_url",
    }
    filtered = {k: v for k, v in fields.items() if k in allowed}
    if not filtered:
        return False
    cols = ", ".join(f"{k} = ?" for k in filtered.keys())
    vals = list(filtered.values()) + [task_id]
    with get_db() as conn:
        cur = conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
        return cur.rowcount > 0


def delete_task(task_id: int) -> bool:
    with get_db() as conn:
        conn.execute("DELETE FROM price_records WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM alert_logs WHERE task_id = ?", (task_id,))
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0


def add_price_records(task_id: int, records: List[Dict[str, Any]]) -> None:
    if not records:
        return
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        conn.executemany(
            """
            INSERT INTO price_records (task_id, flight_date, price, airline, flight_no, transit_visa, book_url, source, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    task_id,
                    r["flight_date"],
                    int(r["price"]),
                    r.get("airline", ""),
                    r.get("flight_no", ""),
                    1 if r.get("transit_visa", False) else 0,
                    (r.get("book_url") or "").strip(),
                    r.get("source", "ctrip"),
                    now,
                )
                for r in records
            ],
        )
        # Keep recent 500 records per task to prevent unbounded growth
        conn.execute(
            """
            DELETE FROM price_records
            WHERE task_id = ? AND id NOT IN (
                SELECT id FROM price_records WHERE task_id = ? ORDER BY id DESC LIMIT 500
            )
            """,
            (task_id, task_id),
        )


def get_price_records(task_id: int, limit: int = 100) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM price_records WHERE task_id = ? ORDER BY id DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def add_alert_log(
    task_id: int,
    flight_date: str,
    price: int,
    target_price: int,
    channel_id: str,
    status: str,
    detail: str = "",
) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO alert_logs (task_id, flight_date, price, target_price, channel_id, status, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, flight_date, price, target_price, channel_id, status, detail, now),
        )


def list_alert_logs(limit: int = 50) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT a.*, t.from_city, t.to_city, t.from_code, t.to_code
            FROM alert_logs a
            LEFT JOIN tasks t ON a.task_id = t.id
            ORDER BY a.id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
