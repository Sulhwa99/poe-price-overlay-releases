#!/usr/bin/env python3
"""서판·경로석 옵션 값어치 수집기 (PoE2, 2026-12-26). 표준 라이브러리만 쓴다.

종류(서판 베이스·15등급 이상 경로석)마다:
  1) 싼 매물 30개와 비싼 매물(1·5 디바인 이상) 각 30개를 읽어, 비싼 쪽에 유난히 자주 붙는 옵션을 후보로 뽑는다.
  2) 후보 옵션마다 그 옵션만 걸고 검색해, 가장 싼 매물 10개의 중앙값(그 옵션의 시세 바닥)을 잰다.
결과는 JSON 한 파일이다. 옵션 문장·가격 통계만 남기고 판매자·매물 id·아이템 이름은 남기지 않는다.
가격은 부르는 값(등록가)이며 실제 거래가가 아니다.

지키는 것: 쿠키·인증 없음, 식별 가능한 User-Agent, 검색 간격 12초·조회 간격 4초,
429·401/403·HTML·5xx 에서 재시도 없이 중단. 종류 하나를 끝낼 때마다 저장하므로 다시 실행하면 이어서 한다.

사용:
    python scripts/affix_value/collect.py --out dist/affix_value_poe2.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import test_poe2_trade_access as ta  # noqa: E402

HOST = "https://poe.kakaogames.com"
LEAGUE = "Conquerors of Wraeclast"
SUMMARY_URL = "https://raw.githubusercontent.com/Sulhwa99/poe-price-overlay-releases/market-data/dist/market_summary_poe2.json"
SEARCH_GAP = 12.0
CALL_GAP = 4.0
TABLET_TYPES = ("의식 서판", "심연 서판", "환영 서판", "탐험 서판", "균열 서판", "감독관 서판", "방사능 노출 서판")
WAYSTONE = "경로석 15+"
MAX_CANDIDATES = 8
MIN_EXPENSIVE_HITS = 4
CURRENCY_NAMES = {"divine": "Divine Orb", "chaos": "Chaos Orb", "exalted": "Exalted Orb",
                  "annul": "Orb of Annulment", "regal": "Regal Orb", "alch": "Orb of Alchemy",
                  "vaal": "Vaal Orb", "aug": "Orb of Augmentation", "transmute": "Orb of Transmutation"}


def median(xs: list[float]) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def clean_text(text: str) -> str:
    """거래소 문장의 [키|표시] 꺾쇠를 표시 글자로 바꾸고 수치는 # 으로."""
    text = re.sub(r"\[(?:[^\]|]*\|)?([^\]]*)\]", r"\1", str(text or ""))
    return re.sub(r"\d+(?:\.\d+)?", "#", text).replace("\n", " / ")


def price_ex(entry: dict, rates: dict) -> float | None:
    price = ((entry or {}).get("listing") or {}).get("price") or {}
    amount, rate = price.get("amount"), rates.get(str(price.get("currency")))
    return float(amount) * rate if isinstance(amount, (int, float)) and rate else None


def mods_of(entry: dict) -> dict[str, str]:
    """매물 1건의 접두·접미(explicit) {옵션 id: 문장}."""
    out: dict[str, str] = {}
    for m in ((entry or {}).get("item") or {}).get("explicitMods") or []:
        if isinstance(m, dict) and str(m.get("hash", "")).startswith("stat."):
            out[m["hash"][len("stat."):]] = clean_text(m.get("description"))
    return out


def candidates(cheap: list[dict], expensive: list[dict], limit: int = MAX_CANDIDATES) -> list[dict]:
    """비싼 매물에 유난히 자주 붙는 옵션 (비싼 쪽 비율 / 싼 쪽 비율 순)."""
    count: dict[str, list] = {}
    for side, rows in enumerate((cheap, expensive)):
        for row in rows:
            for sid, text in mods_of(row).items():
                rec = count.setdefault(sid, [text, 0, 0])
                rec[1 + side] += 1
    out = []
    for sid, (text, n_cheap, n_exp) in count.items():
        if n_exp < MIN_EXPENSIVE_HITS:
            continue
        lift = (n_exp / max(1, len(expensive))) / ((n_cheap + 0.5) / max(1, len(cheap)))
        if lift > 1.0:
            out.append({"id": sid, "text": text, "n_cheap": n_cheap, "n_expensive": n_exp, "lift": round(lift, 2)})
    return sorted(out, key=lambda r: (-r["lift"], -r["n_expensive"]))[:limit]


def build_query(name: str, *, min_divine: int | None = None, stat_id: str | None = None) -> dict:
    types: dict = {"rarity": {"option": "nonunique"}}
    filters: dict = {"type_filters": {"filters": types}}
    query: dict = {"status": {"option": "securable"}, "filters": filters,
                   "stats": [{"type": "and", "filters": [{"id": stat_id}] if stat_id else []}]}
    if name == WAYSTONE:
        types["category"] = {"option": "map.waystone"}
        filters["map_filters"] = {"filters": {"map_tier": {"min": 15}}}
    else:
        query["type"] = name
    if min_divine:
        filters["trade_filters"] = {"filters": {"price": {"min": min_divine, "option": "divine"}}}
    return {"query": query, "sort": {"price": "asc"}}


class Trade:
    def __init__(self, league: str, max_calls: int) -> None:
        self.t = ta.Tester(league, max_calls, CALL_GAP, ta.user_agent(), [])
        self.host = ta.Host(HOST)
        self.league = urllib.parse.quote(league)
        self.last_search = 0.0

    def listings(self, body: dict, want: int) -> tuple[list[dict], int]:
        wait = SEARCH_GAP - (time.monotonic() - self.last_search)
        if wait > 0:
            time.sleep(wait)
        status, _c, raw = self.t.call(self.host, "검색", "POST", f"/api/trade2/search/poe2/{self.league}", body)
        self.last_search = time.monotonic()
        data = ta.parse_json(raw) if status == 200 else None
        if not isinstance(data, dict) or not data.get("id"):
            raise ta.HostStop(f"검색 실패: HTTP {status}")
        ids = [i for i in (data.get("result") or []) if isinstance(i, str)][:want]
        rows: list[dict] = []
        for k in range(0, len(ids), 10):
            rows += ta.fetch_window(self.t, self.host, "조회", ids[k:k + 10], str(data["id"]))
        return rows, int(data.get("total") or 0)


def floor_of(rows: list[dict], rates: dict) -> tuple[float | None, int]:
    prices = [p for p in (price_ex(r, rates) for r in rows) if p is not None]
    m = median(prices)
    return (round(m, 2) if m is not None else None), len(prices)


def baseline(base: float | None, mods: list[dict]) -> float | None:
    """옵션 없는 검색은 매물이 많으면 진짜 최저가부터 주지 않는다 (2026-12-26 실측: 옵션 없음 20카오스, 옵션 검색 3카오스).
    그래서 관측한 바닥값 중 가장 낮은 것을 기준가로 쓴다."""
    seen = [v for v in [base, *(m.get("floor_ex") for m in mods)] if v]
    return min(seen) if seen else None


def collect_type(trade: Trade, name: str, rates: dict) -> dict:
    cheap, total = trade.listings(build_query(name), 30)
    expensive = []
    for div in (1, 5):
        expensive += trade.listings(build_query(name, min_divine=div), 30)[0]
    base, _n = floor_of(cheap[:10], rates)
    mods = candidates(cheap, expensive)
    for m in mods:
        rows, found = trade.listings(build_query(name, stat_id=m["id"]), 10)
        m["floor_ex"], m["n_floor"] = floor_of(rows, rates)
        m["total"] = found
    mods.sort(key=lambda m: -(m["floor_ex"] or 0))
    return {"total": total, "n_cheap": len(cheap), "n_expensive": len(expensive), "base_floor_ex": baseline(base, mods),
            "mods": mods, "collected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}


def load_rates() -> dict:
    """공개 저장소의 화폐 시세 요약에서 {통화: 엑잘 가치}."""
    req = urllib.request.Request(SUMMARY_URL, headers={"User-Agent": ta.user_agent()})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    by_name = {str(r.get("en_name") or "").lower(): r.get("exalted")
               for r in (data.get("items") or {}).values() if isinstance(r, dict)}
    rates = {cur: float(by_name[n.lower()]) for cur, n in CURRENCY_NAMES.items() if by_name.get(n.lower())}
    rates["exalted"] = 1.0
    if data.get("divine_to_exalted"):
        rates["divine"] = float(data["divine_to_exalted"])
    return rates


def save(path: str, out: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--league", default=LEAGUE)
    ap.add_argument("--out", default="dist/affix_value_poe2.json")
    ap.add_argument("--types", default="", help="쉼표로 구분 (비우면 전부)")
    ap.add_argument("--max-calls", type=int, default=300)
    ap.add_argument("--fresh", action="store_true", help="이미 모은 종류도 다시")
    args = ap.parse_args(argv)
    names = [n.strip() for n in args.types.split(",") if n.strip()] or [*TABLET_TYPES, WAYSTONE]
    out = {"schema": 1, "league": args.league, "types": {}}
    try:
        with open(args.out, encoding="utf-8") as f:
            old = json.load(f)
        if old.get("league") == args.league:
            out = old
    except (OSError, ValueError):
        pass
    rates = load_rates()
    out["divine_to_exalted"] = rates.get("divine")
    trade = Trade(args.league, args.max_calls)
    for name in names:
        if name in out["types"] and not args.fresh:
            continue
        try:
            out["types"][name] = collect_type(trade, name, rates)
        except ta.HostStop as exc:
            print(f"멈춤: {exc} (다시 실행하면 이어서 합니다)")
            return 1
        save(args.out, out)
        print(f"{name}: 후보 {len(out['types'][name]['mods'])}개, 호출 누적 {trade.host.calls}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
