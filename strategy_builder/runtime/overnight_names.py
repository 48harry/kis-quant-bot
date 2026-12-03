"""
오버나잇 종목 이름표 {코드: 이름} - 의존성 없는 상수만 둔다.

실행기(`overnight`)와 일일 보고서 '오버나잇' 절(`overnight_report`)이 함께 쓴다. 보고서 절이 이름표 때문에 `overnight` 를
import 하면 alloc_runner → core.data_fetcher → kis_auth 까지 딸려 와, KIS 설정 없이 도는 `scripts/analyze_logs.py` 의
하루 보고서가 죽었다(2026-11-20 코드 리뷰).
"""

OVERNIGHT_NAMES = {
    "102110": "TIGER 200",
    "069500": "KODEX 200",
    "143850": "TIGER 미국S&P500선물(H)",
    "133690": "TIGER 미국나스닥100",
    "360750": "TIGER 미국S&P500",
}
