# -*- coding: utf-8 -*-
"""불완전한 인증서 체인을 보내는 서버를 위한 CA 번들 보강.

NH투자증권(m.nhsec.com)은 2026-12-01 인증서 재설정 이후 **리프 인증서만**
전송하고 중간 인증서를 보내지 않는다. 브라우저는 AIA(Authority Information
Access)로 중간 인증서를 스스로 받아오지만 파이썬 ssl 모듈은 그 기능이 없어
검증이 실패한다 (운영 로그 2026-12-02~12-07, 4회 연속 수집 실패):

    SSLCertVerificationError: unable to get local issuer certificate

실측 확인 (openssl s_client): 체인 깊이 0 — 리프(CN=www.nhqv.com, SAN 에
m.nhsec.com 포함)만 오고, 발급자 'GlobalSign GCC R3 EV TLS CA 2025' 가 없다.
그 중간 인증서는 리프의 AIA 가 가리키는 GlobalSign 공식 배포본이며, 상위
루트('GlobalSign Root CA - R3')는 certifi 에 이미 들어 있다.

→ certifi 루트 묶음에 이 중간 인증서를 **추가**한 번들을 만들어 쓴다. 검증을
끄는 것이 아니라(verify=False 금지), 서버가 빠뜨린 체인 조각을 우리가 보유한
정식 인증서로 메워 정상 검증을 복구하는 것이다. 중간 인증서가 만료되거나
증권사가 체인을 정상화하면 이 파일만 교체·삭제하면 된다.
"""

import os
import pathlib
import tempfile

CERT_DIR = pathlib.Path(__file__).with_name("certs")
_cached = None


def _base_bundle() -> str:
    """기본 신뢰 저장소 경로. 실행 환경이 지정한 번들을 존중한다."""
    for key in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        p = os.environ.get(key)
        if p and os.path.isfile(p):
            return p
    import certifi
    return certifi.where()


def ca_bundle() -> str:
    """certifi(또는 환경 지정) 루트 + certs/*.pem 을 합친 번들 파일 경로."""
    global _cached
    if _cached and os.path.isfile(_cached):
        return _cached
    extra = sorted(CERT_DIR.glob("*.pem"))
    base = _base_bundle()
    if not extra:
        _cached = base
        return _cached
    fd, path = tempfile.mkstemp(prefix="pension_ca_", suffix=".pem")
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(pathlib.Path(base).read_text(encoding="utf-8"))
        for pem in extra:
            out.write("\n" + pem.read_text(encoding="utf-8").strip() + "\n")
    _cached = path
    return _cached


def install() -> str:
    """프로세스 전체(requests)에 보강 번들을 적용. main 진입점에서 한 번 호출."""
    path = ca_bundle()
    os.environ["REQUESTS_CA_BUNDLE"] = path
    return path
