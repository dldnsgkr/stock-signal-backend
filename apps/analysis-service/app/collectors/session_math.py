"""
거래소 현지 시각 기준 '아직 마감되지 않은 세션' 경계 계산 — 네트워크·DB 를 타지 않는다.

`price_collector` 에서 분리한 이유는 `financial_math` 와 같다(테스트가 yfinance 를
import 하지 않도록).

왜 필요한가 (2026-10-19 KR 시그널 결측):
Actions cron 이 3~7시간 밀려 KR 런이 **KST 자정을 넘기자**, 자정 이후에 받은 종목들만
Yahoo 가 다음 날짜(아직 열리지도 않은 세션)의 봉을 줬다. 데이터 계약은 '최신일' 을
MAX(date) 로 잡으므로 그 날짜의 커버리지가 1,104/2,804 로 계산돼 파이프라인이 중단됐다.
US 는 UTC 자정 전후에 반대로 그날 봉이 빠졌다(cron 이동으로 회피, 2026-10-26).
→ 마감 전 세션의 봉은 '미완성' 으로 보고 저장하지 않는다. 장중 수동 실행 때 생기던
  미완성 당일 봉도 같이 걸러진다.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

# 시장 코드 → (거래소 시간대, 정규장 마감 시각)
EXCHANGE_CLOSE = {
    "KR": (ZoneInfo("Asia/Seoul"), time(15, 30)),
    "US": (ZoneInfo("America/New_York"), time(16, 0)),
}


def exchange_timezone(market_code: str) -> str | None:
    """거래소 시간대 이름. 모르는 시장이면 None"""
    exchange = EXCHANGE_CLOSE.get(market_code)
    return exchange[0].key if exchange else None


def first_unclosed_date(market_code: str, now: datetime | None = None) -> date | None:
    """이 날짜(포함) 이후의 봉은 아직 마감되지 않은 세션이다. 모르는 시장이면 None(거르지 않음).

    봉의 날짜는 yfinance 인덱스의 거래소 현지 날짜다 — 같은 기준으로 비교해야 한다.
    """
    exchange = EXCHANGE_CLOSE.get(market_code)
    if exchange is None:
        return None
    tz, close = exchange
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    return local.date() if local.time() < close else local.date() + timedelta(days=1)
