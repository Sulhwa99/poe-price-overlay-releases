"""PoE1/PoE2 거래소 정적 데이터 미러 파일(static.json / static_poe2.json) 생성 스크립트 (공개 저장소용 독립 실행판).

외부 의존성 없이 Python 표준 라이브러리만 사용해 `static-data` 브랜치 `dist/` 에 올릴
정적 데이터 스냅샷을 만든다.
원본: Sulhwa99/poe-price-overlay (scripts/build_static_mirror.py)
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

PROJECT_URL = "https://github.com/Sulhwa99/poe-price-overlay-releases"
DEFAULT_UA = f"PoEPriceOverlay-StaticMirror/1.0 (+{PROJECT_URL}; contact: static-mirror)"

SPECS: dict[str, dict[str, Any]] = {
    "poe1": {
        "ko_host": "https://poe.kakaogames.com",
        "en_host": "https://www.pathofexile.com",
        "api_prefix": "trade",
        "realm": "pc",
        "file_name": "static.json",
        "cache_version": None,
    },
    "poe2": {
        "ko_host": "https://poe.kakaogames.com",
        "en_host": "https://www.pathofexile.com",
        "api_prefix": "trade2",
        "realm": "poe2",
        "file_name": "static_poe2.json",
        "cache_version": 2,  # PoE2 1.0 (Conquerors of Wraeclast)
    },
}


def _fetch_json(url: str, ua: str, timeout: float = 30.0) -> Any:
    req = Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        if getattr(resp, "status", 200) != 200:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return json.loads(resp.read().decode("utf-8"))


def _build_one(game_id: str, out_dir: Path, ua: str) -> Path:
    spec = SPECS[game_id]
    prefix = spec["api_prefix"]
    ko_base = f"{spec['ko_host']}/api/{prefix}/data"
    en_base = f"{spec['en_host']}/api/{prefix}/data"

    leagues = _fetch_json(f"{ko_base}/leagues", ua)["result"]
    ko_stats = _fetch_json(f"{ko_base}/stats", ua)["result"]
    ko_items = _fetch_json(f"{ko_base}/items", ua)["result"]
    ko_static = _fetch_json(f"{ko_base}/static", ua)["result"]
    en_items = _fetch_json(f"{en_base}/items", ua)["result"]
    en_static = _fetch_json(f"{en_base}/static", ua)["result"]
    try:
        en_stats = _fetch_json(f"{en_base}/stats", ua)["result"]
    except Exception as exc:  # noqa: BLE001
        print(f"[{game_id}] WARN: en/stats 실패 ({type(exc).__name__}: {exc}) — 빈 목록으로 진행")
        en_stats = []

    for name, value in (("leagues", leagues), ("stats", ko_stats), ("items", ko_items), ("static", ko_static)):
        if not isinstance(value, list) or not value:
            raise ValueError(f"[{game_id}] 필수 항목 '{name}'이 비어 있습니다.")

    active_leagues = [lg for lg in leagues if isinstance(lg, dict) and lg.get("realm") == spec["realm"] and lg.get("id")]
    league_id = str(active_leagues[0]["id"]) if active_leagues else ""
    cache_version = spec["cache_version"]

    payload: dict[str, Any] = {
        "leagues": leagues,
        "stats": ko_stats,
        "items": ko_items,
        "static": ko_static,
        "en_items": en_items,
        "en_static": en_static,
        "en_stats": en_stats,
        "league": league_id,
        "saved_at": time.time(),
        **({"cache_version": cache_version} if cache_version is not None else {}),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / spec["file_name"]
    tmp_path = out_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp_path.replace(out_path)
    print(
        f"[{game_id}] OK: {out_path} ({out_path.stat().st_size:,} bytes, "
        f"leagues={len(leagues)}, stats={len(ko_stats)}, items={len(ko_items)}, static={len(ko_static)})"
    )
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--game", choices=("poe1", "poe2", "all"), default="all")
    parser.add_argument("--out-dir", default="dist")
    parser.add_argument("--strict", action="store_true", help="실패 시 0이 아닌 종료 코드 반환")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    targets = ("poe1", "poe2") if args.game == "all" else (args.game,)
    failures = 0
    for game_id in targets:
        try:
            _build_one(game_id, out_dir, DEFAULT_UA)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[{game_id}] WARN: 정적 데이터 미러 생성 실패 ({type(exc).__name__}: {exc})")
    if failures and args.strict:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
