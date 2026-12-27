"""받은 일봉을 DB 행과 점검용 원자료로 나누는 계산. 네트워크·DB 를 타지 않는다"""
from datetime import date

import numpy as np
import pytest

from app.collectors.price_math import db_rows, fill_last_close, parse_listing, raw_series
from app.engine.checkup import EPOCH, Listed

D = [(date(2026, 12, d) - EPOCH).days for d in (14, 15, 16, 17)]
NAN = float("nan")


def bars(**change):
    b = dict(days=np.array(D), open=np.array([10.0, 11, 12, 13]), high=np.array([11.0, 12, 13, 14]),
             low=np.array([9.0, 10, 11, 12]), close=np.array([10.0, 11, 12, 13]), adj=np.array([5.0, 5.5, 12, 13]),
             volume=np.array([100.0, 200, 300, 400]), split=np.array([0.0, 0, 2, 0]))
    return {**b, **{k: np.array(v) for k, v in change.items()}}


# ── 종가만 비어 온 마지막 봉 ────────────────────────────────
def filled(price=13.5, traded_on=date(2026, 12, 17), **change):
    empty = {"close": [10.0, 11, 12, NAN], "adj": [5.0, 5.5, 12, NAN]}
    return fill_last_close(bars(**{**empty, **change}), price, traded_on)


def test_empty_last_close_takes_the_last_trade_of_that_day():
    b = filled()
    assert b["close"].tolist() == [10, 11, 12, 13.5] and b["adj"].tolist() == [5, 5.5, 12, 13.5]
    assert db_rows(7, b, keep_from=date(2026, 12, 1))[-1]["close"] == 13.5 and raw_series("A", b).days.tolist() == D


@pytest.mark.parametrize("price", [14.0, 14.0001, 12.0, 11.9999])     # 고가·저가와 같은 값이 반올림 때문에 살짝 벗어나 보일 수 있다
def test_close_at_the_high_or_low_is_accepted(price):
    assert filled(price=price)["close"][-1] == price


@pytest.mark.parametrize("change", [
    {"traded_on": date(2026, 12, 16)},          # 그날 체결된 값이 아니다(거래 정지)
    {"traded_on": date(2026, 12, 18)},          # 이미 다음 날 장이 열렸다
    {"traded_on": None}, {"price": None}, {"price": NAN},
    {"price": 14.2}, {"price": 11.8},           # 그날 고가·저가 밖
    {"high": [11.0, 12, 13, NAN]}, {"volume": [100.0, 200, 300, 0]}, {"volume": [100.0, 200, 300, NAN]},
])
def test_doubtful_last_price_is_not_used(change):
    assert np.isnan(filled(**change)["close"][-1]) and np.isnan(filled(**change)["adj"][-1])


def test_close_that_arrived_is_left_alone():
    assert fill_last_close(bars(), 13.9, date(2026, 12, 17))["close"].tolist() == [10, 11, 12, 13]
    assert np.isnan(fill_last_close(bars(close=[10.0, NAN, 12, 13]), 11.0, date(2026, 12, 15))["close"][1])
    nothing = {k: v[:0] for k, v in bars().items()}
    assert len(fill_last_close(nothing, 13.9, date(2026, 12, 17))["days"]) == 0


# ── DB 에 넣을 행: 전과 같은 값(모두 조정한 값)이어야 한다 ─────────────
def test_db_rows_scale_every_price_by_the_same_ratio():
    first = db_rows(7, bars(), keep_from=date(2026, 12, 1))[0]
    assert first == {"stock_id": 7, "date": date(2026, 12, 14), "open": 5.0, "high": 5.5, "low": 4.5,
                     "close": 5.0, "volume": 100, "adj_close": 5.0}


def test_db_rows_keep_only_the_retention_window():
    assert [r["date"].day for r in db_rows(7, bars(), keep_from=date(2026, 12, 16))] == [16, 17]


def test_db_rows_skip_days_with_a_missing_price():
    assert [r["date"].day for r in db_rows(7, bars(open=[10.0, NAN, 12, 13], adj=[5.0, 5.5, 12, NAN]), keep_from=date(2026, 12, 1))] == [14, 16]
    assert [r["date"].day for r in db_rows(7, bars(open=[10.0, 0, 12, 13], close=[10.0, 0, 12, 13], adj=[5.0, 0, 12, 13]), keep_from=date(2026, 12, 1))] == [14, 16, 17]


def test_db_rows_skip_a_price_the_table_would_store_as_zero():
    """price_daily 는 소수 넷째 자리까지다. 2026-12-24 에 0.0000 으로 저장된 한 종목이 미국 실행을 통째로 멈췄다"""
    b = bars(adj=[0.0001, 0.00005, 0.00004, 0.0002])
    assert [r["date"].day for r in db_rows(7, b, keep_from=date(2026, 12, 1))] == [14, 15, 17]


def test_db_rows_use_plain_python_types():
    row = db_rows(7, bars(), keep_from=date(2026, 12, 1))[0]
    assert type(row["open"]) is float and type(row["volume"]) is int and type(row["date"]) is date


# ── 점검용 원자료: 받은 그대로 ───────────────────────────────
def test_raw_keeps_unadjusted_close_and_splits():
    r = raw_series("A", bars())
    assert r.symbol == "A" and r.days.tolist() == D and r.close.tolist() == [10, 11, 12, 13] and r.adj.tolist() == [5, 5.5, 12, 13]
    assert r.volume.tolist() == [100, 200, 300, 400] and r.splits == ((D[2], 2.0),)


def test_raw_needs_only_close_and_adjusted_close():
    # 시험 때 시가·고가·저가는 보지 않았다. 거래량이 비면 0 으로 센다
    r = raw_series("A", bars(open=[NAN, 11, 12, 13], volume=[100, NAN, 300, 400]))
    assert r.days.tolist() == D and r.volume.tolist() == [100, 0, 300, 400]


def test_split_on_a_day_without_a_price_is_kept():
    r = raw_series("A", bars(close=[10.0, 11, NAN, 13]))
    assert r.days.tolist() == [D[0], D[1], D[3]] and r.splits == ((D[2], 2.0),)


def test_reverse_split_is_kept():
    assert raw_series("A", bars(split=[0.0, 0, 0.2, 0])).splits == ((D[2], 0.2),)


def test_infinite_price_is_dropped():
    """무한대가 하나라도 섞이면 600일 동안 날마다 그 시장 전체의 점검이 멈춘다"""
    broken = bars(close=[10.0, float("inf"), 12, 13], adj=[5.0, 5.5, float("inf"), 13])
    assert raw_series("A", broken).days.tolist() == [D[0], D[3]]
    assert [r["date"].day for r in db_rows(7, broken, keep_from=date(2026, 12, 1))] == [14, 17]


def test_raw_carries_the_last_trade_day():
    assert raw_series("A", bars()).last_trade is None
    assert raw_series("A", bars(), date(2026, 12, 18)).last_trade == (date(2026, 12, 18) - date(1970, 1, 1)).days


def test_raw_is_none_without_any_price():
    assert raw_series("A", bars(close=[NAN] * 4)) is None
    assert raw_series("A", bars(close=[0.0] * 4)) is None


# ── 거래소 목록 ─────────────────────────────────────────
def test_listing_gives_the_base_price():
    """기준가 = 현재가 - 전일 대비. 목록이 장중에 만들어졌든 시간외 가격이 섞였든 늘 같은 값이다"""
    noon = {"Code": "5930", "Stocks": 5919637922, "Close": "71,900", "Changes": "-600"}
    evening = {"Code": "000660", "Stocks": "728,002,365", "Close": 180000, "Changes": 2500}
    assert parse_listing([noon, evening], ".KS") == {"005930.KS": Listed(5919637922.0, 72500.0),
                                                     "000660.KS": Listed(728002365.0, 177500.0)}


@pytest.mark.parametrize("price", [{"Close": "-", "Changes": 0}, {"Close": NAN, "Changes": 0}, {"Close": 500}, {"Close": 500, "Changes": 500}])
def test_listing_without_a_base_price(price):
    """장이 열리기 전 목록은 현재가가 비어 있다. 주식 수는 쓴다"""
    assert parse_listing([{"Code": "0126Z0", "Stocks": 1000, **price}], ".KQ") == {"0126Z0.KQ": Listed(1000.0, None)}


def test_listing_without_shares_is_dropped():
    rows = [{"Code": "000001", "Stocks": NAN, "Close": 100, "ChangesRatio": 0}, {"Code": "000002", "Close": 100}, {"Stocks": 5}]
    assert parse_listing(rows, ".KS") == {}
