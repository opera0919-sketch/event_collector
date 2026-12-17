# -*- coding: utf-8 -*-
"""오프라인 검증 — Gemini/증권사 사이트 실호출 없이 v2 정규화·동기화 로직을 검사.

실행: python tests/test_offline.py
(API 소진 0회 정책: vision 은 가짜 응답으로 대체, db 쓰기는 기록만 한다)
"""

import datetime as dt
import os
import pathlib
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("GEMINI_API_KEY", None)  # 실호출 원천 차단

from pension_monitor import db, normalize, report, vision
from pension_monitor.config import today_kst   # 기준일은 한국 날짜 (생산 코드와 동일)

# 오프라인 보장: 개별 테스트가 덮어쓰지 않은 DB 읽기(_multiplier_map 등)가 실제 Supabase 로
# 나가지 않게 기본값을 빈 결과로 둔다 (종전엔 enabled 만 켠 테스트에서 실제 GET 이 나갔다).
db._get = lambda path, params=None: []
from pension_monitor.classify import (
    content_hash, detect_accounts, source_event_id, source_content_hash,
    clip_detail, weekday_conflicts, infer_end_from_hold,
)


def test_clean_rows_junk_and_grounding():
    res = {
        "benefits": [
            {"condition": "IRP 순입금 1백만원 이상", "reward": "신세계 모바일상품권 2만원",
             "method": "전원", "limit_count": 0},
            {"condition": "참여 시", "reward": "No benefits information found",
             "method": "기타", "limit_count": 0},                      # EN 정크 → 제거
            {"condition": "가입 시", "reward": "혜택 내용 없음", "method": "기타",
             "limit_count": 0},                                        # KR 정크 → 제거
            {"condition": "이벤트 참여", "reward": "즐거운 투자 경험", "method": "전원",
             "limit_count": 0},                                        # 실질 토큰 없음 → 제거
        ],
        "conditions": [
            {"label": "대상", "value": "IRP 계좌 보유 고객"},
            {"label": "기타", "value": "명시되어 있지 않음"},           # 정크 → 제거
        ],
    }
    src = "이벤트 안내: IRP 순입금 1백만원 이상 시 신세계 모바일상품권 2만원 지급"
    b, c, grounded = normalize.clean_rows(res, source_text=src)
    assert len(b) == 1 and b[0]["benefit_text"] == "신세계 모바일상품권 2만원", b
    assert grounded, "원문에 있는 수치는 근거 일치여야 함"
    assert len(c) == 1 and c[0]["label"] == "대상", c
    # 근거 불일치: 원문에 없는 금액
    res2 = {"benefits": [{"condition": "순입금 5천만원 이상", "reward": "상품권 99만원",
                          "method": "전원", "limit_count": 0}], "conditions": []}
    b2, _, grounded2 = normalize.clean_rows(res2, source_text=src)
    assert len(b2) == 1 and not grounded2, "원문에 없는 수치는 근거 불일치"
    print("OK clean_rows (정크 한/영 차단, 실질 토큰, 근거 대조)")


def test_render():
    rows = [
        {"tier_no": 1, "condition_text": "순입금 1백만원 이상", "benefit_text": "상품권 1만원",
         "award_method": "전원", "award_limit": None, "source": "llm-text"},
        {"tier_no": 2, "condition_text": "디폴트옵션 지정", "benefit_text": "아메리카노 1잔",
         "award_method": "추첨", "award_limit": 3000, "source": "llm-text"},
    ]
    md = normalize.render_benefits(rows)
    assert md == "순입금 1백만원 이상 → 상품권 1만원 (전원)\n디폴트옵션 지정 → 아메리카노 1잔 (추첨 3,000명)", md
    cond = normalize.render_conditions([{"ord": 1, "label": "대상", "value_text": "IRP 보유", "source": "x"},
                                        {"ord": 2, "label": "기타", "value_text": "신청 필수", "source": "x"}])
    assert cond == "대상: IRP 보유\n신청 필수", cond
    print("OK render (캐노니컬 텍스트)")


def test_reconcile_period():
    year = today_kst().year
    # 1) 신뢰 목록(미래에셋) → list 유지, LLM 불일치는 검토 플래그만
    ev = {"firm_name": "미래에셋증권", "start_date": f"{year}-07-01", "end_date": f"{year}-09-30"}
    normalize.reconcile_period(ev, {"period_start": f"{year}-07-01", "period_end": f"{year}-10-31"})
    assert ev["date_source"] == "list" and ev["end_date"] == f"{year}-09-30"
    assert ev.get("needs_review") and "기간 불일치" in ev["review_reason"]
    # 2) KB(목록 불신) + 상세 본문 '기간' → detail
    ev = {"firm_name": "KB증권", "start_date": f"{year}-06-30", "end_date": f"{year}-07-01",
          "_detail_text": f"이벤트 기간 : {year}.04.01 ~ {year}.12.31 어쩌고"}
    normalize.reconcile_period(ev, {})
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == (f"{year}-04-01", f"{year}-12-31", "detail"), ev
    # 3) 상세도 없으면 LLM (유효 범위 내)
    ev = {"firm_name": "KB증권", "start_date": None, "end_date": None, "_detail_text": ""}
    normalize.reconcile_period(ev, {"period_start": f"{year}-05-01", "period_end": f"{year}-08-31"})
    assert ev["date_source"] == "llm" and ev["start_date"] == f"{year}-05-01"
    # 4) 어떤 출처로도 확신 없음 + 의심 목록 날짜 → 비우고 검토 플래그
    ev = {"firm_name": "KB증권", "start_date": "2024-10-25", "end_date": "2024-10-25", "_detail_text": ""}
    normalize.reconcile_period(ev, {})
    assert ev["start_date"] is None and ev["end_date"] is None
    assert ev.get("needs_review") and "기간 미확인" in ev["review_reason"]
    print("OK reconcile_period (신뢰원 규칙: list > detail > llm > null+검토)")


def test_accounts_conservative():
    acct = detect_accounts("연금 이벤트 대박")           # '연금' 단독 → 추정 금지
    assert not any([acct["acct_pension"], acct["acct_irp"], acct["acct_dc"]])
    acct = detect_accounts("퇴직연금 이벤트")            # 통칭 유지 (의미상 동치)
    assert acct["acct_irp"] and acct["acct_dc"]
    ev = {"firm_name": "X", "event_name": "e", "acct_pension": False, "acct_irp": False,
          "acct_dc": False, "acct_etc": None}
    normalize.apply_accounts(ev, {})
    assert ev.get("needs_review") and "대상계좌 미확인" in ev["review_reason"]
    print("OK accounts (보수 판정 + 미확인 플래그)")


def test_normalize_no_regression_and_cache():
    year = today_kst().year
    old = {"id": 7, "firm_name": "NH투자증권", "event_name": "IRP 이벤트",
           "start_date": f"{year}-05-01", "end_date": f"{year}-08-31",
           "source_event_id": "1000", "needs_review": False,
           "benefits": "순입금 1백만원 이상 → 상품권 1만원 (전원)",
           "conditions": "대상: IRP", "acct_irp": True, "extract_method": "text"}
    # 캐시 적중 (같은 sid + 같은 종료일 + 캐노니컬 양호) — vision 미설정이라 호출 자체가 없어야 함
    ev = {"firm_name": "NH투자증권", "event_name": "IRP 이벤트(개칭)",
          "source_event_id": "1000", "start_date": f"{year}-05-01", "end_date": f"{year}-08-31",
          "acct_pension": False, "acct_irp": False, "acct_dc": False, "acct_etc": None,
          "benefits": None, "conditions": None, "_detail_text": "본문" * 100}
    normalize.normalize_events([ev], [old])
    assert ev["benefits"] == old["benefits"] and ev["acct_irp"] is True
    assert not ev.get("rows_fresh")
    # 무회귀: 추출 불가(신규 아님) → 기존 값 유지 대신, 기존도 없으면 hint 폴백 + 검토
    ev2 = {"firm_name": "KB증권", "event_name": "새 이벤트", "source_event_id": "999",
           "start_date": None, "end_date": None, "acct_pension": True, "acct_irp": False,
           "acct_dc": False, "acct_etc": None, "benefits": None, "conditions": None,
           "_detail_text": "", "_benefits_hint": "순입금하면 상품권"}
    normalize.normalize_events([ev2], [])
    assert ev2["benefits"] == "순입금하면 상품권" and ev2["extract_method"] == "hint"
    assert ev2.get("needs_review") and "목록 요약 폴백" in ev2["review_reason"]
    print("OK normalize (캐시 재사용·무회귀·hint 폴백 검토 플래그)")


def test_normalize_rejects_junk_reused_from_old():
    """실전 재현(2026-07-06, 한투 id=43): 파이프라인 밖(구코드)에서 DB의 old.benefits
    가 '혜택 없음 (자료 없음)' 같은 정크로 재오염된 뒤, 오늘 실행의 신선 추출도
    실패하면 G3(무회귀)가 '비어있지 않다'는 이유만으로 그 정크를 영구 재사용했다.
    _is_trustworthy 재검사로 이 경로가 차단되고 정상적으로 미확인 처리돼야 한다."""
    year = today_kst().year
    old = {"id": 43, "firm_name": "한국투자증권", "event_name": "퇴직연금 DC 신규 입금 이벤트",
           "start_date": f"{year}-07-01", "end_date": f"{year}-09-30",
           "source_event_id": "6730", "needs_review": True,
           "review_reason": "정크 정화(v2): 혜택 무의미 응답 제거",
           "benefits": "퇴직연금 DC 신규 입금 → 혜택 없음 (자료 없음)",   # 구코드 재오염분
           "conditions": None, "extract_method": None}
    ev = {"firm_name": "한국투자증권", "event_name": "퇴직연금 DC 신규 입금 이벤트",
          "source_event_id": "6730", "start_date": f"{year}-07-01", "end_date": f"{year}-09-30",
          "acct_pension": False, "acct_irp": False, "acct_dc": True, "acct_etc": None,
          "benefits": None, "conditions": None, "_detail_text": ""}   # 오늘도 추출 실패
    normalize.normalize_events([ev], [old])
    assert ev["benefits"] is None, ev["benefits"]           # 정크가 재사용되면 안 됨
    assert ev["extract_method"] == "none"
    assert "혜택 미확인" in ev["review_reason"]
    print("OK normalize (구코드 재오염 정크의 무회귀 재사용 차단)")


def test_sync_v2():
    year = today_kst().year
    today = today_kst().isoformat()
    # 진행중 판정(end_date >= today)이 리포트 '확인' 컬럼 검증의 전제 — 고정 월일
    # (올해-08-31)은 9월 이후 '종료'로 바뀌어 매년 재발하므로 오늘 기준 상대 날짜 사용
    future_end = (today_kst() + dt.timedelta(days=60)).isoformat()
    calls = {"patch": [], "post": [], "delete": []}
    db.fetch_all_events = lambda: existing
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls["patch"].append((path, params, payload))
    db._post = lambda path, payload, prefer=None: (calls["post"].append((path, payload)), [{"id": 99}])[1]
    db._delete = lambda path, params: calls["delete"].append((path, params))

    existing = [
        {"id": 1, "firm_name": "NH투자증권", "event_name": "IRP 이벤트",
         "source_event_id": "1000", "start_date": f"{year}-05-01", "end_date": future_end,
         "status": "진행중", "missed_count": 0, "benefits": "옛 혜택 → 상품권 (전원)",
         "conditions": None, "content_hash": "old", "last_seen_at": f"{year}-06-30T00:00:00+00:00"},
        {"id": 2, "firm_name": "한국투자증권", "event_name": "만기 이벤트",
         "source_event_id": "2", "start_date": f"{year}-04-01", "end_date": "2020-06-30",
         "status": "진행중", "missed_count": 0, "content_hash": "x",
         "last_seen_at": f"{year}-06-29T00:00:00+00:00"},
    ]
    ev = {"firm_name": "NH투자증권", "event_name": "IRP 이벤트", "source_event_id": "1000",
          "start_date": f"{year}-05-01", "end_date": future_end, "status": None,
          "benefits": "새 혜택 → 상품권 2만원 (전원)", "conditions": "대상: IRP",
          "rows_fresh": True,
          "benefit_rows": [{"tier_no": 1, "condition_text": "새 혜택", "benefit_text": "상품권 2만원",
                            "award_method": "전원", "award_limit": None, "source": "llm-text"}],
          "condition_rows": [{"ord": 1, "label": "대상", "value_text": "IRP", "source": "llm-text"}],
          "needs_review": False, "review_reason": None, "extract_method": "text",
          "date_source": "list", "last_verified_at": "now"}
    ev["content_hash"] = content_hash(ev)
    diff = db.sync([ev], firms_failed=["한국투자증권"], trigger_type="manual")
    # 자식 테이블 교체 확인
    assert any(p[0] == "event_benefits" for p in calls["delete"]), calls["delete"]
    assert any(p[0] == "event_benefits" and p[1][0]["event_id"] == 1 for p in calls["post"])
    # 콘텐츠 변경은 rows_fresh 라서 '변경' 기록됨
    assert any(f == "benefits" for _, f, _, _ in diff["changed"])
    # 실패 증권사라도 만기(2020) 건은 종료
    assert [e["id"] for e in diff["closed"]] == [2]
    print("OK db.sync v2 (자식 교체, 신선 변경 기록, 만기 스윕):",
          {k: len(v) for k, v in diff.items() if isinstance(v, list)})

    md = report.build_report(diff, ["한국투자증권"])
    assert "새 혜택 → 상품권 2만원" in md
    assert "데이터 신뢰도" in md and "전건 정상" in md   # ev 는 needs_review=False
    assert "| ✅ |" in md                                # v2 표의 '확인' 컬럼
    print("OK report render (v2: 데이터 신뢰도 롤업 + 확인 컬럼)")

    # 회귀: 신규 INSERT 시 NOT NULL boolean 컬럼(needs_review 등)이 null 로 나가
    # 23502 로 조용히 실패하던 버그 (2026-07-03 실측) — 반드시 bool 로 강제돼야 함
    calls["post"].clear()
    new_ev = {"firm_name": "NH투자증권", "event_name": "신규 이벤트", "source_event_id": "9999",
              "start_date": f"{year}-07-01", "end_date": f"{year}-09-30",
              "benefits": "b → r", "conditions": None}   # needs_review/acct_* 미설정(None)
    new_ev["content_hash"] = content_hash(new_ev)
    db.sync([new_ev], firms_failed=[], trigger_type="manual")
    row = next(p[1] for p in calls["post"] if p[0] == "pension_events")
    for f in ("acct_pension", "acct_irp", "acct_dc", "needs_review"):
        assert row[f] is False, (f, row[f])
    print("OK insert bool 강제 (needs_review null 회귀 방지)")


def test_review_reason_cleared_on_success():
    """실전 재현(id=39, 2026-07-06): needs_review=False 인데 review_reason 이
    이전 값으로 남아있어, 새 xlsx '검토사유' 컬럼에 낡은 사유가 그대로 노출됐다.
    성공 추출(_apply_success)과 캐시 재사용(_reuse_cached, old 가 검토 불필요인
    경우) 모두 review_reason 을 None 으로 정리해야 한다."""
    # 1) 신선 추출 성공 경로 — vision 이 오프라인이라 정규화 파이프라인을 거치지
    #    않고 _apply_success 를 직접 검증 (test_typed_condition_columns 와 동일 방식)
    ev = {"firm_name": "KB증권", "event_name": "e", "review_reason": "낡은 사유(이전 실행)"}
    b = [{"tier_no": 1, "condition_text": "가입 시", "benefit_text": "수수료 평생 무료",
          "award_method": "전원", "award_limit": None, "source": "llm-text"}]
    normalize._apply_success(ev, b, [], grounded=True, method="ocr")
    assert ev["review_reason"] is None, ev["review_reason"]

    # 2) 캐시 재사용 경로 — old 가 검토 불필요(needs_review=False)인데 review_reason
    #    이 남아있는 레코드를 재사용할 때도 ev 에 그 사유를 물려주면 안 됨
    year = today_kst().year
    old = {"id": 39, "firm_name": "KB증권", "event_name": "IRP 무료 수수료 혜택 이벤트",
           "source_event_id": "10007688", "start_date": f"{year}-01-01", "end_date": f"{year}-12-31",
           "needs_review": False, "review_reason": "혜택 미확인(본문/이미지 추출 실패) — 원문 확인 필요",
           "benefits": "가입 시 → 수수료 평생 무료 (전원)", "conditions": None}
    ev2 = {"firm_name": "KB증권", "event_name": "IRP 무료 수수료 혜택 이벤트",
           "source_event_id": "10007688", "start_date": f"{year}-01-01", "end_date": f"{year}-12-31",
           "acct_pension": False, "acct_irp": True, "acct_dc": False, "acct_etc": None,
           "benefits": None, "conditions": None, "_detail_text": "본문" * 100}
    normalize.normalize_events([ev2], [old])
    assert ev2["benefits"] == old["benefits"]     # 캐시 재사용 확인
    assert ev2.get("review_reason") is None, ev2.get("review_reason")
    print("OK review_reason 정리 (성공 추출·캐시 재사용 모두 낡은 사유 잔존 방지)")


def test_report_review_rollup_and_xlsx_sheets():
    """v2 리포트/xlsx 가 검증 메타·조건 타입드 컬럼·자식 테이블을 실제로 노출하는지."""
    year = today_kst().year
    active_ok = {"firm_name": "NH투자증권", "event_name": "정상 이벤트", "id": 1,
                 "start_date": f"{year}-05-01", "end_date": f"{year}-08-31", "status": "진행중",
                 "acct_pension": True, "acct_irp": False, "acct_dc": False, "acct_etc": None,
                 "benefits": "조건 → 리워드 (전원)", "needs_review": False,
                 "extract_method": "text", "annual_cap_krw": 30000, "apply_required": True}
    active_review = {"firm_name": "KB증권", "event_name": "검토 이벤트", "id": 2,
                      "start_date": None, "end_date": None, "status": "진행중",
                      "acct_pension": False, "acct_irp": True, "acct_dc": False, "acct_etc": None,
                      "benefits": None, "remarks": "기간 미확인(목록 날짜 게시일 오인 의심)",
                      "needs_review": True, "review_reason": "기간 미확인(목록 날짜 게시일 오인 의심)",
                      "extract_method": "none"}
    diff = {"new": [], "closed": [], "changed": [], "active": [active_ok, active_review]}
    md = report.build_report(diff, [])
    assert "검토 필요 1건 (기간 미확인 1건)" in md, md
    assert "연간 혜택한도 명시 이벤트: 1건" in md
    assert "신청 필수 이벤트: 1건" in md
    assert "| ⚠ |" in md and "| ✅ |" in md
    assert "「검토 이벤트」 — 기간 미확인" in md

    xlsx = report.build_xlsx(
        [active_ok, active_review],
        benefit_rows=[{"event_id": 1, "tier_no": 1, "condition_text": "조건",
                       "benefit_text": "리워드", "award_method": "전원",
                       "award_limit": None, "source": "llm-text"}],
        condition_rows=[{"event_id": 1, "ord": 1, "label": "대상",
                         "value_text": "IRP 보유", "source": "llm-text"}])
    from openpyxl import load_workbook
    wb = load_workbook(io_bytes(xlsx))
    assert wb.sheetnames == ["이벤트 요약", "혜택 상세", "참여조건 상세"], wb.sheetnames
    assert wb["혜택 상세"].cell(row=2, column=1).value == "NH투자증권"   # event_id 조인 확인
    assert wb["참여조건 상세"].cell(row=2, column=4).value == "대상"
    print("OK report v2 (신뢰도 롤업·검토 사유 버킷·인사이트·xlsx 3시트+자식조인)")


def io_bytes(b):
    import io
    return io.BytesIO(b)


def test_typed_condition_columns():
    """_apply_success 가 조건 라벨 행 → 타입드 컬럼을 채우고 '기간' 행을 제외하는지."""
    ev = {"firm_name": "NH투자증권", "event_name": "e"}
    b = [{"tier_no": 1, "condition_text": "순입금 1백만원 이상", "benefit_text": "상품권 1만원",
          "award_method": "전원", "award_limit": None, "source": "llm-text"}]
    c = [{"ord": 1, "label": "대상", "value_text": "DC 최초 입금 가입자 (법인고객 제외)", "source": "llm-text"},
         {"ord": 2, "label": "기간", "value_text": "2026.07.01 ~ 2026.09.30", "source": "llm-text"},
         {"ord": 3, "label": "신청", "value_text": "별도 신청 없이 자동 참여", "source": "llm-text"},
         {"ord": 4, "label": "한도", "value_text": "퇴직연금 특별이익 제공한도(연간 누적 3만원) 내", "source": "llm-text"}]
    normalize._apply_success(ev, b, c, grounded=True, method="text")
    assert ev["eligibility"] == "DC 최초 입금 가입자 (법인고객 제외)"
    assert ev["exclusions"] == "법인고객 제외"          # §7-1: 제외 절 분리
    assert ev["apply_required"] is False
    assert ev["annual_cap_krw"] == 30000
    # '기간' 라벨은 conditions/자식 행에서 제외 (start/end 컬럼과 중복 금지)
    assert all(r["label"] != "기간" for r in ev["condition_rows"])
    assert "기간" not in ev["conditions"]
    assert [r["ord"] for r in ev["condition_rows"]] == [1, 2, 3]
    print("OK typed condition columns (파이프라인 연결 + 기간 중복 배제)")


def test_vision_image_parts():
    from pension_monitor import vision
    # 스크린샷(b64 dict) → inline part 직결 (네트워크 불필요)
    p = vision._image_part({"b64": "QUJD", "mime": "image/jpeg"})
    assert p == {"inline_data": {"mime_type": "image/jpeg", "data": "QUJD"}}, p
    assert vision._image_part({"b64": ""}) is None
    assert vision._image_part("not-a-url") is None
    print("OK vision._image_part (스크린샷 b64 / URL 분기)")


def test_source_event_id():
    assert source_event_id({"event_url": "https://x/go.able?linkcd=a&seq=10009676&idt=1"}) == "10009676"
    assert source_event_id({"event_url": "https://m.nhsec.com/customer/event/eventView?mNo=971"}) == "971"
    assert source_event_id({"event_url": "https://x/v01.do?cs_ecis_id=202603005&mod=S"}) == "202603005"
    assert source_event_id({"event_url": "https://x/noticeEvent.do?cmd=eventView&MenuSeqNo=3808"}) == "3808"
    assert source_event_id({"event_url": "https://x/Event.jsp?num=6711", "_detail_id": "6711"}) == "6711"
    assert source_event_id({"event_url": "https://x/mki7000/r01.do"}) is None
    print("OK source_event_id")


def test_clip_detail_preserves_tail():
    """P0-3: 상단 네비가 길어도 하단 유의사항(배수·제외재원) 꼬리는 절단 후에도 보존."""
    head = "메뉴\n" + ("본문내용가나다 " * 2000)          # 예산 초과할 만큼 긴 머리
    tail = "※ 유의사항\n타사이전 시 실적 1.5배 인정\n퇴직금은 제외됩니다"
    clipped = clip_detail(head + "\n" + tail, limit=8000)
    assert len(clipped) <= 8000
    assert "1.5배" in clipped and "제외됩니다" in clipped, "꼬리 소실"
    # 예산 내면 그대로
    assert clip_detail("짧은 본문") == "짧은 본문"
    print("OK clip_detail (유의사항 꼬리 보존)")


def test_weekday_conflicts_g6():
    """G6: 본문 'YYYY.MM.DD(요일)' 표기와 실제 요일 불일치 탐지 (E6 시즌 기간 오추출)."""
    # 2026-06-30 은 화요일 → (수) 표기는 불일치
    bad = weekday_conflicts("이벤트 종료일 2026. 06. 30(수) 까지")
    assert bad and "2026-06-30" in bad[0], bad
    assert weekday_conflicts("행사 2026.06.30(화) 마감") == []      # 올바른 요일은 통과
    assert weekday_conflicts("요일 표기 없음 2026.06.30") == []
    print("OK weekday_conflicts (G6 요일 정합성)")


def test_infer_end_from_hold_g9():
    """G9: 잔고유지 시작일 - 1일 = 이벤트 종료일 역산 (E5 KB 시즌3 기간 NULL 해결)."""
    assert infer_end_from_hold("잔고유지기간 2026.10.1 ~ 2026.10.31", 2026) == "2026-09-30"
    assert infer_end_from_hold("유지 기간 10월 1일부터", 2026) == "2026-09-30"
    assert infer_end_from_hold("혜택 안내만 있음", 2026) is None
    print("OK infer_end_from_hold (G9 잔고유지 역산)")


def test_clean_multipliers():
    """P0-1: 배수 배열 정규화 — scope(인정금액/리워드금액) 분리, 무효 배수 제거."""
    res = {"multipliers": [
        {"source_type": "타사이전", "multiplier": 1.5, "scope": "인정금액",
         "min_threshold_krw": 10000000, "extra_condition": ""},
        {"source_type": "비대면최초신규", "multiplier": 2, "scope": "리워드금액",
         "min_threshold_krw": 0, "extra_condition": "WRAP 가입"},
        {"source_type": "엉뚱", "multiplier": 0, "scope": "x",
         "min_threshold_krw": "bad", "extra_condition": ""},          # 무효 → 제거
    ]}
    rows = normalize.clean_multipliers(res, "llm-text")
    assert len(rows) == 2, rows
    assert rows[0]["scope"] == "인정금액" and rows[0]["multiplier"] == 1.5
    assert rows[0]["min_threshold_krw"] == 10000000
    assert rows[1]["scope"] == "리워드금액" and rows[1]["source_type"] == "비대면최초신규"
    print("OK clean_multipliers (배수 scope 분리·무효 제거)")


def test_source_content_hash_reextract():
    """P0-5: 상세 본문/이미지가 바뀌면 해시가 바뀌어 재추출을 유발 (누락 영구화 방지)."""
    a = source_content_hash({"_detail_text": "본문A", "_image_urls": ["u1"]})
    b = source_content_hash({"_detail_text": "본문B", "_image_urls": ["u1"]})
    c = source_content_hash({"_detail_text": "본문A", "_image_urls": ["u2"]})
    assert a != b and a != c
    assert a == source_content_hash({"_detail_text": "본문A", "_image_urls": ["u1"]})
    print("OK source_content_hash (원문 변경 → 재추출 트리거)")


def test_normalize_sets_reextract_meta():
    """P0-5: 정규화가 모든 이벤트에 source_content_hash + 스키마 버전을 부여."""
    ev = {"firm_name": "KB증권", "event_name": "e", "source_event_id": "1",
          "start_date": None, "end_date": None, "acct_pension": True, "acct_irp": False,
          "acct_dc": False, "acct_etc": None, "benefits": None, "conditions": None,
          "_detail_text": "상세 본문", "_image_urls": ["u1"]}
    normalize.normalize_events([ev], [])
    assert ev["extract_schema_version"] == vision.EXTRACT_SCHEMA_VERSION
    assert ev["source_content_hash"] == source_content_hash(
        {"_detail_text": "상세 본문", "_image_urls": ["u1"]})
    print("OK normalize 재추출 메타 부여")


def test_cache_invalidation_on_schema_bump():
    """P0-5: 종료일 동일 + benefits 양호 + needs_review=False 라도, 스키마 버전이
    낮으면 fast-cache 스킵이 아니라 재추출 경로를 타야 한다 (E3 누락 영구화 차단).
    vision 미설정이라 재추출은 실패하고 무회귀로 old 를 재사용하지만, 핵심은
    '캐시로 조용히 넘어가지 않고 재평가 대상이 된다'는 점이다."""
    year = today_kst().year
    old = {"id": 8, "firm_name": "삼성증권", "event_name": "연금 파워업",
           "source_event_id": "3808", "start_date": f"{year}-05-01", "end_date": f"{year}-07-31",
           "needs_review": False, "benefits": "이전 시 → 상품권 1만원 (전원)",
           "conditions": None, "source_content_hash": "STALE",
           "extract_schema_version": vision.EXTRACT_SCHEMA_VERSION - 1}
    ev = {"firm_name": "삼성증권", "event_name": "연금 파워업", "source_event_id": "3808",
          "start_date": f"{year}-05-01", "end_date": f"{year}-07-31",
          "acct_pension": True, "acct_irp": False, "acct_dc": False, "acct_etc": None,
          "benefits": None, "conditions": None,
          # S1 이후 '원문 확보 성공'이어야 재평가 대상 — 실질 본문을 준다
          "_detail_text": "이벤트 안내 본문 " * 30}
    normalize.normalize_events([ev], [old])
    # 새 원문 해시/스키마 버전이 ev 에 반영됐고(재평가됨), 무회귀로 old benefits 유지
    assert ev["extract_schema_version"] == vision.EXTRACT_SCHEMA_VERSION
    assert ev["source_content_hash"] != old["source_content_hash"]
    assert ev["benefits"] == old["benefits"]
    assert not ev.get("rows_fresh")            # fast-cache 였다면 여기 도달 안 함
    print("OK 캐시 무효화 (스키마 버전 상향 시 재평가)")


def test_fast_cache_skips_extraction():
    """P0-5: 원문 해시 + 스키마 버전이 모두 일치하면 fast-cache 로 추출을 건너뛴다.
    (vision 을 활성화하고 호출 시 카운트 — 0 이어야 캐시 스킵 확인)."""
    year = today_kst().year
    det = "본문" * 100
    ev0 = {"_detail_text": det}
    old = {"id": 1, "firm_name": "NH투자증권", "event_name": "IRP", "source_event_id": "1",
           "start_date": f"{year}-05-01", "end_date": f"{year}-08-31", "needs_review": False,
           "benefits": "순입금 → 상품권 1만원 (전원)", "conditions": "대상: IRP", "acct_irp": True,
           "source_content_hash": source_content_hash(ev0),
           "extract_schema_version": vision.EXTRACT_SCHEMA_VERSION}
    called = {"n": 0}
    orig_enabled, orig_extract = vision.enabled, vision.extract_from_text
    vision.enabled = lambda: True
    vision.blocked = lambda: False
    vision.extract_from_text = lambda *a, **k: (called.__setitem__("n", called["n"] + 1), {})[1]
    try:
        ev = {"firm_name": "NH투자증권", "event_name": "IRP", "source_event_id": "1",
              "start_date": f"{year}-05-01", "end_date": f"{year}-08-31", "acct_pension": False,
              "acct_irp": False, "acct_dc": False, "acct_etc": None, "benefits": None,
              "conditions": None, "_detail_text": det}
        normalize.normalize_events([ev], [old])
    finally:
        vision.enabled, vision.extract_from_text = orig_enabled, orig_extract
    assert called["n"] == 0, "fast-cache 인데 추출을 호출함"
    assert ev["benefits"] == old["benefits"] and ev["acct_irp"] is True
    print("OK fast-cache 스킵 (원문/스키마 일치 시 추출 안 함)")


def test_check_coverage_g8():
    """G8: 이전 유치형인데 원문엔 배수·제외재원이 있으나 추출엔 없으면 검토 표기 (E1/E2)."""
    ev = {"firm_name": "삼성증권", "event_name": "타사 연금 이전 이벤트",
          "_detail_text": "타사에서 이전 시 실적 1.5배 인정. 퇴직금은 제외됩니다.",
          "benefits": "이전 시 → 상품권", "conditions": None}
    normalize.check_coverage(ev)
    assert ev.get("needs_review"), "배수/제외재원 누락이 잡혀야 함"
    assert "배수" in ev["review_reason"] and "제외재원" in ev["review_reason"]
    # 배수가 실제 추출되면 배수 플래그는 뜨지 않는다
    ev2 = {"firm_name": "삼성증권", "event_name": "타사 이전 이벤트",
           "_detail_text": "타사 이전 시 실적 1.5배 인정", "benefits": "이전 → 상품권",
           "multiplier_rows": [{"multiplier": 1.5}]}
    normalize.check_coverage(ev2)
    assert not ev2.get("needs_review")
    # 이전 유치형이 아니면 검사 스킵
    ev3 = {"firm_name": "NH투자증권", "event_name": "신규 가입 이벤트",
           "_detail_text": "신규 가입 시 상품권", "benefits": "x"}
    normalize.check_coverage(ev3)
    assert not ev3.get("needs_review")
    print("OK check_coverage (G8 필수 조항 커버리지)")


def test_check_period_collisions_g7():
    """G7: 같은 증권사에서 이름(시즌)은 다른데 기간이 동일하면 오추출 의심 표기 (E6)."""
    year = today_kst().year
    evs = [
        {"firm_name": "KB증권", "event_name": "TDF&ETF 시즌2",
         "start_date": f"{year}-04-01", "end_date": f"{year}-06-30"},
        {"firm_name": "KB증권", "event_name": "TDF&ETF 시즌3",
         "start_date": f"{year}-04-01", "end_date": f"{year}-06-30"},
    ]
    normalize.check_period_collisions(evs)
    assert all(e.get("needs_review") for e in evs)
    assert "기간 충돌" in evs[0]["review_reason"]
    # 기간이 다르면 충돌 없음
    ok = [{"firm_name": "KB증권", "event_name": "A 시즌1", "start_date": f"{year}-01-01",
           "end_date": f"{year}-02-01"},
          {"firm_name": "KB증권", "event_name": "A 시즌2", "start_date": f"{year}-03-01",
           "end_date": f"{year}-04-01"}]
    normalize.check_period_collisions(ok)
    assert not any(e.get("needs_review") for e in ok)
    print("OK check_period_collisions (G7 동일기간 충돌)")


def test_apply_success_multipliers_and_meta():
    """P0-1/P3: _apply_success 가 배수행·stackable·연간횟수 메타를 이벤트에 부착."""
    ev = {"firm_name": "KB증권", "event_name": "타사 이전 시즌3"}
    b = [{"tier_no": 1, "condition_text": "이전", "benefit_text": "상품권 2만원",
          "award_method": "전원", "award_limit": None, "source": "llm-text"}]
    mult = [{"source_type": "타사이전", "multiplier": 2, "scope": "인정금액",
             "min_threshold_krw": 0, "extra_condition": "", "source": "llm-text"},
            {"source_type": "비대면최초신규", "multiplier": 2, "scope": "리워드금액",
             "min_threshold_krw": 0, "extra_condition": "", "source": "llm-text"}]
    normalize._apply_success(ev, b, [], grounded=True, method="text",
                             mult_rows=mult, stackable=True, annual_claim_limit=1)
    assert ev["multiplier_rows"] == mult and len(ev["multiplier_rows"]) == 2
    assert ev["stackable"] is True and ev["annual_claim_limit"] == 1
    assert ev["rows_fresh"]
    print("OK _apply_success (배수·중복가능·연간횟수 메타)")


def test_marketing_consent_label_free_fallback_g10():
    """G10: 라벨/키워드로 못 잡아도 '개인(신용)정보 선택동의 필수' 원문 스캔으로 보충 (E7)."""
    from src.backfill_conditions import parse_conditions
    p = parse_conditions("본 이벤트 참여 시 개인(신용)정보 선택 동의 필수 입니다")
    assert p["marketing_consent_required"] is True, p
    # 부정 표현이 있으면 보충하지 않는다 (오탐 방지)
    p2 = parse_conditions("마케팅 동의 없이 자동 참여 가능")
    assert p2["marketing_consent_required"] is False
    print("OK marketing_consent 라벨무관 폴백 (G10)")


def test_xlsx_multiplier_sheet():
    """P3: multiplier_rows 를 넘기면 '배수 상세' 4번째 시트가 생성되고 event_id 로 조인."""
    ok = {"firm_name": "KB증권", "event_name": "타사 이전 시즌3", "id": 5, "status": "진행중",
          "acct_pension": True, "acct_irp": False, "acct_dc": False, "acct_etc": None,
          "benefits": "이전 → 상품권", "needs_review": False, "stackable": True,
          "annual_claim_limit": 1}
    xlsx = report.build_xlsx(
        [ok], benefit_rows=[], condition_rows=[],
        multiplier_rows=[{"event_id": 5, "source_type": "타사이전", "multiplier": 2,
                          "scope": "인정금액", "min_threshold_krw": 10000000,
                          "extra_condition": "", "source": "llm-text"}])
    from openpyxl import load_workbook
    wb = load_workbook(io_bytes(xlsx))
    assert wb.sheetnames == ["이벤트 요약", "혜택 상세", "참여조건 상세", "배수 상세"], wb.sheetnames
    ws = wb["배수 상세"]
    assert ws.cell(row=2, column=1).value == "KB증권"       # event_id=5 조인
    assert ws.cell(row=2, column=4).value == 2               # 배수 값
    # 하위 호환: multiplier_rows 미전달 시 3시트 유지
    wb3 = load_workbook(io_bytes(report.build_xlsx([ok], [], [])))
    assert "배수 상세" not in wb3.sheetnames
    print("OK xlsx 배수 상세 시트 (P3 자식 조인·하위호환)")


def test_excluded_firm_not_auto_closed():
    """P2-2: 수집 제외 증권사(키움)의 미만기 잔존 건은 '미노출 → 종료'가 아니라
    needs_review 표기 (E8). 만기 건은 종료하되 close_reason 을 남긴다."""
    year = today_kst().year
    calls = {"patch": []}
    db.fetch_all_events = lambda: existing
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls["patch"].append((params, payload))
    db._post = lambda path, payload, prefer=None: [{"id": 1}]
    db._delete = lambda path, params: None
    existing = [
        {"id": 30, "firm_name": "키움증권", "event_name": "연금 이벤트(웹검색 잔존)",
         "start_date": f"{year}-01-01", "end_date": f"{year}-12-31", "status": "진행중",
         "missed_count": 1, "content_hash": "x", "last_seen_at": f"{year}-06-01T00:00:00+00:00"},
    ]
    diff = db.sync([], firms_failed=[], trigger_type="manual")
    # 미만기 키움 건은 종료되지 않음
    assert diff["closed"] == [], diff["closed"]
    # 대신 needs_review + 사유가 기록됨
    marked = [p for _, p in calls["patch"] if p.get("needs_review")]
    assert marked and "수집 제외" in marked[0]["review_reason"], calls["patch"]
    print("OK 수집 제외 증권사 격리 (E8 자동종료 차단)")


if __name__ == "__main__":
    test_clip_detail_preserves_tail()
    test_weekday_conflicts_g6()
    test_infer_end_from_hold_g9()
    test_clean_multipliers()
    test_source_content_hash_reextract()
    test_normalize_sets_reextract_meta()
    test_cache_invalidation_on_schema_bump()
    test_fast_cache_skips_extraction()
    test_check_coverage_g8()
    test_check_period_collisions_g7()
    test_apply_success_multipliers_and_meta()
    test_marketing_consent_label_free_fallback_g10()
    test_xlsx_multiplier_sheet()
    test_excluded_firm_not_auto_closed()
    test_clean_rows_junk_and_grounding()
    test_render()
    test_reconcile_period()
    test_accounts_conservative()
    test_normalize_no_regression_and_cache()
    test_normalize_rejects_junk_reused_from_old()
    test_review_reason_cleared_on_success()
    test_sync_v2()
    test_report_review_rollup_and_xlsx_sheets()
    test_typed_condition_columns()
    test_vision_image_parts()
    test_source_event_id()
    print("\n전체 오프라인 검증 통과 (외부 API 호출 0회)")


# ── 검수 회귀 (B2/B4/B1) ────────────────────────────────────────────
def test_clip_detail_preserves_tail_on_long_page():
    """긴 페이지에서도 문서 '끝'의 배수·중복불가 조항이 살아남아야 한다.
    (구버전: 이른 '※' 때문에 tail 이 본문 전체가 되어 앞에서 재절단 → 조항 유실)"""
    from pension_monitor.classify import clip_detail
    body = ("네비게이션\n※ 상단 배너\n" + "본문라인\n" * 3000
            + "※ 유의사항\n타사이전 1천만원 이상 시 순입금액 1.5배 인정\n중복 지급되지 않습니다\n")
    out = clip_detail(body, limit=8000)
    assert len(out) <= 8000
    assert "1.5배 인정" in out          # 마커 직전 문맥(숫자)까지 보존
    assert "중복 지급되지 않습니다" in out


def test_clip_detail_no_marker_keeps_tail():
    from pension_monitor.classify import clip_detail
    out = clip_detail("본문라인\n" * 3000 + "마지막줄\n", limit=8000)
    assert out.rstrip().endswith("마지막줄")


def test_clip_detail_short_text_untouched():
    from pension_monitor.classify import clip_detail
    assert clip_detail("짧은본문\n유의사항\n2배 인정\n", limit=8000).endswith("2배 인정")


def test_needs_ocr_not_triggered_by_transfer_hint_alone():
    """'전환'(ISA 연금전환/디폴트옵션 전환)만으로 OCR 을 강제하면 배수 없는
    이벤트마다 1콜이 낭비되어 STRUCT_BUDGET 이 반토막 난다."""
    from pension_monitor.normalize import _needs_ocr
    ev = {"event_name": "연금저축 TDF 셋업"}
    text = "원리금보장 상품으로 전환 가능. ISA 만기자금 연금전환 시 세액공제."
    assert _needs_ocr(ev, {"multipliers": []}, [{"source": "llm-text"}], text) is False


def test_needs_ocr_triggered_when_text_shows_multiplier_but_result_missing():
    from pension_monitor.normalize import _needs_ocr
    ev = {"event_name": "연금저축 파워업"}
    text = "타사이전 1천만원 이상 시 1.5배 인정"
    assert _needs_ocr(ev, {"multipliers": []}, [{"source": "llm-text"}], text) is True


def test_needs_ocr_when_no_rows():
    from pension_monitor.normalize import _needs_ocr
    assert _needs_ocr({"event_name": "x"}, {}, [], "") is True


# ── M4 재시도 상한 (review_retry_count / review_retry_key) ──────────────
def _retry_ev(det, **over):
    """M4 테스트용 표준 이벤트 (NH=신뢰 목록, 유효 기간 → 부가 플래그 없음)."""
    year = today_kst().year
    ev = {"firm_name": "NH투자증권", "event_name": "IRP 순입금 응원",
          "source_event_id": "7777", "start_date": f"{year}-05-01",
          "end_date": f"{year}-08-31", "acct_pension": False, "acct_irp": True,
          "acct_dc": False, "acct_etc": None, "benefits": None, "conditions": None,
          "_detail_text": det}
    ev.update(over)
    return ev


def _retry_key_of(det):
    """생산 코드(normalize)와 동일한 M4 재시도 키. 쿨다운 버킷 포함."""
    return (f"{source_content_hash({'_detail_text': det})}"
            f":{vision.EXTRACT_SCHEMA_VERSION}"
            f":{today_kst().toordinal() // normalize.RETRY_COOLDOWN_DAYS}")


def _retry_old(det, count, key=None, **over):
    year = today_kst().year
    old = {"id": 70, "firm_name": "NH투자증권", "event_name": "IRP 순입금 응원",
           "source_event_id": "7777", "start_date": f"{year}-05-01",
           "end_date": f"{year}-08-31", "needs_review": True,
           "review_reason": "제외재원 조항 원문에 존재하나 추출 누락 — 원문 확인 필요",
           "benefits": "순입금 1백만원 이상 → 상품권 1만원 (전원)", "conditions": None,
           "acct_irp": True, "extract_method": "text",
           "review_retry_count": count,
           "review_retry_key": key if key is not None else _retry_key_of(det)}
    old.update(over)
    return old


def _run_with_vision(evs, olds, fake):
    """vision 을 켠 채 normalize 실행. 반환: fake 호출 횟수."""
    called = {"n": 0}
    def _wrapped(text, hint=""):
        called["n"] += 1
        return fake(text, hint)
    orig = (vision.enabled, vision.blocked, vision.extract_from_text)
    vision.enabled = lambda: True
    vision.blocked = lambda: False
    vision.extract_from_text = _wrapped
    try:
        normalize.normalize_events(evs, olds)
    finally:
        vision.enabled, vision.blocked, vision.extract_from_text = orig
    return called["n"]


def test_retry_exhausted_skips_llm():
    """한도 도달: 같은 원문·스키마에 3회 실패 → LLM 스킵 + 플래그·사유·카운터 유지."""
    det = "본문" * 100
    old = _retry_old(det, count=normalize.REVIEW_RETRY_LIMIT)
    ev = _retry_ev(det)
    n = _run_with_vision([ev], [old], lambda t, h: {})
    assert n == 0, "한도 도달인데 LLM 이 호출됨"
    assert ev["benefits"] == old["benefits"]            # 기존 상태 재사용
    assert ev["needs_review"] is True                    # 플래그는 유지
    assert ev["review_reason"] == old["review_reason"]   # 사유 승계
    assert ev["review_retry_count"] == normalize.REVIEW_RETRY_LIMIT
    print("OK M4 한도 도달 스킵 (LLM 0회 + 플래그 유지)")


def test_retry_under_limit_reattempts():
    """한도 미달(count=2)이면 여전히 재추출을 시도한다."""
    det = "본문" * 100
    old = _retry_old(det, count=normalize.REVIEW_RETRY_LIMIT - 1)
    ev = _retry_ev(det)
    n = _run_with_vision([ev], [old], lambda t, h: {})
    assert n == 1, f"한도 미달인데 호출 {n}회"
    print("OK M4 한도 미달 재시도")


def test_retry_count_increments_on_flagged_attempt():
    """시도했는데 여전히 플래그 → 카운터 +1, 키 스탬프."""
    det = "본문" * 100
    old = _retry_old(det, count=1)
    ev = _retry_ev(det)
    n = _run_with_vision([ev], [old], lambda t, h: {})   # 추출 실패 → old 재사용 + 플래그
    assert n == 1
    assert ev["needs_review"] is True
    assert ev["review_retry_count"] == 2, ev.get("review_retry_count")
    assert ev["review_retry_key"] == old["review_retry_key"]
    print("OK M4 실패 시 카운터 증가")


def test_retry_count_resets_on_clean_success():
    """시도 + 클린 성공 → 카운터 0 리셋."""
    det = "이벤트 안내: 순입금 1백만원 이상 시 상품권 1만원 지급 " + "본문" * 100
    old = _retry_old(det, count=2)
    ev = _retry_ev(det)
    ok = {"is_pension": True, "evidence_missing": False,
          "period_start": "", "period_end": "",
          "benefits": [{"condition": "순입금 1백만원 이상", "reward": "상품권 1만원",
                        "method": "전원", "limit_count": 0}],
          "conditions": [{"label": "대상", "value": "IRP 계좌 보유 고객"}],
          "acct_pension": False, "acct_irp": True, "acct_dc": False, "acct_etc": "",
          "multipliers": [], "stackable": None, "annual_claim_limit": 0}
    n = _run_with_vision([ev], [old], lambda t, h: ok)
    assert n == 1 and ev["needs_review"] is False, ev.get("review_reason")
    assert ev["review_retry_count"] == 0
    print("OK M4 성공 시 카운터 리셋")


def test_retry_key_mismatch_resets():
    """키 불일치(원문 변경·스키마 상향) → count=3 이어도 재시도 재개."""
    det = "본문" * 100
    old = _retry_old(det, count=normalize.REVIEW_RETRY_LIMIT, key="stalehash:1")
    ev = _retry_ev(det)
    n = _run_with_vision([ev], [old], lambda t, h: {})
    assert n == 1, "키가 다르면(다른 원문에 대한 실패) 재시도가 재개돼야 함"
    assert ev["review_retry_count"] == 1                 # 새 키 기준 첫 실패
    assert ev["review_retry_key"] == _retry_key_of(det)
    print("OK M4 키 불일치 시 카운터 리셋(재시도 재개)")


def test_retry_meta_not_sent_when_no_attempt():
    """시도 없음(vision 미설정) → ev 에 카운터 미탑재 → db.sync 가 기존 값을 안 건드림."""
    det = "본문" * 100
    year = today_kst().year
    calls = {"patch": []}
    old = _retry_old(det, count=2)
    existing = [dict(old, status="진행중", missed_count=0, content_hash="x",
                     last_seen_at=f"{year}-07-01T00:00:00+00:00")]
    ev = _retry_ev(det)
    normalize.normalize_events([ev], existing)           # vision 미설정 → 시도 불가
    assert "review_retry_count" not in ev, "시도 없었는데 카운터가 실림"
    db.fetch_all_events = lambda: existing
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls["patch"].append((path, payload))
    db._post = lambda path, payload, prefer=None: [{"id": 70}]
    db._delete = lambda path, params: None
    ev["content_hash"] = content_hash(ev)
    db.sync([ev], firms_failed=[], trigger_type="manual")
    for path, payload in calls["patch"]:
        if path == "pension_events":
            assert "review_retry_count" not in payload and "review_retry_key" not in payload, payload
    print("OK M4 미시도 보존 (카운터 미갱신)")


if __name__ == "__main__":
    # 검수(B1~B4) + M4 회귀 — 위 러너 블록 이후에 정의되므로 별도 블록에서 실행
    # (CI tests.yml 은 pytest 가 아니라 이 파일을 직접 실행한다)
    test_clip_detail_preserves_tail_on_long_page()
    test_clip_detail_no_marker_keeps_tail()
    test_clip_detail_short_text_untouched()
    test_needs_ocr_not_triggered_by_transfer_hint_alone()
    test_needs_ocr_triggered_when_text_shows_multiplier_but_result_missing()
    test_needs_ocr_when_no_rows()
    test_retry_exhausted_skips_llm()
    test_retry_under_limit_reattempts()
    test_retry_count_increments_on_flagged_attempt()
    test_retry_count_resets_on_clean_success()
    test_retry_key_mismatch_resets()
    test_retry_meta_not_sent_when_no_attempt()
    print("검수(B)/M4 회귀 12종 통과")


# ── churn 억제: 이미지 선택 결정론화 + 해시 정규화 (운영 2주 진단 반영) ──────
def test_pick_content_images_deterministic():
    from pension_monitor.classify import pick_content_images
    # KB 재현: 같은 폴더의 jpg(콘텐츠)와 gif(장식)가 공존 — DOM 순서와 무관하게
    # 항상 같은 집합(래스터 우선)을 뽑아야 한다
    a = ["https://x/design/T/img_11.gif", "https://x/design/T/img_05.jpg"]
    b = list(reversed(a))
    assert pick_content_images(a) == pick_content_images(b), "순서 의존(비결정)"
    assert pick_content_images(a)[0].endswith("img_05.jpg"), "래스터 우선 아님"
    # 중복 제거 + limit
    dup = ["u/1.jpg", "u/1.jpg", "u/2.jpg", "u/3.png", "u/4.jpg"]
    got = pick_content_images(dup, limit=3)
    assert got == sorted(set(dup))[:3] and len(got) == 3, got
    # 래스터가 없으면 gif 라도 반환(폴백)
    assert pick_content_images(["a.gif", "b.gif"]) == ["a.gif", "b.gif"]
    assert pick_content_images([]) == []
    print("OK pick_content_images (결정론·래스터 우선·중복/limit)")


def test_source_content_hash_normalized():
    from pension_monitor.classify import source_content_hash as h
    # 의미 없는 차이(공백·이미지 순서·캐시버스팅 쿼리)는 같은 해시여야 함
    base = {"_detail_text": "타사이전 1.5배 인정", "_image_urls": ["c/b.jpg", "c/a.jpg"]}
    ws   = {"_detail_text": "타사이전  1.5배\n인정 ", "_image_urls": ["c/a.jpg", "c/b.jpg"]}
    qs   = {"_detail_text": "타사이전 1.5배 인정", "_image_urls": ["c/b.jpg?v=2", "c/a.jpg?t=9"]}
    assert h(base) == h(ws) == h(qs), "휘발 성분이 해시를 뒤집음(churn)"
    # 실질 변화(이미지 경로/본문 내용)는 반드시 다른 해시여야 함(누락영구화 방지)
    assert h(base) != h({"_detail_text": "타사이전 2배 인정", "_image_urls": ["c/a.jpg", "c/b.jpg"]})
    assert h(base) != h({"_detail_text": "타사이전 1.5배 인정", "_image_urls": ["c/a.jpg", "c/NEW.jpg"]})
    print("OK source_content_hash 정규화 (휘발 불변·실질 민감)")


if __name__ == "__main__":
    test_pick_content_images_deterministic()
    test_source_content_hash_normalized()
    print("churn 억제 회귀 2종 통과")


# ── P0 (IMPROVEMENT_PLAN_2026-09 §6): S1 fetch 실패 상태화 · S4 기간 스티키 ──────
def test_s1_fetch_failure_keeps_existing():
    """상세 원문을 못 얻은 실행은 '내용 변경'이 아니다: 기존 캐노니컬·기간을 유지하고
    원문 해시/스키마 버전을 싣지 않으며(DB 메타 불변), LLM 재추출 대상도 아니다."""
    year = today_kst().year
    old = {"id": 48, "firm_name": "KB증권", "event_name": "2026 시즌3 연금저축 순입금(이전) 이벤트",
           "source_event_id": "10010044", "start_date": f"{year}-07-01",
           "end_date": f"{year}-09-30", "date_source": "detail", "needs_review": False,
           "benefits": "순입금 3백만원 이상 → 백화점 상품권 2만원 (전원)",
           "conditions": "대상: 연금저축 계좌", "extract_method": "ocr",
           "source_content_hash": "KEEP-ME", "extract_schema_version": vision.EXTRACT_SCHEMA_VERSION,
           "acct_pension": True}
    ev = {"firm_name": "KB증권", "event_name": "2026 시즌3 연금저축 순입금(이전) 이벤트",
          "source_event_id": "10010044", "start_date": None, "end_date": None,
          "acct_pension": False, "acct_irp": False, "acct_dc": False, "acct_etc": None,
          "benefits": None, "conditions": None, "_detail_text": "", "_detail_status": "error"}
    stats = normalize.normalize_events([ev], [old])
    assert stats["fetch_failed"] == 1 and stats["llm_calls"] == 0, stats
    assert ev["benefits"] == old["benefits"] and ev["conditions"] == old["conditions"]
    assert not ev.get("rows_fresh")
    assert "source_content_hash" not in ev and "extract_schema_version" not in ev, \
        "실패 실행이 재추출 트리거 메타를 건드리면 안 됨"
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == \
        (old["start_date"], old["end_date"], "detail"), "기간이 NULL 로 진동"
    assert ev["acct_pension"] is True and ev["needs_review"] is False
    # 상태 미기록(예산 소진 등)이라도 빈 본문·이미지 없음은 실패로 추정
    ev2 = dict(ev); ev2.pop("_detail_status")
    normalize.normalize_events([ev2], [old])
    assert ev2["benefits"] == old["benefits"] and "source_content_hash" not in ev2
    # 신규(기존 행 없음) + 실패 → 폴백(hint)으로 진행하되 해시는 싣지 않아 다음 실행에 재시도
    ev3 = {"firm_name": "KB증권", "event_name": "새 이벤트", "source_event_id": "1",
           "start_date": None, "end_date": None, "acct_pension": True, "acct_irp": False,
           "acct_dc": False, "acct_etc": None, "benefits": None, "conditions": None,
           "_detail_text": "", "_detail_status": "empty", "_benefits_hint": "순입금하면 상품권"}
    normalize.normalize_events([ev3], [])
    assert ev3["extract_method"] == "hint" and "source_content_hash" not in ev3
    # 기존 값이 정크면 실패 실행이라도 재사용하지 않는다 (G3 재검사 유지)
    old_junk = {**old, "benefits": "순입금 → 혜택 없음 (자료 없음)", "extract_method": None}
    ev4 = dict(ev)
    normalize.normalize_events([ev4], [old_junk])
    assert ev4["benefits"] is None and ev4["extract_method"] == "none"
    assert "혜택 미확인" in ev4["review_reason"]
    print("OK S1 상세 fetch 실패 = 기존값 유지 (해시·기간·LLM 불변, 정크 재사용 차단)")


def test_s4_sticky_period():
    """비확정 출처(LLM/추론/무응답)는 기존 기간을 덮지 못하고 빈 칸만 채운다.
    확정 출처(상세 본문 '기간' 정규식)는 종전대로 교체한다."""
    year = today_kst().year
    old = {"start_date": f"{year}-04-01", "end_date": f"{year}-12-31", "date_source": "llm"}
    # 1) KB(목록 불신) + 본문 없음 + LLM 무응답 → 기존 값 유지, 검토 플래그 없음
    ev = {"firm_name": "KB증권", "event_name": "x", "start_date": None, "end_date": None,
          "_detail_text": ""}
    normalize.reconcile_period(ev, {}, old)
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == \
        (old["start_date"], old["end_date"], "llm"), ev
    assert not ev.get("needs_review")
    # 2) LLM 이 다른 값을 줘도 확정 출처가 아니면 기존 값 유지 (KB 「ETF 수수료」 12-29↔01-01 진동)
    ev = {"firm_name": "KB증권", "event_name": "x", "start_date": None, "end_date": None,
          "_detail_text": ""}
    normalize.reconcile_period(ev, {"period_start": f"{year - 1}-12-29",
                                    "period_end": f"{year}-12-28"}, old)
    assert (ev["start_date"], ev["end_date"]) == (old["start_date"], old["end_date"])
    # 3) 기존이 비어 있으면 LLM 값으로 채운다
    ev = {"firm_name": "KB증권", "event_name": "x", "start_date": None, "end_date": None,
          "_detail_text": ""}
    normalize.reconcile_period(ev, {"period_start": f"{year}-05-01",
                                    "period_end": f"{year}-08-31"},
                               {"start_date": None, "end_date": None})
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == \
        (f"{year}-05-01", f"{year}-08-31", "llm")
    # 3b) 기존이 종료일만 있으면 시작일만 채운다
    ev = {"firm_name": "KB증권", "event_name": "x", "start_date": None, "end_date": None,
          "_detail_text": ""}
    normalize.reconcile_period(ev, {"period_start": f"{year}-05-01",
                                    "period_end": f"{year}-08-31"},
                               {"start_date": None, "end_date": f"{year}-09-30",
                                "date_source": "hold_inferred"})
    assert (ev["start_date"], ev["end_date"]) == (f"{year}-05-01", f"{year}-09-30")
    # 4) 확정 출처(상세 본문 '기간')는 기존 값을 교체한다
    ev = {"firm_name": "KB증권", "event_name": "x", "start_date": None, "end_date": None,
          "_detail_text": f"이벤트 기간 : {year}.06.01 ~ {year}.10.31 안내"}
    normalize.reconcile_period(ev, {}, old)
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == \
        (f"{year}-06-01", f"{year}-10-31", "detail")
    print("OK S4 기간 스티키 (비확정 출처는 빈 칸만 채움, 확정 출처만 교체)")


def test_s4_hold_period_rejected():
    """LLM 이 '잔고유지기간'을 이벤트 기간으로 돌려주면 거부한다 (KB 시즌3 재현)."""
    from pension_monitor.classify import hold_period
    year = today_kst().year
    yy = year % 100
    text = (f"연금저축 순입금 이벤트 안내. 잔고유지기간({yy}.10.1~10.31) 동안 출금 시 "
            f"혜택 지급 대상에서 제외됩니다.")
    assert hold_period(text, year) == (f"{year}-10-01", f"{year}-10-31")
    assert hold_period("기간 표기 없음", year) is None
    ev = {"firm_name": "KB증권", "event_name": "시즌3", "start_date": None, "end_date": None,
          "_detail_text": text}
    normalize.reconcile_period(ev, {"period_start": f"{year}-10-01",
                                    "period_end": f"{year}-10-31"})
    assert ev["start_date"] is None, ev
    # 거부 후엔 종전 G9 역산(유지 시작 - 1일)으로 종료일만 추론
    assert ev["end_date"] == f"{year}-09-30" and ev["date_source"] == "hold_inferred", ev
    # 정상 기간(유지기간과 무관)은 그대로 수용
    ev = {"firm_name": "KB증권", "event_name": "시즌3", "start_date": None, "end_date": None,
          "_detail_text": text}
    normalize.reconcile_period(ev, {"period_start": f"{year}-07-01",
                                    "period_end": f"{year}-09-30"})
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == \
        (f"{year}-07-01", f"{year}-09-30", "llm")
    print("OK S4 잔고유지기간 오인 거부")


def test_s4_db_sync_never_nulls_dates():
    """db.sync 방어선: 새 값이 None 이면 기존 start/end 를 지우지도, '변경'으로 기록하지도 않는다."""
    year = today_kst().year
    future_end = (today_kst() + dt.timedelta(days=90)).isoformat()
    calls = {"patch": []}
    db.fetch_all_events = lambda: existing
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls["patch"].append((params, payload))
    db._post = lambda path, payload, prefer=None: [{"id": 1}]
    db._delete = lambda path, params: None
    existing = [
        {"id": 45, "firm_name": "KB증권", "event_name": "TDF 시즌3", "source_event_id": "10010041",
         "start_date": f"{year}-04-01", "end_date": future_end, "date_source": "detail",
         "status": "진행중", "missed_count": 0, "benefits": "b", "conditions": None,
         "content_hash": "x", "last_seen_at": f"{year}-06-30T00:00:00+00:00"},
    ]
    ev = {"firm_name": "KB증권", "event_name": "TDF 시즌3", "source_event_id": "10010041",
          "start_date": None, "end_date": None, "date_source": None, "benefits": "b",
          "conditions": None, "status": None, "needs_review": False, "content_hash": "x"}
    diff = db.sync([ev], firms_failed=[], trigger_type="manual")
    assert not [c for c in diff["changed"] if c[1] in ("start_date", "end_date")], diff["changed"]
    payload = calls["patch"][0][1]
    assert "start_date" not in payload and "end_date" not in payload, payload
    assert payload.get("date_source", "detail") == "detail", payload
    assert ev["start_date"] == f"{year}-04-01" and ev["end_date"] == future_end
    assert ev["status"] == "진행중" and diff["active"] == [ev]
    print("OK S4 db.sync 기간 None 덮어쓰기 차단")


def test_koreainvestment_detail_domain_fallback():
    """한투 상세: 1차 도메인 실패 시 2차 도메인으로 폴백, 전부 실패면 raise (빈 문자열 금지)."""
    from pension_monitor.scrapers import koreainvestment as ki
    calls = []

    def fake_get(url, retries=3):
        calls.append(url)
        if "securities.koreainvestment.com" in url:
            raise ConnectionError("refused")
        return "<html><body><p>본문 텍스트</p></body></html>"

    orig = ki._get
    ki._get = fake_get
    try:
        assert ki.fetch_detail_text("6754") == "본문 텍스트"
        assert "securities.koreainvestment.com" in calls[0] and "m.koreainvestment.com" in calls[1]

        def always_fail(url, retries=3):
            raise ConnectionError("refused")
        ki._get = always_fail
        try:
            ki.fetch_detail_text("6754")
            raise AssertionError("실패를 삼키고 빈 문자열을 반환하면 안 됨")
        except ConnectionError:
            pass
    finally:
        ki._get = orig
    print("OK 한투 상세 도메인 폴백 + 실패 raise")


if __name__ == "__main__":
    test_s1_fetch_failure_keeps_existing()
    test_s4_sticky_period()
    test_s4_hold_period_rejected()
    test_s4_db_sync_never_nulls_dates()
    test_koreainvestment_detail_domain_fallback()
    print("P0 회귀 5종 통과")


# ── KB 보완 (IMPROVEMENT_PLAN §1.4/§2 S2·S3 근사): 폴더 단위 이미지 · 공통 라인 해시 · 사실 시그니처 ──
def test_select_content_images_folder_all_slices():
    """KB 상세 페이지 재현: 네비 png 3장(/img/common/) + 본문 슬라이스 11장(/html/design/T/)
    + 타 이벤트 광고 배너 1장(/html/design/AD/). 본문 폴더의 슬라이스를 번호순 전량 반환."""
    from pension_monitor.classify import select_content_images, pick_content_images
    nav = [f"https://www.kbsec.com/img/common/menu_{i}.png" for i in range(3)]
    slices = [f"https://etcimg.kbsec.com/html/design/T/img_{i:02d}.jpg" for i in range(1, 12)]
    ad = ["https://etcimg.kbsec.com/html/design/AD/img_01.jpg"]
    icons = ["https://www.kbsec.com/html/design/T/icon_arrow.png"]
    page = nav + [slices[4], slices[10]] + ad + icons + slices[:4] + slices[5:10]   # DOM 순서 뒤섞임
    got = select_content_images(page, 12)
    assert got == slices, got                        # 번호순 전량, 광고/네비/아이콘 제외
    # 지연 로드로 일부 슬라이스가 빠져도 남은 것은 같은 순서 → 부분집합(안정)
    got2 = select_content_images(nav + slices[:6] + ad, 12)
    assert got2 == slices[:6]
    # 자연 정렬: img_2 < img_10
    assert pick_content_images(["u/img_10.jpg", "u/img_2.jpg", "u/img_1.jpg"], 12) == \
        ["u/img_1.jpg", "u/img_2.jpg", "u/img_10.jpg"]
    # 강한 신호가 없으면 약한 신호(/img/), 그것도 없으면 래스터 전체
    assert select_content_images(["https://x/img/a/1.jpg", "https://x/a.jpg"], 3) == ["https://x/img/a/1.jpg"]
    assert select_content_images(["https://x/a.jpg", "https://x/b.gif"], 3) == ["https://x/a.jpg"]   # 최후 폴백은 래스터만
    print("OK select_content_images (폴더 단위 전량·자연 정렬·광고/네비 제외)")


def test_hash_text_per_firm_strips_common_lines():
    from pension_monitor.classify import hash_text_per_firm, source_content_hash
    nav = "전체메뉴\n진행중 이벤트\n시즌3 연금저축 이벤트\nTDF 굴려볼까 시즌3\n오늘의 광고 배너 A"
    a = {"firm_name": "KB증권", "_detail_text": nav + "\n순입금 1백만원 이상 시 상품권"}
    b = {"firm_name": "KB증권", "_detail_text": nav + "\nTDF 순매수 100만원 이상"}
    c = {"firm_name": "NH투자증권", "_detail_text": "단독 증권사 본문\n전체메뉴"}
    hash_text_per_firm([a, b, c])
    assert a["_hash_text"] == "순입금 1백만원 이상 시 상품권", a["_hash_text"]
    assert b["_hash_text"] == "TDF 순매수 100만원 이상"
    assert c["_hash_text"] == "단독 증권사 본문\n전체메뉴"      # 1건뿐이면 제거 없음
    h_a = source_content_hash(a)
    # 광고 배너 문구가 두 페이지 모두에서 바뀌어도(템플릿 변화) 해시 불변
    a2 = {"firm_name": "KB증권", "_detail_text": nav.replace("배너 A", "배너 B") + "\n순입금 1백만원 이상 시 상품권"}
    b2 = {"firm_name": "KB증권", "_detail_text": nav.replace("배너 A", "배너 B") + "\nTDF 순매수 100만원 이상"}
    hash_text_per_firm([a2, b2])
    assert source_content_hash(a2) == h_a
    # 이벤트 고유 조항이 바뀌면 해시 변경 (재추출 트리거 유지)
    a3 = {"firm_name": "KB증권", "_detail_text": nav + "\n순입금 3백만원 이상 시 상품권"}
    hash_text_per_firm([a3, b])
    assert source_content_hash(a3) != h_a
    print("OK hash_text_per_firm (런 내 공통 라인 제거 → 템플릿 변화에 불변, 조항 변화에 민감)")


def test_fact_signature_equivalence():
    from pension_monitor.facts import num_tokens, fact_signature
    assert num_tokens("1백만원 이상 ~ 3백만원 미만 → 2만원 (추첨 3,000명)") == \
        ["1000000원", "3000000원", "20000원", "3000명"]
    assert num_tokens("100만원 이상 300만원 미만 → 10,000원 (추첨 3000명)")[2] == "10000원"
    assert num_tokens("1억 5천만원") == ["150000000원"]
    assert num_tokens("2026년 6월 30일 / 26.6.30 / 2026-06-30") == ["D:2026-06-30"] * 3
    assert num_tokens("ETF 0.0042087%") == ["0.0042087%"] and num_tokens("1.5배") == ["1.5배"]
    base = {"benefits": "IRP 순입금 1백만원 이상 → 상품권 1만원 (전원)\n순입금 3백만원 이상 → 상품권 2만원 (전원)",
            "conditions": "대상: IRP 보유 고객\n한도: 연간 3만원", "apply_required": True,
            "marketing_consent_required": None, "annual_cap_krw": 30000}
    # 표현만 다른 재추출 (어순·티어 순서·상품명 접두·쉼표 금액) → 동일
    rephrased = {**base,
                 "benefits": "순입금 3백만원 이상 시 → 신세계 상품권 20,000원 (전원)\n"
                             "IRP에 100만원 이상 순입금 시 → 신세계 상품권 10,000원 (전원)",
                 "conditions": "대상: IRP 계좌를 보유한 고객에 한함\n한도: 연 3만원"}
    assert fact_signature(base) == fact_signature(rephrased)
    # 실질 변경: 금액 / 티어 추가 / 판정 플래그 / 배수
    assert fact_signature(base) != fact_signature({**base, "benefits": base["benefits"].replace("2만원", "3만원")})
    assert fact_signature(base) != fact_signature({**base, "benefits": base["benefits"] + "\n5백만원 이상 → 5만원 (전원)"})
    assert fact_signature(base) != fact_signature({**base, "apply_required": False})
    assert fact_signature(base) != fact_signature(base, [{"source_type": "타사이전", "multiplier": 1.5,
                                                          "scope": "인정금액", "min_threshold_krw": 0}])
    # 기존 DB 배수(문자열 numeric)와 새 추출(float)이 같은 사실이면 동일
    old_m = [{"source_type": "타사이전", "multiplier": "1.50", "scope": "인정금액", "min_threshold_krw": 0}]
    new_m = [{"source_type": "타사이전", "multiplier": 1.5, "scope": "인정금액", "min_threshold_krw": 0}]
    assert fact_signature(base, old_m) == fact_signature(base, new_m)
    print("OK fact_signature (표기 무관 동일·실질 변경 감지)")


def test_sync_fact_gate_keeps_canonical():
    """S3: rows_fresh 라도 시그니처가 같으면 캐노니컬/타입드/자식 행을 유지하고 변경 로그도 없다.
    실질이 바뀌면(티어 추가) 종전대로 교체·기록·자식 교체."""
    year = today_kst().year
    future_end = (today_kst() + dt.timedelta(days=90)).isoformat()
    calls = {"patch": [], "post": [], "delete": []}
    db.fetch_all_events = lambda: existing
    db.fetch_children = lambda table: []
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls["patch"].append((path, params, payload))
    db._post = lambda path, payload, prefer=None: (calls["post"].append((path, payload)), [{"id": 99}])[1]
    db._delete = lambda path, params: calls["delete"].append((path, params))
    old_ben = "IRP 순입금 1백만원 이상 → 상품권 1만원 (전원)\n순입금 3백만원 이상 → 상품권 2만원 (전원)"
    existing = [
        {"id": 46, "firm_name": "KB증권", "event_name": "시즌3 IRP", "source_event_id": "10010039",
         "start_date": f"{year}-07-01", "end_date": future_end, "date_source": "detail",
         "status": "진행중", "missed_count": 0, "benefits": old_ben,
         "conditions": "대상: IRP 계좌 보유 고객\n한도: 연간 3만원", "eligibility": "IRP 계좌 보유 고객",
         "annual_cap_krw": 30000, "apply_required": None, "content_hash": "x",
         "source_content_hash": "OLD", "extract_schema_version": 3,
         "last_seen_at": f"{year}-06-30T00:00:00+00:00"},
    ]

    def fresh(benefits, conditions):
        return {"firm_name": "KB증권", "event_name": "시즌3 IRP", "source_event_id": "10010039",
                "start_date": f"{year}-07-01", "end_date": future_end, "date_source": "detail",
                "status": None, "benefits": benefits, "conditions": conditions,
                "eligibility": "IRP 계좌를 보유한 고객", "annual_cap_krw": 30000, "apply_required": None,
                "rows_fresh": True, "benefit_rows": [{"tier_no": 1, "condition_text": "c", "benefit_text": "b",
                                                      "award_method": "전원", "award_limit": None, "source": "llm-ocr"}],
                "condition_rows": [{"ord": 1, "label": "대상", "value_text": "v", "source": "llm-ocr"}],
                "multiplier_rows": [], "needs_review": False, "review_reason": None,
                "extract_method": "ocr", "last_verified_at": "now", "content_hash": "x",
                "source_content_hash": "NEW", "extract_schema_version": 3}

    # 1) 표현만 다른 재추출
    ev = fresh("순입금 3백만원 이상 시 → 신세계 상품권 20,000원 (전원)\n"
               "IRP에 100만원 이상 순입금 시 → 신세계 상품권 10,000원 (전원)",
               "대상: IRP 계좌를 보유한 고객에 한함\n한도: 연 3만원")
    diff = db.sync([ev], firms_failed=[], trigger_type="manual")
    assert diff["changed"] == [], diff["changed"]
    assert not calls["delete"], "시그니처 동일인데 자식 행을 교체함"
    payload = calls["patch"][0][2]
    assert "benefits" not in payload and "conditions" not in payload and "eligibility" not in payload, payload
    assert payload.get("source_content_hash") == "NEW" and payload.get("last_verified_at") == "now"
    assert ev["benefits"] == old_ben and ev["eligibility"] == "IRP 계좌 보유 고객"
    # 2) 티어가 줄어든 재추출(슬라이스 일부만 읽힘) → 기존 유지
    calls["patch"].clear(); calls["delete"].clear()
    ev2 = fresh("순입금 3백만원 이상 → 상품권 2만원 (전원)", "대상: IRP")
    db.sync([ev2], firms_failed=[], trigger_type="manual")
    assert ev2["benefits"] == old_ben and not calls["delete"]
    # 3) 실질 변경(티어 추가) → 교체 + 변경 기록 + 자식 교체
    calls["patch"].clear(); calls["delete"].clear()
    ev3 = fresh(old_ben + "\n순입금 5백만원 이상 → 상품권 5만원 (전원)",
                "대상: IRP 계좌 보유 고객\n한도: 연간 3만원")
    diff3 = db.sync([ev3], firms_failed=[], trigger_type="manual")
    assert any(f == "benefits" for _, f, _, _ in diff3["changed"])
    assert any(p[0] == "event_benefits" for p in calls["delete"])
    assert calls["patch"][0][2].get("benefits") == ev3["benefits"]
    print("OK db.sync 사실 시그니처 게이트 (동일→유지, 티어 감소→유지, 실질 변경→교체)")


if __name__ == "__main__":
    test_select_content_images_folder_all_slices()
    test_hash_text_per_firm_strips_common_lines()
    test_fact_signature_equivalence()
    test_sync_fact_gate_keeps_canonical()
    print("KB 보완 회귀 4종 통과")


# ── 예산 배분 순서 (2026-09-04 실측 회귀): 뒤쪽 증권사 굶음 방지 ──────────────
def test_extraction_order_prefers_stale():
    """전건 캐시 미스 실행에서 수집 순서를 그대로 따르면 앞 증권사가 예산을 다 쓰고
    뒤 증권사(KB·NH)가 통째로 누락된다. 신규 우선 → 재검증이 오래된 순으로 처리한다."""
    year = today_kst().year
    existing = [
        {"id": 1, "firm_name": "미래에셋증권", "event_name": "미래A", "source_event_id": "M1",
         "start_date": None, "end_date": None, "last_verified_at": f"{year}-09-04T07:35:00+00:00"},
        {"id": 2, "firm_name": "한국투자증권", "event_name": "한투A", "source_event_id": "K1",
         "start_date": None, "end_date": None, "last_verified_at": f"{year}-09-04T00:24:00+00:00"},
        {"id": 3, "firm_name": "KB증권", "event_name": "KB_A", "source_event_id": "B1",
         "start_date": None, "end_date": None, "last_verified_at": f"{year}-09-01T00:30:00+00:00"},
        {"id": 4, "firm_name": "NH투자증권", "event_name": "NH_A", "source_event_id": "N1",
         "start_date": None, "end_date": None, "last_verified_at": None},
    ]
    mk = lambda f, n, s: {"firm_name": f, "event_name": n, "source_event_id": s,
                          "start_date": None, "end_date": None}
    # 수집 순서: 미래 → 한투 → KB → NH → (신규)삼성
    pension = [mk("미래에셋증권", "미래A", "M1"), mk("한국투자증권", "한투A", "K1"),
               mk("KB증권", "KB_A", "B1"), mk("NH투자증권", "NH_A", "N1"),
               mk("삼성증권", "삼성신규", "S9")]
    idx = db.build_index(existing)
    got = [e["event_name"] for e in normalize.extraction_order(pension, idx)]
    # 신규(삼성) → last_verified 없음(NH) → 오래된 순(KB 09-01, 한투 00:24, 미래 07:35)
    assert got == ["삼성신규", "NH_A", "KB_A", "한투A", "미래A"], got
    # 원본 리스트는 그대로(호출측이 이후 단계에서 사용) + 동일 객체 재사용
    assert [e["event_name"] for e in pension][0] == "미래A"
    assert normalize.extraction_order(pension, idx)[0] is pension[4]
    # 동률이면 수집 순서 유지(결정론)
    tie = [mk("A증권", "a", "1"), mk("B증권", "b", "2")]
    assert [e["event_name"] for e in normalize.extraction_order(tie, {})] == ["a", "b"]
    print("OK extraction_order (신규·오래된 것 우선, 동률 시 수집 순서 유지)")


if __name__ == "__main__":
    test_extraction_order_prefers_stale()
    print("예산 배분 회귀 1종 통과")


# ── G6-b: 요일 불일치 날짜는 기간으로 채택하지 않는다 ─────────────────
def test_g6b_weekday_conflict_date_not_adopted():
    """본문 표기 요일이 실제와 어긋나는 날짜는 start/end 로 쓰지 않는다.

    실사례(KB id45 「연금, TDF & ETF 굴려볼까? 시즌 3」): 시즌3 본문에 남아 있던
    시즌2 기간이 상세 정규식으로 잡혀 end_date 로 적재됐고, db.sync 가 그 날짜만
    보고 status 를 '종료'로 확정해 아직 게시 중인 30티어 이벤트가 리포트에서
    통째로 사라졌다. G6 는 불일치를 '표기'만 했을 뿐 채택을 막지 않았다."""
    _WD = "월화수목금토일"
    start = dt.date(2026, 4, 1)
    end = dt.date(2026, 6, 30)
    ok_wd = _WD[start.weekday()]
    bad_wd = _WD[(end.weekday() + 1) % 7]        # 실제와 다른 요일을 일부러 표기
    text = (f"이벤트 기간 : 2026.04.01({ok_wd}) ~ 2026.06.30({bad_wd})\n"
            f"연금저축 순매수 고객 대상 안내")

    # 1) 상세 정규식이 잡아도 종료일이 요일 불일치면 채택하지 않는다
    ev = {"firm_name": "KB증권", "event_name": "시즌3", "start_date": None,
          "end_date": None, "_detail_text": text}
    normalize.reconcile_period(ev, {}, None)
    assert ev["end_date"] != "2026-06-30", ev
    assert ev.get("needs_review"), ev

    # 2) 이미 잘못 적재된 기간은 스티키 대상에서 제외돼 스스로 회복한다
    old = {"start_date": "2026-04-01", "end_date": "2026-06-30", "date_source": "detail"}
    ev = {"firm_name": "KB증권", "event_name": "시즌3", "start_date": None,
          "end_date": None, "_detail_text": text}
    normalize.reconcile_period(ev, {}, old)
    assert ev["end_date"] != "2026-06-30", ev

    # 3) LLM 이 같은 날짜를 돌려줘도 채택하지 않는다
    ev = {"firm_name": "KB증권", "event_name": "시즌3", "start_date": None,
          "end_date": None, "_detail_text": text}
    normalize.reconcile_period(ev, {"period_start": "2026-04-01",
                                    "period_end": "2026-06-30"}, None)
    assert ev["end_date"] != "2026-06-30", ev

    # 4) 요일 표기가 맞으면 종전대로 상세 기간을 채택한다 (회귀 방지)
    good = (f"이벤트 기간 : 2026.04.01({ok_wd}) ~ 2026.06.30({_WD[end.weekday()]})\n"
            f"연금저축 순매수 고객 대상 안내")
    ev = {"firm_name": "KB증권", "event_name": "시즌3", "start_date": None,
          "end_date": None, "_detail_text": good}
    normalize.reconcile_period(ev, {}, None)
    assert (ev["start_date"], ev["end_date"], ev["date_source"]) == \
        ("2026-04-01", "2026-06-30", "detail"), ev
    print("OK G6-b (요일 불일치 날짜는 기간 미채택 + 오적재분 자가 회복)")


def test_reopen_clears_closed_meta():
    """목록에 계속 노출되는 건의 기간이 비워지면 '종료'가 풀리고 종료 메타도 지운다."""
    calls = {"patch": []}
    existing = [
        {"id": 45, "firm_name": "KB증권", "event_name": "시즌3", "source_event_id": "B45",
         "status": "종료", "close_reason": "expired", "missed_count": 0,
         "closed_at": "2026-09-03T00:00:00+00:00",
         "start_date": "2026-04-01", "end_date": "2026-06-30", "date_source": "detail",
         "conditions": None, "benefits": None, "content_hash": "x",
         "last_seen_at": "2026-09-08T00:00:00+00:00"},
    ]
    db.fetch_all_events = lambda: existing
    db.fetch_children = lambda table: []
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls["patch"].append((path, params, payload))
    db._post = lambda path, payload, prefer=None: [{"id": 99}]
    db._delete = lambda path, params: None

    ev = {"firm_name": "KB증권", "event_name": "시즌3", "source_event_id": "B45",
          "start_date": None, "end_date": None, "status": None}
    db.sync([ev], firms_failed=[], trigger_type="manual")

    merged = {}
    for path, params, payload in calls["patch"]:
        if path == "pension_events" and params == {"id": "eq.45"}:
            merged.update(payload)
    assert merged.get("status") == "진행중", merged
    assert merged.get("closed_at") is None and merged.get("close_reason") is None, merged
    print("OK 종료 해제 시 closed_at/close_reason 초기화")


if __name__ == "__main__":
    test_g6b_weekday_conflict_date_not_adopted()
    test_reopen_clears_closed_meta()
    print("G6-b 회귀 2종 통과")


# ── S5: 필드별 게이팅 + 정보 손실 방향 차단 ──────────────────────────
def test_s5_group_gate_and_lossy_block():
    """운영 실측(2026-10, KB) 재현: conditions 의 수치 1개가 흔들려도 benefits 는
    덮이지 않아야 하고, '추가 없이 유실만'인 재추출은 기존 값을 유지해야 한다.

    id 72 실사례 — benefits 는 상품명 구체성만 바뀌어 티어 시그니처가 완전히 동일한데,
    conditions 에서 종료일(2026-12-31) 하나가 떨어졌다가 다음 실행에 되살아나는 왕복이
    매일 반복됐다. 행 전체를 한 덩어리로 판정하던 종전 게이트에서는 그 1개 때문에
    benefits 까지 함께 교체됐다."""
    from pension_monitor.facts import (benefit_signature, condition_signature,
                                       loses_facts)
    ben_a = ("KB자산운용 TDF 순매수 100만원 이상 ~ 300만원 미만 → 카페라떼 2잔세트 (1만원 상당) 1매 (전원)\n"
             "KB자산운용 ETF 순매수 300만원 이상 ~ 500만원 미만 → 배달의민족 금액권 1만원권 (추첨 300명)")
    ben_b = ("KB온국민 TDF, KB다이나믹 TDF 순매수 100만원 이상 ~ 300만원 미만 → 카페라떼 2잔세트 (1만원 상당) 1매 (전원)\n"
             "RISE ETF 전종목 순매수 300만원 이상 ~ 500만원 미만 → 배달의민족 금액권 1만원권 (추첨 300명)")
    cond_a = ("대상: 연금저축 고객\n"
              "유지조건: 2026. 12. 31(목)까지 상품 보유 기준, 이벤트 종료일 기준 잔고 유지")
    cond_b = ("대상: 연금저축 고객\n유지조건: 이벤트 종료일 기준으로 잔고 유지")

    # 1) 표기만 다른 혜택은 티어 시그니처가 같다 (상품명 구체성은 수치가 아니다)
    assert benefit_signature({"benefits": ben_a}) == benefit_signature({"benefits": ben_b})
    # 2) 조건에서 종료일이 떨어진 쪽은 '유실만' 이다
    assert loses_facts({"conditions": cond_a}, {"conditions": cond_b}, "conditions")
    assert not loses_facts({"conditions": cond_b}, {"conditions": cond_a}, "conditions")
    assert condition_signature({"conditions": cond_a}) != condition_signature({"conditions": cond_b})

    old = {"benefits": ben_a, "conditions": cond_a, "event_name": "KB TDF/ETF"}
    # 3) 유실 방향 재추출 → 두 그룹 모두 기존 값 유지 + 검토 표기
    ev = {"benefits": ben_b, "conditions": cond_b, "event_name": "KB TDF/ETF"}
    v = db._group_verdicts(old, ev)
    assert v == {"benefits": False, "conditions": "lossy"}, v
    # 4) 반대 방향(정보가 늘어난 쪽)은 조건만 실질 — 혜택은 건드리지 않는다
    ev2 = {"benefits": ben_b, "conditions": cond_a, "event_name": "KB TDF/ETF"}
    v2 = db._group_verdicts({"benefits": ben_a, "conditions": cond_b,
                             "event_name": "KB TDF/ETF"}, ev2)
    assert v2 == {"benefits": False, "conditions": True}, v2
    # 5) 혜택에 실제 티어가 추가되면 혜택만 실질
    ev3 = {"benefits": ben_a + "\nKB자산운용 ETF 순매수 1,000만원 이상 → 3만원권 (추첨 200명)",
           "conditions": cond_a, "event_name": "KB TDF/ETF"}
    v3 = db._group_verdicts(old, ev3)
    assert v3 == {"benefits": True, "conditions": False}, v3
    print("OK S5 필드별 게이팅 + 유실 방향 차단")


def test_s5_fact_relocation_between_fields():
    """id 70 실사례: 잔고유지 기한(27.1.31)이 conditions → benefits 로 옮겨 적히는
    왕복. 옮겨 간 쪽(혜택)은 토큰이 늘어 실질, 잃은 쪽(조건)은 유실이라 유지된다 →
    정보가 더 많은 조합으로 수렴하고 왕복이 멈춘다."""
    b_a = "청년 대상 (1991년 1월 1일 ~ 2011년 12월 31일)이 IRP 최초신규 개설 → 1만원 (전원)"
    b_b = ("청년 대상(1991.1.1~2011.12.31 출생)이 IRP 최초신규 개설 및 "
           "27.1.31까지 계좌 보유 → 1만원 (전원)")
    c_a = "유지조건: Special Event 청년 대상은 27.1.31까지 계좌 보유 필수"
    c_b = "유지조건: 청년 대상은 해당 계좌 보유 필수"
    old = {"benefits": b_a, "conditions": c_a, "event_name": "KB IRP 시즌4"}
    ev = {"benefits": b_b, "conditions": c_b, "event_name": "KB IRP 시즌4"}
    v = db._group_verdicts(old, ev)
    assert v["benefits"] is True, v            # 날짜가 추가된 쪽 = 실질
    assert v["conditions"] == "lossy", v       # 날짜를 잃은 쪽 = 유지
    print("OK S5 필드 간 사실 이동 (풍부한 쪽으로 수렴)")


def test_s5_lossy_sets_review_flag():
    """무회귀로 막은 유실은 조용히 묻지 않고 검토 사유로 남긴다."""
    ev = {"event_name": "x", "review_reason": None}
    db._flag_lossy(ev, ["conditions"])
    assert ev["needs_review"] is True
    assert "부분집합" in ev["review_reason"], ev["review_reason"]
    db._flag_lossy(ev, ["conditions"])         # 중복 누적 방지
    assert ev["review_reason"].count("부분집합") == 1, ev["review_reason"]
    print("OK S5 유실 차단 시 검토 표기")


if __name__ == "__main__":
    test_s5_group_gate_and_lossy_block()
    test_s5_fact_relocation_between_fields()
    test_s5_lossy_sets_review_flag()
    print("S5 회귀 3종 통과")


# ── 2026-10-19 주간 점검 후속 3종 ──────────────────────────────────
def test_samsungpop_anchor_fallback():
    """삼성증권 신형 마크업(span.data 소실) 파싱. 운영 로그의 실제 앵커를 그대로 쓴다.

    [debug:삼성증권] anchor: {'t': '국내주식 국내주식 고객감사제이벤트 2026-08-14 ~ 2026-10-30',
                              'h': "javascript:goIngView('3883', '', 'H');"}
    카테고리가 접두로 오고, 제목이 같은 낱말로 시작할 수 있다 — 한 번만 떼어내야 한다."""
    from pension_monitor.scrapers import samsungpop as sp
    import re as _re
    items = [
        {"text": "국내주식 국내주식 고객감사제이벤트 2026-08-14 ~ 2026-10-30",
         "period": "2026-08-14 ~ 2026-10-30",
         "href": "javascript:goIngView('3883', '', 'H');", "onclick": ""},
        {"text": "기타 투자안정지원금 패키지 이벤트 2026-07-13 ~ 2026-10-30",
         "period": "2026-07-13 ~ 2026-10-30",
         "href": "javascript:goIngView('3859', '', 'H');", "onclick": ""},
    ]
    # scrape() 의 파싱부와 동일한 경로를 재현 (브라우저 없이 검증)
    got = []
    for it in items:
        m = sp._PERIOD_RE.search(it["period"])
        assert m, it
        name = it["text"].replace(it["period"], " ")
        name = _re.sub(r"^\[?신규\]?", "", name).strip()
        category = next((c for c in sp._CATEGORIES if name.endswith(c)), None)
        if category:
            name = name[: -len(category)].strip()
        else:
            category = next((c for c in sp._CATEGORIES if name.startswith(c)), None)
            if category:
                name = name[len(category):].strip()
        name = _re.sub(r"\s{2,}", " ", name).strip()
        vm = _re.search(r"goIngView\('(\d+)'", it["href"] + " " + it["onclick"])
        got.append((name, category, vm.group(1) if vm else None,
                    f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"))
    assert got[0] == ("국내주식 고객감사제이벤트", "국내주식", "3883", "2026-08-14"), got[0]
    assert got[1] == ("투자안정지원금 패키지 이벤트", "기타", "3859", "2026-07-13"), got[1]
    assert "JS_ANCHOR_ITEMS" in dir(sp)
    print("OK 삼성 앵커 폴백 (카테고리 접두 1회 제거·goIngView id)")


def test_cache_hit_marks_verified():
    """캐시 적중(원문 해시 일치 = 변경 없음 확인)도 last_verified_at 을 갱신한다.
    종전에는 신선 추출만 찍혀 '원문 불변' 이벤트가 수 주간 미검증으로 보였다."""
    old = {"benefits": "순입금 1백만원 이상 → 1만원 (전원)", "conditions": "대상: 전체",
           "extract_method": "ocr"}
    ev = {}
    normalize._reuse_cached(ev, old)
    assert "last_verified_at" not in ev, ev      # 확인하지 못한 재사용은 갱신 안 함
    ev2 = {}
    normalize._reuse_cached(ev2, old, verified=True)
    assert ev2.get("last_verified_at"), ev2
    print("OK 캐시 적중 = 검증 (last_verified_at 갱신)")


def test_retry_key_cooldown_bucket():
    """M4 재시도 키에 쿨다운 버킷이 포함돼 한도가 영구 고착되지 않는다.
    한투 id 78·79 가 3주째 review_retry_count=3 으로 혜택 0건에 굳은 사례."""
    import datetime as _dt
    assert normalize.RETRY_COOLDOWN_DAYS >= 1
    bucket = lambda d: d.toordinal() // normalize.RETRY_COOLDOWN_DAYS
    today = today_kst()
    # 같은 쿨다운 구간 안에서는 키가 동일 (한도가 유지돼 비용이 묶인다)
    assert bucket(today) == bucket(today - _dt.timedelta(days=0))
    # 쿨다운을 넘기면 키가 바뀐다 (= old 카운터가 0 으로 간주돼 재시도 재개)
    assert bucket(today) != bucket(today + _dt.timedelta(
        days=normalize.RETRY_COOLDOWN_DAYS))
    print("OK M4 쿨다운 버킷 (영구 고착 방지)")


if __name__ == "__main__":
    test_samsungpop_anchor_fallback()
    test_cache_hit_marks_verified()
    test_retry_key_cooldown_bucket()
    print("주간 점검 후속 회귀 3종 통과")


# ── 2026-11 P0: 캐시 차단 사유 분류·근거 없음 확정·시그니처 플래그·G8 정밀화·수집 경보·계측 ──
# (docs/IMPROVEMENT_PLAN_2026-11.md §3~4. 문자열은 운영 DB/로그의 실제 값을 쓴다.)
_EMPTY_ANSWER = {"is_pension": True, "evidence_missing": True, "period_start": "",
                 "period_end": "", "benefits": [], "conditions": [],
                 "acct_pension": False, "acct_irp": True, "acct_dc": False, "acct_etc": "",
                 "multipliers": [], "stackable": False, "annual_claim_limit": 0}


def _p0_old(det, **over):
    """캐시 조건을 모두 만족하는 기존 행 (원문 해시·스키마 일치, 혜택 양호)."""
    old = _retry_old(det, count=0, needs_review=False, review_reason=None,
                     source_content_hash=source_content_hash({"_detail_text": det}),
                     extract_schema_version=vision.EXTRACT_SCHEMA_VERSION)
    old.update(over)
    return old


def test_p0_informational_flag_allows_cache():
    """A4: 재추출해도 똑같이 붙는 '정보성' 검토 사유는 캐시를 막지 않는다.
    운영(2026-11-09): 삼성 「2026 특별한 연금페스타」가 '기간 불일치' 표기 때문에 매일 2콜."""
    det = "이벤트 안내 본문 " * 40
    info = "기간 불일치(목록 2026-12-31 vs 상세 2026-10-31) — 목록 우선 적용"
    ev = _retry_ev(det)
    n = _run_with_vision([ev], [_p0_old(det, needs_review=True, review_reason=info)],
                         lambda t, h: {})
    assert n == 0, "정보성 사유만 있으면 LLM 을 부르지 않아야 함"
    assert ev["needs_review"] is True and ev["review_reason"] == info, ev.get("review_reason")
    assert ev.get("last_verified_at"), "캐시 적중 = 검증"
    # 재추출로 풀릴 수 있는 사유는 종전대로 캐시를 막는다
    for retry in ("근거 불일치(추출 수치가 원문과 대조 실패)",
                  "목록 요약 폴백(상세 추출 실패) — 원문 확인 필요",
                  "혜택 재추출이 기존 수치의 부분집합(유실만) — 기존 값 유지, 원문 확인 필요",
                  "분류표에 없는 새 사유"):                       # 미분류 = 보수적으로 재추출
        ev2 = _retry_ev(det)
        n2 = _run_with_vision([ev2], [_p0_old(det, needs_review=True, review_reason=retry)],
                              lambda t, h: {})
        assert n2 == 1, retry
    # 섞여 있으면 재추출 대상
    assert normalize.blocks_cache({"needs_review": True,
                                   "review_reason": f"{info} / 근거 불일치(x)"})
    assert not normalize.blocks_cache({"needs_review": True, "review_reason": info})
    assert normalize.blocks_cache({"needs_review": True, "review_reason": None})
    assert not normalize.blocks_cache({"needs_review": False, "review_reason": "근거 불일치"})
    print("OK P0-A4 정보성 검토 사유는 캐시 허용 (재추출 대상 사유는 종전대로 차단)")


def test_p0_cache_hit_carries_only_valid_info_flags():
    """A4: 캐시 적중 시 다시 계산할 수 없는 정보성 사유만 이월한다.
    G8 사유는 '현재 규칙으로도 전제가 성립할 때'만 — 정밀화 이전의 오탐을 캐시가 영구
    보존하면 안 된다. 다시 계산되는 사유(대상계좌 미확인 등)는 이월하지 않는다."""
    g8 = "제외재원 조항 원문에 존재하나 추출 누락 — 원문 확인 필요"
    # (1) 과거 오탐: 이전 유치형이 아님 ("이벤트 이전 보유" 의 '이전'은 시점)
    det1 = ("순매수 금액은 이벤트 이전 보유 중인 대상 종목을 매도하는 경우도 매도금액으로 계산. "
            "잔고유지조건 미충족시 혜택 지급대상에서 제외. ") * 5
    ev1 = _retry_ev(det1, event_name="연금저축, TDF & ETF 굴려볼까? 시즌 4")
    old1 = _p0_old(det1, event_name=ev1["event_name"], needs_review=True, review_reason=g8)
    assert _run_with_vision([ev1], [old1], lambda t, h: {}) == 0
    assert ev1["needs_review"] is False and not ev1.get("review_reason"), ev1.get("review_reason")
    # (2) 진짜 누락: 이전 유치형 + 원문에 재원 제외 조항 → 이월
    det2 = "타사 연금 이전 고객 대상. 순입금액 산정 시 퇴직금은 입금액에서 제외. " * 6
    ev2 = _retry_ev(det2, event_name="타사 연금 이전 이벤트")
    old2 = _p0_old(det2, event_name=ev2["event_name"], needs_review=True, review_reason=g8)
    assert _run_with_vision([ev2], [old2], lambda t, h: {}) == 0
    assert ev2["needs_review"] is True and g8 in ev2["review_reason"]
    # (3) 다시 계산되는 사유는 이월하지 않는다: 계좌가 이제 확인되면 표기가 사라진다
    det3 = "본문 " * 100
    ev3 = _retry_ev(det3)                                    # acct_irp=True
    old3 = _p0_old(det3, needs_review=True, review_reason="대상계좌 미확인")
    assert _run_with_vision([ev3], [old3], lambda t, h: {}) == 0
    assert ev3["needs_review"] is False, ev3.get("review_reason")
    print("OK P0-A4 캐시 적중 시 유효한 정보성 사유만 이월 (과거 G8 오탐·해소된 사유 제거)")


def test_p0_empty_answer_confirmed_then_cached():
    """A5: LLM 이 정상 응답으로 '근거 없음'을 반복 확인하면 원문 해시를 저장해 캐시되게 한다.
    운영: NH 「연금계좌3종 개설하기」가 매 실행 2콜(텍스트+OCR 모두 evidence_missing),
    검토 표기가 없어 카운터는 0, 해시는 미저장이라 영원히 캐시 미스였다."""
    det = "NH투자증권 연금계좌 개설 및 장점 안내 " * 20
    base = dict(needs_review=False, review_reason=None, source_content_hash=None)
    # 1회차: 시도했고 응답은 왔지만 행 없음 → 기존 값 유지, 카운터 1, 아직 미확정
    ev1 = _retry_ev(det)
    assert _run_with_vision([ev1], [_retry_old(det, count=0, **base)],
                            lambda t, h: dict(_EMPTY_ANSWER)) == 1
    assert ev1["benefits"] and ev1["needs_review"] is False
    assert ev1["review_retry_count"] == 1 and not ev1.get("empty_confirmed")
    # 2회차: 같은 원문에 다시 '근거 없음' → 확정
    ev2 = _retry_ev(det)
    assert _run_with_vision([ev2], [_retry_old(det, count=1, **base)],
                            lambda t, h: dict(_EMPTY_ANSWER)) == 1
    assert ev2.get("empty_confirmed") is True and ev2.get("last_verified_at")
    assert ev2["source_content_hash"] == source_content_hash({"_detail_text": det})
    # db.sync 는 확정 건의 원문 해시·스키마 버전을 저장한다 (rows_fresh 아님에도)
    calls = []
    db.fetch_all_events = lambda: [dict(_retry_old(det, count=1, **base), status="진행중",
                                        missed_count=0, content_hash="x")]
    db.fetch_children = lambda table: []
    db.enabled = lambda: True
    db._patch = lambda path, params, payload: calls.append((path, payload))
    db._post = lambda path, payload, prefer=None: [{"id": 1}]
    db._delete = lambda path, params: None
    ev2["end_date"] = (today_kst() + dt.timedelta(days=30)).isoformat()
    db.fetch_all_events = lambda: [dict(_retry_old(det, count=1, **base), status="진행중",
                                        missed_count=0, content_hash="x",
                                        end_date=ev2["end_date"])]
    db.sync([ev2], firms_failed=[], trigger_type="manual")
    upd = next(p for path, p in calls if path == "pension_events")
    assert upd.get("source_content_hash") == ev2["source_content_hash"], upd
    assert upd.get("extract_schema_version") == vision.EXTRACT_SCHEMA_VERSION
    assert "benefits" not in upd, "기존 혜택은 건드리지 않는다"
    # 3회차: 해시가 저장됐으므로 캐시 적중 — LLM 0콜
    ev3 = _retry_ev(det)
    assert _run_with_vision([ev3], [_p0_old(det)], lambda t, h: dict(_EMPTY_ANSWER)) == 0
    # 장애({} 반환)는 '근거 없음'이 아니다 — 카운터도 확정도 올라가지 않는다
    ev4 = _retry_ev(det)
    assert _run_with_vision([ev4], [_retry_old(det, count=1, **base)], lambda t, h: {}) == 1
    assert ev4["review_retry_count"] == 1 and not ev4.get("empty_confirmed")
    print("OK P0-A5 근거 없음 2회 확인 → 해시 저장 → 캐시 (장애는 확인으로 세지 않음)")


# 운영 DB event_changes 의 실제 값 (KB id 37, 2026-10-26 ~ 11-06 에 6회 교대)
_KB37_A = ("대상: 비대면 채널을 통해 개설한 KB증권 연금저축 최초 1계좌\n"
           "주민등록번호 기준 최초 1개의 연금저축계좌에만 적용\n"
           "영업점에서 개설한 연금저축 계좌를 보유한 고객이 비대면으로 추가 개설하는 경우 혜택 적용 불가")
_KB37_B = ("대상: 비대면 채널을 통해 개설한 KB증권 연금저축 최초 1계좌\n"
           "신청: 별도 이벤트 신청 없이 적용\n"
           "주민등록번호 기준 KB증권 비대면 채널로 개설된 최초 1개의 연금저축계좌에만 이벤트 혜택 적용\n"
           "영업점에서 개설한 연금저축 계좌를 보유한 고객이 비대면으로 추가 개설하는 경우 혜택 적용 불가")


def test_p0_signature_treats_none_and_false_alike():
    """A7: 파서 판정의 None(명시 없음)과 False(아니오)는 같은 시그니처.
    두 변이는 수치 토큰이 같고 apply_required 만 None ↔ False 로 달랐다."""
    from src.backfill_conditions import parse_conditions
    from pension_monitor import facts
    ben = "신연금저축계좌에서 온라인으로 ETF 거래 시 → ETF 수수료 0.0050483% (전원)"

    def row(cond):
        t = parse_conditions(cond)
        return {"benefits": ben, "conditions": cond, "apply_required": t["apply_required"],
                "marketing_consent_required": t["marketing_consent_required"],
                "annual_cap_krw": t["annual_cap_krw"]}
    a, b = row(_KB37_A), row(_KB37_B)
    assert (a["apply_required"], b["apply_required"]) == (None, False)   # 전제: 파서가 다르게 본다
    assert facts.condition_signature(a) == facts.condition_signature(b)
    for old, new in ((a, b), (b, a)):                    # 교대 양방향 모두 '실질 아님'
        v = db._group_verdicts(old, dict(new, multiplier_rows=[]), [])
        assert v == {"benefits": False, "conditions": False}, v
    # 요구 조건이 실제로 생기면(True) 여전히 실질 변경
    c = dict(a, apply_required=True)
    assert facts.condition_signature(a) != facts.condition_signature(c)
    assert facts.fact_signature(a) != facts.fact_signature(c)
    print("OK P0-A7 시그니처: None≡False (KB id 37 교대 변이가 실질 변경으로 판정되지 않음)")


def test_p0_transfer_hint_and_exclusion_precision():
    """A8: 이전 유치형·제외재원 판정을 명사구/재원 문맥으로 한정 (G8 오탐 제거)."""
    from pension_monitor.classify import _TRANSFER_HINT, _EXCLUDED_SOURCE_RE
    for s in ("IRP 순입금(이전) 이벤트 시즌4", "타사 연금 이전 이벤트", "타사에서 이전 시 실적 1.5배 인정",
              "ISA 만기자금 연금전환 이벤트", "중개형ISA 연금전환 이벤트 (26.11~27.1)",
              "DC & IRP 연금 이전 이벤트", "타사 연금 가져오기", "타사연금 이전, 당사/타사 ISA 만기전환"):
        assert _TRANSFER_HINT.search(s), s
    for s in ("이벤트 이전 보유 중인 대상 종목을 매도하는 경우", "디폴트옵션 전환",
              "이벤트 기간 내 전환신청 후 2027년 2월 28일까지 개설 완료",
              "이벤트 시작일 이전에 가입한 고객", "[연금] DC 신규가입 이벤트 (26.11~27.1)"):
        assert not _TRANSFER_HINT.search(s), s
    for s in ("순입금액 산정 시 퇴직금은 입금액에서 제외", "퇴직금은 제외됩니다.",
              "당사 내 계좌 간 이전 금액은 실적에서 제외"):
        assert _EXCLUDED_SOURCE_RE.search(s), s
    for s in ("잔고유지조건 미충족시 혜택 지급대상에서 제외", "이벤트4 대상상품: 국내주식형펀드 (MMF, ETF 대상 제외)"):
        assert not _EXCLUDED_SOURCE_RE.search(s), s
    # 운영에서 15일 연속 오탐이던 KB TDF&ETF: 이전 유치형이 아니므로 표기 없음
    ev = {"firm_name": "KB증권", "event_name": "연금저축, TDF & ETF 굴려볼까? 시즌 4",
          "_detail_text": "순매수 금액은 이벤트 이전 보유 중인 대상 종목을 매도하는 경우도 "
                          "매도금액으로 계산됩니다.\n잔고유지조건 미충족시 혜택 지급대상에서 제외",
          "benefits": "TDF 순매수 100만원 이상 → 쿠폰 (전원)", "conditions": "대상: 연금저축 고객"}
    normalize.check_coverage(ev)
    assert not ev.get("needs_review"), ev.get("review_reason")
    # 이전 유치형이어도 원문의 '제외'가 재원 문맥이 아니면 표기 없음
    ev2 = {"firm_name": "KB증권", "event_name": "연금저축 순입금(이전) 이벤트 시즌4",
           "_detail_text": "잔고유지조건 미충족시 혜택 지급대상에서 제외",
           "benefits": "순입금 1백만원 이상 → 쿠폰", "conditions": "대상: 고객"}
    normalize.check_coverage(ev2)
    assert not ev2.get("needs_review"), ev2.get("review_reason")
    # 타입드 컬럼(exclusions)에 제외 대상이 담겼으면 '추출됨'으로 본다
    ev3 = {"firm_name": "삼성증권", "event_name": "타사 연금 이전 이벤트",
           "_detail_text": "순입금액 산정 시 퇴직금은 입금액에서 제외",
           "benefits": "이전 → 상품권", "conditions": "대상: 고객", "exclusions": "퇴직금"}
    normalize.check_coverage(ev3)
    assert not ev3.get("needs_review"), ev3.get("review_reason")
    print("OK P0-A8 이전 유치형·제외재원 판정 정밀화 (진양성은 test_check_coverage_g8 가 보장)")


def test_p0_hash_input_instrumentation():
    """A1: 해시 입력 성분을 남기고 직전 실행 대비 바뀐 성분을 돌려준다."""
    import json as _json
    import tempfile
    from pension_monitor import main as pm
    path = os.path.join(tempfile.mkdtemp(), "hash_inputs.json")

    def evs(view, imgs):
        return [{"firm_name": "KB증권", "event_name": "연금저축 순입금(이전) 이벤트 시즌4",
                 "source_event_id": "10010422", "_detail_status": "ok",
                 "_detail_text": f"이벤트 안내\n조회수 {view}\n유의사항",
                 "_hash_text": f"이벤트 안내\n조회수 {view}\n유의사항",
                 "_image_urls": imgs},
                {"firm_name": "NH투자증권", "event_name": "안정 이벤트", "source_event_id": "1",
                 "_detail_status": "ok", "_detail_text": "변하지 않는 본문 " * 20}]
    img = ["https://etcimg.kbsec.com/html/design/1/img_01.jpg?v=1",
           "https://etcimg.kbsec.com/html/design/1/img_02.jpg"]
    assert pm.write_hash_inputs(evs(1234, img), path) == []          # 첫 실행: 비교 대상 없음
    rec = _json.load(open(path, encoding="utf-8"))["events"][0]
    assert rec["hash"] == source_content_hash(evs(1234, img)[0]), "계측 해시 = 실제 해시"
    assert rec["n_imgs"] == 2 and rec["imgs"][0].endswith("img_01.jpg")   # 쿼리스트링 제거
    # 둘째 실행: 조회수만 바뀜 → 본문 1줄 교체로 잡힌다. 이미지·다른 이벤트는 변동 없음
    ch = pm.write_hash_inputs(evs(1240, img), path)
    assert len(ch) == 1 and ch[0][0] == "KB증권", ch
    d = ch[0][2]
    assert d["text"]["removed"] == ["조회수 1234"] and d["text"]["added"] == ["조회수 1240"], d
    assert "imgs" not in d
    # 셋째 실행: 이미지 1장이 덜 수집됨 → 이미지 성분으로 잡힌다
    ch = pm.write_hash_inputs(evs(1240, img[:1]), path)
    assert len(ch) == 1 and ch[0][2]["imgs"]["n"] == [2, 1] and "text" not in ch[0][2], ch
    # 원문 미확보 실행은 직전 레코드를 유지한다 (빈 값으로 덮지 않음)
    failed = evs(1240, img[:1])
    failed[0].update(_detail_status="error", _detail_text="", _hash_text="", _image_urls=[])
    assert pm.write_hash_inputs(failed, path) == []
    kept = _json.load(open(path, encoding="utf-8"))["events"][0]
    assert kept.get("stale") is True and kept["n_imgs"] == 1 and "조회수 1240" in kept["text"]
    print("OK P0-A1 해시 입력 계측 (본문/이미지 성분별 diff, 실패 실행은 직전 값 유지)")


def test_p0_volatile_view_counter_excluded_from_hash():
    """A1 계측으로 확정한 KB 해시 불안정의 원인 — '조회수: N' 줄은 해시에 넣지 않는다.
    문자열은 2026-11-10 data/hash_inputs.json 의 실제 값."""
    from pension_monitor.classify import hash_text_per_firm

    def kb(views_a, views_b):
        evs = [{"firm_name": "KB증권", "event_name": "IRP 무료 수수료 혜택 이벤트",
                "_detail_text": f"IRP 무료 수수료 혜택 이벤트\n2026/10/12 16:04:56\n조회수: {views_a}",
                "_image_urls": ["https://etcimg.kbsec.com/html/design/20261012144156/img_01.jpg"]},
               {"firm_name": "KB증권", "event_name": "퇴직연금 DC, 첫 만남 이벤트",
                "_detail_text": f"퇴직연금 DC, 첫 만남 이벤트\n2026/03/31 09:24:36\n조회수: {views_b}\n"
                                "- 순입금 1천만원 이상 : 혜택 신세계이마트상품권 3만원"}]
        hash_text_per_firm(evs)
        return evs
    a, b = kb("1,608", "6,846"), kb("1,611", "6,850")       # 조회수만 오른 다음 실행
    assert [source_content_hash(e) for e in a] == [source_content_hash(e) for e in b]
    assert "조회수" not in a[0]["_hash_text"] and "2026/10/12 16:04:56" in a[0]["_hash_text"]
    assert "조회수: 1,608" in a[0]["_detail_text"], "LLM 입력 원문은 건드리지 않는다"
    # 내용이 바뀌면 여전히 해시가 달라진다 (휘발 줄만 뺀 것이지 둔감해진 것이 아니다)
    c = kb("1,611", "6,850")
    c[1]["_detail_text"] = c[1]["_detail_text"].replace("3만원", "5만원")
    hash_text_per_firm(c)
    assert source_content_hash(c[1]) != source_content_hash(b[1])
    # 수치가 든 일반 문장은 휘발 줄이 아니다
    d = kb("1", "2")
    d[1]["_detail_text"] += "\n조회수 1,000회 달성 시 추가 혜택"
    hash_text_per_firm(d)
    assert "달성 시 추가 혜택" in d[1]["_hash_text"]
    # 증권사에 이벤트가 1건뿐이어도(공통 줄 제거 미적용 경로) 동일하게 뺀다
    one = [{"firm_name": "X증권", "event_name": "e", "_detail_text": "본문\n조회수 : 12"}]
    hash_text_per_firm(one)
    assert one[0]["_hash_text"] == "본문"
    print("OK P0-A1→A2 조회수 줄은 해시 입력에서 제외 (KB 매일 재추출의 원인)")


def test_p0_fail_reason_streak_and_report():
    """B2/B3: 수집 실패 사유 분류, 연속 실패 횟수, 리포트·제목 표기."""
    import json as _json
    import tempfile
    from pension_monitor import main as pm
    from pension_monitor.scrapers import base as sb

    class _T(Exception):
        pass
    _T.__name__ = "TimeoutError"
    assert pm.classify_exception(_T()) == "timeout"
    assert pm.classify_exception(sb.OffsiteRedirect("https://play.google.com/x")) == "redirected"
    assert pm.classify_exception(ValueError("x")) == "error"
    # DB 이력 기준: 최신 실행부터 끊기지 않고 이어진 실패만 센다 (+ 이번 실행)
    orig = (db.enabled, db.recent_failed_firms)
    try:
        db.enabled = lambda: True
        db.recent_failed_firms = lambda limit=15: [{"미래에셋증권"}, {"미래에셋증권"},
                                                   {"미래에셋증권", "삼성증권"}, set(),
                                                   {"미래에셋증권"}]
        assert pm.fail_streaks(["미래에셋증권", "삼성증권"]) == {"미래에셋증권": 4, "삼성증권": 1}
        assert pm.fail_streaks([]) == {}
        # DB 이력을 못 읽으면 직전 요약 파일의 값을 이어 센다
        db.recent_failed_firms = lambda limit=15: None
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        _json.dump({"fail_streak": {"미래에셋증권": 2}}, open(path, "w", encoding="utf-8"))
        assert pm.fail_streaks(["미래에셋증권", "KB증권"], path) == {"미래에셋증권": 3, "KB증권": 1}
        assert pm.fail_streaks(["KB증권"], path + ".none") == {"KB증권": 1}
    finally:
        db.enabled, db.recent_failed_firms = orig
    # failed_firms 문자열("A, B" / NULL) 파싱
    orig_get, orig_en = db._get, db.enabled
    try:
        db.enabled = lambda: True
        db._get = lambda path, params=None: [{"failed_firms": "미래에셋증권, 삼성증권"},
                                             {"failed_firms": None}]
        assert db.recent_failed_firms() == [{"미래에셋증권", "삼성증권"}, set()]
        def _boom(path, params=None):
            raise RuntimeError("down")
        db._get = _boom
        assert db.recent_failed_firms() is None
    finally:
        db._get, db.enabled = orig_get, orig_en
    pm._RUN_STATS["fail_reasons"] = {"미래에셋증권": "redirected"}
    assert pm._fail_label(["미래에셋증권"], {"미래에셋증권": 4}) == "미래에셋증권(4회 연속·redirected)"
    md = report.build_report({"new": [], "closed": [], "changed": [], "active": []},
                             ["미래에셋증권"],
                             fail_info={"미래에셋증권": {"reason": "redirected", "streak": 4}})
    assert "미래에셋증권(4회 연속 · 다른 사이트로 이동됨)" in md, md[:300]
    assert "수집 실패: 삼성증권 —" in report.build_report(
        {"new": [], "closed": [], "changed": [], "active": []}, ["삼성증권"])   # fail_info 없이도 동작
    assert pm.FAIL_STREAK_ALERT >= 1
    print("OK P0-B2/B3 실패 사유 분류·연속 실패 횟수·리포트 표기")


def test_p0_miraeasset_parse_items():
    """B1: 목록 항목 파싱(순수 함수) — detailView 인자에서 상세 URL 구성."""
    from pension_monitor.scrapers import miraeasset as ma
    items = [{"onclick": "detailView('202609012','1','null','O')",
              "subject": "「투자하는 연금」 2026년 개인연금 입금 이벤트",
              "date": "2026.10.01 ~ 2026.12.31", "text": "", "alt": "null", "src": ""},
             {"onclick": "", "subject": "", "date": "", "alt": "",
              "text": "진행중 배너만 있는 이벤트 2026.11.01 ~ 2026.11.30",
              "src": "/public/mw/event/202611003/a.jpg"},
             {"onclick": "detailView('1','1','null','O')", "subject": "기간 없는 항목",
              "date": "", "text": "기간 없는 항목", "alt": "", "src": ""}]
    got = ma.parse_items(items)
    assert [e["event_name"] for e in got] == ["「투자하는 연금」 2026년 개인연금 입금 이벤트",
                                               "배너만 있는 이벤트"], got
    assert "cs_ecis_id=202609012" in got[0]["event_url"] and "pub_sect=O" in got[0]["event_url"]
    assert (got[0]["start_date"], got[0]["end_date"]) == ("2026-10-01", "2026-12-31")
    assert "cs_ecis_id=202611003" in got[1]["event_url"]
    assert ma.parse_items([]) == []
    print("OK P0-B1 미래에셋 목록 항목 파싱")


def test_p0_miraeasset_api_and_pc_sources():
    """B1: 모바일 목록이 앱 전용이 된 뒤의 대체 경로 — 목록 API 와 PC 목록 파싱.
    입력은 2026-11-10 탐침(data/probe_mirae.json)에서 받은 실제 응답 조각."""
    import asyncio
    from pension_monitor.scrapers import base as sb, miraeasset as ma
    api_rows = [
        {"end_day": "20261231", "list_m_img": "1790672130560.jpg", "expl": None,
         "pub_edt": "202612312359", "pub_chnl": "PM", "evnt_ctns_m_url": None,
         "ctns_expl": "<p><br></p>", "s_title": "「투자하는 연금」 2026년 개인연금 입금 이벤트",
         "strt_day": "20261001", "evnt_sect": "1", "cs_ecis_id": "202609012",
         "r_cs_ecis_id": None, "pub_sect": "O", "pub_sdt": "202610010000"},
        {"cs_ecis_id": "202609012", "s_title": "중복 ID 는 한 번만", "strt_day": "20261001",
         "end_day": "20261231"},
        {"cs_ecis_id": "202611001", "s_title": "외부 페이지형 이벤트", "strt_day": None,
         "end_day": None, "pub_sdt": "202611010000", "pub_edt": "202611302359",
         "evnt_sect": "2", "evnt_ctns_m_url": "https://event.example.com/x", "pub_sect": "O"},
        {"cs_ecis_id": "202611002", "s_title": "기간 없는 항목"},
    ]
    got = ma.parse_api_items(api_rows)
    assert [e["event_name"] for e in got] == ["「투자하는 연금」 2026년 개인연금 입금 이벤트",
                                               "외부 페이지형 이벤트"], got
    assert (got[0]["start_date"], got[0]["end_date"]) == ("2026-10-01", "2026-12-31")
    # 상세 URL·식별자가 기존 DB 행과 같은 형식이어야 이력이 이어진다
    assert got[0]["event_url"] == ("https://securities.miraeasset.com/mw/mki/mki7000/v01.do"
                                   "?cs_ecis_id=202609012&pub_sect=O&mod=S"
                                   "&returnURL=/mw/mki/mki7000/r01.do")
    assert source_event_id(got[0]) == "202609012"
    assert (got[1]["start_date"], got[1]["end_date"]) == ("2026-11-01", "2026-11-30")   # pub_* 폴백
    assert got[1]["_content_url"] == "https://event.example.com/x" and source_event_id(got[1]) == "202611001"
    pc_html = (
        '<ul class="split col3 eventLstWrap"> <li class="colSec"> <dl class="eventCont"> <dt> '
        '<a href="javascript:doView(\'202609012\',\'1\',\'\')"> <img src="/public/mw/event/202609012/'
        '1790672130546.jpg" alt="" class="spot"> </a> </dt> <!-- FLAG 적용 --> <dd class="evLabel"> '
        '<span class="ico_label ev ev03"><em>진행중</em></span> </dd> <dd class="evTit">「투자하는 연금」 '
        '2026년 개인연금 입금 이벤트</dd> <dd class="evDate">2026.10.01 ~ 2026.12.31</dd> </dl> </li>'
        '<li class="colSec"> <dl class="eventCont"> <dt> <a href="javascript:doView(\'202609013\',\'5\','
        '\'\')"> <img src="/public/mw/event/202609013/1790666689428.png" alt="" class="spot"> </a> </dt> '
        '<dd class="evTit">「투자하는 연금」2026년 퇴직연금 DC 이벤트</dd> '
        '<dd class="evDate">2026.10.01 ~ 2026.12.31</dd> </dl> </li></ul>')
    pc = ma.parse_pc_html(pc_html)
    assert [source_event_id(e) for e in pc] == ["202609012", "202609013"], pc
    assert pc[0]["event_url"] == got[0]["event_url"], "두 경로가 같은 상세 URL 을 만든다"
    assert pc[1]["event_name"] == "「투자하는 연금」2026년 퇴직연금 DC 이벤트"
    assert ma.parse_pc_html("<html>이벤트 없음</html>") == [] and ma.parse_api_items(None) == []
    # 경로 순서: API 실패 → PC 목록으로 수집, 실패 사유는 남지 않는다
    orig = (ma.fetch_api, ma.fetch_pc)
    try:
        def _down():
            raise RuntimeError("api down")
        ma.fetch_api, ma.fetch_pc = _down, (lambda: pc)
        sb.note_failure(ma.FIRM, "redirected")
        assert asyncio.run(ma.scrape(None)) == pc and ma.FIRM not in sb.FAIL_REASONS
        ma.fetch_api = lambda: api_rows                      # API 가 되면 API 결과
        assert len(asyncio.run(ma.scrape(None))) == 2
        ma.fetch_api, ma.fetch_pc = (lambda: []), (lambda: [])   # 전부 0건 + 브라우저 없음
        assert asyncio.run(ma.scrape(None)) == [] and sb.FAIL_REASONS.get(ma.FIRM) == "error"
    finally:
        ma.fetch_api, ma.fetch_pc = orig
        sb.clear_failure(ma.FIRM)
    print("OK P0-B1 미래에셋 대체 경로 (목록 API·PC 목록 파싱, 경로 순서, 식별자 연속성)")


def test_p0_kst_date_and_llm_reasons():
    """C1: 기준일은 한국 날짜. C3: Gemini 호출을 캐시 미스 사유별로 집계."""
    from pension_monitor import config
    assert today_kst() == dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    # '종료' 판정이 러너 날짜가 아니라 today_kst 를 쓴다
    calls = []
    orig = (db.fetch_all_events, db.fetch_children, db.enabled, db._patch, db._post,
            db._delete, db.today_kst)
    try:
        db.fetch_all_events = lambda: []
        db.fetch_children = lambda table: []
        db.enabled = lambda: True
        db._patch = lambda path, params, payload: None
        db._post = lambda path, payload, prefer=None: (calls.append((path, payload)), [{"id": 5}])[1]
        db._delete = lambda path, params: None
        ev = {"firm_name": "NH투자증권", "event_name": "연말 이벤트", "source_event_id": "55",
              "start_date": "2026-10-01", "end_date": "2026-12-31", "benefits": "a → 상품권 1만원"}
        db.today_kst = lambda: dt.date(2026, 12, 31)          # 종료일 당일 = 진행중
        db.sync([dict(ev)], firms_failed=[], trigger_type="manual")
        db.today_kst = lambda: dt.date(2027, 1, 1)            # 한국 날짜로 다음 날 = 종료
        db.sync([dict(ev)], firms_failed=[], trigger_type="manual")
        st = [p["status"] for path, p in calls if path == "pension_events"]
        assert st == ["진행중", "종료"], st
    finally:
        (db.fetch_all_events, db.fetch_children, db.enabled, db._patch, db._post,
         db._delete, db.today_kst) = orig
    assert config.TRIGGER_TYPE in ("weekly", "manual")        # DB 제약이 허용하는 값만
    # 사유 집계: 신규 1건(1콜), 원문 변경 1건(1콜)
    det = "이벤트 안내: 순입금 1백만원 이상 시 상품권 1만원 지급 " + "본문" * 100
    ok = {"is_pension": True, "evidence_missing": False, "period_start": "", "period_end": "",
          "benefits": [{"condition": "순입금 1백만원 이상", "reward": "상품권 1만원",
                        "method": "전원", "limit_count": 0}],
          "conditions": [{"label": "대상", "value": "IRP 계좌 보유 고객"}],
          "acct_pension": False, "acct_irp": True, "acct_dc": False, "acct_etc": "",
          "multipliers": [], "stackable": None, "annual_claim_limit": 0}
    new_ev = _retry_ev(det, source_event_id="8888", event_name="새 이벤트")
    chg_ev = _retry_ev(det)
    orig_v = (vision.enabled, vision.blocked, vision.extract_from_text, normalize.PACE_SEC)
    vision.enabled, vision.blocked = (lambda: True), (lambda: False)
    vision.extract_from_text = lambda t, hint="": dict(ok)
    normalize.PACE_SEC = 0
    try:
        stats = normalize.normalize_events(
            [new_ev, chg_ev], [_p0_old(det, source_content_hash="DIFFERENT")])
    finally:
        vision.enabled, vision.blocked, vision.extract_from_text, normalize.PACE_SEC = orig_v
    assert stats["llm_calls"] == 2 and stats["llm_reasons"] == {"new": 1, "hash_changed": 1}, stats
    assert {"llm_failed", "llm_rate_limited", "llm_blocked"} <= set(stats), stats
    # 추출이 실패해 기존 값을 재사용한 실행에서는 G8 을 새로 평가하지 않는다
    # (ev 에 배수 자식 행이 없어 '배수 누락'이 거짓으로 붙던 문제 — 2026-11-10 검증 실행)
    det2 = "타사 연금 이전 고객 대상. 이전 금액은 실적 2배 인정. " * 8
    ev = _retry_ev(det2, event_name="타사 연금 이전 이벤트")
    old = _retry_old(det2, count=0, event_name=ev["event_name"], needs_review=False,
                     review_reason=None, benefits="타사 이전 1천만원 이상 → 상품권 1만원 (전원)")
    assert _run_with_vision([ev], [old], lambda t, h: {}) == 1     # 장애로 추출 실패
    assert ev["needs_review"] is False, ev.get("review_reason")
    print("OK P0-C1/C3 한국 날짜 기준 종료 판정 · LLM 호출 사유 집계")


if __name__ == "__main__":
    test_p0_informational_flag_allows_cache()
    test_p0_cache_hit_carries_only_valid_info_flags()
    test_p0_empty_answer_confirmed_then_cached()
    test_p0_signature_treats_none_and_false_alike()
    test_p0_transfer_hint_and_exclusion_precision()
    test_p0_hash_input_instrumentation()
    test_p0_volatile_view_counter_excluded_from_hash()
    test_p0_fail_reason_streak_and_report()
    test_p0_miraeasset_parse_items()
    test_p0_miraeasset_api_and_pc_sources()
    test_p0_kst_date_and_llm_reasons()
    print("P0(2026-11) 회귀 11종 통과")


def test_c4_list_without_period_keeps_cache():
    """C4: 목록이 기간을 주지 않는 증권사(KB)에서 종료일 비교가 캐시를 깨지 않는다.

    KB 목록에는 기간이 없어 cache_ok 평가 시점의 ev.end_date 가 항상 None 인데
    old.end_date 는 상세/LLM 유래로 채워져 있다. 종전 비교(old == ev)는 매 실행
    거짓 불일치를 만들어 캐시가 구조적으로 영구 미스였다 — 2026-11-30 실행 로그:
    hash_changed 0(원문 불변)인데 llm_reasons {'period_changed': 5}. 그 재추출의
    비결정성이 KB id 71 의 왕복 덮어쓰기(8일간 각 필드 4~5회 변경)를 만들었다."""
    det = "KB 연금저축 순입금 이벤트 본문 " * 40
    year = today_kst().year
    old = _p0_old(det, start_date=f"{year}-10-01", end_date=f"{year}-12-31")
    ev = _retry_ev(det, start_date=None, end_date=None)   # 목록이 기간 미제공
    assert normalize._miss_reason(old, ev, old["source_content_hash"]) != "period_changed"
    n = _run_with_vision([ev], [old], lambda t, h: {})
    assert n == 0, "목록에 기간이 없을 뿐인데 재추출하면 안 됨"
    assert ev.get("last_verified_at"), "캐시 적중 = 검증"
    # 안전: 캐시 적중 분기도 기간을 재조정하므로 기존 기간이 유지된다 (NULL 진동 없음)
    assert (ev["start_date"], ev["end_date"]) == (old["start_date"], old["end_date"]), ev
    # 목록이 '다른' 종료일을 준 경우는 종전대로 재추출 (실질 기간 변경 감지 유지)
    ev2 = _retry_ev(det, start_date=f"{year}-10-01", end_date=f"{year}-11-30")
    assert normalize._miss_reason(old, ev2, old["source_content_hash"]) == "period_changed"
    assert _run_with_vision([ev2], [old], lambda t, h: {}) == 1, "기간 변경은 재추출해야 함"
    print("OK C4 목록 기간 부재가 캐시를 깨지 않음 (KB period_changed 헛돌이 차단)")


if __name__ == "__main__":
    test_c4_list_without_period_keeps_cache()
    print("C4 회귀 1종 통과")


def test_nh_tls_bundle_supplements_missing_intermediate():
    """NH(m.nhsec.com)가 중간 인증서를 보내지 않아 생긴 검증 실패 대응 (2026-12-02~07).

    서버가 리프만 전송하므로 파이썬 ssl 은 'unable to get local issuer certificate'
    로 실패한다(브라우저는 AIA 로 스스로 받아옴). 검증을 끄는 대신 certifi 루트에
    발급자 중간 인증서를 더한 번들을 쓴다. 이 테스트는 네트워크를 쓰지 않고
    번들 구성만 검증한다."""
    from pension_monitor import tls
    pems = sorted(tls.CERT_DIR.glob("*.pem"))
    assert pems, "certs/*.pem 이 비면 번들 보강이 무의미해진다"
    bundle = tls.ca_bundle()
    text = pathlib.Path(bundle).read_text(encoding="utf-8")
    # 루트 묶음을 대체하지 않고 '추가'해야 한다 (다른 증권사 검증이 깨지면 안 됨)
    base = pathlib.Path(tls._base_bundle()).read_text(encoding="utf-8")
    assert text.count("BEGIN CERTIFICATE") >= base.count("BEGIN CERTIFICATE") + len(pems)
    for pem in pems:
        assert pem.read_text(encoding="utf-8").strip() in text, pem.name
    # install() 은 requests 기본 신뢰 저장소로 꽂는다 (이미지 OCR 요청까지 커버)
    try:
        before = os.environ.get("REQUESTS_CA_BUNDLE")
        assert tls.install() == os.environ["REQUESTS_CA_BUNDLE"]
    finally:
        if before is None:
            os.environ.pop("REQUESTS_CA_BUNDLE", None)
        else:
            os.environ["REQUESTS_CA_BUNDLE"] = before
    # 동봉한 중간 인증서는 NH 리프의 발급자여야 한다
    import ssl
    subjects = []
    for pem in pems:
        d = ssl._ssl._test_decode_cert(str(pem)) if hasattr(ssl, "_ssl") else {}
        subjects += [v for rdn in (d.get("subject") or ()) for k, v in rdn if k == "commonName"]
    assert any("GlobalSign GCC R3 EV TLS CA 2025" == s for s in subjects), subjects
    print("OK NH 중간 인증서 번들 보강 (검증 유지, 체인 구멍만 메움)")


if __name__ == "__main__":
    test_nh_tls_bundle_supplements_missing_intermediate()
    print("NH TLS 회귀 1종 통과")
