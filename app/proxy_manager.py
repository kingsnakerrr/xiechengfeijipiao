"""
Proxy manager with native Shadowsocks / SS-2022 (ss://) URI support.
Parses ss:// links (including 2022-blake3-aes-256-gcm, SIP002, and base64 formats)
and launches a local sing-box mixed HTTP/SOCKS5 inbound on 127.0.0.1:18089.
"""

import asyncio
import base64
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlparse

from .database import DATA_DIR, ensure_data_dir

logger = logging.getLogger("proxy_manager")

LOCAL_MIXED_PORT = int(os.environ.get("SS_LOCAL_PORT", "18089"))


def _b64_decode_padded(s: str) -> str:
    s = s.strip().replace("-", "+").replace("_", "/")
    pad = (-len(s)) % 4
    if pad:
        s += "=" * pad
    return base64.b64decode(s).decode("utf-8")


def parse_ss_uri(uri: str) -> Dict[str, Any]:
    """
    Parse a Shadowsocks URI (ss://...) into server, server_port, method, password, remark.
    Supports:
      - Plain SIP002 (SS-2022): ss://2022-blake3-aes-256-gcm:psk1:psk2@host:port?type=tcp#remark
      - Base64 SIP002:          ss://<base64(method:password)>@host:port#remark
      - Legacy full Base64:     ss://<base64(method:password@host:port)>#remark
    """
    raw = (uri or "").strip()
    if not raw.lower().startswith("ss://"):
        raise ValueError("不是有效的 ss:// 链接")

    body = raw[5:]
    remark = ""
    if "#" in body:
        body, remark_enc = body.split("#", 1)
        remark = unquote(remark_enc)

    # Strip optional query string (?type=tcp&...)
    if "?" in body:
        body, _query = body.split("?", 1)

    if "@" not in body:
        # Legacy full base64 format
        decoded = _b64_decode_padded(body)
        if "@" not in decoded:
            raise ValueError("无法解析 ss:// 链接中的服务器地址")
        userinfo, hostport = decoded.rsplit("@", 1)
    else:
        userinfo_raw, hostport = body.rsplit("@", 1)
        userinfo_unquoted = unquote(userinfo_raw)
        if ":" in userinfo_unquoted:
            # Plain SIP002 (e.g. 2022-blake3-aes-256-gcm:key1:key2)
            userinfo = userinfo_unquoted
        else:
            # Base64-encoded method:password
            userinfo = _b64_decode_padded(userinfo_raw)

    if ":" not in userinfo:
        raise ValueError("无法解析 ss:// 链接中的加密方式与密码")
    method, password = userinfo.split(":", 1)
    method = method.strip()
    password = password.strip()

    # Parse host:port (handles IPv6 [::1]:port and IPv4/domain host:port)
    parsed_hp = urlparse(f"//{hostport}")
    host = parsed_hp.hostname
    port = parsed_hp.port
    if not host or not port:
        raise ValueError("无法解析 ss:// 链接中的主机或端口")

    return {
        "server": host,
        "server_port": int(port),
        "method": method,
        "password": password,
        "remark": remark,
    }


def find_singbox_binary() -> Optional[str]:
    candidates = [
        os.environ.get("SING_BOX_BIN", ""),
        str(DATA_DIR / "bin" / "sing-box"),
        "/usr/local/bin/sing-box",
        "/usr/bin/sing-box",
        shutil.which("sing-box") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class ProxyManager:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._active_uri: str = ""

    async def stop(self) -> None:
        async with self._lock:
            self._stop_proc_sync()

    def _stop_proc_sync(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
            self._active_uri = ""

    async def resolve_proxy_url(self, raw_proxy: str) -> str:
        """
        Convert raw proxy setting into a standard HTTP/SOCKS5 proxy URL.
        If raw_proxy is an ss:// URI, starts a local sing-box tunnel on 127.0.0.1:18089.
        """
        raw = (raw_proxy or "").strip()
        if not raw:
            await self.stop()
            return ""

        if not raw.lower().startswith("ss://"):
            # Standard http:// or socks5:// proxy
            await self.stop()
            return raw

        async with self._lock:
            # Reuse existing healthy sing-box process if URI unchanged
            if self._proc is not None and self._proc.poll() is None and self._active_uri == raw:
                return f"http://127.0.0.1:{LOCAL_MIXED_PORT}"

            self._stop_proc_sync()

            ss_bin = find_singbox_binary()
            if not ss_bin:
                raise RuntimeError(
                    "未找到 sing-box 程序，无法启动 ss:// 节点。请在服务器重新运行 install.sh 或手动安装 sing-box 到 /usr/local/bin/sing-box"
                )

            cfg = parse_ss_uri(raw)
            ensure_data_dir()
            config_path = DATA_DIR / "singbox_ss.json"
            sb_config = {
                "log": {"level": "warn"},
                "inbounds": [
                    {
                        "type": "mixed",
                        "tag": "mixed-in",
                        "listen": "127.0.0.1",
                        "listen_port": LOCAL_MIXED_PORT,
                    }
                ],
                "outbounds": [
                    {
                        "type": "shadowsocks",
                        "tag": "ss-out",
                        "server": cfg["server"],
                        "server_port": cfg["server_port"],
                        "method": cfg["method"],
                        "password": cfg["password"],
                    }
                ],
            }
            config_path.write_text(json.dumps(sb_config, ensure_ascii=False, indent=2), encoding="utf-8")

            self._proc = subprocess.Popen(
                [ss_bin, "run", "-c", str(config_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._active_uri = raw

            # Wait up to 4 seconds for local mixed port to open
            ready = False
            for _ in range(20):
                if self._proc.poll() is not None:
                    err_out = ""
                    try:
                        err_out = (self._proc.stderr.read() or b"").decode("utf-8", errors="ignore")[:300]
                    except Exception:
                        pass
                    self._proc = None
                    self._active_uri = ""
                    raise RuntimeError(f"sing-box 启动失败: {err_out or '请检查 ss:// 链接格式'}")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", LOCAL_MIXED_PORT)
                    writer.close()
                    await writer.wait_closed()
                    ready = True
                    break
                except Exception:
                    await asyncio.sleep(0.2)

            if not ready:
                self._stop_proc_sync()
                raise RuntimeError("sing-box 本地端口启动超时")

            logger.info(
                "Started sing-box SS proxy (%s:%s, %s) on 127.0.0.1:%s",
                cfg["server"],
                cfg["server_port"],
                cfg["method"],
                LOCAL_MIXED_PORT,
            )
            return f"http://127.0.0.1:{LOCAL_MIXED_PORT}"


proxy_manager = ProxyManager()
