# -*- coding: utf-8 -*-
"""연금 이벤트 모니터링 파이프라인 v2 엔트리포인트 (REDESIGN.md §6).

collect(목록) → detail 보강(본문 + 이미지 최대 3장) → normalize(검증 게이트)
→ db.sync(마스터 + 조건·혜택 자식 테이블) → report/mail/xlsx

실행:
  python -m pension_monitor.main                # 전체 (DB/메일은 자격증명 있을 때만)
  python -m pension_monitor.main --collect-only # 수집·분류만 (검증용)
"""

import argparse
import os
import asyncio
import datetime as dt
import json
import pathlib
import re
import sys
import time

from . import db, mailer, normalize, report as report_mod, tls
from .classify import (is_pension, detect_accounts, extract_details, content_hash,
                       source_event_id, clip_detail, select_content_images,
                       hash_text_per_firm, hash_input_record, diff_hash_inputs)
from .config import TRIGGER_TYPE, FAIL_STREAK_ALERT, today_kst
from .normalize import TEXT_MIN
from .scrapers import SCRAPERS, base as scraper_base
from .scrapers.base import load_page
from .scrapers.koreainvestment import fetch_detail_text

HASH_INPUTS_PATH = "data/hash_inputs.json"
SUMMARY_PATH = "data/last_run_summary.json"
# 연속 수집 실패로 잡을 실패 처리할 때의 종료 코드 (산출물·메일은 이미 처리된 뒤)
EXIT_FAIL_STREAK = 3

MAX_DETAIL_FETCH = 36       # 상세 페이지 조회 상한 (대상 증권사 연금 이벤트 전건 커버)
DETAIL_BUDGET_SEC = 200     # 상세 조회 전체 시간 예산 (초과 시 중단 → 런 행 방지)

# 일시 네트워크 블립(미래에셋/NH 간헐 타임아웃) 흡수용: 실패 증권사 재시도 패스 수와 간격.
RETRY_PASSES = 2
RETRY_PASS_DELAY_SEC = 8

# 상세 로그(이벤트 전건·리포트 전문)는 로그/토큰 비용이 커서 기본 off. DEBUG=1 로 활성화.
DEBUG = os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")

# 정규화 통계(LLM 호출/캐시/상세 fetch 실패) — 요약 파일·Step Summary 에 실어 추이를 본다
_RUN_STATS = {}


# 개별 상세가 아니라 목록 페이지 그 자체인 URL(상세 본문 없음) — 경로(path) 기준 판정.
_LIST_PATH_SUFFIXES = ("eventList", "r01.do", "CUST_09_0003.jsp")


def _is_list_url(url: str) -> bool:
    from urllib.parse import urlparse
    p = urlparse(url)
    return p.path.rstrip("/").endswith(_LIST_PATH_SUFFIXES) or "eventList" in p.query


def write_step_summary(line: str):
    """GitHub Actions Step Summary 에 한 줄 기록 (실패 분석을 로그 전체 없이)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def classify_exception(e) -> str:
    """수집 예외 → 실패 사유 (scrapers.base 의 사유 체계)."""
    if isinstance(e, scraper_base.OffsiteRedirect):
        return "redirected"
    return "timeout" if "Timeout" in type(e).__name__ else "error"


async def collect():
    """대상 증권사(config.FIRMS) 수집. 반환: (events, firms_failed)
    실패 사유(증권사 → 사유)와 단계별 소요 시간은 _RUN_STATS 에 싣는다."""
    from playwright.async_api import async_playwright
    events, failed, reasons = [], [], {}
    t0 = time.monotonic()
    scraper_base.FAIL_REASONS.clear()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()

        async def run_one(firm, fn, needs_browser):
            got = await fn(browser) if needs_browser else await fn()
            print(f"[수집] {firm}: {len(got)}건")
            return got

        for firm, fn, needs_browser in SCRAPERS:
            try:
                got = await run_one(firm, fn, needs_browser)
                if not got:
                    failed.append(firm)
                    # 스크레이퍼가 사유를 남겼으면 그것을, 아니면 '0건'(원인 미분류)
                    reasons[firm] = scraper_base.FAIL_REASONS.get(firm) or "zero_items"
                events.extend(got)
            except Exception as e:
                print(f"[수집실패] {firm}: {type(e).__name__}: {str(e)[:160]}")
                failed.append(firm)
                reasons[firm] = classify_exception(e)

        # 간헐 지연/거부(일시 타임아웃) 대응: 실패 증권사를 간격을 두고 재시도.
        for attempt in range(RETRY_PASSES):
            if not failed:
                break
            await asyncio.sleep(RETRY_PASS_DELAY_SEC)
            print(f"[재시도 {attempt + 1}/{RETRY_PASSES}] {failed}")
            still = []
            for firm, fn, needs_browser in SCRAPERS:
                if firm not in failed:
                    continue
                try:
                    got = await run_one(firm, fn, needs_browser)
                    if got:
                        events.extend(got)
                        reasons.pop(firm, None)
                    else:
                        still.append(firm)
                        reasons[firm] = scraper_base.FAIL_REASONS.get(firm) or "zero_items"
                except Exception as e:
                    print(f"[재시도실패] {firm}: {type(e).__name__}")
                    still.append(firm)
                    reasons[firm] = classify_exception(e)
            failed = still
        t_list = time.monotonic()

        # 정책: 웹검색 방식 미사용 — 데이터는 실제 페이지에서만 수집한다.
        # (키움증권은 EverSafe WAF 상시 차단으로 수집 대상 제외 — REDESIGN.md §2)

        # 연금 이벤트만 상세 보강
        pension = [e for e in events
                   if is_pension(e["event_name"] + " " + e.get("raw_text", ""))]
        await enrich_details(browser, pension)
        await browser.close()
    _RUN_STATS["fail_reasons"] = {f: reasons.get(f, "zero_items") for f in failed}
    _RUN_STATS.setdefault("timings", {}).update(
        list_sec=round(t_list - t0), detail_sec=round(time.monotonic() - t_list))
    if failed:
        print(f"[수집실패 사유] {_RUN_STATS['fail_reasons']}")
    return events, failed


def write_hash_inputs(pension, path=HASH_INPUTS_PATH):
    """A1: 재추출 트리거 해시의 입력 성분을 실행마다 남기고, 직전 실행과 달라진 성분을 돌려준다.

    KB 는 원문 해시가 거의 매일 바뀌어 매일 재추출되는데(15일 중 14일), 본문·이미지 중
    무엇이 흔들리는지 볼 수단이 없어 두 달간 원인을 확정하지 못했다. 이 파일은 실행마다
    덮어쓰며(저장소에는 최신 1회분), 직전 파일과의 차이를 `changed_from_prev` 로 함께 싣는다.
    원문을 확보하지 못한 이벤트는 직전 레코드를 그대로 유지한다 — 빈 값으로 덮으면 다음
    실행에서 '전부 바뀜'으로 보여 계측이 오염된다.
    반환: [(증권사, 이벤트명, diff dict)] — 해시가 바뀐 이벤트만."""
    def key(r):
        return (r.get("firm_name"), str(r.get("source_event_id") or r.get("event_name")))

    prev = {}
    try:
        with open(path, encoding="utf-8") as f:
            prev = {key(r): r for r in json.load(f).get("events", [])}
    except (OSError, ValueError, AttributeError):
        pass
    recs, changed = [], []
    for ev in pension:
        rec = hash_input_record(ev)
        old = prev.get(key(rec))
        if not normalize.detail_fetch_ok(ev):
            if old:
                recs.append({**old, "stale": True})
            continue
        diff = diff_hash_inputs(old, rec)
        if diff:
            rec["changed_from_prev"] = diff
            changed.append((rec["firm_name"], rec["event_name"], diff))
        recs.append(rec)
    pathlib.Path(path).parent.mkdir(exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"collected_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "note": "source_content_hash 입력 계측 (A1). text 는 공통 라인 제거본.",
                   "events": recs}, f, ensure_ascii=False, indent=1)
    for firm, name, diff in changed:
        bits = []
        if "text" in diff:
            t = diff["text"]
            bits.append(f"본문 -{len(t['removed'])}/+{len(t['added'])}줄"
                        + (f" 예: {t['removed'][0][:50]!r} → {t['added'][0][:50]!r}"
                           if t["removed"] and t["added"] else ""))
        if "imgs" in diff:
            i = diff["imgs"]
            bits.append(f"이미지 {i['n'][0]}→{i['n'][1]}장 (-{len(i['removed'])}/+{len(i['added'])})")
        print(f"[해시변동] {firm} {name[:24]}: {' · '.join(bits)}")
    return changed


def fail_streaks(failed_now, summary_path=SUMMARY_PATH):
    """증권사별 연속 수집 실패 횟수(이번 실행 포함). 실패하지 않은 증권사는 담지 않는다.

    1순위는 DB 의 monitoring_runs.failed_firms(실행 이력의 정본), DB 를 못 쓰면 직전 요약
    파일의 fail_streak 를 이어 센다. 반드시 db.sync 가 이번 실행을 기록하기 전에 부른다."""
    if not failed_now:
        return {}
    history = db.recent_failed_firms() if db.enabled() else None
    prev = {}
    if history is None:
        try:
            with open(summary_path, encoding="utf-8") as f:
                prev = json.load(f).get("fail_streak") or {}
        except (OSError, ValueError, AttributeError):
            prev = {}
    out = {}
    for firm in failed_now:
        if history is not None:
            n = 0
            for failed_set in history:
                if firm not in failed_set:
                    break
                n += 1
        else:
            try:
                n = int(prev.get(firm) or 0)
            except (TypeError, ValueError):
                n = 0
        out[firm] = n + 1
    return out


# 상세 페이지의 모든 이미지 src 후보 (지연 로드 속성 포함). 선택은 Python 쪽
# select_content_images(폴더 단위 전량·자연 정렬)가 담당한다.
# 종전엔 '로드된 크기 상위 3장'을 여기서 골랐는데, 4초 대기 시점에 아직 로드되지
# 않은 슬라이스는 naturalWidth=0 으로 제외돼 날마다 다른 3장을 읽었다(KB churn 원인).
JS_CONTENT_IMGS = r"""
() => Array.from(document.querySelectorAll('img'))
  .map(i => i.currentSrc || i.src || i.getAttribute('data-src')
            || i.getAttribute('data-original') || '')
  .filter(s => s)
"""


def _imgs_from_html(soup, base_url, limit=None):
    """정적 HTML 의 이벤트 본문 이미지 (아이콘/로고 제외, 폴더 단위 전량·자연 정렬)."""
    from urllib.parse import urljoin
    from . import vision
    cands = [urljoin(base_url, img.get("src") or img.get("data-src")
                     or img.get("data-original") or "")
             for img in soup.find_all("img")]
    return select_content_images(cands, limit or vision.MAX_IMAGES)


async def enrich_details(browser, pension_events):
    """상세 페이지에서 본문 텍스트 + 콘텐츠 이미지(_image_urls)를 확보.
    스크레이퍼가 이미 채운 경우(NH eventList.json)는 재조회 생략."""
    import time
    from bs4 import BeautifulSoup
    from .scrapers.static_generic import fetch_html

    started = time.monotonic()
    fetched = 0
    for ev in pension_events:
        if fetched >= MAX_DETAIL_FETCH or time.monotonic() - started > DETAIL_BUDGET_SEC:
            print(f"[상세] 예산 도달 — {fetched}건 조회 후 중단")
            break
        if ev.get("_detail_text"):
            ev.setdefault("_detail_status", "ok")       # 스크레이퍼가 본문을 채운 경우(NH)
            continue
        url = ev.get("_content_url") or ev.get("event_url") or ""
        if not url.startswith("http") or _is_list_url(url):
            ev["_detail_status"] = "none"               # 상세 페이지 자체가 없음(목록 URL)
            continue
        # 한투: 상세 텍스트 전용 엔드포인트
        if ev["firm_name"] == "한국투자증권" and ev.get("_detail_id"):
            try:
                text = clip_detail(fetch_detail_text(ev["_detail_id"]) or "")
                fetched += 1
                if text:
                    ev["_detail_text"] = text
                ev["_detail_status"] = "ok" if len(text) >= TEXT_MIN else "empty"
            except Exception as e:
                ev["_detail_status"] = "error"
                print(f"[상세실패] 한국투자증권 {ev['event_name'][:24]}: {type(e).__name__}")
            continue
        need_img = not ev.get("_image_urls")
        detail_text = ""
        soup = None
        try:
            try:
                soup = BeautifulSoup(fetch_html(url, retries=1), "html.parser")
                for tag in soup(["script", "style"]):
                    tag.decompose()
                detail_text = soup.get_text("\n", strip=True)
                if need_img:
                    imgs = _imgs_from_html(soup, url)
                    if imgs:
                        ev["_image_urls"] = imgs
                        need_img = False
            except Exception:
                detail_text = ""
            # 정적 텍스트가 빈약하거나(JS 렌더), 이미지가 여전히 없으면 브라우저로
            # 재확보한다. 실전(7/6)에서 KB 이미지 공지 건이 static fetch 에서
            # 200자 넘는 메뉴/네비 텍스트만 얻고 실제 콘텐츠(이미지)는 JS 렌더
            # 전용이라, 길이만 보고 렌더 자체를 건너뛰어 스크린샷 폴백이 발동하지
            # 못한 문제가 있었다 — need_img 인 동안은 짧은 '충분해 보이는' 텍스트도
            # 신뢰하지 않고 렌더를 한 번 더 시도한다(상한 2500자로 비용 제어).
            if len(detail_text) < 200 or (need_img and len(detail_text) < 2500):
                page = await load_page(browser, url, wait_ms=4000, retries=2)
                try:
                    detail_text = await page.inner_text("body")
                    if need_img:
                        # 지연 로드 배너 슬라이스를 깨우기 위해 끝까지 스크롤 후 수집
                        try:
                            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                            await page.wait_for_timeout(1000)
                        except Exception:
                            pass
                        from . import vision as _vision
                        srcs = select_content_images(await page.evaluate(JS_CONTENT_IMGS),
                                                     _vision.MAX_IMAGES)
                        if srcs:
                            ev["_image_urls"] = srcs
                        elif len(detail_text) < 400:
                            # 최후 분기: 이미지 URL 추적 불가(iframe/지연로드/세션 URL)면
                            # 렌더링된 화면 자체를 스크린샷 → OCR 대상 (KB 이미지 공지 등)
                            import base64 as _b64
                            shot = await page.screenshot(full_page=True, type="jpeg",
                                                         quality=70)
                            if 10_000 < len(shot) <= 6_500_000:
                                ev["_screenshot_b64"] = _b64.b64encode(shot).decode("ascii")
                                print(f"[상세] {ev['firm_name']} {ev['event_name'][:24]}: "
                                      f"스크린샷 OCR 폴백 ({len(shot) // 1024}KB)")
                finally:
                    await page.close()
            # P2-1: 'Bonus Tip 상세예시' 등 배수 계산 예시가 별도 링크에 있는 경우 병합.
            # 반드시 렌더/스크린샷 분기가 끝난 뒤에 붙인다 — 앞에 붙이면 (1) 길이가
            # 부풀어 스크린샷 OCR 폴백(len<200 / need_img and len<2500)이 발동하지
            # 못하고, (2) page.inner_text("body") 가 서브 컨텐츠를 덮어쓴다.
            if soup is not None:
                detail_text += _fetch_sub_content(soup, url)
            fetched += 1
            # S1: 실질 내용(본문 텍스트 or 콘텐츠 이미지 or 스크린샷)이 있어야 'ok'.
            # 그 외는 'empty' — normalize 가 재추출/해시/기간 갱신을 모두 건너뛴다.
            substantive = (len(detail_text) >= TEXT_MIN or ev.get("_image_urls")
                           or ev.get("_screenshot_b64"))
            ev["_detail_status"] = "ok" if substantive else "empty"
        except Exception as e:
            ev["_detail_status"] = "error"
            print(f"[상세실패] {ev['firm_name']} {ev['event_name'][:30]}: {type(e).__name__}")
        if detail_text:
            # 앞에서 자르지 않고 '본문 + 유의사항 꼬리(배수·제외재원)'를 보존해 절단
            ev["_detail_text"] = clip_detail(detail_text)


# P2-1: 배수 계산 예시가 담긴 서브 컨텐츠('Bonus Tip 상세예시' 등) 링크 1개 추적
# '자세히'·'보너스' 는 일반 CTA 링크("자세히보기")에 광범위하게 걸려 무관한
# 상품소개 페이지 전문이 _detail_text 에 유입된다 (LLM 입력·G2 근거대조·
# source_content_hash 오염). 배수 예시 전용 문구로만 한정한다.
_SUB_LINK_RE = re.compile(r"(상세\s*예시|Bonus\s*Tip|계산\s*예시)", re.I)


def _fetch_sub_content(soup, base_url) -> str:
    """상세 페이지의 서브 링크(배수 예시 등) 1개를 따라가 본문에 병합.
    레이어(모달)로만 뜨는 사이트는 정적 fetch 로 안 잡히므로 best-effort."""
    from urllib.parse import urljoin
    from bs4 import BeautifulSoup
    from .scrapers.static_generic import fetch_html
    for a in soup.find_all("a", href=True):
        if not _SUB_LINK_RE.search(a.get_text(" ", strip=True)):
            continue
        sub = urljoin(base_url, a["href"])
        if sub == base_url or not sub.startswith("http"):
            continue
        try:
            s2 = BeautifulSoup(fetch_html(sub, retries=1), "html.parser")
            for tag in s2(["script", "style"]):
                tag.decompose()
            return "\n\n[상세예시]\n" + s2.get_text("\n", strip=True)
        except Exception:
            return ""
    return ""


def classify_all(events):
    """연금 이벤트 선별 + 명시 키워드 기반 계좌 판별 + 휴리스틱 1차 추출.
    기간 교정·LLM 구조화·검증 게이트는 normalize.normalize_events 가 담당."""
    out = []
    for ev in events:
        # 연금/계좌 판별은 목록 텍스트만 사용 — 상세 페이지의 네비/배너 문구 오염 방지
        blob = " ".join([ev["event_name"], ev.get("raw_text", "")])
        if not (ev.get("_category") == "연금" or is_pension(blob)):
            continue
        ev.update(detect_accounts(blob))
        details = extract_details(ev.get("_detail_text", ""))
        ev["conditions"] = details["conditions"] or ev.get("_conditions_hint")
        ev["benefits"] = details["benefits"]
        ev["remarks"] = None if ev["benefits"] else details["remarks"]
        out.append(ev)
    return out


def finalize(events):
    """content_hash(원천 기반) + image_url 확정 + 내부(_) 키 제거."""
    final = []
    for ev in events:
        if ev.get("_image_urls") and not ev.get("image_url"):
            ev["image_url"] = ev["_image_urls"][0]
        ev["content_hash"] = content_hash(ev)
        final.append({k: v for k, v in ev.items() if not k.startswith("_") or k == "_detail_id"})
    return final


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect-only", action="store_true")
    args = ap.parse_args()

    # 불완전 체인 서버(NH: 중간 인증서 미전송) 대응 — 검증을 끄지 않고 번들만 보강
    tls.install()
    t_start = time.monotonic()
    events, failed = asyncio.run(collect())
    pension = classify_all(events)
    for ev in pension:
        # 안정 소스 ID(상세 URL 의 증권사 고유 파라미터) — DB 매칭/캐시의 1차 키
        ev["source_event_id"] = source_event_id(ev)
    existing = db.fetch_all_events() if db.enabled() else []
    # S2(근사): 같은 증권사 상세 페이지들의 공통 라인(네비·타 이벤트 목록·광고)을
    # 재추출 트리거 해시 입력에서 제거 — LLM 입력은 그대로 (classify.hash_text_per_firm)
    hash_text_per_firm(pension)
    # A1: 해시 입력 계측 — 직전 실행 대비 무엇이 해시를 바꿨는지 남긴다 (내부 키 제거 전)
    hash_changes = write_hash_inputs(pension)
    # B3: 연속 수집 실패 횟수 (db.sync 가 이번 실행을 기록하기 전에 센다)
    streaks = fail_streaks(failed)
    # 정규화 v2: Gemini 구조화(캐시 우선) → 검증 게이트 → 캐노니컬 + 구조화 행
    t_norm = time.monotonic()
    stats = normalize.normalize_events(pension, existing)
    _RUN_STATS.setdefault("timings", {})["normalize_sec"] = round(time.monotonic() - t_norm)
    # 상세 fetch 실패 건(기존 값 유지·재추출 생략) — 관측용
    fetch_failed = [f"{ev['firm_name']}:{ev['event_name'][:20]}" for ev in pension
                    if ev.get("_detail_status") not in ("ok", "none")]
    pension = finalize(pension)
    by_firm = {}
    for ev in pension:
        by_firm[ev["firm_name"]] = by_firm.get(ev["firm_name"], 0) + 1
    print(f"전체 {len(events)}건 중 연금 관련 {len(pension)}건 "
          f"(증권사별 {by_firm}, 수집 실패: {failed or '없음'}, "
          f"상세 fetch 실패: {fetch_failed or '없음'})")
    _RUN_STATS.update(stats or {})
    _RUN_STATS["detail_fetch_failed"] = fetch_failed
    _RUN_STATS["fail_streak"] = streaks
    _RUN_STATS["hash_changed"] = len(hash_changes)
    _RUN_STATS["hash_changed_parts"] = {
        "text": sum(1 for *_, d in hash_changes if "text" in d),
        "imgs": sum(1 for *_, d in hash_changes if "imgs" in d)}
    _RUN_STATS["review_count"] = sum(1 for ev in pension if ev.get("needs_review"))
    if DEBUG:
        for ev in pension:
            print(f"  - [{ev['firm_name']}] {ev['event_name']} ({ev.get('start_date')}~{ev.get('end_date')}) "
                  f"연금저축={ev.get('acct_pension')} IRP={ev.get('acct_irp')} DC={ev.get('acct_dc')} "
                  f"기타={ev.get('acct_etc')} 검토={ev.get('review_reason')}")

    pathlib.Path("data").mkdir(exist_ok=True)
    with open("data/events_latest.json", "w", encoding="utf-8") as f:
        json.dump({"collected_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "firms_failed": failed, "events": pension}, f, ensure_ascii=False, indent=1)

    if args.collect_only:
        _RUN_STATS["timings"]["total_sec"] = round(time.monotonic() - t_start)
        _write_summary(len(pension), by_firm, failed, diff=None)
        write_step_summary(_stats_line(failed))
        return

    if len(failed) >= len(SCRAPERS):
        print("[중단] 전 증권사 수집 실패 — DB 동기화 생략")
        _write_summary(0, by_firm, failed, diff=None, note="전 증권사 수집 실패")
        sys.exit(1)

    t_sync = time.monotonic()
    diff = db.sync(pension, failed, TRIGGER_TYPE)
    _RUN_STATS["timings"]["sync_sec"] = round(time.monotonic() - t_sync)
    fail_info = {f: {"reason": _RUN_STATS.get("fail_reasons", {}).get(f),
                     "streak": streaks.get(f, 1)} for f in failed}
    report_md = report_mod.build_report(diff, failed, fail_info=fail_info)
    db.save_report(diff.get("run_id"), report_md)

    today = today_kst().isoformat()      # 리포트 기준일 = 한국 날짜 (러너는 UTC)
    pathlib.Path("reports").mkdir(exist_ok=True)
    with open(f"reports/{today}.md", "w", encoding="utf-8") as f:
        f.write(report_md)
    with open("reports/latest.md", "w", encoding="utf-8") as f:
        f.write(report_md)
    print(f"[저장] reports/{today}.md (+ latest.md)")

    _RUN_STATS["review_count"] = sum(1 for ev in diff["active"] if ev.get("needs_review"))
    _RUN_STATS["timings"]["total_sec"] = round(time.monotonic() - t_start)
    _write_summary(len(diff["active"]), by_firm, failed, diff=diff)

    subject = (f"[연금이벤트] {today} — 진행중 {len(diff['active'])}건 "
               f"(신규 {len(diff['new'])}, 종료 {len(diff['closed'])})")
    if failed:
        # B3: 수집 실패는 제목에서 바로 보이게 (본문 한 줄로는 10일간 묻혔다 — 삼성 2026-10)
        subject = f"⚠수집실패 {_fail_label(failed, streaks)} · " + subject
    attachments = []
    try:
        if db.enabled():
            table_rows = db.fetch_all_events()
            benefit_rows = db.fetch_children("event_benefits")
            condition_rows = db.fetch_children("event_conditions")
            multiplier_rows = db.fetch_children("pension_event_multipliers")
        else:
            # DB 미설정 폴백: 이번 실행분에서 신선 추출된 이벤트만 자식 행 보유
            table_rows = pension
            benefit_rows = [{**r, "firm_name": ev["firm_name"], "event_name": ev["event_name"]}
                            for ev in pension for r in (ev.get("benefit_rows") or [])]
            condition_rows = [{**r, "firm_name": ev["firm_name"], "event_name": ev["event_name"]}
                              for ev in pension for r in (ev.get("condition_rows") or [])]
            multiplier_rows = [{**r, "firm_name": ev["firm_name"], "event_name": ev["event_name"]}
                               for ev in pension for r in (ev.get("multiplier_rows") or [])]
        xlsx = report_mod.build_xlsx(table_rows, benefit_rows, condition_rows, multiplier_rows)
        attachments = [(f"pension_events_{today}.xlsx", xlsx,
                        "vnd.openxmlformats-officedocument.spreadsheetml.sheet")]
    except Exception as e:
        print(f"[xlsx] 첨부 생성 실패(무시): {type(e).__name__}: {str(e)[:120]}")
    sent = mailer.send(subject, report_md, attachments=attachments)
    write_step_summary(
        f"진행중 {len(diff['active'])} · 신규 {len(diff['new'])} · 종료 {len(diff['closed'])} "
        f"· 변경 {len(diff['changed'])} · 메일 {'발송' if sent else '스킵'} · " + _stats_line(failed))

    # B3: 같은 증권사가 FAIL_STREAK_ALERT 회 이상 연속 실패하면 잡을 실패로 끝낸다.
    # 리포트·메일·요약은 이미 처리됐고, 워크플로의 커밋 단계는 if: always() 라 산출물도
    # 보존된다. 잡 색(빨강)과 GitHub 의 실패 알림이 '조용한 장기 실패'를 막는 마지막 수단이다.
    alarmed = {f: n for f, n in streaks.items() if n >= FAIL_STREAK_ALERT}
    if alarmed:
        msg = (f"증권사 수집 {FAIL_STREAK_ALERT}회 이상 연속 실패: "
               f"{_fail_label(list(alarmed), streaks)} — 스크레이퍼 점검 필요")
        print(f"::error::{msg}")
        write_step_summary(f"❌ {msg}")
        sys.exit(EXIT_FAIL_STREAK)


def _fail_label(failed, streaks) -> str:
    """'미래에셋증권(4회 연속·redirected), …' — 제목·요약·경보 공용."""
    reasons = _RUN_STATS.get("fail_reasons") or {}
    out = []
    for f in failed:
        bits = []
        if streaks.get(f, 1) > 1:
            bits.append(f"{streaks[f]}회 연속")
        if reasons.get(f):
            bits.append(reasons[f])
        out.append(f + (f"({'·'.join(bits)})" if bits else ""))
    return ", ".join(out)


def _stats_line(failed) -> str:
    """Step Summary 한 줄 — 로그 전문 없이 실행 상태를 본다."""
    st = _RUN_STATS
    t = st.get("timings") or {}
    return (f"수집실패 {_fail_label(failed, st.get('fail_streak') or {}) or '없음'} "
            f"· LLM {st.get('llm_calls', 0)}콜(사유 {st.get('llm_reasons') or '없음'}"
            f"{', 실패 ' + str(st.get('llm_failed')) + '·429 ' + str(st.get('llm_rate_limited')) if st.get('llm_failed') else ''}"
            f"{', 한도 소진으로 중단' if st.get('llm_blocked') else ''})"
            f"/캐시 {st.get('cache_hits', 0)}/상세실패 {len(st.get('detail_fetch_failed') or [])} "
            f"· 검토필요 {st.get('review_count', 0)} · 해시변동 {st.get('hash_changed', 0)}"
            f"{st.get('hash_changed_parts') or ''} "
            f"· 소요 {t.get('total_sec', '?')}s(목록 {t.get('list_sec', '?')}/상세 {t.get('detail_sec', '?')}"
            f"/정규화 {t.get('normalize_sec', '?')}/DB {t.get('sync_sec', '-')})")


def _write_summary(active, by_firm, failed, diff, note=""):
    """관측용 초소형 요약(JSON). 세션에서 로그 대신 이 파일만 읽으면 됨."""
    summary = {
        "run_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "trigger": TRIGGER_TYPE,
        "active": active,
        "by_firm": by_firm,
        "firms_failed": failed,
        "new": len(diff["new"]) if diff else None,
        "closed": len(diff["closed"]) if diff else None,
        "changed": len(diff["changed"]) if diff else None,
        "note": note,
        **_RUN_STATS,
    }
    pathlib.Path("data").mkdir(exist_ok=True)
    with open(SUMMARY_PATH, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(f"[요약] {summary}")


if __name__ == "__main__":
    main()
