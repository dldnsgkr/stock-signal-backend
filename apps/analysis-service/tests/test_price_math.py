"""받은 일봉을 DB 행과 점검용 원자료로 나누는 계산. 네트워크·DB 를 타지 않는다"""
from datetime import date

import numpy as np

from app.collectors.price_math import db_rows, parse_listing, raw_series
from app.engine.checkup import EPOCH, Listed

D = [(date(2026, 12, d) - EPOCH).days for d in (14, 15, 16, 17)]
NAN = float("nan")


def bars(**change):
    b = dict(days=np.array(D), open=np.array([10.0, 11, 12, 13]), high=np.array([11.0, 12, 13, 14]),
             low=np.array([9.0, 10, 11, 12]), close=np.array([10.0, 11, 12, 13]), adj=np.array([5.0, 5.5, 12, 13]),
             volume=np.array([100.0, 200, 300, 400]), split=np.array([0.0, 0, 2, 0]))
    return {**b, **{k: np.array(v) for k, v in change.items()}}


# ── DB 에 넣을 행: 전과 같은 값(모두 조정한 값)이어야 한다 ─────────────
def test_db_rows_scale_every_price_by_the_same_ratio():
    first = db_rows(7, bars(), keep_from=date(2026, 12, 1))[0]
    assert first == {"stock_id": 7, "date": date(2026, 12, 14), "open": 5.0, "high": 5.5, "low": 4.5,
                     "close": 5.0, "volume": 100, "adj_close": 5.0}


def test_db_rows_keep_only_the_retention_window():
    assert [r["date"].day for r in db_rows(7, bars(), keep_from=date(2026, 12, 16))] == [16, 17]


def test_db_rows_skip_days_with_a_missing_price():
    assert [r["date"].day for r in db_rows(7, bars(open=[10.0, NAN, 12, 13], adj=[5.0, 5.5, 12, NAN]), keep_from=date(2026, 12, 1))] == [14, 16]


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


def test_raw_is_none_without_any_price():
    assert raw_series("A", bars(close=[NAN] * 4)) is None
    assert raw_series("A", bars(close=[0.0] * 4)) is None


# ── 거래소 목록 ─────────────────────────────────────────
def test_listing_reads_both_column_spellings():
    new = {"Code": "5930", "Stocks": 5919637922, "Close": "71,900", "ChangesRatio": 4.21}
    old = {"Code": "000660", "Stocks": "728,002,365", "Close": 180000, "ChagesRatio": "-1.5"}
    assert parse_listing([new, old], ".KS") == {"005930.KS": Listed(5919637922.0, 71900.0, 0.0421),
                                                "000660.KS": Listed(728002365.0, 180000.0, -0.015)}


def test_morning_listing_has_no_close():
    row = {"Code": "0126Z0", "Stocks": 1000, "Close": "-", "ChangesRatio": "-"}
    assert parse_listing([row], ".KQ") == {"0126Z0.KQ": Listed(1000.0, None, None)}


def test_listing_without_shares_is_dropped():
    rows = [{"Code": "000001", "Stocks": NAN, "Close": 100, "ChangesRatio": 0}, {"Code": "000002", "Close": 100}, {"Stocks": 5}]
    assert parse_listing(rows, ".KS") == {}
