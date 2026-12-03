"""
Playwright-based Ctrip flight fetcher with:
1. Progressive-load waiting (waits for Ctrip's streaming supplier quotes to finish
   and prices to stabilize before reading the lowest fare).
2. Transit-visa filtering (excludes flights requiring a transit visa by default,
   with an option to include them).
"""

import asyncio
import logging
import socket
import struct
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

logger = logging.getLogger("browser_fetcher")

# Serialize Chromium launches so small VPS instances never OOM
_BROWSER_LOCK = asyncio.Lock()


class _Socks5AuthHttpBridge:
    """
    Lightweight local HTTP CONNECT -> authenticated SOCKS5 bridge.
    Chromium does not natively support SOCKS5 username/password authentication,
    so we expose a temporary 127.0.0.1 HTTP proxy that tunnels through SOCKS5 + RFC1929 auth.
    """

    def __init__(self, socks_host: str, socks_port: int, username: str, password: str) -> None:
        self.socks_host = socks_host
        self.socks_port = socks_port
        self.username = username
        self.password = password
        self._server: Optional[asyncio.AbstractServer] = None
        self.local_port: int = 0

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.local_port = sock.getsockname()[1]
        return f"http://127.0.0.1:{self.local_port}"

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    async def _connect_socks5(self, target_host: str, target_port: int) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.socks_host, self.socks_port), timeout=15.0
        )
        try:
            # Greeting: SOCKS5, 2 methods (no-auth, user/pass) or user/pass
            if self.username:
                writer.write(b"\x05\x02\x00\x02")
            else:
                writer.write(b"\x05\x01\x00")
            await writer.drain()

            ver, method = await asyncio.wait_for(reader.readexactly(2), timeout=10.0)
            if ver != 5:
                raise ConnectionError("Invalid SOCKS5 version")

            if method == 0x02:
                u = self.username.encode("utf-8")
                p = self.password.encode("utf-8")
                writer.write(bytes([0x01, len(u)]) + u + bytes([len(p)]) + p)
                await writer.drain()
                _, status = await asyncio.wait_for(reader.readexactly(2), timeout=10.0)
                if status != 0x00:
                    raise PermissionError("SOCKS5 账号密码认证失败")
            elif method != 0x00:
                raise ConnectionError(f"Unsupported SOCKS5 auth method: {method}")

            # CONNECT request using domain name (0x03) so DNS resolves on proxy side
            host_bytes = target_host.encode("utf-8")
            req = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack("!H", target_port)
            writer.write(req)
            await writer.drain()

            hdr = await asyncio.wait_for(reader.readexactly(4), timeout=15.0)
            if hdr[1] != 0x00:
                raise ConnectionError(f"SOCKS5 connect failed (code {hdr[1]})")
            atyp = hdr[3]
            if atyp == 1:
                await reader.readexactly(4 + 2)
            elif atyp == 3:
                dlen = (await reader.readexactly(1))[0]
                await reader.readexactly(dlen + 2)
            elif atyp == 4:
                await reader.readexactly(16 + 2)
            return reader, writer
        except Exception:
            writer.close()
            raise

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(16384)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_client(self, c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter) -> None:
        s_writer = None
        try:
            raw_hdr = await asyncio.wait_for(c_reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            first_line = raw_hdr.split(b"\r\n", 1)[0].decode("latin1")
            parts = first_line.split(" ")
            if len(parts) < 3:
                c_writer.close()
                return
            method, target, proto = parts[0], parts[1], parts[2]

            if method.upper() == "CONNECT":
                host, _, port_str = target.partition(":")
                port = int(port_str or "443")
                s_reader, s_writer = await self._connect_socks5(host, port)
                c_writer.write(f"{proto} 200 Connection Established\r\n\r\n".encode("latin1"))
                await c_writer.drain()
            else:
                parsed = urlparse(target)
                host = parsed.hostname or ""
                port = parsed.port or 80
                s_reader, s_writer = await self._connect_socks5(host, port)
                s_writer.write(raw_hdr)
                await s_writer.drain()

            await asyncio.gather(
                self._pipe(c_reader, s_writer),
                self._pipe(s_reader, c_writer),
                return_exceptions=True,
            )
        except Exception:
            try:
                c_writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                await c_writer.drain()
            except Exception:
                pass
        finally:
            try:
                c_writer.close()
            except Exception:
                pass
            if s_writer:
                try:
                    s_writer.close()
                except Exception:
                    pass


def _build_playwright_proxy(proxy_url: str) -> Tuple[Optional[Dict[str, Any]], Optional[_Socks5AuthHttpBridge]]:
    proxy_url = (proxy_url or "").strip()
    if not proxy_url:
        return None, None
    if "://" not in proxy_url:
        proxy_url = "http://" + proxy_url
    parsed = urlparse(proxy_url)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or ""
    port = parsed.port
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")

    if not host or not port:
        return {"server": proxy_url}, None

    if scheme in ("socks5", "socks5h") and (username or password):
        bridge = _Socks5AuthHttpBridge(host, port, username, password)
        return None, bridge

    cfg: Dict[str, Any] = {"server": f"{scheme}://{host}:{port}"}
    if username:
        cfg["username"] = username
    if password:
        cfg["password"] = password
    return cfg, None

# JS snippet to inspect flight cards, loading state, and transit-visa tags
# Works across both Ctrip domestic & international flight layouts
_EXTRACT_JS = """
() => {
  const bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
  const captchaKeywords = ['安全验证', '拖动滑块', '请完成验证', '人机验证', '行为验证', 'whaleguard', 'blockId'];
  const hasCaptcha = captchaKeywords.some(k => bodyText.toLowerCase().includes(k.toLowerCase()));

  const loadingKeywords = ['正在为您搜索', '正在实时搜索', '正在搜索更多', '更多低价航班加载中', '正在加载', 'Searching'];
  const hasLoadingText = loadingKeywords.some(k => bodyText.includes(k));
  const progressBar = document.querySelector(
    '.loading-bar, .search-loading, [class*="progress-bar"], [class*="loading-progress"], .flight-list-loading, [class*="ProgressBar"]'
  );
  const isLoading = hasLoadingText || Boolean(progressBar && progressBar.offsetParent !== null);

  function parseCardText(text) {
    if (!text) return null;
    // Extract price (e.g. ¥1280 or ￥1,280)
    const priceMatch = text.match(/[¥￥]\\s*([\\d,]{2,7})/);
    if (!priceMatch) return null;
    const price = parseInt(priceMatch[1].replace(/,/g, ''), 10);
    if (!price || price < 50 || price > 500000) return null;

    // Detect transit visa requirement without false positives on "无需过境签" / "免过境签"
    const cleaned = text
      .replace(/无需过境签/g, '')
      .replace(/免过境签/g, '')
      .replace(/免签过境/g, '')
      .replace(/不需要过境签/g, '');
    const requiresTransitVisa = /过境签|过境签证|需办理.*签证|需签证|transit\\s*visa/i.test(cleaned);

    const flightNoMatch = text.match(/\\b([A-Z0-9]{2}\\d{3,4})\\b/);
    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
    const airline = lines.length > 0 ? lines[0].slice(0, 28) : '';

    return {
      price,
      airline,
      flight_no: flightNoMatch ? flightNoMatch[1] : '',
      transit_visa: requiresTransitVisa
    };
  }

  // 1) Try known Ctrip domestic & international flight card selectors
  const selectors = [
    '.flight-box',
    '.flight-item',
    '[class*="flight-item"]',
    '[class*="FlightItem"]',
    '[class*="flight-row"]',
    '[class*="flight_item"]',
    '[data-testid*="flight"]'
  ];
  let cards = [];
  for (const sel of selectors) {
    const found = Array.from(document.querySelectorAll(sel));
    if (found.length > 0) {
      cards = found;
      break;
    }
  }

  const flights = [];
  for (const card of cards) {
    const parsed = parseCardText((card.innerText || '').trim());
    if (parsed) flights.push(parsed);
  }

  // 2) Smart fallback for hashed/new international Ctrip layouts:
  //    Find price elements containing ¥/￥ whose ancestor card also has HH:MM flight times
  if (flights.length === 0) {
    const seen = new Set();
    const allEls = Array.from(document.querySelectorAll('span, div, dfn, strong, p'));
    for (const el of allEls) {
      if (el.children.length > 3) continue;
      const t = (el.innerText || '').trim();
      if (!/^[¥￥]\\s*[\\d,]{2,7}\\s*起?$/.test(t)) continue;

      // Walk up 2..7 levels to locate the flight card container
      let parent = el.parentElement;
      for (let depth = 0; depth < 7 && parent; depth++) {
        const pt = (parent.innerText || '').trim();
        if (pt.length > 35 && pt.length < 1200 && /\\b\\d{2}:\\d{2}\\b/.test(pt)) {
          if (!seen.has(parent)) {
            seen.add(parent);
            const parsed = parseCardText(pt);
            if (parsed) flights.push(parsed);
          }
          break;
        }
        parent = parent.parentElement;
      }
    }
  }

  return {
    hasCaptcha,
    isLoading,
    cardCount: cards.length || flights.length,
    title: document.title || '',
    url: location.href || '',
    flights
  };
}
"""


def _parse_cookie_string(cookie_str: str) -> List[Dict[str, Any]]:
    cookies: List[Dict[str, Any]] = []
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            cookies.append(
                {
                    "name": name,
                    "value": value,
                    "domain": ".ctrip.com",
                    "path": "/",
                }
            )
    return cookies


async def fetch_ctrip_via_browser(
    from_code: str,
    to_code: str,
    dates: List[str],
    include_transit_visa: bool = False,
    max_wait_seconds: int = 35,
    stable_seconds: int = 8,
    cookie: str = "",
    proxy: str = "",
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """
    Open Ctrip flight search page(s) in headless Chromium, wait for progressive
    supplier quotes to finish loading and stabilize, filter transit-visa flights
    if requested, and return the lowest price per date.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return (
            "error",
            "未安装 Playwright，请运行 pip install playwright && playwright install chromium，或在设置中切换为「快速日历 API 模式」",
            [],
        )

    # Cap browser date range scan to avoid overly long single-cycle runtimes
    scan_dates = dates[:10]
    max_wait_seconds = max(15, min(300, int(max_wait_seconds)))
    stable_seconds = max(3, min(120, int(stable_seconds)))

    records: List[Dict[str, Any]] = []
    filtered_out_total = 0

    async with _BROWSER_LOCK:
        proxy_cfg, socks_bridge = _build_playwright_proxy(proxy)
        try:
            if socks_bridge is not None:
                local_http_proxy = await socks_bridge.start()
                proxy_cfg = {"server": local_http_proxy}

            async with async_playwright() as p:
                launch_kwargs: Dict[str, Any] = {
                    "headless": True,
                    "args": [
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                }
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg

                browser = await p.chromium.launch(**launch_kwargs)
                try:
                    context = await browser.new_context(
                        viewport={"width": 1366, "height": 900},
                        locale="zh-CN",
                        timezone_id="Asia/Shanghai",
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                    )
                    if cookie.strip():
                        parsed_cookies = _parse_cookie_string(cookie)
                        if parsed_cookies:
                            await context.add_cookies(parsed_cookies)

                    page = await context.new_page()

                    for d_str in scan_dates:
                        url = (
                            f"https://flights.ctrip.com/online/list/"
                            f"oneway-{from_code.lower()}-{to_code.lower()}"
                            f"?depdate={d_str}&cabin=y_s_c_f&adult=1&child=0&infant=0"
                        )
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        except Exception as nav_exc:
                            logger.warning("Navigation failed for %s: %s", d_str, nav_exc)
                            continue

                        start_ts = time.monotonic()
                        sorted_lowest_once = False
                        best_seen_price: Optional[int] = None
                        best_valid: List[Dict[str, Any]] = []
                        latest_filtered_out = 0

                        # Wait the FULL max_wait_seconds (e.g. 60s or 100s) without exiting early.
                        # Click "低价优先" ONLY ONCE (never toggle it back to high->low!).
                        while (time.monotonic() - start_ts) < max_wait_seconds:
                            await asyncio.sleep(3.0)
                            elapsed_now = time.monotonic() - start_ts

                            if not sorted_lowest_once and elapsed_now >= 6:
                                try:
                                    sort_loc = page.locator("span:text-is('低价优先'), div:text-is('低价优先'), li:text-is('低价优先'), a:text-is('低价优先')").first
                                    if await sort_loc.count() > 0:
                                        await sort_loc.click(timeout=4000, force=True)
                                        sorted_lowest_once = True
                                        await asyncio.sleep(1.5)
                                except Exception:
                                    pass

                            try:
                                snap = await page.evaluate(_EXTRACT_JS)
                            except Exception:
                                continue

                            if snap.get("hasCaptcha"):
                                return (
                                    "rate_limited",
                                    "携程防火墙(WhaleGuard/安全验证)拦截了当前服务器IP，请在设置中配置住宅/国内代理或在本地网络运行",
                                    records,
                                )

                            raw_flights = snap.get("flights") or []
                            if include_transit_visa:
                                valid_flights = raw_flights
                                filtered_cnt = 0
                            else:
                                valid_flights = [f for f in raw_flights if not f.get("transit_visa")]
                                filtered_cnt = len(raw_flights) - len(valid_flights)

                            cur_min = min((f["price"] for f in valid_flights), default=None)
                            if cur_min is not None and (best_seen_price is None or cur_min < best_seen_price):
                                best_seen_price = cur_min
                                best_valid = valid_flights
                                latest_filtered_out = filtered_cnt
                            elif not best_valid and valid_flights:
                                best_valid = valid_flights
                                latest_filtered_out = filtered_cnt

                        # Full-page dynamic scroll sweep after wait completes so every virtualized card is scanned
                        all_swept: List[Dict[str, Any]] = list(best_valid)
                        try:
                            max_h = await page.evaluate("Math.min(document.body ? document.body.scrollHeight : 4000, 9000)")
                            positions = list(range(0, max(3600, int(max_h)) + 1, 750)) + [0]
                        except Exception:
                            positions = [0, 750, 1500, 2250, 3000, 3750, 4500, 0]

                        for scroll_y in positions[:14]:
                            try:
                                await page.evaluate(f"window.scrollTo(0, {scroll_y})")
                                await asyncio.sleep(0.7)
                                s_snap = await page.evaluate(_EXTRACT_JS)
                                raw_s = s_snap.get("flights") or []
                                if include_transit_visa:
                                    s_valid = raw_s
                                    s_filtered = 0
                                else:
                                    s_valid = [f for f in raw_s if not f.get("transit_visa")]
                                    s_filtered = len(raw_s) - len(s_valid)
                                latest_filtered_out = max(latest_filtered_out, s_filtered)
                                all_swept.extend(s_valid)
                            except Exception:
                                pass

                        if all_swept:
                            best_valid = all_swept

                        filtered_out_total += latest_filtered_out
                        if best_valid:
                            best_valid.sort(key=lambda x: x["price"])
                            cheapest = best_valid[0]
                            direct_book_url = ""
                            cookie_expired = False

                            # Best-effort: click "订票" on the cheapest valid card, then click the 1st "预订"
                            # using real Playwright mouse clicks to capture the direct checkout page URL.
                            try:
                                target_price_val = int(cheapest["price"])
                                # Scroll through page if needed to locate the virtualized card with target_price_val
                                tagged = False
                                for find_y in (0, 750, 1500, 2250, 3000, 3750, 4500):
                                    await page.evaluate(f"window.scrollTo(0, {find_y})")
                                    await asyncio.sleep(0.4)
                                    tagged = await page.evaluate(
                                        """(targetPrice) => {
                                            document.querySelectorAll('[data-agy-target]').forEach(e => e.removeAttribute('data-agy-target'));
                                            function findCardByPrice() {
                                                const selectors = ['.flight-box', '.flight-item', '[class*="flight-item"]', '[class*="FlightItem"]', '[class*="flight-row"]'];
                                                for (const sel of selectors) {
                                                    const found = Array.from(document.querySelectorAll(sel));
                                                    for (const card of found) {
                                                        const m = (card.innerText || '').match(/[¥￥]\\s*([\\d,]{2,7})/);
                                                        if (m && parseInt(m[1].replace(/,/g, ''), 10) === targetPrice) {
                                                            return card;
                                                        }
                                                    }
                                                }
                                                const allEls = Array.from(document.querySelectorAll('span, div, dfn, strong, p'));
                                                for (const el of allEls) {
                                                    if (el.children.length > 3) continue;
                                                    const t = (el.innerText || '').trim();
                                                    const m = t.match(/^[¥￥]\\s*([\\d,]{2,7})\\s*起?$/);
                                                    if (!m || parseInt(m[1].replace(/,/g, ''), 10) !== targetPrice) continue;
                                                    let parent = el.parentElement;
                                                    for (let depth = 0; depth < 7 && parent; depth++) {
                                                        const pt = (parent.innerText || '').trim();
                                                        if (pt.length > 35 && pt.length < 1500 && /\\b\\d{2}:\\d{2}\\b/.test(pt)) {
                                                            return parent;
                                                        }
                                                        parent = parent.parentElement;
                                                    }
                                                }
                                                return null;
                                            }

                                            const card = findCardByPrice();
                                            if (!card) return false;
                                            const btns = Array.from(card.querySelectorAll('button, span, div, a'));
                                            const expandBtn = btns.find(b => {
                                                if (b.children.length > 3) return false;
                                                const t = (b.innerText || '').trim();
                                                return t === '订票' || (t.includes('订票') && t.length <= 8);
                                            });
                                            if (expandBtn) {
                                                expandBtn.setAttribute('data-agy-target', 'expand');
                                                return true;
                                            }
                                            return false;
                                        }""",
                                        target_price_val,
                                    )
                                    if tagged:
                                        break
                                expanded = False
                                if tagged:
                                    loc = page.locator('[data-agy-target="expand"]').first
                                    await loc.scroll_into_view_if_needed(timeout=4000)
                                    await loc.click(timeout=5000, force=True)
                                    expanded = True

                                if expanded:
                                    await asyncio.sleep(2.0)
                                    pages_before = list(context.pages)
                                    orig_url = page.url
                                    book_loc = page.locator("button:has-text('预订'), a:has-text('预订'), div:text-is('预订'), span:text-is('预订')").first
                                    if await book_loc.count() > 0:
                                        await book_loc.scroll_into_view_if_needed(timeout=4000)
                                        await book_loc.click(timeout=5000, force=True)
                                        for _ in range(16):
                                            await asyncio.sleep(0.5)
                                            if len(context.pages) > len(pages_before):
                                                new_page = context.pages[-1]
                                                try:
                                                    await new_page.wait_for_load_state("domcontentloaded", timeout=5000)
                                                except Exception:
                                                    pass
                                                cand = (new_page.url or "").strip()
                                                if cand and cand != "about:blank" and "list/oneway" not in cand.lower() and "login" not in cand.lower():
                                                    direct_book_url = cand
                                                await new_page.close()
                                                break
                                            cur_u = (page.url or "").strip()
                                            if cur_u != orig_url and "list/oneway" not in cur_u.lower() and "login" not in cur_u.lower():
                                                direct_book_url = cur_u
                                                break
                                        # Check if Ctrip popped up the login modal / redirected to login
                                        if not direct_book_url and cookie.strip():
                                            try:
                                                has_login_modal = await page.evaluate(
                                                    """() => {
                                                        const t = (document.body && document.body.innerText) ? document.body.innerText : '';
                                                        return t.includes('账号密码登录') || t.includes('扫码登录') || t.includes('验证码登录');
                                                    }"""
                                                )
                                                if has_login_modal or "login" in (page.url or "").lower():
                                                    cookie_expired = True
                                            except Exception:
                                                pass
                                logger.info(
                                    "Direct booking capture: tagged=%s, expanded=%s, cookie_expired=%s, url=%s",
                                    tagged,
                                    expanded,
                                    cookie_expired,
                                    direct_book_url[:100] if direct_book_url else "(none)",
                                )
                            except Exception as book_exc:
                                logger.info("Direct booking URL capture skipped: %s", book_exc)

                            records.append(
                                {
                                    "flight_date": d_str,
                                    "price": int(cheapest["price"]),
                                    "airline": cheapest.get("airline", ""),
                                    "flight_no": cheapest.get("flight_no", ""),
                                    "transit_visa": bool(cheapest.get("transit_visa", False)),
                                    "book_url": direct_book_url,
                                    "cookie_expired": cookie_expired,
                                    "source": "ctrip_browser",
                                }
                            )
                finally:
                    await browser.close()
        except Exception as exc:
            logger.exception("Browser fetcher failed")
            return "error", f"浏览器抓取异常: {exc}", []
        finally:
            if socks_bridge is not None:
                await socks_bridge.stop()

    if not records:
        extra = f"（已过滤 {filtered_out_total} 个需过境签航班）" if filtered_out_total > 0 else "（可能当日无航班、或服务器IP访问携程需配置Cookie/代理）"
        return (
            "empty",
            f"浏览器等待刷新完成但未获取到符合条件的机票{extra}",
            [],
        )

    records.sort(key=lambda x: x["price"])
    visa_note = "含过境签" if include_transit_visa else f"已排除过境签(过滤{filtered_out_total}班)"
    return (
        "ok",
        f"浏览器等待刷新完成，获取 {len(records)} 天低价，最低 ¥{records[0]['price']}（{visa_note}）",
        records,
    )
