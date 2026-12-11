"""PoE2 무기 "예산으로 찾기" · "조건으로 예산 보기" (2026-12-10, 설계: 무기 DPS–가격 곡선 설계서 "1차 출시 범위").

- 모든 거래소 호출은 사용자가 버튼을 눌렀을 때만 한다 (AGENTS.md 4절). 이 모듈은 호출 함수(`TradeClient`)를
  인자로 받고, 한도 관리(검색 간격·429)는 `TradeClient`/`RateLimiter`가 한다. 여기서 따로 간격을 두지 않는다.
- 로그인·쿠키 없음. 아이템 응답에서 이름·계정은 꺼내지 않는다 (id 는 중복 제거에만 쓰고 결과에는 매물 id 만 남긴다).
- 점수 식의 숫자(alpha·DPS 하한 비율·접미 가중치)는 모두 미검증 값이다 → `data/weapon_finder.json`, 새 리그 실측으로 고친다.

흐름(예산으로 찾기):
  1) 가격 상한 = 예산, DPS 내림차순 검색 1 + 조회 1 → 최고 DPS(D0) = 기준점
  2) DPS 하한 F = D0 × dps_ratio
  3) 접미 가중치 상위 N개를 하나씩 조건에 더해 같은 방식으로 검색·조회, 이어서 상위 2개를 함께 건 검색 1회
  4) 후보를 합쳐 점수 = (DPS/D0)^alpha × (1 + beta × 접미점수) 로 정렬해 상위를 돌려준다 (접미점수 0~2, `suffix_bonus`)
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from statistics import median
from typing import Any, Awaitable, Callable, Iterable

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "weapon_finder.json"

# 가격 필터의 통화 옵션. 거래소 필터 목록(카카오): 옵션 없음 = "엑잘티드 오브 상당"(다른 화폐 표기 매물도 환산해 비교),
# "exalted_divine" = "엑잘티드 오브 및 신성한 오브"(그 두 화폐로 표시된 매물만). 예산은 환산 값이므로 기본은 옵션 없음("").
DEFAULT_CURRENCY = ""
FETCH_MAX = 10
DPS_KEYS = ("dps", "pdps", "edps")   # 총합 / 물리 / 원소
# 거래소 통화 id → 시세 요약의 영문 이름 (가격을 엑잘로 환산할 때 쓴다. 요약에 없으면 환산하지 않는다)
CURRENCY_EN_NAMES = {
    "annul": "Orb of Annulment", "aug": "Orb of Augmentation", "transmute": "Orb of Transmutation",
    "regal": "Regal Orb", "vaal": "Vaal Orb", "alch": "Orb of Alchemy", "mirror": "Mirror of Kalandra",
}
TRADE_MODES = ("securable", "online", "available", "any")   # 즉시 구매 / 온라인 / 둘 다 / 전체 (앱 설정과 같다)


def check_trade_mode(mode: Any) -> str:
    """거래 방식 값을 검사한다. 비어 있으면 즉시 구매(securable). 실측: 즉시 구매는 오프라인 판매자도 포함한다."""
    m = str(mode or "securable")
    if m not in TRADE_MODES:
        raise FinderError("거래 방식을 확인해 주세요")
    return m


def check_dps_key(key: Any) -> str:
    """화면에서 온 DPS 종류 값을 검사한다. 비어 있으면 총합."""
    k = str(key or "dps")
    if k not in DPS_KEYS:
        raise FinderError("DPS 종류를 확인해 주세요")
    return k

_STAT_RE = re.compile(r"stat_(\d+)")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_MARKUP_RE = re.compile(r"\[([^\]|]*)\|?([^\]]*)\]")

SearchFn = Callable[[dict], Awaitable[dict]]            # query body -> {"id":..., "result":[ids], "total":n}
FetchFn = Callable[[list, str], Awaitable[list]]         # (ids, query_id) -> [result dict, ...]
ProgressFn = Callable[[dict], None]


class FinderError(Exception):
    """사용자에게 보여 줄 수 있는 짧은 한국어 사유."""


# ---------------------------------------------------------------------------
# 프리셋
# ---------------------------------------------------------------------------

def load_presets(path: Path | None = None) -> dict:
    with open(path or DATA_PATH, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("weapons"), dict):
        raise FinderError("무기 프리셋 파일 형식이 맞지 않습니다")
    return data


def weapon_options(presets: dict | None = None) -> list[dict]:
    """화면에서 고를 수 있는 무기 목록: [{category,label,stats:[{id,label,weight,min}]}]."""
    p = presets or load_presets()
    return [{"category": cat, "label": w.get("label", cat), "stats": list(w.get("stats") or [])}
            for cat, w in p["weapons"].items()]


# ---------------------------------------------------------------------------
# 베이스 선택 칩 (2026-12-11)
# 거래소 아이템 목록에는 "무기" 한 묶음뿐이라 활/석궁/한손 철퇴 구분이 없다. 그래서
#  (1) 고유 아이템 DB(poe2db)의 영문 클래스로 확실한 베이스를 가리고,
#  (2) 거기 없는 베이스는 영문 이름 끝말로 보태며(미확인: docs/확인필요-목록.md),
#  (3) 한글 이름은 프로그램이 받아 둔 카카오 목록(en_to_ko)에서 가져온다 (poe2db 한글은 쓰지 않는다).
# ---------------------------------------------------------------------------
_CLASS_BY_CATEGORY = {"weapon.bow": "Bows", "weapon.crossbow": "Crossbows", "weapon.onemace": "One Hand Maces"}
_NAME_HINTS = {
    "weapon.bow": re.compile(r"(?<!cross)bow$", re.I),
    "weapon.crossbow": re.compile(r"(crossbow|cannon)$", re.I),
    "weapon.onemace": re.compile(r"\b(mace|club|warpick|morning star)$", re.I),
}
_TWO_HAND_WORDS = re.compile(r"(greatclub|greathammer|maul|sledge)", re.I)


def base_hints(en_to_ko: dict[str, str], uniques: list[dict] | None = None) -> dict[str, list[str]]:
    """무기 분류 → 카카오 한글 베이스 이름 목록(가나다순). en_to_ko 에 없는 베이스는 뺀다."""
    known: dict[str, set[str]] = {c: set() for c in _CLASS_BY_CATEGORY}
    by_class = {v: k for k, v in _CLASS_BY_CATEGORY.items()}
    for u in uniques or []:
        cat = by_class.get(str(u.get("class_en") or ""))
        if cat and u.get("base_en"):
            known[cat].add(str(u["base_en"]))
    out: dict[str, list[str]] = {}
    for cat, rx in _NAME_HINTS.items():
        names = set(known[cat])
        for en in en_to_ko:
            if rx.search(en) and not _TWO_HAND_WORDS.search(en):
                names.add(en)
        out[cat] = sorted({en_to_ko[e] for e in names if e in en_to_ko})
    return out


def _digits(stat_id: Any) -> str:
    m = _STAT_RE.search(str(stat_id or ""))
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# 검색 본문
# ---------------------------------------------------------------------------

def build_query(category: str, *, price_max: float | None = None, currency: str = DEFAULT_CURRENCY,
                dps_min: float | None = None, dps_max: float | None = None, dps_key: str = "dps", sort: dict | None = None,
                stats: Iterable[tuple[str, float | None]] = (), base_type: str | None = None,
                trade_mode: str = "securable", exclude_corrupted: bool = True) -> dict:
    """Trade2 검색 본문. 무기 종류(category)는 `weapon.bow` 같은 거래소 분류 id.

    - 가격은 `trade_filters.price` (옵션 통화 + 최대값). 통화 옵션이 "엑잘 상당"인지는 실측 전 값이다.
    - 정렬 키는 `dps`/`pdps`/`edps` 모두 거래소가 받는다 (2026-12-09 1단계 실측).
    - 타락·축성은 기본 제외, 훼손은 제외하지 않는다 (Standard 고DPS 활의 96%가 훼손: 구조 확인 실측).
    """
    filters: dict = {"type_filters": {"filters": {"category": {"option": category}}}}
    if dps_min is not None or dps_max is not None:
        rng: dict = {}
        if dps_min is not None:
            rng["min"] = round(float(dps_min), 1)
        if dps_max is not None:                       # 수집기: 상위 100개 다음 쪽(101~200위…)을 받을 때 윗쪽을 잘라 낸다
            rng["max"] = round(float(dps_max), 1)
        filters["equipment_filters"] = {"filters": {dps_key: rng}}
    misc: dict = {}
    if exclude_corrupted:
        misc["corrupted"] = {"option": "false"}
        misc["sanctified"] = {"option": "false"}
    if misc:
        filters["misc_filters"] = {"filters": misc}
    if price_max is not None:
        price: dict = {"max": round(float(price_max), 2)}
        if currency:
            price["option"] = currency
        filters["trade_filters"] = {"filters": {"price": price}}
    q: dict = {"status": {"option": trade_mode}, "filters": filters}
    if base_type:
        q["type"] = base_type
    sf = []
    for sid, mn in stats:
        f: dict = {"id": sid, "disabled": False}
        if mn is not None:
            f["value"] = {"min": mn}
        sf.append(f)
    if sf:
        q["stats"] = [{"type": "and", "filters": sf}]
    return {"query": q, "sort": sort or {dps_key: "desc"}}


# ---------------------------------------------------------------------------
# 매물 읽기
# ---------------------------------------------------------------------------

def _clean(text: str) -> str:
    return _MARKUP_RE.sub(lambda m: m.group(2) or m.group(1), str(text or "")).strip()


def _first_number(text: str) -> float | None:
    m = _NUM_RE.search(text or "")
    return float(m.group()) if m else None


def _mod_entries(item: dict, want: str) -> list[dict]:
    """옵션 id 의 숫자로 `<분류>Mods` 항목을 찾는다 (extended.hashes 줄 번호는 믿지 않는다 — 2026-12-09 실측)."""
    out = []
    for key, lines in (item or {}).items():
        if isinstance(key, str) and key.endswith("Mods") and isinstance(lines, list):
            for e in lines:
                if isinstance(e, dict) and _digits(e.get("hash")) == want:
                    out.append(e)
    return out


def stat_value(item: dict, stat_id: str) -> float | None:
    """굴린 값(옵션 문구의 첫 숫자). 옵션이 없으면 None."""
    for e in _mod_entries(item, _digits(stat_id)):
        v = _first_number(_clean(e.get("description") or ""))
        if v is not None:
            return v
    return None


def read_price(listing: dict) -> dict | None:
    p = (listing or {}).get("price")
    if not isinstance(p, dict) or p.get("amount") is None or not p.get("currency"):
        return None
    try:
        return {"amount": float(p["amount"]), "currency": str(p["currency"])}
    except (TypeError, ValueError):
        return None


def price_in_exalted(price: dict | None, rates: dict | None) -> float | None:
    """rates: {통화: 엑잘 가치}. 엑잘은 항상 1. 모르는 통화는 None."""
    if not price:
        return None
    cur = price["currency"]
    if cur == "exalted":
        return price["amount"]
    r = (rates or {}).get(cur)
    return price["amount"] * float(r) if r else None


def read_result(res: dict, stats: list[dict], rates: dict | None = None, dps_key: str = "dps") -> dict | None:
    """조회 결과 1건 → 화면용 요약. 고른 종류(dps_key)의 DPS 가 없으면 None.

    "dps" 필드는 고른 종류의 값이고, 총합·물리·원소 값은 total_dps / pdps / edps 로 함께 준다."""
    item = (res or {}).get("item") or {}
    ext = item.get("extended") or {}
    dps = ext.get(dps_key)
    if not isinstance(dps, (int, float)) or isinstance(dps, bool):
        return None
    price = read_price((res or {}).get("listing") or {})
    values = {}
    for s in stats:
        v = stat_value(item, s["id"])
        if v is not None:
            values[s["id"]] = v
    return {
        "id": res.get("id"), "name": _clean(item.get("name") or ""), "base": item.get("baseType") or item.get("typeLine") or "",
        "dps": float(dps), "total_dps": ext.get("dps"), "pdps": ext.get("pdps"), "edps": ext.get("edps"),
        "price": price, "price_ex": price_in_exalted(price, rates), "values": values,
    }


# ---------------------------------------------------------------------------
# 점수
# ---------------------------------------------------------------------------

def suffix_bonus(values: dict, stats: list[dict]) -> float:
    """접미 점수 0~2: Σ(weight × 값비율) ÷ Σ weight. 값비율 = 굴린 값 ÷ 검색 최소값(0.5~2 로 제한).
    가중치 합으로 나눠서 접미를 몇 개 보느냐와 상관없이 같은 눈금이 된다."""
    wsum = sum(float(s.get("weight", 0)) for s in stats)
    if wsum <= 0:
        return 0.0
    total = 0.0
    for s in stats:
        v = values.get(s["id"])
        if v is None:
            continue
        mn = s.get("min") or 0
        ratio = 1.0 if mn <= 0 else max(0.5, min(2.0, v / mn))
        total += float(s.get("weight", 0)) * ratio
    return total / wsum


def score(dps: float, d0: float, values: dict, stats: list[dict], alpha: float = 2.0, beta: float = 0.5) -> float:
    """점수 = (DPS ÷ 최고 DPS)^alpha × (1 + beta × 접미 점수). 접미가 모두 최고여도 배수는 최대 1+2β(=2배).
    DPS 가 하한(기본 80%)까지 떨어지면 0.64배, 50% 면 0.25배라서 접미만 좋은 낮은 DPS 장비가 위로 올라오지 못한다."""
    if d0 <= 0:
        return 0.0
    return (dps / d0) ** alpha * (1.0 + beta * suffix_bonus(values, stats))


def price_tiebreak(pool: list[dict], tol: float = 0.02) -> list[dict]:
    """점수 내림차순 목록에서, 맨 앞 점수의 tol(기본 2%) 안에 드는 이웃끼리만 싼 순으로 다시 늘어놓는다.
    점수 차이가 분명하면 순서를 바꾸지 않는다. 환산할 수 없는 가격(None)은 같은 묶음의 맨 뒤."""
    out: list[dict] = []
    i = 0
    while i < len(pool):
        top = pool[i]["score"]
        j = i + 1
        while j < len(pool) and pool[j]["score"] >= top * (1.0 - tol):
            j += 1
        group = pool[i:j]
        group.sort(key=lambda c: (c.get("price_ex") is None, c.get("price_ex") or 0.0, -c["score"]))
        out.extend(group)
        i = j
    return out


# ---------------------------------------------------------------------------
# 예산으로 찾기
# ---------------------------------------------------------------------------

async def find_by_budget(search: SearchFn, fetch: FetchFn, category: str, budget: float, *,
                         base_type: str | None = None, presets: dict | None = None,
                         dps_ratio: float | None = None, weights: dict | None = None,
                         rates: dict | None = None, progress: ProgressFn | None = None,
                         top: int = 5, dps_key: str = "dps", trade_mode: str = "securable") -> dict:
    """예산 이하에서 DPS 와 접미를 함께 본 상위 후보를 찾는다.

    weights: {옵션 id: 가중치} 로 화면에서 바꾼 값(없으면 프리셋 값). 가중치 0 은 검색에서도 뺀다.
    반환: {"d0","dps_floor","searches","candidates":[...],"notes":[...]}  (candidates 의 id 는 매물 id)
    """
    dps_key = check_dps_key(dps_key)
    trade_mode = check_trade_mode(trade_mode)
    p = presets or load_presets()
    w = (p.get("weapons") or {}).get(category)
    if not w:
        raise FinderError("이 무기 종류는 아직 지원하지 않습니다")
    d = p.get("defaults") or {}
    ratio = float(dps_ratio if dps_ratio is not None else d.get("dps_ratio", 0.8))
    alpha = float(d.get("alpha", 2.0))
    beta = float(d.get("beta", 0.5))
    currency = d.get("currency", DEFAULT_CURRENCY)
    fetch_n = min(int(d.get("fetch_count", FETCH_MAX)), FETCH_MAX)
    n_single = int(d.get("top_suffix_searches", 3))
    if budget is None or budget <= 0:
        raise FinderError("예산을 입력해 주세요")

    stats = []
    for s in w.get("stats") or []:
        s = dict(s)
        if weights and s["id"] in weights:
            s["weight"] = float(weights[s["id"]])
        if s.get("weight", 0) > 0:
            stats.append(s)
    stats.sort(key=lambda s: -float(s.get("weight", 0)))

    notes: list[str] = []
    cands: dict[str, dict] = {}
    searches = 0

    def emit(step: str, done: int, total: int) -> None:
        if progress:
            progress({"step": step, "done": done, "total": total})

    async def run(query: dict, label: str, step_no: int, total_steps: int) -> int:
        nonlocal searches
        emit(label, step_no, total_steps)
        res = await search(query)
        searches += 1
        ids = list((res or {}).get("result") or [])[:fetch_n]
        if not ids:
            return 0
        qid = str((res or {}).get("id") or "")
        rows = await fetch(ids, qid)
        got = 0
        for r in rows:
            it = read_result(r, stats, rates, dps_key)
            if it and it["id"] and it["id"] not in cands:
                it["query_id"] = qid          # 같은 조건으로 거래소 웹 검색을 열 때 쓴다
                cands[it["id"]] = it
                got += 1
        return got

    n_pair = 1 if (d.get("pair_search", True) and len(stats) >= 2) else 0
    total_steps = 1 + min(n_single, len(stats)) + n_pair

    # 1) 기준점
    base_q = build_query(category, price_max=budget, currency=currency, base_type=base_type, dps_key=dps_key, trade_mode=trade_mode)
    await run(base_q, "기준 DPS 찾는 중", 1, total_steps)
    if not cands:
        return {"dps_key": dps_key, "trade_mode": trade_mode, "d0": None, "dps_floor": None, "searches": searches, "candidates": [],
                "notes": ["이 예산으로 살 수 있는 매물이 없습니다. 예산을 올려 보세요."]}
    d0 = max(c["dps"] for c in cands.values())
    floor = round(d0 * ratio, 1)

    # 2~3) 접미를 하나씩, 이어서 상위 2개 동시
    step = 1
    for s in stats[:n_single]:
        step += 1
        q = build_query(category, price_max=budget, currency=currency, dps_min=floor,
                        stats=[(s["id"], s.get("min"))], base_type=base_type, dps_key=dps_key,
                        trade_mode=trade_mode)
        await run(q, f"{s.get('label', '접미')} 포함 검색 중", step, total_steps)
    if n_pair:
        step += 1
        top2 = stats[:2]
        q = build_query(category, price_max=budget, currency=currency, dps_min=floor,
                        stats=[(s["id"], s.get("min")) for s in top2], base_type=base_type, dps_key=dps_key,
                        trade_mode=trade_mode)
        await run(q, "접미 두 개 동시 검색 중", step, total_steps)

    # 4) 점수
    pool = [c for c in cands.values() if c["dps"] >= floor]
    for c in pool:
        c["score"] = round(score(c["dps"], d0, c["values"], stats, alpha, beta), 4)
        c["dps_pct"] = round(c["dps"] / d0 * 100, 1)
    pool.sort(key=lambda c: -c["score"])
    pool = price_tiebreak(pool, float(d.get("price_tie", 0.02)))
    if len(pool) < top:
        notes.append("조건에 맞는 매물이 적습니다. DPS 하한 비율을 낮추거나 예산을 올려 보세요.")
    return {"dps_key": dps_key, "trade_mode": trade_mode, "d0": d0, "dps_floor": floor, "searches": searches, "candidates": pool[:top],
            "stats": [{"id": s["id"], "label": s.get("label"), "weight": s.get("weight"), "min": s.get("min")} for s in stats],
            "notes": notes}


# ---------------------------------------------------------------------------
# 조건으로 예산 보기
# ---------------------------------------------------------------------------

def summarize_prices(prices_ex: list[float]) -> dict | None:
    xs = sorted(p for p in prices_ex if isinstance(p, (int, float)) and p > 0)
    if not xs:
        return None
    return {"n": len(xs), "min": xs[0], "median": float(median(xs)), "max": xs[-1]}


async def budget_for(search: SearchFn, fetch: FetchFn, category: str, *, dps_min: float | None = None,
                     stats: list[tuple[str, float | None]] = (), base_type: str | None = None,
                     presets: dict | None = None, rates: dict | None = None,
                     dps_steps: list[float] | None = None, progress: ProgressFn | None = None,
                     dps_key: str = "dps", trade_mode: str = "securable") -> dict:
    """조건(DPS 하한·접미·베이스)에 필요한 대략적 예산.

    dps_steps 를 주면 DPS 하한을 그 값들로 바꿔 가며 검색해 DPS별 가격 곡선도 돌려준다(단계당 검색 1 + 조회 1).
    """
    dps_key = check_dps_key(dps_key)
    trade_mode = check_trade_mode(trade_mode)
    p = presets or load_presets()
    if category not in (p.get("weapons") or {}):
        raise FinderError("이 무기 종류는 아직 지원하지 않습니다")
    d = p.get("defaults") or {}
    fetch_n = min(int(d.get("fetch_count", FETCH_MAX)), FETCH_MAX)
    chase = [s for s in p["weapons"][category].get("stats") or []]

    async def one(dmin: float | None) -> dict:
        q = build_query(category, dps_min=dmin, dps_key=dps_key, stats=stats, base_type=base_type, sort={"price": "asc"}, trade_mode=trade_mode)
        res = await search(q)
        ids = list((res or {}).get("result") or [])[:fetch_n]
        qid = str((res or {}).get("id") or "")
        rows = await fetch(ids, qid) if ids else []
        prices, unknown = [], 0
        for r in rows:
            it = read_result(r, chase, rates, dps_key)
            if not it:
                continue
            if it["price_ex"] is None:
                unknown += 1
            else:
                prices.append(it["price_ex"])
        return {"dps_min": dmin, "query_id": qid or None, "total": (res or {}).get("total"), "summary": summarize_prices(prices),
                "unknown_currency": unknown}

    steps = list(dps_steps or [])
    out: dict = {"dps_key": dps_key, "trade_mode": trade_mode, "base": None, "curve": []}
    if progress:
        progress({"step": "필요 예산 계산 중", "done": 1, "total": 1 + len(steps)})
    out["base"] = await one(dps_min)
    for i, dmin in enumerate(steps, 2):
        if progress:
            progress({"step": f"DPS {dmin:g} 이상 검색 중", "done": i, "total": 1 + len(steps)})
        out["curve"].append(await one(dmin))
    return out
