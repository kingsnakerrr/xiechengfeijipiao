"""
Ctrip (携程) low-price flight fetcher.
Uses Ctrip's low-price calendar endpoints with optional user-supplied cookie/proxy.
Includes a built-in demo mode for testing alerts without hitting live endpoints.
"""

import hashlib
import logging
import random
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("ctrip_fetcher")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://flights.ctrip.com/",
    "Origin": "https://flights.ctrip.com",
}


def build_ctrip_booking_url(from_code: str, to_code: str, flight_date: str) -> str:
    return (
        f"https://flights.ctrip.com/online/list/oneway-{from_code.lower()}-{to_code.lower()}"
        f"?depdate={flight_date}&cabin=y_s_c_f&adult=1&child=0&infant=0"
    )


def _iter_dates(start_str: str, end_str: str) -> List[str]:
    d1 = date.fromisoformat(start_str)
    d2 = date.fromisoformat(end_str)
    if d2 < d1:
        d1, d2 = d2, d1
    # Cap at 90 days to avoid excessive range processing
    if (d2 - d1).days > 90:
        d2 = d1 + timedelta(days=90)
    res = []
    cur = d1
    while cur <= d2:
        res.append(cur.isoformat())
        cur += timedelta(days=1)
    return res


def _normalize_date_key(raw: str) -> Optional[str]:
    raw = str(raw).strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return raw
    return None


def _simulate_prices(
    from_code: str,
    to_code: str,
    start_date: str,
    end_date: str,
    include_transit_visa: bool = False,
) -> List[Dict[str, Any]]:
    dates = _iter_dates(start_date, end_date)
    airlines = ["中国国航", "东方航空", "南方航空", "海南航空", "春秋航空", "吉祥航空"]
    results: List[Dict[str, Any]] = []
    seed_base = int(hashlib.md5(f"{from_code}-{to_code}".encode()).hexdigest()[:8], 16)
    for idx, d_str in enumerate(dates):
        rng = random.Random(seed_base + idx + int(datetime.now().timestamp() // 60))
        # Simulate both a transit-visa flight (often cheaper) and a visa-free flight
        visa_free_price = rng.randint(360, 1180)
        transit_visa_price = max(180, visa_free_price - rng.randint(60, 220))
        if include_transit_visa and transit_visa_price < visa_free_price:
            chosen_price = transit_visa_price
            requires_visa = True
        else:
            chosen_price = visa_free_price
            requires_visa = False
        results.append(
            {
                "flight_date": d_str,
                "price": chosen_price,
                "airline": rng.choice(airlines),
                "flight_no": f"SIM{rng.randint(1000, 9999)}",
                "transit_visa": requires_visa,
                "source": "demo",
            }
        )
    results.sort(key=lambda x: x["price"])
    return results


async def fetch_ctrip_lowest_prices(
    from_code: str,
    to_code: str,
    start_date: str,
    end_date: str,
    cookie: str = "",
    proxy: str = "",
    demo_mode: bool = False,
    fetch_engine: str = "browser",
    include_transit_visa: bool = False,
    browser_max_wait_seconds: int = 35,
    browser_stable_seconds: int = 8,
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """
    Fetch lowest flight prices for a single date or date range from Ctrip.

    Returns:
        (status, message, records)
        status: 'ok' | 'empty' | 'rate_limited' | 'error'
        records: list of dicts with keys flight_date, price, airline, flight_no, transit_visa, source
    """
    from_code = from_code.strip().upper()
    to_code = to_code.strip().upper()
    date_list = _iter_dates(start_date, end_date)
    target_dates = set(date_list)

    if demo_mode:
        records = _simulate_prices(
            from_code, to_code, start_date, end_date, include_transit_visa=include_transit_visa
        )
        visa_label = "含过境签" if include_transit_visa else "不含过境签"
        return "ok", f"模拟模式（{visa_label}）：获取到 {len(records)} 天低价数据", records

    if fetch_engine == "browser":
        from .browser_fetcher import fetch_ctrip_via_browser

        return await fetch_ctrip_via_browser(
            from_code=from_code,
            to_code=to_code,
            dates=date_list,
            include_transit_visa=include_transit_visa,
            max_wait_seconds=browser_max_wait_seconds,
            stable_seconds=browser_stable_seconds,
            cookie=cookie,
            proxy=proxy,
        )

    headers = dict(DEFAULT_HEADERS)
    if cookie.strip():
        headers["Cookie"] = cookie.strip()

    client_kwargs: Dict[str, Any] = {
        "headers": headers,
        "timeout": httpx.Timeout(20.0, connect=10.0),
        "follow_redirects": True,
    }
    if proxy.strip():
        client_kwargs["proxy"] = proxy.strip()

    records: List[Dict[str, Any]] = []

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            # 1) Primary Ctrip low-price calendar endpoint
            url = "https://flights.ctrip.com/itinerary/api/12808/lowestPrice"
            params = {
                "flightWay": "Oneway",
                "dcity": from_code,
                "acity": to_code,
                "direct": "false",
                "army": "false",
            }
            resp = await client.get(url, params=params)

            if resp.status_code in (403, 429):
                return (
                    "rate_limited",
                    f"携程接口触发频率限制或访问受限 (HTTP {resp.status_code})，可在设置中配置代理/Cookie 或调大刷新间隔",
                    [],
                )

            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except Exception:
                    return (
                        "rate_limited",
                        "携程返回非 JSON 响应（可能触发风控验证），请稍后重试或配置 Cookie/代理",
                        [],
                    )

                data = payload.get("data") or {}
                one_way_list = data.get("oneWayPrice") or []
                price_map: Dict[str, int] = {}

                if isinstance(one_way_list, list):
                    for item in one_way_list:
                        if isinstance(item, dict):
                            for k, v in item.items():
                                norm = _normalize_date_key(k)
                                if norm and norm in target_dates and isinstance(v, (int, float)) and v > 0:
                                    price_map[norm] = int(v)
                elif isinstance(one_way_list, dict):
                    for k, v in one_way_list.items():
                        norm = _normalize_date_key(k)
                        if norm and norm in target_dates and isinstance(v, (int, float)) and v > 0:
                            price_map[norm] = int(v)

                for d_str, price_val in sorted(price_map.items()):
                    records.append(
                        {
                            "flight_date": d_str,
                            "price": price_val,
                            "airline": "",
                            "flight_no": "",
                            "source": "ctrip",
                        }
                    )

            # 2) Fallback: mobile calendar API if primary returned no matching dates
            if not records:
                fallback_url = "https://m.ctrip.com/restapi/soa2/14022/getFlightCalendar"
                body = {
                    "dCity": from_code,
                    "aCity": to_code,
                    "startDate": start_date,
                    "endDate": end_date,
                    "flightWay": "Oneway",
                }
                fb_resp = await client.post(fallback_url, json=body)
                if fb_resp.status_code == 200:
                    try:
                        fb_json = fb_resp.json()
                        cal_list = (
                            fb_json.get("data", {}).get("calendarList")
                            or fb_json.get("calendarList")
                            or []
                        )
                        for entry in cal_list:
                            d_raw = entry.get("date") or entry.get("departDate") or ""
                            p_raw = entry.get("price") or entry.get("lowestPrice")
                            norm = _normalize_date_key(d_raw)
                            if norm and norm in target_dates and isinstance(p_raw, (int, float)) and p_raw > 0:
                                records.append(
                                    {
                                        "flight_date": norm,
                                        "price": int(p_raw),
                                        "airline": entry.get("airlineName", ""),
                                        "flight_no": entry.get("flightNo", ""),
                                        "source": "ctrip_mobile",
                                    }
                                )
                    except Exception:
                        pass

    except httpx.TimeoutException:
        return "error", "请求携程超时，请检查服务器网络或代理设置", []
    except httpx.HTTPError as exc:
        return "error", f"网络请求异常: {exc}", []
    except Exception as exc:
        logger.exception("Unexpected error fetching Ctrip prices")
        return "error", f"抓取异常: {exc}", []

    if not records:
        return (
            "empty",
            f"未查询到 {from_code}→{to_code} ({start_date}~{end_date}) 的低价数据（可能无直飞/日期过远或接口限流）",
            [],
        )

    records.sort(key=lambda x: x["price"])
    return "ok", f"成功获取 {len(records)} 天低价，最低 ¥{records[0]['price']}", records
