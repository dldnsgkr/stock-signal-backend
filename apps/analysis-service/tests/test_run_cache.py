"""이번 실행에서 받은 원자료를 임시 파일로 남기고 되읽기"""
import numpy as np
import pytest

from app.engine import run_cache
from app.engine.checkup import Listed, Raw


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKUP_CACHE_DIR", str(tmp_path))
    return tmp_path


def raw(symbol, n, splits=(), last_trade=None):
    k = np.arange(n)
    return Raw(symbol, 20000 + k, 100.0 + k, 50.0 + k, 1e6 + k, tuple(splits), last_trade)


def same(a, b):
    assert a.symbol == b.symbol and a.splits == b.splits and a.last_trade == b.last_trade
    for name in ("days", "close", "adj", "volume"):
        assert np.array_equal(getattr(a, name), getattr(b, name)), name


def test_prices_come_back_exactly():
    want = [raw("A", 3), raw("B", 400, [(20001, 2.0), (20050, 0.1)], last_trade=20401), raw("0126Z0.KQ", 1)]
    run_cache.save_prices("KR", 0, want, {"A": "EQUITY", "B": None, "0126Z0.KQ": "ETF"})
    got, kinds = run_cache.load_prices("KR")
    assert len(got) == 3
    for a, b in zip(want, got):
        same(a, b)
    assert kinds == {"A": "EQUITY", "B": None, "0126Z0.KQ": "ETF"}


def test_batches_add_up_and_a_retried_batch_replaces_itself():
    run_cache.save_prices("US", 0, [raw("A", 3)], {"A": "EQUITY"})
    run_cache.save_prices("US", 100, [raw("B", 3)], {"B": "EQUITY"})
    run_cache.save_prices("US", 0, [raw("A", 5)], {"A": "EQUITY"})
    got, _ = run_cache.load_prices("US")
    assert [(r.symbol, len(r.days)) for r in got] == [("A", 5), ("B", 3)]


def test_same_symbol_in_two_batches_is_read_once():
    run_cache.save_prices("US", 0, [raw("A", 3)], {"A": "EQUITY"})
    run_cache.save_prices("US", 100, [raw("A", 5)], {"A": "EQUITY"})
    got, _ = run_cache.load_prices("US")
    assert [(r.symbol, len(r.days)) for r in got] == [("A", 5)]


def test_empty_batch_is_fine():
    run_cache.save_prices("US", 0, [], {})
    assert run_cache.load_prices("US") == ([], {})


def test_markets_do_not_mix_and_reset_clears_one():
    run_cache.save_prices("KR", 0, [raw("A", 3)], {"A": None})
    run_cache.save_prices("US", 0, [raw("B", 3)], {"B": None})
    run_cache.save_listing("KR", {"A": Listed(1.0, 2.0)})
    run_cache.reset("KR")
    assert run_cache.load_prices("KR") == ([], {}) and run_cache.load_listing("KR") is None
    assert [r.symbol for r in run_cache.load_prices("US")[0]] == ["B"]


def test_reset_leaves_other_files_alone(folder):
    (folder / "KR").mkdir()
    (folder / "KR" / "memo.txt").write_text("남의 것")
    run_cache.reset("KR")
    assert (folder / "KR" / "memo.txt").exists()


def test_listing_comes_back_exactly():
    want = {"005930.KS": Listed(5919637922.0, 72500.0), "0126Z0.KQ": Listed(1000.0, None)}
    run_cache.save_listing("KR", want)
    assert run_cache.load_listing("KR") == want


def test_nothing_saved_yet():
    assert run_cache.load_prices("KR") == ([], {}) and run_cache.load_listing("KR") is None
