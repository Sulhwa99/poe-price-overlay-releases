#!/usr/bin/env python3
"""무기 DPS-가격 곡선 수집기 (2026-12-11). 표준 라이브러리만 쓴다.

무기 종류 × DPS 종류(물리 pdps·원소 edps)마다:
  1) "상위 매물": DPS 높은 순 100개(비중이 높은 무기는 300개)를 읽어 DPS 구간(25)별 가격 분포(표본 수·25%·중앙·75%)로만 남긴다.
     거래소 검색은 한 번에 100개까지라, 101~300위는 윗쪽을 DPS 상한으로 잘라 다시 검색해서 받는다 (쪽당 검색 1 + 조회 10).
  2) "하한 최저가": 상위 DPS 의 일부 비율(비중에 따라 2~3점)을 DPS 하한으로 걸어 가장 싼 매물 10개의 가격(최소·중앙·최대)을 모은다.
가격은 엑잘로 환산한다 (환율은 공개 저장소의 화폐 시세 요약에서 받고, 못 받으면 엑잘로 올린 매물만 쓴다).
결과는 dist/weapon_curve.json 한 파일이다. 사용자 정보는 받지도 쓰지도 않는다 (가격·DPS·무기 종류만 남긴다).

지키는 것: 쿠키·인증 없음, 식별 가능한 User-Agent, 검색 간격 8초(거래소 한도의 절반 이하),
429·401/403·HTML·5xx 에서 재시도 없이 중단하고, 끝낸 조합만 파일에 반영한다 (끝내지 못한 조합은 이전 값을 그대로 둔다).

사용:
    python scripts/weapon_curve/collect.py --league Standard --out dist/weapon_curve.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                    # verify_budget.py
sys.path.insert(0, os.path.dirname(HERE))   # scripts/test_poe2_trade_access.py

import test_poe2_trade_access as ta  # noqa: E402
from verify_budget import load_finder  # noqa: E402

HOST = "https://www.pathofexile.com"
# 묶음: 하루 호출을 둘로 나눈다 (한 묶음 약 2종 × 14회). 2026-12-13부터 대상은 양손검·활·덫·석궁 네 종류다.
GROUPS = {
    "a": ("weapon.twosword", "weapon.bow"),
    "b": ("weapon.trap", "weapon.crossbow"),
}
# 같은 시점에 여러 분류를 수집하면 이 순서로 한다 (사용자 지정 0.9/0.8/0.5/0.3 순서).
CATEGORY_ORDER = ("weapon.twosword", "weapon.bow", "weapon.trap", "weapon.crossbow")
DPS_KEYS = ("pdps", "edps")
# 상위 매물(위 1)이 높은 구간을 채우므로 하한 최저가는 낮은~중간 구간 뼈대만 둔다 (호출 절약)
RATIOS = (0.4, 0.6, 0.8)                             # 보통
RATIOS_HIGH = (0.3, 0.45, 0.6, 0.75)                 # 유저가 많은 무기: 낮은~중간 구간을 조금 더 촘촘히
RATIOS_LOW = (0.5, 0.75)                             # 유저가 적은 무기: 뼈대만 (+ 무작위 1단계)
TOP_PAGE = 100                                       # 검색 1번에 받는 최대 매물 수 (거래소 한도)
TOP_PAGES_HIGH = 1                                   # 기본은 모두 상위 100개 (--top-pages-high 로 올릴 수 있다. 한 쪽 = 호출 11번)
TOP_PAGES_LOW = 1
BUCKET = 25
SUMMARY_URL = "https://raw.githubusercontent.com/Sulhwa99/poe-price-overlay-releases/market-data/dist/market_summary_poe2.json"
WEIGHTS_PATH = os.path.join(HERE, "weapon_weights.json")
DEFAULT_WEIGHT = 0.5
SEARCH_GAP = 8.0          # 검색 한도(분당 15회 규칙)의 절반 이하
SCHEMA = 1


def median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def load_weights(path: str = WEIGHTS_PATH) -> dict:
    """무기별 수집 비중. 파일이 없거나 깨져도 수집은 돌아간다 (모두 보통)."""
    try:
        with open(path, encoding="utf-8") as f:
            w = (json.load(f) or {}).get("weights") or {}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}
    return {k: float(v) for k, v in w.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def ratios_for(weight: float, rng: random.Random | None = None) -> tuple[float, ...]:
    """비중 → DPS 하한 비율 목록. 0 이하는 빈 목록(건너뜀)."""
    if weight <= 0:
        return ()
    if weight >= 0.6:
        return RATIOS_HIGH
    if weight >= 0.2:
        return RATIOS
    extra = round((rng or random).uniform(0.35, 0.95), 2)       # 뼈대 사이를 무작위로 한 점 더
    return tuple(sorted(set(RATIOS_LOW + (extra,))))


def quantile(sorted_xs: list[float], q: float) -> float:
    i = (len(sorted_xs) - 1) * q
    lo, hi = int(i), min(int(i) + 1, len(sorted_xs) - 1)
    return sorted_xs[lo] + (sorted_xs[hi] - sorted_xs[lo]) * (i - lo)


def top_buckets(listings: list[tuple[float, float, dict, dict]], sample_fn=None) -> list[dict]:
    """(DPS, 엑잘가격, 읽은 매물, 원본 행) 목록 → DPS 25 단위 구간별 분포.

    sample_fn(예: weapon_finder.representative_sample)을 주면 구간 중앙값에 가장 가까운 매물 1개를 sample로 넣는다.
    """
    groups: dict[int, list[tuple[float, dict, dict]]] = {}
    for dps, ex, it, row in listings:
        groups.setdefault(int(dps // BUCKET) * BUCKET, []).append((ex, it, row))
    out = []
    for lo in sorted(groups):
        entries = sorted(groups[lo], key=lambda e: e[0])
        v = [e[0] for e in entries]
        median = round(quantile(v, 0.5), 2)
        bucket = {"dps_lo": lo, "n": len(v), "min": round(v[0], 2), "p25": round(quantile(v, 0.25), 2),
                  "median": median, "p75": round(quantile(v, 0.75), 2)}
        if sample_fn is not None:
            priced = [(it, row) for _ex, it, row in entries]
            sample = sample_fn(priced, {"median": median}, pick="median")
            if sample:
                bucket["sample"] = sample
        out.append(bucket)
    return out


def pages_for(weight: float, high: int = TOP_PAGES_HIGH) -> int:
    if weight <= 0:
        return 0
    return high if weight >= 0.6 else TOP_PAGES_LOW


def combo_cost(pages: int, weight: float) -> int:
    """한 조합에 필요한 호출 수 어림 (상위 쪽당 검색 1 + 조회 10, 하한 최저가 점마다 검색 1 + 조회 1, 기준선 포함)."""
    return pages * 11 + 2 * (len(ratios_for(weight)) + 1) + 1


def load_rates(wf) -> dict:
    """공개 저장소의 화폐 시세 요약에서 {통화: 엑잘 가치}. 못 받으면 빈 값 (엑잘 매물만 쓴다)."""
    import urllib.request
    try:
        req = urllib.request.Request(SUMMARY_URL, headers={"User-Agent": ta.user_agent()})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 환율이 없어도 수집은 한다
        print(f"환율 요약을 받지 못했습니다(엑잘 매물만 사용): {type(exc).__name__}")
        return {}
    rates: dict = {}
    div = data.get("divine_to_exalted")
    if isinstance(div, (int, float)) and div > 0:
        rates["divine"] = float(div)
    items = data.get("items") if isinstance(data.get("items"), dict) else {}
    by_name = {str(r.get("en_name") or "").lower(): r for r in items.values() if isinstance(r, dict)}
    names = dict(getattr(wf, "CURRENCY_EN_NAMES", {}) or {})
    names.setdefault("chaos", "Chaos Orb")
    for cur, en in names.items():
        rec = by_name.get(str(en).lower())
        val = (rec or {}).get("exalted")
        if isinstance(val, (int, float)) and val > 0 and cur not in rates:
            rates[cur] = float(val)
    return rates


def point(entry: dict) -> dict:
    s = entry.get("summary") or {}
    out = {"dps_min": entry.get("dps_min"), "total": entry.get("total"), "n": s.get("n", 0),
           "min": s.get("min"), "median": s.get("median"), "max": s.get("max"),
           "unknown_currency": entry.get("unknown_currency", 0)}
    if isinstance(entry.get("sample"), dict):
        out["sample"] = entry["sample"]       # 대표 매물 1개(베이스·DPS·가격·옵션 문장). 옛 데이터에는 없다.
    return out


def merge(old: dict | None, league: str, done: dict, now: str) -> dict:
    """끝낸 조합만 새 값으로 바꾸고 나머지는 이전 값을 둔다."""
    out = old if isinstance(old, dict) and old.get("schema") == SCHEMA and old.get("league") == league else \
        {"schema": SCHEMA, "league": league, "weapons": {}}
    out["host"] = HOST
    out["updated_at"] = now
    for cat, by_key in done.items():
        for key, val in by_key.items():
            out["weapons"].setdefault(cat, {})[key] = val
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--league", default="Standard")
    ap.add_argument("--out", default="dist/weapon_curve.json")
    ap.add_argument("--group", default="a", help="a / b / all, 또는 쉼표로 분류 id 직접 지정 (예: weapon.bow,weapon.spear)")
    ap.add_argument("--list-categories", action="store_true", help="거래소 무기 분류 id 목록만 출력하고 끝낸다 (호출 1회)")
    ap.add_argument("--max-calls", type=int, default=28, help="한 번 실행에서 쓸 호출 예산 (Actions IP 가 30번 안팎에서 429 로 막혀서 그 안에서 끝낸다)")
    ap.add_argument("--top-pages-high", type=int, default=TOP_PAGES_HIGH, help="비중 높은 무기의 상위 매물 쪽 수 (쪽당 100개)")
    ap.add_argument("--fresh-hours", type=float, default=10.0, help="이 시간 안에 수집한 조합은 건너뛴다")
    ap.add_argument("--delay", type=float, default=6.0)
    ap.add_argument("--search-gap", type=float, default=SEARCH_GAP)
    args = ap.parse_args(argv)

    if args.group in GROUPS:
        cats = GROUPS[args.group]
    elif args.group == "all":
        cats = tuple(c for g in GROUPS.values() for c in g)
    else:
        cats = tuple(c.strip() for c in args.group.split(",") if c.strip().startswith("weapon."))
    cats = tuple(sorted(cats, key=lambda c: CATEGORY_ORDER.index(c) if c in CATEGORY_ORDER else len(CATEGORY_ORDER)))
    if not cats and not args.list_categories:
        raise SystemExit("수집할 무기 분류가 없습니다 (--group)")
    wf = load_finder()
    league_q = urllib.parse.quote(args.league)
    t = ta.Tester(args.league, max(1, args.max_calls), max(0.0, args.delay), ta.user_agent(), [])
    host = ta.Host(HOST)
    last = [0.0]

    async def search(body: dict) -> dict:
        wait = max(args.search_gap, 0.0) - (time.monotonic() - last[0])
        if wait > 0:
            time.sleep(wait)
        last[0] = time.monotonic()
        status, _c, raw = t.call(host, "검색", "POST", f"/api/trade2/search/poe2/{league_q}", body)
        data = ta.parse_json(raw) if status == 200 else None
        if not isinstance(data, dict) or not data.get("id"):
            return {}
        ta.remember_ids([i for i in (data.get("result") or []) if isinstance(i, str)])
        return data

    async def fetch(ids: list, query_id: str) -> list:
        rows = ta.fetch_window(t, host, "조회", list(ids)[:10], query_id)
        return [r for r in rows if isinstance(r, dict)]

    def presets_for(cat: str) -> dict:
        """접미 후보 없이 가격만 보는 수집용 프리셋 (앱의 프리셋에 없는 종류도 수집할 수 있게)."""
        p = wf.load_presets()
        return {"defaults": p.get("defaults") or {}, "weapons": {cat: {"label": cat, "stats": []}}}

    weights = load_weights()

    rates = load_rates(wf)

    async def top_pages(cat: str, key: str, pages: int) -> tuple[list[tuple[float, float]], int, list[float]]:
        """DPS 높은 순으로 pages 쪽(쪽당 100개)을 읽는다. → ((DPS, 엑잘가격) 목록, 환산 못한 매물 수, 맨 위 쪽의 상위 10개 DPS)."""
        got: list[tuple[float, float]] = []
        unknown, first10, dps_max = 0, [], None
        for page in range(pages):
            res = await search(wf.build_query(cat, dps_key=key, dps_max=dps_max, trade_mode="securable"))
            ids = [i for i in (res.get("result") or []) if isinstance(i, str)][:TOP_PAGE]
            qid = str(res.get("id") or "")
            if not ids:
                break
            lowest = None
            for k in range(0, len(ids), 10):
                for r in await fetch(ids[k:k + 10], qid):
                    it = wf.read_result(r, [], rates, key)
                    if not it or not it.get("dps"):
                        continue
                    d = float(it["dps"])
                    lowest = d if lowest is None else min(lowest, d)
                    if page == 0 and len(first10) < 10:
                        first10.append(d)
                    if it.get("price_ex") is None:
                        unknown += 1
                    else:
                        got.append((d, float(it["price_ex"]), it, r))
            if len(ids) < TOP_PAGE or lowest is None:
                break
            dps_max = lowest - 0.1                   # 다음 쪽: 방금 본 가장 낮은 DPS 바로 아래부터
        return got, unknown, first10

    async def one_combo(cat: str, key: str) -> dict | None:
        weight = weights.get(cat, DEFAULT_WEIGHT)
        pages = pages_for(weight, args.top_pages_high)
        if pages <= 0:
            return None                      # 비중 0: 호출하지 않고 건너뜀
        # 1) 상위 매물: DPS 높은 순 100~300개의 DPS별 가격 분포 (그 맨 위 10개의 중앙값이 "상위 DPS")
        got, unknown, first10 = await top_pages(cat, key, pages)
        if not first10:
            return None
        d_top = median(first10)
        # 2) 낮은~중간 구간: 상위 DPS 의 비율을 DPS 하한으로 걸어 가장 싼 매물 가격 (dps_min=None 이 맨 아래 "하한 없음" 기준선)
        steps = [round(d_top * x, 1) for x in ratios_for(weight)]
        out = await wf.budget_for(search, fetch, cat, dps_min=None, dps_steps=steps, dps_key=key, presets=presets_for(cat),
                                  rates=rates, sample_pick="min")
        return {"d_top": round(d_top, 1), "points": [point(out["base"])] + [point(c) for c in out["curve"]],
                "top": {"pages": pages, "n": len(got), "unknown_currency": unknown,
                        "buckets": top_buckets(got, wf.representative_sample)}}


    if args.list_categories:
        status, _c, raw = t.call(host, "분류 목록", "GET", "/api/trade2/data/filters")
        data = ta.parse_json(raw) if status == 200 else None
        opts = []
        for grp in (data or {}).get("result", []) if isinstance(data, dict) else []:
            for f in grp.get("filters") or []:
                if f.get("id") == "category":
                    opts = [(o.get("id"), o.get("text")) for o in (f.get("option") or {}).get("options", [])]
        text = "## 무기 분류 id\n" + "\n".join(f"- {i} = {x}" for i, x in opts if str(i).startswith("weapon"))
        print(text)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write(text + "\n")
        return 0

    old = None
    if os.path.exists(args.out):
        try:
            with open(args.out, encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, json.JSONDecodeError):
            old = None

    def stamp(cat: str, key: str) -> str:
        w = (old or {}).get("weapons") if isinstance(old, dict) and old.get("league") == args.league else None
        w = w if isinstance(w, dict) else {}
        return str(((w.get(cat) or {}).get(key) or {}).get("collected_at") or "")

    # 가장 오래된(없는 것 먼저) 조합부터. 최근에 수집한 조합은 건너뛴다.
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(args.fresh_hours, 0))).strftime("%Y-%m-%dT%H:%MZ")
    order = sorted(((stamp(c, k), c, k) for c in cats for k in DPS_KEYS), key=lambda x: x[0])
    todo = [(c, k) for st, c, k in order if not st or st < cutoff]
    skipped = len(order) - len(todo)

    done: dict = {}
    stop = ""
    try:
        for cat, key in todo:
            weight = weights.get(cat, DEFAULT_WEIGHT)
            need = combo_cost(pages_for(weight, args.top_pages_high), weight)
            if pages_for(weight, args.top_pages_high) <= 0:
                continue
            if host.calls + need > t.max_calls:
                stop = f"이번 실행의 호출 예산({t.max_calls}회) 안에서 더 끝낼 수 없어 멈춤 (다음 실행에서 이어서 수집)"
                break
            r = asyncio.run(one_combo(cat, key))
            if r:
                r["collected_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                done.setdefault(cat, {})[key] = r
    except ta.HostStop as exc:
        stop = str(exc)
    except wf.FinderError as exc:
        stop = f"검색 로직 오류: {exc}"

    n_done = sum(len(v) for v in done.values())
    lines = [f"## 무기 곡선 수집 — {args.league}", f"호출 {host.calls}회 · 끝낸 조합 {n_done}/{len(todo)} (최근 수집이라 건너뜀 {skipped})",
             f"중단 사유: {stop}" if stop else "끝까지 진행됨"]
    if n_done:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(merge(old, args.league, done, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")), f, ensure_ascii=False, indent=1)
        lines.append(f"저장: {args.out}")
    else:
        lines.append("끝낸 조합이 없어 파일을 건드리지 않았습니다.")
    text = ta.mask("\n".join(lines))
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
