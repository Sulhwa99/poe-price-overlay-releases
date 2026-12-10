#!/usr/bin/env python3
"""무기 DPS-가격 곡선 수집기 (간단판, 2026-12-11). 표준 라이브러리만 쓴다.

무기 종류(활·석궁·한손 철퇴) × DPS 종류(물리 pdps·원소 edps)마다:
  1) DPS 높은 순 상위 10개로 이 리그의 "상위 DPS"(중앙값)를 잡고,
  2) 그 비율(40·55·70·85·100%)을 DPS 하한으로 걸어 "가장 싼 매물" 10개의 가격(최소·중앙·최대)을 모은다.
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
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                    # verify_budget.py
sys.path.insert(0, os.path.dirname(HERE))   # scripts/test_poe2_trade_access.py

import test_poe2_trade_access as ta  # noqa: E402
from verify_budget import load_finder  # noqa: E402

HOST = "https://www.pathofexile.com"
# 묶음: 하루 호출을 둘로 나눈다 (한 묶음 약 4종 × 14회). 덫은 분류 id 를 실측하기 전이라 --list-categories 로 확인한 뒤에 넣는다.
GROUPS = {
    "a": ("weapon.bow", "weapon.crossbow", "weapon.spear", "weapon.onemace"),
    "b": ("weapon.onesword", "weapon.twosword", "weapon.dagger"),
}
DPS_KEYS = ("pdps", "edps")
RATIOS = (0.4, 0.55, 0.7, 0.85, 1.0)                 # 보통
RATIOS_HIGH = (0.3, 0.45, 0.6, 0.7, 0.8, 0.9, 1.0)      # 유저가 많은 무기: 촘촘히
RATIOS_LOW = (0.5, 0.75, 1.0)                            # 유저가 적은 무기: 뼈대만 (+ 무작위 1단계)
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


def point(entry: dict) -> dict:
    s = entry.get("summary") or {}
    return {"dps_min": entry.get("dps_min"), "total": entry.get("total"), "n": s.get("n", 0),
            "min": s.get("min"), "median": s.get("median"), "max": s.get("max"),
            "unknown_currency": entry.get("unknown_currency", 0)}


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
    ap.add_argument("--max-calls", type=int, default=100)
    ap.add_argument("--delay", type=float, default=2.5)
    ap.add_argument("--search-gap", type=float, default=SEARCH_GAP)
    args = ap.parse_args(argv)

    if args.group in GROUPS:
        cats = GROUPS[args.group]
    elif args.group == "all":
        cats = tuple(c for g in GROUPS.values() for c in g)
    else:
        cats = tuple(c.strip() for c in args.group.split(",") if c.strip().startswith("weapon."))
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

    async def one_combo(cat: str, key: str) -> dict | None:
        if weights.get(cat, DEFAULT_WEIGHT) <= 0:
            return None                      # 비중 0: 호출하지 않고 건너뜀
        # 1) 상위 DPS: DPS 높은 순 10개의 중앙값
        res = await search(wf.build_query(cat, dps_key=key, trade_mode="securable"))
        ids = list(res.get("result") or [])[:10]
        rows = await fetch(ids, str(res.get("id") or "")) if ids else []
        vals = []
        for r in rows:
            it = wf.read_result(r, [], None, key)
            if it and it.get("dps"):
                vals.append(float(it["dps"]))
        if not vals:
            return None
        d_top = median(vals)
        ratios = ratios_for(weights.get(cat, DEFAULT_WEIGHT))
        steps = [round(d_top * x, 1) for x in ratios]
        # 2) 단계별 가장 싼 매물 가격 (dps_min=None 이 맨 아래 "하한 없음" 기준선)
        out = await wf.budget_for(search, fetch, cat, dps_min=None, dps_steps=steps, dps_key=key, presets=presets_for(cat))
        return {"d_top": round(d_top, 1), "points": [point(out["base"])] + [point(c) for c in out["curve"]]}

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

    done: dict = {}
    stop = ""
    try:
        for cat in cats:
            for key in DPS_KEYS:
                r = asyncio.run(one_combo(cat, key))
                if r:
                    r["collected_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                    done.setdefault(cat, {})[key] = r
    except ta.HostStop as exc:
        stop = str(exc)
    except wf.FinderError as exc:
        stop = f"검색 로직 오류: {exc}"

    old = None
    if os.path.exists(args.out):
        try:
            with open(args.out, encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, json.JSONDecodeError):
            old = None
    n_done = sum(len(v) for v in done.values())
    lines = [f"## 무기 곡선 수집 — {args.league}", f"호출 {host.calls}회 · 끝낸 조합 {n_done}/{len(cats) * len(DPS_KEYS)}",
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
