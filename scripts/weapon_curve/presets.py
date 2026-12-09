"""무기 DPS-가격 곡선 수집 프리셋 검증기 (표준 라이브러리만 쓴다).

설계서 "PoE2 무기 DPS-가격 곡선 — 수집·배포 설계"의 프리셋 스키마를 검사한다.
- 모르는 키, 잘못된 형식, 모순되는 한도를 오류로 돌려준다 (오타가 조용히 무시되지 않게 한다).
- `--stats`로 카카오(또는 GGG) `/api/trade2/data/stats` 응답 파일을 주면 옵션 id가 실제로 있는지도 확인한다.

사용:
    python scripts/weapon_curve/presets.py
    python scripts/weapon_curve/presets.py --stats kakao_stats.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PRESET_PATH = Path(__file__).with_name("weapon_curve_presets.json")

METRICS = ("dps", "pdps", "edps")
STAT_STATUSES = ("candidate", "verified")
STAT_ID_RE = re.compile(r"^(explicit|implicit|fractured|desecrated|enchant|crafted)\.stat_\d+(\|\d+)?$")
CATEGORY_RE = re.compile(r"^weapon\.[a-z]+$")
HOST_RE = re.compile(r"^https://[a-z0-9.-]+$")

TOP_KEYS = {"version", "games", "weapons"}
GAME_KEYS = {"api_prefix", "realm", "host", "fallback_host", "metric", "currency_basis"}
WEAPON_KEYS = {"game", "label", "enabled", "metric", "chase_stats", "bands", "limits",
               "currency_split", "base_slices"}
STAT_KEYS = {"id", "label", "status", "min"}
BAND_KEYS = {"top_pct", "upper_pct", "dense_pct"}
LIMIT_KEYS = {"top", "upper_per_band", "dense_base", "dense_slice", "pool_max", "fetch_window"}
SLICE_KEYS = {"enabled", "top_k"}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _unknown(obj: dict, allowed: set, where: str, errors: list) -> None:
    for k in sorted(set(obj) - allowed):
        errors.append(f"{where}: 모르는 키 '{k}'")
    for k in sorted(allowed - set(obj)):
        errors.append(f"{where}: 키 '{k}' 없음")


def _check_game(name: str, g, errors: list) -> None:
    where = f"games.{name}"
    if not isinstance(g, dict):
        errors.append(f"{where}: 객체여야 한다")
        return
    # fallback_host는 없어도 된다
    required = GAME_KEYS - {"fallback_host"}
    for k in sorted(set(g) - GAME_KEYS):
        errors.append(f"{where}: 모르는 키 '{k}'")
    for k in sorted(required - set(g)):
        errors.append(f"{where}: 키 '{k}' 없음")
    for k in ("api_prefix", "realm", "currency_basis"):
        if k in g and not (isinstance(g[k], str) and g[k]):
            errors.append(f"{where}.{k}: 비어 있지 않은 문자열이어야 한다")
    for k in ("host", "fallback_host"):
        if k in g and not (isinstance(g[k], str) and HOST_RE.match(g[k])):
            errors.append(f"{where}.{k}: https:// 로 시작하는 주소(경로 없이)여야 한다")
    if "metric" in g and g["metric"] not in METRICS:
        errors.append(f"{where}.metric: {METRICS} 중 하나여야 한다")


def _check_bands(w: dict, where: str, errors: list) -> None:
    b = w.get("bands")
    if not isinstance(b, dict):
        errors.append(f"{where}.bands: 객체여야 한다")
        return
    _unknown(b, BAND_KEYS, f"{where}.bands", errors)
    vals = [b.get(k) for k in ("top_pct", "upper_pct", "dense_pct")]
    if not all(_is_int(v) for v in vals):
        errors.append(f"{where}.bands: 값은 정수여야 한다")
    elif not (0 < vals[0] < vals[1] < vals[2] <= 100):
        errors.append(f"{where}.bands: 0 < top_pct < upper_pct < dense_pct <= 100 이어야 한다")


def _check_limits(w: dict, where: str, errors: list) -> None:
    lim = w.get("limits")
    if not isinstance(lim, dict):
        errors.append(f"{where}.limits: 객체여야 한다")
        return
    _unknown(lim, LIMIT_KEYS, f"{where}.limits", errors)
    if not all(_is_int(lim.get(k)) and lim.get(k) > 0 for k in LIMIT_KEYS if k in lim):
        errors.append(f"{where}.limits: 값은 1 이상의 정수여야 한다")
        return
    fw = lim.get("fetch_window")
    if fw is not None and (fw % 10 != 0 or not 10 <= fw <= 30):
        # 조회는 한 번에 id 10개씩이라 10의 배수여야 호출이 낭비되지 않는다 (설계서 20~30).
        errors.append(f"{where}.limits.fetch_window: 10의 배수이고 10~30 이어야 한다")
    pm = lim.get("pool_max")
    if pm is not None and not 300 <= pm <= 500:
        errors.append(f"{where}.limits.pool_max: 300~500 이어야 한다 (파일 크기 상한)")
    if all(k in lim for k in ("top", "pool_max")) and lim["top"] > lim["pool_max"]:
        errors.append(f"{where}.limits: top 이 pool_max 보다 클 수 없다")


def _check_chase_stats(w: dict, where: str, errors: list, known_ids) -> None:
    cs = w.get("chase_stats")
    if not isinstance(cs, list):
        errors.append(f"{where}.chase_stats: 목록이어야 한다")
        return
    if w.get("enabled") is True and not cs:
        errors.append(f"{where}.chase_stats: 켜진 무기는 옵션이 하나 이상 있어야 한다")
    seen = set()
    for i, s in enumerate(cs):
        sw = f"{where}.chase_stats[{i}]"
        if not isinstance(s, dict):
            errors.append(f"{sw}: 객체여야 한다")
            continue
        for k in sorted(set(s) - STAT_KEYS):
            errors.append(f"{sw}: 모르는 키 '{k}'")
        sid = s.get("id")
        if not (isinstance(sid, str) and STAT_ID_RE.match(sid)):
            errors.append(f"{sw}.id: 'explicit.stat_123' 같은 형식이어야 한다 (TBD 같은 자리표시자 불가)")
        elif sid in seen:
            errors.append(f"{sw}.id: '{sid}' 가 중복이다")
        else:
            seen.add(sid)
            if known_ids is not None and sid not in known_ids:
                errors.append(f"{sw}.id: '{sid}' 가 거래소 stats 데이터에 없다")
        if not (isinstance(s.get("label"), str) and s.get("label")):
            errors.append(f"{sw}.label: 한국어 이름(문자열)이 있어야 한다")
        if s.get("status") not in STAT_STATUSES:
            errors.append(f"{sw}.status: {STAT_STATUSES} 중 하나여야 한다")
        if "min" in s and not _is_num(s["min"]):
            errors.append(f"{sw}.min: 숫자여야 한다")


def validate_presets(data, known_stat_ids=None) -> list:
    """오류 문자열 목록을 돌려준다. 비어 있으면 통과."""
    errors: list = []
    if not isinstance(data, dict):
        return ["최상위: 객체여야 한다"]
    _unknown(data, TOP_KEYS, "최상위", errors)
    if data.get("version") != 1 or isinstance(data.get("version"), bool):
        errors.append("version: 1 이어야 한다")
    games = data.get("games")
    if not isinstance(games, dict) or not games:
        errors.append("games: 게임이 하나 이상 있어야 한다")
        games = {}
    for name, g in games.items():
        _check_game(name, g, errors)
    weapons = data.get("weapons")
    if not isinstance(weapons, dict) or not weapons:
        errors.append("weapons: 무기가 하나 이상 있어야 한다")
        return errors
    known = set(known_stat_ids) if known_stat_ids is not None else None
    for cat, w in weapons.items():
        where = f"weapons.{cat}"
        if not CATEGORY_RE.match(cat):
            errors.append(f"{where}: 분류 키는 'weapon.bow' 같은 형식이어야 한다")
        if not isinstance(w, dict):
            errors.append(f"{where}: 객체여야 한다")
            continue
        _unknown(w, WEAPON_KEYS, where, errors)
        if w.get("game") not in games:
            errors.append(f"{where}.game: games 에 없는 게임이다")
        if not (isinstance(w.get("label"), str) and w.get("label")):
            errors.append(f"{where}.label: 한국어 이름(문자열)이 있어야 한다")
        for flag in ("enabled", "currency_split"):
            if not isinstance(w.get(flag), bool):
                errors.append(f"{where}.{flag}: true/false 여야 한다")
        if w.get("metric") not in METRICS:
            errors.append(f"{where}.metric: {METRICS} 중 하나여야 한다")
        bs = w.get("base_slices")
        if not isinstance(bs, dict):
            errors.append(f"{where}.base_slices: 객체여야 한다")
        else:
            _unknown(bs, SLICE_KEYS, f"{where}.base_slices", errors)
            if not isinstance(bs.get("enabled"), bool):
                errors.append(f"{where}.base_slices.enabled: true/false 여야 한다")
            if not (_is_int(bs.get("top_k")) and bs["top_k"] >= 0):
                errors.append(f"{where}.base_slices.top_k: 0 이상의 정수여야 한다")
            elif bs.get("enabled") is True and bs["top_k"] < 1:
                errors.append(f"{where}.base_slices: 켜려면 top_k 가 1 이상이어야 한다")
        _check_bands(w, where, errors)
        _check_limits(w, where, errors)
        _check_chase_stats(w, where, errors, known)
    return errors


def stat_ids_from_response(payload) -> set:
    """`/data/stats` 응답({"result":[{"entries":[{"id":...}]}]})에서 옵션 id 집합을 만든다."""
    ids = set()
    for group in payload.get("result", []):
        for entry in group.get("entries", []):
            if isinstance(entry.get("id"), str):
                ids.add(entry["id"])
    return ids


def load_presets(path: Path = PRESET_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="무기 곡선 프리셋 검증")
    ap.add_argument("--presets", default=str(PRESET_PATH))
    ap.add_argument("--stats", help="/api/trade2/data/stats 응답을 저장한 JSON 파일")
    args = ap.parse_args(argv)
    data = load_presets(Path(args.presets))
    ids = None
    if args.stats:
        ids = stat_ids_from_response(json.loads(Path(args.stats).read_text(encoding="utf-8")))
    errors = validate_presets(data, ids)
    if errors:
        print("프리셋 오류 %d건:" % len(errors))
        for e in errors:
            print(" -", e)
        return 1
    n = len(data["weapons"])
    on = sum(1 for w in data["weapons"].values() if w["enabled"])
    cand = sum(1 for w in data["weapons"].values() for s in w["chase_stats"] if s["status"] == "candidate")
    print(f"프리셋 통과: 무기 {n}종 (켜짐 {on}), 확인 전 옵션 {cand}개" + (" · stats 데이터 대조 완료" if ids is not None else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
