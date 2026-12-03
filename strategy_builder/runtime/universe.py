"""
관심종목 후보 - 국내 주식형 ETF 중 거래가 활발한 종목 20개 (대시보드에서 체크해 거래 대상으로 고른다)

기준
- 유동성: 초단타는 호가 스프레드가 좁고 체결이 잦아야 한다. 대표 지수·주요 업종(반도체·조선·방산·원자력·
  2차전지 등)에서 거래가 많은 ETF 를 골랐다. 실제 순위는 날마다 바뀌므로 화면의 '거래대금 불러오기'로 확인한다.
- 제외: 레버리지·2X(곱버스 포함), 채권·금리·단기자금, 커버드콜, 해외 지수(장중 가격이 해외 선물·환율을 따라가
  국내 틱 신호와 맞지 않음), 합성(H) 상품.
- 1배 인버스 2종은 양방향(짝) 매매용으로 넣었다 (정방향과 자동으로 짝이 됨).

코드·이름은 KIS 종목 마스터(kospi_code.mst, 그룹 EF)와 대조했다 - VERIFIED_AT.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, List

VERIFIED_AT = "2026-09-29 KIS 종목 마스터 대조"


@dataclass(frozen=True)
class EtfItem:
    """관심종목 후보 ETF 1개 (code: 6자리 종목코드, category: 화면 분류, note: 한 줄 설명)."""

    code: str
    name: str
    category: str
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """API 응답용 dict."""
        return asdict(self)


# 화면 표시 순서 = 분류 순서
ETF_CATALOG: List[EtfItem] = [
    EtfItem("069500", "KODEX 200", "대표지수", "코스피200, ETF 거래대금 최상위권"),
    EtfItem("102110", "TIGER 200", "대표지수", "코스피200"),
    EtfItem("229200", "KODEX 코스닥150", "대표지수", "코스닥150"),
    EtfItem("114800", "KODEX 인버스", "인버스(1배)", "코스피200 하락에 수익, KODEX 200 과 자동 짝"),
    EtfItem("251340", "KODEX 코스닥150선물인버스", "인버스(1배)", "코스닥150 하락에 수익, KODEX 코스닥150 과 자동 짝"),
    EtfItem("091160", "KODEX 반도체", "반도체", "국내 반도체 업종"),
    EtfItem("091230", "TIGER 반도체", "반도체", "국내 반도체 업종"),
    EtfItem("396500", "TIGER 반도체TOP10", "반도체", "반도체 상위 10종목"),
    EtfItem("395160", "KODEX AI반도체TOP2플러스", "반도체", "삼성전자·SK하이닉스 중심"),
    EtfItem("466920", "SOL 조선TOP3플러스", "조선", "조선 3사 중심"),
    EtfItem("494670", "TIGER 조선TOP10", "조선", "조선 상위 10종목"),
    EtfItem("449450", "PLUS K방산", "방산", "국내 방산"),
    EtfItem("433500", "ACE 원자력TOP10", "원자력·전력", "원전 밸류체인"),
    EtfItem("487240", "KODEX AI전력핵심설비", "원자력·전력", "전력기기·설비"),
    EtfItem("305720", "KODEX 2차전지산업", "2차전지", "배터리 밸류체인"),
    EtfItem("364980", "TIGER 2차전지TOP10", "2차전지", "배터리 상위 10종목"),
    EtfItem("091180", "KODEX 자동차", "자동차", "완성차·부품"),
    EtfItem("091170", "KODEX 은행", "금융", "은행·금융지주"),
    EtfItem("244580", "KODEX 바이오", "바이오", "제약·바이오"),
    EtfItem("139260", "TIGER 200 IT", "IT", "코스피200 IT 업종"),
]

# 후보 목록에 들어가면 안 되는 상품 (이름 기준)
EXCLUDED_NAME_PATTERN = re.compile(r"레버리지|2X|울트라|채권|국채|금리|CD|KOFR|머니마켓|커버드콜|\(H\)|합성|미국|나스닥|S&P|차이나|일본")


def catalog() -> List[Dict[str, Any]]:
    """후보 목록 (화면 표시 순서, API 응답용 dict)."""
    return [item.to_dict() for item in ETF_CATALOG]


def catalog_codes() -> List[str]:
    """후보 종목코드 목록 (화면 표시 순서)."""
    return [item.code for item in ETF_CATALOG]
