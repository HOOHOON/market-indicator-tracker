import os
import sys
import json
import math
import html
import datetime
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

# 윈도우 콘솔 출력 한글 및 이모지 깨짐 방지
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

INST_GUBUN_CODES = {"1000", "2000", "3000", "3100", "4000", "5000", "6000", "7000"}
FOREIGN_GUBUN_CODES = {"9000", "9001"}


def http_get_json(url, headers=None, timeout=10):
    req_headers = dict(HEADERS)
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def parse_float(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", "").replace("+", "").strip()
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fmt_date_ymd(raw_date):
    s = str(raw_date).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def translate_to_ko(text):
    """영문 뉴스 제목을 한국어로 번역"""
    if not text:
        return ""
    try:
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t&q={urllib.parse.quote(text)}"
        data = http_get_json(url, timeout=6)
        return "".join([item[0] for item in data[0] if item[0]])
    except Exception:
        return text


def get_google_news(query, lang="ko", max_count=3):
    """구글 뉴스 RSS 수집 (한국어 직접 또는 영문 번역)"""
    articles = []
    try:
        q = urllib.parse.quote(query)
        if lang == "ko":
            url = f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"
        else:
            url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=8) as res:
            root = ET.fromstring(res.read())
            for item in root.findall(".//item")[:max_count]:
                raw_title = item.find("title").text if item.find("title") is not None else ""
                link = item.find("link").text if item.find("link") is not None else ""
                pub_date = item.find("pubDate").text if item.find("pubDate") is not None else ""
                parts = html.unescape(raw_title).rsplit(" - ", 1)
                clean_title = parts[0].strip()
                source = parts[1].strip() if len(parts) > 1 else ""
                if lang != "ko":
                    clean_title = translate_to_ko(clean_title)
                articles.append({
                    "title": clean_title,
                    "source": source,
                    "link": link,
                    "pub_date": pub_date[:16]
                })
    except Exception as e:
        print(f"뉴스 조회 실패 ({query}): {e}")
    return articles


# =============================================================================
# 1. 실시간 시계열 데이터 수집기 (Naver Stock API / Frankfurter / Binance)
# =============================================================================

def fetch_naver_chart(kind, code, start_ymd, end_ymd):
    """
    kind: 'domestic/index', 'domestic/item', 'foreign/index', 'foreign/item'
    Returns sorted list of {date, open, high, low, close, volume}
    """
    url = f"https://api.stock.naver.com/chart/{kind}/{urllib.parse.quote(code)}/day?startDateTime={start_ymd}0000&endDateTime={end_ymd}0000"
    rows = http_get_json(url, timeout=12)
    bars = []
    for r in rows or []:
        c = parse_float(r.get("closePrice"))
        if c is None or c <= 0:
            continue
        dt = fmt_date_ymd(r.get("localDate", ""))
        o = parse_float(r.get("openPrice")) or c
        h = parse_float(r.get("highPrice")) or max(o, c)
        l = parse_float(r.get("lowPrice")) or min(o, c)
        v = parse_float(r.get("accumulatedTradingVolume")) or 0.0
        bars.append({"date": dt, "open": o, "high": h, "low": l, "close": c, "volume": v})
    bars.sort(key=lambda x: x["date"])
    return dedup_bars(bars)


def fetch_naver_marketindex(category, code, pages=6, page_size=60):
    """네이버 시장지표(국채금리·원유·금·환율) 일별 시계열 수집"""
    bars = []
    for page in range(1, pages + 1):
        url = (
            f"https://m.stock.naver.com/front-api/marketIndex/prices"
            f"?category={urllib.parse.quote(category)}&reutersCode={urllib.parse.quote(code)}"
            f"&page={page}&pageSize={page_size}"
        )
        try:
            data = http_get_json(url, timeout=10)
        except Exception:
            break
        items = data.get("result") or []
        if not items:
            break
        for it in items:
            c = parse_float(it.get("closePrice"))
            if c is None:
                continue
            dt = fmt_date_ymd(it.get("localTradedAt", ""))
            if not dt or len(dt) < 10:
                continue
            bars.append({"date": dt, "open": c, "high": c, "low": c, "close": c, "volume": 0.0})
        if len(items) < page_size:
            break
    bars.sort(key=lambda x: x["date"])
    return dedup_bars(bars)


def fetch_frankfurter_fx(start_iso, end_iso):
    """Frankfurter(ECB) 다중 통화 일별 환율 1회 일괄 조회 (USD 기준 KRW/JPY/IDR/EUR)"""
    url = f"https://api.frankfurter.dev/v1/{start_iso}..{end_iso}?base=USD&symbols=KRW,JPY,IDR,EUR"
    data = http_get_json(url, timeout=12)
    rates_map = data.get("rates") or {}
    out = {"KRW": [], "JPY": [], "IDR": [], "EUR": []}
    for dt in sorted(rates_map.keys()):
        row = rates_map[dt]
        for cur in ("KRW", "JPY", "IDR"):
            val = parse_float(row.get(cur))
            if val is not None and val > 0:
                out[cur].append({"date": dt, "open": val, "high": val, "low": val, "close": val, "volume": 0.0})
        eur_val = parse_float(row.get("EUR"))
        if eur_val is not None and eur_val > 0:
            eurusd = round(1.0 / eur_val, 5)
            out["EUR"].append({"date": dt, "open": eurusd, "high": eurusd, "low": eurusd, "close": eurusd, "volume": 0.0})
    return out


def fetch_binance_btc(limit=1000):
    """바이낸스 BTC/USDT 일봉 시계열 (실패 시 코인베이스 폴백)"""
    try:
        url = f"https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1d&limit={limit}"
        rows = http_get_json(url, timeout=12)
        bars = []
        for r in rows:
            dt = datetime.datetime.fromtimestamp(int(r[0]) / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
            bars.append({
                "date": dt,
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
            })
        bars.sort(key=lambda x: x["date"])
        return dedup_bars(bars)
    except Exception:
        # Coinbase fallback (max 300 daily candles per call)
        url = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=86400"
        rows = http_get_json(url, timeout=12)
        bars = []
        for r in rows:
            dt = datetime.datetime.fromtimestamp(int(r[0]), tz=datetime.timezone.utc).strftime("%Y-%m-%d")
            bars.append({
                "date": dt,
                "low": float(r[1]),
                "high": float(r[2]),
                "open": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
            })
        bars.sort(key=lambda x: x["date"])
        return dedup_bars(bars)


def fetch_investor_flows(market_type="KOSPI", bizdate="", total_days=240):
    """
    네이버 증권 국내 시장 투자자별 일별 순매수 수집 (KRX 정규장 + NXT 애프터마켓 합산!).
    단위: 억원 (1조 = 10,000억)
    """
    headers = {**HEADERS, "Referer": "https://stock.naver.com/market/stock/kr/trend/trader"}

    def _fetch_trade_type(trade_type):
        by_date = {}
        page_size = 120
        for start_idx in range(0, total_days, page_size):
            url = (
                f"https://stock.naver.com/api/domestic/market/trend/daily"
                f"?tradeType={trade_type}&marketType={market_type}"
                f"&bizdate={bizdate}&startIdx={start_idx}&pageSize={page_size}"
            )
            try:
                data = http_get_json(url, headers=headers, timeout=10)
            except Exception as e:
                print(f"[수급 {market_type}/{trade_type}] startIdx={start_idx} 실패: {e}")
                break
            rows = data.get("content") or []
            if not rows:
                break
            for row in rows:
                dt = fmt_date_ymd(row.get("bizdate", ""))
                if not dt or len(dt) < 10:
                    continue
                foreign_won = 0.0
                retail_won = 0.0
                inst_won = 0.0
                for item in row.get("netAmounts") or []:
                    code = str(item.get("investorGubun", ""))
                    val = parse_float(item.get("diffValue")) or 0.0
                    if code in FOREIGN_GUBUN_CODES:
                        foreign_won += val
                    elif code == "8000":
                        retail_won += val
                    elif code in INST_GUBUN_CODES:
                        inst_won += val
                by_date[dt] = {
                    "foreign": round(foreign_won / 1e8, 1),
                    "retail": round(retail_won / 1e8, 1),
                    "inst": round(inst_won / 1e8, 1),
                }
            if len(rows) < page_size:
                break
        return by_date

    krx_map = _fetch_trade_type("KRX")
    nxt_map = _fetch_trade_type("NXT")

    all_dates = sorted(set(krx_map.keys()) | set(nxt_map.keys()))
    daily = []
    cum_f = 0.0
    cum_r = 0.0
    cum_i = 0.0
    for dt in all_dates:
        k = krx_map.get(dt, {"foreign": 0.0, "retail": 0.0, "inst": 0.0})
        n = nxt_map.get(dt, {"foreign": 0.0, "retail": 0.0, "inst": 0.0})
        cf = round(k["foreign"] + n["foreign"], 1)
        cr = round(k["retail"] + n["retail"], 1)
        ci = round(k["inst"] + n["inst"], 1)
        cum_f = round(cum_f + cf, 1)
        cum_r = round(cum_r + cr, 1)
        cum_i = round(cum_i + ci, 1)
        daily.append({
            "date": dt,
            "krx_foreign": k["foreign"],
            "krx_retail": k["retail"],
            "krx_inst": k["inst"],
            "nxt_foreign": n["foreign"],
            "nxt_retail": n["retail"],
            "nxt_inst": n["inst"],
            "foreign": cf,
            "retail": cr,
            "inst": ci,
            "cum_foreign": cum_f,
            "cum_retail": cum_r,
            "cum_inst": cum_i,
        })

    # 주간(ISO Week) 집계 + 외국인 4주 이동평균선(파란선)
    weekly_buckets = {}
    for row in daily:
        d_obj = datetime.date.fromisoformat(row["date"])
        iso_y, iso_w, _ = d_obj.isocalendar()
        wk_key = f"{iso_y}-W{iso_w:02d}"
        if wk_key not in weekly_buckets:
            weekly_buckets[wk_key] = {
                "week": wk_key,
                "date": row["date"],
                "days": 0,
                "foreign": 0.0,
                "retail": 0.0,
                "inst": 0.0,
                "krx_foreign": 0.0,
                "nxt_foreign": 0.0,
            }
        b = weekly_buckets[wk_key]
        b["date"] = row["date"]
        b["days"] += 1
        b["foreign"] = round(b["foreign"] + row["foreign"], 1)
        b["retail"] = round(b["retail"] + row["retail"], 1)
        b["inst"] = round(b["inst"] + row["inst"], 1)
        b["krx_foreign"] = round(b["krx_foreign"] + row["krx_foreign"], 1)
        b["nxt_foreign"] = round(b["nxt_foreign"] + row["nxt_foreign"], 1)

    weekly = [weekly_buckets[k] for k in sorted(weekly_buckets.keys())]
    f_vals = [w["foreign"] for w in weekly]
    ma4 = calc_sma(f_vals, 4)
    krx_ma4 = calc_sma([w["krx_foreign"] for w in weekly], 4)
    for idx, w in enumerate(weekly):
        w["foreign_ma4"] = round(ma4[idx], 1) if ma4[idx] is not None else None
        w["krx_foreign_ma4"] = round(krx_ma4[idx], 1) if krx_ma4[idx] is not None else None

    # 연속 순매수 / 순매도 일수 계산 (KRX+NXT 합산 기준)
    streak_days = 0
    if daily:
        last_sign = 1 if daily[-1]["foreign"] >= 0 else -1
        for row in reversed(daily):
            s = 1 if row["foreign"] >= 0 else -1
            if s == last_sign:
                streak_days += last_sign
            else:
                break

    latest_day = daily[-1] if daily else None
    latest_week = weekly[-1] if weekly else None
    prev_week = weekly[-2] if len(weekly) >= 2 else None
    above_ma4 = False
    if latest_week and latest_week.get("foreign_ma4") is not None:
        above_ma4 = latest_week["foreign"] > latest_week["foreign_ma4"]

    # 최근 5영업일 합산
    last5_foreign = round(sum(r["foreign"] for r in daily[-5:]), 1) if daily else 0.0
    last5_retail = round(sum(r["retail"] for r in daily[-5:]), 1) if daily else 0.0
    last5_inst = round(sum(r["inst"] for r in daily[-5:]), 1) if daily else 0.0

    # 알상무 최상의 수급 조합 체크: 외국인 순매수 + 개인 순매도
    ideal_combo = bool(latest_week and latest_week["foreign"] > 0 and latest_week["retail"] < 0)

    # 수급 차트 전용 1줄 해석 & 행동 방향
    wk_f = (latest_week or {}).get("foreign", 0.0)
    wk_ma4 = (latest_week or {}).get("foreign_ma4") or 0.0
    if above_ma4 and wk_f > 0:
        flow_comment = f"외국인 주간 순매수({wk_f/10000:+.2f}조)가 4주 이평선({wk_ma4/10000:+.2f}조) 상회{' + 개인 순매도(최상 수급)' if ideal_combo else ''}."
        flow_action = "숏·곱버스 뷰 즉시 철회 · 4주선 위 유지되는 동안 조정 시 분할매수 대응 (4주선 하향 이탈 시 비중 축소)."
    elif streak_days >= 3:
        flow_comment = f"외국인 {streak_days}영업일 연속 순매수(최근 5일 {last5_foreign/10000:+.2f}조)로 수급 개선 시도."
        flow_action = "4주 이평선 상향 돌파 및 5일 연속 순매수 달성 여부 주시 → 돌파 시 현금 20~30% 선투입 검토."
    elif wk_f < -30000:
        flow_comment = f"외국인 주간 대규모 순매도({wk_f/10000:+.2f}조) 및 4주 이평선 하회 — 수급 이탈 뚜렷."
        flow_action = "신규 매수 중단 · 반등 시 현금 비중 확대 및 외인 매도 진정(4주선 접근)까지 관망."
    else:
        flow_comment = f"외국인 주간 {wk_f/10000:+.2f}조(4주선 {wk_ma4/10000:+.2f}조)로 방향성 탐색 중."
        flow_action = "성급한 방향 베팅 자제 · 외인 4주선 상향 돌파 확인 후 진입."

    return {
        "market": market_type,
        "latest_day": latest_day,
        "latest_week": latest_week,
        "prev_week": prev_week,
        "streak_days": streak_days,
        "above_ma4": above_ma4,
        "ideal_combo": ideal_combo,
        "last5_foreign": last5_foreign,
        "last5_retail": last5_retail,
        "last5_inst": last5_inst,
        "comment": flow_comment,
        "action": flow_action,
        "daily": daily[-120:],
        "weekly": weekly[-52:],
    }


def dedup_bars(bars):
    seen = {}
    for b in bars:
        seen[b["date"]] = b
    return [seen[d] for d in sorted(seen.keys())]


def resample_weekly(daily_bars):
    """일봉 시계열을 주봉(ISO Week)으로 리샘플링"""
    buckets = {}
    for b in daily_bars:
        d_obj = datetime.date.fromisoformat(b["date"])
        iso_y, iso_w, _ = d_obj.isocalendar()
        key = f"{iso_y}-W{iso_w:02d}"
        if key not in buckets:
            buckets[key] = {
                "date": b["date"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
            }
        else:
            cur = buckets[key]
            cur["date"] = b["date"]
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
            cur["volume"] += b["volume"]
    return [buckets[k] for k in sorted(buckets.keys())]


# =============================================================================
# 2. 기술적 지표 계산 엔진 (볼린저밴드 · 이평선 · 일목구름대 · MACD)
# =============================================================================

def calc_sma(values, period):
    out = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    running = sum(values[:period])
    out[period - 1] = running / period
    for i in range(period, len(values)):
        running += values[i] - values[i - period]
        out[i] = running / period
    return out


def calc_ema(values, period):
    out = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for i in range(period, len(values)):
        ema = values[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_bollinger(values, period=20, mult=2.0):
    mid = calc_sma(values, period)
    upper = [None] * len(values)
    lower = [None] * len(values)
    for i in range(period - 1, len(values)):
        window = values[i - period + 1: i + 1]
        m = mid[i]
        var = sum((x - m) ** 2 for x in window) / period
        sd = math.sqrt(var)
        upper[i] = m + mult * sd
        lower[i] = m - mult * sd
    return upper, mid, lower


def calc_macd(values, fast=12, slow=26, signal_p=9):
    ema_f = calc_ema(values, fast)
    ema_s = calc_ema(values, slow)
    macd = [None] * len(values)
    valid_macd = []
    valid_idx = []
    for i in range(len(values)):
        if ema_f[i] is not None and ema_s[i] is not None:
            m = ema_f[i] - ema_s[i]
            macd[i] = m
            valid_macd.append(m)
            valid_idx.append(i)
    sig_raw = calc_ema(valid_macd, signal_p)
    signal = [None] * len(values)
    hist = [None] * len(values)
    for idx_pos, s_val in zip(valid_idx, sig_raw):
        if s_val is not None:
            signal[idx_pos] = s_val
            hist[idx_pos] = macd[idx_pos] - s_val
    return macd, signal, hist


def calc_ichimoku_cloud(bars, conv=9, base=26, span_b_p=52, disp=26):
    """알상무 공식 세팅: 전환선·기준선·후행스팬 제외, 구름대(선행스팬1·2)만 산출"""
    n = len(bars)
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    span_a = [None] * n
    span_b = [None] * n

    for i in range(n):
        src = i - disp
        if src < 0:
            continue
        if src >= base - 1:
            conv_val = (max(highs[src - conv + 1: src + 1]) + min(lows[src - conv + 1: src + 1])) / 2.0
            base_val = (max(highs[src - base + 1: src + 1]) + min(lows[src - base + 1: src + 1])) / 2.0
            span_a[i] = (conv_val + base_val) / 2.0
        if src >= span_b_p - 1:
            span_b[i] = (max(highs[src - span_b_p + 1: src + 1]) + min(lows[src - span_b_p + 1: src + 1])) / 2.0
    return span_a, span_b


def r_num(val, decimals=2):
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return None
    return round(float(val), decimals)


def build_series_payload(bars, decimals, max_bars):
    """일봉 또는 주봉에 모든 기술적 지표를 계산하고 최근 max_bars개로 슬라이싱"""
    closes = [b["close"] for b in bars]
    ma5 = calc_sma(closes, 5)
    ma10 = calc_sma(closes, 10)
    ma20 = calc_sma(closes, 20)
    ma60 = calc_sma(closes, 60)
    ma120 = calc_sma(closes, 120)
    bb_up, bb_mid, bb_low = calc_bollinger(closes, 20, 2.0)
    macd, macd_sig, macd_hist = calc_macd(closes, 12, 26, 9)
    span_a, span_b = calc_ichimoku_cloud(bars)

    d_prec = max(2, decimals)
    start_i = max(0, len(bars) - max_bars)
    sl = slice(start_i, len(bars))

    return {
        "dates": [b["date"] for b in bars[sl]],
        "close": [r_num(b["close"], decimals) for b in bars[sl]],
        "ma20": [r_num(v, d_prec) for v in ma20[sl]],
        "ma60": [r_num(v, d_prec) for v in ma60[sl]],
        "ma120": [r_num(v, d_prec) for v in ma120[sl]],
        "bb_upper": [r_num(v, d_prec) for v in bb_up[sl]],
        "bb_lower": [r_num(v, d_prec) for v in bb_low[sl]],
        "ichimoku_a": [r_num(v, d_prec) for v in span_a[sl]],
        "ichimoku_b": [r_num(v, d_prec) for v in span_b[sl]],
        "macd": [r_num(v, d_prec + 1) for v in macd[sl]],
        "macd_signal": [r_num(v, d_prec + 1) for v in macd_sig[sl]],
        "macd_hist": [r_num(v, d_prec + 1) for v in macd_hist[sl]],
    }, {
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60, "ma120": ma120,
        "bb_upper": bb_up, "bb_lower": bb_low,
        "span_a": span_a, "span_b": span_b,
        "macd": macd, "macd_sig": macd_sig, "macd_hist": macd_hist,
    }


# =============================================================================
# 3. 알상무 스타일 지표별 기술적 패턴 & 진단 엔진
# =============================================================================

def analyze_indicator(meta, daily_bars, weekly_bars, d_tech, w_tech, thresholds, ref_rates):
    ind_id = meta["id"]
    decimals = meta.get("decimals", 2)
    closes_d = [b["close"] for b in daily_bars]
    closes_w = [b["close"] for b in weekly_bars]

    last_price = closes_d[-1]
    prev_price = closes_d[-2] if len(closes_d) >= 2 else last_price
    chg_1d = last_price - prev_price
    chg_1d_pct = (chg_1d / prev_price * 100.0) if prev_price else 0.0

    # 1W (5 trading days ago), 1M (21 trading days ago), 3M (63 trading days ago)
    p_1w = closes_d[-6] if len(closes_d) >= 6 else closes_d[0]
    p_1m = closes_d[-22] if len(closes_d) >= 22 else closes_d[0]
    p_3m = closes_d[-64] if len(closes_d) >= 64 else closes_d[0]
    chg_1w_pct = ((last_price - p_1w) / p_1w * 100.0) if p_1w else 0.0
    chg_1m_pct = ((last_price - p_1m) / p_1m * 100.0) if p_1m else 0.0
    chg_3m_pct = ((last_price - p_3m) / p_3m * 100.0) if p_3m else 0.0

    # 52W High / Drawdown
    recent_252 = closes_d[-252:]
    high_52w = max(recent_252)
    low_52w = min(recent_252)
    dd_from_high = ((last_price - high_52w) / high_52w * 100.0) if high_52w else 0.0

    # Daily MA & 20D streak (20일선 3영업일 안착 룰)
    ma5_d = d_tech["ma5"][-1]
    ma10_d = d_tech["ma10"][-1]
    ma20_d = d_tech["ma20"][-1]
    ma60_d = d_tech["ma60"][-1]
    ma120_d = d_tech["ma120"][-1]

    ma20_streak = 0
    if ma20_d is not None:
        above_now = last_price >= ma20_d
        for i in range(len(closes_d) - 1, -1, -1):
            m = d_tech["ma20"][i]
            if m is None:
                break
            if (closes_d[i] >= m) == above_now:
                ma20_streak += (1 if above_now else -1)
            else:
                break

    # 5·10·20·60일선 밀집도 ("이평선 다 붙었다" → 3개월 방향 분기점)
    ma_convergence_pct = None
    if all(v is not None and v > 0 for v in (ma5_d, ma10_d, ma20_d, ma60_d)):
        vals = [ma5_d, ma10_d, ma20_d, ma60_d]
        ma_convergence_pct = (max(vals) - min(vals)) / last_price * 100.0

    # Weekly MA (20주선·60주선 레짐 & 이격도)
    ma20_w = w_tech["ma20"][-1] if w_tech["ma20"] else None
    ma60_w = w_tech["ma60"][-1] if w_tech["ma60"] else None
    ma120_w = w_tech["ma120"][-1] if w_tech["ma120"] else None

    above_60w = (last_price >= ma60_w) if ma60_w else None
    disparity_20w = ((last_price - ma20_w) / ma20_w * 100.0) if ma20_w else None
    disparity_20d = ((last_price - ma20_d) / ma20_d * 100.0) if ma20_d else None

    # Reverse alignment check (역배열: 60일 < 120일)
    reverse_aligned_d = bool(ma60_d and ma120_d and ma60_d < ma120_d)

    # Bollinger Band position & Upper Band Slope (알상무 핵심 판독법!)
    bb_up_d = d_tech["bb_upper"][-1]
    bb_lo_d = d_tech["bb_lower"][-1]
    bb_pos_d = None
    if bb_up_d is not None and bb_lo_d is not None and (bb_up_d - bb_lo_d) > 0:
        bb_pos_d = (last_price - bb_lo_d) / (bb_up_d - bb_lo_d) * 100.0

    bb_up_w_now = w_tech["bb_upper"][-1] if w_tech["bb_upper"] else None
    bb_up_w_prev = w_tech["bb_upper"][-3] if len(w_tech["bb_upper"]) >= 4 else None
    bb_lo_w_now = w_tech["bb_lower"][-1] if w_tech["bb_lower"] else None
    bb_lo_w_prev = w_tech["bb_lower"][-3] if len(w_tech["bb_lower"]) >= 4 else None

    bb_upper_expanding = False
    bb_contracting = False
    if bb_up_w_now and bb_up_w_prev and bb_lo_w_now and bb_lo_w_prev:
        if bb_up_w_now > bb_up_w_prev * 1.005 and last_price < (ma20_w or last_price):
            bb_upper_expanding = True
        bw_now = (bb_up_w_now - bb_lo_w_now) / last_price
        bw_prev = (bb_up_w_prev - bb_lo_w_prev) / last_price
        if bw_now < bw_prev * 0.96:
            bb_contracting = True

    # Ichimoku Cloud position (주봉 구름대 기준)
    sp_a_w = w_tech["span_a"][-1] if w_tech["span_a"] else None
    sp_b_w = w_tech["span_b"][-1] if w_tech["span_b"] else None
    cloud_pos = None
    if sp_a_w is not None and sp_b_w is not None:
        c_top = max(sp_a_w, sp_b_w)
        c_bot = min(sp_a_w, sp_b_w)
        if last_price > c_top:
            cloud_pos = "ABOVE"
        elif last_price < c_bot:
            cloud_pos = "BELOW"
        else:
            cloud_pos = "INSIDE"

    # MACD momentum
    macd_hist_d = d_tech["macd_hist"][-1]
    macd_hist_prev = d_tech["macd_hist"][-2] if len(d_tech["macd_hist"]) >= 2 else None
    macd_turning_up = bool(macd_hist_d is not None and macd_hist_prev is not None and macd_hist_d > macd_hist_prev)

    # Inside Bar (전 봉 갇힘 체크 - 주봉 기준)
    inside_bar_w = False
    if len(weekly_bars) >= 2:
        prev_w, cur_w = weekly_bars[-2], weekly_bars[-1]
        if cur_w["high"] <= prev_w["high"] and cur_w["low"] >= prev_w["low"] and (prev_w["high"] > prev_w["low"]):
            inside_bar_w = True

    # --- 알상무 스타일 지표별 맞춤 진단 & 배지·행동방향 생성 ---
    badges = []
    status = "NEUTRAL"  # BULL, NEUTRAL, WATCH, BEAR, ALERT
    comment = ""
    action = ""

    settle_days = int(thresholds.get("ma20_settle_days", 3))
    conv_lim = float(thresholds.get("ma_convergence_pct", 1.8))

    if ma_convergence_pct is not None and ma_convergence_pct <= conv_lim:
        badges.append(f"이평 초밀집({ma_convergence_pct:.1f}%)")

    # 지표별 특화 로직
    if ind_id in ("KOSPI", "KOSDAQ", "KOSDAQ150", "NASDAQ", "SP500", "NIKKEI", "SAMSUNG", "SKHYNIX", "SOX"):
        if ma20_streak >= settle_days:
            badges.append(f"20일선 {ma20_streak}일 안착")
        elif ma20_streak > 0:
            badges.append(f"20일선 돌파({ma20_streak}일)")
        elif ma20_streak <= -settle_days:
            badges.append(f"20일선 {abs(ma20_streak)}일 하회")

        if above_60w is True:
            badges.append("60주선 위(강세)")
        elif above_60w is False:
            badges.append("60주선 하회(약세)")

        if reverse_aligned_d:
            badges.append("60<120 역배열")
        if bb_upper_expanding:
            badges.append("볼밴 상단 확장(변동성↑)")
        elif bb_contracting:
            badges.append("볼밴 수축")
        if bb_pos_d is not None and bb_pos_d >= 88:
            badges.append("볼밴 상단 터치")
        elif bb_pos_d is not None and bb_pos_d <= 12:
            badges.append("볼밴 하단 이탈/근접")
        if inside_bar_w:
            badges.append("전봉 갇힘")

        # 상태 & 행동방향 판정
        if above_60w is True and ma20_streak >= settle_days and not reverse_aligned_d:
            status = "BULL"
            comment = f"60주선 위 강세 레짐 + 20일선 {ma20_streak}영업일 안착으로 추세 양호."
            action = "보유 홀딩 우위 · 20일선 이탈 전까지 추세 순응, 눌림목 분할 매수 유효."
        elif above_60w is False and ma20_streak >= 1:
            status = "WATCH"
            comment = f"60주선 아래(약세 레짐)이나 20일선 돌파({ma20_streak}일)로 단기 모멘텀 반등 진행."
            action = "추격 매수 금지 · 조정 시 분할매수하고 +5~8% 급등 시 분할 익절('48 48'), 60주선 돌파 여부 확인."
        elif reverse_aligned_d and ma20_streak >= 1:
            status = "WATCH"
            comment = f"60·120일 역배열(하락 추세) 속 단기 모멘텀 반등 구간."
            action = "단기 트레이딩만 허용 · 60일선 저항 부근 분할 익절 및 20일선 재이탈 시 손절/축소."
        elif above_60w is False and ma20_streak < 0:
            status = "BEAR"
            comment = f"60주선 및 20일선 동시 하회. 강세장이 아닌 약세·조정 구간."
            action = "성급한 저점 매수 자제 · 20일선 재돌파 또는 VIX 30+ 패닉 투매 전까지 현금 보유."
        elif ma20_streak >= settle_days:
            status = "BULL"
            comment = f"20일선 {ma20_streak}일 안착 + 단기 모멘텀 우위 유지 중."
            action = "20일선 지지선으로 설정해 보유 유지 · 이탈 시 비중 축소."
        else:
            status = "NEUTRAL"
            comment = f"20일선 부근 방향성 탐색 구간 (주간 {chg_1w_pct:+.1f}%)."
            action = "관망 · 20일선 3영업일 안착 확인 후 진입."

        # 종목별 특화 행동방향 보강
        if ind_id == "SAMSUNG":
            box_top = thresholds.get("samsung_box_top", 200000)
            if last_price >= box_top:
                comment += f" 기준선({box_top:,.0f}원) 상단 돌파/도달."
                action = f"{box_top:,.0f}원 이상 구간은 추격 매수보다 역추세 분할 익절 검토 (20일선 지지 확인)."
            else:
                comment += f" 기준선({box_top:,.0f}원) 하회 박스권."
                action = f"{box_top:,.0f}원 하단 음봉 분할매수 → {box_top:,.0f}원 근접 시 분할 차익실현."
        elif ind_id == "SKHYNIX":
            dip_buy = thresholds.get("skhynix_dip_buy", 1000000)
            if last_price < dip_buy:
                badges.append("100만 하회")
                action = f"핵심 지지({dip_buy:,.0f}원) 하회 — 급락 분할매수 대기 구간 (단, SOX·오라클 안정 확인 병행)."
            else:
                action = "반도체 탄력 주도주 — 20일선 위 보유 유지, 볼밴 상단 과열 시 일부 익절로 평단 방어."
        elif ind_id == "NIKKEI":
            action = "60일선·주봉 구름대 돌파 여부 주시 · 소프트뱅크 약세 동반 시 일본 증시 회피."
        elif ind_id == "SOX" and bb_upper_expanding:
            comment += " 주봉 볼밴 상단이 위로 벌어져 변동성 확대 중."
            action = "추가 변동성 경계 · 국내 반도체 비중 과다 추격 자제."

    elif ind_id == "USDKRW":
        low_b = thresholds.get("usdkrw_break_low", 1320.0)
        high_b = thresholds.get("usdkrw_break_high", 1365.0)
        if last_price <= low_b:
            status = "BULL"
            badges.append(f"{low_b:,.0f}원 하향 돌파")
            comment = f"{low_b:,.0f}원 하향 이탈 — 원화 강세 전환(외국인 수급 우호 환경)."
            action = "달러 롱 뷰 폐기 · 국내 주식(코스피·반도체) 비중 유지/조정 매수 우호 신호로 활용."
        elif last_price >= high_b:
            status = "ALERT"
            badges.append(f"{high_b:,.0f}원 돌파 경보")
            comment = f"{high_b:,.0f}원 상향 안착 — 달러 강세 압력 확대(상단 개방)."
            action = "외국인 이탈 경계 · 국내 주식 신규 매수 축소, 달러/초단기채 현금 비중 방어."
        else:
            status = "WATCH" if (ma_convergence_pct and ma_convergence_pct <= conv_lim) else "NEUTRAL"
            if ma_convergence_pct and ma_convergence_pct <= conv_lim:
                comment = f"5·10·20·60일선 초밀집({ma_convergence_pct:.1f}%) — 곧 잡히는 방향이 3개월 지속될 분기점."
                action = f"{low_b:,.0f}원 하향 이탈 시 국내 주식 비중 확대, {high_b:,.0f}원 돌파 시 방어 전환 대기."
            else:
                comment = f"{low_b:,.0f}~{high_b:,.0f}원 중립 레인지 내 등락 중 (주간 {chg_1w_pct:+.2f}%)."
                action = "환율 중립 — 방향 이탈 전까지 주식 수급(외인 4주선) 중심으로 대응."

    elif ind_id == "US10Y":
        warn = thresholds.get("us10y_warn", 5.0)
        ext = thresholds.get("us10y_extreme", 5.4)
        if last_price >= ext:
            status = "ALERT"
            badges.append(f"{ext:.1f}% 초고금리")
            comment = f"미 10년물 {last_price:.2f}% — 극단적 고금리 구간 진입."
            action = "장기채·성장주 변동성 초경계 · 현금(초단기채) 비중 확대 및 저점 분할 대기."
        elif last_price >= warn:
            status = "WATCH"
            badges.append(f"{warn:.1f}% 돌파")
            comment = f"미 10년물 {last_price:.2f}%로 {warn:.1f}% 상회 — FOMC 매파 선반영(상단 {ext:.1f}% 주의)."
            action = "장기채 ETF(듀레이션 7~8배) 익절/축소 · 성장주 추격 매수 자제."
        elif ma20_w and last_price > ma20_w:
            status = "WATCH"
            badges.append("20주선 상회")
            comment = f"20주선({ma20_w:.2f}%) 지지 반등 흐름."
            action = "금리 상승 재개 경계 · 주식은 분할 접근, 장기채 매수 보류."
        else:
            status = "BULL"
            badges.append("20주선 하회 안정")
            comment = f"미 10년물 {last_price:.2f}%로 20주선 하회 안정 흐름."
            action = "금리 부담 완화 · 기술주·성장주 보유 유지 우호."

    elif ind_id == "US2Y":
        ffr = ref_rates.get("us_ffr_upper", 4.0)
        spread = last_price - ffr
        if last_price < ffr:
            status = "BULL"
            badges.append("2Y < 기준금리(롱 조건)")
            comment = f"미 2년물({last_price:.2f}%) < 연준 기준금리({ffr:.2f}%) 도달 — 본격 롱 전환 공식 충족."
            action = "채권 → 주식 순차 비중 확대 구간 (연준 피벗·유동성 회복 기대)."
        else:
            status = "WATCH"
            badges.append(f"기준금리 +{spread:.2f}%p")
            comment = f"미 2년물({last_price:.2f}%)이 기준금리({ffr:.2f}%) 상회 — 본격 피벗 미도달."
            action = "공격적 풀매수 보류 · 2년물이 기준금리 아래로 내려올 때까지 분할·선별 대응."

    elif ind_id == "KR3Y":
        if ma20_w and last_price < ma20_w:
            status = "NEUTRAL"
            badges.append("20주선 하회 횡보")
            comment = f"한국 3년물 {last_price:.2f}%로 20주선({ma20_w:.2f}%) 하회 — 미국 금리와 디커플링."
            action = "국내 성장 둔화 선반영 체크 · 내수주보다 수출/수급 주도주 중심 선별."
        else:
            status = "WATCH"
            badges.append("20주선 상회")
            comment = f"한국 3년물 {last_price:.2f}%로 20주선 상회 — 금리 상승 압력 점검."
            action = "국내 채권 비중 축소 · 고부채/레버리지 종목 회피."

    elif ind_id == "JP30Y":
        if ma20_w:
            disp_abs = abs((last_price - ma20_w) / ma20_w * 100.0)
            if disp_abs <= 3.5:
                status = "BULL"
                badges.append("20주선 수평 안정")
                comment = f"일본 30년물 {last_price:.2f}% — 20주선({ma20_w:.2f}%) 부근 횡보 안정(최선의 흐름)."
                action = "일본 금리 발작 진정 — 현 포지션 유지 (향후 20주선 하향 추세 전환 시 주식 약세 경보)."
            elif last_price < ma20_w * 0.965:
                status = "ALERT"
                badges.append("20주선 하향 이탈")
                comment = f"일본 30년물 {last_price:.2f}%로 20주선 하향 이탈 — 안전자산 도피·경기둔화 신호."
                action = "주식 강세장 종료 가능성 경계 · 위험자산 비중 축소 및 현금 확보."
            else:
                status = "WATCH"
                badges.append("금리 상승 재개")
                comment = f"일본 30년물 {last_price:.2f}%로 20주선 상단 이격 확대 — 엔캐리 변동성 주의."
                action = "글로벌 채권 변동성 확대 경계 · 레버리지 축소."

    elif ind_id == "WTI":
        wti_w = thresholds.get("wti_warn", 87.0)
        above_120 = bool(ma120_d and last_price >= ma120_d)
        if last_price >= wti_w or above_120:
            status = "WATCH"
            badges.append("120일선/물가 경계")
            comment = f"WTI ${last_price:.2f} — 120일선({ma120_d:.1f}달러) 부근·상회로 물가 하방 경직성 자극."
            action = "인플레 재자극 경계 · 금리 동반 상승 시 성장주 추격 매수 자제."
        else:
            status = "BULL"
            badges.append("120일선 하회 안정")
            comment = f"WTI ${last_price:.2f} — 120일선 하회 안정세 (인플레 둔화 우호)."
            action = "유가 발 물가 쇼크 없음 — 현 장세 핵심 동력(수급·AI)에 집중."

    elif ind_id == "USDJPY":
        jpy_w = thresholds.get("usdjpy_warn", 158.0)
        if last_price >= jpy_w:
            status = "ALERT"
            badges.append(f"{jpy_w:.0f}엔 마지노선")
            comment = f"달러/엔 {last_price:.2f}엔 — 초약세 마지노선 돌파(글로벌 달러 강세 압력)."
            action = "니케이 부진 동반 시 원/달러 후행 급등 경계 · 국내 주식 추격 매수 조절."
        else:
            status = "NEUTRAL"
            comment = f"달러/엔 {last_price:.2f}엔 (주간 {chg_1w_pct:+.2f}%)."
            action = "158~160엔 재돌파 전까지 엔화 발 충격 없음 — 참조 유지."

    elif ind_id in ("EURUSD", "DXY"):
        if ind_id == "DXY":
            status = "WATCH" if chg_1w_pct >= 0.8 else ("BULL" if chg_1w_pct <= -0.8 else "NEUTRAL")
            comment = f"달러인덱스 {last_price:.2f} (주간 {chg_1w_pct:+.2f}%). {'달러 강세 압력' if chg_1w_pct > 0.3 else '달러 진정 흐름'}."
            action = "달러 강세 재개 시 신흥국·국내 주식 비중 조절, 약세 전환 시 위험자산 우호."
        else:
            status = "BULL" if chg_1w_pct >= 0.5 else ("WATCH" if chg_1w_pct <= -0.5 else "NEUTRAL")
            comment = f"유로/달러 {last_price:.4f} (주간 {chg_1w_pct:+.2f}%)."
            action = "유로 강세(상승) = 달러 약세 우호 · 급락 시 글로벌 달러 강세 경계."

    elif ind_id == "ORCL":
        warn = thresholds.get("orcl_warn", 110.0)
        danger = thresholds.get("orcl_danger", 100.0)
        if last_price <= danger or chg_1d_pct <= -8.0:
            status = "ALERT"
            badges.append(f"${danger:.0f} 붕괴/급락")
            comment = f"오라클 ${last_price:.2f} (일간 {chg_1d_pct:+.1f}%) — AI·네오클라우드 크레딧 쇼크 경보!"
            action = "국내 반도체보다 ~2개월 선행 경보 · AI/반도체 추격 매수 즉시 중단 및 현금 확보."
        elif last_price <= warn:
            status = "WATCH"
            badges.append(f"${warn:.0f} 하회 경계")
            comment = f"오라클 ${last_price:.2f} — 핵심 지지(${danger:.0f}~${warn:.0f}) 테스트 중."
            action = "$100 지지 여부 밀착 감시 · $100 이탈 시 반도체·AI 성장주 비중 선제 축소."
        else:
            status = "BULL" if ma20_streak >= 1 else "NEUTRAL"
            comment = f"오라클 ${last_price:.2f} — ${warn:.0f} 상회 유지 (AI 크레딧 프록시 안정)."
            action = "AI 인프라 크레딧 쇼크 없음 · 반도체·빅테크 포지션 정상 운용."

    elif ind_id == "SOFTBANK":
        if ma20_d and last_price < ma20_d and chg_1m_pct <= -10.0:
            status = "ALERT"
            badges.append("20일선 하회·급락")
            comment = f"소프트뱅크 ¥{last_price:,.0f} (월간 {chg_1m_pct:+.1f}%) — AI 레버리지·니케이(비중 14%) 쇼크 경보."
            action = "아시아 증시 전이 경계 · 20일선 회복 전까지 공격적 매수 보류."
        elif ma20_d and last_price < ma20_d:
            status = "WATCH"
            badges.append("20일선 하회")
            comment = f"소프트뱅크 ¥{last_price:,.0f} — 20일선 하회 약세 지속."
            action = "AI 레버리지 부담 잔존 · 니케이 동반 약세 시 위험자산 비중 점검."
        else:
            status = "BULL" if ma20_streak >= settle_days else "NEUTRAL"
            badges.append("20일선 상회")
            comment = f"소프트뱅크 ¥{last_price:,.0f} — 20일선 회복으로 단기 크레딧 우려 완화."
            action = "20일선 지지 유지 시 아시아 AI 심리 안정 — 기존 포지션 유지."

    elif ind_id == "OWL":
        if chg_1m_pct <= -10.0 or (above_60w is False and ma20_streak < 0):
            status = "WATCH"
            badges.append("사모신용 약세")
            comment = f"블루 아울 ${last_price:.2f} (월간 {chg_1m_pct:+.1f}%) — 사모신용·환매 제한 리스크 경계."
            action = "금융주·하이일드/사모신용 노출 회피 · 분기 말 환매 이슈 체크."
        else:
            status = "NEUTRAL"
            comment = f"블루 아울 ${last_price:.2f} (주간 {chg_1w_pct:+.1f}%) — 사모신용 스트레스 진정."
            action = "신용 경색 조짐 없음 — 모니터링 유지."

    elif ind_id == "GOLD":
        disp_lim = thresholds.get("disparity_20w_warn_pct", 15.0)
        if disparity_20w is not None and abs(disparity_20w) >= disp_lim:
            status = "WATCH"
            badges.append(f"20주 이격 {disparity_20w:+.1f}%")
            comment = f"골드 ${last_price:,.1f} — 20주선 이격 과대({disparity_20w:+.1f}%)로 회귀 위험."
            action = "추격 롱/숏 모두 금지(⇅ 상하반전으로 편향 점검) · 이격 축소 후 현물 분할 적립."
        else:
            status = "BULL" if above_60w else "NEUTRAL"
            badges.append(f"고점대비 {dd_from_high:.1f}%")
            comment = f"골드 ${last_price:,.1f} — 20주선 이격 정상({disparity_20w:+.1f}%)." if disparity_20w is not None else f"골드 ${last_price:,.1f}."
            action = "위기 헤지용 현물(GLDM 등) 소액 분할 적립 유지 · 급등 시 위기 시그널로 해석."

    elif ind_id == "USDIDR":
        warn_pct = thresholds.get("idr_weekly_depreciation_warn_pct", 1.0)
        if chg_1w_pct >= warn_pct:
            status = "ALERT"
            badges.append(f"주간 +{chg_1w_pct:.2f}% 절하")
            comment = f"USD/IDR {last_price:,.0f} (주간 +{chg_1w_pct:.2f}% 절하) — 동남아 신흥국 외환위기 경보!"
            action = "EM 역발상 저가 매수 절대 금지 · 아시아 증시 자금 이탈 전이 대비 현금 사수."
        elif chg_1m_pct >= 2.0:
            status = "WATCH"
            badges.append(f"월간 +{chg_1m_pct:.1f}% 절하")
            comment = f"USD/IDR {last_price:,.0f} (월간 +{chg_1m_pct:.1f}%) — 루피아 약세 지속."
            action = "신흥국 자금 유출 여부 주시 · 주간 +1% 이상 가속 시 방어 모드."
        else:
            status = "BULL"
            badges.append("루피아 진정")
            comment = f"USD/IDR {last_price:,.0f} (주간 {chg_1w_pct:+.2f}%) — 동남아 EM 외환 스트레스 진정."
            action = "신흥국 시스템 위기 조짐 없음 — 정상 대응."

    elif ind_id == "BTC":
        sup = thresholds.get("btc_support", 61000.0)
        dng = thresholds.get("btc_danger", 50000.0)
        if last_price <= dng:
            status = "ALERT"
            badges.append(f"${dng:,.0f} 이탈 경보")
            comment = f"비트코인 ${last_price:,.0f} — ${dng:,.0f} 붕괴! 위험자산 유동성 충격 파급 경보."
            action = "주식보다 2~3개월 선행 약세 경보 · 위험자산 추격 중단 및 현금 비중 확대."
        elif last_price <= sup:
            status = "WATCH"
            badges.append(f"${sup:,.0f} 지지 테스트")
            comment = f"비트코인 ${last_price:,.0f} — 핵심 지지(${sup:,.0f}) 하회 중."
            action = "$50,000 방어 여부 감시 · 반등 실패 시 기술주·고베타 자산 비중 조절."
        else:
            status = "BULL" if above_60w else "NEUTRAL"
            badges.append("60주선 위" if above_60w else "60주선 하회")
            comment = f"비트코인 ${last_price:,.0f} — ${sup:,.0f} 상회 유지 (유동성 선행 안정)."
            action = "유동성 충격 없음 · 위험자산 정상 대응."

    elif ind_id == "VIX":
        v_low = thresholds.get("vix_calm_low", 18.0)
        v_watch = thresholds.get("vix_rebound_watch", 20.0)
        v_elev = thresholds.get("vix_elevated", 25.0)
        v_panic = thresholds.get("vix_panic", 30.0)
        above_20 = bool(ma20_d and last_price >= ma20_d)
        above_60 = bool(ma60_d and last_price >= ma60_d)
        if last_price >= v_panic:
            status = "ALERT"
            badges.append("30+ 공포 피크")
            comment = f"VIX {last_price:.2f} — 30~35 공포 피크 구간!"
            action = "역발상 분할매수 레이더 가동 (현금 최소 방어선 준수, 지수 -5~7% 급락 시 분할 투입)."
        elif last_price >= v_elev:
            status = "WATCH"
            badges.append("25+ 변동성 경계")
            comment = f"VIX {last_price:.2f} — 높은 변동성 유지 ({'20일선 상회' if above_20 else '20일선 하회 진정'})."
            action = "추격 매수 자제 · VIX 30+ 패닉 또는 20일선 확실한 하회까지 신중 대응."
        elif v_low <= last_price <= v_watch:
            status = "WATCH"
            badges.append("18~20 반등 경계")
            comment = f"VIX {last_price:.2f} — 알상무 경계 구간(18~20) 진입! 변동성 재급등(냄새) 주의."
            action = "안심하고 풀매수 금지 · 단기 급등주 일부 익절 및 변동성 재튀어오름 대비."
        elif last_price < v_low:
            status = "BULL"
            badges.append("18 미만 안정")
            comment = f"VIX {last_price:.2f} — 안정 구간(16~18)."
            action = "분할매수 낙폭 기준 -3~4% 완화 적용 (단, 저변동성 속 하락 예외 항상 유념)."
        else:
            status = "NEUTRAL"
            badges.append("20일선 상회" if above_20 else "20일선 하회")
            comment = f"VIX {last_price:.2f} — 히스테리 탈피 구간(20~25)."
            action = "분할매수 낙폭 -3~4% 적용 가능 · 20일선 재돌파 시 경계 격상."
        if above_60 and ma20_d and ma60_d and ma20_d > ma60_d:
            badges.append("20>60 상향")

    return {
        "last_date": daily_bars[-1]["date"],
        "price": r_num(last_price, decimals),
        "prev_close": r_num(prev_price, decimals),
        "change_1d": r_num(chg_1d, decimals),
        "change_1d_pct": round(chg_1d_pct, 2),
        "change_1w_pct": round(chg_1w_pct, 2),
        "change_1m_pct": round(chg_1m_pct, 2),
        "change_3m_pct": round(chg_3m_pct, 2),
        "high_52w": r_num(high_52w, decimals),
        "low_52w": r_num(low_52w, decimals),
        "drawdown_52w_pct": round(dd_from_high, 2),
        "ma20_d": r_num(ma20_d, max(2, decimals)),
        "ma60_d": r_num(ma60_d, max(2, decimals)),
        "ma120_d": r_num(ma120_d, max(2, decimals)),
        "ma20_w": r_num(ma20_w, max(2, decimals)),
        "ma60_w": r_num(ma60_w, max(2, decimals)),
        "ma120_w": r_num(ma120_w, max(2, decimals)),
        "ma20_streak": ma20_streak,
        "ma_convergence_pct": round(ma_convergence_pct, 2) if ma_convergence_pct is not None else None,
        "above_60w": above_60w,
        "reverse_aligned_d": reverse_aligned_d,
        "disparity_20d": round(disparity_20d, 2) if disparity_20d is not None else None,
        "disparity_20w": round(disparity_20w, 2) if disparity_20w is not None else None,
        "bb_pos_d": round(bb_pos_d, 1) if bb_pos_d is not None else None,
        "bb_upper_expanding": bb_upper_expanding,
        "bb_contracting": bb_contracting,
        "cloud_pos_w": cloud_pos,
        "macd_turning_up": macd_turning_up,
        "inside_bar_w": inside_bar_w,
        "status": status,
        "badges": badges[:4],
        "comment": comment,
        "action": action,
    }


def _lookup_prev_on_or_before(dates, values, target_date):
    """정렬된 dates 배열에서 target_date 이하 가장 최근 값 반환"""
    lo, hi = 0, len(dates) - 1
    ans = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if dates[mid] <= target_date:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if ans == -1:
        return None
    return values[ans]


def compute_score_history(indicators_map, kospi_flow, config, max_days=90):
    """
    최근 ~90거래일치 실제 일별 지표 종합 점수(0~100)를 과거 시계열로 백필 계산.
    → 첫 실행일부터 '지표 종합 점수 vs 코스피 vs 외국인 수급' 선행 추이 그래프를 즉시 제공!
    """
    th = config.get("thresholds", {})
    ref = config.get("reference_rates", {})
    ffr = ref.get("us_ffr_upper", 4.0)

    ks = indicators_map.get("KOSPI")
    if not ks or not ks.get("daily", {}).get("dates"):
        return [], ""

    ks_dates = ks["daily"]["dates"]
    ks_close = ks["daily"]["close"]
    ks_ma20 = ks["daily"]["ma20"]
    ks_w_dates = ks["weekly"]["dates"]
    ks_w_ma60 = ks["weekly"]["ma60"]

    # 코스피 일별 외국인 수급 맵 (rolling 5일 vs 20일/4 = 4주 이평)
    f_daily = kospi_flow.get("daily") or []
    f_dates = [r["date"] for r in f_daily]
    f_vals = [r["foreign"] for r in f_daily]
    r_vals = [r["retail"] for r in f_daily]
    f5_map = {}
    f4w_map = {}
    r5_map = {}
    for i, dt in enumerate(f_dates):
        w5 = f_vals[max(0, i - 4): i + 1]
        r5 = r_vals[max(0, i - 4): i + 1]
        f5_map[dt] = round(sum(w5), 1)
        r5_map[dt] = round(sum(r5), 1)
        if i >= 19:
            f4w_map[dt] = round(sum(f_vals[i - 19: i + 1]) / 4.0, 1)
        else:
            f4w_map[dt] = round(sum(f_vals[: i + 1]) / max(1.0, (i + 1) / 5.0), 1)

    def _get_d(ind_id, dt):
        it = indicators_map.get(ind_id)
        if not it:
            return None
        return _lookup_prev_on_or_before(it["daily"]["dates"], it["daily"]["close"], dt)

    def _get_above_60w(ind_id, dt):
        it = indicators_map.get(ind_id)
        if not it:
            return None
        p = _lookup_prev_on_or_before(it["daily"]["dates"], it["daily"]["close"], dt)
        m60 = _lookup_prev_on_or_before(it["weekly"]["dates"], it["weekly"]["ma60"], dt)
        if p is None or m60 is None:
            return None
        return p >= m60

    start_idx = max(0, len(ks_dates) - max_days)
    history = []

    for idx in range(start_idx, len(ks_dates)):
        dt = ks_dates[idx]
        p_ks = ks_close[idx]
        m20_ks = ks_ma20[idx]
        m60w_ks = _lookup_prev_on_or_before(ks_w_dates, ks_w_ma60, dt)

        # 20일선 연속 일수 계산
        streak20 = 0
        if m20_ks is not None:
            above_now = p_ks >= m20_ks
            for j in range(idx, -1, -1):
                mj = ks_ma20[j]
                if mj is None:
                    break
                if (ks_close[j] >= mj) == above_now:
                    streak20 += (1 if above_now else -1)
                else:
                    break

        sc = 50
        # 1) 외인 수급(Q)
        f5 = f5_map.get(dt)
        f4w = f4w_map.get(dt)
        r5 = r5_map.get(dt)
        if f5 is not None and f4w is not None:
            if f5 > f4w and f5 > 0:
                sc += 18
                if f5 >= th.get("foreign_weekly_strong_eok", 70000):
                    sc += 8
            elif f5 > 20000:
                sc += 8
            elif f5 < -30000:
                sc -= 14
            if f5 > 0 and (r5 is not None and r5 < 0):
                sc += 4

        # 2) 코스피 60주선 & 20일선
        if m60w_ks is not None:
            sc += (8 if p_ks >= m60w_ks else -6)
        if streak20 >= th.get("ma20_settle_days", 3):
            sc += 8
        elif streak20 <= -3:
            sc -= 8

        # 3) 미증시 60주선 동조
        nd_ab = _get_above_60w("NASDAQ", dt)
        sp_ab = _get_above_60w("SP500", dt)
        if nd_ab is True and sp_ab is True:
            sc += 5
        elif nd_ab is False and sp_ab is False:
            sc -= 5

        # 4) 환율·금리·리스크 프록시
        fx = _get_d("USDKRW", dt)
        if fx is not None:
            if fx <= th.get("usdkrw_break_low", 1320):
                sc += 6
            elif fx >= th.get("usdkrw_break_high", 1365):
                sc -= 10

        u10 = _get_d("US10Y", dt)
        u2 = _get_d("US2Y", dt)
        if u10 is not None and u10 >= th.get("us10y_warn", 5.0):
            sc -= 5
        if u2 is not None and u2 < ffr:
            sc += 6

        orcl_p = _get_d("ORCL", dt)
        if orcl_p is not None and orcl_p <= th.get("orcl_warn", 110):
            sc -= (7 if orcl_p <= th.get("orcl_danger", 100) else 4)

        jpy_p = _get_d("USDJPY", dt)
        if jpy_p is not None and jpy_p >= th.get("usdjpy_warn", 158):
            sc -= 4

        btc_p = _get_d("BTC", dt)
        if btc_p is not None and btc_p <= th.get("btc_support", 61000):
            sc -= (7 if btc_p <= th.get("btc_danger", 50000) else 4)

        vix_p = _get_d("VIX", dt)
        if vix_p is not None:
            if vix_p >= th.get("vix_panic", 30):
                sc -= 6
            elif vix_p < th.get("vix_calm_low", 18):
                sc += 4

        sc = max(0, min(100, int(round(sc))))
        history.append({
            "date": dt,
            "score": sc,
            "kospi": round(p_ks, 2),
            "foreign_5d_eok": f5 if f5 is not None else 0.0,
            "foreign_ma4w_eok": f4w if f4w is not None else 0.0,
            "usdkrw": round(fx, 1) if fx is not None else None,
            "us10y": round(u10, 3) if u10 is not None else None,
            "vix": round(vix_p, 2) if vix_p is not None else None,
        })

    # 선행 다이버전스 진단 문구
    div_note = "최근 시계열 누적 중"
    if len(history) >= 6:
        cur = history[-1]
        ago5 = history[-6]
        d_sc = cur["score"] - ago5["score"]
        d_ks = ((cur["kospi"] - ago5["kospi"]) / ago5["kospi"] * 100.0) if ago5["kospi"] else 0.0
        if d_sc >= 10 and d_ks <= 1.0:
            div_note = f"🔥 긍정 선행 다이버전스: 최근 5거래일 지표 점수 {d_sc:+d}점 급등 (코스피 {d_ks:+.1f}%) — 주가보다 수급·지표가 먼저 돌아서는 중!"
        elif d_sc <= -10 and d_ks >= -1.0:
            div_note = f"🚨 경고 하방 다이버전스: 최근 5거래일 지표 점수 {d_sc:+d}점 급락 (코스피 {d_ks:+.1f}%) — 지수는 버티나 선행 지표가 먼저 꺾이는 중!"
        elif d_sc >= 8 and d_ks > 1.0:
            div_note = f"🟢 상승 동조 가속: 최근 5거래일 지표 점수 {d_sc:+d}점 & 코스피 {d_ks:+.1f}% 동반 개선"
        elif d_sc <= -8 and d_ks < -1.0:
            div_note = f"🔴 약세 동조 진행: 최근 5거래일 지표 점수 {d_sc:+d}점 & 코스피 {d_ks:+.1f}% 동반 둔화"
        else:
            div_note = f"⚪ 안정 동행 구간: 최근 5거래일 지표 점수 {d_sc:+d}점 (코스피 {d_ks:+.1f}%)"

    return history, div_note


def build_daily_deltas(indicators_map, kospi_flow, score_history, current_score, config):
    """전일 대비 변화(Delta) 및 임계값·이평선 신규 전환 이벤트 자동 감지"""
    th = config.get("thresholds", {})
    ref = config.get("reference_rates", {})
    ffr = ref.get("us_ffr_upper", 4.0)

    prev_score = score_history[-2]["score"] if len(score_history) >= 2 else current_score
    ago5_score = score_history[-6]["score"] if len(score_history) >= 6 else prev_score
    score_delta_1d = current_score - prev_score
    score_delta_5d = current_score - ago5_score

    transitions = []

    # 1) 외인 주간/5일 수급 4주선 교차 체크
    if len(score_history) >= 2:
        p_h = score_history[-2]
        c_h = score_history[-1]
        was_ab = p_h["foreign_5d_eok"] > p_h["foreign_ma4w_eok"]
        now_ab = c_h["foreign_5d_eok"] > c_h["foreign_ma4w_eok"]
        if now_ab and not was_ab:
            transitions.append({"level": "BULL", "tag": "수급 돌파", "text": f"외국인 5일 수급({c_h['foreign_5d_eok']/10000:+.2f}조)이 4주 이평선을 신규 상향 돌파!"})
        elif not now_ab and was_ab:
            transitions.append({"level": "ALERT", "tag": "수급 이탈", "text": f"외국인 5일 수급({c_h['foreign_5d_eok']/10000:+.2f}조)이 4주 이평선 아래로 신규 이탈!"})

    # 2) 핵심 지수·종목 20일선 신규 돌파/안착/이탈
    for iid in ("KOSPI", "KOSDAQ", "NASDAQ", "SAMSUNG", "SKHYNIX", "SOX"):
        it = indicators_map.get(iid)
        if not it:
            continue
        m = it["metrics"]
        st = m.get("ma20_streak", 0)
        if st == 3:
            transitions.append({"level": "BULL", "tag": "3일 안착", "text": f"{it['name']} 20일선 3영업일 안착 달성! (단기 반등 확정)"})
        elif st == 1:
            transitions.append({"level": "BULL", "tag": "20일 돌파", "text": f"{it['name']} 20일선 신규 상향 돌파 ({fmt_val(m['price'], it['decimals'], it['unit'])})"})
        elif st == -1:
            transitions.append({"level": "ALERT", "tag": "20일 이탈", "text": f"{it['name']} 20일선 신규 하향 이탈 ({fmt_val(m['price'], it['decimals'], it['unit'])})"})

    # 3) 주요 매크로·리스크 임계값 신규 교차
    def _check_cross(iid, level_val, label_up, label_dn, up_sev, dn_sev):
        it = indicators_map.get(iid)
        if not it:
            return
        cl = it["daily"]["close"]
        if len(cl) < 2:
            return
        prev_v, cur_v = cl[-2], cl[-1]
        if prev_v < level_val <= cur_v:
            transitions.append({"level": up_sev, "tag": it["name"], "text": f"{it['name']} {label_up} ({fmt_val(prev_v, it['decimals'], it['unit'])} → {fmt_val(cur_v, it['decimals'], it['unit'])})"})
        elif prev_v >= level_val > cur_v:
            transitions.append({"level": dn_sev, "tag": it["name"], "text": f"{it['name']} {label_dn} ({fmt_val(prev_v, it['decimals'], it['unit'])} → {fmt_val(cur_v, it['decimals'], it['unit'])})"})

    _check_cross("USDKRW", th.get("usdkrw_break_low", 1320), "1,320원 반등 복귀", "1,320원 하향 돌파(원화강세)", "WATCH", "BULL")
    _check_cross("USDKRW", th.get("usdkrw_break_high", 1365), "1,365원 상향 돌파 경보!", "1,365원 하회 진정", "ALERT", "BULL")
    _check_cross("US10Y", th.get("us10y_warn", 5.0), "5.0% 상향 돌파 경보!", "5.0% 하회 복귀", "ALERT", "BULL")
    _check_cross("US2Y", ffr, "연준 기준금리 상회", "연준 기준금리 하향 돌파(롱 공식 충족!)", "WATCH", "BULL")
    _check_cross("ORCL", th.get("orcl_danger", 100), "$100 회복", "$100 지지 붕괴 경보!", "BULL", "ALERT")
    _check_cross("ORCL", th.get("orcl_warn", 110), "$110 회복", "$110 하회 경계 진입", "BULL", "WATCH")
    _check_cross("USDJPY", th.get("usdjpy_warn", 158), "158엔 마지노선 상향 돌파!", "158엔 하회 진정", "ALERT", "BULL")
    _check_cross("BTC", th.get("btc_support", 61000), "$61k 회복", "$61k 지지 하향 이탈", "BULL", "WATCH")
    _check_cross("BTC", th.get("btc_danger", 50000), "$50k 회복", "$50k 붕괴 경보!", "BULL", "ALERT")
    _check_cross("SAMSUNG", th.get("samsung_box_top", 200000), "20만원 상단 도달(익절 검토)", "20만원 하회(박스권 복귀)", "WATCH", "NEUTRAL")
    _check_cross("SKHYNIX", th.get("skhynix_dip_buy", 1000000), "100만원 회복", "100만원 하회(급락 매수 대기)", "BULL", "WATCH")
    _check_cross("VIX", th.get("vix_rebound_watch", 20), "VIX 20 상향 돌파(변동성 확대)", "VIX 20 하향 진입(18~20 반등 경계)", "ALERT", "WATCH")
    _check_cross("VIX", th.get("vix_panic", 30), "VIX 30+ 패닉 진입!", "VIX 30 하회(패닉 진정)", "ALERT", "BULL")

    # 4) 일간 변동폭 상위/하위 Top Movers
    movers = []
    for iid, it in indicators_map.items():
        m = it["metrics"]
        movers.append({
            "id": iid,
            "name": it["name"],
            "price": fmt_val(m["price"], it["decimals"], it["unit"]),
            "change_1d_pct": m["change_1d_pct"],
            "change_1w_pct": m["change_1w_pct"],
        })
    movers.sort(key=lambda x: x["change_1d_pct"], reverse=True)
    top_up = movers[:3]
    top_dn = list(reversed(movers[-3:]))

    return {
        "prev_score": prev_score,
        "score_delta_1d": score_delta_1d,
        "score_delta_5d": score_delta_5d,
        "transitions": transitions,
        "top_up": top_up,
        "top_down": top_dn,
    }


def build_action_signal(score, kospi, kospi_flow, risk_alerts, indicators_map, config):
    """🚦 매수·매도 행동 신호등 + 구체적 매수/매도 트리거 조건 생성"""
    th = config.get("thresholds", {})
    ks_p = kospi.get("price") or 0
    ks_60w = kospi.get("ma60_w")
    ks_20d = kospi.get("ma20_d")
    ks_bull = bool(kospi.get("above_60w"))
    f_ab = kospi_flow.get("above_ma4", False)
    f_wk = (kospi_flow.get("latest_week") or {}).get("foreign", 0.0)
    f_ma4 = (kospi_flow.get("latest_week") or {}).get("foreign_ma4") or 0.0
    vix_p = (indicators_map.get("VIX", {}).get("metrics") or {}).get("price", 20.0)
    usdkrw_p = (indicators_map.get("USDKRW", {}).get("metrics") or {}).get("price", 1350.0)
    orcl_p = (indicators_map.get("ORCL", {}).get("metrics") or {}).get("price", 120.0)
    alert_cnt = sum(1 for a in risk_alerts if a.get("level") == "ALERT")

    if score >= 68 and ks_bull and f_ab:
        code = "BUY_TREND"
        badge = "🟢 추세 매수 · 홀딩 우위"
        color = "emerald"
        summary = "외국인 수급(4주선↑)과 코스피 60주선 강세 레짐이 일치합니다. 조정 시 비중 유지·홀딩 관점 우위."
    elif (f_ab and f_wk > 0 and score >= 52) or score >= 58:
        code = "TACTICAL_BUY_TRIM"
        badge = "🟡 단기 반등 대응 · 급등 시 분할익절('48 48')"
        color = "sky"
        summary = (
            f"외국인 복귀({f_wk/10000:+.2f}조)로 단기 반등 모멘텀이 살아있으나 "
            f"{'60주선 하회(약세 레짐) 구간이므로' if not ks_bull else '글로벌 경보가 혼재되어'} 추격 매수보다 조정 분할매수 + 급등(+5~8%) 분할익절 권장."
        )
    elif vix_p >= th.get("vix_panic", 30):
        code = "PANIC_STAGED_BUY"
        badge = "🟠 패닉 투매 레이더 · 현금 방어선 내 분할매수"
        color = "amber"
        summary = f"VIX {vix_p:.1f}(30+ 패닉 구간). 현금 최소 방어선을 지키면서 우량주·지수 -5~7% 급락 시 소액 분할매수만 검토."
    elif score >= 42 and alert_cnt <= 1:
        code = "WAIT_WATCH"
        badge = "🟠 관망 · 방향 확인 후 대응"
        color = "amber"
        summary = "수급과 매크로 방향성이 혼조 상태입니다. 섣부른 베팅보다 외국인 4주선·환율 분기 돌파 확인 후 진입."
    else:
        code = "DEFEND_SELL"
        badge = "🔴 방어 · 현금 비중 확대 (매도 검토)"
        color = "rose"
        summary = "외국인 수급 약화 및 글로벌 리스크 경보 우세. 신규 매수 중단, 반등 시 비중 축소로 현금 실탄 사수."

    # 구체적 매수 / 매도 트리거 3줄씩
    gap_60w = ((ks_60w - ks_p) / ks_p * 100.0) if (ks_60w and ks_p) else None
    buy_triggers = [
        f"강세장 추세 진입: 코스피 60주선({ks_60w:,.0f}pt) 상향 안착 시 (현재 {ks_p:,.0f}pt, 격차 {gap_60w:+.1f}%)" if gap_60w is not None else "코스피 60주선 상향 안착 확인",
        f"수급 확인 매수: 외인 주간 순매수({f_wk/10000:+.2f}조) 4주선({f_ma4/10000:+.2f}조) 상회 유지 + 일봉 조정({'-5~7%' if vix_p>=25 else '-3~4%'}) 시 장 후반 분할매수",
        f"환율·금리 우호 전환: 원/달러 1,320원 하향 안착(현재 {usdkrw_p:,.1f}원) 또는 미2Y < 연준 기준금리 진입 시 비중 확대"
    ]
    sell_triggers = [
        f"즉시 뷰 하향(비중 축소): 외인 주간 순매수가 4주선({f_ma4/10000:+.2f}조) 아래로 재이탈 또는 대규모 매도 출회 시",
        f"단기 차익실현('48 48'): 60주선 아래 반등장에서 주간 급등(+5~8%) 또는 코스피 20일선({ks_20d:,.0f}pt) 재이탈 시 분할 현금화" if ks_20d else "단기 급등(+5~8%) 시 분할 익절",
        f"글로벌 쇼크 경보: 원/달러 1,365원 돌파(현재 {usdkrw_p:,.1f}원) · 오라클 $100 이탈(현재 ${orcl_p:.1f}) · 비트코인 $50k 붕괴 시 방어 전환"
    ]

    return {
        "code": code,
        "badge": badge,
        "color": color,
        "summary": summary,
        "buy_triggers": buy_triggers,
        "sell_triggers": sell_triggers,
    }


# =============================================================================
# 4. 종합 시장 진단 · 「논란 종결표」 · 교차 비교 · 반꿀이 대응 전략
# =============================================================================

def build_market_synthesis(indicators_map, kospi_flow, kosdaq_flow, config):
    th = config.get("thresholds", {})
    ref = config.get("reference_rates", {})

    kospi = indicators_map.get("KOSPI", {}).get("metrics", {})
    kosdaq = indicators_map.get("KOSDAQ", {}).get("metrics", {})
    nasdaq = indicators_map.get("NASDAQ", {}).get("metrics", {})
    sp500 = indicators_map.get("SP500", {}).get("metrics", {})
    nikkei = indicators_map.get("NIKKEI", {}).get("metrics", {})
    usdkrw = indicators_map.get("USDKRW", {}).get("metrics", {})
    us10y = indicators_map.get("US10Y", {}).get("metrics", {})
    us2y = indicators_map.get("US2Y", {}).get("metrics", {})
    kr3y = indicators_map.get("KR3Y", {}).get("metrics", {})
    jp30y = indicators_map.get("JP30Y", {}).get("metrics", {})
    usdjpy = indicators_map.get("USDJPY", {}).get("metrics", {})
    usdidr = indicators_map.get("USDIDR", {}).get("metrics", {})
    orcl = indicators_map.get("ORCL", {}).get("metrics", {})
    softbank = indicators_map.get("SOFTBANK", {}).get("metrics", {})
    btc = indicators_map.get("BTC", {}).get("metrics", {})
    sox = indicators_map.get("SOX", {}).get("metrics", {})
    vix = indicators_map.get("VIX", {}).get("metrics", {})
    samsung = indicators_map.get("SAMSUNG", {}).get("metrics", {})
    skhynix = indicators_map.get("SKHYNIX", {}).get("metrics", {})

    # 1) 핵심 점수 산출 (0 ~ 100, 50 = 중립)
    score = 50
    key_signals = []
    risk_alerts = []

    # Q-지표 (최우선 가중치 ±20점)
    f_above = kospi_flow.get("above_ma4", False)
    f_streak = kospi_flow.get("streak_days", 0)
    f_wk = (kospi_flow.get("latest_week") or {}).get("foreign", 0.0)
    f_ma4 = (kospi_flow.get("latest_week") or {}).get("foreign_ma4")
    f_ideal = kospi_flow.get("ideal_combo", False)

    if f_above and f_wk > 0:
        score += 18
        key_signals.append({
            "level": "BULL",
            "tag": "Q-수급 전환",
            "title": f"외국인 주간 순매수({f_wk/10000:+.2f}조) 4주 이평선({(f_ma4 or 0)/10000:+.2f}조) 상향 돌파!",
            "detail": f"연속 {f_streak:+d}영업일 순매수 중. 알상무 제1원칙: 외국인이 4주선을 뚫으면 숏 뷰 철회 및 롱 전환 점검."
        })
        if f_streak >= th.get("foreign_streak_days_confirm", 5) or kospi_flow.get("last5_foreign", 0) >= th.get("foreign_weekly_strong_eok", 70000):
            score += 8
            key_signals.append({
                "level": "BULL",
                "tag": "외인 뷰 전환",
                "title": f"외인 {f_streak}일 연속 / 최근 5일 {kospi_flow.get('last5_foreign',0)/10000:+.2f}조 순매수 확인",
                "detail": "5영업일 연속 또는 7조원급 순매수 유입 — 알상무 '외국인이 돌아오면 내 뷰도 돌아선다' 구간."
            })
    elif f_streak >= 3:
        score += 8
        key_signals.append({
            "level": "BULL",
            "tag": "외인 복귀",
            "title": f"외국인 {f_streak}영업일 연속 순매수 (최근 5일 {kospi_flow.get('last5_foreign',0)/10000:+.2f}조)",
            "detail": "외국인 순매수 지속 여부 추적. 5영업일 연속 또는 주간 7조원 도달 시 현금 20~30% 우선 투입 기준."
        })
    elif f_wk < -30000:
        score -= 14
        risk_alerts.append({
            "level": "ALERT",
            "tag": "외인 이탈",
            "title": f"외국인 주간 대규모 순매도 ({f_wk/10000:+.2f}조)",
            "detail": "최우선 선행 수급(Q) 이탈. 추격 매수 자제 및 현금 비중 사수."
        })

    if f_ideal:
        score += 4
        key_signals.append({
            "level": "BULL",
            "tag": "최상 수급조합",
            "title": "외국인 순매수 + 개인 순매도 동시 출현",
            "detail": "개인이 반등장에서 차익실현하며 물량이 가벼워지는 알상무 선호 상승 수급 구조."
        })

    # 코스피 20일선 안착 & 60주선 레짐 + 미증시 동조
    if kospi:
        if kospi.get("above_60w") is True:
            score += 8
        elif kospi.get("above_60w") is False:
            score -= 6
        if (kospi.get("ma20_streak") or 0) >= th.get("ma20_settle_days", 3):
            score += 8
            key_signals.append({
                "level": "BULL",
                "tag": "코스피 안착",
                "title": f"코스피 20일선 {kospi['ma20_streak']}영업일 안착 (현재 {kospi['price']:,.2f}pt)",
                "detail": "단기 반등 신뢰도 확보. 60일선·60주선 돌파 여부가 본격 추세 확장 분기점."
            })
        elif (kospi.get("ma20_streak") or 0) <= -3:
            score -= 8

    if nasdaq and sp500:
        if nasdaq.get("above_60w") and sp500.get("above_60w"):
            score += 5
        elif not nasdaq.get("above_60w") and not sp500.get("above_60w"):
            score -= 5

    # 환율 분기선
    if usdkrw:
        fx_p = usdkrw.get("price", 0)
        if fx_p <= th.get("usdkrw_break_low", 1320):
            score += 6
            key_signals.append({
                "level": "BULL",
                "tag": "원화 강세",
                "title": f"원/달러 {fx_p:,.1f}원 — 1,320원 지지선 하향 이탈",
                "detail": "달러 롱 뷰 폐기 기준선 하회. 외국인 국내 증시 유입에 우호적 환경."
            })
        elif fx_p >= th.get("usdkrw_break_high", 1365):
            score -= 10
            risk_alerts.append({
                "level": "ALERT",
                "tag": "환율 경보",
                "title": f"원/달러 {fx_p:,.1f}원 — 1,365원 상향 돌파",
                "detail": "달러 강세 추세 진입 경고. 외국인 수급 이탈 위험 점검."
            })
        elif (usdkrw.get("ma_convergence_pct") or 99) <= th.get("ma_convergence_pct", 1.8):
            key_signals.append({
                "level": "WATCH",
                "tag": "환율 분기점",
                "title": f"원/달러 이평선 초밀집 ({usdkrw['ma_convergence_pct']:.1f}%)",
                "detail": "5·10·20·60일선 수렴 완료 — 곧 결정되는 방향이 최소 3개월(1분기) 지속될 가능성 높음."
            })

    # 금리 & 연준 공식 (2Y < FFR)
    if us10y and us2y:
        u10 = us10y.get("price", 0)
        u2 = us2y.get("price", 0)
        ffr = ref.get("us_ffr_upper", 4.0)
        if u10 >= th.get("us10y_warn", 5.0):
            score -= 5
            risk_alerts.append({
                "level": "WATCH",
                "tag": "미10Y 5%+",
                "title": f"미국채 10년물 {u10:.2f}% (5.0% 상회)",
                "detail": "FOMC 매파 선반영 및 상단 5.4% 개방 경계. 장기채 ETF 듀레이션 축소 권고."
            })
        if u2 < ffr:
            score += 6
            key_signals.append({
                "level": "BULL",
                "tag": "금리 롱 공식",
                "title": f"미국채 2년물({u2:.2f}%) < 연준 기준금리({ffr:.2f}%)",
                "detail": "알상무 미국 주식 본격 롱 전환 선행 조건 충족."
            })
        else:
            key_signals.append({
                "level": "WATCH",
                "tag": "피벗 대기",
                "title": f"미국채 2년물({u2:.2f}%) > 연준 기준금리({ffr:.2f}%)",
                "detail": "아직 본격 금리 인하/유동성 공급 레짐 미도달 — 주식은 선별·분할 대응 유지."
            })

    # 글로벌 리스크 5대 조기경보기 (오라클·엔화·루피아·소뱅·BTC·VIX)
    if orcl and orcl.get("price", 999) <= th.get("orcl_warn", 110):
        is_orcl_danger = orcl["price"] <= th.get("orcl_danger", 100)
        score -= (7 if is_orcl_danger else 4)
        risk_alerts.append({
            "level": "ALERT" if is_orcl_danger else "WATCH",
            "tag": "AI 크레딧",
            "title": f"오라클 ${orcl['price']:.2f} — AI·네오클라우드 선행 지지 테스트",
            "detail": "오라클은 국내 반도체보다 ~2개월 선행. $100 이탈 시 AI 크레딧 쇼크 경보."
        })
    if usdjpy and usdjpy.get("price", 0) >= th.get("usdjpy_warn", 158):
        score -= 4
        risk_alerts.append({
            "level": "WATCH",
            "tag": "엔화 160선",
            "title": f"달러/엔 {usdjpy['price']:.2f}엔 — 초약세 마지노선 근접/돌파",
            "detail": "엔화 약세에도 니케이 부진 시 글로벌 달러 강세 신호 → 원/달러 후행 상승 주의."
        })
    if usdidr and usdidr.get("change_1w_pct", 0) >= th.get("idr_weekly_depreciation_warn_pct", 1.0):
        score -= 6
        risk_alerts.append({
            "level": "ALERT",
            "tag": "EM 외환경보",
            "title": f"인도네시아 루피아 주간 +{usdidr['change_1w_pct']:.2f}% 절하",
            "detail": "동남아 신흥국 시스템 균열 조기경보 — EM 역발상 매수 금지."
        })
    if btc and btc.get("price", 999999) <= th.get("btc_support", 61000):
        is_btc_danger = btc["price"] <= th.get("btc_danger", 50000)
        score -= (7 if is_btc_danger else 4)
        risk_alerts.append({
            "level": "ALERT" if is_btc_danger else "WATCH",
            "tag": "유동성 선행",
            "title": f"비트코인 ${btc['price']:,.0f} — 핵심 지지(${th.get('btc_support',61000):,.0f}) 하회",
            "detail": "위험자산 2~3개월 선행 약세 경보. $50k 이탈 시 증시 동반 충격 주의."
        })
    if vix:
        vp = vix.get("price", 20)
        if vp >= th.get("vix_panic", 30):
            score -= 6
            risk_alerts.append({
                "level": "ALERT",
                "tag": "VIX 공포",
                "title": f"VIX {vp:.2f} — 30+ 패닉 구간 (역발상 분할매수 레이더)",
                "detail": "32~35 단기 공포 피크 가능성. 현금 방어선 준수 하에 분할 매수 검토."
            })
        elif th.get("vix_calm_low", 18) <= vp <= th.get("vix_rebound_watch", 20):
            risk_alerts.append({
                "level": "WATCH",
                "tag": "VIX 냄새",
                "title": f"VIX {vp:.2f} — 18~20 반등 경계선 진입",
                "detail": "변동성 바닥 확인 후 재급등(옵션 감마 변동) 가능 구간 — 추격 매수 경계."
            })
        elif vp < th.get("vix_calm_low", 18):
            score += 4

    score = max(0, min(100, int(round(score))))

    # 종합 레짐/톤 결정
    kospi_bull_regime = bool(kospi.get("above_60w"))
    if score >= 68 and kospi_bull_regime:
        tone_code = "BULL_TREND"
        tone_label = "강세 추세 · 롱 우위"
        tone_color = "emerald"
        headline = "외국인 수급 + 60주선 강세 레짐 일치 — 추세 순응(롱 홀딩) 우위"
        bankkul_equity_pct = 80
    elif score >= 58:
        tone_code = "REBOUND_MOMENTUM"
        tone_label = "외인 복귀 · 단기 반등 모멘텀"
        tone_color = "sky"
        headline = "외국인이 돌아오면 뷰도 돌아선다 — 숏 철회 & 단기 반등 모멘텀 대응"
        bankkul_equity_pct = 75
    elif score >= 42:
        tone_code = "NEUTRAL_CHOP"
        tone_label = "중립 · 방향성 탐색 (박스권)"
        tone_color = "amber"
        headline = "추세(60주)와 단기 모멘텀 혼조 — 확인 매매·비중 조절('48 48') 구간"
        bankkul_equity_pct = 65
    elif score >= 28:
        tone_code = "BEAR_CAUTION"
        tone_label = "약세 경계 · 방어 우선"
        tone_color = "rose"
        headline = "60주선 하회 및 수급·매크로 압박 — 천천히 사고 빨리 파는 약세장 매매"
        bankkul_equity_pct = 50
    else:
        tone_code = "RISK_ALERT"
        tone_label = "리스크 경보 · 현금 사수"
        tone_color = "rose"
        headline = "글로벌 리스크 프록시 동시 경고 — 추격 매수 중단, 현금 비중 방어 최우선"
        bankkul_equity_pct = 40

    # VIX 연동 코스피 분할매수 낙폭 기준 (알상무 룰: VIX 25↑ → -5~7%, VIX 25↓ → -3~4%)
    vix_val = vix.get("price", 20.0) if vix else 20.0
    dip_buy_band = "-5% ~ -7%" if vix_val >= 25.0 else "-3% ~ -4%"

    # 2) 「논란 종결표」 (KOSPI, KOSDAQ, NASDAQ, S&P500, 삼성전자, SK하이닉스)
    def _verdict_row(ind_id, name, extra_q_boost=0):
        m = indicators_map.get(ind_id, {}).get("metrics", {})
        if not m:
            return None
        pts = extra_q_boost
        if m.get("above_60w") is True:
            pts += 1
        elif m.get("above_60w") is False:
            pts -= 1
        if (m.get("ma20_streak") or 0) >= 3:
            pts += 2
        elif (m.get("ma20_streak") or 0) >= 1:
            pts += 1
        elif (m.get("ma20_streak") or 0) <= -3:
            pts -= 2
        else:
            pts -= 1
        if m.get("reverse_aligned_d"):
            pts -= 1
        if m.get("macd_turning_up"):
            pts += 1

        if pts >= 2:
            direction, dir_code = "상승 우위 ▲", "UP"
        elif pts <= -2:
            direction, dir_code = "하락 경계 ▼", "DOWN"
        else:
            direction, dir_code = "중립·반등 ↔", "NEUTRAL"

        regime_txt = "60주↑ 강세" if m.get("above_60w") else "60주↓ 약세"
        ma20_st = m.get("ma20_streak") or 0
        mom_txt = f"20일선 +{ma20_st}일" if ma20_st > 0 else f"20일선 {ma20_st}일"
        return {
            "id": ind_id,
            "name": name,
            "price": m.get("price"),
            "change_1d_pct": m.get("change_1d_pct"),
            "change_1w_pct": m.get("change_1w_pct"),
            "regime": regime_txt,
            "momentum": mom_txt,
            "direction": direction,
            "dir_code": dir_code,
            "note": m.get("comment", ""),
        }

    q_boost = 1 if (f_above and f_wk > 0) else (-1 if f_wk < -20000 else 0)
    verdict_table = [
        r for r in [
            _verdict_row("KOSPI", "코스피", q_boost),
            _verdict_row("KOSDAQ", "코스닥", 1 if (kosdaq_flow.get("latest_week") or {}).get("foreign", 0) > 0 else 0),
            _verdict_row("NASDAQ", "나스닥", 0),
            _verdict_row("SP500", "S&P 500", 0),
            _verdict_row("SAMSUNG", "삼성전자", q_boost),
            _verdict_row("SKHYNIX", "SK하이닉스", q_boost),
        ] if r is not None
    ]

    # 3) 반꿀이 대응 전략 가이드
    strategy_bullets = [
        f"권장 비중 (반꿀이 모델): 주식 {bankkul_equity_pct}% : 현금 {100 - bankkul_equity_pct}% (보수적 본인 기준 50% : 50%)",
        f"현재 VIX({vix_val:.1f}) 기준 지수 분할매수 낙폭 기준: {dip_buy_band} 조정 시 장 후반 분할 접근",
        "외인 4주 이평선 상회 유지 시 숏/곱버스 금지 — 단기 급등(+5~8%) 구간에서는 일부 차익실현('48 48')으로 현금 재충전",
        "추세(60주선)와 단기 모멘텀(20일선)을 혼동 금지: 60주선 아래 반등은 '반등 인정, 추격 자제'"
    ]

    # 4) 교차 비교(디커플링) 핵심 수치 요약
    us10_2_spread = round((us10y.get("price", 0) - us2y.get("price", 0)) * 100, 1) if (us10y and us2y) else None
    us10_kr3_spread = round((us10y.get("price", 0) - kr3y.get("price", 0)) * 100, 1) if (us10y and kr3y) else None
    kospi_sox_1w_gap = round((kospi.get("change_1w_pct", 0) - sox.get("change_1w_pct", 0)), 2) if (kospi and sox) else None

    cross_summary = {
        "us10y_us2y_bp": us10_2_spread,
        "us10y_kr3y_bp": us10_kr3_spread,
        "us2y_vs_ffr_bp": round((us2y.get("price", 0) - ref.get("us_ffr_upper", 4.0)) * 100, 1) if us2y else None,
        "kospi_vs_sox_1w_gap_pct": kospi_sox_1w_gap,
        "us_ffr_upper": ref.get("us_ffr_upper", 4.0),
        "bok_base_rate": ref.get("bok_base_rate", 2.75),
    }

    # 5) 90일 선행 추이 백필 + 전일 대비 변화(Delta) + 매수·매도 행동 신호등
    score_history, divergence_note = compute_score_history(indicators_map, kospi_flow, config, max_days=90)
    # 마지막(오늘) 점수를 오늘 종합 점수와 정확히 일치시킴
    if score_history:
        score_history[-1]["score"] = score
    deltas = build_daily_deltas(indicators_map, kospi_flow, score_history, score, config)
    action_signal = build_action_signal(score, kospi, kospi_flow, risk_alerts, indicators_map, config)

    return {
        "score": score,
        "tone_code": tone_code,
        "tone_label": tone_label,
        "tone_color": tone_color,
        "headline": headline,
        "bankkul_equity_pct": bankkul_equity_pct,
        "bankkul_cash_pct": 100 - bankkul_equity_pct,
        "dip_buy_band": dip_buy_band,
        "action_signal": action_signal,
        "deltas": deltas,
        "score_history": score_history,
        "divergence_note": divergence_note,
        "key_signals": key_signals,
        "risk_alerts": risk_alerts,
        "verdict_table": verdict_table,
        "strategy_bullets": strategy_bullets,
        "cross_summary": cross_summary,
    }


# =============================================================================
# 5. 텔레그램 브리핑 생성 & 전송 (주식/portfolio_checker.py 동일 방식)
# =============================================================================

def fmt_val(val, decimals=2, unit=""):
    if val is None:
        return "-"
    s = f"{val:,.{decimals}f}"
    if unit in ("$", "¥"):
        return f"{unit}{s}"
    return f"{s}{unit}"


def build_telegram_report(payload, now_str, dashboard_url):
    syn = payload["synthesis"]
    kf = payload["investor_flows"]["KOSPI"]
    ind = payload["indicators"]
    act = syn.get("action_signal") or {}
    dl = syn.get("deltas") or {}
    div = "━━━━━━━━━━━━━━━━━━"

    kst_now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    is_sunday = (kst_now.weekday() == 6)
    report_tag = "주봉 확정판 · 차주 전략" if is_sunday else "애프터마켓 마감 일일 리포트"

    lw = kf.get("latest_week") or {}
    ld = kf.get("latest_day") or {}
    f_wk_jo = lw.get("foreign", 0.0) / 10000.0
    f_ma4_jo = (lw.get("foreign_ma4") or 0.0) / 10000.0
    f_day_eok = ld.get("foreign", 0.0)
    r_day_eok = ld.get("retail", 0.0)
    i_day_eok = ld.get("inst", 0.0)
    d1 = dl.get("score_delta_1d", 0)
    d5 = dl.get("score_delta_5d", 0)

    lines = [
        f"🧭 *[지표추적자 — {report_tag}]*",
        f"⏰ {now_str} KST",
        f"🚦 *행동 신호*: *{act.get('badge', syn['tone_label'])}*",
        f"📌 *종합 점수*: *{syn['score']}/100* (전일대비 {d1:+d}점 / 5일 {d5:+d}점)",
        f"💬 _{act.get('summary', syn['headline'])}_",
        div,
    ]

    # 어제 대비 변곡점 / 주요 변화 (최상단 배치!)
    trans = dl.get("transitions") or []
    lines.append("⚡ *[어제 대비 변화 & 신규 변곡점]*")
    if trans:
        for tr in trans[:5]:
            ic = "🔥" if tr["level"] == "BULL" else ("🚨" if tr["level"] == "ALERT" else "🔔")
            lines.append(f"{ic} {tr['text']}")
    else:
        lines.append("• 주요 임계값·이평선 신규 돌파/이탈 없음 (기존 추세 유지)")
    if syn.get("divergence_note"):
        lines.append(f"• {syn['divergence_note']}")

    lines.extend([
        div,
        "📊 *[① 최우선 Q-지표: 코스피 수급 (KRX+NXT)]*",
        f"• 일간({ld.get('date','-')}): 외인 *{f_day_eok:+,.0f}억* | 개인 {r_day_eok:+,.0f}억 | 기관 {i_day_eok:+,.0f}억",
        f"• 주간 외인: *{f_wk_jo:+.2f}조* vs 4주이평 *{f_ma4_jo:+.2f}조* ({'🟢 4주선 돌파' if kf.get('above_ma4') else '🔴 4주선 하회'})",
        f"• 연속 흐름: 외인 *{kf.get('streak_days', 0):+d}영업일* | 최근 5일 {kf.get('last5_foreign', 0)/10000:+.2f}조",
        div,
        "⚖️ *[② 논란 종결표 (추세·모멘텀 종합)]*",
    ])

    for row in syn.get("verdict_table", []):
        item_meta = ind.get(row["id"], {})
        p_disp = fmt_val(row["price"], item_meta.get("decimals", 2), item_meta.get("unit", ""))
        lines.append(
            f"• *{row['name']}*: {p_disp} ({row['change_1d_pct']:+.2f}% / 주간 {row['change_1w_pct']:+.1f}%) → *{row['direction']}* [{row['regime']}, {row['momentum']}]"
        )

    lines.append(div)
    lines.append("🌐 *[③ 매크로 코어 · 글로벌 리스크 스캔]*")

    macro_ids = ["USDKRW", "US10Y", "US2Y", "KR3Y", "WTI", "USDJPY", "ORCL", "JP30Y", "GOLD", "USDIDR", "SOFTBANK", "BTC", "SOX", "VIX"]
    icon_map = {"BULL": "🟢", "NEUTRAL": "⚪", "WATCH": "🟡", "BEAR": "🟠", "ALERT": "🔴"}
    for mid in macro_ids:
        item = ind.get(mid)
        if not item:
            continue
        m = item["metrics"]
        ic = icon_map.get(m["status"], "⚪")
        p_str = fmt_val(m["price"], item["decimals"], item["unit"])
        badge_str = f" [{m['badges'][0]}]" if m.get("badges") else ""
        lines.append(f"{ic} *{item['name']}*: {p_str} ({m['change_1d_pct']:+.2f}% / 1W {m['change_1w_pct']:+.1f}%){badge_str}")

    if syn.get("risk_alerts"):
        lines.append(div)
        lines.append("🚨 *[④ 핵심 경보 & 리스크 체크]*")
        for al in syn["risk_alerts"][:5]:
            lines.append(f"• *[{al['tag']}]* {al['title']}")

    lines.append(div)
    lines.append("🎯 *[⑤ 대응 전략 (반꿀이 모델)]*")
    lines.append(f"• 권장 비중: *주식 {syn['bankkul_equity_pct']}% : 현금 {syn['bankkul_cash_pct']}%*")
    lines.append(f"• 분할매수 낙폭 기준: *{syn['dip_buy_band']}* (VIX 연동)")
    for b in syn["strategy_bullets"][2:4]:
        lines.append(f"• {b}")

    news_list = payload.get("news", {}).get("macro", [])[:3]
    if news_list:
        lines.append(div)
        lines.append("📰 *[주요 매크로 뉴스]*")
        for n in news_list:
            lines.append(f"• {n['title']}")

    lines.append(div)
    lines.append("📱 *[실시간 지표추적 대시보드 (21개 차트)]*")
    lines.append(f"👉 [대시보드 열기]({dashboard_url})")
    return "\n".join(lines)


def send_telegram_message(token, chat_id, text):
    """텔레그램 텍스트 메시지 전송 (4096자 초과 시 안전 분할)"""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3900:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)

    for idx, chunk in enumerate(chunks):
        payload = json.dumps({
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                print(f"텔레그램 리포트 전송 성공 ({idx + 1}/{len(chunks)})!")
        except Exception as e:
            print(f"텔레그램 전송 실패 ({idx + 1}/{len(chunks)}): {e}")


# =============================================================================
# 6. 메인 파이프라인
# =============================================================================

def fetch_single_indicator(item_cfg, start_ymd, end_ymd, fx_cache):
    src = item_cfg["source"]
    code = item_cfg["source_code"]
    if src == "naver_dom_index":
        return fetch_naver_chart("domestic/index", code, start_ymd, end_ymd)
    if src == "naver_dom_item":
        return fetch_naver_chart("domestic/item", code, start_ymd, end_ymd)
    if src == "naver_for_index":
        return fetch_naver_chart("foreign/index", code, start_ymd, end_ymd)
    if src == "naver_for_item":
        return fetch_naver_chart("foreign/item", code, start_ymd, end_ymd)
    if src == "naver_marketindex":
        return fetch_naver_marketindex(item_cfg["source_cat"], code, pages=6, page_size=60)
    if src == "fx_usdkrw":
        base_bars = list(fx_cache.get("KRW", []))
        naver_bars = fetch_naver_marketindex("exchange", "FX_USDKRW", pages=4, page_size=60)
        return dedup_bars(base_bars + naver_bars)
    if src == "fx_frankfurter":
        return list(fx_cache.get(code, []))
    if src == "fx_eurusd":
        return list(fx_cache.get("EUR", []))
    if src == "binance_btc":
        return fetch_binance_btc(limit=1000)
    return []


def export_indicator_data(payload, json_path="indicator_data.json"):
    kst_now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    today_date = kst_now.strftime("%Y-%m-%d")

    existing_history = []
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                old = json.load(f)
                existing_history = old.get("history", [])
        except Exception:
            existing_history = []

    syn = payload["synthesis"]
    ind = payload["indicators"]
    kf = payload["investor_flows"]["KOSPI"]

    history = [h for h in existing_history if h.get("date") != today_date]
    history.append({
        "date": today_date,
        "score": syn["score"],
        "tone_label": syn["tone_label"],
        "kospi": (ind.get("KOSPI", {}).get("metrics") or {}).get("price"),
        "usdkrw": (ind.get("USDKRW", {}).get("metrics") or {}).get("price"),
        "us10y": (ind.get("US10Y", {}).get("metrics") or {}).get("price"),
        "vix": (ind.get("VIX", {}).get("metrics") or {}).get("price"),
        "foreign_wk_eok": (kf.get("latest_week") or {}).get("foreign"),
    })
    history.sort(key=lambda x: x["date"])
    payload["history"] = history[-180:]

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    js_path = os.path.splitext(json_path)[0] + ".js"
    with open(js_path, "w", encoding="utf-8") as f:
        f.write("window.LATEST_INDICATOR_DATA = ")
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")
    print(f"저장 완료: {json_path} & {js_path}")


def main():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(base_dir, "tracker_config.json")
    if not os.path.exists(config_path):
        print("tracker_config.json 파일을 찾을 수 없습니다.")
        return

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    kst_now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    now_str = kst_now.strftime("%Y-%m-%d %H:%M")
    end_ymd = kst_now.strftime("%Y%m%d")
    end_iso = kst_now.strftime("%Y-%m-%d")
    start_dt = kst_now.date() - datetime.timedelta(days=1050)  # ~2.9년 (120주선 계산 충분)
    start_ymd = start_dt.strftime("%Y%m%d")
    start_iso = start_dt.strftime("%Y-%m-%d")

    print(f"[{now_str} KST] 알상무 스타일 지표추적자 실시간 데이터 수집 시작...")

    # 1. Frankfurter 다중 통화 일괄 선조회
    fx_cache = {}
    try:
        fx_cache = fetch_frankfurter_fx(start_iso, end_iso)
        print(f"  [OK] FX 일괄 수집 (KRW={len(fx_cache.get('KRW',[]))}, JPY={len(fx_cache.get('JPY',[]))}, IDR={len(fx_cache.get('IDR',[]))}, EUR={len(fx_cache.get('EUR',[]))})")
    except Exception as e:
        print(f"  [WARN] Frankfurter FX 조회 실패: {e}")

    # 2. 병렬 수집: 25개 지표 + 코스피/코스닥 수급(KRX+NXT) + 실시간 뉴스
    indicators_cfg = config.get("indicators", [])
    raw_series = {}
    kospi_flow = {}
    kosdaq_flow = {}
    news_macro = []
    news_kr = []

    # 기존 저장된 뉴스 보존(일시적 RSS 429 시 폴백)
    prev_news = {"macro": [], "kr": []}
    existing_json = os.path.join(base_dir, "indicator_data.json")
    if os.path.exists(existing_json):
        try:
            with open(existing_json, "r", encoding="utf-8") as f:
                prev_news = json.load(f).get("news") or prev_news
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=10) as ex:
        fut_map = {}
        for item_cfg in indicators_cfg:
            fut = ex.submit(fetch_single_indicator, item_cfg, start_ymd, end_ymd, fx_cache)
            fut_map[fut] = ("IND", item_cfg)

        fut_kf = ex.submit(fetch_investor_flows, "KOSPI", end_ymd, 240)
        fut_map[fut_kf] = ("FLOW", "KOSPI")
        fut_kqf = ex.submit(fetch_investor_flows, "KOSDAQ", end_ymd, 240)
        fut_map[fut_kqf] = ("FLOW", "KOSDAQ")

        for fut in as_completed(fut_map):
            kind, meta = fut_map[fut]
            try:
                res = fut.result()
                if kind == "IND":
                    raw_series[meta["id"]] = res
                    print(f"  [OK] {meta['name']:14s} ({meta['id']:10s}): {len(res):4d}일")
                elif kind == "FLOW":
                    if meta == "KOSPI":
                        kospi_flow = res
                    else:
                        kosdaq_flow = res
                    print(f"  [OK] 수급 {meta:6s} (KRX+NXT): {len(res.get('daily',[]))}일 / {len(res.get('weekly',[]))}주")
            except Exception as e:
                name_str = meta["id"] if isinstance(meta, dict) else meta
                print(f"  [ERR] {kind} {name_str}: {e}")

    # 뉴스는 429 방지를 위해 순차 조회 후 실패 시 이전 스냅샷 유지
    news_macro = get_google_news("Federal Reserve Treasury yield VIX stock market", "en", 4) or prev_news.get("macro", [])
    news_kr = get_google_news("코스피 외국인 순매수 환율 반도체 증시", "ko", 4) or prev_news.get("kr", [])

    # 3. 기술적 지표 계산 및 지표별 진단 생성
    thresholds = config.get("thresholds", {})
    ref_rates = config.get("reference_rates", {})
    indicators_out = {}
    indicator_order = []

    for item_cfg in indicators_cfg:
        ind_id = item_cfg["id"]
        daily_bars = raw_series.get(ind_id) or []
        if len(daily_bars) < 5:
            print(f"  [SKIP] {ind_id}: 데이터 부족 ({len(daily_bars)}건)")
            continue
        weekly_bars = resample_weekly(daily_bars)
        decimals = item_cfg.get("decimals", 2)

        daily_payload, d_tech = build_series_payload(daily_bars, decimals, max_bars=180)
        weekly_payload, w_tech = build_series_payload(weekly_bars, decimals, max_bars=104)
        metrics = analyze_indicator(item_cfg, daily_bars, weekly_bars, d_tech, w_tech, thresholds, ref_rates)

        indicator_order.append(ind_id)
        indicators_out[ind_id] = {
            "id": ind_id,
            "slide": item_cfg["slide"],
            "group": item_cfg["group"],
            "group_label": item_cfg["group_label"],
            "name": item_cfg["name"],
            "ticker": item_cfg["ticker"],
            "unit": item_cfg["unit"],
            "decimals": decimals,
            "default_tf": item_cfg.get("default_tf", "daily"),
            "role": item_cfg.get("role", ""),
            "metrics": metrics,
            "daily": daily_payload,
            "weekly": weekly_payload,
        }

    # 4. 종합 진단 · 논란 종결표 · 반꿀이 전략 생성
    synthesis = build_market_synthesis(indicators_out, kospi_flow, kosdaq_flow, config)

    payload = {
        "updated_at": now_str,
        "dashboard_url": config.get("dashboard_url", ""),
        "thresholds": thresholds,
        "reference_rates": ref_rates,
        "indicator_order": indicator_order,
        "investor_flows": {
            "KOSPI": kospi_flow,
            "KOSDAQ": kosdaq_flow,
        },
        "indicators": indicators_out,
        "synthesis": synthesis,
        "news": {
            "macro": news_macro,
            "kr": news_kr,
        },
    }

    # 5. JSON & JS 내보내기
    export_indicator_data(payload, json_path=os.path.join(base_dir, "indicator_data.json"))

    # 6. 텔레그램 리포트 출력 & 전송
    msg_text = build_telegram_report(payload, now_str, config.get("dashboard_url", ""))
    try:
        print("\n" + msg_text + "\n")
    except Exception:
        print("리포트 생성 완료")

    telegram_token = os.environ.get("TELEGRAM_TOKEN")
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if telegram_token and telegram_chat_id:
        send_telegram_message(telegram_token, telegram_chat_id, msg_text)
    else:
        print("[안내] TELEGRAM_TOKEN 및 TELEGRAM_CHAT_ID 환경변수가 설정되지 않아 콘솔 출력만 진행했습니다.")


if __name__ == "__main__":
    main()
