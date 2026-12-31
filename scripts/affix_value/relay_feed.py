#!/usr/bin/env python3
"""서판 예상 금액의 초기 자료 채우기 (2026-12-26 사용자 승인: 깃액션에서 한 시간 24번).

카카오 거래소에서 희귀·마법 서판의 싼 매물을 검색해, 앱의 Ctrl+D 수집(pricing/affix_collect.py)과
같은 모양의 묶음을 수집 서버(/collect)로 보낸다. 표준 라이브러리만 쓴다.

- 한 번 실행 = 검색 16번 + 조회 16번. 희귀 서판 검색(비싼 옵션 없는 싼 매물 7 + 비싼 옵션 13
  + 수치 구간 13 + 옵션 조합 15)과 마법 서판 검색(옵션 0개 7 + 1개 13 + 2개 7)을 시각에 따라
  돌아가며 하므로 다섯 번이면 한 바퀴다.
- 마법 서판은 옵션이 2줄까지라 타입만 거는 0옵션(바닥값), 가치 옵션 1개, 2개 조합만 검색한다.
  GGG 비로그인 제한이 빡빡해져도 옵션 필터 2개 이하로 안전하다.
- 보내는 것은 가격·희귀도·옵션 id와 수치·접두/접미뿐이다. 판매자·매물 id·아이템 이름은 남기지 않는다.
- 429·401/403·HTML·5xx 가 나오면 재시도 없이 그 자리에서 멈춘다.

사용:
    python scripts/affix_value/relay_feed.py            # 보내기
    python scripts/affix_value/relay_feed.py --dry-run --only "심연 서판"   # 보내지 않고 확인
"""
from __future__ import annotations

import argparse
from itertools import combinations
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import collect  # noqa: E402
import test_poe2_trade_access as ta  # noqa: E402

COLLECT_URL = "https://poe-collect-relay.sulhwa-poe-relay.workers.dev/collect"
# relay-collect/worker.js 의 MAP_VALUABLE, 앱 map_estimate.py 의 VALUABLE 과 같아야 한다.
VALUABLE = {
    "의식 서판": ("stat_120737942", "stat_4219853180"),
    "심연 서판": ("stat_2722831300", "stat_3550168289"),
    "환영 서판": ("stat_900933517", "stat_3962960008", "stat_2065500219"),
    "탐험 서판": ("stat_3653794255",),
    "균열 서판": ("stat_3762913035",),
    "감독관 서판": ("stat_588512487", "stat_3550168289"),
    "방사능 노출 서판": ("stat_588512487", "stat_2065500219"),
}
# 겹친 옵션 조합의 값. 앱 map_estimate.py 의 BUNDLES, worker.js 의 MAP_BUNDLES 와 같아야 한다.
_EXP3 = ("stat_3653794255", "stat_2905096233", "stat_2065500219")
BUNDLES = {
    "의식 서판": ((("stat_4219853180", "stat_120737942"), None),),
    "심연 서판": (
        (("stat_2722831300", "stat_588512487"), None),
        (("stat_2722831300", "stat_3550168289"), None),
    ),
    "환영 서판": (
        (("stat_900933517", "stat_3962960008"), None),
        (("stat_900933517", "stat_2065500219"), None),
        (("stat_3962960008", "stat_2065500219"), None),
        (("stat_900933517", "stat_3962960008", "stat_2065500219"), None),
    ),
    "탐험 서판": (
        (_EXP3, None),
        (_EXP3 + ("stat_2306002879",), (30, 20, 10, 10)),
        (("stat_3653794255", "stat_2905096233"), None),
    ),
    "감독관 서판": ((("stat_588512487", "stat_3550168289"), None),),
    "방사능 노출 서판": (
        (("stat_588512487", "stat_3793155082"), None),
        (("stat_588512487", "stat_2065500219"), None),
    ),
    "균열 서판": (
        (("stat_472809816", "stat_2778285247"), None),
        (("stat_3762913035", "stat_472809816"), None),
    ),
}
JOBS = tuple((name, stat, "rare") for name, stats in VALUABLE.items() for stat in (None, *stats)) + tuple(
    (name, bundle, "rare") for name, bundles in BUNDLES.items() for bundle in bundles)
# 수치가 가격에 영향을 주는 옵션만 중위·상위 최소값을 더 본다 (2026-12-29). 최하위는 위의 최소값 없는 검색이 맡는다.
# 맥롤은 상위 구간에 포함한다 (맥롤 전용 검색은 같은 매물만 반복돼 표본이 쌓이지 않는다).
THRESHOLDS = {
    "탐험 서판": (("stat_3653794255", (35, 38)),),
    "의식 서판": (("stat_4219853180", (50, 60)),),
    "심연 서판": (("stat_2722831300", (14, 18)),),
    "방사능 노출 서판": (("stat_2065500219", (12, 14)),),
    "환영 서판": (("stat_3962960008", (20, 25)), ("stat_2065500219", (12, 14))),
    "균열 서판": (("stat_3762913035", (2,)),),
}
JOBS += tuple(
    (name, ((stat_id,), (minimum,)), "rare")
    for name, entries in THRESHOLDS.items()
    for stat_id, minimums in entries
    for minimum in minimums
)
# 마법 서판 (2026-12-31): 옵션이 2줄까지라 0옵션(바닥값) + 가치 옵션 1개 + 2개 조합만.
# 0옵션은 타입만 걸고 가격 낮은 순으로 읽어, 매물에 붙은 실제 옵션을 Worker가 cheap/mods/combos로 나눈다.
# 조합은 1옵션 검색에도 섞여 나오지만 비싼 조합이 상위 10개 밖으로 밀릴 수 있어 따로 검색한다.
JOBS += tuple((name, None, "magic") for name in VALUABLE)
JOBS += tuple((name, stat, "magic") for name, stats in VALUABLE.items() for stat in stats)
JOBS += tuple(
    (name, ((a, b), None), "magic")
    for name, stats in VALUABLE.items()
    for a, b in combinations(stats, 2)
)
JOBS_PER_RUN = 16
ROWS = 10
MIN_ROWS = 3
_STAT_RE = re.compile(r"^(explicit|implicit|fractured|desecrated|enchant|crafted)\.stat_\d+(\|\d+)?$")
_MARKUP_RE = re.compile(r"\[(?:([^\]|]*)\|)?([^\]]*)\]")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def jobs_for(hour: int, count: int = JOBS_PER_RUN) -> list[tuple[str, object, str]]:
    """시각(1970년부터 몇 번째 시간)마다 이어지는 검색 묶음. 상태 파일 없이 돌아가며 한다."""
    start = hour * count % len(JOBS)
    return [JOBS[(start + i) % len(JOBS)] for i in range(min(count, len(JOBS)))]


def job_filters(stat: str | tuple | None) -> list[list]:
    """검색 조건 [[옵션 id, 최소값 또는 None]]. stat = 옵션 하나, 조합 (옵션들, 최소값들), 또는 None."""
    if stat is None:
        return []
    ids, mins = ((stat,), None) if isinstance(stat, str) else stat
    return [[f"explicit.{i}", mins[n] if mins else None] for n, i in enumerate(ids)]


def build_query(name: str, stat: str | tuple | None, rarity: str = "rare") -> dict:
    """서판 검색. 희귀의 싼 매물은 비싼 옵션이 붙은 매물을 빼고 읽고, 마법 0옵션은 타입만 건다."""
    if stat:
        stats = [{"type": "and", "filters": [{"id": i} if v is None else {"id": i, "value": {"min": v}}
                                             for i, v in job_filters(stat)]}]
    elif rarity == "magic":
        stats = [{"type": "and", "filters": []}]
    else:
        not_filters = [{"id": f"explicit.{s}"} for s in VALUABLE[name]]
        stats = [{"type": "and", "filters": []}, {"type": "not", "filters": not_filters}] if not_filters else [
            {"type": "and", "filters": []}]
    return {"query": {"status": {"option": "securable"}, "type": name, "stats": stats,
                      "filters": {"type_filters": {"filters": {"rarity": {"option": rarity}}}}},
            "sort": {"price": "asc"}}


def _number(text: str) -> float | None:
    m = _NUM_RE.search(text or "")
    return float(m.group()) if m else None


def _clean(text: str) -> str:
    return _MARKUP_RE.sub(lambda m: m.group(2) or m.group(1), str(text or "")).strip()


def listing(res: dict, rates: dict) -> dict | None:
    """조회 결과 1건 → affix_collect._listing 과 같은 모양 (시험이 둘을 비교한다)."""
    item = (res or {}).get("item") or {}
    price = ((res or {}).get("listing") or {}).get("price") or {}
    amount, currency = price.get("amount"), price.get("currency")
    if not isinstance(amount, (int, float)) or not currency:
        return None
    rarity = str(item.get("rarity") or "").lower() or {0: "normal", 1: "magic", 2: "rare", 3: "unique"}.get(item.get("frameType"), "")
    mods: list[list] = []
    for key, lines in item.items():
        if not (isinstance(key, str) and key.endswith("Mods") and isinstance(lines, list)):
            continue
        for e in lines:
            sid = str(e.get("hash") or "") if isinstance(e, dict) else ""
            sid = sid.removeprefix("stat.")
            if _STAT_RE.match(sid):
                tiers = e.get("mods")
                head = str((tiers[0] or {}).get("tier") or "")[:1].lower() if isinstance(tiers, list) and tiers and isinstance(tiers[0], dict) else ""
                mods.append([sid, _number(_clean(e.get("description") or "")), head if head in ("p", "s") else ""])
    props: list[list] = []
    for p in item.get("properties") or []:
        values = p.get("values") if isinstance(p, dict) else None
        if not values or not isinstance(values[0], (list, tuple)) or not values[0]:
            continue
        number = _number(str(values[0][0]))
        if number is not None:
            props.append([_clean(p.get("name") or "")[:40], number])
    rate = 1.0 if currency == "exalted" else rates.get(str(currency))
    return {"price": {"a": round(float(amount), 2), "c": str(currency)[:32]},
            "ex": round(float(amount) * float(rate), 2) if rate else None,
            "r": rarity if rarity in ("rare", "magic", "normal") else None, "mods": mods[:12], "props": props[:8]}


def build_batch(league: str, name: str, stat: str | tuple | None, results: list, total: int, rates: dict) -> dict | None:
    rows = [r for r in (listing(x, rates) for x in results[:ROWS]) if r is not None]
    if len(rows) < MIN_ROWS:
        return None
    return {"v": 1, "kind": "map", "league": league, "day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "type": name, "tier": None, "mode": "instant", "src": "c", "filters": job_filters(stat),
            "total": total, "rows": rows}


def send(batch: dict, url: str = COLLECT_URL) -> int:
    req = urllib.request.Request(url, data=json.dumps(batch).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": ta.user_agent()})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--league", default=collect.LEAGUE)
    ap.add_argument("--dry-run", action="store_true", help="보내지 않고 요약만 출력")
    ap.add_argument("--only", default="", help="이 서판 종류의 검색만 (확인용)")
    args = ap.parse_args(argv)
    jobs = [j for j in JOBS if j[0] == args.only] if args.only else jobs_for(int(time.time() // 3600))
    rates = collect.load_rates()
    trade = collect.Trade(args.league, len(jobs) * 2)
    sent = failed = 0
    for name, stat, rarity in jobs:
        label = f"{name}(마법)" if rarity == "magic" else name
        stat_label = "(바닥값)" if rarity == "magic" and stat is None else (stat or "(싼 매물)")
        try:
            results, total = trade.listings(build_query(name, stat, rarity), ROWS)
        except ta.HostStop as exc:
            print(f"멈춤: {exc} (보낸 묶음 {sent}개, 호출 {trade.host.calls}회)")
            return 1
        batch = build_batch(args.league, name, stat, results, total, rates)
        if batch is None:
            print(f"{label} {stat_label}: 매물 {len(results)}개뿐이라 건너뜀")
            continue
        prices = sorted(r["ex"] for r in batch["rows"] if r["ex"] is not None)
        status = "시험(보내지 않음)" if args.dry_run else send(batch)
        print(f"{label} {stat_label}: 전체 {total}개, 읽음 {len(batch['rows'])}개, "
              f"가장 싼 {prices[0] if prices else '-'} / 가운데 {prices[len(prices) // 2] if prices else '-'} ex → {status}", flush=True)
        if not args.dry_run:
            if status == 200:
                sent += 1
            else:
                failed += 1
    print(f"끝: 보낸 묶음 {sent}개, 실패 {failed}개, 거래소 호출 {trade.host.calls}회")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
