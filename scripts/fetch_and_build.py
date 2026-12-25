"""파우스투스 화폐 거래소 시계열 수집 · SQLite 적재 · 요약 JSON 빌드 스크립트.

GitHub Actions(30분~1시간 주기) 또는 로컬에서 Python 3.11 표준 라이브러리만으로 실행된다.
- `--game poe1`(기본): 공식 Currency Exchange API(/api/currency-exchange/{hour})에서 최근 스냅샷 수집
- `--game poe2`: PoE2 교환소 API(/api/currency-exchange/poe2/{hour})에서 수집, 기준 화폐는 엑잘티드(ex)
- SQLite에 저장하고 14일이 지난 행은 자동 DELETE + VACUUM
- 직전 6시간 이동평균 대비 급등 Top 10(top_spikes) 및 아이템별 24h/7d 스파크라인 계산
- dist/market_summary.json(PoE1) / dist/market_summary_poe2.json(PoE2) 생성
- `--variant hardcore`: 같은 DB의 하드코어 리그만 집계해 dist/market_summary_hc.json(PoE1) / dist/market_summary_poe2_hc.json(PoE2) 생성
  (소프트코어로 대체하지 않으며, 하드코어 리그 자료가 없으면 직전 파일을 그대로 두고 종료 코드 2)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import math
import os
import re
import sqlite3
import statistics
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("fetch_and_build")

CX_URL = "https://web.poecdn.com/api/currency-exchange"
CX_POE2_URL = "https://web.poecdn.com/api/currency-exchange/poe2"
# PoE2 시즌 리그의 마지막 시각이 다른 리그보다 이 시간 넘게 뒤처지면 "시즌 종료"로 본다 (교환소 자료는 1시간 단위).
POE2_SEASON_ENDED_GAP_S = 6 * 3600
BASE_ITEMS_URL = "https://repoe-fork.github.io/base_items.min.json"
POE2_BASE_ITEMS_URL = "https://repoe-fork.github.io/poe2/base_items.min.json"
KAKAO_ITEMS_URL = "https://poe.game.daum.net/api/trade/data/items"
GGG_ITEMS_URL = "https://www.pathofexile.com/api/trade/data/items"
KAKAO_STATIC_URL = "https://poe.game.daum.net/api/trade/data/static"
GGG_STATIC_URL = "https://www.pathofexile.com/api/trade/data/static"
# PoE2는 trade2 경로를 쓴다 (실측 2026-12-04, core/poe_core/games/poe2.py).
POE2_KAKAO_ITEMS_URL = "https://poe.kakaogames.com/api/trade2/data/items"
POE2_GGG_ITEMS_URL = "https://www.pathofexile.com/api/trade2/data/items"
POE2_KAKAO_STATIC_URL = "https://poe.kakaogames.com/api/trade2/data/static"
POE2_GGG_STATIC_URL = "https://www.pathofexile.com/api/trade2/data/static"

CHAOS = "Metadata/Items/Currency/CurrencyRerollRare"
DIVINE = "Metadata/Items/Currency/CurrencyModValues"
EXALTED = "Metadata/Items/Currency/CurrencyAddModToRare"

KNOWN: dict[str, str] = {
    "Metadata/Items/Currency/CurrencyRerollRare": "Chaos Orb",
    "Metadata/Items/Currency/CurrencyModValues": "Divine Orb",
    "Metadata/Items/Currency/CurrencyDuplicate": "Mirror of Kalandra",
    "Metadata/Items/Currency/CurrencyAddModToRare": "Exalted Orb",
    "Metadata/Items/Currency/CurrencyUpgradeToRare": "Orb of Alchemy",
    "Metadata/Items/Currency/CurrencyRerollMagic": "Orb of Alteration",
    "Metadata/Items/Currency/CurrencyUpgradeMagicToRare": "Regal Orb",
}

KO_FALLBACK: dict[str, str] = {
    "chaos orb": "카오스 오브",
    "divine orb": "신성한 오브",
    "mirror of kalandra": "칼란드라의 거울",
    "exalted orb": "엑잘티드 오브",
    "orb of alchemy": "연금술의 오브",
    "orb of alteration": "변화의 오브",
    "regal orb": "제왕의 오브",
    "scroll of wisdom": "감정 스크롤",
    "portal scroll": "포탈 스크롤",
}

# 게임별 수집 설정. PoE2는 기준 화폐가 엑잘티드(ex)이고 고가 보조 페어가 디바인(div)이다.
GAME_CONFIG: dict[str, dict[str, Any]] = {
    "poe1": {
        "cx_url": CX_URL,
        "base_items_url": BASE_ITEMS_URL,
        "items_urls": (KAKAO_ITEMS_URL, GGG_ITEMS_URL),
        "static_urls": (KAKAO_STATIC_URL, GGG_STATIC_URL),
        "base_currency": CHAOS,
        "high_currency": DIVINE,
        "default_db": "data/history.db",
        "default_out": "dist/market_summary.json",
    },
    "poe2": {
        "cx_url": CX_POE2_URL,
        "base_items_url": POE2_BASE_ITEMS_URL,
        "items_urls": (POE2_KAKAO_ITEMS_URL, POE2_GGG_ITEMS_URL),
        "static_urls": (POE2_KAKAO_STATIC_URL, POE2_GGG_STATIC_URL),
        "base_currency": EXALTED,
        "high_currency": DIVINE,
        "default_db": "data/history_poe2.db",
        "default_out": "dist/market_summary_poe2.json",
    },
}


def slugify(name: str) -> str:
    """영문 이름을 요약 JSON 키(slug)로 정규화한다."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def build_user_agent() -> str:
    """PoE API 정책용 User-Agent 문자열을 구성한다."""
    explicit = (os.getenv("POE_USER_AGENT") or "").strip()
    if explicit:
        return explicit
    cid = (os.getenv("POE_CLIENT_ID") or os.getenv("CLIENT_ID") or "poe-price-overlay").strip()
    return f"OAuth {cid}/market-pipeline (contact: Sulhwa99)"


def pair_price(market: dict[str, Any], base: str, other: str) -> float | None:
    """기준 화폐(base) 쌍에서 상대 1개의 base 환산 가격을 계산한다."""
    vol = market.get("volume_traded") or {}
    vol_b, vol_o = vol.get(base) or 0, vol.get(other) or 0
    if vol_b and vol_o:
        return float(vol_b) / float(vol_o)
    lows: list[float] = []
    highs: list[float] = []
    for side in (market.get("lowest_ratio") or {}, market.get("highest_ratio") or {}):
        b, o = side.get(base) or 0, side.get(other) or 0
        if b and o:
            (lows if side is market.get("lowest_ratio") else highs).append(float(b) / float(o))
    vals = lows + highs
    return sum(vals) / len(vals) if vals else None


def fetch_json(url: str, headers: dict[str, str], timeout: int = 20) -> Any | None:
    """HTTP GET으로 JSON을 가져온다. 404는 None을 반환한다."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"HTTP {exc.code} for {url}") from exc


def load_base_names(headers: dict[str, str], game: str = "poe1") -> dict[str, str]:
    """RePoE base_items.min.json에서 metadata id → 영문 이름 표를 읽는다 (게임별 URL)."""
    cfg = GAME_CONFIG.get(game, GAME_CONFIG["poe1"])
    data = fetch_json(cfg["base_items_url"], headers, timeout=30)
    out = dict(KNOWN)
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict) and v.get("name"):
                out[k] = str(v["name"])
    return out


def load_ko_names(headers: dict[str, str], game: str = "poe1") -> dict[str, str]:
    """카카오/GGG 정적 데이터에서 영문(소문자) → 한글 이름 매핑을 구축한다.

    해외 GitHub Actions 러너 IP에서 카카오 API 접속이 막히거나 실패해도
    기본 화폐 한글명(KO_FALLBACK)만 유지하고 안전하게 빈 나머지로 계속 진행한다.
    """
    cfg = GAME_CONFIG.get(game, GAME_CONFIG["poe1"])
    ko_static_url, en_static_url = cfg["static_urls"]
    ko_items_url, en_items_url = cfg["items_urls"]
    ko_map = dict(KO_FALLBACK)
    try:
        ko_static = fetch_json(ko_static_url, headers, timeout=15) or {}
        en_static = fetch_json(en_static_url, headers, timeout=15) or {}
        ko_by_id: dict[str, str] = {}
        for cat in ko_static.get("result") or []:
            for entry in cat.get("entries") or []:
                eid, text = entry.get("id"), entry.get("text")
                if eid and text:
                    ko_by_id[str(eid)] = str(text)
        for cat in en_static.get("result") or []:
            for entry in cat.get("entries") or []:
                eid, text = entry.get("id"), entry.get("text")
                if eid and text and str(eid) in ko_by_id:
                    ko_map[str(text).lower()] = ko_by_id[str(eid)]
    except Exception as exc:  # noqa: BLE001
        log.info("정적 한글 이름표 생략(영문 폴백): %s", exc)

    try:
        ko_items = fetch_json(ko_items_url, headers, timeout=15) or {}
        en_items = fetch_json(en_items_url, headers, timeout=15) or {}
        ko_cats = {c.get("id"): c.get("entries") or [] for c in (ko_items.get("result") or []) if c.get("id")}
        for cat in en_items.get("result") or []:
            cid = cat.get("id")
            if cid not in ko_cats:
                continue
            ko_entries = ko_cats[cid]
            en_entries = cat.get("entries") or []
            if len(ko_entries) != len(en_entries):
                continue
            for ke, ee in zip(ko_entries, en_entries):
                en_t = ee.get("type") or ee.get("name")
                ko_t = ke.get("type") or ke.get("name")
                if en_t and ko_t:
                    ko_map.setdefault(str(en_t).lower(), str(ko_t))
    except Exception as exc:  # noqa: BLE001
        log.info("아이템 한글 이름표 생략(영문 폴백): %s", exc)

    return ko_map


def init_db(conn: sqlite3.Connection) -> None:
    """SQLite 스키마와 인덱스를 생성한다."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS snapshots (
            league  TEXT NOT NULL,
            hour_ts INTEGER NOT NULL,
            item_id TEXT NOT NULL,
            en_name TEXT NOT NULL,
            ko_name TEXT NOT NULL DEFAULT '',
            chaos   REAL NOT NULL,
            divine  REAL,
            volume  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (league, hour_ts, item_id)
        )
        """
    )
    # 직거래값은 (리그, 정시)마다 압축 한 덩어리로 둔다. 줄마다 저장했더니 47시간에 20MB라
    # 이력 파일이 GitHub 한도(100MB)를 넘길 뻔했다 (2026-12-25).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS quote_blobs (league TEXT NOT NULL, hour_ts INTEGER NOT NULL,"
        " data BLOB NOT NULL, PRIMARY KEY (league, hour_ts))"
    )
    old_rows = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'quote_prices'").fetchone()
    old_index = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_snapshots_league_ts'").fetchone()
    if old_rows:  # 옛 줄 저장분은 버리고 다시 받는다
        conn.execute("DROP TABLE quote_prices")
        conn.execute("DROP TABLE IF EXISTS quote_hours")
    conn.execute("CREATE TABLE IF NOT EXISTS quote_hours (hour_ts INTEGER PRIMARY KEY)")
    conn.execute("DROP INDEX IF EXISTS idx_snapshots_league_ts")  # 기본 키와 겹치는 색인
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_league_item_ts ON snapshots (league, item_id, hour_ts)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS collected_hours (
            hour_ts    INTEGER PRIMARY KEY,
            fetched_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()


def extract_league_rows(
    hour_ts: int,
    markets: list[dict[str, Any]],
    base_names: dict[str, str],
    ko_names: dict[str, str],
    game: str = "poe1",
) -> list[tuple[str, int, str, str, str, float, float | None, int]]:
    """한 정시의 markets 응답에서 공개 리그별 스냅샷 행 리스트를 만든다.

    게임별 기준 화폐(PoE1 카오스·PoE2 엑잘티드)로 단가를 만들고, 고가 보조 페어(디바인)의
    거래량이 더 많으면 그 가격으로 덮어쓴다. PoE1의 기존 선택 규칙은 그대로 둔다.
    """
    cfg = GAME_CONFIG.get(game, GAME_CONFIG["poe1"])
    base_currency = cfg["base_currency"]
    high_currency = cfg["high_currency"]
    base_slug = slugify(base_names.get(base_currency) or KNOWN.get(base_currency) or "")
    high_slug = slugify(base_names.get(high_currency) or KNOWN.get(high_currency) or "")
    by_league: dict[str, list[dict[str, Any]]] = {}
    for m in markets:
        lg = str(m.get("league") or "").strip()
        if not lg or "(PL" in lg or "PL" in lg.split():
            continue
        by_league.setdefault(lg, []).append(m)

    rows: list[tuple[str, int, str, str, str, float, float | None, int]] = []
    for lg, lg_markets in by_league.items():
        prices: dict[str, tuple[str, float, int]] = {}  # item_id -> (en_name, base_price, vol)
        seen_meta: set[str] = set()

        def _collect(base: str, mult: float) -> None:
            for m in lg_markets:
                pair = m.get("market_pair") or []
                if base not in pair or len(pair) != 2:
                    continue
                other = pair[0] if pair[1] == base else pair[1]
                en_name = base_names.get(other) or KNOWN.get(other)
                if not en_name:
                    continue
                slug = slugify(en_name)
                if not slug:
                    continue
                raw = pair_price(m, base, other)
                if not raw or raw <= 0:
                    continue
                base_val = float(raw) * mult
                vol = int((m.get("volume_traded") or {}).get(other) or 0)
                if slug in prices:
                    prev_name, prev_price, prev_vol = prices[slug]
                    total_vol = prev_vol + vol
                    if game == "poe2":
                        # PoE2: 1건짜리 저가 엑잘 페어가 정상 디바인 페어를 덮어쓰지 않도록
                        # 거래량 우위(또는 동률+양수 거래량+고가)일 때만 디바인 페어를 쓴다.
                        prefer_high = base == high_currency and (
                            vol > prev_vol or (vol == prev_vol and vol > 0 and base_val >= mult)
                        )
                    else:
                        prefer_high = base == high_currency and (
                            vol > prev_vol or (vol == prev_vol and base_val >= mult)
                        )
                    if not prefer_high:
                        if total_vol != prev_vol:
                            prices[slug] = (prev_name, prev_price, total_vol)
                        continue
                    vol = total_vol
                seen_meta.add(other)
                prices[slug] = (en_name, base_val, vol)

        _collect(base_currency, 1.0)
        high_entry = prices.get(high_slug) if high_slug else None
        high_val = high_entry[1] if high_entry and high_entry[1] > 0 else None
        if high_val:
            _collect(high_currency, high_val)

        if base_slug and base_slug not in prices:
            prices[base_slug] = (base_names.get(base_currency) or KNOWN.get(base_currency) or "", 1.0, 0)

        for item_id, (en_name, base_val, vol) in prices.items():
            high_val_out = round(base_val / high_val, 4) if high_val and high_val > 0 else None
            ko_name = ko_names.get(en_name.lower(), "")
            rows.append((lg, hour_ts, item_id, en_name, ko_name, float(base_val), high_val_out, vol))
    return rows


def collect_snapshots(
    conn: sqlite3.Connection,
    headers: dict[str, str],
    base_names: dict[str, str],
    ko_names: dict[str, str],
    backfill_hours: int = 168,
    max_fetch: int = 48,
    now_ts: int | None = None,
    game: str = "poe1",
) -> int:
    """누락된 최근 정시 스냅샷을 병렬 fetch해 SQLite에 저장한다. 저장한 시간 수를 반환."""
    cfg = GAME_CONFIG.get(game, GAME_CONFIG["poe1"])
    now = int(now_ts if now_ts is not None else time.time())
    cur = now - (now % 3600)
    candidates = [cur - h * 3600 for h in range(0, max(0, backfill_hours) + 1)]
    existing = {row[0] for row in conn.execute("SELECT hour_ts FROM collected_hours").fetchall()}
    if game == "poe2":
        # 직거래 값이 아직 없는 정시는 다시 받는다 (한 번에 max_fetch 시간씩 채워진다).
        existing &= {row[0] for row in conn.execute("SELECT hour_ts FROM quote_hours").fetchall()}
    missing = [h for h in candidates if h not in existing][: max(1, max_fetch)]
    if not missing:
        return 0

    def _fetch_one(hour_ts: int) -> tuple[int, dict[str, Any] | None]:
        try:
            data = fetch_json(f"{cfg['cx_url']}/{hour_ts}", headers, timeout=20)
            return hour_ts, data
        except Exception as exc:  # noqa: BLE001
            log.warning("시간 %s 조회 실패: %s", hour_ts, exc)
            return hour_ts, None

    fetched: list[tuple[int, dict[str, Any] | None]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(missing))) as pool:
        futures = [pool.submit(_fetch_one, h) for h in missing]
        for fut in concurrent.futures.as_completed(futures):
            fetched.append(fut.result())

    saved_hours = 0
    for hour_ts, data in sorted(fetched, key=lambda x: x[0]):
        if not isinstance(data, dict):
            continue
        markets = data.get("markets") or []
        if not markets:
            continue
        rows = extract_league_rows(hour_ts, markets, base_names, ko_names, game=game)
        if not rows:
            continue
        conn.executemany(
            """
            INSERT OR REPLACE INTO snapshots (league, hour_ts, item_id, en_name, ko_name, chaos, divine, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        if game == "poe2":
            store_quote_rows(conn, extract_direct_rows(hour_ts, markets, base_names, game=game))
            conn.execute("INSERT OR REPLACE INTO quote_hours (hour_ts) VALUES (?)", (hour_ts,))
        conn.execute(
            "INSERT OR REPLACE INTO collected_hours (hour_ts, fetched_at) VALUES (?, ?)",
            (hour_ts, now),
        )
        saved_hours += 1
    conn.commit()
    return saved_hours


def prune_old_data(conn: sqlite3.Connection, retention_days: int = 14, now_ts: int | None = None) -> int:
    """retention_days 이전 행을 삭제하고 삭제가 발생하면 VACUUM으로 DB 용량을 정리한다."""
    now = int(now_ts if now_ts is not None else time.time())
    cutoff = now - retention_days * 86400
    cur1 = conn.execute("DELETE FROM snapshots WHERE hour_ts < ?", (cutoff,))
    cur2 = conn.execute("DELETE FROM collected_hours WHERE hour_ts < ?", (cutoff,))
    quote_cutoff = now - QUOTE_RETENTION_S
    conn.execute("DELETE FROM quote_blobs WHERE hour_ts < ?", (quote_cutoff,))
    conn.execute("DELETE FROM quote_hours WHERE hour_ts < ?", (quote_cutoff,))
    deleted = (cur1.rowcount or 0) + (cur2.rowcount or 0)
    conn.commit()
    # 표·색인을 지운 뒤에도 파일은 그대로라, 빈 자리가 1할을 넘으면 줄인다
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if deleted > 0 or free * 10 > conn.execute("PRAGMA page_count").fetchone()[0]:
        conn.execute("VACUUM")
    return deleted


def hardcore_league_name(primary: str, game: str) -> str:
    """주 리그(primary)에 대응하는 하드코어 리그 이름을 규칙으로 만든다.

    - `Standard` → `Hardcore` (두 게임 공통)
    - 이미 하드코어 리그면 대소문자 무시하고 그대로 반환(PoE1 `Hardcore `, PoE2 `HC ` 접두)
    - PoE1: `Covens` → `Hardcore Covens`, PoE2: `Conquerors of Wraeclast` → `HC Conquerors of Wraeclast`
    """
    name = (primary or "").strip()
    if not name:
        return ""
    if name.casefold() == "standard":
        return "Hardcore"
    if name.casefold() == "hardcore" or name.upper() == "HC":
        return name
    if name.casefold().startswith("hardcore ") or name.upper().startswith("HC "):
        return name
    prefix = "HC " if game == "poe2" else "Hardcore "
    return prefix + name


def pick_hardcore_league(conn: sqlite3.Connection, primary: str, game: str) -> str:
    """primary에 대응하는 하드코어 리그 이름을 DB snapshots에서 대소문자 무시로 찾아 반환한다.

    해당 리그 행이 없으면 빈 문자열을 반환한다. 소프트코어(primary)나 다른 리그로 절대 폴백하지 않는다.
    """
    target = hardcore_league_name(primary, game)
    if not target:
        return ""
    want = target.casefold()
    rows = conn.execute("SELECT DISTINCT league FROM snapshots").fetchall()
    for (league,) in rows:
        if str(league).strip().casefold() == want:
            return str(league)
    return ""


def pick_league(conn: sqlite3.Connection, preferred: str | None = None, game: str = "poe1") -> str:
    """요약 JSON 생성에 사용할 주 리그를 선택한다.

    PoE2는 같은 시즌의 하드코어 리그 이름이 `HC ...`로 오므로 함께 제외한다.
    """
    rows = conn.execute(
        "SELECT league, MAX(hour_ts) AS mx, COUNT(*) AS cnt FROM snapshots GROUP BY league ORDER BY mx DESC, cnt DESC"
    ).fetchall()
    leagues = [r[0] for r in rows]
    if not leagues:
        return preferred or "Standard"
    if preferred:
        for lg in leagues:
            if lg.casefold() == preferred.casefold():
                return lg
    seasonal = [
        lg for lg in leagues
        if "Hardcore" not in lg and "Ruthless" not in lg and "Standard" != lg and "PL" not in lg
        and not (game == "poe2" and lg.upper().startswith("HC "))
    ]
    if game == "poe2" and seasonal:
        # 시즌 리그가 끝나 새 리그가 열리기 전(예: 1.0 오픈 대기)에는 시즌 리그의 마지막 시각이
        # 다른 리그(Standard)보다 한참 뒤처진다. 이때는 Standard를 요약 대상으로 삼아야
        # Standard만 있는 기간에도 앱이 공식 요약을 쓸 수 있다.
        mx_by_league = {r[0]: int(r[1] or 0) for r in rows}
        newest_all = max(mx_by_league.values())
        standard = next((lg for lg in leagues if lg.casefold() == "standard"), None)
        if standard and newest_all - mx_by_league[seasonal[0]] > POE2_SEASON_ENDED_GAP_S:
            return standard
    return seasonal[0] if seasonal else leagues[0]


# PoE2 직거래가 (제보 2026-12-25): 대표값(chaos/exalted)은 거래가 많은 디바인 페어 환산일 수 있어
# 거래소에서 보이는 엑잘가와 달랐다(경악의 에센스 293 vs 189). 대표값은 그대로 두고, 화폐마다
# 그 화폐와 직접 거래한 페어만으로 만든 값을 별도 필드(`exalted_direct`·`chaos_direct`·`divine_direct`)로 낸다.
# 거래가 아주 적으면 1건짜리 값이 튀므로(실측 107 vs 488) 아래 기준을 넘을 때만 낸다.
DIRECT_QUOTES: dict[str, str] = {"exalted": EXALTED, "chaos": CHAOS, "divine": DIVINE}
DIRECT_MIN_HOUR_VOLUME = 3
DIRECT_MIN_DAY_VOLUME = 10
DIRECT_MAX_AGE_S = 6 * 3600
QUOTE_RETENTION_S = 8 * 86400  # 화면이 쓰는 가장 긴 선이 7일이다


def extract_direct_rows(
    hour_ts: int, markets: list[dict[str, Any]], base_names: dict[str, str], game: str = "poe2",
) -> list[tuple[str, int, str, str, float, int]]:
    """엑잘·카오스·디바인과 직접 거래한 페어의 (리그, 정시, 화폐, 품목, 그 화폐로 1개 가격, 품목 거래 수).

    화폐끼리의 페어(예: 디바인↔카오스)는 양쪽 방향으로 한 줄씩 낸다.
    """
    rows: list[tuple[str, int, str, str, float, int]] = []
    for m in markets:
        lg = str(m.get("league") or "").strip()
        pair = m.get("market_pair") or []
        if not lg or "(PL" in lg or "PL" in lg.split() or len(pair) != 2:
            continue
        vol = m.get("volume_traded") or {}
        for quote, meta in DIRECT_QUOTES.items():
            if meta not in pair:
                continue
            other = pair[0] if pair[1] == meta else pair[1]
            if other == meta:
                continue
            slug = slugify(base_names.get(other) or KNOWN.get(other) or "")
            vol_quote, vol_other = vol.get(meta) or 0, vol.get(other) or 0
            if slug and vol_quote and vol_other:
                rows.append((lg, hour_ts, quote, slug, float(vol_quote) / float(vol_other), int(vol_other)))
    return rows


def store_quote_rows(conn: sqlite3.Connection, rows: list[tuple[str, int, str, str, float, int]]) -> None:
    """extract_direct_rows 결과를 (리그, 정시)별 압축 덩어리로 저장한다."""
    grouped: dict[tuple[str, int], list[list[Any]]] = {}
    for league, hour_ts, quote, item_id, price, volume in rows:
        grouped.setdefault((league, hour_ts), []).append([quote, item_id, float(f"{price:.7g}"), volume])
    conn.executemany(
        "INSERT OR REPLACE INTO quote_blobs (league, hour_ts, data) VALUES (?, ?, ?)",
        [(lg, ts, zlib.compress(json.dumps(v, separators=(",", ":")).encode(), 9)) for (lg, ts), v in grouped.items()],
    )


def _sig(v: float) -> float:
    """유효숫자 5자리. 디바인 단가는 0.003처럼 작아서 소수 2자리 반올림은 값을 없앤다."""
    return float(f"{v:.5g}")


def direct_fields(conn: sqlite3.Connection, league: str, latest_ts: int) -> dict[str, dict[str, Any]]:
    """품목별 `{화폐}_direct*` 필드. 기준에 못 미치는 화폐는 넣지 않는다."""
    grouped: dict[tuple[str, str], list[tuple[int, float, int]]] = {}
    for ts, blob in conn.execute(
        "SELECT hour_ts, data FROM quote_blobs WHERE league = ? AND hour_ts > ? AND hour_ts <= ? ORDER BY hour_ts",
        (league, latest_ts - 7 * 86400, latest_ts),
    ):
        for quote, item_id, price, vol in json.loads(zlib.decompress(blob)):
            grouped.setdefault((str(item_id), str(quote)), []).append((int(ts), float(price), int(vol)))
    out: dict[str, dict[str, Any]] = {}
    for (item_id, quote), seq in grouped.items():
        day_volume = sum(v for ts, _p, v in seq if ts > latest_ts - 24 * 3600)
        solid = [(ts, p, v) for ts, p, v in seq if v >= DIRECT_MIN_HOUR_VOLUME]
        if day_volume < DIRECT_MIN_DAY_VOLUME or not solid or latest_ts - solid[-1][0] > DIRECT_MAX_AGE_S:
            continue
        last_ts, last, _vol = solid[-1]
        before = [p for ts, p, _v in solid if last_ts - 6 * 3600 <= ts < last_ts]
        avg = sum(before) / len(before) if before else None
        fields = out.setdefault(item_id, {})
        key = f"{quote}_direct"
        fields[key] = _sig(last)
        fields[f"{key}_change_6h_pct"] = round((last - avg) / avg * 100.0, 2) if avg else None
        fields[f"{key}_sparkline_24h"] = [_sig(p) for ts, p, _v in solid if ts > latest_ts - 24 * 3600][-24:]
        if quote == "exalted":  # 7일 선은 엑잘만 (화면이 쓰는 것만 싣는다)
            buckets: dict[int, list[float]] = {}
            for ts, p, _v in solid:
                buckets.setdefault(ts // 21600, []).append(p)
            fields[f"{key}_sparkline_7d"] = [_sig(sum(b) / len(b)) for _k, b in sorted(buckets.items())][-28:]
    return out


def _sanitize_series(vals: list[float], *, ref_vals: list[float] | None = None) -> list[float]:
    """기준(기본은 vals 자체, 지정 시 ref_vals) 중앙값 대비 8배 이상 튄 이상치 포인트를 인접 정상값으로 완화한다."""
    basis = vals if ref_vals is None else ref_vals
    if len(basis) < 3:
        return list(vals)
    s = sorted(basis)
    med = s[len(s) // 2]
    if med <= 0:
        return list(vals)
    out: list[float] = []
    for v in vals:
        if v > med * 8.0 or v < med / 8.0:
            out.append(out[-1] if out else med)
        else:
            out.append(v)
    return out


def _compute_extended_metrics(
    *,
    current_val: float,
    avg_6h: float | None,
    chg_6h: float | None,
    spark_24h: list[float],
    vol_1h: int,
    vol_6h: int,
    count_6h: int,
    vol_24h: int,
    count_24h: int,
    stale_hours: int = 0,
) -> dict[str, Any]:
    """24h 평균/중앙값, 6h/24h 거래량 비율, 주의 등급(caution_tier), 기준 기간, 실수요 급등 점수를 계산한다."""
    avg_24h: float | None = None
    median_24h: float | None = None
    if spark_24h:
        avg_24h = round(sum(spark_24h) / len(spark_24h), 2)
        median_24h = round(float(statistics.median(spark_24h)), 2)

    chg_24h: float | None = None
    if stale_hours <= 6 and avg_24h is not None and avg_24h > 0:
        raw_chg_24h = ((current_val - avg_24h) / avg_24h) * 100.0
        if not (raw_chg_24h > 300.0 or (raw_chg_24h > 150.0 and vol_1h < 10)):
            chg_24h = round(raw_chg_24h, 2)

    avg_1h_vol_24h = round(float(vol_24h) / float(max(1, count_24h)), 1)
    avg_1h_vol_6h = float(vol_6h) / float(max(1, count_6h))
    vol_ratio_6h_vs_24h = round(avg_1h_vol_6h / max(1.0, avg_1h_vol_24h), 2)

    ratio_to_med = (current_val / median_24h) if (median_24h is not None and median_24h > 0) else None
    avg6_to_med = (float(avg_6h) / median_24h) if (avg_6h is not None and median_24h is not None and median_24h > 0) else None

    big_jump = (chg_6h is not None and abs(chg_6h) >= 40.0) or (
        ratio_to_med is not None and (ratio_to_med >= 1.5 or ratio_to_med <= 0.5)
    )
    thin_vol = (vol_1h <= 30) or (avg_1h_vol_24h > 0 and vol_1h < avg_1h_vol_24h * 0.5)
    avg6_diverged = avg6_to_med is not None and (avg6_to_med >= 1.4 or avg6_to_med <= 0.6)

    if (big_jump and thin_vol) or avg6_diverged:
        caution_tier = "manipulation_suspect"
    elif chg_6h is not None and abs(chg_6h) >= 30.0:
        caution_tier = "volatile"
    elif (
        1 <= vol_1h <= 300
        and (chg_6h is None or abs(chg_6h) < 25.0)
        and (ratio_to_med is None or 0.85 <= ratio_to_med <= 1.20)
    ):
        caution_tier = "low_volume_stable"
    else:
        caution_tier = "none"

    baseline_period = (
        "24h"
        if caution_tier == "manipulation_suspect"
        or (avg6_to_med is not None and (avg6_to_med >= 1.4 or avg6_to_med <= 0.7))
        else "6h"
    )

    chg_for_score = chg_6h if chg_6h is not None else chg_24h
    if (
        stale_hours > 6
        or caution_tier == "manipulation_suspect"
        or vol_6h < 300
        or vol_ratio_6h_vs_24h < 1.0
        or chg_for_score is None
        or chg_for_score <= 15.0
        or chg_for_score > 300.0
        or current_val < 5.0
    ):
        meaningful_surge_score = 0.0
    else:
        meaningful_surge_score = round(
            chg_for_score * math.log10(max(10, vol_6h)) * min(2.5, max(1.0, vol_ratio_6h_vs_24h)),
            2,
        )

    return {
        "avg_24h_chaos": avg_24h,
        "median_24h_chaos": median_24h,
        "change_24h_pct": chg_24h,
        "volume_6h": int(vol_6h),
        "avg_1h_vol_24h": avg_1h_vol_24h,
        "vol_ratio_6h_vs_24h": vol_ratio_6h_vs_24h,
        "baseline_period": baseline_period,
        "caution_tier": caution_tier,
        "meaningful_surge_score": meaningful_surge_score,
    }


def build_summary(conn: sqlite3.Connection, league: str) -> dict[str, Any]:
    """SQLite SQL 집계로 top_spikes와 아이템별 24h/7d 스파크라인 요약 JSON을 생성한다."""
    latest_row = conn.execute(
        "SELECT MAX(hour_ts) FROM snapshots WHERE league = ?",
        (league,),
    ).fetchone()
    latest_ts = int(latest_row[0]) if latest_row and latest_row[0] is not None else None
    if latest_ts is None:
        return {
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_hour_ts": None,
            "league": league,
            "divine_to_chaos": None,
            "top_spikes": [],
            "top_meaningful_spikes": [],
            "items": {},
        }

    div_row = conn.execute(
        "SELECT chaos FROM snapshots WHERE league = ? AND hour_ts = ? AND item_id = 'divine-orb'",
        (league, latest_ts),
    ).fetchone()
    div_chaos = round(float(div_row[0]), 2) if div_row and div_row[0] else None

    # 최근 24시간(1시간 단위 평균, 최대 24점) & 7일(6시간 단위 평균, 최대 28점) 스파크라인
    rows_24h = conn.execute(
        """
        SELECT item_id, hour_ts, AVG(chaos) AS avg_c
        FROM snapshots
        WHERE league = ? AND hour_ts > ? AND hour_ts <= ?
        GROUP BY item_id, hour_ts
        ORDER BY item_id ASC, hour_ts ASC
        """,
        (league, latest_ts - 24 * 3600, latest_ts),
    ).fetchall()
    spark_24h_map: dict[str, list[float]] = {}
    for item_id, _ts, avg_c in rows_24h:
        spark_24h_map.setdefault(item_id, []).append(round(float(avg_c), 2))
    for k, arr in spark_24h_map.items():
        spark_24h_map[k] = _sanitize_series(arr[-24:])

    rows_7d = conn.execute(
        """
        SELECT item_id, CAST(hour_ts / 21600 AS INTEGER) AS bucket, AVG(chaos) AS avg_c
        FROM snapshots
        WHERE league = ? AND hour_ts > ? AND hour_ts <= ?
        GROUP BY item_id, bucket
        ORDER BY item_id ASC, bucket ASC
        """,
        (league, latest_ts - 7 * 86400, latest_ts),
    ).fetchall()
    spark_7d_map: dict[str, list[float]] = {}
    for item_id, _bucket, avg_c in rows_7d:
        spark_7d_map.setdefault(item_id, []).append(round(float(avg_c), 2))
    for k, arr in spark_7d_map.items():
        if len(arr) > 28:
            spark_7d_map[k] = arr[-28:]

    # 아이템별 최신가 + 6h/24h 누적 거래량 + 직전 6h 평균 대비 변동률
    item_rows = conn.execute(
        """
        WITH latest AS (
            SELECT item_id, en_name, ko_name, chaos, divine, volume
            FROM snapshots
            WHERE league = ? AND hour_ts = ?
        ),
        vol24 AS (
            SELECT item_id, SUM(volume) AS vol_24h, COUNT(*) AS cnt_24h
            FROM snapshots
            WHERE league = ? AND hour_ts > ? AND hour_ts <= ?
            GROUP BY item_id
        ),
        vol6 AS (
            SELECT item_id, SUM(volume) AS vol_6h, COUNT(*) AS cnt_6h
            FROM snapshots
            WHERE league = ? AND hour_ts > ? AND hour_ts <= ?
            GROUP BY item_id
        ),
        prev6h AS (
            SELECT item_id, AVG(chaos) AS avg_6h
            FROM snapshots
            WHERE league = ? AND hour_ts >= ? AND hour_ts < ?
            GROUP BY item_id
        )
        SELECT l.item_id, l.en_name, l.ko_name, l.chaos, l.divine, l.volume,
               COALESCE(v.vol_24h, l.volume), COALESCE(v.cnt_24h, 1),
               COALESCE(v6.vol_6h, l.volume), COALESCE(v6.cnt_6h, 1),
               p.avg_6h
        FROM latest l
        LEFT JOIN vol24 v ON v.item_id = l.item_id
        LEFT JOIN vol6 v6 ON v6.item_id = l.item_id
        LEFT JOIN prev6h p ON p.item_id = l.item_id
        ORDER BY l.item_id ASC
        """,
        (
            league, latest_ts,
            league, latest_ts - 24 * 3600, latest_ts,
            league, latest_ts - 6 * 3600, latest_ts,
            league, latest_ts - 6 * 3600, latest_ts,
        ),
    ).fetchall()

    items: dict[str, dict[str, Any]] = {}
    meaningful_cands: list[tuple[float, str, dict[str, Any]]] = []
    for item_id, en_name, ko_name, chaos_val, div_val, _vol, vol_24h, cnt_24h, vol_6h, cnt_6h, avg_6h in item_rows:
        chaos_r = round(float(chaos_val), 2)
        if div_val is not None:
            div_r = round(float(div_val), 2)
        elif div_chaos and div_chaos > 0:
            div_r = round(chaos_r / div_chaos, 2)
        else:
            div_r = None
        vol_1h = int(_vol or 0)
        chg_6h = None
        if avg_6h and float(avg_6h) > 0:
            raw_chg = ((float(chaos_val) - float(avg_6h)) / float(avg_6h)) * 100.0
            # 단일 시간대 RMT/오입력 오염(저유동성 급등 또는 300% 초과 폭등)은 변동률에서 제외
            if not (raw_chg > 300.0 or (raw_chg > 150.0 and vol_1h < 10)):
                chg_6h = round(raw_chg, 2)
        spark_24h = spark_24h_map.get(item_id, [])
        ext = _compute_extended_metrics(
            current_val=float(chaos_val),
            avg_6h=float(avg_6h) if avg_6h is not None else None,
            chg_6h=chg_6h,
            spark_24h=spark_24h,
            vol_1h=vol_1h,
            vol_6h=int(vol_6h or 0),
            count_6h=int(cnt_6h or 1),
            vol_24h=int(vol_24h or 0),
            count_24h=int(cnt_24h or 1),
        )
        items[item_id] = {
            "en_name": en_name,
            "name": ko_name or en_name,
            "chaos": chaos_r,
            "divine": div_r,
            "volume_1h": vol_1h,
            "volume_24h": int(vol_24h or 0),
            "change_6h_pct": chg_6h,
            "avg_6h_chaos": round(float(avg_6h), 2) if avg_6h is not None else None,
            "sparkline_24h": spark_24h,
            "sparkline_7d": spark_7d_map.get(item_id, []),
            **ext,
        }
        if ext["meaningful_surge_score"] > 0:
            meaningful_cands.append((ext["meaningful_surge_score"], item_id, items[item_id]))

    # 급등 Top 10: 현재가 >= 10c, 직전 6h 평균 >= 5c, 마지막 1h 거래량 >= 10, 직전 6h 시간당 평균 >= 50, +15% ~ +300%
    spike_rows = conn.execute(
        """
        WITH latest AS (
            SELECT item_id, en_name, ko_name, chaos
            FROM snapshots
            WHERE league = ? AND hour_ts = ? AND chaos >= 10.0 AND volume >= 10
        ),
        prev6h AS (
            SELECT item_id,
                   AVG(chaos) AS avg_6h_chaos,
                   SUM(volume) AS volume_6h,
                   AVG(volume) AS avg_hourly_vol
            FROM snapshots
            WHERE league = ? AND hour_ts >= ? AND hour_ts < ?
            GROUP BY item_id
            HAVING avg_6h_chaos >= 5.0 AND avg_hourly_vol >= 50.0 AND volume_6h >= 50
        )
        SELECT l.item_id,
               l.en_name,
               l.ko_name,
               l.chaos AS current_chaos,
               p.avg_6h_chaos,
               ((l.chaos - p.avg_6h_chaos) / p.avg_6h_chaos) * 100.0 AS change_pct,
               p.volume_6h
        FROM latest l
        JOIN prev6h p ON p.item_id = l.item_id
        WHERE ((l.chaos - p.avg_6h_chaos) / p.avg_6h_chaos) * 100.0 BETWEEN 15.0 AND 300.0
        ORDER BY change_pct DESC
        LIMIT 10
        """,
        (league, latest_ts, league, latest_ts - 6 * 3600, latest_ts),
    ).fetchall()

    top_spikes: list[dict[str, Any]] = []
    for item_id, en_name, ko_name, cur_c, avg_6h, chg_pct, vol_6h in spike_rows:
        top_spikes.append(
            {
                "id": item_id,
                "name": ko_name or en_name,
                "en_name": en_name,
                "current_chaos": round(float(cur_c), 2),
                "avg_6h_chaos": round(float(avg_6h), 2),
                "change_pct": round(float(chg_pct), 2),
                "volume_6h": int(vol_6h or 0),
                "sparkline_24h": spark_24h_map.get(item_id, []),
            }
        )

    meaningful_cands.sort(key=lambda x: x[0], reverse=True)
    top_meaningful_spikes: list[dict[str, Any]] = []
    for score, item_id, it in meaningful_cands[:15]:
        top_meaningful_spikes.append(
            {
                "id": item_id,
                "name": it["name"],
                "en_name": it["en_name"],
                "current_chaos": it["chaos"],
                "avg_6h_chaos": it["avg_6h_chaos"] if it["avg_6h_chaos"] is not None else it["chaos"],
                "avg_24h_chaos": it["avg_24h_chaos"],
                "median_24h_chaos": it["median_24h_chaos"],
                "change_pct": it["change_6h_pct"] if it["change_6h_pct"] is not None else (it["change_24h_pct"] or 0.0),
                "change_6h_pct": it["change_6h_pct"],
                "change_24h_pct": it["change_24h_pct"],
                "volume_1h": it["volume_1h"],
                "volume_6h": it["volume_6h"],
                "volume_24h": it["volume_24h"],
                "vol_ratio_6h_vs_24h": it["vol_ratio_6h_vs_24h"],
                "baseline_period": it["baseline_period"],
                "caution_tier": it["caution_tier"],
                "meaningful_surge_score": score,
                "sparkline_24h": it["sparkline_24h"],
                "sparkline_7d": it["sparkline_7d"],
            }
        )

    return {
        "updated_at": datetime.fromtimestamp(latest_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_hour_ts": latest_ts,
        "league": league,
        "divine_to_chaos": div_chaos,
        "top_spikes": top_spikes,
        "top_meaningful_spikes": top_meaningful_spikes,
        "items": items,
    }


def build_summary_poe2(conn: sqlite3.Connection, league: str) -> dict[str, Any]:
    """PoE2 교환소 요약 JSON — 기준 화폐 엑잘티드(ex) 단가로 계산한다.

    `chaos` 필드는 PoE1 요약과 같은 자리를 차지하지만 값은 엑잘티드 단가이고,
    `exalted`에 같은 값을, `divine`에 디바인 환산가를 함께 넣는다.
    """
    latest_row = conn.execute(
        "SELECT MAX(hour_ts) FROM snapshots WHERE league = ?",
        (league,),
    ).fetchone()
    latest_ts = int(latest_row[0]) if latest_row and latest_row[0] is not None else None
    if latest_ts is None:
        return {
            "game": "poe2",
            "currency_unit": "ex",
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_hour_ts": None,
            "league": league,
            "divine_to_exalted": None,
            "divine_to_chaos": None,
            "top_spikes": [],
            "top_meaningful_spikes": [],
            "items": {},
        }

    # 최근 7일 시간별 스냅샷을 한 번에 읽어 품목별로 튄 값 정리(기준 중앙값 = 최근 24시간)를 먼저 적용한다.
    # 대표가·디바인 환산·6h 평균·24h/7d 스파크라인·변동률·급변 목록을 모두 같은 정리된 시계열에서 계산해
    # 그래프와 대표가·6h 평균이 서로 어긋나지 않게 한다.
    rows_7d_hourly = conn.execute(
        """
        SELECT item_id, hour_ts, en_name, ko_name, chaos, volume
        FROM snapshots
        WHERE league = ? AND hour_ts > ? AND hour_ts <= ?
        ORDER BY item_id ASC, hour_ts ASC
        """,
        (league, latest_ts - 7 * 86400, latest_ts),
    ).fetchall()

    grouped: dict[str, list[tuple[int, str, str, float, int]]] = {}
    for item_id, hour_ts, en_name, ko_name, chaos_val, volume in rows_7d_hourly:
        grouped.setdefault(str(item_id), []).append(
            (int(hour_ts), str(en_name), str(ko_name or ""), float(chaos_val), int(volume or 0))
        )

    cutoff_24h = latest_ts - 24 * 3600
    cutoff_6h = latest_ts - 6 * 3600
    cleaned_by_id: dict[str, dict[str, Any]] = {}
    for item_id, seq in grouped.items():
        raw_7d = [row[3] for row in seq]
        raw_24h = [row[3] for row in seq if row[0] > cutoff_24h]
        clean_7d = _sanitize_series(raw_7d, ref_vals=raw_24h[-24:])

        spark_24h: list[float] = []
        bucket_sum: dict[int, float] = {}
        bucket_cnt: dict[int, int] = {}
        vol_24h = 0
        cnt_24h = 0
        vol_6h_recent = 0
        cnt_6h_recent = 0
        prev6h_vals: list[float] = []
        prev6h_vols: list[int] = []
        for (ts, _en, _ko, _raw_c, vol), clean_c in zip(seq, clean_7d):
            if ts > cutoff_24h:
                spark_24h.append(round(clean_c, 2))
                vol_24h += vol
                cnt_24h += 1
            if ts > cutoff_6h:
                vol_6h_recent += vol
                cnt_6h_recent += 1
            if cutoff_6h <= ts < latest_ts:
                prev6h_vals.append(clean_c)
                prev6h_vols.append(vol)
            bkt = ts // 21600
            bucket_sum[bkt] = bucket_sum.get(bkt, 0.0) + clean_c
            bucket_cnt[bkt] = bucket_cnt.get(bkt, 0) + 1

        spark_7d = [round(bucket_sum[b] / bucket_cnt[b], 2) for b in sorted(bucket_sum)][-28:]
        last_ts, en_name, ko_name, _raw_last, last_vol = seq[-1]
        clean_last = clean_7d[-1]
        avg_6h = (sum(prev6h_vals) / len(prev6h_vals)) if prev6h_vals else None
        vol_6h = sum(prev6h_vols)
        avg_hourly_vol_6h = (vol_6h / len(prev6h_vols)) if prev6h_vols else 0.0

        cleaned_by_id[item_id] = {
            "en_name": en_name,
            "ko_name": ko_name,
            "clean_last": clean_last,
            "last_trade_ts": last_ts,
            "vol_1h": last_vol if last_ts == latest_ts else 0,
            "vol_24h": vol_24h,
            "cnt_24h": max(1, cnt_24h),
            "vol_6h_recent": vol_6h_recent,
            "cnt_6h_recent": max(1, cnt_6h_recent),
            "avg_6h": avg_6h,
            "vol_6h": vol_6h,
            "avg_hourly_vol_6h": avg_hourly_vol_6h,
            "spark_24h": spark_24h[-24:],
            "spark_7d": spark_7d,
        }

    div_entry = cleaned_by_id.get("divine-orb")
    div_exalted = round(float(div_entry["clean_last"]), 2) if div_entry and div_entry["clean_last"] > 0 else None

    items: dict[str, dict[str, Any]] = {}
    spike_cands: list[tuple[float, str, dict[str, Any]]] = []
    meaningful_cands: list[tuple[float, str, dict[str, Any]]] = []
    for item_id, entry in cleaned_by_id.items():
        clean_last = float(entry["clean_last"])
        ex_r = round(clean_last, 2)
        div_r = round(ex_r / div_exalted, 4) if div_exalted and div_exalted > 0 else None
        last_trade_ts = int(entry["last_trade_ts"])
        stale_hours = max(0, int((latest_ts - last_trade_ts) // 3600))
        avg_6h = entry["avg_6h"]
        vol_1h = int(entry["vol_1h"])
        chg_6h = None
        # 마지막 거래가 6시간보다 오래 전이면 그 전 가격으로 변동률을 만들지 않는다.
        if stale_hours <= 6 and avg_6h and float(avg_6h) > 0:
            raw_chg = ((clean_last - float(avg_6h)) / float(avg_6h)) * 100.0
            # 단일 시간대 RMT/오입력 오염(저유동성 급등 또는 300% 초과 폭등)은 변동률에서 제외
            if not (raw_chg > 300.0 or (raw_chg > 150.0 and vol_1h < 10)):
                chg_6h = round(raw_chg, 2)
        ext = _compute_extended_metrics(
            current_val=clean_last,
            avg_6h=float(avg_6h) if avg_6h is not None else None,
            chg_6h=chg_6h,
            spark_24h=entry["spark_24h"],
            vol_1h=vol_1h,
            vol_6h=int(entry["vol_6h_recent"]),
            count_6h=int(entry["cnt_6h_recent"]),
            vol_24h=int(entry["vol_24h"]),
            count_24h=int(entry["cnt_24h"]),
            stale_hours=stale_hours,
        )
        items[item_id] = {
            "en_name": entry["en_name"],
            "name": entry["ko_name"] or entry["en_name"],
            "chaos": ex_r,
            "exalted": ex_r,
            "divine": div_r,
            "volume_1h": vol_1h,
            "volume_24h": int(entry["vol_24h"]),
            "change_6h_pct": chg_6h,
            "avg_6h_chaos": round(float(avg_6h), 2) if avg_6h is not None else None,
            "sparkline_24h": entry["spark_24h"],
            "sparkline_7d": entry["spark_7d"],
            "last_trade_ts": last_trade_ts,
            "stale_hours": stale_hours,
            **ext,
        }
        if ext["meaningful_surge_score"] > 0:
            meaningful_cands.append((ext["meaningful_surge_score"], item_id, items[item_id]))

        if (
            last_trade_ts == latest_ts
            and clean_last >= 10.0
            and vol_1h >= 10
            and avg_6h is not None
            and avg_6h >= 5.0
            and entry["avg_hourly_vol_6h"] >= 50.0
            and entry["vol_6h"] >= 50
        ):
            chg_pct = ((clean_last - float(avg_6h)) / float(avg_6h)) * 100.0
            if 15.0 <= chg_pct <= 300.0:
                spike_cands.append((chg_pct, item_id, entry))

    spike_cands.sort(key=lambda x: x[0], reverse=True)
    top_spikes: list[dict[str, Any]] = []
    for chg_pct, item_id, entry in spike_cands[:10]:
        cur_r = round(float(entry["clean_last"]), 2)
        it = items[item_id]
        top_spikes.append(
            {
                "id": item_id,
                "name": it["name"],
                "en_name": it["en_name"],
                "current_chaos": cur_r,
                "current_exalted": cur_r,
                "chaos": cur_r,
                "exalted": cur_r,
                "divine": it.get("divine"),
                "volume_1h": it["volume_1h"],
                "volume_24h": it["volume_24h"],
                "change_pct": round(float(chg_pct), 2),
                "change_6h_pct": round(float(chg_pct), 2),
                "avg_6h_chaos": it["avg_6h_chaos"],
                "volume_6h": int(entry["vol_6h"]),
                "sparkline_24h": it["sparkline_24h"],
                "sparkline_7d": it["sparkline_7d"],
            }
        )

    meaningful_cands.sort(key=lambda x: x[0], reverse=True)
    top_meaningful_spikes: list[dict[str, Any]] = []
    for score, item_id, it in meaningful_cands[:15]:
        cur_r = it["chaos"]
        chg_p = it["change_6h_pct"] if it["change_6h_pct"] is not None else (it["change_24h_pct"] or 0.0)
        top_meaningful_spikes.append(
            {
                "id": item_id,
                "name": it["name"],
                "en_name": it["en_name"],
                "current_chaos": cur_r,
                "current_exalted": cur_r,
                "chaos": cur_r,
                "exalted": cur_r,
                "divine": it.get("divine"),
                "volume_1h": it["volume_1h"],
                "volume_6h": it["volume_6h"],
                "volume_24h": it["volume_24h"],
                "change_pct": chg_p,
                "change_6h_pct": it["change_6h_pct"],
                "change_24h_pct": it["change_24h_pct"],
                "avg_6h_chaos": it["avg_6h_chaos"] if it["avg_6h_chaos"] is not None else cur_r,
                "avg_24h_chaos": it["avg_24h_chaos"],
                "median_24h_chaos": it["median_24h_chaos"],
                "vol_ratio_6h_vs_24h": it["vol_ratio_6h_vs_24h"],
                "baseline_period": it["baseline_period"],
                "caution_tier": it["caution_tier"],
                "meaningful_surge_score": score,
                "sparkline_24h": it["sparkline_24h"],
                "sparkline_7d": it["sparkline_7d"],
            }
        )

    for item_id, fields in direct_fields(conn, league, latest_ts).items():
        if item_id in items:
            items[item_id].update(fields)

    return {
        "game": "poe2",
        "currency_unit": "ex",
        "updated_at": datetime.fromtimestamp(latest_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_hour_ts": latest_ts,
        "league": league,
        "divine_to_exalted": div_exalted,
        "divine_to_chaos": div_exalted,
        # 이 파일이 화폐별 직거래값을 싣는다는 표시. 표시가 있는데 품목에 값이 없으면 "거래 없음"이다.
        "direct_quotes": sorted(DIRECT_QUOTES),
        "top_spikes": top_spikes,
        "top_meaningful_spikes": top_meaningful_spikes,
        "items": items,
    }


# PoE2 요약이 이 개수보다 적으면 비정상(CDN 일부 실패·리그 오선택 등)으로 보고 저장하지 않는다.
# 정상 시즌 실측은 수백 개 단위이며, 클라이언트(Poe2SummaryCache)도 같은 기준으로 한 번 더 거른다.
POE2_MIN_SUMMARY_ITEMS = 20


def write_summary_atomic(out_path: Path, summary: dict[str, Any]) -> None:
    """요약 JSON을 임시 파일에 쓴 뒤 교체한다. 쓰는 도중 실패해도 이전 파일이 깨지지 않는다."""
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(out_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="파우스투스 화폐거래 시계열 수집 및 요약 JSON 생성")
    parser.add_argument("--game", choices=("poe1", "poe2"), default="poe1", help="수집할 게임 (기본 poe1)")
    parser.add_argument("--db", default="", help="SQLite DB 경로 (비우면 게임별 기본값)")
    parser.add_argument("--out", default="", help="출력 요약 JSON 경로 (비우면 게임별 기본값)")
    parser.add_argument("--league", default="", help="우선 선택할 리그 이름 (비우면 활성 시즌 리그)")
    parser.add_argument(
        "--variant",
        choices=("primary", "hardcore"),
        default="primary",
        help="요약 종류: primary(기본 주 리그) 또는 hardcore(대응 하드코어 리그만 별도 집계)",
    )
    parser.add_argument(
        "--skip-collect",
        action="store_true",
        help="이름표 로드·스냅샷 수집·오래된 행 정리를 건너뛰고 DB만 읽어 요약을 만든다",
    )
    parser.add_argument("--backfill-hours", type=int, default=168, help="최대 역수집 시간(기본 168h)")
    parser.add_argument("--max-fetch", type=int, default=48, help="한 번 실행 시 최대 API fetch 시간 수")
    parser.add_argument("--retention-days", type=int, default=14, help="DB 보관 일수(기본 14일)")
    parser.add_argument(
        "--min-items",
        type=int,
        default=None,
        help=(
            f"요약 품목이 이보다 적으면 저장하지 않고 실패 종료 "
            f"(PoE2 기본 {POE2_MIN_SUMMARY_ITEMS}, PoE1 하드코어 기본 1, PoE1 기본 검사 안 함)"
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = GAME_CONFIG[args.game]
    db_path = Path(args.db or cfg["default_db"])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if args.out:
        out_path = Path(args.out)
    else:
        default_out = cfg["default_out"]
        if args.variant == "hardcore":
            default_out = (default_out[:-5] + "_hc.json") if default_out.endswith(".json") else (default_out + "_hc.json")
        out_path = Path(default_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": build_user_agent()}
    if not args.skip_collect:
        base_names = load_base_names(headers, game=args.game)
        ko_names = load_ko_names(headers, game=args.game)
        log.info("이름표 로드(%s): 영문 %d개, 한글 %d개", args.game, len(base_names), len(ko_names))

    conn = sqlite3.connect(str(db_path))
    try:
        init_db(conn)
        saved = 0
        deleted = 0
        if not args.skip_collect:
            saved = collect_snapshots(
                conn,
                headers,
                base_names,
                ko_names,
                backfill_hours=args.backfill_hours,
                max_fetch=args.max_fetch,
                game=args.game,
            )
            deleted = prune_old_data(conn, retention_days=args.retention_days)
        primary = pick_league(conn, args.league or None, game=args.game)
        if args.variant == "hardcore":
            league = pick_hardcore_league(conn, primary, game=args.game)
            if not league:
                log.error(
                    "대상 하드코어 리그 없음(%s): 주 리그 '%s'에 대응하는 하드코어 리그 자료가 DB에 없습니다 — "
                    "소프트코어로 대체하지 않고 %s를 그대로 둡니다.",
                    args.game, primary, out_path,
                )
                return 2
        else:
            league = primary
        summary = build_summary_poe2(conn, league) if args.game == "poe2" else build_summary(conn, league)
        log.info(
            "요약 완료(%s, variant=%s): 신규 %d시간, 정리 %d행, 주 리그=%s, 선택 리그=%s, 급등=%d개, 품목=%d개",
            args.game, args.variant, saved, deleted, primary, league, len(summary["top_spikes"]), len(summary["items"]),
        )
    finally:
        conn.close()

    if args.min_items is not None:
        min_items = args.min_items
    elif args.game == "poe2":
        min_items = POE2_MIN_SUMMARY_ITEMS
    elif args.variant == "hardcore":
        min_items = 1
    else:
        min_items = 0
    if len(summary["items"]) < min_items:
        # 비정상 요약으로 직전 정상 파일을 덮어쓰지 않는다 (워크플로가 직전 파일을 복원해 두므로 그대로 유지된다).
        log.error(
            "요약 품목 %d개 < 최소 %d개 — %s를 저장하지 않고 종료합니다 (직전 정상 파일 유지).",
            len(summary["items"]), min_items, out_path,
        )
        return 2

    write_summary_atomic(out_path, summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
