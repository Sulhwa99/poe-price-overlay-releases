#!/usr/bin/env python3
"""PoE2 거래소 접속·통화 혼합·DPS 정렬 최소 시험 (1회용, 수동 실행 전용).

목적 (설계서 "PoE2 무기 DPS-가격 곡선", 게이트 A):
  1. GitHub Actions IP에서 카카오/GGG 호스트 중 어느 쪽이 되는가
  2. 가격 필터 없이 검색하면 카오스·엑잘·디바인 매물이 섞여 나오는가 (깊이별 3구간)
  3. 거래소가 DPS 정렬(dps / pdps / edps)을 받고, 결과가 실제로 내림차순인가

지키는 것:
  - 표준 라이브러리만 쓴다. 앱 코드를 import하지 않는다 (공개 저장소에서 단독 실행).
  - 로그인 쿠키·인증 헤더를 쓰지 않는다. 식별 가능한 User-Agent를 붙인다.
  - 호출 사이 최소 대기, 호스트당 호출 상한, 요청 타임아웃.
  - 429 / HTML 응답 / 401·403 / 5xx / 연결 오류가 오면 재시도하지 않고 그 호스트를 중단한다.
    (호스트가 막힌 것은 실패가 아니라 시험 결과이므로 종료 코드는 0이다.)
  - 공개 로그용 비식별화: 응답 원문을 출력하지 않고 필요한 값(허용 목록)만 꺼내 쓴다.
    매물 id·계정명·귓속말 토큰은 어디에도 쓰지 않으며, 출력 직전에 받은 id가 섞였는지 한 번 더 가린다.
    검색·조회 응답은 파일로 저장하지 않는다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_HOSTS = ["https://poe.kakaogames.com", "https://www.pathofexile.com"]
PROJECT_URL = "https://github.com/Sulhwa99/poe-price-overlay-releases"
RATE_HEADERS = ["X-Rate-Limit-Rules", "X-Rate-Limit-Ip", "X-Rate-Limit-Ip-State", "Retry-After"]
STATIC_PATHS = ["data/static", "data/stats", "data/items"]
WINDOWS = [(0, 10), (40, 50), (90, 100)]  # 검색 결과 id 중 조회할 구간 (깊이별)
DPS_KEYS = ["dps", "pdps", "edps"]
MIX_WINDOWS = [(0, 10), (90, 100)]  # DPS 하한 필터를 건 통화 혼합 시험에서 조회할 구간
DEFAULT_MIX_DPS = "400,800"          # 가격 바닥(1 ex)을 벗어난 구간에서 통화가 섞이는지 보기 위한 DPS 하한
REQUEST_TIMEOUT = 30
MIN_SECRET_LEN = 8  # 이보다 짧은 문자열은 id로 보지 않는다 (마스킹 오탐 방지)

# ---------------------------------------------------------------------------
# 비식별화
# ---------------------------------------------------------------------------
SECRETS: set[str] = set()
MASK_HITS = 0


def remember_ids(ids) -> None:
    """응답으로 받은 매물 id를 기억해 두었다가 출력에서 가린다."""
    for i in ids or []:
        if isinstance(i, str) and len(i) >= MIN_SECRET_LEN:
            SECRETS.add(i)


def mask(text: str) -> str:
    global MASK_HITS
    for s in sorted(SECRETS, key=len, reverse=True):
        if s in text:
            MASK_HITS += text.count(s)
            text = text.replace(s, "***")
    return text


# ---------------------------------------------------------------------------
# 요청
# ---------------------------------------------------------------------------
def user_agent() -> str:
    """앱의 user_agent()와 같은 형식: PoEPriceOverlay/{버전} (+{프로젝트 URL}; contact: {연락처})."""
    version = (os.getenv("POE_UA_VERSION") or "").strip() or "collector-test"
    contact = (os.getenv("POE_UA_CONTACT") or "").strip() or PROJECT_URL
    return f"PoEPriceOverlay/{version} (+{PROJECT_URL}; contact: {contact})"


class HostStop(Exception):
    """이 호스트의 시험을 중단한다 (결과로 기록하고 다음 호스트로 넘어간다)."""


class Host:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.calls = 0
        self.rows: list[dict] = []          # 호출 기록
        self.windows: list[dict] = []       # 통화 혼합 구간 기록
        self.dps_field: dict[str, str] = {}  # DPS 키 → 값이 있던 위치 (또는 '없음')
        self.dps_tests: list[dict] = []     # DPS 정렬 후보 기록
        self.mix: list[dict] = []           # DPS 하한 필터를 건 통화 혼합 기록
        self.search_total: int | None = None
        self.search_ids = 0
        self.stopped = ""                   # 중단 사유 (비어 있으면 끝까지 진행)

    @property
    def name(self) -> str:
        return self.base.split("//", 1)[-1]


class Tester:
    def __init__(self, league: str, max_calls: int, delay: float, ua: str, mix_dps: list[int] | None = None) -> None:
        self.mix_dps = mix_dps or []
        self.league = league
        self.max_calls = max_calls
        self.delay = delay
        self.ua = ua
        self._last = 0.0

    def _pace(self) -> None:
        wait = self.delay - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)

    def call(self, host: Host, step: str, method: str, path: str, body: dict | None = None):
        """HTTP 호출 1회. 중단 조건이면 HostStop. 반환: (상태 코드, Content-Type, 본문 바이트)."""
        if host.calls >= self.max_calls:
            host.stopped = f"호출 상한 {self.max_calls}회 도달"
            raise HostStop(host.stopped)
        self._pace()
        headers = {"User-Agent": self.ua, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(host.base + path, data=data, method=method, headers=headers)
        t0 = time.monotonic()
        status, resp_headers, raw, err = None, None, b"", ""
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                status, resp_headers, raw = resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            status, resp_headers, raw = e.code, e.headers, (e.read() or b"")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            err = type(e).__name__
        ms = round((time.monotonic() - t0) * 1000)
        self._last = time.monotonic()
        host.calls += 1
        ctype = (resp_headers.get("Content-Type", "") if resp_headers else "") or ""
        row = {
            "step": step, "method": method, "path": display_path(path),
            "status": status if status is not None else err or "오류",
            "ctype": ctype.split(";")[0].strip(), "ms": ms, "size": len(raw),
            "rate": {h: (resp_headers.get(h, "") if resp_headers else "") for h in RATE_HEADERS},
        }
        host.rows.append(row)
        reason = ""
        if err:
            reason = f"{step}: 연결 오류 ({err})"
        elif status == 429:
            r = row["rate"]
            reason = (f"{step}: 429 (Retry-After {r['Retry-After'] or '없음'}; 규칙 {r['X-Rate-Limit-Ip'] or '-'}"
                      f"; 사용량 {r['X-Rate-Limit-Ip-State'] or '-'}; 이 실행의 호출 {host.calls}회)")
        elif status in (401, 403):
            reason = f"{step}: HTTP {status} ({'HTML 차단 화면' if 'html' in ctype.lower() else '접근 거부'})"
            reason += " " + block_diag(resp_headers, raw)
        elif "text/html" in ctype.lower():
            reason = f"{step}: HTML 응답 (HTTP {status})"
        elif status is not None and status >= 500:
            reason = f"{step}: HTTP {status}"
        if reason:
            host.stopped = reason
            raise HostStop(reason)
        return status, ctype, raw


def block_diag(resp_headers, raw: bytes) -> str:
    """차단(401/403) 원인 구분용: 서버·cf-ray·본문 앞부분(공백 정리, 160자). 쿠키 등 민감 헤더는 쓰지 않는다."""
    h = resp_headers or {}
    parts = [f"{k}={h.get(k)}" for k in ("Server", "CF-Ray", "CF-Mitigated", "Content-Type") if h.get(k)]
    body = " ".join((raw or b"")[:600].decode("utf-8", "replace").split())[:160]
    return "[" + ", ".join(parts) + (f"; 본문: {body}" if body else "") + "]"


def display_path(path: str) -> str:
    """기록용 경로. 조회 경로의 id 목록은 쓰지 않는다."""
    path = path.split("?")[0]
    if "/fetch/" in path:
        return path.split("/fetch/")[0] + "/fetch/{ids}"
    return path


def parse_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# 응답에서 꺼내 쓰는 값 (허용 목록)
# ---------------------------------------------------------------------------
def price_of(entry) -> tuple[str, str]:
    """조회 결과 1건에서 (통화, 수량)만 읽는다. 다른 listing 필드는 보지 않는다."""
    price = (((entry or {}).get("listing") or {}).get("price")) or {}
    currency = str(price.get("currency", "?"))
    amount = price.get("amount")
    if isinstance(amount, float) and amount.is_integer():
        amount = int(amount)
    return currency, ("?" if amount is None else str(amount))


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def locate(obj, key: str, path: str = "item", depth: int = 0):
    """`item` 안에서 숫자 필드 `key`를 찾아 (값, 위치)를 돌려준다. 판매자 관련 키는 건너뛴다."""
    if depth > 4:
        return None
    if isinstance(obj, dict):
        if _is_number(obj.get(key)):
            return obj[key], f"{path}.{key}"
        for k, v in obj.items():
            if k in ("account", "whisper", "whisper_token", "id"):
                continue
            hit = locate(v, key, f"{path}.{k}", depth + 1)
            if hit:
                return hit
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:20]):
            hit = locate(v, key, f"{path}[{i}]", depth + 1)
            if hit:
                return hit
    return None


def dps_values(results: list, key: str) -> list:
    """조회 결과 순서대로 `key` 값 목록 (없으면 None)."""
    out = []
    for r in results:
        hit = locate((r or {}).get("item"), key)
        out.append(hit[0] if hit else None)
    return out


def is_descending(values: list) -> str:
    """PASS / FAIL / 필드 없음."""
    if len(values) < 2 or any(v is None for v in values):
        return "필드 없음"
    return "PASS" if all(a >= b for a, b in zip(values, values[1:])) else "FAIL"


# ---------------------------------------------------------------------------
# 시험 본문
# ---------------------------------------------------------------------------
def base_query(sort: dict | None = None, dps_min: int | None = None) -> dict:
    """활, 즉시 구매, 가격 필터 없음. 형식은 앱의 build_poe2_query()와 같다.
    dps_min이 있으면 장비 필터(equipment_filters)의 dps 하한을 건다."""
    filters: dict = {"type_filters": {"filters": {"category": {"option": "weapon.bow"}}}}
    if dps_min:
        filters["equipment_filters"] = {"filters": {"dps": {"min": dps_min}}}
    return {
        "query": {
            "status": {"option": "securable"},
            "filters": filters,
            "stats": [{"type": "and", "filters": []}],
        },
        "sort": sort or {"price": "asc"},
    }


def fetch_window(t: Tester, host: Host, step: str, ids: list[str], query_id: str) -> list:
    """id 목록(최대 10)을 fetch 1회로 조회한다. 실패하면 빈 목록."""
    if not ids:
        return []
    path = f"/api/trade2/fetch/{','.join(ids)}?query={urllib.request.quote(query_id)}"
    status, _ctype, raw = t.call(host, step, "GET", path)
    data = parse_json(raw) if status == 200 else None
    if not isinstance(data, dict):
        return []
    return [r for r in (data.get("result") or []) if r]


def run_host(t: Tester, host: Host) -> None:
    league_q = urllib.request.quote(t.league)
    try:
        # A. 정적 데이터 3종 (응답 내용은 저장하지 않는다)
        for p in STATIC_PATHS:
            t.call(host, "정적 데이터", "GET", f"/api/trade2/{p}")

        # B. 기본 검색 (가격 필터 없음, 가격 오름차순)
        status, _c, raw = t.call(host, "검색(가격↑)", "POST", f"/api/trade2/search/poe2/{league_q}", base_query())
        data = parse_json(raw) if status == 200 else None
        if not isinstance(data, dict) or not data.get("id"):
            host.stopped = f"검색: HTTP {status} — 검색 결과를 받지 못해 이후 시험을 건너뜀"
            if status == 400:
                msg = ((data or {}).get("error") or {}).get("message", "") if isinstance(data, dict) else ""
                host.stopped += f" (거래소 메시지: {str(msg)[:200]})"
            return
        query_id = str(data["id"])
        ids = [i for i in (data.get("result") or []) if isinstance(i, str)]
        remember_ids(ids)
        host.search_total = data.get("total")
        host.search_ids = len(ids)

        # C. 통화 혼합: 검색 결과 id의 깊이별 3구간
        for n, (a, b) in enumerate(WINDOWS):
            chunk = ids[a:b]
            if not chunk:
                host.windows.append({"range": f"[{a}:{b}]", "items": None})
                continue
            results = fetch_window(t, host, f"조회 [{a}:{b}]", chunk, query_id)
            items = [price_of(r) for r in results]
            host.windows.append({"range": f"[{a}:{b}]", "items": items})
            if n == 0:  # DPS 값이 어디 있는지 (첫 구간에서 한 번만)
                for key in DPS_KEYS:
                    found = None
                    for r in results:
                        found = locate((r or {}).get("item"), key)
                        if found:
                            break
                    host.dps_field[key] = found[1] if found else "없음"

        # D. DPS 정렬 후보 (400은 중단이 아니라 정보)
        for key in DPS_KEYS:
            status, _c, raw = t.call(host, f"검색(정렬 {key}↓)", "POST", f"/api/trade2/search/poe2/{league_q}",
                                     base_query({key: "desc"}))
            data = parse_json(raw)
            rec = {"key": key, "status": status, "verdict": "", "detail": ""}
            if status == 200 and isinstance(data, dict) and data.get("id"):
                sids = [i for i in (data.get("result") or []) if isinstance(i, str)]
                remember_ids(sids)
                results = fetch_window(t, host, f"조회 (정렬 {key}↓ 앞 10건)", sids[:10], str(data["id"]))
                values = dps_values(results, key)
                rec["verdict"] = is_descending(values)
                rec["detail"] = "값: " + ", ".join("?" if v is None else str(v) for v in values) if values else "조회 결과 없음"
            elif status == 400:
                msg = ((data or {}).get("error") or {}).get("message", "") if isinstance(data, dict) else ""
                rec["verdict"] = "거부(400)"
                rec["detail"] = "거래소 메시지: " + (str(msg)[:300] or "(본문 없음)")
            else:
                rec["verdict"] = f"HTTP {status}"
            host.dps_tests.append(rec)

        # E. 통화 혼합 (DPS 하한 필터): 맨 앞 100건이 전부 1 ex 바닥값이면 혼합 여부를 알 수 없으므로,
        #    DPS 하한을 걸어 가격대가 높은 구간에서 다시 본다.
        for dmin in t.mix_dps:
            status, _c, raw = t.call(host, f"검색(DPS≥{dmin}, 가격↑)", "POST", f"/api/trade2/search/poe2/{league_q}",
                                     base_query(dps_min=dmin))
            data = parse_json(raw) if status == 200 else None
            rec = {"dps_min": dmin, "total": None, "windows": []}
            if isinstance(data, dict) and data.get("id"):
                mids = [i for i in (data.get("result") or []) if isinstance(i, str)]
                remember_ids(mids)
                rec["total"] = data.get("total")
                for a, b in MIX_WINDOWS:
                    chunk = mids[a:b]
                    if not chunk:
                        rec["windows"].append({"range": f"[{a}:{b}]", "items": None})
                        continue
                    results = fetch_window(t, host, f"조회 (DPS≥{dmin}) [{a}:{b}]", chunk, str(data["id"]))
                    rec["windows"].append({"range": f"[{a}:{b}]", "items": [price_of(r) for r in results]})
            else:
                rec["error"] = f"HTTP {status}"
            host.mix.append(rec)
    except HostStop:
        pass  # 사유는 host.stopped에 기록되어 있다


# ---------------------------------------------------------------------------
# 요약 (마크다운)
# ---------------------------------------------------------------------------
def fmt_items(items) -> str:
    if items is None:
        return "(id 없음)"
    return " ".join(f"{c}×{a}" for c, a in items) or "(조회 실패)"


def render(hosts: list[Host], league: str, max_calls: int) -> str:
    L: list[str] = []
    L.append(f"# PoE2 거래소 접속·통화 혼합·DPS 정렬 시험 (리그 `{league}`, 호스트당 호출 상한 {max_calls})")
    L.append("")
    L.append("## 결론 한 줄")
    L.append("")
    for h in hosts:
        if h.stopped and not h.rows:
            state = f"시험 못 함 — {h.stopped}"
        elif h.stopped:
            state = f"중단 — {h.stopped}"
        else:
            state = "끝까지 진행됨"
        L.append(f"- **{h.name}**: {state} (호출 {h.calls}회)")
    L.append("")
    for h in hosts:
        L.append(f"## {h.name}")
        L.append("")
        L.append("### 호출 기록")
        L.append("")
        L.append("| 단계 | 메서드 | 경로 | 상태 | Content-Type | 시간(ms) | 크기(B) |")
        L.append("|---|---|---|---|---|---|---|")
        for r in h.rows:
            L.append(f"| {r['step']} | {r['method']} | `{r['path']}` | {r['status']} | {r['ctype'] or '-'} | {r['ms']} | {r['size']} |")
        L.append("")
        L.append("### 속도 제한 헤더")
        L.append("")
        L.append("| 단계 | Rules | Ip | Ip-State | Retry-After |")
        L.append("|---|---|---|---|---|")
        for r in h.rows:
            if any(r["rate"].values()):
                v = r["rate"]
                L.append(f"| {r['step']} | {v['X-Rate-Limit-Rules'] or '-'} | {v['X-Rate-Limit-Ip'] or '-'} | "
                         f"{v['X-Rate-Limit-Ip-State'] or '-'} | {v['Retry-After'] or '-'} |")
        L.append("")
        if h.search_total is not None:
            cap = " (거래소 표시 상한 10000건에 걸린 값일 수 있음)" if isinstance(h.search_total, int) and h.search_total >= 10000 else ""
            L.append(f"검색 결과: 총 {h.search_total}건{cap}, 받은 id {h.search_ids}개")
            L.append("")
        if h.windows:
            L.append("### 통화 혼합 (가격 필터 없음, 가격 오름차순, 구간별 정렬 순서대로)")
            L.append("")
            L.append("| 구간 | 통화 종류 수 | (통화×수량) 목록 |")
            L.append("|---|---|---|")
            for w in h.windows:
                kinds = "-" if w["items"] is None else str(len({c for c, _a in w["items"]}))
                L.append(f"| {w['range']} | {kinds} | {fmt_items(w['items'])} |")
            L.append("")
        if h.dps_field:
            L.append("DPS 값 위치(첫 구간 조회 결과): " + ", ".join(f"`{k}` → {v}" for k, v in h.dps_field.items()))
            L.append("")
        if h.dps_tests:
            L.append("### DPS 정렬 후보")
            L.append("")
            L.append("| 키 | 상태 | 판정 | 상세 |")
            L.append("|---|---|---|---|")
            for d in h.dps_tests:
                L.append(f"| `{d['key']}` | {d['status']} | {d['verdict']} | {d['detail'] or '-'} |")
            L.append("")
        if h.mix:
            L.append("### 통화 혼합 (DPS 하한 필터, 가격 오름차순)")
            L.append("")
            L.append("| DPS 하한 | 검색 총 건수 | 구간 | 통화 종류 수 | (통화×수량) 목록 |")
            L.append("|---|---|---|---|---|")
            for m in h.mix:
                if m.get("error"):
                    L.append(f"| {m['dps_min']} | - | - | - | 검색 실패 ({m['error']}) |")
                    continue
                for w in m["windows"]:
                    kinds = "-" if w["items"] is None else str(len({c for c, _a in w["items"]}))
                    L.append(f"| {m['dps_min']} | {m['total']} | {w['range']} | {kinds} | {fmt_items(w['items'])} |")
            L.append("")
    body = mask("\n".join(L)) + "\n"
    if MASK_HITS:
        body += f"\n> 경고: 출력 직전 검사에서 매물 id가 {MASK_HITS}곳 섞여 있어 `***`로 가렸습니다.\n"
    return body


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--league", default="Standard")
    ap.add_argument("--max-calls", type=int, default=20, help="호스트당 최대 호출 수")
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--hosts", default=",".join(DEFAULT_HOSTS), help="시험할 호스트(쉼표 구분). 기본은 카카오, GGG")
    ap.add_argument("--delay", type=float, default=2.0, help="호출 사이 최소 대기(초)")
    ap.add_argument("--mix-dps", default=DEFAULT_MIX_DPS, help="통화 혼합 추가 시험의 DPS 하한(쉼표 구분, 비우면 생략)")
    args = ap.parse_args(argv)

    mix = [int(x) for x in args.mix_dps.split(",") if x.strip().isdigit()]
    t = Tester(args.league, max(1, args.max_calls), max(0.0, args.delay), user_agent(), mix)
    hosts = [Host(b) for b in args.hosts.split(",") if b.strip()]
    for n, host in enumerate(hosts):
        if n:
            time.sleep(5 if args.delay > 0 else 0)
        print(f"[시험] {host.name} 시작", flush=True)
        run_host(t, host)
        print(mask(f"[시험] {host.name} 끝: 호출 {host.calls}회, " + (host.stopped or "끝까지 진행됨")), flush=True)

    text = render(hosts, args.league, t.max_calls)
    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
