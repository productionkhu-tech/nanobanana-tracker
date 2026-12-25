"""Read SQLite, build docs/data.json. Pure aggregation; no secrets touched."""
from __future__ import annotations
import json
import re
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DB_PATH = REPO / "app" / "db.sqlite"
OUT_PATH = REPO / "docs" / "data.json"

NANOBANANA_SERVICES = {"Gemini API", "Vertex AI"}


def is_image_line(line_item: str) -> bool:
    """이미지 청구 줄인가. 지금 이름은 전부 'gpt-image…' 지만, 이름이 바뀌어도(예: 'chatgpt-image-1 image, output')
    **모델 이름에** image 가 있으면 이미지다. 토큰 종류(', image, output')로는 판단하지 않는다 — 출력 줄만 들어가고
    입력 줄은 빠져 반만 세게 된다. 이름으로 알 수 없는 모델은 「확인 필요」(find_unknown_billing)로 뜬다.
    주간 리포트(collect.is_image_line)와 같은 규칙이어야 두 사이트가 맞는다."""
    s = (line_item or "").lower().strip()
    return "image" in re.split(r"[\s,]", s, maxsplit=1)[0] or "dall-e" in s or s.startswith("dalle")


# GPT Image 2.6 의 SVG 는 이미지를 그린 뒤 gpt-5.5 가 벡터로 옮기고, 그 값이 청구서에
# 'gpt-5.5-2026-04-23, input/output' 줄로 따로 찍힌다(저화질 SVG 는 비용의 약 85%).
# 이미지를 만드는 데 든 돈이라 같이 센다.
# ★ 날짜를 건다: 이 키는 이미지 전용이 아니다. 2026-09-24 에 SVG 와 무관한 gpt-5.5 $0.64 가 있다.
#   SVG 는 2026-11-05 부터이고, 그날 줄 $1.18 이 SVG 실행들이 보고한 변환비 합 $1.17 과 맞는다.
#   같은 키로 gpt-5.5 를 다른 데 쓰면 그 값도 여기 잡힌다 — 그래서 그런 일은 다른 키로 할 것.
SVG_CONVERT_SINCE = "2026-11-05"
SVG_CONVERT_LABEL = "gpt-5.5 (SVG 변환)"


def is_counted_line(line_item: str, date: str) -> bool:
    """대시보드에 들어가는 OpenAI 청구 줄인가: 이미지 줄 전부 + SVG 를 시작한 날부터의 변환 줄."""
    if is_image_line(line_item):
        return True
    return date >= SVG_CONVERT_SINCE and (line_item or "").lower().startswith("gpt-5.5")


def consolidate_openai_model(line_item: str) -> str:
    r"""토큰 종류(image/text, input/output)는 모델 하나로 합치되 모델은 구분한다.

    line_item 실측 형태 (2026-09-09):
      'gpt-image-2-2026-04-21 image, output'   → gpt-image-2      (날짜 스냅샷 제거)
      'gpt-image-2.5-sunburst image, output'   → gpt-image-2.5-sunburst
      'gpt-image-2.5-flare text, input'        → gpt-image-2.5-flare
    예전 정규식 (gpt-image-\d+) 는 '2.5' 의 '.' 에서 끊겨 2.5 계열이 전부
    gpt-image-2 로 뭉개졌다 (비용 누락은 아니고 분류만 오염).
    """
    s = (line_item or "").lower()
    m = re.match(r"(gpt-image-[0-9.]+(?:-[a-z]+)*?)(?:-\d{4}-\d{2}-\d{2})?(?:[\s,]|$)", s)
    if m: return m.group(1)
    m = re.match(r"(dall-e\s*\d+)", s)
    if m: return m.group(1).replace("  ", " ")
    if s.startswith("gpt-5.5"): return SVG_CONVERT_LABEL
    if is_image_line(s):        # 이름 짜임이 바뀐 이미지 모델 — 토큰 종류 · 날짜만 떼고 이름 그대로
        return re.sub(r"-\d{4}-\d{2}-\d{2}$", "", re.split(r"[\s,]", s, maxsplit=1)[0]) or line_item
    return line_item


def consolidate_seedream_model(config_name: str) -> str:
    """BytePlus ConfigName 정리: 리소스팩 접미사 제거해 모델 단위로 묶음."""
    s = config_name or "(unknown)"
    return re.sub(r"-Pack-.*$", "", s, flags=re.IGNORECASE)


# 앱 기록(appgw)의 업체 코드 → 화면 이름. 모르는 업체가 새로 와도 코드 그대로 보인다.
APPGW_VENDORS = {"bfl": "FLUX", "recraft": "Recraft", "ideogram": "Ideogram", "meta": "Muse"}


def appgw_model_label(category: str) -> str:
    """'bfl/flux-3.1-image' → 'FLUX · flux-3.1-image'"""
    prov, _, model = category.partition("/")
    return f"{APPGW_VENDORS.get(prov, prov)} · {model}"


def utc_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def pacific_today_str() -> str:
    """US/Pacific date — matches GCP billing day boundary."""
    # PDT (Mar–Nov) = UTC-7, PST = UTC-8. Conservative approx using -7
    # is wrong for winter; use zoneinfo for correctness.
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:
        # Fallback: assume PDT (May-Oct in NA). Sufficient for our use case.
        return (datetime.now(timezone.utc) - timedelta(hours=7)).strftime("%Y-%m-%d")


def today_str_for_source(source: str) -> str:
    """Return the 'today' date string in the timezone the collector used for that source.

    GCP rows are bucketed in America/Los_Angeles (matches GCP billing UI).
    OpenAI rows are bucketed in UTC (matches OpenAI Admin API).
    BytePlus rows are bucketed in the provider's billing day (~UTC+8).
    """
    source = source.removesuffix("_evikia")
    if source == "gcp":
        return pacific_today_str()
    if source == "byteplus":
        return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    return utc_today_str()


def fetch_rows(c):
    return list(c.execute(
        "SELECT source, category, date, request_count, image_count, cost_usd, gross_cost, "
        "       cost_krw "
        "FROM usage_daily ORDER BY date"
    ))


def fetch_sync(c):
    out = {}
    for r in c.execute("SELECT source, last_run_ts, last_data_ts, status, error_msg FROM sync_log"):
        out[r["source"]] = dict(r)
    return out


def fetch_meta(c):
    out = {}
    try:
        for r in c.execute("SELECT key, value FROM meta"):
            out[r["key"]] = r["value"]
    except Exception:
        pass
    return out


def iso_week_monday(d_iso: str) -> str:
    """Return the Monday-of-week date (ISO 8601) for the given YYYY-MM-DD string."""
    dt = datetime.fromisoformat(d_iso)
    monday = dt - timedelta(days=dt.weekday())
    return monday.strftime("%Y-%m-%d")


def build_fx_map(rows, latest_rate):
    """GCP 행의 (원화, 달러) 쌍에서 그 시점 GCP가 실제 적용한 환율을 역산한다.

    달러 청구 소스(OpenAI/BytePlus)의 원화 환산에 쓴다. 예전엔 '최신 환율 하나'를
    과거 전 기간에 일괄 적용해서, 환율이 높던 달의 비용이 과소 표시됐다
    (2026-08-28 실측: 7월 GPT가 ₩581,027 = 5.72% 과소, 전체 3.32% 과소).
    GCP 환율은 월 단위로 고정되므로 일별 → 월별 → 인접 월 순으로 폴백한다.
    """
    day_acc: dict[str, list[float]] = {}
    for r in rows:
        if r["source"] != "gcp":
            continue
        usd = r["cost_usd"] or 0.0
        krw = (r["cost_krw"] if "cost_krw" in r.keys() else None) or 0.0
        if usd > 0 and krw > 0:
            a = day_acc.setdefault(r["date"], [0.0, 0.0])
            a[0] += krw
            a[1] += usd
    day_rate = {d: k / u for d, (k, u) in day_acc.items() if u > 0}
    mon_acc: dict[str, list[float]] = {}
    for d, (k, u) in day_acc.items():
        a = mon_acc.setdefault(d[:7], [0.0, 0.0])
        a[0] += k
        a[1] += u
    month_rate = {m: k / u for m, (k, u) in mon_acc.items() if u > 0}
    months = sorted(month_rate)

    def fx_for(date: str) -> float:
        if date in day_rate:
            return day_rate[date]
        m = date[:7]
        if m in month_rate:
            return month_rate[m]
        earlier = [x for x in months if x <= m]
        if earlier:
            return month_rate[earlier[-1]]     # 가장 가까운 이전 달
        if months:
            return month_rate[months[0]]       # GCP 데이터보다 앞선 기간
        return latest_rate                     # GCP 행이 전혀 없을 때

    return fx_for, month_rate


def build_source_view(rows, source, include_pred, normalize_cat, primary_label, fx_for=None):
    """fx_for: 날짜 -> 그 시점 환율. 원본이 USD인 소스(OpenAI/BytePlus)의 KRW
    환산에 쓴다. GCP는 행에 실제 청구 KRW(cost_krw)가 있어 환율을 쓰지 않는다."""
    # Use the date convention this source's collector wrote (Pacific for GCP, UTC for OpenAI).
    today = today_str_for_source(source)
    today_dt = datetime.fromisoformat(today)
    yesterday = (today_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    week_start = (today_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    last_week_same_day = (today_dt - timedelta(days=7)).strftime("%Y-%m-%d")
    month_start = today_dt.replace(day=1).strftime("%Y-%m-%d")
    last_month_dt = (today_dt.replace(day=1) - timedelta(days=1)).replace(day=1)
    last_month_start = last_month_dt.strftime("%Y-%m-%d")
    last_month_end = today_dt.replace(day=1).strftime("%Y-%m-%d")
    year_start = today_dt.replace(month=1, day=1).strftime("%Y-%m-%d")
    # 시계열 시작은 '364일 전'과 '연초' 중 더 이른 쪽.
    # 364일만 쓰면 윤년 12/31에 series가 1/2부터 시작해 1/1이 빠지고,
    # totals.year(원본 dict 기준)와 Σdaily 가 어긋난다. (2028-12-31 재현 확인)
    year_ago = min((today_dt - timedelta(days=364)).strftime("%Y-%m-%d"), year_start)

    daily_cost: dict[str, float] = {}
    by_cat_cost: dict[str, dict[str, float]] = {}
    daily_krw: dict[str, float] = {}
    by_cat_krw: dict[str, dict[str, float]] = {}
    krw_exact = False   # True면 실제 청구 원화, False면 최신 환율로 추정

    for r in rows:
        if r["source"] != source: continue
        if not include_pred(r["category"], r["date"]): continue
        d = r["date"]
        cost = r["cost_usd"] or 0.0
        cat = normalize_cat(r["category"])
        daily_cost[d] = daily_cost.get(d, 0.0) + cost
        by_cat_cost.setdefault(cat, {})
        by_cat_cost[cat][d] = by_cat_cost[cat].get(d, 0.0) + cost

        # 원본 KRW가 있으면 그대로(=실제 청구액), 없으면 '그 날짜' 환율로 환산.
        # 최신 환율을 과거에 일괄 적용하면 안 된다 (환율 변동폭 최대 5.7%).
        raw_krw = r["cost_krw"] if "cost_krw" in r.keys() else None
        if raw_krw is not None:
            krw = float(raw_krw)
            krw_exact = True
        else:
            krw = cost * (fx_for(d) if fx_for else 0.0)
        daily_krw[d] = daily_krw.get(d, 0.0) + krw
        by_cat_krw.setdefault(cat, {})
        by_cat_krw[cat][d] = by_cat_krw[cat].get(d, 0.0) + krw

    sumr = lambda src, lo, hi=None: sum(v for d, v in src.items() if d >= lo and (hi is None or d < hi))
    today_cost = daily_cost.get(today, 0.0)
    yesterday_cost = daily_cost.get(yesterday, 0.0)
    week_cost = sumr(daily_cost, week_start)
    last_week_same_cost = daily_cost.get(last_week_same_day, 0.0)
    month_cost = sumr(daily_cost, month_start)
    last_month_cost = sumr(daily_cost, last_month_start, last_month_end)
    year_cost = sumr(daily_cost, year_start)

    # 지난달 '같은 기간'(1일~오늘과 같은 일자). 이번 달 누적(MTD)과 공정하게 비교하려면
    # 지난달 '전체'가 아니라 같은 날짜까지만 잘라야 한다.
    # (예: 8/4에 8월 4일치를 7월 31일치 전체와 비교하면 항상 -90%대가 나옴)
    lm_len = (today_dt.replace(day=1) - timedelta(days=1)).day
    n_days = min(today_dt.day, lm_len)
    lm_td_end = (last_month_end if n_days >= lm_len
                 else last_month_dt.replace(day=n_days + 1).strftime("%Y-%m-%d"))
    last_month_td_cost = sumr(daily_cost, last_month_start, lm_td_end)

    # 같은 기간을 KRW로도 집계 (GCP는 실제 청구액 합, 그 외는 최신 환율 추정)
    today_krw = daily_krw.get(today, 0.0)
    yesterday_krw = daily_krw.get(yesterday, 0.0)
    week_krw = sumr(daily_krw, week_start)
    last_week_same_krw = daily_krw.get(last_week_same_day, 0.0)
    month_krw = sumr(daily_krw, month_start)
    last_month_krw = sumr(daily_krw, last_month_start, last_month_end)
    year_krw = sumr(daily_krw, year_start)
    last_month_td_krw = sumr(daily_krw, last_month_start, lm_td_end)

    series = []
    cur = datetime.fromisoformat(year_ago)
    while cur <= today_dt:
        d = cur.strftime("%Y-%m-%d")
        series.append({"date": d,
                       "cost": round(daily_cost.get(d, 0.0), 4),
                       "krw": round(daily_krw.get(d, 0.0), 2)})
        cur += timedelta(days=1)

    # Monthly buckets — ALL months that have data + current month (zero-fill)
    # Capped at 36 months to keep payload reasonable; tables can scroll.
    months: dict[str, float] = {}
    months_krw: dict[str, float] = {}
    for d, v in daily_cost.items():
        months[d[:7]] = months.get(d[:7], 0.0) + v
    for d, v in daily_krw.items():
        months_krw[d[:7]] = months_krw.get(d[:7], 0.0) + v
    if today_dt.strftime("%Y-%m") not in months:
        months[today_dt.strftime("%Y-%m")] = 0.0
    sorted_months = sorted(months.keys())[-36:]
    monthly = [{"month": k,
                "cost": round(months[k], 4),
                "krw": round(months_krw.get(k, 0.0), 2)} for k in sorted_months]

    cat_table = []
    for cat, by_date in by_cat_cost.items():
        by_date_krw = by_cat_krw.get(cat, {})
        ctoday = by_date.get(today, 0.0)
        cmonth = sumr(by_date, month_start)
        ctotal = sum(by_date.values())
        spark_start_dt = today_dt - timedelta(days=29)
        sparkline = []
        cur2 = spark_start_dt
        while cur2 <= today_dt:
            sparkline.append(round(by_date.get(cur2.strftime("%Y-%m-%d"), 0.0), 4))
            cur2 += timedelta(days=1)
        cat_table.append({
            "category": cat,
            "today": round(ctoday, 4),
            "month": round(cmonth, 4),
            "total": round(ctotal, 4),
            "today_krw": round(by_date_krw.get(today, 0.0), 2),
            "month_krw": round(sumr(by_date_krw, month_start), 2),
            "total_krw": round(sum(by_date_krw.values()), 2),
            "sparkline": sparkline,
        })
    cat_table.sort(key=lambda x: -x["total"])

    # 사용 중단된 미미한 모델은 한 줄로 접는다. 표에 "0.0% / $0.00 / $0.00 / $0.10"
    # 같은 행이 남아 시선을 뺏기 때문. 단 **금액은 절대 버리지 않는다** — 접은 값을
    # '기타' 행에 합산해 Σ(행) == totals 불변식을 유지한다(감사가 이걸 검증함).
    DORMANT_MAX_TOTAL = 1.0    # 누적 $1 미만이고
    live, dormant = [], []     # 이번 달 사용이 0인 것만 대상
    for row in cat_table:
        if row["total"] < DORMANT_MAX_TOTAL and row["month"] == 0 and row["today"] == 0:
            dormant.append(row)
        else:
            live.append(row)
    d_usd = round(sum(r["total"] for r in dormant), 4)
    d_krw = round(sum(r["total_krw"] for r in dormant), 2)
    if dormant and d_usd == 0 and d_krw == 0:
        # 전부 정확히 $0 (무료 티어 등) — 합계에 기여가 없으니 행째로 제거.
        cat_table = live
    elif len(dormant) >= 2:    # 1개뿐이면 접어도 줄 수가 같아 의미 없음
        merged = {
            "category": f"기타 (중단된 모델 {len(dormant)}종)",
            "today": 0.0, "month": 0.0,
            "total": d_usd,
            "today_krw": 0.0, "month_krw": 0.0,
            "total_krw": d_krw,
            "sparkline": [0.0] * len(dormant[0]["sparkline"]),
            "merged_from": [r["category"] for r in dormant],
        }
        cat_table = live + [merged]

    days_into_month = today_dt.day
    last_day_of_month = (today_dt.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    days_in_month_n = last_day_of_month.day
    month_projection = (month_cost / max(days_into_month, 1)) * days_in_month_n if days_into_month >= 1 else 0
    month_projection_krw = (month_krw / max(days_into_month, 1)) * days_in_month_n if days_into_month >= 1 else 0

    def pair(usd_v, krw_v):
        return {"cost": round(usd_v, 4), "krw": round(krw_v, 2)}

    # 소스마다 청구 하루 경계가 달라(GCP=US/Pacific, OpenAI=UTC, BytePlus=UTC+8)
    # 같은 시각에도 'today'가 가리키는 날짜가 다르다. 화면에서 오해가 없도록
    # 각 소스가 기준으로 삼은 날짜와 타임존을 함께 내보낸다.
    DATE_BASIS = {"gcp": "US/Pacific", "openai": "UTC", "byteplus": "UTC+8"}

    return {
        "primary_label": primary_label,
        "krw_exact": krw_exact,   # True = 실제 청구 원화, False = 최신 환율 추정
        "date_basis": DATE_BASIS.get(source, "UTC"),
        "today_date": today,      # 이 소스의 'today'가 실제로 가리키는 날짜
        "totals": {
            "today":              pair(today_cost, today_krw),
            "yesterday":          pair(yesterday_cost, yesterday_krw),
            "week":               pair(week_cost, week_krw),
            "last_week_same_day": pair(last_week_same_cost, last_week_same_krw),
            "month":              pair(month_cost, month_krw),
            "last_month":         pair(last_month_cost, last_month_krw),
            # 지난달 1일~오늘과 같은 일자까지 (MTD 비교용)
            "last_month_to_date": pair(last_month_td_cost, last_month_td_krw),
            "month_projection":   pair(month_projection, month_projection_krw),
            "year":               pair(year_cost, year_krw),
        },
        "category_table": cat_table,
        "daily": series,
        "monthly": monthly,
    }


def build_evikia(nano: dict, seed: dict) -> dict:
    """이비키아 줄 — 우리 합계(totals_combined · sources)와 **별도**. 구글(Gemini · Vertex) + Seedream.

    GPT Image 는 우리 키 ID 로만 세서(collector) 이비키아 몫이 애초에 없다.
    """
    def pair(k):
        n, s = nano["totals"][k], seed["totals"][k]
        return {"cost": round(n["cost"] + s["cost"], 4), "krw": round(n["krw"] + s["krw"], 2),
                "nano": n["cost"], "nano_krw": n["krw"], "seed": s["cost"], "seed_krw": s["krw"]}
    nm, sm = ({m["month"]: m for m in v["monthly"]} for v in (nano, seed))
    zero = {"cost": 0.0, "krw": 0.0}
    monthly = []
    for m in sorted(set(nm) | set(sm)):
        n, s = nm.get(m, zero), sm.get(m, zero)
        if n["cost"] or s["cost"]:
            monthly.append({"month": m, "nano": n["cost"], "seed": s["cost"],
                            "total": round(n["cost"] + s["cost"], 4), "nano_krw": n["krw"],
                            "seed_krw": s["krw"], "total_krw": round(n["krw"] + s["krw"], 2)})
    return {"totals": {k: pair(k) for k in ("month", "last_month", "year")}, "monthly": monthly}


# 청구서에는 있지만 합계에 안 넣는 게 맞다고 확인한 항목. 여기에도 없고 합계에도 안 들어간 항목은
# 「확인 필요」로 화면에 뜬다 — 업체가 이름을 바꾸면 이미지 비용이 알림 없이 빠지기 때문이다.
# 떴을 때: 이미지 비용이면 위 필터(NANOBANANA_SERVICES · is_image_line · collector.is_seedream_line)에,
# 아니면 여기에 넣는다. 그대로 두면 UNKNOWN_DAYS 뒤에 저절로 내려간다.
KNOWN_NOT_IMAGE = {
    "gcp": {"Invoice", "BigQuery", "Cloud Logging", "Firebase Hosting"},      # Invoice = 세금
    "openai": {"_images_count"},                                               # 장수만 담은 행
    "byteplus_other": {"ModelArk_video_generation", "ModelArk_subscription", "Dola-SeedAudio"},
}
UNKNOWN_DAYS = 30
UNKNOWN_MIN_USD = 1.0      # 업체별 합이 이보다 작으면 알리지 않는다


def find_unknown_billing(rows, sync, prev, fx_for) -> list[dict]:
    """최근 UNKNOWN_DAYS 일 청구에서 합계에 안 들어간 모르는 항목 — 업체별 금액 · 종류 수 · 기간.

    저장소 · 화면 · Actions 로그가 공개라 항목 이름은 싣지 않는다(이름은 로컬 실행에서만 찍는다).
    이번에 못 받은 소스는 직전 발행본의 값을 둔다 — 수집 실패로 알림이 꺼지지 않게.
    """
    import settle
    since = (datetime.fromisoformat(utc_today_str()) - timedelta(days=UNKNOWN_DAYS - 1)).strftime("%Y-%m-%d")
    counted = {"gcp": lambda cat, date: cat in NANOBANANA_SERVICES, "openai": is_counted_line,
               "byteplus_other": lambda cat, date: False}
    out = []
    for vendor, source in (("gcp", "gcp"), ("openai", "openai"), ("byteplus", "byteplus_other")):
        if (sync.get(vendor) or {}).get("status") != "ok":
            out += [x for x in (prev or {}).get("unknown_billing") or [] if x.get("vendor") == vendor]
            continue
        hit = [r for r in rows if r["source"] == source and r["date"] >= since and r["cost_usd"]
               and r["category"] not in KNOWN_NOT_IMAGE[source] and not counted[source](r["category"], r["date"])]
        cost = sum(r["cost_usd"] for r in hit)
        if cost < UNKNOWN_MIN_USD:
            continue
        krw = sum(r["cost_krw"] if r["cost_krw"] is not None else r["cost_usd"] * fx_for(r["date"]) for r in hit)
        names = sorted({r["category"] for r in hit})
        out.append({"vendor": vendor, "cost": round(cost, 4), "krw": round(krw, 2), "items": len(names),
                    "first_date": min(r["date"] for r in hit), "last_date": max(r["date"] for r in hit)})
        print(f"[unknown] {vendor}: 합계에 안 들어간 모르는 항목 {len(names)}종 ${cost:.2f}"
              + ("" if settle.IS_CI else " — " + " / ".join(names)))
    return out


def _freeze_settled(rows, prev, sync, views: dict, any_carried: bool) -> None:
    """확정된 달을 app/settled/YYYY-MM.json 으로 보관한다 (CI 만). 규칙은 settle.py.

    보관 조건: 모든 소스가 이번 실행에서 정상 수집 + 그 달 소스별 값(USD·원화)이
    직전 발행본과 같음 — 서로 다른 두 번의 수집이 같은 값을 냈을 때만 굳힌다.
    """
    import settle
    if not settle.IS_CI:
        return
    cands = settle.freeze_candidates()
    if not cands:
        return
    if (any_carried or not prev or set(sync) != set(settle.SOURCES)
            or any(v.get("status") != "ok" for v in sync.values())):
        print(f"[settled] {cands[0]}.. 보관 보류 — 이번 실행에 수집 실패한 소스가 있음(다음 실행에 다시)")
        return
    zero = {"cost": 0.0, "krw": 0.0}
    for m in cands:
        diffs = []
        for key, view in views.items():
            new = next((x for x in view["monthly"] if x["month"] == m), zero)
            old_src = (prev.get("sources") or {}).get(key) or {}
            old = next((x for x in old_src.get("monthly") or [] if x["month"] == m), zero)
            if abs(new["cost"] - old["cost"]) > 0.005 or abs(new.get("krw", 0) - old.get("krw", 0)) > 1.0:
                diffs.append(f"{key} ${old['cost']:.2f}→${new['cost']:.2f}")
        if diffs:
            print(f"[settled] {m} 보관 보류 — 직전 발행본과 다름({', '.join(diffs)}). 다음 실행에 다시")
            continue
        m_rows = [dict(r) for r in rows if r["date"][:7] == m and settle.in_scope(r)]
        p = settle.write_archive(m, m_rows)
        print(f"[settled] {m} 확정 보관 → app/settled/{p.name} ({len(m_rows)}줄)")


def _load_prev_output():
    """직전 발행된 data.json (CI에선 직전 커밋본). 없거나 깨졌으면 None."""
    try:
        if OUT_PATH.exists():
            return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def main() -> None:
    c = sqlite3.connect(str(DB_PATH))
    c.row_factory = sqlite3.Row
    rows = fetch_rows(c)
    sync = fetch_sync(c)
    meta = fetch_meta(c)
    c.close()

    prev = _load_prev_output()

    # 최신 환율 — USD 청구 소스(OpenAI/BytePlus)의 원화 '추정'에만 사용.
    # GCP는 행에 실제 청구 KRW가 있어 이 값을 쓰지 않는다.
    fx_rate = 1450.0
    fx_source = "fallback"
    try:
        if meta.get("krw_per_usd"):
            fx_rate = float(meta["krw_per_usd"])
            fx_source = meta.get("fx_source", "gcp_billing_export")
    except Exception:
        pass

    def view_or_carry(source_key, prev_key, build_fn):
        """이번 실행에서 이 소스를 못 받았는데 직전 data.json에 유효 데이터가 있으면
        직전 뷰를 그대로 유지(carry-forward). 일시 API 장애 때 $0으로 덮어써
        사용량이 '사라져 보이는' 사고 방지 (2026-07-21 OpenAI timeout 사고).

        실패 여부는 sync_log 로 본다 — 행이 있는지만 보면 안 된다. 확정 보관본(settled)의 옛 달
        행이 늘 있어서, 수집이 실패해도 '행 있음'이 돼 이번 달이 $0 으로 나갔다(2026-12-10~25)."""
        failed = (sync.get(source_key) or {}).get("status") != "ok"
        has_rows = any(r["source"] == source_key for r in rows)
        if (failed or not has_rows) and prev:
            prev_src = (prev.get("sources") or {}).get(prev_key) or {}
            prev_year = ((prev_src.get("totals") or {}).get("year") or {}).get("cost", 0)
            if prev_year and prev_year > 0:
                print(f"[build] {prev_key}: 이번 수집 실패 — carrying forward previous data "
                      f"(year=${prev_year})")
                keep = {k: prev_src[k] for k in
                        ("primary_label", "totals", "category_table", "daily", "monthly",
                         "krw_exact", "date_basis", "today_date", "unknown_month")
                        if k in prev_src}
                return keep, True
        return build_fn(), False

    # 구글을 못 받은 실행: 보관본의 옛 달 환율로 이번 달 GPT · Seedream 원화를 셈하지 않게 직전 발행본의 환율을 쓴다.
    fx_rows = rows
    if (sync.get("gcp") or {}).get("status") != "ok" and prev:
        have = {r["date"] for r in rows if r["source"] == "gcp"}
        fx_rows = list(rows) + [
            {"source": "gcp", "date": x["date"], "cost_usd": x["cost"], "cost_krw": x.get("krw")}
            for x in ((prev.get("sources") or {}).get("nanobanana") or {}).get("daily") or []
            if x["date"] not in have]
        if fx_source == "fallback" and prev.get("approx_krw_per_usd"):
            fx_rate, fx_source = float(prev["approx_krw_per_usd"]), prev.get("fx_source", fx_source)
    fx_for, fx_month_rate = build_fx_map(fx_rows, fx_rate)
    if fx_month_rate:
        _ms = sorted(fx_month_rate)
        print(f"[build] fx 월별 환율 {len(_ms)}개월: "
              + ", ".join(f"{m}={fx_month_rate[m]:.2f}" for m in _ms[-4:]))
    nano, nano_carried = view_or_carry("gcp", "nanobanana", lambda: build_source_view(
        rows, source="gcp",
        include_pred=lambda cat, date: cat in NANOBANANA_SERVICES,
        normalize_cat=lambda cat: cat,
        primary_label="NanoBanana"))
    openai, oa_carried = view_or_carry("openai", "openai", lambda: build_source_view(
        rows, source="openai",
        include_pred=is_counted_line,
        normalize_cat=consolidate_openai_model,
        primary_label="GPT Image", fx_for=fx_for))
    seed, seed_carried = view_or_carry("byteplus", "seedream", lambda: build_source_view(
        rows, source="byteplus",
        include_pred=lambda cat, date: True,
        normalize_cat=consolidate_seedream_model,
        primary_label="Seedream", fx_for=fx_for))

    # 그 외 업체 — 청구 API 대신 사내 이미지 앱의 기록으로 센다(collector.collect_appgw)
    etc, etc_carried = view_or_carry("appgw", "etc", lambda: {
        **build_source_view(rows, source="appgw",
                            include_pred=lambda cat, date: True,
                            normalize_cat=appgw_model_label,
                            primary_label="그 외 업체", fx_for=fx_for),
        "unknown_month": int(meta.get("appgw_unknown_month") or 0)})

    # 이비키아 — 합계와 별도. 한 소스라도 이번에 못 받았으면 직전 값을 둔다(반쪽 금액을 내지 않는다).
    if (nano_carried or seed_carried) and prev and prev.get("evikia"):
        evikia = prev["evikia"]
    else:
        evikia = build_evikia(*(build_source_view(
            rows, source=s, include_pred=p, normalize_cat=n, primary_label="이비키아", fx_for=fx_for)
            for s, p, n in (("gcp_evikia", lambda cat, date: cat in NANOBANANA_SERVICES, lambda cat: cat),
                            ("byteplus_evikia", lambda cat, date: True, consolidate_seedream_model))))

    # 알림 하나 때문에 발행이 멈추지 않게 한다. 실패하면 직전 값을 둔다.
    try:
        unknown_billing = find_unknown_billing(rows, sync, prev, fx_for)
    except Exception as e:
        print(f"[unknown] 확인 실패(발행에는 영향 없음): {type(e).__name__}")
        unknown_billing = (prev or {}).get("unknown_billing") or []

    # 소스별 '마지막 성공 수집 시각'. 정상 수집이면 지금, carry-forward면 직전
    # 발행본의 값을 계승 → "언제부터 갱신 지연 중"인지 대시보드가 표시할 수 있음.
    now_ts_ = int(datetime.now(timezone.utc).timestamp())
    def last_ok_ts(prev_key, carried):
        if not carried:
            return now_ts_
        if prev:
            prev_src = (prev.get("sources") or {}).get(prev_key) or {}
            return prev_src.get("last_ok_ts") or prev.get("last_refresh_ts")
        return None
    nano_ok_ts = last_ok_ts("nanobanana", nano_carried)
    oa_ok_ts   = last_ok_ts("openai", oa_carried)
    seed_ok_ts = last_ok_ts("seedream", seed_carried)
    etc_ok_ts  = last_ok_ts("etc", etc_carried)

    # 합계에 들어가는 소스 — (combined_* 의 칸 이름, 소스 뷰)
    parts = (("nano", nano), ("gpt", openai), ("seed", seed), ("etc", etc))
    names = [n for n, _ in parts]

    combined = {}
    for k in ("today", "yesterday", "week", "last_week_same_day",
              "month", "last_month", "last_month_to_date", "month_projection", "year"):
        combined[k] = {
            "cost": round(sum(v["totals"][k]["cost"] for _, v in parts), 4),
            "krw": round(sum(v["totals"][k].get("krw") or 0.0 for _, v in parts), 2),
        }

    def add_totals(row, usd, krw):
        """row 에 소스별 칸(nano · nano_krw …)과 합계(total · total_krw)를 붙인다."""
        row.update({n: usd[n] for n in names})
        row["total"] = round(sum(usd.values()), 4)
        row.update({f"{n}_krw": round(krw[n], 2) for n in names})
        row["total_krw"] = round(sum(krw.values()), 2)
        return row

    def zip_by(field, key, keep):
        """소스별 daily/monthly 를 날짜(달) 키의 합집합으로 합친다.
        소스마다 '오늘'의 시간대가 달라서(Pacific/UTC/UTC+8) 배열 인덱스로 짝지으면
        마지막 날짜가 다를 때 하루씩 밀린다."""
        maps = {n: {x[key]: x for x in v[field]} for n, v in parts}
        keys_ = sorted(set().union(*maps.values()))[-keep:]
        return [add_totals({key: d},
                           {n: maps[n].get(d, {}).get("cost", 0.0) for n in names},
                           {n: maps[n].get(d, {}).get("krw", 0.0) for n in names}) for d in keys_]

    combined_daily = zip_by("daily", "date", 366)
    combined_monthly = zip_by("monthly", "month", 36)

    # Weekly buckets (ISO Monday-Sunday) — last 12 weeks
    today_dt = datetime.fromisoformat(utc_today_str())
    this_monday = today_dt - timedelta(days=today_dt.weekday())
    weeks_acc = {}
    ZERO_W = {f: 0.0 for n in names for f in (n, f"{n}_krw")}
    for d in combined_daily:
        acc = weeks_acc.setdefault(iso_week_monday(d["date"]), dict(ZERO_W))
        for f in ZERO_W:
            acc[f] += d[f]
    combined_weekly = []
    today_str = today_dt.strftime("%Y-%m-%d")
    for i in range(11, -1, -1):
        wmon = (this_monday - timedelta(weeks=i))
        wkey = wmon.strftime("%Y-%m-%d")
        wsun = wmon + timedelta(days=6)
        wsun_str = wsun.strftime("%Y-%m-%d")
        in_progress = (wkey <= today_str <= wsun_str)
        b = weeks_acc.get(wkey, dict(ZERO_W))
        row = add_totals({
            "week_start": wkey,
            "week_end": wsun_str,
            "label": f"{wmon.month}/{wmon.day} – {wsun.month}/{wsun.day}" + (" (진행 중)" if in_progress else ""),
            "in_progress": in_progress,
        }, {n: b[n] for n in names}, {n: b[f"{n}_krw"] for n in names})
        row.update({n: round(b[n], 4) for n in names})
        combined_weekly.append(row)

    # Single unified last-refresh timestamp
    sync_ts_candidates = [v.get("last_run_ts") for v in sync.values() if v.get("last_run_ts")]
    last_refresh_ts = max(sync_ts_candidates) if sync_ts_candidates else None
    sync_status = "ok" if all(v.get("status") == "ok" for v in sync.values()) else "error"

    # fx_rate / fx_source 는 main() 상단에서 이미 계산됨 (소스 뷰 생성 시 필요)

    today_dt = datetime.fromisoformat(utc_today_str())
    payload = {
        "schema_version": 11,  # +unknown_billing (합계에 안 들어간 모르는 청구 항목)
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "approx_krw_per_usd": round(fx_rate, 4),
        "fx_source": fx_source,
        "last_refresh_ts": last_refresh_ts,
        "sync_status": sync_status,
        "current_year": today_dt.year,
        "year_start_date": today_dt.strftime("%Y-01-01"),
        "today_date": today_dt.strftime("%Y-%m-%d"),
        "totals_combined": combined,
        "combined_daily": combined_daily,
        "combined_weekly": combined_weekly,
        "combined_monthly": combined_monthly,
        "sources": {
            "nanobanana": {**nano, "tag_color": "#7c3aed", "carried_forward": nano_carried,
                           "last_ok_ts": nano_ok_ts},
            "openai":     {**openai, "tag_color": "#10a37f", "carried_forward": oa_carried,
                           "last_ok_ts": oa_ok_ts},
            "seedream":   {**seed, "tag_color": "#2563eb", "carried_forward": seed_carried,
                           "last_ok_ts": seed_ok_ts},
            # 그 외 업체(FLUX · Recraft · Ideogram · Muse) — 청구서가 아니라 사내 이미지 앱의 기록
            "etc":        {**etc, "tag_color": "#b45309", "carried_forward": etc_carried,
                           "last_ok_ts": etc_ok_ts},
        },
        "evikia": evikia,      # 위 합계 어디에도 안 들어간 별도 금액
        "unknown_billing": unknown_billing,   # 위 합계에 안 들어간 모르는 청구 항목(최근 30일). 비어 있으면 정상
        "notes": {
            "currency": "USD 정가(list) 기준 — Free Tier 차감 전 사용량 측정값",
            "fx": "1 USD ≈ 1,450원으로 환산 (실제 GCP 청구 KRW와 환율·세금으로 다를 수 있음)",
            "delays": "GCP 빌링 export 1~24시간 지연, OpenAI Admin API 30~60분 지연, BytePlus 분할청구 30분~1일 지연, 그 외 업체(앱 기록) 수 분",
            "schedule": "GitHub Actions cron 5분 주기 자동 수집 (PC 무관)",
        },
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {OUT_PATH} ({OUT_PATH.stat().st_size} bytes)")

    # 발행본을 먼저 쓴 뒤에 보관한다 — 보관에서 무슨 일이 나도 발행은 막지 않는다.
    try:
        _freeze_settled(rows, prev, sync,
                        {"nanobanana": nano, "openai": openai, "seedream": seed, "etc": etc},
                        nano_carried or oa_carried or seed_carried or etc_carried)
    except Exception as e:
        print(f"[settled] 보관 실패(발행에는 영향 없음): {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
