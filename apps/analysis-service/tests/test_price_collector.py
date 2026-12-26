"""시세 수집이 야후에 요청을 어떻게 보내는가. 진짜 yfinance 를 쓰되 네트워크 자리만 가짜로 바꾼다(CI 에는 yfinance 가 없어 건너뛴다)"""
import asyncio
from collections import Counter, namedtuple
from datetime import date, datetime, timedelta, timezone

import pytest

pytest.importorskip("yfinance")
pytest.importorskip("sqlalchemy")

from yfinance import data as yahoo
from yfinance.exceptions import YFRateLimitError

from app.collectors import price_collector
from app.engine import run_cache

Row = namedtuple("Row", "id symbol")
DAYS = [int((datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc) + timedelta(days=i)).timestamp()) for i in range(5)]   # 월~금 뉴욕 09:30


class Answer:
    status_code, text = 200, "{}"

    def json(self):
        prices = [10.0, 11, 12, 13, 14]
        meta = {"symbol": "X", "currency": "USD", "instrumentType": "EQUITY", "exchangeTimezoneName": "America/New_York", "timezone": "EST",
                "gmtoffset": -18000, "regularMarketTime": DAYS[-1], "regularMarketPrice": 14.0, "dataGranularity": "1d", "range": "", "validRanges": ["1d", "max"]}
        quote = {k: prices for k in ("open", "high", "low", "close")} | {"volume": [100] * 5}
        return {"chart": {"error": None, "result": [{"meta": meta, "timestamp": DAYS, "indicators": {"quote": [quote], "adjclose": [{"adjclose": prices}]}}]}}


class Db:
    """종목 고르기에는 stocks 를, 나머지에는 아무것도 돌려주지 않는다"""
    def __init__(self, stocks):
        self.stocks = stocks

    async def execute(self, statement, rows=None):
        return self if rows is None else None

    def all(self):
        return self.stocks

    async def commit(self): ...
    async def rollback(self): ...


@pytest.fixture
def yahoo_asked(monkeypatch, tmp_path):
    """refuse["when"](종목, 몇 번째 요청) 이 참이면 야후가 거절한다. 물어본 종목을 차례로 적는다"""
    asked, refuse = [], {"when": lambda symbol, nth: False}

    def get(self, url, params=None, timeout=None, **_):
        symbol = url.rsplit("/", 1)[-1]
        asked.append(symbol)
        if refuse["when"](symbol, Counter(asked)[symbol]):
            raise YFRateLimitError()
        return Answer()

    monkeypatch.setenv("CHECKUP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(yahoo.YfData, "get", get)
    monkeypatch.setattr(yahoo.YfData, "cache_get", get)
    price_collector.yf.set_tz_cache_location(str(tmp_path / "tz"))      # 운영은 늘 새 컴퓨터라 기억해 둔 시간대가 없다
    return asked, refuse


def collect(symbols, offset=0):
    return asyncio.run(price_collector.collect_prices(Db([Row(i, s) for i, s in enumerate(symbols)]), "US", offset=offset, limit=100))


def received():
    return {r.symbol for r in run_cache.load_prices("US")[0]}


def test_each_stock_costs_one_request(yahoo_asked):
    asked, _ = yahoo_asked
    result = collect(["AAA", "BBB", "CCC"])
    assert asked == ["AAA", "BBB", "CCC"] and result["errors"] == 0 and result["refused_at"] is None
    assert received() == {"AAA", "BBB", "CCC"}


def test_a_refusal_ends_the_batch_and_says_where_to_go_on(yahoo_asked):
    """2026-12-24: 거절이 시작된 뒤 쉬지 않고 이어 가 남은 2,067종목을 32초 만에 모두 잃었다. 쉬는 일은 워커가 한다(collect.test.ts)"""
    asked, refuse = yahoo_asked
    refuse["when"] = lambda symbol, nth: symbol == "CCC" and nth == 1
    first = collect(["AAA", "BBB", "CCC", "DDD"], offset=200)
    assert asked == ["AAA", "BBB", "CCC"] and first["refused_at"] == 202 and first["errors"] == 0
    assert collect(["CCC", "DDD"], offset=202)["refused_at"] is None
    assert received() == {"AAA", "BBB", "CCC", "DDD"}


@pytest.mark.parametrize("unclosed_from,last_trade", [(date(2026, 12, 19), date(2026, 12, 18)), (date(2026, 12, 18), None)])
def test_the_last_trade_day_comes_along_unless_that_session_is_still_open(yahoo_asked, monkeypatch, unclosed_from, last_trade):
    monkeypatch.setattr(price_collector, "first_unclosed_date", lambda market: unclosed_from)
    collect(["AAA"])
    (raw,), _ = run_cache.load_prices("US")
    assert raw.last_trade == (last_trade and (last_trade - date(1970, 1, 1)).days)
