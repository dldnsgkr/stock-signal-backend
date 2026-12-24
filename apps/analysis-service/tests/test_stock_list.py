"""종목 목록을 실제로 받았는지 실행 기록만 보고 알 수 있어야 한다(CI 에는 sqlalchemy 가 없어 건너뛴다)"""
import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("httpx")

from app.collectors import stock_list_collector


class Db:
    def __init__(self, existing):
        self.existing, self.added = existing, []

    async def execute(self, statement):
        return self

    def all(self):
        return self.existing

    def add_all(self, rows):
        self.added += rows

    async def commit(self): ...


def test_the_result_tells_how_many_were_listed():
    """새로 생기거나 이름이 바뀐 종목이 없는 날에도 '못 받음' 과 구별된다"""
    known = SimpleNamespace(symbol="AAA", id=1, name="A", sector=None, industry=None)
    info = {"name": "A", "sector": None, "industry": None, "exchange": "NYSE"}
    result = asyncio.run(stock_list_collector._upsert_stocks(Db([known]), SimpleNamespace(id=1), {"AAA": info}, "US"))
    assert result == {"listed": 1, "added": 0, "updated": 0, "errors": 0}
