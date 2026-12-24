"""확정 월 보관본 — app/settled/YYYY-MM.json

왜 필요한가
  CI 는 매 실행 빈 DB 로 시작해 원본(BigQuery · OpenAI · BytePlus)에서 다시 받는다.
  그런데 원본은 오래된 날짜를 영원히 주지 않는다(OpenAI 1년 · GCP 조회 400일).
  그대로 두면 지난 달 이력이 대시보드에서 조금씩 줄어든다. 그래서 '확정된 달'은
  한 번 받아 저장소에 박아 두고, 그 뒤로는 원본에 다시 묻지 않는다.

규칙
  * 이번 달 + 지난 (LIVE_MONTHS-1) 달은 매 실행 원본에서 다시 받는다 — 늦게 붙는
    청구(BytePlus 월말 정산, GCP 세금 · 조정)를 반영하려고. 2026-07 Seedream 은
    정산분을 놓친 채 굳어 $46.75 로 남은 적이 있다(실제 $198.97).
  * 그보다 이른 달은 확정. 보관본이 있으면 보관본을 쓰고 원본은 조회하지 않는다.
  * 보관본은 CI 만 쓴다(build.py). 조건 — 모든 소스(SOURCES)가 이번 실행에서 정상 수집 +
    그 달 값이 직전 발행본과 같음(서로 다른 두 번의 수집이 같은 값 = 확정).
    하나라도 어긋나면 이번엔 쓰지 않고 다음 실행(5분 뒤)에 다시 본다.
  * 보관 범위 = 대시보드가 세는 행만. 저장소가 공개라서 발행 범위를 넓히지 않는다.
    (이비키아 몫은 '<소스>_evikia' 로 갈라 같이 담는다 — 합계에는 안 들어간다.
     GCP 는 studiofreewillusion-ta 프로젝트의 Gemini API · Vertex AI, OpenAI 는 build.is_counted_line, BytePlus 는 전부.
     원화 환산용 GCP 환율은 달 단위 고정이라 이 행들만으로 같은 값이 나온다 — 2026-12-10 확인)

보관본을 고쳐야 할 때
  파일을 지우고 push → 다음 CI 가 그 달을 원본에서 다시 받고, 두 실행 값이 같으면 다시 보관한다.
  원본 보관 기한(OpenAI 1년, GCP 400일)이 지난 달은 다시 받을 수 없으니 지우지 말 것.
"""
from __future__ import annotations
import json
import os
from datetime import datetime, timezone
from pathlib import Path

SETTLED_DIR = Path(__file__).resolve().parent / "settled"
DATA_START_MONTH = "2026-04"   # 수집 대상 첫 달 (GPT Image 2 출시 2026-04-21)
SOURCES = ("gcp", "openai", "byteplus", "appgw")   # 모두 정상 수집돼야 보관한다
LIVE_MONTHS = 3                # 이번 달 + 지난 2달은 매번 원본에서 다시 받는다
IS_CI = bool(os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI"))

_ROW_FIELDS = ("source", "category", "date", "request_count", "image_count",
               "cost_usd", "gross_cost", "cost_krw")


def month_add(month: str, k: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    idx = y * 12 + (m - 1) + k
    return f"{idx // 12}-{idx % 12 + 1:02d}"


def months_range(first: str, last: str) -> list[str]:
    out, m = [], first
    while m <= last:
        out.append(m)
        m = month_add(m, 1)
    return out


def utc_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def first_live_month() -> str:
    """이 달부터는 매 실행 원본에서 다시 받는다. 이보다 이른 달은 확정."""
    return month_add(utc_month(), -(LIVE_MONTHS - 1))


def archive_path(month: str) -> Path:
    return SETTLED_DIR / f"{month}.json"


def _totals(rows: list[dict]) -> dict:
    t: dict[str, dict[str, float]] = {}
    for r in rows:
        a = t.setdefault(r["source"], {"rows": 0, "cost_usd": 0.0})
        a["rows"] += 1
        a["cost_usd"] += float(r["cost_usd"] or 0)
    return {s: {"rows": v["rows"], "cost_usd": round(v["cost_usd"], 6)} for s, v in sorted(t.items())}


def read_archive(month: str) -> list[dict] | None:
    """보관본 행. 없거나 깨졌으면 None (깨진 파일은 쓰지 않고 원본에서 다시 받는다)."""
    p = archive_path(month)
    if not p.exists():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        rows = doc["rows"]
        if doc.get("month") != month:
            raise ValueError(f"month 필드 {doc.get('month')!r}")
        if any(not str(r["date"]).startswith(month) for r in rows):
            raise ValueError("다른 달 날짜가 섞임")
        if _totals(rows) != doc.get("totals"):
            raise ValueError("행 합계가 totals 와 다름")
        return [{f: r.get(f) for f in _ROW_FIELDS} for r in rows]
    except Exception as e:
        print(f"[settled] WARNING {p.name} 읽기 실패 → 무시하고 원본에서 다시 받음: {type(e).__name__}: {e}")
        return None


def plan() -> tuple[str, dict[str, list[dict]]]:
    """(원본에서 받기 시작할 달, {보관본이 있는 확정 달: 행}).

    원본 조회는 '보관본이 없는 첫 달'(없으면 first_live_month)부터 한 범위로 한다.
    중간에 빈 달이 있어 그 뒤의 보관된 달까지 다시 받게 되더라도, 보관된 달은
    수집 뒤 보관본 행으로 갈아 끼운다(collector.run) — 보관된 달은 언제나 보관본 값.
    """
    live = first_live_month()
    archived: dict[str, list[dict]] = {}
    since = None
    for m in months_range(DATA_START_MONTH, month_add(live, -1)):
        rows = read_archive(m)
        if rows is None:
            since = since or m
        else:
            archived[m] = rows
    return since or live, archived


def freeze_candidates() -> list[str]:
    """확정됐는데 아직 보관본이 없는 달 (= 이번 실행이 원본에서 새로 받은 확정 달)."""
    return [m for m in months_range(DATA_START_MONTH, month_add(first_live_month(), -1))
            if read_archive(m) is None]


def in_scope(row) -> bool:
    """대시보드가 실제로 세는 행인가 — build.py 의 소스별 필터와 같은 규칙."""
    import build   # build 가 settle 을 쓰므로 순환 import 를 피해 여기서 읽는다
    src, cat = row["source"].removesuffix("_evikia"), row["category"]   # 이비키아 몫도 같은 규칙으로 보관
    if src == "gcp":
        return cat in build.NANOBANANA_SERVICES
    if src == "openai":
        return build.is_counted_line(cat, row["date"])
    return src in ("byteplus", "appgw")


def write_archive(month: str, rows: list[dict]) -> Path:
    rows = sorted(({f: r[f] for f in _ROW_FIELDS} for r in rows),
                  key=lambda r: (r["source"], r["date"], r["category"]))
    head = {
        "month": month,
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "note": "확정 월 보관본 — CI 가 자동으로 쓴다. 손으로 고치지 말 것. "
                "다시 받으려면 파일을 지우고 push (원본 보관 기한 안의 달만 가능). 설명: app/settle.py",
        "totals": _totals(rows),
    }
    body = json.dumps(head, ensure_ascii=False, indent=1)[:-2]      # 닫는 '\n}' 떼고 rows 를 붙인다
    lines = ",\n  ".join(json.dumps(r, ensure_ascii=False) for r in rows)
    text = body + ',\n "rows": [\n  ' + lines + "\n ]\n}\n"
    if not rows:
        text = body + ',\n "rows": []\n}\n'
    json.loads(text)                                              # 형식 자체 점검
    SETTLED_DIR.mkdir(parents=True, exist_ok=True)
    p = archive_path(month)
    p.write_text(text, encoding="utf-8")
    if read_archive(month) is None:                               # 쓴 그대로 다시 읽히는지
        p.unlink(missing_ok=True)
        raise RuntimeError(f"{p.name} 를 썼지만 다시 읽히지 않아 지움")
    return p
