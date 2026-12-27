"""사건번호는 법원마다 따로 매겨진다. 같은 번호라도 법원이 다르면 다른 사건이다.

auction_items 의 기본키가 case_number 단독이라, 저장 전에 법원을 대조해
다른 법원 사건이 기존 행의 가격·기일을 덮어쓰지 않도록 막는다.
"""


def has_detail(raw: dict) -> bool:
    """상세 API 가 HTTP 200 이어도 dma_result 가 빈 경우가 있다. 그런 응답은 저장하면 안 된다."""
    dma = ((raw or {}).get("data") or {}).get("dma_result") or {}
    return bool(dma.get("dspslGdsDxdyInfo") or dma.get("dspslGdsDtsLst"))


def normalize_court(name: str) -> str:
    """'수원지방법원 평택지원' → '평택지원' 처럼 마지막 단위만 남긴다."""
    tokens = str(name or "").split()
    return tokens[-1] if tokens else ""


def is_other_court(existing_court: str, incoming_court: str) -> bool:
    """양쪽 법원을 모두 알고 서로 다를 때만 True."""
    a, b = normalize_court(existing_court), normalize_court(incoming_court)
    return bool(a and b and a != b)
