# -*- coding: utf-8 -*-
"""정규화 v2 — 검증 게이트를 통과한 값만 적재한다 (REDESIGN.md §4).

게이트:
  G1 정크 차단   : '정보 없음' 류(한/영) 응답, 실질 없는 리워드 행 제거
  G2 근거 대조   : 텍스트 추출은 리워드의 수치 토큰이 원문에 존재하는지 검사
  G3 무회귀      : 추출 실패가 기존 양호 값을 덮어쓰지 않음
  G4 기간 신뢰원 : list(신뢰 증권사) > detail(본문 정규식) > llm, 확신 없으면 null
  G5 계좌 보수화 : 명시 신호/LLM OR, '연금' 단독 추정 폐지

산출: 이벤트 dict 에 캐노니컬 텍스트(conditions/benefits) + 구조화 행
(benefit_rows/condition_rows) + 검증 메타(needs_review/review_reason/
extract_method/date_source/last_verified_at/rows_fresh)를 채운다.
"""

import datetime as dt
import re
import time

from . import db, vision
from .classify import (
    extract_period, suspicious_dates, weekday_conflicts, infer_end_from_hold,
    hold_period, source_content_hash, select_content_images, _TRANSFER_HINT, _MULT_HINT,
    _EXCLUDED_SOURCE_RE,
)
from .config import today_kst

# ── 예산 (Gemini 무료 티어 보호 — 기존 운영값 유지) ─────────────────
STRUCT_BUDGET = 40       # 1회 실행 Gemini 호출 상한
# 구조화 전체 시간 예산(초). 이벤트당 텍스트+OCR 2콜 × 6.5s 페이싱 + Gemini 지연으로
# 콜당 실질 ~24초가 든다. 360초로는 전건 재추출(캐시 일괄 무효화) 시 15콜에서 끊겨
# 뒤쪽 증권사가 통째로 누락됐다(2026-09-04 실측: KB·NH·삼성 미처리). 워크플로 타임아웃
# 25분 대비 수집 6분 + 구조화 10분 = 여유 있음.
TIME_BUDGET_SEC = 600
PACE_SEC = 6.5           # 10 RPM 준수 간격
TEXT_MIN = 200           # 이 길이 이상이면 본문 텍스트로 구조화, 미만이면 이미지 OCR
# M4: 같은 원문·스키마(review_retry_key)에 대해 이 횟수 초과 재추출 금지.
# needs_review 플래그가 재발성(원문 오타·LLM 반복 실패)이면 매 배치 예산만
# 잠식하므로, 한도 도달 시 캐시를 허용하되 플래그는 유지한다.
REVIEW_RETRY_LIMIT = 3
# M4 쿨다운: 이 일수마다 재시도 한도를 초기화한다 (영구 고착 방지).
RETRY_COOLDOWN_DAYS = 7
# A5: LLM 이 정상 응답했는데 쓸 수 있는 혜택 행이 0건인 시도가 같은 원문에 대해 이 횟수만큼
# 이어지면 '이 원문에는 추출할 근거가 없다'고 확정하고 원문 해시를 저장한다 → 이후 캐시 적중.
# 종전엔 해시가 신선 추출 성공 때만 저장돼, 근거가 없는 페이지는 영원히 캐시 미스였다
# (운영: NH 「연금계좌3종 개설하기」가 매 실행 텍스트+OCR 2콜, last_verified_at NULL).
EMPTY_CONFIRM_ATTEMPTS = 2

# 목록의 기간 표기를 신뢰하는 증권사 (KB 는 게시일(idt) 혼입 이력 → 불신)
TRUSTED_LIST_DATES = {"미래에셋증권", "NH투자증권", "한국투자증권", "삼성증권"}

# G1: 무의미 응답 패턴 (한/영). 실전(2026-07-05~06)에서 구코드가 "혜택 없음
# (자료 없음)" 류를 재오염시켰는데 당시 패턴에 없어 통과된 사례가 있어 보강.
JUNK_RE = re.compile(
    r"(no\s+(benefits?|conditions?|informations?)|information\s+(found|available)"
    r"|not\s+(found|specified|mentioned|provided)|unknown|n/?a\b"
    r"|없습니다|내용\s*없음|정보\s*없음|정보가\s*없|명시되|확인\s*필요|알\s*수\s*없|해당\s*없"
    r"|혜택\s*없음|자료\s*없음|제공\s*내용\s*없음)", re.I)
# 리워드 실질 토큰 — 하나도 없으면 혜택으로 인정하지 않음
SUBSTANCE_RE = re.compile(
    r"[\d만천백십억,\.]+\s*원|\d+(\.\d+)?\s*%|무료|우대|면제|할인|상품권|쿠폰|포인트"
    r"|캐시백|수수료|지원금|교환권|기프트|커피|아메리카노|이자")


# ── 검토 사유의 두 종류 (A4) ─────────────────────────────────────────────
# 검토 표기는 사람에게 보내는 신호다. 그중 다수는 같은 원문을 다시 추출해도 똑같이 다시
# 붙는 '결정론적' 사유라, 캐시를 막아 봐야 LLM 호출과 문장 요동만 늘린다 (운영 2026-11-09:
# Gemini 12콜 중 4콜이 이 경로, 검토 필요 4~6건이 상시 유지). 아래 표식으로 시작·포함하는
# 사유는 '정보성'으로 분류해 캐시를 허용한다. 표에 없는 사유(추출 실패·근거 불일치·
# 목록 요약 폴백·유실 차단 등)는 종전대로 재추출 대상이다 — 새 사유를 추가했는데 여기
# 분류를 빠뜨리면 보수적으로(= 종전 동작) 재추출된다.
INFORMATIONAL_MARKERS = (
    "기간 불일치(목록",                 # 목록 vs 상세 종료일 — 목록 우선 적용이 이미 결정
    "요일 불일치",                      # 원문 표기 자체의 문제
    "본문 기간 표기의 요일",
    "종료일 추론(잔고유지기간",
    "기간 미확인",
    "기간 충돌(",
    "대상계좌 미확인",
    "조항 원문에 존재하나 추출 누락",   # G8 커버리지
    "수집 제외 증권사",
)
# 캐시 적중 시에는 LLM 응답이 없어 다시 계산할 수 없는 정보성 사유 — 기존 행에서 이월한다.
# (나머지 정보성 사유는 reconcile_period / apply_accounts / check_period_collisions 가
#  캐시 경로에서도 매번 다시 계산하므로 이월하지 않는다: 이월하면 해소된 뒤에도 남는다.)
_CARRY_PERIOD_MISMATCH = "기간 불일치(목록"
_COVERAGE_SUFFIX = " 조항 원문에 존재하나 추출 누락"


def review_parts(reason) -> list:
    """' / ' 로 이어 붙인 검토 사유를 개별 사유로 나눈다."""
    return [p.strip() for p in (reason or "").split(" / ") if p.strip()]


def is_informational(part: str) -> bool:
    return any(m in part for m in INFORMATIONAL_MARKERS)


def blocks_cache(row) -> bool:
    """이 행의 검토 표기가 재추출로 해소될 여지가 있는가 (= 캐시를 막아야 하는가).

    검토 표기가 없으면 False. 사유가 비어 있거나 정보성이 아닌 사유가 하나라도 있으면 True."""
    if not (row or {}).get("needs_review"):
        return False
    parts = review_parts(row.get("review_reason"))
    return not parts or any(not is_informational(p) for p in parts)


def _flag(ev, reason):
    ev["needs_review"] = True
    prev = ev.get("review_reason")
    if not prev:
        ev["review_reason"] = reason
    elif reason not in prev:
        ev["review_reason"] = f"{prev} / {reason}"
    # 리포트 '검토 필요' 섹션 호환 (remarks 노출 경로 유지)
    ev["remarks"] = ev["review_reason"]


def _norm_src(text):
    return re.sub(r"[\s,]", "", text or "")


def _grounded(row, norm_src):
    """G2: 행의 수치 토큰(숫자+단위)이 원문에 존재하는가. 원문 없으면 검사 불가(True)."""
    if not norm_src:
        return True
    blob = f"{row['condition_text']} {row['benefit_text']}"
    for m in re.finditer(r"(\d[\d,\.]*)\s*(만원|천원|백만원|만|천원|원|%|명|회|주|건)?", blob):
        token = m.group(1).replace(",", "") + (m.group(2) or "")
        if len(token) < 2:          # '2' 단독 등 무의미 토큰은 건너뜀
            continue
        if token not in norm_src:
            return False
    return True


def clean_rows(res, source_text=None, source_kind="llm-text"):
    """Gemini 구조화 응답 → 게이트(G1/G2) 통과 행. 반환: (혜택행, 조건행, 근거일치)."""
    out_b, out_c, grounded_all = [], [], True
    for b in (res.get("benefits") or []):
        cond = " ".join(str(b.get("condition") or "").split())
        rew = " ".join(str(b.get("reward") or "").split())
        if not rew or JUNK_RE.search(rew) or JUNK_RE.search(cond):
            continue
        if not (SUBSTANCE_RE.search(rew) or SUBSTANCE_RE.search(cond)):
            continue
        method = b.get("method") if b.get("method") in ("전원", "선착순", "추첨") else None
        try:
            limit = int(b.get("limit_count") or 0) or None
        except (TypeError, ValueError):
            limit = None
        row = {"tier_no": len(out_b) + 1, "condition_text": cond or "-",
               "benefit_text": rew, "award_method": method, "award_limit": limit,
               "source": source_kind}
        if source_kind == "llm-text" and not _grounded(row, _norm_src(source_text)):
            grounded_all = False
        out_b.append(row)
    for c in (res.get("conditions") or []):
        val = " ".join(str(c.get("value") or "").split())
        if not val or JUNK_RE.search(val):
            continue
        label = c.get("label") if c.get("label") in ("대상", "기간", "신청", "유지조건", "한도") else "기타"
        out_c.append({"ord": len(out_c) + 1, "label": label,
                      "value_text": val, "source": source_kind})
    return out_b, out_c, grounded_all


# 배수(승수) 조항 정규화 — enum 밖 값은 '기타'/'인정금액'으로 보수화
_MULT_SOURCE_TYPES = ("타사이전", "타사ISA만기전환", "당사ISA만기전환", "퇴직금입금",
                      "개인납입", "비대면최초신규", "기타")
_MULT_SCOPES = ("인정금액", "리워드금액")


def clean_multipliers(res, source_kind="llm-text"):
    """Gemini multipliers[] → 자식 테이블 적재용 행. 배수 0 이하/무효는 제거."""
    out = []
    for m in (res.get("multipliers") or []):
        try:
            mult = float(m.get("multiplier") or 0)
        except (TypeError, ValueError):
            continue
        if mult <= 0:
            continue
        st = m.get("source_type") if m.get("source_type") in _MULT_SOURCE_TYPES else "기타"
        scope = m.get("scope") if m.get("scope") in _MULT_SCOPES else "인정금액"
        try:
            thr = int(m.get("min_threshold_krw") or 0)
        except (TypeError, ValueError):
            thr = 0
        extra = " ".join(str(m.get("extra_condition") or "").split())
        out.append({"source_type": st, "multiplier": mult, "scope": scope,
                    "min_threshold_krw": thr, "extra_condition": extra,
                    "source": source_kind})
    return out


# G8: 이전 유치형 이벤트가 반드시 담고 있어야 할 조항 (원문엔 있는데 추출엔 없으면 결함).
# 값은 (원문 존재 판정, 추출 존재 판정). 원문 쪽은 엄격하게(오탐 방지), 추출 쪽은 느슨하게
# 본다 — 추출문이 "퇴직금 제외" 대신 "제외: 퇴직금" 처럼 써도 '있다'로 인정해야 하므로.
# 이 조합은 종전보다 표기를 줄이기만 한다(원문 조건이 좁아지고 추출 조건은 그대로).
_REQUIRED_WHEN_TRANSFER = {
    "배수": (_MULT_HINT, _MULT_HINT),
    "제외재원": (_EXCLUDED_SOURCE_RE, re.compile(r"제외|불인정|인정되지|포함되지")),
}


def coverage_preconditions(ev) -> list:
    """G8 의 전제(원문 쪽 조건)가 성립하는 조항 라벨 목록 — 이전 유치형이고 원문에 해당
    조항이 있다. 추출 쪽 누락 여부는 보지 않는다 (check_coverage / 캐시 이월이 각각 판단)."""
    src = ev.get("_detail_text", "") or ""
    if not _TRANSFER_HINT.search((ev.get("event_name") or "") + "\n" + src):
        return []
    return [label for label, (src_rx, _) in _REQUIRED_WHEN_TRANSFER.items()
            if src_rx.search(src)]


def check_coverage(ev):
    """G8: '이전 유치형인데 배수·제외재원이 원문엔 있으나 추출엔 없다'를 결함으로 표기.
    → E1/E2(삼성 배수·제외재원 누락)를 첫 배치부터 needs_review 로 노출."""
    labels = coverage_preconditions(ev)
    if not labels:
        return
    blob = " ".join(str(ev.get(k) or "") for k in
                    ("conditions", "cond_notes", "benefits", "eligibility", "exclusions"))
    if ev.get("multiplier_rows"):
        blob += " 배수 " + " ".join(f"{r['multiplier']}배" for r in ev["multiplier_rows"])
    for label in labels:
        if label == "제외재원" and ev.get("exclusions"):
            continue                      # 타입드 컬럼에 제외 대상이 이미 담겼다
        if not _REQUIRED_WHEN_TRANSFER[label][1].search(blob):
            _flag(ev, f"{label}{_COVERAGE_SUFFIX} — 원문 확인 필요")


def _carry_info_flags(ev, old):
    """캐시 적중 시, 다시 계산할 수 없는 정보성 검토 사유를 기존 행에서 이월한다 (A4).

    - '기간 불일치(목록 vs 상세)': 상세 종료일은 LLM 응답에서만 나온다. 캐시 조건이 종료일·
      원문 동일을 이미 보장하므로 그대로 유효하다.
    - G8 '조항 … 추출 누락': 추출 결과는 그대로이므로 '누락'은 여전히 참이다. 다만 전제
      (이전 유치형 + 원문에 조항 존재)는 현재 규칙으로 다시 확인한다 — 규칙이 정밀해져
      더는 전제가 성립하지 않는 과거 오탐을 캐시가 영구 보존하지 않도록."""
    if not old.get("needs_review"):
        return
    valid = None
    for part in review_parts(old.get("review_reason")):
        if _CARRY_PERIOD_MISMATCH in part:
            _flag(ev, part)
        elif _COVERAGE_SUFFIX in part:
            if valid is None:
                valid = coverage_preconditions(ev)
            if part.split(_COVERAGE_SUFFIX, 1)[0].strip() in valid:
                _flag(ev, part)


def check_period_collisions(events):
    """G7: 같은 증권사에서 시즌 넘버가 다른데 기간이 동일하면 오추출 의심 → 표기."""
    import collections
    buckets = collections.defaultdict(list)
    for ev in events:
        if not (ev.get("start_date") and ev.get("end_date")):
            continue
        base = re.sub(r"시즌\s*\d+|\bv?\d+차\b", "", ev.get("event_name") or "").strip()
        buckets[(ev.get("firm_name"), base, ev["start_date"], ev["end_date"])].append(ev)
    for group in buckets.values():
        if len(group) > 1:
            names = {e["event_name"] for e in group}
            if len(names) > 1:      # 이름은 다른데 기간이 같다
                for ev in group:
                    _flag(ev, f"기간 충돌(동일기간 이벤트: {sorted(names)})")


def _is_trustworthy(text, require_substance=True):
    """캐시 재사용/무회귀 폴백 대상 값이 실제로 신뢰할 만한지 재검사.

    G3(무회귀)는 'DB의 기존 값은 이미 검증됐다'고 가정하지만, 이 파이프라인
    바깥(구코드·수동편집 등)에서 값이 다시 쓰였을 수 있다. '좋아 보이는 값을
    영구 신뢰'하는 구멍을 막기 위해 재사용 직전에도 G1/게이트를 다시 적용한다."""
    t = (text or "").strip()
    if not t or JUNK_RE.search(t):
        return False
    return bool(SUBSTANCE_RE.search(t)) if require_substance else True


def render_benefits(rows):
    """혜택 행 → 캐노니컬 텍스트 ('조건 → 리워드 (방식 N명)' 줄바꿈 구분)."""
    out = []
    for r in rows:
        suffix = ""
        if r.get("award_method"):
            n = f" {r['award_limit']:,}명" if r.get("award_limit") else ""
            suffix = f" ({r['award_method']}{n})"
        elif r.get("award_limit"):
            suffix = f" ({r['award_limit']:,}명)"
        out.append(f"{r['condition_text']} → {r['benefit_text']}{suffix}")
    return "\n".join(out)


def render_conditions(rows):
    return "\n".join(f"{r['label']}: {r['value_text']}" if r["label"] != "기타"
                     else r["value_text"] for r in rows)


def _valid_iso(s, lo, hi):
    try:
        d = dt.date.fromisoformat((s or "").strip())
        return d.isoformat() if lo <= d.year <= hi else None
    except (TypeError, ValueError):
        return None


# 기간 확정 출처는 list/detail 뿐이다 — 그 값만 기존 값을 '교체'할 수 있고,
# llm/hold_inferred/None 은 비어 있는 칸을 채울 수만 있다 (S4 기간 스티키).
def _sticky_period(ev, old, ps, pe, inferred_end=None, bad_dates=()):
    """S4: 확정 출처가 없을 때 기존 DB 기간을 우선 유지하고, 빈 칸만 비확정값으로 채운다.

    실전(07~09월, event_changes 72건 중 62건)에서 KB 이벤트의 start/end 가
    '값 ↔ NULL' 로 매일 진동했다. 상세 fetch 실패·LLM 무응답이 곧바로 NULL 확정으로
    이어졌기 때문이다. 기존 값이 있으면 그것이 새 비확정값보다 항상 우선한다.

    단, G6 요일 검사에서 어긋난 날짜(bad_dates)는 스티키 대상에서 제외한다. 한번
    잘못 적재된 기간이 '기존 값 우선' 규칙에 업혀 영구 고착되면 스스로 회복할 수
    없기 때문이다 (KB id45 시즌3 이 시즌2 기간으로 종료 처리된 실사례).
    반환: True 면 기존 값으로 확정됨(호출자는 더 진행하지 않는다)."""
    if not old:
        return False
    o_start = old.get("start_date")
    o_end = old.get("end_date")
    if o_start in bad_dates:
        o_start = None
    if o_end in bad_dates:
        o_end = None
    if not (o_start or o_end):
        return False
    ev["start_date"] = o_start or ps
    ev["end_date"] = o_end or pe or inferred_end
    ev["date_source"] = old.get("date_source") or ("llm" if (ps or pe) else None)
    return True


def reconcile_period(ev, res, old=None):
    """G4: 기간 신뢰원 규칙. 확신 없으면 비우고 검토 표기 (틀린 날짜 노출 금지).
    old(기존 DB 행)가 주어지면 비확정 출처는 기존 값을 덮지 못한다 (S4)."""
    year = today_kst().year
    text = ev.get("_detail_text", "")
    # G6: 본문의 'YYYY.MM.DD(요일)' 표기와 실제 요일이 어긋나면 표기 (기간 오추출 신호)
    bad_wd = weekday_conflicts(text)
    if bad_wd:
        _flag(ev, f"요일 불일치 {bad_wd}")
    # G6-b: 요일이 어긋난 날짜는 '기간으로 채택하지 않는다'. 표기만 하던 종전 동작에서는
    # 시즌3 본문에 남은 시즌2 기간(2026-06-30(수≠화))이 그대로 end_date 로 적재되고,
    # db.sync 가 그 날짜만 보고 status 를 '종료'로 확정해 아직 게시 중인 이벤트가
    # 리포트에서 통째로 사라졌다 (KB id45 실사례).
    bad_dates = {b.split("(", 1)[0] for b in bad_wd}
    ps = _valid_iso((res or {}).get("period_start"), year - 2, year + 2)
    pe = _valid_iso((res or {}).get("period_end"), year - 1, year + 2)
    if ps in bad_dates:
        ps = None
    if pe in bad_dates:
        pe = None
    if ps and pe and ps > pe:
        ps = pe = None
    # S4: LLM 이 '잔고유지기간'을 이벤트 기간으로 돌려준 경우 거부 (KB 시즌3 재현)
    hold = hold_period(text, year)
    if hold and (ps == hold[0] or pe == hold[1]):
        print(f"[기간] {ev.get('event_name', '')[:24]}: LLM 기간 {ps}~{pe} 이 잔고유지기간과 "
              f"일치 — 거부")
        ps = pe = None
    list_ok = (ev["firm_name"] in TRUSTED_LIST_DATES
               and ev.get("start_date") and ev.get("end_date")
               and not suspicious_dates(ev.get("start_date"), ev.get("end_date")))
    if list_ok:
        ev["date_source"] = "list"
        if pe and pe != ev["end_date"]:
            _flag(ev, f"기간 불일치(목록 {ev['end_date']} vs 상세 {pe}) — 목록 우선 적용")
        return
    # 목록 불신/누락 → 상세 본문 '기간 :' 정규식
    ds, de = extract_period(text)
    if ds in bad_dates or de in bad_dates:
        _flag(ev, "본문 기간 표기의 요일이 실제와 불일치 — 상세 기간 불채택")
        ds = de = None
    if ds and de and not suspicious_dates(ds, de):
        ev["start_date"], ev["end_date"], ev["date_source"] = ds, de, "detail"
        return
    # 이하 비확정 출처(LLM/추론/NULL): 기존 DB 값이 있으면 그것을 유지한다 (S4)
    inferred_end = (infer_end_from_hold(text, year) if not (ps and pe) else None)
    if _sticky_period(ev, old, ps, pe, inferred_end, bad_dates):
        return
    # G9: 정규식/LLM 이 기간을 못 줄 때, 잔고유지기간 시작일 - 1일 로 종료일 역산
    #     (KB 시즌3 등 기간 NULL 방지). 추론값이므로 감사 추적 가능하게 표기만.
    if not (ps and pe):
        if inferred_end:
            # 종료일만 추론했을 뿐 시작일 근거는 없다. 목록에서 온 start_date 는
            # 불신 대상(KB 게시일 혼입)이므로 남기지 않는다 — date_source 는
            # hold_inferred 인데 start 만 list 출처인 혼종을 만들지 않기 위함.
            ev["start_date"], ev["end_date"] = None, inferred_end
            ev["date_source"] = "hold_inferred"
            _flag(ev, f"종료일 추론(잔고유지기간 역산 → {inferred_end}), 시작일 미확인")
            return
    # → LLM 추출 (양끝 모두 유효할 때만)
    if ps and pe:
        ev["start_date"], ev["end_date"], ev["date_source"] = ps, pe, "llm"
        return
    if pe:
        ev["start_date"], ev["end_date"], ev["date_source"] = None, pe, "llm"
        return
    # 확신 없음: 의심스러운 목록 날짜는 노출하지 않는다
    had = ev.get("start_date") or ev.get("end_date")
    if had and suspicious_dates(ev.get("start_date"), ev.get("end_date")):
        ev["start_date"] = ev["end_date"] = None
        ev["date_source"] = None
        _flag(ev, "기간 미확인(목록 날짜 게시일 오인 의심)")
    elif not had:
        ev["date_source"] = None      # 진짜 상시(기간 무표기) — 검토 불요


def apply_accounts(ev, res):
    """G5: 명시 키워드 판정(detect_accounts 결과가 ev 에 선반영됨) OR LLM 판정."""
    for k in ("acct_pension", "acct_irp", "acct_dc"):
        if (res or {}).get(k):
            ev[k] = True
    etc = str((res or {}).get("acct_etc") or "").strip()
    if etc and not ev.get("acct_etc") and not JUNK_RE.search(etc):
        ev["acct_etc"] = etc[:60]
    if not any([ev.get("acct_pension"), ev.get("acct_irp"), ev.get("acct_dc"),
                ev.get("acct_etc")]):
        _flag(ev, "대상계좌 미확인")


def _resolve_banner_images(ev):
    """OCR 대상 이미지 확보: 스크레이퍼 제공(_image_urls) 우선, 없으면 상세 정적 HTML."""
    if ev.get("_image_urls"):
        return ev["_image_urls"][:vision.MAX_IMAGES]
    url = ev.get("_content_url") or ev.get("event_url") or ""
    if not url.startswith("http"):
        return []
    try:
        from urllib.parse import urljoin
        from bs4 import BeautifulSoup
        from .scrapers.static_generic import fetch_html
        soup = BeautifulSoup(fetch_html(url, retries=1), "html.parser")
        cands = [urljoin(url, img.get("src") or img.get("data-src") or img.get("data-original") or "")
                 for img in soup.find_all("img")]
        # 세 수집 경로 공통 규칙(폴더 단위 전량·자연 정렬) — 실행마다 다른 이미지를 집던 churn 제거
        return select_content_images(cands, vision.MAX_IMAGES)
    except Exception as e:
        print(f"[배너] 해상 실패 {ev['event_name'][:24]}: {type(e).__name__}")
        return []


def _needs_ocr(ev, res, b_rows, text):
    """텍스트 추출 성공 여부와 무관하게 이미지 OCR 이 필요한지 판정 (P0-4).

    기존엔 'b_rows 가 비었을 때'만 OCR 했다. 티어표가 텍스트로 나오면 배수
    안내(이미지)를 아예 안 보는 사각이 있었다.

    단, '이전 유치형(_TRANSFER_HINT)' 단독으로 트리거하면 안 된다 — '전환'이
    ISA 연금전환·디폴트옵션 전환 등으로 거의 모든 연금 이벤트에 등장해, 배수가
    실제로 없는 건까지 매번 OCR 1콜을 추가로 태운다(STRUCT_BUDGET 40 기준 처리
    가능 건수 반토막 → 미처리 건이 schema_version 만 갱신되는 사고로 이어짐).
    원문에 실제로 'N배' 가 보이는데 구조화 결과에 없을 때만 이미지를 본다.
    이미지 전용 배수 안내는 텍스트가 빈약해 b_rows 가 비므로 위 분기가 커버한다."""
    if not b_rows:
        return True                                  # 기존 조건 유지
    return bool(_MULT_HINT.search(text)) and not (res or {}).get("multipliers")


# 조건 타입드 컬럼 (docs/pipeline_mapping.md) — 신규 수집분이 직접 채운다
TYPED_COND_FIELDS = ("eligibility", "exclusions", "apply_required",
                     "marketing_consent_required", "annual_cap_krw",
                     "hold_condition", "cond_notes")
# G10 원문 폴백 대상 — 라벨 없는 원문에서도 정규식으로 구조화되는 필드만.
# (cond_notes/eligibility 는 라벨 기반이라 원문 폴백 시 전체 텍스트가 유입됨 → 제외)
_RAW_FALLBACK_FIELDS = ("exclusions", "apply_required",
                        "marketing_consent_required", "annual_cap_krw", "hold_condition")


def _apply_success(ev, b_rows, c_rows, grounded, method,
                   mult_rows=None, stackable=None, annual_claim_limit=None):
    ev["benefit_rows"] = b_rows
    ev["multiplier_rows"] = mult_rows or []
    ev["stackable"] = stackable
    ev["annual_claim_limit"] = (annual_claim_limit or None)
    ev["rows_fresh"] = True
    ev["benefits"] = render_benefits(b_rows)
    # 타입드 조건 컬럼: 백필과 동일 파서를 캐노니컬 라벨 텍스트에 적용 (규칙 이원화 방지).
    # '기간' 라벨 행은 start/end 컬럼과 중복이므로 conditions/자식 행에서 제외
    # (기간 판정은 reconcile_period 가 담당 — pipeline_mapping.md §3).
    from src.backfill_conditions import parse_conditions
    typed = parse_conditions(render_conditions(c_rows))
    for f in TYPED_COND_FIELDS:
        ev[f] = typed[f]
    # G10: LLM 이 conditions 행으로 안 뽑은 타입드 값을 원문에서 직접 재파싱해 보충
    #      (덮어쓰기 아님 — 라벨 기반 결과가 있으면 그 값 우선). E7(마케팅동의 등)
    #      영구 NULL 방지. 단, 라벨 기반 필드(cond_notes/eligibility)는 보충 대상에서
    #      제외한다 — 라벨 없는 원문은 전체가 cond_notes 로 쏟아져 리포트를 오염시키고,
    #      G8 커버리지 검사(blob 에 원문 키워드가 섞임)를 무력화하기 때문. 정규식으로
    #      구조화되는 필드만 보충한다.
    typed_raw = parse_conditions(ev.get("_detail_text", "") or "")
    for f in _RAW_FALLBACK_FIELDS:
        if ev[f] is None:
            ev[f] = typed_raw[f]
    kept = [r for r in c_rows if r["label"] != "기간"]
    for i, r in enumerate(kept, 1):
        r["ord"] = i
    ev["condition_rows"] = kept
    if kept:
        ev["conditions"] = render_conditions(kept)
    ev["extract_method"] = method
    ev["last_verified_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    ev["remarks"] = None
    ev["review_reason"] = None   # 성공 추출은 이전 검토 사유를 해소 — 안 지우면 xlsx에 낡은 사유가 남는다
    if not grounded:
        _flag(ev, "근거 불일치(추출 수치가 원문과 대조 실패)")


def _reuse_cached(ev, old, verified=False):
    """기존 캐노니컬 값을 재사용한다.

    verified=True 는 '원문 해시가 일치해 변경 없음을 확인' 한 경로(캐시 적중)다. 이때도
    last_verified_at 을 갱신한다 — 종전에는 신선 LLM 추출 때만 찍혀서, 원문이 안 바뀐
    이벤트가 리포트에 '수 주간 미검증' 으로 보였다(2026-10 실측: 미래에셋 6건 전부).
    LLM 이 마지막으로 돌아간 시점은 source_content_hash/extract_schema_version 으로
    여전히 식별된다. 재시도 한도 스킵 등 '확인하지 못한' 경로는 갱신하지 않는다."""
    ev["benefits"] = old["benefits"]
    ev["conditions"] = old.get("conditions") or ev.get("conditions")
    ev["extract_method"] = old.get("extract_method")
    ev["remarks"] = None
    # old 의 검토 사유를 기본값으로 물려받되, 호출부에서 old.needs_review 가 True 면
    # 곧이어 _flag() 가 다시 채운다 — False 인 경우 낡은 사유가 안 남도록 여기서 비운다.
    ev["review_reason"] = None
    for k in ("acct_pension", "acct_irp", "acct_dc"):
        if old.get(k):
            ev[k] = True
    if old.get("acct_etc") and not ev.get("acct_etc"):
        ev["acct_etc"] = old["acct_etc"]
    if verified:
        ev["last_verified_at"] = dt.datetime.now(dt.timezone.utc).isoformat()


def detail_fetch_ok(ev) -> bool:
    """S1: 이번 실행에서 상세 원문을 실제로 확보했는가.

    enrich_details 가 `_detail_status` 를 기록한다(ok/empty/error/none). 값이 없는
    경로(예산 소진으로 미조회, 오프라인 테스트)는 내용으로 추정한다: 본문이
    TEXT_MIN 이상이거나 콘텐츠 이미지가 있으면 ok."""
    status = ev.get("_detail_status")
    if status is not None:
        return status == "ok"
    text = (ev.get("_detail_text") or "").strip()
    return len(text) >= TEXT_MIN or bool(ev.get("_image_urls") or ev.get("_screenshot_b64"))


def extraction_order(pension, idx):
    """LLM 예산을 배분할 순서 — '가장 오래 재검증되지 않은 이벤트' 우선.

    종전엔 수집 순서(= 증권사 순서: 미래→한투→삼성→KB→NH)를 그대로 따랐다. 평소엔
    캐시가 대부분 적중해 문제가 없지만, 캐시가 일괄 무효화되는 실행(해시식 변경·스키마
    상향)에서는 앞쪽 증권사가 예산을 모두 쓰고 **뒤쪽 증권사가 통째로 누락**된다
    (2026-09-04 실측: 미래 5건·한투 3건에서 15콜 소진 → KB·NH·삼성 0건 처리).
    그 상태로는 다음 실행에서도 같은 순서로 굶으므로 특정 증권사가 영구히 밀릴 수 있다.

    신규(기존 행 없음)를 먼저, 그다음 last_verified_at 오름차순(오래된 것 우선).
    같은 시각이면 원래 수집 순서를 유지해 결과의 결정론을 지킨다."""
    def key(item):
        i, ev = item
        old = db.find_existing(idx, ev)
        if old is None:
            return (0, "", i)                      # 신규 최우선
        return (1, old.get("last_verified_at") or "", i)

    return [ev for _, ev in sorted(enumerate(pension), key=key)]


def _miss_reason(old, ev, src_hash) -> str:
    """캐시를 쓰지 못한 1차 사유 (관측용 — 판정은 normalize_events 의 cache_ok 가 한다).
    여러 사유가 겹치면 '원문 쪽' 사유를 앞세운다: 원문이 바뀌었으면 플래그와 무관하게
    재추출이 맞고, 원문이 같은데 재추출됐다면 그게 줄여야 할 낭비이기 때문."""
    if old is None:
        return "new"
    if old.get("extract_schema_version") != vision.EXTRACT_SCHEMA_VERSION:
        return "schema"
    if not old.get("source_content_hash"):
        return "never_extracted"
    if old.get("source_content_hash") != src_hash:
        return "hash_changed"
    # cache_ok 와 같은 규칙: 목록이 종료일을 준 경우에만 '기간 변경'으로 본다.
    if ev.get("end_date") is not None and old.get("end_date") != ev.get("end_date"):
        return "period_changed"
    if blocks_cache(old):
        return "flag_retry"
    return "untrusted_value"


def normalize_events(pension, existing):
    """전 이벤트 정규화 오케스트레이션. Gemini 미설정 시 휴리스틱 값 유지 + 기간 규칙만 적용.
    반환: 관측 통계 dict (llm_calls/cache_hits/retry_skips/fetch_failed/llm_reasons)."""
    idx = db.build_index(existing)
    started = time.monotonic()
    n_call, n_cache, n_retry_skip, n_fetch_fail = 0, 0, 0, 0
    reasons = {}             # 캐시 미스 사유 → Gemini 호출 수 (C3)

    def _may_call():
        return (vision.enabled() and not vision.blocked() and n_call < STRUCT_BUDGET
                and time.monotonic() - started <= TIME_BUDGET_SEC)

    for ev in extraction_order(pension, idx):
        old = db.find_existing(idx, ev)
        res = {}
        # S1: 상세 원문을 확보하지 못한 실행은 '내용 변경'이 아니다. 기존 행이 있으면
        # 캐노니컬·기간·재추출 메타를 그대로 유지하고 LLM 도 부르지 않는다.
        # (종전엔 빈 본문의 해시 sha256('|') 가 캐시를 깨고 → 재추출 → 다음 날 또
        #  해시가 바뀌어 재추출 — 하루 실패가 이틀치 overwrite 를 만들었다.)
        # 기존 행이 없으면(신규) 아래 폴백(hint 등)으로 진행하되 원문 해시는 싣지 않아
        # 다음 실행에서 자연히 재시도된다.
        fetch_ok = detail_fetch_ok(ev)
        if not fetch_ok:
            n_fetch_fail += 1
            if old is not None:
                # 기존 값도 _is_trustworthy 재검사(G3) — 정크 재오염분을 영구 전파하지 않음
                if _is_trustworthy(old.get("benefits")):
                    _reuse_cached(ev, old)
                    if old.get("needs_review"):
                        _flag(ev, old.get("review_reason") or "재검증 실패 — 원문 확인 필요")
                else:
                    ev["benefits"] = None
                    ev["extract_method"] = old.get("extract_method") or "none"
                    _flag(ev, "혜택 미확인(상세 원문 미확보) — 원문 확인 필요")
                reconcile_period(ev, res, old)
                apply_accounts(ev, res)
                ev["needs_review"] = bool(ev.get("needs_review"))
                continue
        else:
            # 재추출 트리거 메타: LLM 입력 원문 해시 + 스키마 버전. 캐시 조건이 이 둘을
            # 비교하므로, 조항이 바뀌거나 스키마를 고치면 자동으로 재추출된다 (누락 영구화 방지).
            ev["source_content_hash"] = source_content_hash(ev)
            ev["extract_schema_version"] = vision.EXTRACT_SCHEMA_VERSION
        src_hash = ev.get("source_content_hash")
        # M4: 재시도 카운터의 대상 식별자. old 의 카운터는 같은 키(같은 원문·스키마)에
        # 대한 실패일 때만 유효 — 키가 다르면(원문 변경·스키마 상향) 0으로 간주해
        # 재시도를 재개한다.
        # 쿨다운 버킷을 키에 포함해 한도가 영구 고착되지 않게 한다. 원문·스키마가 그대로면
        # 종전엔 한도 소진 후 영영 재시도하지 않아, 상세 추출이 한 번 실패한 건이 혜택 0건
        # 빈 레코드로 굳었다 (2026-10 실측: 한투 id 78·79 가 3주째 extract_method='hint',
        # review_retry_count=3). 버킷이 바뀌면 카운터가 0 으로 간주돼 다시 최대 3회 시도한다
        # → 간헐 장애는 스스로 회복하고, 비용은 이벤트당 REVIEW_RETRY_LIMIT/쿨다운으로 묶인다.
        retry_key = (f"{src_hash}:{vision.EXTRACT_SCHEMA_VERSION}"
                     f":{today_kst().toordinal() // RETRY_COOLDOWN_DAYS}")
        old_retries = ((old.get("review_retry_count") or 0)
                       if (old and old.get("review_retry_key") == retry_key) else 0)
        # 캐시: 같은 이벤트 + 같은 종료일 + 원문/스키마 불변 + 기존 캐노니컬 양호 → 재호출 생략.
        # source_content_hash/extract_schema_version 불일치면(조항 변경·추출 개선)
        # 재추출을 유발한다. _is_trustworthy 로 old.benefits 정크 여부도 재검사.
        # 검토 표기는 '재추출로 해소될 수 있는 사유'가 있을 때만 캐시를 막는다 (A4).
        #
        # 종료일 비교는 '목록이 종료일을 준 경우'에만 한다 (C4). KB 처럼 목록에 기간이
        # 없는 증권사는 이 시점의 ev.end_date 가 항상 None 이고(기간은 reconcile_period
        # 가 상세/LLM 에서 뒤늦게 채운다) old.end_date 는 채워져 있어, 비교가 매 실행
        # 거짓 불일치를 만들어 캐시가 구조적으로 영구 미스였다. 2026-11-30 실측:
        # hash_changed 0(원문 불변)인데 llm_reasons {'period_changed': 5} — KB 5건이
        # 매 실행 재추출되며 LLM 5콜을 쓰고, 추출 비결정성 때문에 같은 원문이 두 표현
        # 사이를 왕복했다(id 71: 8일간 benefits/conditions 각 4~5회 변경, 추첨 경품
        # 구간 문턱까지 흔들림). 상세 유래 기간 변경은 source_content_hash 가 잡고,
        # 종료 판정은 db.sync 가 end_date 로 하므로 비교를 건너뛰어도 안전하다.
        period_same = (old is not None
                       and (ev.get("end_date") is None
                            or old.get("end_date") == ev.get("end_date")))
        cache_ok = (old
                    and fetch_ok
                    and period_same
                    and old.get("source_content_hash") == src_hash
                    and old.get("extract_schema_version") == vision.EXTRACT_SCHEMA_VERSION
                    and not blocks_cache(old)
                    and _is_trustworthy(old.get("benefits")))
        if cache_ok:
            _reuse_cached(ev, old, verified=True)
            n_cache += 1
            _carry_info_flags(ev, old)
            reconcile_period(ev, res, old)
            apply_accounts(ev, res)
            ev["needs_review"] = bool(ev.get("needs_review"))
            continue
        # M4: 재발성 플래그(needs_review)로 캐시가 영영 미스인 이벤트의 재시도 상한.
        # 같은 원문·스키마에 대해 한도만큼 실패했으면 LLM 을 건너뛰고 기존 상태를
        # 재사용하되, 플래그와 사유는 유지한다 (리포트 '검토 필요' 노출 지속).
        retry_exhausted = (old
                           and old.get("needs_review")
                           and period_same
                           and old_retries >= REVIEW_RETRY_LIMIT)
        if retry_exhausted:
            if _is_trustworthy(old.get("benefits")):
                _reuse_cached(ev, old)
            else:               # 혜택 미확인 류 — 재사용할 값이 없어도 LLM 은 스킵
                ev["benefits"] = None
                ev["extract_method"] = old.get("extract_method") or "none"
            ev["review_retry_count"], ev["review_retry_key"] = old_retries, retry_key
            _flag(ev, old.get("review_reason") or "재검증 실패 — 원문 확인 필요")
            n_retry_skip += 1
            reconcile_period(ev, res, old)
            apply_accounts(ev, res)
            ev["needs_review"] = True
            continue

        b_rows, c_rows, grounded, mult_rows = [], [], True, []
        stackable = annual_claim_limit = None
        attempted = False    # M4: 이번 실행에서 이 이벤트에 LLM 호출이 실제로 있었는가
        answered = False     # A5: LLM 이 (장애 없이) 구조화 응답을 돌려준 호출이 있었는가
        calls_before = n_call
        text = (ev.get("_detail_text") or "").strip()
        # 1) 본문 텍스트 우선 (저비용 + 근거 대조 가능)
        if len(text) >= TEXT_MIN and _may_call():
            if n_call:
                time.sleep(PACE_SEC)
            n_call += 1
            attempted = True
            res = vision.extract_from_text(text, hint=ev["event_name"])
            answered = answered or bool(res)
            b_rows, c_rows, grounded = clean_rows(res, source_text=text, source_kind="llm-text")
            mult_rows = clean_multipliers(res, "llm-text")
            stackable = (res or {}).get("stackable")
            annual_claim_limit = (res or {}).get("annual_claim_limit")
        # 2) 이미지 OCR (최대 3장 1요청). 텍스트 실패 시엔 전체 대체, 텍스트 성공이라도
        #    배수 조항을 못 뽑았으면(이전 유치형/본문 'N배') 배수만 병합한다 (P0-4).
        #    이미지 URL 확보가 불가능했던 건은 렌더링 스크린샷으로 폴백 (KB 이미지 공지 등)
        if _needs_ocr(ev, res, b_rows, text) and _may_call():
            imgs = _resolve_banner_images(ev)
            if not imgs and ev.get("_screenshot_b64"):
                imgs = [{"b64": ev["_screenshot_b64"], "mime": "image/jpeg"}]
            if imgs:
                if n_call:
                    time.sleep(PACE_SEC)
                n_call += 1
                attempted = True
                res2 = vision.extract(imgs, referer=ev.get("event_url") or "",
                                      hint=ev["event_name"])
                answered = answered or bool(res2)
                b2, c2, _ = clean_rows(res2, source_kind="llm-ocr")
                m2 = clean_multipliers(res2, "llm-ocr")
                if b_rows:
                    # 텍스트 티어가 더 정확 → b_rows 덮어쓰지 말고 배수/메타만 보충
                    if m2 and not mult_rows:
                        mult_rows = m2
                    if stackable is None:
                        stackable = (res2 or {}).get("stackable")
                    if not annual_claim_limit:
                        annual_claim_limit = (res2 or {}).get("annual_claim_limit")
                elif b2:
                    res, b_rows, c_rows, grounded = res2, b2, c2, True
                    mult_rows = m2
                    stackable = (res2 or {}).get("stackable")
                    annual_claim_limit = (res2 or {}).get("annual_claim_limit")

        if n_call > calls_before:
            why = _miss_reason(old, ev, src_hash)
            reasons[why] = reasons.get(why, 0) + (n_call - calls_before)
            print(f"[추출] {ev['firm_name']} {ev['event_name'][:24]}: 사유={why} "
                  f"{n_call - calls_before}콜 → {'혜택 ' + str(len(b_rows)) + '행' if b_rows else '행 없음'}")
        if b_rows:
            method = "text" if b_rows[0]["source"] == "llm-text" else "ocr"
            _apply_success(ev, b_rows, c_rows, grounded, method,
                           mult_rows=mult_rows, stackable=stackable,
                           annual_claim_limit=annual_claim_limit)
        else:
            # G3 무회귀: 기존 양호 값 유지 > 목록 요약 폴백 > 미확인 표기.
            # 세 갈래 모두 _is_trustworthy 로 재검사 — '비어있지 않음'만으로
            # 신뢰하면 파이프라인 밖(구코드·수동편집)에서 재유입된 정크를
            # 계속 '양호한 기존값'으로 오인해 영구 전파하게 된다(실전 재현 사례).
            if old and _is_trustworthy(old.get("benefits")):
                _reuse_cached(ev, old)
                if old.get("needs_review"):
                    _flag(ev, old.get("review_reason") or "재검증 실패 — 원문 확인 필요")
                # A5: LLM 은 응답했는데 쓸 행이 없다(장애 아님) + 기존 값은 양호 →
                # '원문에 추출할 근거 없음' 확정 후보. 장애({} 반환)는 후보가 아니다 —
                # 일시 오류로 원문 해시를 굳히면 실제 변경을 놓친다.
                if answered:
                    ev["_empty_answer"] = True
            elif _is_trustworthy(ev.get("benefits")):
                ev["extract_method"] = "heuristic"   # Gemini 미설정/실패 시 휴리스틱 유지
            elif _is_trustworthy(ev.get("_benefits_hint"), require_substance=False):
                ev["benefits"] = ev["_benefits_hint"]
                ev["extract_method"] = "hint"
                _flag(ev, "목록 요약 폴백(상세 추출 실패) — 원문 확인 필요")
            else:
                ev["benefits"] = None
                ev["extract_method"] = "none"
                _flag(ev, "혜택 미확인(본문/이미지 추출 실패) — 원문 확인 필요")

        reconcile_period(ev, res, old)
        apply_accounts(ev, res)
        # G8: 이전 유치형인데 배수·제외재원이 원문엔 있으나 추출엔 없으면 검토 표기.
        # 이번 실행에서 실제로 추출된 결과만 평가한다. 추출이 실패해 기존 값을 재사용한
        # 경우 ev 에는 배수 자식 행이 없어 '배수 누락'이 거짓으로 붙는다(2026-11-10 검증
        # 실행: Gemini 429 로 실패한 삼성 ISA 건). 기존 사유는 위에서 이미 물려받았다.
        if ev.get("rows_fresh"):
            check_coverage(ev)
        # DB NOT NULL 컬럼 — 플래그 미발생 시에도 명시적 False 로 적재 (null 금지)
        ev["needs_review"] = bool(ev.get("needs_review"))
        # M4: 시도 여부를 임시 키로 이월 — 카운터 확정은 G7 이후에 해야 한다
        # (G7 이 루프 밖에서 플래그를 추가하므로 여기서 확정하면 누락).
        # 시도가 없었으면(예산 소진·vision 미설정) 카운터/키를 싣지 않아 db.sync 가
        # 기존 값을 건드리지 않는다 (B1 과 동일한 '미처리 건 보존' 원칙).
        if attempted:
            ev["_retry_attempted"] = True
            ev["_old_retries"] = old_retries
            ev["_retry_key"] = retry_key

    # G7: 동일 증권사 시즌 간 기간 충돌 (이름 다른데 기간 동일) 일괄 검사
    check_period_collisions(pension)
    # M4: 재시도 카운터 확정. 시도가 있었던 이벤트만 대상.
    #  - 검토 표기가 남은 채 추출이 실패했거나, 재추출로 풀 수 있는 사유가 남았으면 +1
    #    (종전 동작 — 한도 REVIEW_RETRY_LIMIT 로 시도 횟수가 묶인다)
    #  - 검토 표기는 없지만 LLM 이 응답했는데 쓸 행이 없어 기존 값을 유지했으면 +1
    #    (A5 — 종전엔 0 으로 리셋돼 '행 없음'만 반복되는 건에 한도도 확정도 안 걸렸다)
    #  - 검토 표기 없이 장애로 응답을 못 받았으면 그대로 둔다 (일시 오류를 '근거 없음'
    #    확인으로 세지 않는다)
    #  - 신선 추출에 성공했고 풀 사유도 없으면 0 으로 리셋
    for ev in pension:
        empty_answer = ev.pop("_empty_answer", False)
        if ev.pop("_retry_attempted", False):
            retry_flag = blocks_cache(ev)
            failed = not ev.get("rows_fresh")
            prev = ev.get("_old_retries", 0)
            if retry_flag or empty_answer or (failed and ev.get("needs_review")):
                count = prev + 1
            elif failed:
                count = prev
            else:
                count = 0
            ev["review_retry_count"] = count
            ev["review_retry_key"] = ev.get("_retry_key")
            # A5: 근거 없음 확정 → db.sync 가 원문 해시·스키마 버전을 저장해 다음 실행부터
            # 캐시 적중. 원문이 바뀌면 해시가 달라져 자동으로 다시 추출한다.
            if empty_answer and not retry_flag and count >= EMPTY_CONFIRM_ATTEMPTS:
                ev["empty_confirmed"] = True
                ev["last_verified_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                print(f"[정규화] {ev['firm_name']} {ev['event_name'][:24]}: 쓸 수 있는 혜택 행 "
                      f"없음 {count}회 확인 — 기존 값 유지, 원문 해시 저장(이후 캐시)")
        ev.pop("_old_retries", None)
        ev.pop("_retry_key", None)
        ev["needs_review"] = bool(ev.get("needs_review"))

    print(f"[정규화] Gemini {n_call}건 호출(사유별 {reasons or '없음'}), 캐시 재사용 {n_cache}건, "
          f"재시도한도 스킵 {n_retry_skip}건, 상세 fetch 실패(기존값 유지) {n_fetch_fail}건")
    return {"llm_calls": n_call, "cache_hits": n_cache,
            "retry_skips": n_retry_skip, "fetch_failed": n_fetch_fail,
            "llm_reasons": reasons,
            # 호출 중 실패한 수(그중 429). 한도 소진으로 추출을 못 한 실행을 요약에서 구분한다
            "llm_failed": vision.CALL_STATS["failed"],
            "llm_rate_limited": vision.CALL_STATS["rate_limited"],
            "llm_blocked": vision.blocked()}
