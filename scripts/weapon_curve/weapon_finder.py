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

import asyncio
import json
import math
import re
from pathlib import Path
from statistics import median
from typing import Any, Awaitable, Callable, Iterable

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "weapon_finder.json"

# 가격 필터의 통화 옵션. 거래소 필터 목록(카카오): 옵션 없음 = "엑잘티드 오브 상당"(다른 화폐 표기 매물도 환산해 비교),
# "exalted_divine" = "엑잘티드 오브 및 신성한 오브"(그 두 화폐로 표시된 매물만). 예산은 환산 값이므로 기본은 옵션 없음("").
DEFAULT_CURRENCY = ""
FETCH_MAX = 10
MAX_RATE_WAIT = 90.0
DPS_KEYS = ("dps", "pdps", "edps")   # 총합 / 물리 / 원소
_CURRENCY_LABELS = {"exalted": "엑잘", "chaos": "카오스", "divine": "디바인"}


def budget_currency_plan(budget: float, rates: dict | None) -> list[tuple[str, float]]:
    """예산(엑잘)으로 검색할 (통화, 그 통화의 price.max) 목록.

    거래소의 통화 옵션은 같은 숫자라도 통화가 다르면 다른 매물을 찾는다. 옵션 없이 한 번만 보내면
    엑잘 상당으로 섞여 예산 초과만 받는 문제가 있어, 엑잘·카오스·디바인을 각각 보낸다.
    - 엑잘: max=예산
    - 카오스: max=예산÷카오스 환율 (max 가 1 이상일 때만)
    - 디바인: max=예산÷디바인 환율 (예산이 1 디바인 이상일 때만)
    """
    plan: list[tuple[str, float]] = [("exalted", float(budget))]
    r = rates or {}
    try:
        chaos = float(r.get("chaos") or 0)
    except (TypeError, ValueError):
        chaos = 0.0
    if chaos > 0:
        mx = float(budget) / chaos
        if mx >= 1:
            plan.append(("chaos", round(mx, 2)))
    try:
        divine = float(r.get("divine") or 0)
    except (TypeError, ValueError):
        divine = 0.0
    if divine > 0 and float(budget) >= divine:
        plan.append(("divine", round(float(budget) / divine, 2)))
    return plan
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


def check_req_level_max(val: Any) -> int | None:
    """착용 레벨 최대값(1~100 정수)을 검증한다. 비어 있으면 제한 없음(None)."""
    if val in (None, ""):
        return None
    if isinstance(val, bool):
        raise FinderError("착용 레벨은 1~100 사이 정수로 입력해 주세요")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise FinderError("착용 레벨은 1~100 사이 정수로 입력해 주세요") from exc
    if not math.isfinite(num) or num != int(num) or not (1 <= int(num) <= 100):
        raise FinderError("착용 레벨은 1~100 사이 정수로 입력해 주세요")
    return int(num)

_STAT_RE = re.compile(r"stat_(\d+)")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_MARKUP_RE = re.compile(r"\[([^\]|]*)\|?([^\]]*)\]")

SearchFn = Callable[[dict], Awaitable[dict]]            # query body -> {"id":..., "result":[ids], "total":n}
FetchFn = Callable[[list, str], Awaitable[list]]         # (ids, query_id) -> [result dict, ...]
ProgressFn = Callable[[dict], None]
InterimFn = Callable[[dict], Awaitable[None]]            # 첫 검색 직후 중간 후보 (await 해서 순서 보장)


class FinderError(Exception):
    """사용자에게 보여 줄 수 있는 짧은 한국어 사유."""


def _failure_reason(exc: BaseException) -> str:
    """부분 실패 안내에 넣을 짧은 사유. 예외 종류 이름만 쓴다.

    서버 응답 원문·요청 URL·토큰이 사용자 화면이나 로그로 새지 않게, 예외 메시지는 쓰지 않는다.
    """
    return type(exc).__name__


async def _call_with_rate_wait(
    fn: Callable[..., Awaitable[Any]],
    *args: Any,
    wait_budget: list[float],
    max_wait: float,
    sleep: Callable[[float], Awaitable[None]],
    progress: ProgressFn | None,
    label: str,
    step_no: int,
    total_steps: int,
) -> Any:
    """TradeError(RATE_LIMITED) 시 wait_sec 만큼 기다린 뒤 같은 요청을 1회씩 재시도한다.

    총 대기 시간이 max_wait(기본 90초)를 넘으면 기다리지 않고 예외를 그대로 올려 partial 처리로 넘긴다.
    """
    while True:
        try:
            return await fn(*args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "code", None) != "RATE_LIMITED":
                raise
            wait = float(getattr(exc, "wait_sec", 0) or 0)
            if wait <= 0:
                wait = 1.0
            if wait_budget[0] + wait > max_wait:
                raise
            wait_budget[0] += wait
            if progress:
                progress({"step": f"거래소 한도 대기 {math.ceil(wait)}초", "done": step_no, "total": total_steps})
            await sleep(wait)
            if progress and label:
                progress({"step": label, "done": step_no, "total": total_steps})


# ---------------------------------------------------------------------------
# 프리셋
# ---------------------------------------------------------------------------

def load_presets(path: Path | None = None) -> dict:
    try:
        with open(path or DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:  # JSONDecodeError·UnicodeDecodeError 는 ValueError 계열
        # 파일이 없거나 깨졌을 때 창이 "검색 중"에 갇히지 않도록 사용자 사유로 바꾼다 (화면이 WEAPON_FINDER_ERROR 로 받는다)
        raise FinderError("무기 찾기 설정 파일을 읽을 수 없습니다") from exc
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
_CLASS_BY_CATEGORY = {"weapon.twosword": "Two Hand Swords", "weapon.bow": "Bows",
                      "weapon.trap": "Traps", "weapon.crossbow": "Crossbows"}
_NAME_HINTS = {
    "weapon.twosword": re.compile(r"(longsword|greatsword)$", re.I),
    "weapon.bow": re.compile(r"(?<!cross)bow$", re.I),
    "weapon.trap": re.compile(r"trap$", re.I),
    "weapon.crossbow": re.compile(r"(crossbow|cannon)$", re.I),
}
_TWO_HAND_WORDS = re.compile(r"(greatclub|greathammer|maul|sledge)", re.I)


def base_hints(en_to_ko: dict[str, str], uniques: list[dict] | None = None,
               categories: Iterable[str] | None = None) -> dict[str, list[str]]:
    """무기 분류 → 카카오 한글 베이스 이름 목록(가나다순). en_to_ko 에 없는 베이스는 뺀다.

    categories 를 주면 화면에서 고를 수 있는 분류 키를 모두 만들고, 이름 규칙이 없는 분류는 빈 목록으로 둔다.
    """
    cats = list(_NAME_HINTS if categories is None else categories)
    known: dict[str, set[str]] = {c: set() for c in cats}
    by_class = {v: k for k, v in _CLASS_BY_CATEGORY.items()}
    for u in uniques or []:
        cat = by_class.get(str(u.get("class_en") or ""))
        if cat and u.get("base_en"):
            known.setdefault(cat, set()).add(str(u["base_en"]))
    out: dict[str, list[str]] = {}
    for cat in cats:
        rx = _NAME_HINTS.get(cat)
        if rx is None:                      # 아직 이름 규칙이 없는 분류 (프리셋에 새 무기가 늘면 여기에 추가)
            out[cat] = []
            continue
        names = set(known.get(cat, ()))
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
                trade_mode: str = "securable", exclude_corrupted: bool = True,
                req_level_max: int | None = None) -> dict:
    """Trade2 검색 본문. 무기 종류(category)는 `weapon.bow` 같은 거래소 분류 id.

    - 가격은 `trade_filters.price` (옵션 통화 + 최대값). 통화 옵션이 "엑잘 상당"인지는 실측 전 값이다.
    - 착용 레벨 최대는 `req_filters.lvl.max` (공식 `/api/trade2/data/filters` 2026-12-13 확인).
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
    lvl_max = check_req_level_max(req_level_max)
    if lvl_max is not None:
        filters["req_filters"] = {"filters": {"lvl": {"max": lvl_max}}}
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


def listing_query(category: str, cand: dict, *, dps_key: str = "dps",
                  trade_mode: str = "securable", req_level_max: int | None = None) -> dict:
    """매물 하나에 맞춘 거래소 조건 검색 본문 (?q=).

    무기 분류·베이스·DPS 최솟값(그 매물의 DPS)·가격 최댓값(같은 통화)·착용 레벨 최대를 그대로 건다.
    검색 id 대신 이 본문으로 웹 주소를 만들면 그 매물과 같은 조건의 목록이 열린다.
    """
    price = (cand or {}).get("price") or {}
    amount = price.get("amount")
    currency = str(price.get("currency") or "")
    dps = (cand or {}).get("dps")
    if amount is None or not currency or not isinstance(dps, (int, float)) or isinstance(dps, bool):
        raise FinderError("매물 조건을 만들 수 없습니다")
    base = str((cand or {}).get("base") or "").strip() or None
    # 거래소 DPS 필터는 소수 첫째 자리만 받는다. 반올림하면 그 매물 자신이 조건에서 빠질 수 있어 내림한다
    # (271.97 → 271.9). 작은 값을 더해 271.9*10 같은 부동소수 오차로 한 칸 더 내려가지 않게 한다.
    dps_min = math.floor(float(dps) * 10 + 1e-9) / 10
    return build_query(category, price_max=float(amount), currency=currency, dps_min=dps_min,
                       base_type=base, dps_key=check_dps_key(dps_key), trade_mode=check_trade_mode(trade_mode),
                       req_level_max=req_level_max)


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
                         interim: InterimFn | None = None,
                         top: int = 5, dps_key: str = "dps", trade_mode: str = "securable",
                         req_level_max: int | None = None,
                         max_rate_wait: float = MAX_RATE_WAIT,
                         sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict:
    """예산 이하에서 DPS 와 접미를 함께 본 상위 후보를 찾는다.

    예산은 엑잘 기준이다. 거래소에는 엑잘·카오스·디바인을 각자의 통화 옵션과 price.max로 따로 보내고,
    받은 매물 가격은 우리 환율로 엑잘 환산해 예산 초과·환산 불가를 결과에서 뺀다.

    weights: {옵션 id: 가중치} 로 화면에서 바꾼 값(없으면 프리셋 값). 가중치 0 은 검색에서도 뺀다.
    반환: {"d0","dps_floor","searches","candidates":[...],"notes":[...]}  (candidates 의 id 는 매물 id)
    """
    dps_key = check_dps_key(dps_key)
    trade_mode = check_trade_mode(trade_mode)
    req_level_max = check_req_level_max(req_level_max)
    p = presets or load_presets()
    w = (p.get("weapons") or {}).get(category)
    if not w:
        raise FinderError("이 무기 종류는 아직 지원하지 않습니다")
    d = p.get("defaults") or {}
    ratio = float(dps_ratio if dps_ratio is not None else d.get("dps_ratio", 0.8))
    alpha = float(d.get("alpha", 2.0))
    beta = float(d.get("beta", 0.5))
    fetch_n = min(int(d.get("fetch_count", FETCH_MAX)), FETCH_MAX)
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
    excluded: set[str] = set()   # 예산 초과·환산 불가로 뺀 매물 id (여러 검색에 겹쳐도 한 번만 센다)
    searches = 0
    wait_budget = [0.0]

    def emit(step: str, done: int, total: int) -> None:
        if progress:
            progress({"step": step, "done": done, "total": total})

    async def run(query: dict, label: str, step_no: int, total_steps: int) -> int:
        nonlocal searches
        emit(label, step_no, total_steps)
        res = await _call_with_rate_wait(
            search, query, wait_budget=wait_budget, max_wait=max_rate_wait, sleep=sleep,
            progress=progress, label=label, step_no=step_no, total_steps=total_steps,
        )
        searches += 1
        ids = list((res or {}).get("result") or [])[:fetch_n]
        if not ids:
            return 0
        qid = str((res or {}).get("id") or "")
        rows = await _call_with_rate_wait(
            fetch, ids, qid, wait_budget=wait_budget, max_wait=max_rate_wait, sleep=sleep,
            progress=progress, label=label, step_no=step_no, total_steps=total_steps,
        )
        got = 0
        for r in rows:
            it = read_result(r, stats, rates, dps_key)
            if not it or not it["id"] or it["id"] in cands or it["id"] in excluded:
                continue
            # 통화별 price.max도 환산 상한을 보장하지 않는다 (2026-12-12: 엑잘 상당 검색에 5~10c가 섞임).
            # 그래서 환산 가격으로 한 번 더 거르고, 환산할 수 없는 매물도 예산 이하를 보장할 수 없어 뺀다.
            if it["price_ex"] is None or it["price_ex"] > budget:
                excluded.add(it["id"])
                continue
            it["query_id"] = qid          # 같은 조건으로 거래소 웹 검색을 열 때 쓴다
            cands[it["id"]] = it
            got += 1
        return got

    plan = budget_currency_plan(budget, rates)
    pair = bool(d.get("pair_search", True) and len(stats) >= 2)
    total_steps = len(plan) * (2 if pair else 1)
    fail_reasons: list[str] = []
    base_ok: set[str] = set()
    last_exc: Exception | None = None
    interim_sent = False

    async def send_interim() -> None:
        """첫 기준 검색 결과가 나오면 바로 중간 후보를 보낸다 (캐시·업로드는 최종만)."""
        nonlocal interim_sent
        if not interim or interim_sent or not cands:
            return
        interim_sent = True
        d0_now = max(c["dps"] for c in cands.values())
        floor_now = round(d0_now * ratio, 1)
        preview_pool = [c for c in cands.values() if c["dps"] >= floor_now]
        for c in preview_pool:
            c["score"] = round(score(c["dps"], d0_now, c["values"], stats, alpha, beta), 4)
            c["dps_pct"] = round(c["dps"] / d0_now * 100, 1)
        preview_pool.sort(key=lambda c: -c["score"])
        preview = price_tiebreak(preview_pool, float(d.get("price_tie", 0.02)))[:top]
        await interim({"dps_key": dps_key, "trade_mode": trade_mode, "d0": d0_now, "dps_floor": floor_now,
                       "searches": searches, "candidates": preview, "notes": [], "interim": True,
                       "stats": [{"id": s["id"], "label": s.get("label"), "weight": s.get("weight"), "min": s.get("min")} for s in stats]})

    # 1) 통화별 기준 검색. 통화 옵션을 비우면 엑잘 상당으로 섞여 예산 초과만 받으므로,
    #    엑잘·카오스·디바인을 각자의 price.max(그 통화 단위)로 보낸다. 한 통화 실패는 다음 통화를 막지 않는다.
    step = 0
    for cur, max_price in plan:
        step += 1
        label = _CURRENCY_LABELS[cur]
        q = build_query(category, price_max=max_price, currency=cur, base_type=base_type,
                        dps_key=dps_key, trade_mode=trade_mode, req_level_max=req_level_max)
        try:
            await run(q, f"{label} 기준 DPS 찾는 중", step, total_steps)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 한 통화 실패는 다른 통화 결과를 막지 않는다
            last_exc = exc
            fail_reasons.append(f"{label}: {_failure_reason(exc)}")
        else:
            base_ok.add(cur)
        await send_interim()

    if not cands:
        if excluded:
            notes.append(f"예산 초과·환산 불가 {len(excluded)}건 제외")
        if fail_reasons:
            notes.append(f"일부 통화 검색이 실패했습니다 (사유: {'; '.join(fail_reasons)})")
        notes.append("이 예산으로 살 수 있는 매물이 없습니다. 예산을 올려 보세요.")
        if not base_ok and last_exc is not None:
            raise last_exc
        return {"dps_key": dps_key, "trade_mode": trade_mode, "d0": None, "dps_floor": None, "searches": searches, "candidates": [],
                "notes": notes}

    d0 = max(c["dps"] for c in cands.values())
    floor = round(d0 * ratio, 1)
    await send_interim()

    # 2) 통화마다 상위 접미 2개 동시 검색 1번. 접미 하나씩 도는 단계는 호출을 줄이기 위해 뺐다.
    if pair:
        top2 = stats[:2]
        for cur, max_price in plan:
            if cur not in base_ok:
                continue
            step += 1
            label = _CURRENCY_LABELS[cur]
            q = build_query(category, price_max=max_price, currency=cur, dps_min=floor,
                            stats=[(s["id"], s.get("min")) for s in top2], base_type=base_type, dps_key=dps_key,
                            trade_mode=trade_mode, req_level_max=req_level_max)
            try:
                await run(q, f"{label} 접미 두 개 동시 검색 중", step, total_steps)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 다른 통화 결과는 남긴다
                fail_reasons.append(f"{label}: {_failure_reason(exc)}")

    fail = "; ".join(dict.fromkeys(fail_reasons)) if fail_reasons else None

    # 4) 점수
    pool = [c for c in cands.values() if c["dps"] >= floor]
    for c in pool:
        c["score"] = round(score(c["dps"], d0, c["values"], stats, alpha, beta), 4)
        c["dps_pct"] = round(c["dps"] / d0 * 100, 1)
    pool.sort(key=lambda c: -c["score"])
    pool = price_tiebreak(pool, float(d.get("price_tie", 0.02)))
    if excluded:
        notes.insert(0, f"예산 초과·환산 불가 {len(excluded)}건 제외")
    if len(pool) < top:
        notes.append("조건에 맞는 매물이 적습니다. DPS 하한 비율을 낮추거나 예산을 올려 보세요.")
    out = {"dps_key": dps_key, "trade_mode": trade_mode, "d0": d0, "dps_floor": floor, "searches": searches, "candidates": pool[:top],
           "stats": [{"id": s["id"], "label": s.get("label"), "weight": s.get("weight"), "min": s.get("min")} for s in stats],
           "notes": notes}
    if fail:
        out["partial"] = True
        out["notes"] = [f"일부 통화 검색이 실패해 지금까지 받은 후보로 계산했습니다 (사유: {fail}). "
                        f"다시 눌러 전체 결과를 받아 보세요.", *notes]
    return out


# ---------------------------------------------------------------------------
# 조건으로 예산 보기
# ---------------------------------------------------------------------------

def summarize_prices(prices_ex: list[float]) -> dict | None:
    xs = sorted(p for p in prices_ex if isinstance(p, (int, float)) and p > 0)
    if not xs:
        return None
    return {"n": len(xs), "min": xs[0], "median": float(median(xs)), "max": xs[-1]}


_SAMPLE_MOD_KEYS = ("implicitMods", "explicitMods", "craftedMods", "fracturedMods",
                    "desecratedMods", "enchantMods")


def _mod_texts(item: dict) -> list[str]:
    """대표 매물에 함께 저장할 옵션 문장. 판매자·계정·아이템 고유 이름은 넣지 않는다."""
    out: list[str] = []
    for key in _SAMPLE_MOD_KEYS:
        for raw in (item or {}).get(key) or []:
            # 실제 거래소 응답은 문자열이지만, 도구·시험 데이터는 {"description": ...} 객체일 수 있다.
            # 객체면 문장(description)만 저장하고 나머지 필드(hash·tier 등)는 버린다.
            if isinstance(raw, dict):
                raw = raw.get("description")
            if not isinstance(raw, str):
                continue
            text = _clean(raw)
            if text and text not in out:
                out.append(text)
    return out[:8]


def representative_sample(priced: list[tuple[dict, dict]], summary: dict | None, *,
                          pick: str = "median") -> dict | None:
    """그 구간의 대표 매물 1개(베이스·DPS·가격·옵션 문장). 없으면 None.

    pick="median"=중앙값에 가장 가까운 매물(필요 예산 보기), pick="min"=최저가 매물(시장 곡선 points).
    """
    if not summary or not priced:
        return None
    if pick == "min":
        it, row = min(priced, key=lambda p: float(p[0]["price_ex"]))
    else:
        target = float(summary["median"])
        it, row = min(priced, key=lambda p: abs(float(p[0]["price_ex"]) - target))
    return {"base": it.get("base") or "", "dps": round(float(it["dps"]), 1),
            "price": it.get("price"), "price_ex": it.get("price_ex"),
            "mods": _mod_texts((row or {}).get("item") or {})}


async def budget_for(search: SearchFn, fetch: FetchFn, category: str, *, dps_min: float | None = None,
                     stats: list[tuple[str, float | None]] = (), base_type: str | None = None,
                     presets: dict | None = None, rates: dict | None = None,
                     dps_steps: list[float] | None = None, progress: ProgressFn | None = None,
                     interim: InterimFn | None = None,
                     dps_key: str = "dps", trade_mode: str = "securable",
                     req_level_max: int | None = None,
                     sample_pick: str = "median",
                     max_rate_wait: float = MAX_RATE_WAIT,
                     sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict:
    """조건(DPS 하한·접미·베이스)에 필요한 대략적 예산.

    dps_steps 를 주면 DPS 하한을 그 값들로 바꿔 가며 검색해 DPS별 가격 곡선도 돌려준다(단계당 검색 1 + 조회 1).
    sample_pick="min"이면 각 점의 대표 매물을 그 구간 최저가로 고른다(시장 곡선 수집기). 기본은 중앙값 근접.
    """
    dps_key = check_dps_key(dps_key)
    trade_mode = check_trade_mode(trade_mode)
    req_level_max = check_req_level_max(req_level_max)
    p = presets or load_presets()
    if category not in (p.get("weapons") or {}):
        raise FinderError("이 무기 종류는 아직 지원하지 않습니다")
    d = p.get("defaults") or {}
    fetch_n = min(int(d.get("fetch_count", FETCH_MAX)), FETCH_MAX)
    chase = [s for s in p["weapons"][category].get("stats") or []]
    wait_budget = [0.0]

    async def one(dmin: float | None, label: str, step_no: int, total_steps: int) -> dict:
        q = build_query(category, dps_min=dmin, dps_key=dps_key, stats=stats, base_type=base_type, sort={"price": "asc"}, trade_mode=trade_mode, req_level_max=req_level_max)
        res = await _call_with_rate_wait(
            search, q, wait_budget=wait_budget, max_wait=max_rate_wait, sleep=sleep,
            progress=progress, label=label, step_no=step_no, total_steps=total_steps,
        )
        ids = list((res or {}).get("result") or [])[:fetch_n]
        qid = str((res or {}).get("id") or "")
        rows = (
            await _call_with_rate_wait(
                fetch, ids, qid, wait_budget=wait_budget, max_wait=max_rate_wait, sleep=sleep,
                progress=progress, label=label, step_no=step_no, total_steps=total_steps,
            )
            if ids else []
        )
        prices, priced, unknown = [], [], 0
        for r in rows:
            it = read_result(r, chase, rates, dps_key)
            if not it:
                continue
            if it["price_ex"] is None:
                unknown += 1
            else:
                prices.append(it["price_ex"])
                priced.append((it, r))
        summary = summarize_prices(prices)
        return {"dps_min": dmin, "query_id": qid or None, "total": (res or {}).get("total"),
                "summary": summary, "sample": representative_sample(priced, summary, pick=sample_pick),
                "unknown_currency": unknown}

    steps = list(dps_steps or [])
    total_steps = 1 + len(steps)
    out: dict = {"dps_key": dps_key, "trade_mode": trade_mode, "base": None, "curve": []}
    base_label = "필요 예산 계산 중"
    if progress:
        progress({"step": base_label, "done": 1, "total": total_steps})
    out["base"] = await one(dps_min, base_label, 1, total_steps)    # 기준 단계는 실패하면 그대로 예외 (보여 줄 단계가 없다)
    if interim:
        await interim({"dps_key": dps_key, "trade_mode": trade_mode, "base": dict(out["base"]),
                       "curve": [], "notes": [], "interim": True})
    base_dps_key = round(float(dps_min), 1) if dps_min is not None else None
    # 곡선 단계가 실패하면(429 등) 더 보내지 않고 이미 계산한 단계까지만 돌려준다 (호출 보호)
    fail: str | None = None
    for i, dmin in enumerate(steps, 2):
        step_label = f"DPS {dmin:g} 이상 검색 중"
        if progress:
            progress({"step": step_label, "done": i, "total": total_steps})
        # 곡선 구간 중 DPS가 기준 조건과 같으면 기준 결과를 그대로 재사용한다 (중복 거래소 호출 방지)
        if base_dps_key is not None and dmin is not None and round(float(dmin), 1) == base_dps_key:
            out["curve"].append({**out["base"], "dps_min": dmin})
        else:
            try:
                out["curve"].append(await one(dmin, step_label, i, total_steps))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                fail = _failure_reason(exc)
                break
        if interim:
            await interim({"dps_key": dps_key, "trade_mode": trade_mode, "base": dict(out["base"]),
                           "curve": [dict(c) for c in out["curve"]], "notes": [], "interim": True})
    if fail:
        out["partial"] = True
        out["notes"] = [f"일부 곡선 구간을 받지 못해 지금까지 계산한 구간만 보여 줍니다 (사유: {fail}). "
                        f"다시 눌러 전체 곡선을 받아 보세요."]
    return out
