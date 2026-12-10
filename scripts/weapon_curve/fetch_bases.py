"""카카오·GGG 거래소 아이템 목록(/api/trade2/data/items)에서 무기 베이스 이름을 뽑는다 (2026-12-11).

호출은 호스트당 1회씩(GET 2회). 결과는 실행 요약과 bases.json 으로 남긴다.
같은 순서로 오는 한국어·영어 목록을 짝지어서, 영어 이름으로 활/석궁/한손 철퇴를 가려낸다.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

UA = "poe-price-overlay-verify/1.0 (github.com/Sulhwa99)"
HOSTS = {"ko": "https://poe.kakaogames.com", "en": "https://www.pathofexile.com"}


def get(host: str) -> dict:
    req = urllib.request.Request(host + "/api/trade2/data/items", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def weapon_entries(data: dict) -> list[dict]:
    out = []
    for grp in data.get("result", []):
        if "weapon" in str(grp.get("id", "")).lower():
            out.extend(e for e in grp.get("entries", []) if e.get("type") and not e.get("name"))
    return out


def main() -> int:
    ko, en = get(HOSTS["ko"]), get(HOSTS["en"])
    groups = [(g.get("id"), g.get("label"), len(g.get("entries", []))) for g in ko.get("result", [])]
    kw, ew = weapon_entries(ko), weapon_entries(en)
    pairs = [{"ko": a["type"], "en": b["type"], "flags": a.get("flags")} for a, b in zip(kw, ew)] if len(kw) == len(ew) else []
    res = {"groups": groups, "ko_count": len(kw), "en_count": len(ew), "pairs": pairs,
           "ko_only": [] if pairs else [e["type"] for e in kw]}
    with open("bases.json", "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    lines = ["## 무기 베이스 목록", f"- 그룹: {groups}", f"- 한국어 {len(kw)}개 / 영어 {len(ew)}개 ({'짝 맞춤' if pairs else '개수가 달라 짝 못 맞춤'})"]
    for p in pairs:
        lines.append(f"- {p['en']} = {p['ko']}")
    if not pairs:
        lines += [f"- {n}" for n in res["ko_only"]]
    out = "\n".join(lines)
    print(out)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(out + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
