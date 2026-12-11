# 원본: Sulhwa99/poe-price-overlay(비공개) scripts/fetch_and_build.py — 이 사본을 직접 고치지 말 것.
# 원본을 고치면 같은 변경을 여기로 복사한다 (절차: 원본 저장소 docs/시세-수집-운영.md 5절).
"""파우스투스 화폐 거래소 시계열 수집 · SQLite 적재 · 요약 JSON 빌드 스크립트.

GitHub Actions(30분~1시간 주기) 또는 로컬에서 Python 3.11 표준 라이브러리만으로 실행된다.
- `--game poe1`(기본): 공식 Currency Exchange API(/api/currency-exchange/{hour})에서 최근 스냅샷 수집
- `--game poe2`: PoE2 교환소 API(/api/currency-exchange/poe2/{hour})에서 수집, 기준 화폐는 엑잘티드(ex)
- SQLite에 저장하고 14일이 지난 행은 자동 DELETE + VACUUM
- 직전 6시간 이동평균 대비 급등 Top 10(top_spikes) 및 아이템별 24h/7d 스파크라인 계산
- dist/market_summary.json(PoE1) / dist/market_summary_poe2.json(PoE2) 생성
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_league_ts ON snapshots (league, hour_ts)")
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
    deleted = (cur1.rowcount or 0) + (cur2.rowcount or 0)
    conn.commit()
    if deleted > 0:
        conn.execute("VACUUM")
    return deleted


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


def _sanitize_series(vals: list[float]) -> list[float]:
    """중앙값 대비 8배 이상 튄 단일 이상치 포인트를 인접 정상값으로 완화한다."""
    if len(vals) < 3:
        return vals
    s = sorted(vals)
    med = s[len(s) // 2]
    if med <= 0:
        return vals
    out: list[float] = []
    for v in vals:
        if v > med * 8.0 or v < med / 8.0:
            out.append(out[-1] if out else med)
        else:
            out.append(v)
    return out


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

    # 아이템별 최신가 + 24h 누적 거래량 + 직전 6h 평균 대비 변동률
    item_rows = conn.execute(
        """
        WITH latest AS (
            SELECT item_id, en_name, ko_name, chaos, divine, volume
            FROM snapshots
            WHERE league = ? AND hour_ts = ?
        ),
        vol24 AS (
            SELECT item_id, SUM(volume) AS vol_24h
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
               COALESCE(v.vol_24h, l.volume), p.avg_6h
        FROM latest l
        LEFT JOIN vol24 v ON v.item_id = l.item_id
        LEFT JOIN prev6h p ON p.item_id = l.item_id
        ORDER BY l.item_id ASC
        """,
        (
            league, latest_ts,
            league, latest_ts - 24 * 3600, latest_ts,
            league, latest_ts - 6 * 3600, latest_ts,
        ),
    ).fetchall()

    items: dict[str, dict[str, Any]] = {}
    for item_id, en_name, ko_name, chaos_val, div_val, _vol, vol_24h, avg_6h in item_rows:
        chaos_r = round(float(chaos_val), 2)
        if div_val is not None:
            div_r = round(float(div_val), 2)
        elif div_chaos and div_chaos > 0:
            div_r = round(chaos_r / div_chaos, 2)
        else:
            div_r = None
        chg_6h = None
        if avg_6h and float(avg_6h) > 0:
            raw_chg = ((float(chaos_val) - float(avg_6h)) / float(avg_6h)) * 100.0
            # 단일 시간대 RMT/오입력 오염(저유동성 급등 또는 300% 초과 폭등)은 변동률에서 제외
            if not (raw_chg > 300.0 or (raw_chg > 150.0 and int(_vol or 0) < 10)):
                chg_6h = round(raw_chg, 2)
        items[item_id] = {
            "en_name": en_name,
            "name": ko_name or en_name,
            "chaos": chaos_r,
            "divine": div_r,
            "volume_24h": int(vol_24h or 0),
            "change_6h_pct": chg_6h,
            "sparkline_24h": spark_24h_map.get(item_id, []),
            "sparkline_7d": spark_7d_map.get(item_id, []),
        }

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

    return {
        "updated_at": datetime.fromtimestamp(latest_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_hour_ts": latest_ts,
        "league": league,
        "divine_to_chaos": div_chaos,
        "top_spikes": top_spikes,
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
            "items": {},
        }

    div_row = conn.execute(
        "SELECT chaos FROM snapshots WHERE league = ? AND hour_ts = ? AND item_id = 'divine-orb'",
        (league, latest_ts),
    ).fetchone()
    if not (div_row and div_row[0]):
        # 최근 시간에 디바인 거래가 없으면 최근 7일 안의 마지막 값을 쓴다 (앱이 poe.ninja 환율로 보충하지 않게)
        div_row = conn.execute(
            "SELECT chaos FROM snapshots WHERE league = ? AND item_id = 'divine-orb' "
            "AND hour_ts > ? AND hour_ts <= ? ORDER BY hour_ts DESC LIMIT 1",
            (league, latest_ts - 7 * 86400, latest_ts),
        ).fetchone()
    div_exalted = round(float(div_row[0]), 2) if div_row and div_row[0] else None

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

    # 최근 7일 안에 스냅샷이 있는 품목을 모두 넣고, 품목마다 가장 최근 스냅샷(가격·거래량)을 쓴다.
    # 한 시간 스냅샷에만 있던 예전 방식은 그 시간에 거래가 없던 품목이 요약에서 빠져 앱이 poe.ninja로 메웠다.
    item_rows = conn.execute(
        """
        WITH windowed AS (
            SELECT item_id, MAX(hour_ts) AS last_trade_ts
            FROM snapshots
            WHERE league = ? AND hour_ts > ? AND hour_ts <= ?
            GROUP BY item_id
        ),
        latest AS (
            SELECT s.item_id, s.en_name, s.ko_name, s.chaos, s.divine, s.volume, s.hour_ts AS last_trade_ts
            FROM snapshots s
            JOIN windowed w ON w.item_id = s.item_id AND w.last_trade_ts = s.hour_ts
            WHERE s.league = ?
        ),
        vol24 AS (
            SELECT item_id, SUM(volume) AS vol_24h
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
               COALESCE(v.vol_24h, 0), p.avg_6h, l.last_trade_ts
        FROM latest l
        LEFT JOIN vol24 v ON v.item_id = l.item_id
        LEFT JOIN prev6h p ON p.item_id = l.item_id
        ORDER BY l.item_id ASC
        """,
        (
            league, latest_ts - 7 * 86400, latest_ts,
            league,
            league, latest_ts - 24 * 3600, latest_ts,
            league, latest_ts - 6 * 3600, latest_ts,
        ),
    ).fetchall()

    items: dict[str, dict[str, Any]] = {}
    for item_id, en_name, ko_name, ex_val, _div_val, vol_1h, vol_24h, avg_6h, last_trade_ts in item_rows:
        ex_r = round(float(ex_val), 2)
        div_r = round(ex_r / div_exalted, 4) if div_exalted and div_exalted > 0 else None
        last_trade_ts = int(last_trade_ts)
        stale_hours = max(0, int((latest_ts - last_trade_ts) // 3600))
        chg_6h = None
        # 마지막 거래가 6시간보다 오래 전이면 그 전 가격으로 변동률을 만들지 않는다.
        if stale_hours <= 6 and avg_6h and float(avg_6h) > 0:
            raw_chg = ((float(ex_val) - float(avg_6h)) / float(avg_6h)) * 100.0
            # 단일 시간대 RMT/오입력 오염(저유동성 급등 또는 300% 초과 폭등)은 변동률에서 제외
            if not (raw_chg > 300.0 or (raw_chg > 150.0 and int(vol_1h or 0) < 10)):
                chg_6h = round(raw_chg, 2)
        items[item_id] = {
            "en_name": en_name,
            "name": ko_name or en_name,
            "chaos": ex_r,
            "exalted": ex_r,
            "divine": div_r,
            "volume_1h": int(vol_1h or 0) if last_trade_ts == latest_ts else 0,
            "volume_24h": int(vol_24h or 0),
            "change_6h_pct": chg_6h,
            "avg_6h_chaos": round(float(avg_6h), 2) if avg_6h is not None else None,
            "sparkline_24h": spark_24h_map.get(item_id, []),
            "sparkline_7d": spark_7d_map.get(item_id, []),
            "last_trade_ts": last_trade_ts,
            "stale_hours": stale_hours,
        }

    # 급등 Top 10: 조건은 PoE1과 같고 단가만 엑잘티드(ex) 기준이다.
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
    for item_id, en_name, ko_name, cur_ex, avg_6h, chg_pct, vol_6h in spike_rows:
        cur_r = round(float(cur_ex), 2)
        it = items.get(item_id, {})
        top_spikes.append(
            {
                "id": item_id,
                "name": ko_name or en_name,
                "en_name": en_name,
                "current_chaos": cur_r,
                "current_exalted": cur_r,
                "chaos": cur_r,
                "exalted": cur_r,
                "divine": it.get("divine"),
                "volume_1h": int(it.get("volume_1h") or 0),
                "volume_24h": int(it.get("volume_24h") or 0),
                "change_pct": round(float(chg_pct), 2),
                "change_6h_pct": round(float(chg_pct), 2),
                "avg_6h_chaos": round(float(avg_6h), 2),
                "volume_6h": int(vol_6h or 0),
                "sparkline_24h": spark_24h_map.get(item_id, []),
                "sparkline_7d": spark_7d_map.get(item_id, []),
            }
        )

    return {
        "game": "poe2",
        "currency_unit": "ex",
        "updated_at": datetime.fromtimestamp(latest_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_hour_ts": latest_ts,
        "league": league,
        "divine_to_exalted": div_exalted,
        "divine_to_chaos": div_exalted,
        "top_spikes": top_spikes,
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
    parser.add_argument("--backfill-hours", type=int, default=168, help="최대 역수집 시간(기본 168h)")
    parser.add_argument("--max-fetch", type=int, default=48, help="한 번 실행 시 최대 API fetch 시간 수")
    parser.add_argument("--retention-days", type=int, default=14, help="DB 보관 일수(기본 14일)")
    parser.add_argument(
        "--min-items",
        type=int,
        default=None,
        help=f"요약 품목이 이보다 적으면 저장하지 않고 실패 종료 (PoE2 기본 {POE2_MIN_SUMMARY_ITEMS}, PoE1 기본 검사 안 함)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = GAME_CONFIG[args.game]
    db_path = Path(args.db or cfg["default_db"])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out or cfg["default_out"])
    out_path.parent.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": build_user_agent()}
    base_names = load_base_names(headers, game=args.game)
    ko_names = load_ko_names(headers, game=args.game)
    log.info("이름표 로드(%s): 영문 %d개, 한글 %d개", args.game, len(base_names), len(ko_names))

    conn = sqlite3.connect(str(db_path))
    try:
        init_db(conn)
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
        league = pick_league(conn, args.league or None, game=args.game)
        summary = build_summary_poe2(conn, league) if args.game == "poe2" else build_summary(conn, league)
        log.info(
            "수집 완료(%s): 신규 %d시간, 정리 %d행, 리그=%s, 급등=%d개, 품목=%d개",
            args.game, saved, deleted, league, len(summary["top_spikes"]), len(summary["items"]),
        )
    finally:
        conn.close()

    min_items = args.min_items if args.min_items is not None else (POE2_MIN_SUMMARY_ITEMS if args.game == "poe2" else 0)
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
