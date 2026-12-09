#!/usr/bin/env python3
"""무기 곡선 수집 구조 확인 시험 (수동 실행 전용, 호스트당 약 45~60회 호출).

가격 분포가 아니라 "수집기를 짜는 데 필요한 구조"만 확인한다. 리그와 상관없이 같은 결과가 나온다.
  1. /data/filters: 무기 분류 id(덫 포함 신규 무기), 장비 필터(dps/pdps/edps), 기타 필터(타락·축성 등)의 이름과 선택지
  2. 프리셋의 후보 옵션 id가 실제 매물에 맞게 걸리는가 (검색 총 건수 + 매물 10건에 그 옵션이 들었는가, 값 범위)
  3. pdps / edps 최소값 필터가 통하는가 (조회한 10건이 모두 하한 이상인가)
  4. 타락·축성 제외 필터가 총 건수를 줄이는가
  5. 매물 응답의 구조: DPS 값, 등록 시각(listing.indexed), 옵션 값 위치
  6. 치명타가 DPS 숫자에 반영되는가 (속성의 피해 범위×초당 공격 횟수 대 extended.pdps/edps)

지키는 것 (test_poe2_trade_access.py와 같다):
  - 표준 라이브러리만 쓴다. 쿠키·인증 헤더 없음, 식별 가능한 User-Agent.
  - 호출 사이 최소 대기(기본 2.5초), 호스트당 호출 상한, 429·HTML·401/403·5xx에서 재시도 없이 중단.
  - 공개 로그용 비식별화: 응답 원문을 출력·저장하지 않고 허용 목록의 값만 쓴다.
    매물 id·계정명·귓속말 토큰은 쓰지 않으며, 출력 직전에 받은 id가 섞였는지 한 번 더 가린다.

사용:
    python scripts/weapon_curve/verify_structure.py --league Standard --weapons weapon.bow,weapon.crossbow
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                      # presets.py
sys.path.insert(0, os.path.dirname(HERE))     # scripts/test_poe2_trade_access.py (호출·비식별화 도구)

import test_poe2_trade_access as ta  # noqa: E402
from presets import load_presets  # noqa: E402

DEFAULT_HOSTS = ["https://www.pathofexile.com"]   # 수집 기본 호스트 (GGG). 카카오는 --hosts로 추가
DEFAULT_WEAPONS = "weapon.crossbow,weapon.onemace"
STAT_GROUPS = ("explicit", "implicit", "fractured", "desecrated", "enchant", "crafted", "rune")
# 속성 이름은 GGG 영문 응답 기준이다. 카카오(한국어) 응답은 이름이 달라 계산을 건너뛴다 (추측하지 않는다).
PROP_PHYS = "Physical Damage"
PROP_ELE = "Elemental Damage"
PROP_APS = "Attacks per Second"
SEARCH_GAP = 5.0            # 검색 호출 사이 최소 간격(초). 거래소 규칙 중 15회/60초에 걸리지 않게 한다.
EXCL_FLOORS = (600, 1000, 1500)   # 제외 필터 시험용 pdps 하한 후보 (총 건수가 1만 건 미만이 되는 첫 값)
_LAST_SEARCH = [0.0]
BRACKET_RE = re.compile(r"\[([^\]|]*\|)?([^\]]*)\]")
NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


# ---------------------------------------------------------------------------
# 응답 해석 (순수 함수 — core/tests/test_weapon_curve_verify.py가 시험한다)
# ---------------------------------------------------------------------------
def clean(text):
    """'[Physical|Physical] Damage' 같은 표시 표기를 화면 글자로 바꾼다."""
    return BRACKET_RE.sub(r"\2", text) if isinstance(text, str) else text


def line_text(x) -> str:
    """옵션 문구 한 줄. 문자열이면 그대로, 객체(dict)면 description(GGG 실측) 등 문자열 값을 쓴다."""
    if isinstance(x, str):
        return clean(x)
    if isinstance(x, dict):
        for k in ("description", "text", "name", "mod", "line"):
            if isinstance(x.get(k), str):
                return clean(x[k])
    return ""


def parse_range(text) -> tuple[float, float] | None:
    """'49-197' → (49.0, 197.0). 단일 숫자면 같은 값 두 개."""
    if not isinstance(text, str):
        return None
    s = text.strip().replace("—", "-").replace("–", "-")
    try:
        if "-" in s[1:]:
            i = s.index("-", 1)
            return float(s[:i]), float(s[i + 1:])
        v = float(s)
        return v, v
    except ValueError:
        return None


def _prop_values(item: dict, name: str) -> list[tuple[float, float]]:
    out = []
    for p in (item or {}).get("properties") or []:
        if isinstance(p, dict) and clean(p.get("name")) == name:
            for v in p.get("values") or []:
                if isinstance(v, list) and v:
                    r = parse_range(v[0])
                    if r:
                        out.append(r)
    return out


def calc_dps(item: dict) -> dict | None:
    """속성에서 물리·원소 DPS를 계산한다 (치명타·품질 등 보정 없이 평균 피해 × 초당 공격 횟수)."""
    aps = _prop_values(item, PROP_APS)
    if not aps:
        return None
    phys = _prop_values(item, PROP_PHYS)
    ele = _prop_values(item, PROP_ELE)
    avg = lambda rs: sum((a + b) / 2 for a, b in rs)  # noqa: E731
    return {"aps": aps[0][0], "phys": avg(phys) * aps[0][0], "ele": avg(ele) * aps[0][0]}


def dps_ratios(item: dict) -> dict | None:
    """extended.pdps/edps ÷ 계산값. 1.0이면 속성 숫자만으로 설명된다 (치명타 반영 없음)."""
    calc = calc_dps(item)
    ext = (item or {}).get("extended") or {}
    if not calc:
        return None
    out = {}
    for key, c in (("pdps", calc["phys"]), ("edps", calc["ele"])):
        v = ext.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and c > 0:
            out[key] = round(v / c, 3)
    return out or None


def stat_present(item: dict, stat_id: str) -> bool:
    """매물이 이 옵션을 가졌는가: extended.hashes에 같은 옵션(분류 무관)이 있거나 magnitudes로 값이 잡히면 참."""
    hashes = ((item or {}).get("extended") or {}).get("hashes") or {}
    for group in hashes.values():
        for h in group or []:
            if isinstance(h, list) and h and isinstance(h[0], str) and _stat_num(h[0]) == _stat_num(stat_id):
                return True
    return bool(mod_entries(item, stat_id)) or bool(stat_values(item, stat_id))


def _stat_num(stat_id: str) -> str:
    return str(stat_id).split(".", 1)[-1]


_STAT_NUM_RE = re.compile(r"stat_(\d+)")


def _stat_digits(text) -> str:
    m = _STAT_NUM_RE.search(str(text or ""))
    return m.group(1) if m else ""


def mod_entries(item: dict, stat_id: str) -> list[dict]:
    """이 옵션에 해당하는 옵션 항목(dict). 각 항목이 가진 `hash`(예: stat.explicit.stat_518292764)의 숫자로 찾는다.
    5차 실측: extended.hashes의 줄 번호는 <분류>Mods 목록의 위치와 맞지 않는 매물이 많아(10건 중 7건) 쓰지 않는다.
    항목에 hash가 하나도 없을 때만 예전 방식(hashes 줄 번호)으로 찾는다. 분류(explicit/desecrated 등)는 가리지 않는다."""
    want = _stat_digits(stat_id)
    it = item or {}
    out = []
    saw_hash = False
    for key, lines in it.items():
        if not (isinstance(key, str) and key.endswith("Mods") and isinstance(lines, list)):
            continue
        for e in lines:
            if isinstance(e, dict) and e.get("hash"):
                saw_hash = True
                if _stat_digits(e.get("hash")) == want:
                    out.append(e)
    if out or saw_hash:
        return out
    hashes = (it.get("extended") or {}).get("hashes") or {}
    for grp, entries in hashes.items():
        lines = it.get(f"{grp}Mods") or []
        for h in entries or []:
            if isinstance(h, list) and len(h) >= 2 and isinstance(h[0], str) and _stat_digits(h[0]) == want \
                    and isinstance(h[1], list):
                for i in h[1]:
                    if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(lines) and isinstance(lines[i], dict):
                        out.append(lines[i])
    return out


def mod_lines(item: dict, stat_id: str) -> list[str]:
    """옵션 문구 줄 (굴린 값이 들어 있다. 예: '+3.5% to Critical Hit Chance')."""
    return [t for t in (line_text(e) for e in mod_entries(item, stat_id)) if t]


def mod_tiers(item: dict, stat_id: str) -> list[str]:
    """옵션의 티어 표기(P5, S3 등). 접두는 P, 접미는 S로 시작한다."""
    out = []
    for e in mod_entries(item, stat_id):
        for m in e.get("mods") or []:
            if isinstance(m, dict) and isinstance(m.get("tier"), str):
                out.append(m["tier"])
    return out


def stat_values(item: dict, stat_id: str) -> list[tuple[float, float]]:
    """옵션 값 (min, max) 목록. extended.mods의 magnitudes가 있으면 그것을, 없으면 옵션 문구의 첫 숫자를 쓴다."""
    out = []
    mods = ((item or {}).get("extended") or {}).get("mods") or {}
    for g in STAT_GROUPS:
        for m in mods.get(g) or []:
            for mag in (m or {}).get("magnitudes") or []:
                if isinstance(mag, dict) and mag.get("hash") == stat_id:
                    try:
                        out.append((float(mag.get("min")), float(mag.get("max"))))
                    except (TypeError, ValueError):
                        pass
    if not out:
        for line in mod_lines(item, stat_id):
            m = NUM_RE.search(line)
            if m:
                out.append((float(m.group()), float(m.group())))
    return out


def age_minutes(entry: dict, now: datetime) -> float | None:
    """listing.indexed(ISO 시각)로부터 경과 분. 형식이 다르면 None."""
    s = ((entry or {}).get("listing") or {}).get("indexed")
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return round((now - dt).total_seconds() / 60, 1)


def parse_filters(data) -> dict:
    """/data/filters 응답 → {그룹id: [{id, text, options:[(id,text)]}]}. 이름과 선택지만 쓴다."""
    out: dict = {}
    if not isinstance(data, dict):
        return out
    for g in data.get("result") or []:
        if not isinstance(g, dict) or not g.get("id"):
            continue
        rows = []
        for f in g.get("filters") or []:
            opts = []
            for o in ((f.get("option") or {}).get("options") or []):
                if isinstance(o, dict):
                    opts.append((o.get("id"), o.get("text")))
            rows.append({"id": f.get("id"), "text": f.get("text"), "options": opts})
        out[g["id"]] = rows
    return out


def category_ids(filters: dict) -> list[tuple[str, str]]:
    for f in filters.get("type_filters", []):
        if f.get("id") == "category":
            return [(i, t) for i, t in f["options"] if isinstance(i, str)]
    return []


def exclusion_filter_ids(filters: dict) -> list[str]:
    """제외 시험 대상: 타락(corrupted)과 이름에 sanct/desecrat가 든 misc 필터. 이름은 데이터에서 찾는다."""
    ids = []
    for f in filters.get("misc_filters", []):
        fid = str(f.get("id") or "")
        if fid == "corrupted" or "sanct" in fid or "desecrat" in fid:
            if any(oid == "false" for oid, _t in f["options"]):
                ids.append(fid)
    return ids


def build_query(category: str, stats=None, equip=None, misc=None, sort=None) -> dict:
    """앱의 build_poe2_query()와 같은 형식. stats: [(id, min|None)], equip/misc: 그룹 안 필터 dict."""
    filters: dict = {"type_filters": {"filters": {"category": {"option": category}}}}
    if equip:
        filters["equipment_filters"] = {"filters": equip}
    if misc:
        filters["misc_filters"] = {"filters": misc}
    sf = []
    for sid, mn in stats or []:
        e = {"id": sid, "disabled": False}
        if mn is not None:
            e["value"] = {"min": mn}
        sf.append(e)
    return {"query": {"status": {"option": "securable"}, "filters": filters,
                      "stats": [{"type": "and", "filters": sf}]},
            "sort": sort or {"price": "asc"}}


def fmt_num(v) -> str:
    return str(int(v)) if float(v).is_integer() else str(round(float(v), 2))


def span(values) -> str:
    vals = [v for v in values if v is not None]
    return f"{fmt_num(min(vals))}~{fmt_num(max(vals))}" if vals else "-"


# ---------------------------------------------------------------------------
# 시험 본문
# ---------------------------------------------------------------------------
class Report:
    def __init__(self) -> None:
        self.filters_info: list[str] = []
        self.weapons: list[dict] = []
        self.floors: list[dict] = []
        self.exclusions: list[dict] = []
        self.structure: list[str] = []
        self.dps_ratio: list[dict] = []
        self.samples: list[str] = []
        self.excl_base: dict = {}


def _search(t, host, step, league_q, query):
    wait = SEARCH_GAP - (time.monotonic() - _LAST_SEARCH[0])
    if wait > 0:
        time.sleep(wait)
    _LAST_SEARCH[0] = time.monotonic()
    status, _c, raw = t.call(host, step, "POST", f"/api/trade2/search/poe2/{league_q}", query)
    data = ta.parse_json(raw) if status == 200 else None
    if not isinstance(data, dict) or not data.get("id"):
        msg = ""
        if status == 400 and isinstance(data, dict):
            msg = str(((data.get("error") or {}).get("message", "")))[:200]
        return None, [], status, msg
    ids = [i for i in (data.get("result") or []) if isinstance(i, str)]
    ta.remember_ids(ids)
    return data, ids, status, ""


def run_host(t, host, presets: dict, weapons: list[str], opts, rep: Report) -> None:
    league_q = urllib.parse.quote(t.league)
    now = datetime.now(timezone.utc)
    try:
        # 1. 필터 목록
        status, _c, raw = t.call(host, "필터 목록", "GET", "/api/trade2/data/filters")
        filters = parse_filters(ta.parse_json(raw) if status == 200 else None)
        cats = category_ids(filters)
        cat_ids = {i for i, _t in cats}
        rep.filters_info.append(f"무기 분류 {sum(1 for i in cat_ids if i.startswith('weapon.'))}종: "
                                + ", ".join(f"`{i}`={tx}" for i, tx in cats if i.startswith("weapon.")))
        eq = {f["id"] for f in filters.get("equipment_filters", [])}
        rep.filters_info.append("장비 필터에 dps/pdps/edps: " + ", ".join(
            f"`{k}`={'있음' if k in eq else '없음'}" for k in ("dps", "pdps", "edps")))
        for f in filters.get("misc_filters", []):
            ot = ", ".join(f"{oid}={tx}" for oid, tx in f["options"]) or "-"
            rep.filters_info.append(f"기타 필터 `{f['id']}` ({f['text']}): {ot}")
        excl = exclusion_filter_ids(filters)

        first = True
        hash_samples = rep.samples
        for cat in weapons:
            w = (presets.get("weapons") or {}).get(cat)
            rec = {"cat": cat, "label": (w or {}).get("label", "?"), "in_filters": cat in cat_ids if cat_ids else None,
                   "base": None, "stats": [], "error": ""}
            rep.weapons.append(rec)
            if not w:
                rec["error"] = "프리셋에 없음"
                continue
            # 2-a. 기본 검색 + 매물 10건 구조
            data, ids, st, msg = _search(t, host, f"{cat} 기본 검색", league_q, build_query(cat))
            if not data:
                rec["error"] = f"기본 검색 실패 HTTP {st} {msg}".strip()
                continue
            results = ta.fetch_window(t, host, f"{cat} 기본 조회", ids[:10], str(data["id"]))
            rec["base"] = {"total": data.get("total"), "fetched": len(results)}
            if first and results:
                item0 = (results[0] or {}).get("item") or {}
                ext0 = item0.get("extended") or {}
                lst0 = (results[0] or {}).get("listing") or {}
                rep.structure.append("item 키: " + ", ".join(sorted(k for k in item0 if k not in ("id",))))
                rep.structure.append("item.extended 키: " + ", ".join(sorted(ext0)))
                rep.structure.append("listing 키: " + ", ".join(sorted(k for k in lst0 if k not in ("account", "whisper", "whisper_token"))))
                rep.structure.append("속성 이름(첫 매물): " + ", ".join(
                    f"`{clean(pp.get('name'))}`" for pp in item0.get("properties") or [] if isinstance(pp, dict)))
                rep.samples.append("옵션 문구 예(첫 매물 explicitMods 앞 3줄): " + " / ".join(
                    line_text(x) for x in (item0.get("explicitMods") or [])[:3]))
                for k, r in enumerate(results[:3]):
                    ex = ((r or {}).get("item") or {}).get("extended") or {}
                    rep.samples.append(f"extended 값 {k + 1}번째 매물: " + ", ".join(
                        f"{kk}={ex.get(kk)}" for kk in ("dps", "dps_aug", "pdps", "pdps_aug", "edps") if kk in ex))
                ages = [age_minutes(r, now) for r in results]
                rep.structure.append("등록 후 경과(분) 범위(가격 낮은 순 10건): " + span(ages))
                for r in results:
                    ratio = dps_ratios((r or {}).get("item"))
                    if ratio:
                        rep.dps_ratio.append(ratio)
            # 2-b. 옵션 id별 검색
            for s in w.get("chase_stats", []):
                sid, mn = s["id"], s.get("min")
                if opts.only_stat and opts.only_stat not in sid:
                    continue
                if s.get("status") == "verified" and mn is None and not opts.all_stats and not opts.only_stat:
                    rec.setdefault("skipped", []).append(f"`{sid}` {s['label']}")
                    continue
                row = {"id": sid, "label": s["label"], "min": mn, "total": None, "fetched": 0, "present": 0,
                       "values": [], "tiers": {}, "note": ""}
                rec["stats"].append(row)
                d2, ids2, st2, msg2 = _search(t, host, f"{cat} 옵션 {sid.split('.')[-1]}", league_q,
                                              build_query(cat, stats=[(sid, mn)]))
                if not d2:
                    row["note"] = f"검색 실패 HTTP {st2} {msg2}".strip()
                    continue
                row["total"] = d2.get("total")
                res2 = ta.fetch_window(t, host, f"{cat} 옵션 {sid.split('.')[-1]} 조회", ids2[:10], str(d2["id"]))
                row["fetched"] = len(res2)
                for r in res2:
                    item = (r or {}).get("item")
                    if stat_present(item, sid):
                        row["present"] += 1
                        row["values"] += [(a + b) / 2 for a, b in stat_values(item, sid)]
                        for tr in mod_tiers(item, sid):
                            row["tiers"][tr] = row["tiers"].get(tr, 0) + 1
                for n, r in enumerate(res2, 1):
                    item = (r or {}).get("item") or {}
                    hs = (item.get("extended") or {}).get("hashes") or {}
                    ent = {g: [h for h in (v or []) if isinstance(h, list) and h and _stat_num(str(h[0])) == _stat_num(sid)]
                           for g, v in hs.items()}
                    ent = {g: v for g, v in ent.items() if v}
                    picks = [f"{line_text(e)} [{', '.join(m.get('tier', '?') for m in e.get('mods') or [] if isinstance(m, dict))}]"
                             for e in mod_entries(item, sid)]
                    cnts = {g: len(item.get(f"{g}Mods") or []) for g in hs}
                    hl = [(_stat_digits(e.get("hash")) or "-") for e in (item.get("explicitMods") or []) if isinstance(e, dict)]
                    hash_samples.append(f"선택 진단 `{sid}` {n}번째: hashes={ent}, 줄 수={cnts}, 줄별 hash={hl}, 집은 줄={picks}")
                if res2 and len(hash_samples) < 40:
                    it0 = (res2[0] or {}).get("item") or {}
                    grp = sid.split(".", 1)[0]
                    ent = [h for h in (((it0.get("extended") or {}).get("hashes") or {}).get(grp) or [])
                           if isinstance(h, list) and h and h[0] == sid]
                    lines0 = it0.get(f"{grp}Mods") or []
                    texts = [line_text(x) for x in lines0[:6]]
                    hash_samples.append(f"hashes 예 `{sid}`: 항목={ent}, {grp}Mods {len(lines0)}줄: " + " / ".join(texts))
                    if lines0 and not any(texts):
                        hash_samples.append(f"{grp}Mods 원본 형식: 자료형={sorted({type(x).__name__ for x in lines0})}, "
                                            f"앞 2개={repr(lines0[:2])[:300]}")
                if res2 and not row["present"]:
                    row["note"] = "매물에서 이 옵션을 못 찾음 (필드 구조 확인 필요)"
            # 3. pdps/edps 하한, 4. 제외 필터는 첫 무기에서만 (--extras 를 줬을 때)
            if first and opts.extras:
                for key, floor in (("pdps", opts.pdps_min), ("edps", opts.edps_min)):
                    fr = {"key": key, "floor": floor, "total": None, "fetched": 0, "ok": 0, "values": [], "note": ""}
                    rep.floors.append(fr)
                    d3, ids3, st3, msg3 = _search(t, host, f"{cat} {key}≥{floor}", league_q,
                                                  build_query(cat, equip={key: {"min": floor}}))
                    if not d3:
                        fr["note"] = f"검색 실패 HTTP {st3} {msg3}".strip()
                        continue
                    fr["total"] = d3.get("total")
                    res3 = ta.fetch_window(t, host, f"{cat} {key}≥{floor} 조회", ids3[:10], str(d3["id"]))
                    vals = ta.dps_values(res3, key)
                    fr["fetched"] = len(res3)
                    fr["values"] = vals
                    fr["ok"] = sum(1 for v in vals if v is not None and v >= floor)
                # 총 건수가 1만 건 상한이면 비교가 안 되므로, 1만 건 미만이 되는 pdps 하한을 찾아서 쓴다.
                base_eq = None
                for floor in EXCL_FLOORS:
                    dN, _iN, stN, msgN = _search(t, host, f"{cat} 제외 시험 기준 pdps≥{floor}", league_q,
                                                 build_query(cat, equip={"pdps": {"min": floor}}))
                    if dN and isinstance(dN.get("total"), int) and dN["total"] < 10000:
                        base_eq = (floor, dN["total"])
                        break
                if base_eq:
                    rep.excl_base = {"floor": base_eq[0], "total": base_eq[1]}
                    for fid in excl:
                        ex = {"id": fid, "any": base_eq[1], "false": None, "true": None, "note": ""}
                        rep.exclusions.append(ex)
                        for opt in ("false", "true"):
                            dX, _iX, stX, msgX = _search(t, host, f"{cat} {fid}={opt}", league_q,
                                                         build_query(cat, equip={"pdps": {"min": base_eq[0]}},
                                                                     misc={fid: {"option": opt}}))
                            if dX:
                                ex[opt] = dX.get("total")
                            else:
                                ex["note"] = f"검색 실패 HTTP {stX} {msgX}".strip()
                                break
            first = False
    except ta.HostStop:
        pass


# ---------------------------------------------------------------------------
# 요약 (마크다운)
# ---------------------------------------------------------------------------
def render(host, rep: Report, league: str, max_calls: int) -> str:
    L = [f"# 무기 곡선 구조 확인 (리그 `{league}`, 호스트 {host.name}, 호출 {host.calls}회 / 상한 {max_calls})", ""]
    L.append("## 결론 한 줄")
    L.append("")
    L.append("- " + (f"중단 — {host.stopped}" if host.stopped else "끝까지 진행됨"))
    L.append("")
    L.append("## 필터 목록 (/data/filters)")
    L.append("")
    L += [f"- {x}" for x in rep.filters_info] or ["- (없음)"]
    L.append("")
    L.append("## 옵션 id 확인 (프리셋 후보)")
    L.append("")
    for w in rep.weapons:
        flag = {True: "분류 있음", False: "**분류 없음**", None: "분류 목록 못 받음"}[w["in_filters"]]
        base = w["base"]
        head = f"### `{w['cat']}` {w['label']} ({flag})"
        L.append(head)
        L.append("")
        if w["error"]:
            L.append(f"- {w['error']}")
            L.append("")
            continue
        L.append(f"- 기본 검색 총 {base['total']}건, 조회 {base['fetched']}건")
        if w.get("skipped"):
            L.append("- 이미 확인되어 건너뜀: " + ", ".join(w["skipped"]))
        L.append("")
        L.append("| 옵션 id | 문구 | 최소값 | 검색 총 건수 | 조회 | 옵션 확인 | 값 범위(10건) | 티어(10건) | 비고 |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        for s in w["stats"]:
            L.append(f"| `{s['id']}` | {s['label']} | {'-' if s['min'] is None else s['min']} | "
                     f"{'-' if s['total'] is None else s['total']} | {s['fetched']} | {s['present']}/{s['fetched']} | "
                     f"{span(s['values'])} | "
                     f"{', '.join(f'{k}×{v}' for k, v in sorted(s['tiers'].items())) or '-'} | {s['note'] or '-'} |")
        L.append("")
    if rep.floors:
        L.append("## pdps / edps 최소값 필터")
        L.append("")
        L.append("| 키 | 하한 | 검색 총 건수 | 조회 | 하한 이상 | 값(10건) | 비고 |")
        L.append("|---|---|---|---|---|---|---|")
        for f in rep.floors:
            vals = ", ".join("?" if v is None else fmt_num(v) for v in f["values"])
            L.append(f"| `{f['key']}` | {f['floor']} | {'-' if f['total'] is None else f['total']} | {f['fetched']} | "
                     f"{f['ok']}/{f['fetched']} | {vals or '-'} | {f['note'] or '-'} |")
        L.append("")
    if rep.exclusions:
        L.append(f"## 제외 필터 (pdps ≥ {rep.excl_base['floor']} 으로 좁힌 검색, 전체 {rep.excl_base['total']}건 기준)")
        L.append("")
        L.append("| 필터 | 전체 | 옵션 false(제외) | 옵션 true(해당만) | false+true | 비고 |")
        L.append("|---|---|---|---|---|---|")
        for e in rep.exclusions:
            f, tr = e["false"], e["true"]
            tot = "-" if f is None or tr is None else f + tr
            L.append(f"| `{e['id']}` | {e['any']} | {'-' if f is None else f} | {'-' if tr is None else tr} | {tot} | {e['note'] or '-'} |")
        L.append("")
    elif rep.floors:
        L.append("## 제외 필터")
        L.append("")
        L.append("- 1만 건 미만이 되는 pdps 하한을 찾지 못해 시험하지 못함")
        L.append("")
    L.append("## 매물 응답 구조")
    L.append("")
    L += [f"- {x}" for x in rep.structure] or ["- (매물을 받지 못함)"]
    L += [f"- {x}" for x in rep.samples]
    L.append("")
    L.append("## DPS 숫자와 속성 계산값의 비 (1.0이면 속성만으로 설명됨 = 치명타 미반영)")
    L.append("")
    if rep.dps_ratio:
        for key in ("pdps", "edps"):
            rs = [r[key] for r in rep.dps_ratio if key in r]
            L.append(f"- `{key}`: {span(rs) if rs else '-'} (매물 {len(rs)}건)")
    else:
        L.append("- 계산 못 함 (속성 이름이 영문 기준과 다름. GGG 호스트에서만 계산)")
    L.append("")
    L.append("## 속도 제한 헤더 (마지막 6회 호출)")
    L.append("")
    L.append("| 단계 | 상태 | 규칙(Ip) | Ip-State | Retry-After |")
    L.append("|---|---|---|---|---|")
    for r in host.rows[-6:]:
        v = r["rate"]
        L.append(f"| {r['step']} | {r['status']} | {v['X-Rate-Limit-Ip'] or '-'} | "
                 f"{v['X-Rate-Limit-Ip-State'] or '-'} | {v['Retry-After'] or '-'} |")
    L.append("")
    body = ta.mask("\n".join(L)) + "\n"
    if ta.MASK_HITS:
        body += f"\n> 경고: 출력 직전 검사에서 매물 id가 {ta.MASK_HITS}곳 섞여 있어 `***`로 가렸습니다.\n"
    return body


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--league", default="Standard")
    ap.add_argument("--weapons", default=DEFAULT_WEAPONS, help="프리셋의 무기 분류(쉼표 구분)")
    ap.add_argument("--max-calls", type=int, default=60, help="호스트당 최대 호출 수")
    ap.add_argument("--delay", type=float, default=2.5, help="호출 사이 최소 대기(초)")
    ap.add_argument("--search-gap", type=float, default=5.0, help="검색 호출 사이 최소 간격(초)")
    ap.add_argument("--hosts", default=",".join(DEFAULT_HOSTS))
    ap.add_argument("--extras", action="store_true", help="pdps/edps 하한과 제외 필터 시험도 한다 (검색 9회 추가)")
    ap.add_argument("--only-stat", default="", help="이 문자열이 id에 들어 있는 옵션만 검색한다 (확인된 옵션도 포함)")
    ap.add_argument("--all-stats", action="store_true", help="이미 확인된 옵션 id도 다시 검색한다")
    ap.add_argument("--pdps-min", type=int, default=300)
    ap.add_argument("--edps-min", type=int, default=150)
    ap.add_argument("--presets", default=os.path.join(HERE, "weapon_curve_presets.json"))
    ap.add_argument("--out-dir", default="out")
    args = ap.parse_args(argv)

    global SEARCH_GAP
    SEARCH_GAP = max(0.0, args.search_gap)
    presets = load_presets(args.presets)
    weapons = [w.strip() for w in args.weapons.split(",") if w.strip()]
    t = ta.Tester(args.league, max(1, args.max_calls), max(0.0, args.delay), ta.user_agent(), [])
    out = []
    for n, base in enumerate(b for b in args.hosts.split(",") if b.strip()):
        if n:
            time.sleep(5 if args.delay > 0 else 0)
        host = ta.Host(base)
        rep = Report()
        print(f"[구조 확인] {host.name} 시작", flush=True)
        run_host(t, host, presets, weapons, args, rep)
        print(ta.mask(f"[구조 확인] {host.name} 끝: 호출 {host.calls}회, " + (host.stopped or "끝까지 진행됨")), flush=True)
        out.append(render(host, rep, args.league, t.max_calls))
        host.calls = 0
    text = "\n".join(out)
    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "structure_summary.md"), "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
