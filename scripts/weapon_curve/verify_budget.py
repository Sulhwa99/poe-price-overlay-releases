#!/usr/bin/env python3
"""무기 찾기 "예산으로 찾기" 실검색 검증 (수동 실행 전용, 호스트당 약 8~10회 호출).

앱의 검색 로직(weapon_finder.find_by_budget)을 그대로 돌려, 아직 실측하지 못한 값을 확인한다.
  1. 가격 상한 필터(trade_filters.price {max, option})가 통하는가: 받은 매물이 모두 예산 이하인가
  2. 통화 옵션 `exalted_divine`의 뜻: 받은 매물의 통화 분포와 가격 (엑잘 상당인지 / 엑잘·디바인만인지)
  3. DPS 하한 + 접미 조합 검색이 통하는가: 기준 DPS(D0), 하한, 단계별 총 건수와 조회 건수
  4. 거래 방식 `securable`의 뜻: 같은 검색을 online 으로 한 번 더 했을 때 총 건수 차이 (2026-12-10 실측: 즉시 구매, 오프라인 판매자 포함)
  5. DPS 종류(총합/물리/원소) 선택이 통하는가: 선택한 종류의 값이 하한 이상인가
  6. 점수 순위가 상식에 맞는가: 상위 후보의 DPS 비율·접미 값·가격

지키는 것 (verify_structure.py 와 같다): 표준 라이브러리만, 쿠키·인증 없음, 식별 가능한 User-Agent,
호출 사이 대기, 429·HTML·401/403·5xx 에서 재시도 없이 중단, 매물 id·계정명을 출력하지 않는다.

사용:
    python scripts/weapon_curve/verify_budget.py --league Standard --category weapon.bow --budget 50 --dps-key dps
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))      # scripts/test_poe2_trade_access.py

import test_poe2_trade_access as ta  # noqa: E402

DEFAULT_HOST = "https://www.pathofexile.com"
SEARCH_GAP = 5.0
_LAST_SEARCH = [0.0]

# 앱의 검색 로직 위치: 비공개 저장소(core/...) 또는 공개 저장소에 복사해 둔 같은 폴더.
_FINDER_CANDIDATES = [
    (os.path.join(os.path.dirname(os.path.dirname(HERE)), "core", "poe_core", "pricing", "weapon_finder.py"),
     os.path.join(os.path.dirname(os.path.dirname(HERE)), "core", "poe_core", "data", "weapon_finder.json")),
    (os.path.join(HERE, "weapon_finder.py"), os.path.join(HERE, "weapon_finder.json")),
]


def load_finder():
    for code, data in _FINDER_CANDIDATES:
        if os.path.exists(code) and os.path.exists(data):
            spec = importlib.util.spec_from_file_location("weapon_finder", code)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["weapon_finder"] = mod
            spec.loader.exec_module(mod)
            mod.DATA_PATH = type(mod.DATA_PATH)(data)
            return mod
    raise SystemExit("weapon_finder.py / weapon_finder.json 을 찾지 못했습니다")


def summarize_rows(rows: list[dict], price_cap: float) -> dict:
    """조회한 매물의 통화·가격 분포. 판매자 정보는 읽지 않는다."""
    cur: dict[str, int] = {}
    amounts: dict[str, list[float]] = {}
    over = 0
    for r in rows:
        price = ((r or {}).get("listing") or {}).get("price") or {}
        c = str(price.get("currency", "?"))
        a = price.get("amount")
        cur[c] = cur.get(c, 0) + 1
        if isinstance(a, (int, float)) and not isinstance(a, bool):
            amounts.setdefault(c, []).append(float(a))
            if c in ("exalted", "exalted_divine") and a > price_cap:
                over += 1
    return {"currencies": cur, "amounts": {c: (min(v), max(v)) for c, v in amounts.items()},
            "over_cap_exalted": over, "n": len(rows)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--league", default="Standard")
    ap.add_argument("--category", default="weapon.bow")
    ap.add_argument("--budget", type=float, default=50.0, help="예산(엑잘 기준 숫자)")
    ap.add_argument("--dps-key", default="dps", choices=["dps", "pdps", "edps"])
    ap.add_argument("--max-calls", type=int, default=14)
    ap.add_argument("--delay", type=float, default=2.5)
    ap.add_argument("--search-gap", type=float, default=5.0)
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--out-dir", default="out")
    args = ap.parse_args(argv)

    global SEARCH_GAP
    SEARCH_GAP = max(0.0, args.search_gap)
    wf = load_finder()
    league_q = urllib.parse.quote(args.league)
    t = ta.Tester(args.league, max(1, args.max_calls), max(0.0, args.delay), ta.user_agent(), [])
    host = ta.Host(args.host)
    log: list[dict] = []          # 검색별 기록
    all_rows: list[dict] = []     # 조회한 매물 전체 (출력 안 함, 통계용)

    async def search(body: dict) -> dict:
        wait = SEARCH_GAP - (time.monotonic() - _LAST_SEARCH[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_SEARCH[0] = time.monotonic()
        status, _c, raw = t.call(host, f"검색 {len(log) + 1}", "POST", f"/api/trade2/search/poe2/{league_q}", body)
        data = ta.parse_json(raw) if status == 200 else None
        if not isinstance(data, dict) or not data.get("id"):
            msg = ""
            if status == 400 and isinstance(data, dict):
                msg = str((data.get("error") or {}).get("message", ""))[:200]
            log.append({"status": status, "total": None, "query": body, "error": msg})
            return {}
        ta.remember_ids([i for i in (data.get("result") or []) if isinstance(i, str)])
        log.append({"status": status, "total": data.get("total"), "query": body, "error": ""})
        return data

    async def fetch(ids: list, query_id: str) -> list:
        rows = ta.fetch_window(t, host, f"조회 {len(log)}", list(ids)[:10], query_id)
        out = [r for r in rows if isinstance(r, dict)]
        all_rows.extend(out)
        if log:
            log[-1]["fetched"] = len(out)
        return out

    result, stop, online_total = None, "", None
    try:
        result = asyncio.run(wf.find_by_budget(search, fetch, args.category, args.budget, dps_key=args.dps_key))
        # 4) 거래 방식: 같은 기준 검색을 온라인 판매자로만 한 번 더 (조회 없이 총 건수만 본다)
        q = wf.build_query(args.category, price_max=args.budget, dps_key=args.dps_key, trade_mode="online")
        wait = SEARCH_GAP - (time.monotonic() - _LAST_SEARCH[0])
        if wait > 0:
            time.sleep(wait)
        status, _c, raw = t.call(host, "거래 방식 비교(online)", "POST", f"/api/trade2/search/poe2/{league_q}", q)
        d = ta.parse_json(raw) if status == 200 else None
        online_total = d.get("total") if isinstance(d, dict) else None
    except ta.HostStop as exc:
        stop = str(exc)
    except wf.FinderError as exc:
        stop = f"검색 로직 오류: {exc}"

    text = render(args, host, log, all_rows, result, online_total, stop)
    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "budget_summary.md"), "w", encoding="utf-8") as f:
        f.write(text)
    print(ta.mask(text))
    return 0


def render(args, host, log, rows, result, online_total, stop) -> str:
    L = [f"## 예산으로 찾기 실검색 검증 — {host.name}",
         f"리그 `{args.league}` · 분류 `{args.category}` · 예산 {args.budget:g} · DPS 종류 `{args.dps_key}` · 호출 {host.calls}회",
         f"중단 사유: {stop}" if stop else "끝까지 진행됨", ""]
    L += ["### 검색 단계", "| # | 상태 | 총 건수 | 조회 | DPS 하한 | 접미 | 정렬 | 오류 |", "|---|---|---|---|---|---|---|---|"]
    for i, e in enumerate(log, 1):
        q = e["query"]
        eq = (q["query"]["filters"].get("equipment_filters") or {}).get("filters") or {}
        floor = ", ".join(f"{k}≥{v['min']}" for k, v in eq.items()) or "-"
        stats = ",".join(f["id"].split("_")[-1] for g in (q["query"].get("stats") or []) for f in g["filters"]) or "-"
        L.append(f"| {i} | {e['status']} | {e['total']} | {e.get('fetched', '-')} | {floor} | {stats} | {q.get('sort')} | {e['error'] or ''} |")
    L.append("")
    s = summarize_rows(rows, args.budget)
    L += ["### 가격 상한·통화", f"- 조회한 매물 {s['n']}건, 통화 분포 {s['currencies']}",
          f"- 통화별 가격 범위(최소~최대): {s['amounts']}",
          f"- 엑잘 표기 매물 중 예산({args.budget:g}) 초과: {s['over_cap_exalted']}건 "
          "(0이면 상한 필터가 통한 것. 디바인 표기 매물이 섞이면 `exalted_divine`은 엑잘 환산이 아닐 수 있다)", ""]
    L += ["### 거래 방식", f"- securable 기준 검색 총 건수: {log[0]['total'] if log else '-'}",
          f"- online 기준 같은 검색 총 건수: {online_total}",
          "- 두 값이 같으면 `securable`은 온라인 판매자 조건을 이미 포함하는 것이고, 크게 다르면 아니다.", ""]
    if result:
        L += ["### 결과", f"- 기준 DPS(D0) {result['d0']} / 하한 {result['dps_floor']} / 검색 {result['searches']}회 / 후보 {len(result['candidates'])}건"]
        for n, c in enumerate(result["candidates"], 1):
            pr = c.get("price") or {}
            L.append(f"  {n}. {args.dps_key} {c['dps']:g} ({c['dps_pct']}%) · 점수 {c['score']} · {pr.get('amount')} {pr.get('currency')}"
                     f" · 접미값 {dict((k.split('_')[-1], v) for k, v in c['values'].items())}")
        for note in result.get("notes") or []:
            L.append(f"- 안내: {note}")
        floor_ok = all(c["dps"] >= result["dps_floor"] for c in result["candidates"]) if result["dps_floor"] else None
        L.append(f"- 후보가 모두 선택한 종류의 DPS 하한 이상인가: {floor_ok}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
