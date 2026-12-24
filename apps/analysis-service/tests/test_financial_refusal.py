"""재무를 받다가 야후가 거절하면 — 받은 것은 남기고, 받지 못한 종목은 '이번 달 확인함' 으로 치지 않는다(다음 달까지 건너뛰게 된다)"""
import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

pytest.importorskip("yfinance")
pytest.importorskip("sqlalchemy")

from yfinance.exceptions import YFRateLimitError

from app.collectors import financial_collector

LONG_AGO = datetime(2020, 1, 1)


class Db:
    def __init__(self, stocks):
        self.stocks, self.done = stocks, []

    async def execute(self, statement, values=None):
        """첫 조회가 종목 고르기다. 나머지는 비어 있다"""
        rows, self.stocks = self.stocks, []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows), all=lambda: [], scalar=lambda: None, scalar_one_or_none=lambda: None)

    def add(self, row): ...
    async def flush(self): ...

    async def commit(self):
        self.done.append("commit")

    async def rollback(self):
        self.done.append("rollback")


def test_a_refusal_keeps_what_came_and_leaves_the_rest_for_the_next_run(monkeypatch):
    asked = []

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        @property
        def info(self):
            asked.append(self.symbol)
            if self.symbol != "AAA":
                raise YFRateLimitError()
            return {"returnOnEquity": 0.1}

    monkeypatch.setattr(financial_collector.yf, "Ticker", Ticker)
    monkeypatch.setattr(financial_collector, "_upsert_quarterly", lambda *_: asyncio.sleep(0, 0))
    stocks = [SimpleNamespace(id=i, symbol=s, sector="x", industry="x", updated_at=LONG_AGO) for i, s in enumerate(["AAA", "BBB", "CCC"])]
    db = Db(stocks)
    result = asyncio.run(financial_collector.collect_financials(db, "US"))
    assert asked == ["AAA", "BBB"] and result["refused"] is True and result["collected"] == 1 and result["errors"] == 0
    assert [s.updated_at > LONG_AGO for s in stocks] == [True, False, False]
    assert db.done == ["commit"]
