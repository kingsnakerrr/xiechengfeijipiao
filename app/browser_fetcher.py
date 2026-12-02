"""
Playwright-based Ctrip flight fetcher with:
1. Progressive-load waiting (waits for Ctrip's streaming supplier quotes to finish
   and prices to stabilize before reading the lowest fare).
2. Transit-visa filtering (excludes flights requiring a transit visa by default,
   with an option to include them).
"""

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("browser_fetcher")

# Serialize Chromium launches so small VPS instances never OOM
_BROWSER_LOCK = asyncio.Lock()

# JS snippet to inspect flight cards, loading state, and transit-visa tags
_EXTRACT_JS = """
() => {
  const bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';
  const captchaKeywords = ['安全验证', '拖动滑块', '请完成验证', '人机验证', '行为验证'];
  const hasCaptcha = captchaKeywords.some(k => bodyText.includes(k));

  const loadingKeywords = ['正在为您搜索', '正在实时搜索', '正在搜索更多', '更多低价航班加载中', '正在加载'];
  const hasLoadingText = loadingKeywords.some(k => bodyText.includes(k));
  const progressBar = document.querySelector(
    '.loading-bar, .search-loading, [class*="progress-bar"], [class*="loading-progress"], .flight-list-loading'
  );
  const isLoading = hasLoadingText || Boolean(progressBar && progressBar.offsetParent !== null);

  // Locate flight item cards across Ctrip domestic & international layouts
  const selectors = [
    '.flight-box',
    '.flight-item',
    '[class*="flight-item"]',
    '[class*="FlightItem"]',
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
    const text = (card.innerText || '').trim();
    if (!text) continue;

    // Extract price (e.g. ¥1280 or ￥1,280)
    const priceMatch = text.match(/[¥￥]\\s*([\\d,]{2,7})/);
    if (!priceMatch) continue;
    const price = parseInt(priceMatch[1].replace(/,/g, ''), 10);
    if (!price || price < 50 || price > 500000) continue;

    // Detect transit visa requirement without false positives on "无需过境签" / "免过境签"
    const cleaned = text
      .replace(/无需过境签/g, '')
      .replace(/免过境签/g, '')
      .replace(/免签过境/g, '')
      .replace(/不需要过境签/g, '');
    const requiresTransitVisa = /过境签|过境签证|需办理.*签证|需签证|transit\\s*visa/i.test(cleaned);

    // Best-effort airline & flight number extraction
    const flightNoMatch = text.match(/\\b([A-Z0-9]{2}\\d{3,4})\\b/);
    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
    const airline = lines.length > 0 ? lines[0].slice(0, 24) : '';

    flights.push({
      price,
      airline,
      flight_no: flightNoMatch ? flightNoMatch[1] : '',
      transit_visa: requiresTransitVisa
    });
  }

  return {
    hasCaptcha,
    isLoading,
    cardCount: cards.length,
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
    max_wait_seconds = max(10, min(120, int(max_wait_seconds)))
    stable_seconds = max(3, min(30, int(stable_seconds)))

    records: List[Dict[str, Any]] = []
    filtered_out_total = 0

    async with _BROWSER_LOCK:
        try:
            async with async_playwright() as p:
                launch_kwargs: Dict[str, Any] = {
                    "headless": True,
                    "args": [
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                }
                if proxy.strip():
                    launch_kwargs["proxy"] = {"server": proxy.strip()}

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
                        last_change_ts = start_ts
                        best_seen_price: Optional[int] = None
                        best_seen_count = 0
                        latest_valid: List[Dict[str, Any]] = []
                        latest_filtered_out = 0

                        # Poll until progressive refresh settles or max_wait_seconds elapses
                        while (time.monotonic() - start_ts) < max_wait_seconds:
                            await asyncio.sleep(2.0)
                            try:
                                snap = await page.evaluate(_EXTRACT_JS)
                            except Exception:
                                continue

                            if snap.get("hasCaptcha"):
                                return (
                                    "rate_limited",
                                    "携程页面弹出安全验证，已停止本次抓取（请稍后重试或配置有效 Cookie/代理）",
                                    records,
                                )

                            raw_flights = snap.get("flights") or []
                            if include_transit_visa:
                                valid_flights = raw_flights
                                filtered_cnt = 0
                            else:
                                valid_flights = [f for f in raw_flights if not f.get("transit_visa")]
                                filtered_cnt = len(raw_flights) - len(valid_flights)

                            latest_valid = valid_flights
                            latest_filtered_out = filtered_cnt

                            cur_count = len(valid_flights)
                            cur_min = min((f["price"] for f in valid_flights), default=None)

                            # Reset stability timer whenever new flights arrive or a lower price appears
                            if cur_count > best_seen_count or (
                                cur_min is not None and (best_seen_price is None or cur_min < best_seen_price)
                            ):
                                best_seen_count = max(best_seen_count, cur_count)
                                if cur_min is not None:
                                    best_seen_price = (
                                        cur_min if best_seen_price is None else min(best_seen_price, cur_min)
                                    )
                                last_change_ts = time.monotonic()

                            elapsed_since_change = time.monotonic() - last_change_ts
                            is_loading = bool(snap.get("isLoading"))

                            if cur_min is not None and not is_loading and elapsed_since_change >= stable_seconds:
                                logger.info(
                                    "Ctrip page settled for %s in %.1fs (min=¥%s, flights=%d)",
                                    d_str,
                                    time.monotonic() - start_ts,
                                    cur_min,
                                    cur_count,
                                )
                                break

                        filtered_out_total += latest_filtered_out
                        if latest_valid:
                            latest_valid.sort(key=lambda x: x["price"])
                            cheapest = latest_valid[0]
                            records.append(
                                {
                                    "flight_date": d_str,
                                    "price": int(cheapest["price"]),
                                    "airline": cheapest.get("airline", ""),
                                    "flight_no": cheapest.get("flight_no", ""),
                                    "transit_visa": bool(cheapest.get("transit_visa", False)),
                                    "source": "ctrip_browser",
                                }
                            )
                finally:
                    await browser.close()
        except Exception as exc:
            logger.exception("Browser fetcher failed")
            return "error", f"浏览器抓取异常: {exc}", []

    if not records:
        extra = f"（已过滤 {filtered_out_total} 个需过境签航班）" if filtered_out_total > 0 else ""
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
