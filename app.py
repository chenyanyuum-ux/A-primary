import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template


BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "data"
CACHE_FILE = CACHE_DIR / "a_share_cache.json"
INDUSTRY_CACHE_FILE = CACHE_DIR / "industry_map.json"
SEED_CACHE_FILE = BASE_DIR / "seed_cache.json"
INDUSTRY_SEED_FILE = BASE_DIR / "industry_seed.json"
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", "300"))
INDUSTRY_CACHE_TTL_SECONDS = int(os.environ.get("INDUSTRY_CACHE_TTL_SECONDS", "86400"))
SINA_WORKERS = int(os.environ.get("SINA_WORKERS", "8"))

app = Flask(__name__)
cache_lock = threading.Lock()
refresh_lock = threading.Lock()
refresh_state = {
    "running": False,
    "last_started_at_utc": None,
    "last_error": None,
}


def clean_number(value):
    if value in ("-", None, ""):
        return None
    try:
        number = float(value)
        if math.isfinite(number):
            return number
    except Exception:
        return None
    return None


def exchange_for(code):
    raw = str(code).lower()
    plain = raw.replace("sh", "").replace("sz", "").replace("bj", "")
    if raw.startswith("bj") or plain.startswith(("8", "4", "92")):
        return "北交所"
    if plain.startswith("688"):
        return "科创板"
    if plain.startswith(("300", "301")):
        return "创业板"
    if plain.startswith(("600", "601", "603", "605")):
        return "沪市主板"
    if plain.startswith(("000", "001", "002", "003")):
        return "深市主板"
    return "其他"


def score_stock(row):
    score = 50.0
    amount_m = row.get("amount_m")
    change_pct = row.get("change_pct")
    pe = row.get("pe")
    pb = row.get("pb")
    cap_b = row.get("market_cap_b")
    turnover = row.get("turnover_pct")
    high = row.get("high")
    low = row.get("low")
    prev_close = row.get("prev_close")

    if pe is not None and pe > 0:
        if pe <= 15:
            score += 10
        elif pe <= 35:
            score += 6
        elif pe > 80:
            score -= 8

    if pb is not None and pb > 0:
        if pb <= 2:
            score += 8
        elif pb <= 5:
            score += 3
        else:
            score -= 5

    if cap_b is not None:
        if cap_b >= 300:
            score += 7
        elif cap_b >= 50:
            score += 4
        elif cap_b < 10:
            score -= 5

    if amount_m is not None:
        if amount_m >= 1000:
            score += 12
        elif amount_m >= 300:
            score += 8
        elif amount_m >= 80:
            score += 4
        elif amount_m < 20:
            score -= 8

    if turnover is not None:
        if 0.5 <= turnover <= 8:
            score += 4
        elif turnover > 20:
            score -= 5

    if change_pct is not None:
        if 0 <= change_pct <= 5:
            score += 8
        elif 5 < change_pct <= 10:
            score += 4
        elif -3 <= change_pct < 0:
            score += 2
        elif change_pct < -6:
            score -= 8

    if high and low and prev_close:
        amplitude = (high - low) / prev_close * 100
        if 1 <= amplitude <= 8:
            score += 4
        elif amplitude > 15:
            score -= 5

    return max(0, min(100, round(score, 1)))


def fetch_industry_map():
    cached = load_industry_cache()
    if cached is not None:
        return cached

    try:
        import baostock as bs
    except Exception:
        return {}

    mapping = {}
    login = bs.login()
    if login.error_code != "0":
        return mapping
    try:
        rs = bs.query_stock_industry()
        while rs.error_code == "0" and rs.next():
            item = dict(zip(rs.fields, rs.get_row_data()))
            code = (item.get("code") or "").split(".")[-1]
            industry = item.get("industry") or ""
            if code and industry:
                mapping[code] = industry
    finally:
        bs.logout()
    save_industry_cache(mapping)
    return mapping


def load_industry_cache():
    payload = None
    if INDUSTRY_CACHE_FILE.exists():
        try:
            payload = json.loads(INDUSTRY_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            payload = None
    if payload is None and INDUSTRY_SEED_FILE.exists():
        try:
            payload = json.loads(INDUSTRY_SEED_FILE.read_text(encoding="utf-8"))
        except Exception:
            payload = None
    if payload is None:
        return None
    fetched_ts = payload.get("fetched_ts")
    if not fetched_ts or time.time() - fetched_ts > INDUSTRY_CACHE_TTL_SECONDS:
        return None
    return payload.get("mapping") or {}


def save_industry_cache(mapping):
    CACHE_DIR.mkdir(exist_ok=True)
    payload = {
        "fetched_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "fetched_ts": time.time(),
        "mapping": mapping,
    }
    INDUSTRY_CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def fetch_live_stocks():
    try:
        raw_rows = fetch_sina_rows_fast()
    except Exception:
        raw_rows = fetch_sina_rows_akshare_fallback()
    industry_map = fetch_industry_map()
    rows = []
    for item in raw_rows:
        raw_code = str(item.get("symbol") or item.get("代码") or "")
        code = str(item.get("code") or item.get("代码") or raw_code).lower().replace("sh", "").replace("sz", "").replace("bj", "")
        amount = clean_number(item.get("amount") if "amount" in item else item.get("成交额"))
        high = clean_number(item.get("high") if "high" in item else item.get("最高"))
        low = clean_number(item.get("low") if "low" in item else item.get("最低"))
        prev_close = clean_number(item.get("settlement") if "settlement" in item else item.get("昨收"))
        market_cap_raw = clean_number(item.get("mktcap"))
        float_cap_raw = clean_number(item.get("nmc"))
        row = {
            "code": code,
            "name": "" if (item.get("name") or item.get("名称")) is None else str(item.get("name") or item.get("名称")),
            "exchange": exchange_for(raw_code),
            "industry": industry_map.get(code, ""),
            "price": clean_number(item.get("trade") if "trade" in item else item.get("最新价")),
            "change_pct": clean_number(item.get("changepercent") if "changepercent" in item else item.get("涨跌幅")),
            "change_abs": clean_number(item.get("pricechange") if "pricechange" in item else item.get("涨跌额")),
            "open": clean_number(item.get("open") if "open" in item else item.get("今开")),
            "high": high,
            "low": low,
            "prev_close": prev_close,
            "volume": clean_number(item.get("volume") if "volume" in item else item.get("成交量")),
            "amount": amount,
            "amount_m": None if amount is None else amount / 1_000_000,
            "pe": clean_number(item.get("per")),
            "pb": clean_number(item.get("pb")),
            "market_cap_b": None if market_cap_raw is None else market_cap_raw / 10_000,
            "float_market_cap_b": None if float_cap_raw is None else float_cap_raw / 10_000,
            "turnover_pct": clean_number(item.get("turnoverratio")),
            "time": "" if (item.get("ticktime") or item.get("时间戳")) is None else str(item.get("ticktime") or item.get("时间戳")),
        }
        row["amplitude_pct"] = (
            None if not high or not low or not prev_close else (high - low) / prev_close * 100
        )
        row["score"] = score_stock(row)
        rows.append(row)
    return rows


def fetch_sina_rows_fast():
    from akshare.stock import stock_zh_a_sina as sina

    page_count = sina._get_zh_a_page_count()

    def fetch_page(page):
        payload = sina.zh_sina_a_stock_payload.copy()
        payload.update({"page": page})
        response = sina.requests.get(sina.zh_sina_a_stock_url, params=payload, timeout=20)
        response.raise_for_status()
        return sina.demjson.decode(response.text)

    results = []
    with ThreadPoolExecutor(max_workers=SINA_WORKERS) as executor:
        futures = {executor.submit(fetch_page, page): page for page in range(1, page_count + 1)}
        for future in as_completed(futures):
            results.extend(future.result())
    return results


def fetch_sina_rows_akshare_fallback():
    import akshare as ak

    df = ak.stock_zh_a_spot()
    return df.to_dict("records")


def load_cache():
    if not CACHE_FILE.exists():
        return None
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_seed_cache():
    if not SEED_CACHE_FILE.exists():
        return None
    try:
        return json.loads(SEED_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_cache(payload):
    CACHE_DIR.mkdir(exist_ok=True)
    CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def cache_is_fresh(payload):
    if not payload:
        return False
    fetched_ts = payload.get("fetched_ts")
    if not fetched_ts:
        return False
    return time.time() - fetched_ts <= CACHE_TTL_SECONDS


def build_payload(rows):
    return {
        "source": "Sina quote API via AkShare; industry via BaoStock",
        "fetched_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "fetched_ts": time.time(),
        "cache_ttl_seconds": CACHE_TTL_SECONDS,
        "cache_status": "refreshed",
        "cache_age_seconds": 0,
        "count": len(rows),
        "rows": rows,
    }


def mark_payload(payload, status):
    payload = dict(payload)
    payload["cache_status"] = status
    payload["cache_age_seconds"] = round(time.time() - payload.get("fetched_ts", time.time()))
    payload["refreshing"] = refresh_state["running"]
    payload["refresh_started_at_utc"] = refresh_state["last_started_at_utc"]
    payload["last_refresh_error"] = refresh_state["last_error"]
    return payload


def empty_loading_payload():
    return {
        "source": "Sina quote API via AkShare; industry via BaoStock",
        "fetched_at_utc": None,
        "fetched_ts": None,
        "cache_ttl_seconds": CACHE_TTL_SECONDS,
        "cache_status": "loading",
        "cache_age_seconds": None,
        "refreshing": refresh_state["running"],
        "refresh_started_at_utc": refresh_state["last_started_at_utc"],
        "last_refresh_error": refresh_state["last_error"],
        "count": 0,
        "rows": [],
    }


def refresh_cache_worker():
    global refresh_state
    try:
        rows = fetch_live_stocks()
        payload = build_payload(rows)
        with cache_lock:
            save_cache(payload)
        with refresh_lock:
            refresh_state["last_error"] = None
    except Exception as exc:
        with refresh_lock:
            refresh_state["last_error"] = str(exc)
    finally:
        with refresh_lock:
            refresh_state["running"] = False


def start_background_refresh():
    with refresh_lock:
        if refresh_state["running"]:
            return False
        refresh_state["running"] = True
        refresh_state["last_started_at_utc"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    thread = threading.Thread(target=refresh_cache_worker, daemon=True)
    thread.start()
    return True


def get_payload(force_refresh=False):
    cached = load_cache()
    if cached and not force_refresh and cache_is_fresh(cached):
        return mark_payload(cached, "fresh")

    if force_refresh:
        start_background_refresh()
    elif not refresh_state["running"]:
        start_background_refresh()

    if cached and cached.get("rows"):
        return mark_payload(cached, "stale_refreshing")

    seed = load_seed_cache()
    if seed and seed.get("rows"):
        return mark_payload(seed, "seed_refreshing")

    return empty_loading_payload()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/stocks")
def api_stocks():
    return jsonify(get_payload(force_refresh=False))


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    return jsonify(get_payload(force_refresh=True))


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="0.0.0.0", port=port, debug=True)
