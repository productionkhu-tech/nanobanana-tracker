"""Pull usage from GCP Billing Export (BigQuery), OpenAI Admin API, and
BytePlus Billing API (Seedream) into SQLite."""
from __future__ import annotations
import hashlib
import hmac
import json
import math
import os
import re
import time
import traceback
import urllib.parse
from pathlib import Path
from datetime import datetime, timedelta, timezone

import requests
from google.cloud import bigquery
from google.oauth2 import service_account

import settle
from db import conn, get_meta, set_meta, update_sync, upsert_usage
from keys import Keys, load

GCP_BILLING_TABLE = (
    "studiofreewillusion-ta.nanobananaTA."
    "gcp_billing_export_resource_v1_01432A_47DF68_7BCECB"
)
# 위 테이블은 '결제 계정' 단위라 같은 계정에 연결된 모든 프로젝트의 비용이 들어온다.
# 이 필터가 없으면 다른 프로젝트의 Gemini · Vertex 비용이 NanoBanana 로 잡힌다.
GCP_USAGE_PROJECT = "studiofreewillusion-ta"
# 이비키아는 버리지 않고 **따로** 센다 — source 이름을 '<소스>_evikia' 로 갈라 저장해 우리 합계에는
# 안 들어가고, build.py 가 '이비키아' 줄로만 보인다(2026-12-25 사용자: "뺀다기보단 분리").
GCP_EVIKIA_PROJECT = "studiofreewillusion-evikia"


def is_evikia_bp(project: str | None) -> bool:
    """BytePlus 청구 줄의 Project 가 이비키아인가 — 'evikia' · 'evikia_dev_stg' …"""
    return (project or "").strip().lower().startswith("evikia")


# ── BytePlus (Seedream) ──
BP_HOST = "open.byteplusapi.com"
BP_REGION = "ap-southeast-1"
BP_SERVICE = "billing"
BP_VERSION = "2022-01-01"
BP_IMAGE_PRODUCT = "Smart_Drawing_T2I"   # ModelArk 이미지 생성(Seedream) 청구 제품명


def bp_kind(it: dict) -> str:
    """BytePlus 청구 한 줄 → 'image'(Seedream · 합계에 셈) · 'video'(Seedance · 버림) · 'other'(「확인 필요」 후보).

    제품명이 BP_IMAGE_PRODUCT 면 이미지다. BytePlus 가 제품명을 바꿔도 이름만으로 분명하면 가른다.
    영상을 이미지보다 먼저 본다 — Smart_Drawing_T2V 처럼 바뀌면 'drawing' 에 걸려 영상 비용이 이미지 합계에 들어간다.
    영상과 Seedream 이름이 같이 있으면 조용히 버리지 않고 'other' 로 둔다. 리소스팩 구매 · 구독은 사용액이 아니라서
    세지 않는다(Seedance 팩은 영상, Seedream 팩은 'other').
    주간 리포트(collect.bp_other_kind)와 같은 규칙이어야 두 사이트가 맞는다."""
    p = str(it.get("Product") or "")
    if p == BP_IMAGE_PRODUCT:
        return "image"
    name = f"{p} {it.get('Element') or ''} {it.get('ConfigName') or ''}"
    if re.search(r"video|seedance|[tirv]2v", name, re.I):
        return "other" if re.search(r"seedream|seedraw", name, re.I) else "video"
    if re.search(r"pack|subscription", p, re.I):
        return "other"
    return "image" if re.search(r"seedream|seedraw|drawing|t2i|image_?gen", name, re.I) else "other"


def is_seedream_line(it: dict) -> bool:
    return bp_kind(it) == "image"


def _now_ts() -> int:
    return int(time.time())


def _since_date(since: str | None) -> str:
    """원본에서 받기 시작할 날짜 'YYYY-MM-01'. 그 전 달들은 확정 보관본(settle.py)이 채운다."""
    return f"{since or settle.plan()[0]}-01"


# OpenAI Usage/Costs API 는 최근 1년치만 준다. 그보다 이른 start_time 은 400
# ("Earliest supported start date: YYYY-MM-DD (UTC)"). 고정 시작일(2025-12-06)을 쓰던
# 시절, 2026-12-07 에 그 날짜가 창 밖으로 밀려 GPT 수집이 통째로 멈췄다.
# - UTC 자정 정렬: 1d 버킷이 start_time 기준으로 잘리므로 자정이 아니면 날짜가 어긋난다.
# - 364일: 계산 직후 자정을 넘겨 요청이 가도 창 안에 있도록 하루 여유.
# 이 창보다 오래된 날은 API 로 다시 못 받는다 → 옛 조직은 legacy_openai_costs.json 이 메운다.
OA_LOOKBACK_DAYS = 364


def _openai_min_start() -> int:
    return (_now_ts() // 86400 - OA_LOOKBACK_DAYS) * 86400


def collect_gcp(keys: Keys, since: str | None = None) -> tuple[int, int | None, str | None]:
    """Returns (rows_written, last_data_ts, error_msg). since='YYYY-MM' 달부터만 조회."""
    since_date = _since_date(since)
    creds = service_account.Credentials.from_service_account_file(
        str(keys.gcp_sa_path),
        scopes=["https://www.googleapis.com/auth/bigquery"],
    )
    client = bigquery.Client(credentials=creds, project=keys.gcp_project)

    # Match GCP Billing UI semantics exactly:
    #   * include ALL cost_types (regular + tax + adjustment) — tax rows arrive
    #     at month-end; excluding them under-reports the actual invoice amount.
    #   * use SUM(cost) without subtracting credits — this matches the
    #     user's reference query and "Total billed amount" on the invoice.
    #   * convert to USD using each row's currency_conversion_rate (the rate
    #     GCP itself applied for that day's billing).
    # Date bucketing uses 'US/Pacific' to align with GCP billing day boundaries
    # (Korean accounts still bill on Pacific time).
    # cost_krw = 청구 통화 원본 합계. 그날 GCP가 적용한 환율이 이미 반영된
    # 실제 청구액이므로, 대시보드 원화 표시는 이 값을 그대로 써야 청구서와 일치.
    # (USD로 바꾼 뒤 최신 환율로 되돌리면 과거 월이 최대 5% 이상 어긋남)
    sql = f"""
    SELECT
      CAST(DATE(usage_start_time, 'America/Los_Angeles') AS STRING) AS day,
      project.id AS project,
      service.description AS service,
      SUM(SAFE_DIVIDE(CAST(cost AS NUMERIC), currency_conversion_rate)) AS cost_usd,
      SUM(SAFE_DIVIDE(CAST(cost AS NUMERIC), currency_conversion_rate)) AS gross_cost,
      SUM(CAST(cost AS NUMERIC)) AS cost_krw
    FROM `{GCP_BILLING_TABLE}`
    WHERE usage_start_time >= TIMESTAMP_SUB(TIMESTAMP('{since_date}'), INTERVAL 1 DAY)
      AND DATE(usage_start_time, 'America/Los_Angeles') >= '{since_date}'
      AND project.id IN ('{GCP_USAGE_PROJECT}', '{GCP_EVIKIA_PROJECT}')
      AND currency_conversion_rate IS NOT NULL
      AND currency_conversion_rate > 0
    GROUP BY day, project, service
    ORDER BY day DESC, service
    """

    rows_out = []
    latest_day = None
    for row in client.query(sql).result():
        day = row["day"]
        ours = row["project"] == GCP_USAGE_PROJECT
        rows_out.append({
            "source": "gcp" if ours else "gcp_evikia",
            "category": row["service"] or "(unknown)",
            "date": day,
            "request_count": None,
            "image_count": None,
            "cost_usd": float(row["cost_usd"] or 0),
            "gross_cost": float(row["gross_cost"] or 0),
            "cost_krw": float(row["cost_krw"] or 0),
        })
        if ours and (latest_day is None or day > latest_day):
            latest_day = day

    last_data_ts = None
    if latest_day:
        last_data_ts = int(datetime.fromisoformat(latest_day).replace(tzinfo=timezone.utc).timestamp())

    # Pull the latest currency_conversion_rate (today's GCP-applied USD→local rate)
    fx_rate = None
    try:
        fx_sql = f"""
        SELECT currency, currency_conversion_rate AS rate
        FROM `{GCP_BILLING_TABLE}`
        WHERE currency_conversion_rate IS NOT NULL
          AND currency_conversion_rate > 0
        ORDER BY usage_start_time DESC
        LIMIT 1
        """
        for r in client.query(fx_sql).result():
            fx_rate = float(r["rate"] or 0)
            print(f"[fx] latest GCP rate: {r['currency']}/USD = {fx_rate}")
            break
    except Exception as e:
        print(f"[fx] could not fetch latest rate: {e}")

    with conn() as c:
        n = upsert_usage(c, rows_out)
        update_sync(c, "gcp", _now_ts(), last_data_ts, "ok")
        if fx_rate and fx_rate > 100:  # sanity check (KRW typically 1300-1500)
            set_meta(c, "krw_per_usd", f"{fx_rate:.4f}")
            set_meta(c, "fx_source", "gcp_billing_export")
    return n, last_data_ts, None


def _find_api_key_id(admin_key: str, target_secret: str) -> str | None:
    """Locate the api_key_id whose redacted_value matches the last 4 chars of target_secret.

    Org has many keys (chat / audio / etc.); we want costs filtered to just ours.
    Result is cached in meta table so we don't re-query every cron run.
    """
    suffix = target_secret[-4:]
    headers = {"Authorization": f"Bearer {admin_key}"}
    try:
        projs = requests.get("https://api.openai.com/v1/organization/projects",
                             headers=headers, timeout=30).json().get("data", [])
    except Exception as e:
        print(f"[oa] project list failed: {e}")
        return None
    for p in projs:
        try:
            keys = requests.get(
                f"https://api.openai.com/v1/organization/projects/{p['id']}/api_keys",
                headers=headers, timeout=30).json().get("data", [])
        except Exception:
            continue
        for k in keys:
            redacted = k.get("redacted_value") or ""
            if redacted.endswith(suffix):
                print(f"[oa] resolved api_key_id={k['id']} (name={k.get('name')!r}, project={p['id']})")
                return k["id"]
    print(f"[oa] no api_key matched suffix '{suffix}'")
    return None


def _openai_paginate(endpoint: str, admin_key: str, start: int, end: int,
                     limit: int = 31, group_by: list[str] | None = None,
                     api_key_ids: list[str] | None = None):
    url = f"https://api.openai.com/v1/organization/{endpoint}"
    headers = {"Authorization": f"Bearer {admin_key}"}
    params: dict = {
        "start_time": start,
        "end_time": end,
        "bucket_width": "1d",
        "limit": limit,
    }
    if group_by:
        params["group_by"] = group_by
    if api_key_ids:
        params["api_key_ids"] = api_key_ids
    while True:
        # OpenAI Admin API가 간헐적으로 매우 느려짐(CI에서 60s 초과 관측).
        # 페이지당 3회 재시도 + 90s 타임아웃으로 일시 지연을 흡수.
        last_err = None
        for attempt in range(3):
            try:
                r = requests.get(url, headers=headers, params=params, timeout=90)
                break
            except requests.exceptions.Timeout as e:
                last_err = e
                print(f"[oa] {endpoint} timeout (attempt {attempt+1}/3), retrying...")
        else:
            raise RuntimeError(f"openai {endpoint}: timed out after 3 attempts") from last_err
        if r.status_code != 200:
            raise RuntimeError(f"openai {endpoint} {r.status_code}: {r.text[:300]}")
        body = r.json()
        for bucket in body.get("data", []):
            yield bucket
        if not body.get("has_more"):
            break
        next_page = body.get("next_page")
        if not next_page:
            break
        params["page"] = next_page


def _legacy_openai_lines(keys: Keys) -> dict[tuple[str, str], float]:
    """(date, line_item) -> cost. 2026-09-01 조직 이사 이전(옛 조직) 이력.

    옛 조직 admin 키가 살아있으면 라이브 조회(잔여 사용분·재귀속 반영), 막히면
    저장소에 고정한 legacy_openai_costs.json 스냅샷으로 폴백. 옛 키는 더 이상
    쓰지 않으므로 스냅샷은 시간이 지나도 정확하다. CI 는 매 실행 빈 DB 로
    시작하기 때문에 이 병합이 없으면 과거 이력이 발행본에서 통째로 빠진다.
    """
    ids = [x.strip() for x in keys.openai_legacy_key_ids.split(",") if x.strip()]
    snap = Path(__file__).resolve().parent / "legacy_openai_costs.json"
    snap_rows = (json.loads(snap.read_text(encoding="utf-8")).get("rows", [])
                 if snap.exists() else [])
    lines: dict[tuple[str, str], float] = {}

    def _add_snapshot(before: str | None) -> int:
        n = 0
        for r in snap_rows:
            if before is not None and r["date"] >= before:
                continue
            key = (r["date"], r.get("line_item") or "(unknown)")
            lines[key] = lines.get(key, 0.0) + float(r["cost_usd"] or 0)
            n += 1
        return n

    if keys.openai_legacy_admin and ids:
        win_start = _openai_min_start()
        try:
            for b in _openai_paginate("costs", keys.openai_legacy_admin, win_start,
                                      _now_ts() + 24 * 3600, limit=180,
                                      group_by=["line_item"], api_key_ids=ids):
                ts = b.get("start_time")
                if ts is None:
                    continue
                date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                for res in b.get("results", []):
                    v = float((res.get("amount") or {}).get("value") or 0)
                    if v:
                        key = (date, res.get("line_item") or "(unknown)")
                        lines[key] = lines.get(key, 0.0) + v
            n_live = len(lines)
            # 라이브는 최근 1년 창만 준다 — 창보다 이른 날은 스냅샷으로 채운다(겹침 없음).
            win_day = datetime.fromtimestamp(win_start, tz=timezone.utc).strftime("%Y-%m-%d")
            n_snap = _add_snapshot(before=win_day)
            print(f"[oa] legacy org live: {n_live} lines"
                  + (f" + snapshot before {win_day}: {n_snap} lines" if n_snap else ""))
            return lines
        except Exception as e:
            lines.clear()
            print(f"[oa] legacy org live failed → snapshot: {type(e).__name__}: {str(e)[:100]}")
    if snap_rows:
        _add_snapshot(before=None)
        print(f"[oa] legacy org snapshot: {len(lines)} lines")
    else:
        print("[oa] legacy org: admin/snapshot 둘 다 없음 — 과거 이력 누락 위험!")
    return lines


def collect_openai(keys: Keys, since: str | None = None) -> tuple[int, int | None, str | None]:
    # IMPORTANT: end_time MUST be in the future, otherwise OpenAI omits the
    # current (in-progress) day bucket from the response — this is why "today"
    # showed $0 even though the official OpenAI dashboard had usage. Using
    # +24h ensures the partial today bucket is included.
    end = _now_ts() + 24 * 3600
    # since 달부터만 받는다(그 전은 확정 보관본). 단 OpenAI 1년 창보다 이를 수는 없다.
    since_date = _since_date(since)
    since_ts = int(datetime.fromisoformat(since_date).replace(tzinfo=timezone.utc).timestamp())
    start = max(_openai_min_start(), since_ts)
    if since_ts < start:
        print(f"[oa] WARNING {since_date} 가 OpenAI 보관 기한(1년) 밖 — 확정 보관본이 빠진 달이 있다. "
              f"{datetime.fromtimestamp(start, tz=timezone.utc):%Y-%m-%d} 부터만 받음 (app/settle.py)")

    # 어떤 api_key_id 들의 비용을 GPT Image 2 로 집계할지 결정한다.
    #
    # OPENAI_IMAGE_KEY_ID(쉼표 구분)가 최우선이다. 키를 교체하면 과거 비용은
    # 옛 id 로만, 새 사용분은 새 id 로만 조회되므로 두 id 를 모두 넣어야 이력이
    # 끊기지 않는다. (2026-08-28 키 로테이션 때 실제로 발생: 옛 키 삭제 후에도
    # 옛 id 로 과거 102일치 $14,386 이 그대로 조회됨)
    raw_ids = os.environ.get("OPENAI_IMAGE_KEY_ID", "").strip() or keys.openai_image_key_ids
    env_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    key_ids: list[str] = list(dict.fromkeys(env_ids))   # 순서 유지 중복 제거
    if key_ids:
        print(f"[oa] api_key_ids from OPENAI_IMAGE_KEY_ID ({len(key_ids)}개)")
    else:
        # 폴백: sk-proj 키 끝 4자리로 id 역추적. 캐시는 suffix 로 키잉해서
        # 키를 바꾸면 자동 무효화된다.
        suffix = keys.openai_api[-4:]
        cache_key = f"openai_api_key_id__{suffix}"
        with conn() as c:
            cached_id = get_meta(c, cache_key)
        api_key_id = cached_id or _find_api_key_id(keys.openai_admin, keys.openai_api)
        if api_key_id:
            if not cached_id:
                with conn() as c:
                    set_meta(c, cache_key, api_key_id)
            key_ids = [api_key_id]

    if not key_ids:
        # 절대 org 전체로 폴백하지 않는다. 필터가 빠지면 chat/audio/codex 등
        # 다른 키 비용까지 GPT Image 2 로 합산되어 크게 과다계상된다
        # (2026-08-28 실측: 필터 $14,386 vs org 전체 $37,914, +164%).
        # 여기서 예외를 던지면 sync 가 'ok' 로 갱신되지 않아 build.py 의
        # carry-forward 가 작동 → 마지막 정상값 + '지연 중' 배지로 표시된다.
        raise RuntimeError(
            "openai: api_key_id 확정 실패 — org 전체 폴백은 과다계상이므로 중단. "
            "OPENAI_IMAGE_KEY_ID 시크릿(쉼표 구분)이 설정됐는지, 또는 어드민 키에 "
            "organization 읽기 권한(projects, api_keys 목록)이 있는지 확인하세요."
        )
    key_filter = key_ids
    # 공개 저장소라 Actions 로그도 공개다. api_key_id 는 인증에 못 쓰는 식별자지만
    # 그대로 남기지 않는다 (Secret 이 쉼표 결합값이라 개별 id 는 자동 마스킹 안 됨).
    print(f"[oa] filtering costs by {len(key_ids)} api_key_id(s): "
          + ", ".join("…" + k[-4:] for k in key_ids))

    # (예전엔 api_key_ids 필터 하한 2025-12-06 으로 고정했으나, 1년 창이 그 날짜를
    #  지나면서 400 이 났다 — 이제 1년 창 시작이 항상 그보다 늦다.)
    print(f"[oa] start {datetime.fromtimestamp(start, tz=timezone.utc):%Y-%m-%d}")

    # cost_by_line[(date, line_item)] = cost
    cost_by_line: dict[tuple[str, str], float] = {}
    # images_by_date[date] = (images, requests)
    images_by_date: dict[str, tuple[int, int]] = {}
    last_data_ts = None

    for bucket in _openai_paginate("costs", keys.openai_admin, start, end,
                                   limit=180, group_by=["line_item"],
                                   api_key_ids=key_filter):
        ts = bucket.get("start_time")
        if ts is None:
            continue
        date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        for res in bucket.get("results", []):
            line_item = res.get("line_item") or "(unknown)"
            money = res.get("amount") or {}
            amt = float(money.get("value") or 0)
            if amt == 0:
                continue
            key = (date, line_item)
            cost_by_line[key] = cost_by_line.get(key, 0.0) + amt
        if last_data_ts is None or ts > last_data_ts:
            last_data_ts = ts

    # usage/images는 대시보드에서 안 쓰는 부가 데이터(카운트 부정확)인데,
    # 이 엔드포인트가 CI에서 60초 타임아웃 나며 collect_openai 전체를 죽여
    # GPT 비용이 $0으로 발행된 사고가 있었음(2026-07-21). 실패해도 costs
    # 수집 결과는 살리도록 격리 + 어떤 예외도 무시.
    try:
        for bucket in _openai_paginate("usage/images", keys.openai_admin, start, end,
                                       api_key_ids=key_filter):
            ts = bucket.get("start_time")
            if ts is None:
                continue
            date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            imgs = 0
            reqs = 0
            for res in bucket.get("results", []):
                imgs += int(res.get("images") or 0)
                reqs += int(res.get("num_model_requests") or 0)
            prev = images_by_date.get(date, (0, 0))
            images_by_date[date] = (prev[0] + imgs, prev[1] + reqs)
    except Exception as e:
        print(f"[oa] usage/images skipped (non-critical): {type(e).__name__}: {e}")

    # ── 옛 조직 이력 병합 (같은 date+line_item 은 합산 — 덮어쓰면 손실) ──
    # since 이전 날짜는 확정 보관본이 이미 갖고 있으므로 더하지 않는다.
    for lk, lv in _legacy_openai_lines(keys).items():
        if lk[0] >= since_date:
            cost_by_line[lk] = cost_by_line.get(lk, 0.0) + lv
    if cost_by_line:
        _mx = max(d for d, _ in cost_by_line)
        _mts = int(datetime.fromisoformat(_mx).replace(tzinfo=timezone.utc).timestamp())
        last_data_ts = max(last_data_ts or 0, _mts)

    rows_out: list[dict] = []
    # one row per (date, line_item) with cost only
    for (date, line_item), cost in cost_by_line.items():
        rows_out.append({
            "source": "openai",
            "category": line_item,
            "date": date,
            "request_count": None,
            "image_count": None,
            "cost_usd": cost,
            "gross_cost": cost,
        })
    # separate row per date carrying image counts (no cost — already in line items)
    for date, (imgs, reqs) in images_by_date.items():
        if imgs == 0 and reqs == 0:
            continue
        rows_out.append({
            "source": "openai",
            "category": "_images_count",
            "date": date,
            "request_count": reqs,
            "image_count": imgs,
            "cost_usd": 0.0,
            "gross_cost": 0.0,
        })

    with conn() as c:
        n = upsert_usage(c, rows_out)
        update_sync(c, "openai", _now_ts(), last_data_ts, "ok")
    return n, last_data_ts, None


def _bp_sign_and_get(ak: str, sk: str, action: str, query: dict) -> dict:
    """BytePlus OpenAPI V4 서명(HMAC-SHA256) GET 호출."""
    now = datetime.now(timezone.utc)
    x_date = now.strftime("%Y%m%dT%H%M%SZ")
    short_date = x_date[:8]

    params = {"Action": action, "Version": BP_VERSION}
    params.update(query)
    cq = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}"
        for k, v in sorted(params.items())
    )
    payload_hash = hashlib.sha256(b"").hexdigest()
    content_type = "application/x-www-form-urlencoded"
    canonical_headers = (
        f"content-type:{content_type}\nhost:{BP_HOST}\n"
        f"x-content-sha256:{payload_hash}\nx-date:{x_date}\n"
    )
    signed_headers = "content-type;host;x-content-sha256;x-date"
    canonical_request = "\n".join(["GET", "/", cq, canonical_headers, signed_headers, payload_hash])
    scope = f"{short_date}/{BP_REGION}/{BP_SERVICE}/request"
    string_to_sign = "\n".join(
        ["HMAC-SHA256", x_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
    )
    key = sk.encode()
    for part in (short_date, BP_REGION, BP_SERVICE, "request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    r = requests.get(
        f"https://{BP_HOST}/?{cq}",
        headers={
            "Content-Type": content_type,
            "X-Date": x_date,
            "X-Content-Sha256": payload_hash,
            "Authorization": (
                f"HMAC-SHA256 Credential={ak}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"byteplus {action} {r.status_code}: {r.text[:300]}")
    return r.json()


def _bp_line_id(it: dict) -> str:
    """청구 라인 고유 키. SplitBillDetailId 가 없을 때만 내용 조합으로 대체."""
    lid = it.get("SplitBillDetailId")
    if lid:
        return str(lid)
    return "|".join(str(it.get(f) or "") for f in (
        "BillID", "ExpenseTime", "ConfigName", "Element", "Count", "PretaxAmount"))


def _bp_scan_once(ak: str, sk: str, month: str) -> tuple[int | None, list[dict]]:
    """offset 으로 한 바퀴 훑는다 → (첫 페이지 Total, 받은 라인들). 중복 가능."""
    offset, limit = 0, 300
    total: int | None = None
    out: list[dict] = []
    empty_retries = 0
    while True:
        body = _bp_sign_and_get(ak, sk, "ListSplitBillDetail", {
            "BillPeriod": month, "Limit": str(limit), "Offset": str(offset),
            "GroupTerm": "0", "GroupPeriod": "2", "NeedRecordNum": "1",
        })
        result = body.get("Result") or {}
        items = result.get("List") or []
        if result.get("Total") is not None and total is None:
            total = int(result["Total"])
        # 빈 페이지가 '끝'인지 '스로틀링된 부분응답'인지 구분한다
        # (2026-10-22: 빈 페이지를 끝으로 봐서 $3,053 → $524 발행 사고).
        if not items:
            if total is not None and offset >= total:
                break
            if empty_retries < 3:
                empty_retries += 1
                time.sleep(2 * empty_retries)
                continue
            raise RuntimeError(
                f"byteplus {month}: offset {offset} 에서 빈 응답 (total={total}) — "
                "부분 데이터 발행 방지를 위해 중단")
        empty_retries = 0
        out.extend(items)
        offset += limit
        if total is None or offset >= total:
            break
    return total, out


def _bp_month_rows(ak: str, sk: str, month: str,
                   evikia_out: list[dict] | None = None,
                   other_out: list[dict] | None = None) -> tuple[list[dict], int | None]:
    """한 달치 Seedream(이미지 생성) 청구 라인 → (date, model)별 usage_daily 행.

    돌려주는 행은 **우리 것만**이다. 이비키아 몫(is_evikia_bp)은 evikia_out 을 주면 거기에
    source='byteplus_evikia' 행으로 담는다. 이미지도 영상도 아닌 우리 줄은 other_out 을 주면
    source='byteplus_other' · category=제품코드 행으로 담는다(합계에 안 들어감 — build.find_unknown_billing 용).

    라인은 반드시 SplitBillDetailId 로 합집합한다. 당월은 조회하는 사이에도 새
    라인이 앞쪽에 끼어들어 offset 페이지가 밀리고, 같은 라인이 두 페이지에 걸쳐
    두 번 나온다. 그대로 더하면 이중 계산되고, 그만큼 다른 라인은 빠진다
    (2026-10-23 실측: 한 바퀴에 204줄 중복 → 10월 +$76, 발행값이 5분마다
    $843↔$926 출렁임). 고유 라인 수가 Total 에 못 미치면 다시 훑어 빈 곳을 메우고,
    끝내 못 채우면 예외 → carry-forward(직전 정상값 + 지연 배지).
    """
    lines: dict[str, dict] = {}
    total: int | None = None
    for _pass in range(4):                 # 첫 훑기 + 메우기 최대 3번
        t, items = _bp_scan_once(ak, sk, month)
        if t is not None:
            total = t if total is None else max(total, t)
        for it in items:
            lines[_bp_line_id(it)] = it    # 같은 라인은 최신 값으로 덮어씀
        if total is None or len(lines) >= total:
            break
    # 당월은 마지막 훑기 이후에도 라인이 붙을 수 있어 0.5%(최소 5건)까지만 허용.
    if total is not None:
        tolerance = max(5, int(total * 0.005))
        if len(lines) < total - tolerance:
            raise RuntimeError(
                f"byteplus {month}: 고유 라인 {len(lines)}/{total} — "
                f"(허용오차 {tolerance}) 부분 데이터이므로 중단")

    agg: dict[tuple[str, str, str], dict] = {}
    latest_date = None
    for it in lines.values():
        product = it.get("Product") or ""
        kind, evikia = bp_kind(it), is_evikia_bp(it.get("Project"))
        is_image = kind == "image"
        if kind == "video" or not is_image and (evikia or other_out is None):
            continue
        d_raw = str(it.get("ExpenseTime") or "")[:10]
        date = d_raw if len(d_raw) == 10 and d_raw[:4].isdigit() else f"{month}-01"
        model = (it.get("ConfigName") if is_image else product) or "(unknown)"
        source = "byteplus_other" if not is_image else "byteplus_evikia" if evikia else "byteplus"
        key = (source, date, model)
        if key not in agg:
            agg[key] = {"cost": 0.0, "posttax": 0.0, "count": 0}
        # ★ 보고 기준은 세전(PretaxAmount) — 인보이스 "Amount(pre-tax)" 이고,
        #   시댄스 GAS·주간 리포트도 같은 기준이다. 세후를 쓰면 인보이스 미발행
        #   월에 세금이 덜 붙어 있어(7월 3.25%, 8월 0%) 달마다 기준이 달라진다.
        agg[key]["cost"] += float(it.get("PretaxAmount") or 0)       # 표시 기준
        agg[key]["posttax"] += float(it.get("PosttaxAmount") or 0)   # 참고용(실지불)
        agg[key]["count"] += 1
        if source == "byteplus" and (latest_date is None or date > latest_date):
            latest_date = date

    rows = [{
        "source": source,
        "category": model,
        "date": date,
        "request_count": v["count"],
        "image_count": None,
        "cost_usd": round(v["cost"], 6),       # 세전 (표시 기준)
        "gross_cost": round(v["posttax"], 6),  # 세후 (참고)
    } for (source, date, model), v in agg.items()]
    if evikia_out is not None:
        evikia_out.extend(r for r in rows if r["source"] == "byteplus_evikia")
    if other_out is not None:
        other_out.extend(r for r in rows if r["source"] == "byteplus_other")
    rows = [r for r in rows if r["source"] == "byteplus"]

    last_ts = None
    if latest_date:
        last_ts = int(datetime.fromisoformat(latest_date).replace(tzinfo=timezone.utc).timestamp())
    return rows, last_ts


def collect_byteplus(keys: Keys, since: str | None = None) -> tuple[int, int | None, str | None]:
    """Seedream (BytePlus ModelArk 이미지 생성) 비용 수집.

    since 달부터 이번 달까지 청구월을 매 실행 다시 받는다. since 는 확정 보관본이
    끝난 다음 달이고, 평소엔 이번 달 + 지난 2달이다(settle.LIVE_MONTHS).
    BytePlus 는 귀속이 30분~1일 늦고 월말 정산분이 뒤늦게 붙는다 — 지난 달들을
    계속 다시 받는 이유. (2026-07: 정산분을 놓친 채 굳어 $46.75, 실제 $198.97)
    """
    if not (keys.byteplus_ak and keys.byteplus_sk):
        print("[bp] no BytePlus keys — skipped")
        with conn() as c:
            update_sync(c, "byteplus", _now_ts(), None, "ok", "skipped: no keys")
        return 0, None, None

    now = datetime.now(timezone.utc) + timedelta(hours=8)  # BytePlus 청구일 경계(UTC+8) 근사
    since_date = _since_date(since)
    months = settle.months_range(since_date[:7], now.strftime("%Y-%m"))
    print(f"[bp] months {months[0]}..{months[-1]}")

    rows_all: list[dict] = []
    last_ts = None
    for month in months:
        evikia: list[dict] = []
        other: list[dict] = []
        rows, ts = _bp_month_rows(keys.byteplus_ak, keys.byteplus_sk, month, evikia, other)
        rows_all.extend(r for r in rows + evikia + other if r["date"] >= since_date)
        if ts and (last_ts is None or ts > last_ts):
            last_ts = ts

    with conn() as c:
        # 로컬 DB 는 영속이다 — 이비키아로 옮겨 간 줄이 옛 'byteplus' 행으로 남지 않게 받은 기간을 비우고 넣는다.
        c.execute("DELETE FROM usage_daily WHERE source IN ('byteplus', 'byteplus_evikia', 'byteplus_other') "
                  "AND date >= ?", (since_date,))
        n = upsert_usage(c, rows_all)
        update_sync(c, "byteplus", _now_ts(), last_ts, "ok")
    return n, last_ts, None


# 앱 기록에서 받지 않는 업체 — 청구서(GCP · OpenAI · BytePlus)로 이미 세는 것들. 섞여 오면 두 번 잡힌다.
APPGW_BILLED_ELSEWHERE = {"openai", "seedream", "vertex", "studio", "gemini", "byteplus"}
APPGW_UNKNOWN_META = "appgw_unknown_month"      # 이번 달 '금액 미확인' 건수


def collect_appgw(keys: Keys, since: str | None = None) -> tuple[int, int | None, str | None]:
    """FLUX · Recraft · Ideogram · Muse — 청구 API 가 잔액만 주거나 없어서, 사내 이미지 앱이 남긴 기록을 읽는다.

    업체가 응답에 적어 준 차감액(Muse 는 장당 단가)을 앱이 장마다 기록하고 게이트웨이가 달러로 바꿔 준다.
    앱 밖에서 회사 키로 쓴 것은 안 들어온다(화면에 「앱 기록 기준」으로 밝힌다).
    저장소와 Actions 로그가 공개라 주소 · 키가 오류 문구에 실리지 않게 예외를 새로 만든다.
    """
    if not (keys.appgw_url and keys.appgw_key):
        print("[appgw] 주소 · 키 없음 — skipped")
        with conn() as c:
            update_sync(c, "appgw", _now_ts(), None, "ok", "skipped: no keys")
        return 0, None, None
    since_date = _since_date(since)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        r = requests.get(keys.appgw_url.rstrip("/") + "/tracker/usage",
                         params={"from": since_date, "to": today},
                         headers={"X-Tracker-Key": keys.appgw_key, "User-Agent": "cost-tracker"},
                         timeout=30, allow_redirects=False)
    except requests.RequestException as e:
        raise RuntimeError(f"앱 기록 요청 실패: {type(e).__name__}") from None
    if r.status_code != 200:
        raise RuntimeError(f"앱 기록 HTTP {r.status_code}")
    try:
        doc = r.json()
    except ValueError:
        raise RuntimeError("앱 기록 응답이 JSON 이 아님") from None
    if doc.get("ok") is not True or doc.get("day_basis") != "UTC" or not isinstance(doc.get("rows"), list):
        raise RuntimeError("앱 기록 응답 형식이 약속과 다름")

    acc: dict[tuple[str, str], dict] = {}
    unknown = 0
    for x in doc["rows"]:
        # 이름은 앱(PC)이 보낸 글자라 공개 페이지에 그대로 찍히지 않게 모델 이름에 쓰는 글자만 남긴다.
        prov, model = (re.sub(r"[^A-Za-z0-9._-]", "", str(x[f]))[:48] for f in ("provider", "model"))
        day, prov, cost, images = str(x["day"]), prov.lower(), float(x["cost_usd"]), int(x["images"])
        datetime.strptime(day, "%Y-%m-%d")
        if not prov or not model or prov in APPGW_BILLED_ELSEWHERE:
            raise RuntimeError(f"앱 기록에 받으면 안 되는 업체: {prov or '(빈칸)'}")
        if not math.isfinite(cost) or cost < 0:
            raise RuntimeError(f"앱 기록 금액 이상: {prov} {day}")
        if not since_date <= day <= today:
            continue
        a = acc.setdefault((f"{prov}/{model}", day), {"cost": 0.0, "images": 0})
        a["cost"] += cost
        a["images"] += images
        if day[:7] == today[:7]:
            unknown += int(x.get("unknown") or 0)
    rows = [dict(source="appgw", category=cat, date=day, request_count=None, image_count=a["images"],
                 cost_usd=a["cost"], gross_cost=a["cost"], cost_krw=None) for (cat, day), a in acc.items()]
    last = max((d for _, d in acc), default=None)
    last_ts = int(datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) if last else None
    with conn() as c:
        c.execute("DELETE FROM usage_daily WHERE source='appgw' AND date >= ?", (since_date,))
        n = upsert_usage(c, rows)
        set_meta(c, APPGW_UNKNOWN_META, str(unknown))
        update_sync(c, "appgw", _now_ts(), last_ts, "ok")
    return n, last_ts, None


def run() -> dict:
    keys = load()
    # 원본은 보관본이 없는 첫 달(since)부터만 받고, 보관된 달은 보관본 행을 쓴다(settle.py).
    since, archived = settle.plan()
    arch_rows = [r for rows in archived.values() for r in rows]
    with conn() as c:   # 로컬 DB 는 영속 — since 이전의 옛 행을 비워 CI 와 같은 상태로
        c.execute("DELETE FROM usage_daily WHERE date < ?", (f"{since}-01",))
    if archived:
        ms = sorted(archived)
        print(f"[settled] 확정 보관본 {len(ms)}개월({ms[0]}..{ms[-1]}) · {len(arch_rows)}줄 "
              f"→ 원본 조회는 {since} 부터")
    else:
        print(f"[settled] 확정 보관본 없음 → 원본 조회는 {since} 부터")
    out = {}
    for name, fn in (("gcp", collect_gcp), ("openai", collect_openai), ("byteplus", collect_byteplus),
                     ("appgw", collect_appgw)):
        try:
            n, dts, _ = fn(keys, since)
            out[name] = {"rows": n, "last_data_ts": dts, "status": "ok"}
            print(f"[{name}] ok rows={n} last_data_ts={dts}")
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            print(f"[{name}] ERROR {err}")
            traceback.print_exc()
            with conn() as c:
                update_sync(c, name, _now_ts(), None, "error", err[:500])
            out[name] = {"rows": 0, "status": "error", "error": err}
    # 보관된 달은 방금 받은 원본 행(빈틈 때문에 다시 받은 경우)을 지우고 보관본으로 갈아 끼운다.
    with conn() as c:
        for m in archived:
            c.execute("DELETE FROM usage_daily WHERE date LIKE ?", (f"{m}-%",))
        upsert_usage(c, arch_rows)
    return out


if __name__ == "__main__":
    run()
