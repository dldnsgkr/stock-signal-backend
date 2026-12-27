"""점검 결과를 DB 에 저장하는 부분. 로컬 Postgres 가 있어야 돈다:

  CHECKUP_IT_DATABASE_URL=postgresql://$(whoami)@127.0.0.1:5432/checkup_it pytest tests/test_checkup_store.py

시험마다 트랜잭션 하나를 열어 실제 마이그레이션 파일로 표를 만들고, 끝나면 통째로 되돌린다.
"""
import asyncio
import math
import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import pytest

URL = os.getenv("CHECKUP_IT_DATABASE_URL", "")
if not URL:
    pytest.skip("CHECKUP_IT_DATABASE_URL 이 없음", allow_module_level=True)
if urlsplit(URL).hostname not in ("127.0.0.1", "localhost"):
    raise RuntimeError("시험은 로컬 DB 에서만 돌린다")

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.collectors.dart_math import Fin
from app.collectors.financial_collector import _upsert_shares
from app.engine import checkup_store, run_cache
from app.engine.checkup import EPOCH, RULE_VERSION, Listed, Raw
from app.routers.checkup import CheckupRequest, run_checkup

MIGRATION = Path(__file__).resolve().parents[3] / "apps/api/prisma/migrations/20261223_add_checkup_tables/migration.sql"
NEW_TABLES = "check_outcomes, stock_checks, stock_facts, check_runs, kr_financials"


def weekdays(start, n):
    out = [start + timedelta(days=i) for i in range(2 * n)]
    return np.array([(d - EPOCH).days for d in out if d.weekday() < 5][:n])


DAYS = weekdays(date(2025, 12, 1), 380)
YEAR_END = int(np.searchsorted(DAYS, (date(2026, 12, 31) - EPOCH).days))   # 1년 기록(252거래일)이 쌓인 뒤의 월말
TODAY = YEAR_END + 5


def as_date(i):
    return EPOCH + timedelta(days=int(DAYS[i]))


# ── 시험마다 DB 를 빌렸다가 되돌린다 ────────────────────────
def in_db(fn):
    def test(tmp_path, monkeypatch):
        monkeypatch.setenv("CHECKUP_CACHE_DIR", str(tmp_path))
        asyncio.run(_borrow(fn))
    test.__name__, test.__doc__ = fn.__name__, fn.__doc__
    return test


async def _borrow(fn):
    engine = create_async_engine(URL.replace("postgresql://", "postgresql+asyncpg://"), poolclass=NullPool)
    async with engine.connect() as conn:
        outer = await conn.begin()
        try:
            sql = "\n".join(line for line in MIGRATION.read_text().splitlines() if not line.startswith("--"))
            for part in [f"DROP TABLE IF EXISTS {NEW_TABLES} CASCADE", "TRUNCATE stocks, markets CASCADE", *sql.split(";")]:
                if part.strip():
                    await conn.exec_driver_sql(part)
            await conn.exec_driver_sql("INSERT INTO markets (id, code, name) VALUES (1, 'US', '미국'), (2, 'KR', '한국')")
            async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint") as db:
                await fn(db)
        finally:
            await outer.rollback()
    await engine.dispose()


# ── 손으로 만든 시세 ────────────────────────────────────────
def stock(symbol, wobble=0.01, closes=None, volume=1e8, splits=()):
    c = np.full(len(DAYS), 100.0) if closes is None else np.array(closes, float)
    c = c * np.where(np.arange(len(DAYS)) % 2, 1 + wobble, 1.0)
    return Raw(symbol, DAYS, c, c.copy(), np.full(len(DAYS), float(volume)), tuple(splits))


def crowd(market, n=12):
    return [stock(f"1{i:04d}0.KS" if market == "KR" else f"C{i}", 0.010 + i * 0.0005) for i in range(n)]


def half_priced(symbol):
    """2.5배로 올랐다가 제자리 가까이 내려온 종목 — 고점 대비 반토막이지만 1년 하락 흐름은 아니다"""
    i = np.arange(len(DAYS))
    return stock(symbol, closes=np.select([i < TODAY - 150, i < TODAY - 60], [100.0, 250.0], 110.0))


async def add_stocks(db, market, raws):
    for i, r in enumerate(raws):
        await db.execute(text("INSERT INTO stocks (id, market_id, symbol, name, updated_at) VALUES (:i, :m, :s, :s, now())"),
                         {"i": i + 1, "m": 1 if market == "US" else 2, "s": r.symbol})


def cut(raws, last):
    """last 번째 거래일까지만 받은 것처럼"""
    return [r._replace(days=r.days[:last + 1], close=r.close[:last + 1], adj=r.adj[:last + 1], volume=r.volume[:last + 1],
                       last_trade=int(DAYS[last]) if r.last_trade is None else r.last_trade) for r in raws]


async def run(db, market, raws, last=TODAY, listing=True, shares=1e6):
    raws = cut(raws, last)
    run_cache.reset(market)
    run_cache.save_prices(market, 0, raws, {r.symbol: "EQUITY" for r in raws})
    if market == "KR" and listing:
        run_cache.save_listing(market, {r.symbol: Listed(shares, float(r.close[-2])) for r in raws})
    return await checkup_store.run(db, market)


async def rows(db, sql, **params):
    return [tuple(r) for r in (await db.execute(text(sql), params)).all()]


async def one(db, sql, **params):
    (row,) = await rows(db, sql, **params)
    return row


async def add_record(db, symbol, i, reasons):
    """i 번째 거래일에 점검한 기록을 넣는다"""
    await db.execute(text("""
        WITH r AS (INSERT INTO check_runs (market, session_date, rule_version, status) VALUES ('US', :d, :rule, 'OK') RETURNING id)
        INSERT INTO stock_checks (stock_id, session_date, market, run_id, vol_grade, reasons, reason_count, turnover20)
        SELECT s.id, :d, 'US', r.id, 1, :reasons, :n, 1e7 FROM stocks s, r WHERE s.symbol = :symbol"""),
        {"d": as_date(i), "symbol": symbol, "reasons": reasons, "n": len(reasons), "rule": RULE_VERSION})


# ── 같은 날을 다시 돌려도 ───────────────────────────────────
@in_db
async def test_run_twice_keeps_one_set(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    first = await run(db, "US", raws)
    assert first == {"status": "OK", "session": as_date(TODAY).isoformat(), "eligible": 12, "hold": [], "notes": [], "not_ok_streak": 0}
    await db.execute(text("UPDATE check_runs SET notified_at = '2027-01-08'"))
    before = await rows(db, "SELECT id, notified_at FROM check_runs"), await rows(db, "SELECT stock_id, run_id, vol_grade FROM stock_checks ORDER BY 1")
    assert await run(db, "US", raws) == first
    assert before == (await rows(db, "SELECT id, notified_at FROM check_runs"), await rows(db, "SELECT stock_id, run_id, vol_grade FROM stock_checks ORDER BY 1"))
    assert len(before[1]) == 12


@in_db
async def test_rerun_with_fewer_eligible_removes_old_rows(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    await run(db, "US", raws)
    raws[0] = stock(raws[0].symbol, volume=10)                      # 하루 거래대금이 1,000달러뿐
    assert (await run(db, "US", raws))["eligible"] == 11
    assert await one(db, "SELECT count(*) FROM stock_checks") == (11,)
    assert await one(db, "SELECT status FROM stock_facts WHERE stock_id = 1") == ("LOW_TURNOVER",)


@in_db
async def test_ok_day_is_not_downgraded_by_a_later_hold(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    await run(db, "US", raws)
    for r in raws:
        r.volume[TODAY] = 0
    assert (await run(db, "US", raws))["status"] == "HELD"
    assert await one(db, "SELECT status, eligible_count, note FROM check_runs") == ("OK", 12, None)
    assert await one(db, "SELECT count(*) FROM stock_checks") == (12,)


@in_db
async def test_a_trading_day_without_bars_is_held_under_its_own_date(db):
    """장이 열렸는데 시세가 오지 않은 날. 앞 거래일을 또 정상이라고 하지 않고 그날을 보류로 남긴다"""
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    await run(db, "US", raws, TODAY - 1)
    held = await run(db, "US", [r._replace(last_trade=int(DAYS[TODAY])) for r in raws], TODAY - 1)
    assert (held["status"], held["session"], held["not_ok_streak"]) == ("HELD", as_date(TODAY).isoformat(), 1)
    assert await rows(db, "SELECT session_date, status FROM check_runs ORDER BY 1") == [(as_date(TODAY - 1), "OK"), (as_date(TODAY), "HELD")]


@in_db
async def test_tells_when_the_last_trade_days_stop_coming(db):
    """야후나 yfinance 의 형식이 바뀌어 체결일이 오지 않으면, 시세가 한 줄도 오지 않은 거래일을 휴장일로 읽게 된다"""
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    for unknown, told in ((6, False), (7, True)):
        result = await run(db, "US", [r._replace(last_trade=-1) if i < unknown else r for i, r in enumerate(raws)])
        assert result["status"] == "OK" and any("체결일" in n for n in result["notes"]) is told


@in_db
async def test_a_stock_we_knew_before_its_first_price_is_not_called_new(db):
    raws = crowd("US")
    for i in (0, 1):
        raws[i] = raws[i]._replace(**{k: getattr(raws[i], k)[TODAY - 99:TODAY + 1] for k in ("days", "close", "adj", "volume")})
    await add_stocks(db, "US", raws)
    await db.execute(text("UPDATE stocks SET created_at = :d WHERE id = 1"), {"d": as_date(TODAY - 200)})
    await db.execute(text("UPDATE stocks SET created_at = :d WHERE id = 2"), {"d": as_date(TODAY - 99)})
    await run(db, "US", raws)
    got = await rows(db, "SELECT 'NEW' = ANY(c.reasons), 'NEW' = ANY(c.unknown), f.listed_on FROM stock_checks c JOIN stock_facts f USING (stock_id) WHERE stock_id < 3 ORDER BY stock_id")
    assert got == [(False, True, None), (True, False, as_date(TODAY - 99))]


# ── 새로 생긴 이유 ──────────────────────────────────────────
@pytest.mark.parametrize("ago,new", [(21, ["HALF"]), (20, [])])
def test_new_reasons_looks_back_twenty_sessions(ago, new, tmp_path, monkeypatch):
    async def check(db):
        raws = [half_priced("FELL"), *crowd("US")]
        await add_stocks(db, "US", raws)
        await add_record(db, "FELL", TODAY - ago, ["HALF"])
        await add_record(db, "FELL", TODAY - 5, [])
        for _ in range(2):                                          # 같은 날을 다시 돌려도 '새로 생김' 이 사라지지 않는다
            await run(db, "US", raws)
            assert await one(db, "SELECT reasons, new_reasons, reason_count FROM stock_checks WHERE stock_id = 1 AND session_date = :d", d=as_date(TODAY)) == (["HALF"], new, 1)
    in_db(check)(tmp_path, monkeypatch)


@in_db
async def test_first_record_has_no_new_reasons(db):
    raws = [half_priced("FELL"), *crowd("US")]
    await add_stocks(db, "US", raws)
    await run(db, "US", raws)
    assert await one(db, "SELECT reasons, new_reasons FROM stock_checks WHERE stock_id = 1") == (["HALF"], [])


# ── 보류와 실패 ─────────────────────────────────────────────
@in_db
async def test_held_day_leaves_facts_untouched(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    await run(db, "US", raws, TODAY - 3)
    facts = await rows(db, "SELECT * FROM stock_facts ORDER BY stock_id")
    for r in raws:
        r.volume[TODAY - 2:TODAY] = 0
    held = await run(db, "US", raws, TODAY - 2)
    assert (held["status"], held["not_ok_streak"]) == ("HELD", 1) and held["hold"]
    assert (await run(db, "US", raws, TODAY - 1))["not_ok_streak"] == 2
    assert await rows(db, "SELECT * FROM stock_facts ORDER BY stock_id") == facts
    assert await rows(db, "SELECT session_date, status, note <> '' FROM check_runs ORDER BY 1") == [
        (as_date(TODAY - 3), "OK", None), (as_date(TODAY - 2), "HELD", True), (as_date(TODAY - 1), "HELD", True)]
    assert await one(db, "SELECT count(DISTINCT session_date) FROM stock_checks") == (1,)
    assert (await run(db, "US", raws))["not_ok_streak"] == 0


@in_db
async def test_failed_run_is_recorded(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    await db.execute(text("INSERT INTO price_daily (stock_id, date, open, high, low, close, volume) VALUES (1, :d, 1, 1, 1, 1, 1)"), {"d": as_date(TODAY)})
    await db.commit()
    run_cache.reset("US")
    with pytest.raises(HTTPException) as e:                         # 받은 시세가 하나도 없다
        await run_checkup(CheckupRequest(market="US"), db)
    assert e.value.status_code == 500 and e.value.detail["not_ok_streak"] == 1
    status, session, note = await one(db, "SELECT status, session_date, note FROM check_runs")
    assert (status, session) == ("FAILED", as_date(TODAY)) and "시세" in note


@in_db
async def test_hold_when_far_fewer_than_recent_days(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    add = "INSERT INTO check_runs (market, session_date, rule_version, status, eligible_count) VALUES ('US', :d, :rule, 'OK', 100)"
    for i in range(4):
        await db.execute(text(add), {"d": as_date(TODAY - 9 + i), "rule": RULE_VERSION})
    for _ in range(2):                                                  # 견줄 날이 네 번뿐이다. 다시 돌려도 자기 자신은 세지 않는다
        assert (await run(db, "US", raws, TODAY - 5))["status"] == "OK"
    assert (await run(db, "US", raws))["status"] == "HELD"              # 100 100 100 100 12 → 보통 100


@in_db
async def test_hold_when_a_batch_never_arrived(db):
    """100종목 묶음의 요청이 통째로 실패한 날. 이튿날 같은 묶음이 또 빠져도 정상으로 나가면 안 된다"""
    raws = crowd("KR", 40)
    await add_stocks(db, "KR", raws)
    # 상장폐지된 셋(101~103, 옛 가격만 있음)과 시세가 온 적 없는 다섯(104~108)은 기다리지 않는다
    await db.execute(text("INSERT INTO stocks (id, market_id, symbol, name, is_active, updated_at) SELECT 100 + i, 2, 'X' || i, 'X', i > 3, now() FROM generate_series(1, 8) i"))
    await db.execute(text("INSERT INTO price_daily (stock_id, date, open, high, low, close, volume) SELECT id, :d, 1, 1, 1, 1, 1 FROM stocks WHERE id <= 103"), {"d": as_date(TODAY - 5)})
    first = await run(db, "KR", raws[3:], TODAY - 4)                    # 첫 실행 — 지난 점검이 없어 price_daily 와 견준다
    assert first["status"] == "HELD" and "못 받은" in first["hold"][0]
    assert (await run(db, "KR", raws[2:], TODAY - 4))["status"] == "OK"  # 2/40 = 5% 까지는 내보낸다
    for t in (TODAY - 3, TODAY - 2):
        assert (await run(db, "KR", raws[5:], t))["status"] == "HELD"
    await db.execute(text("UPDATE stocks SET is_active = false WHERE id <= 5"))     # 상장폐지된 종목은 기다리지 않는다
    assert (await run(db, "KR", raws[5:], TODAY - 1))["status"] == "OK"


@in_db
async def test_older_prices_do_not_overwrite_a_newer_day(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    await run(db, "US", raws)
    assert (await run(db, "US", raws, TODAY - 1))["status"] == "HELD"
    assert await one(db, "SELECT DISTINCT session_date FROM stock_facts") == (as_date(TODAY),)


# ── 월말 복사와 채점 ────────────────────────────────────────
@in_db
async def test_month_end_copied_once(db):
    raws = [half_priced("FELL"), *crowd("US")]
    await add_stocks(db, "US", raws)
    await run(db, "US", raws, YEAR_END)
    assert await rows(db, "SELECT * FROM check_outcomes") == []
    for last in (YEAR_END + 1, YEAR_END + 1, YEAR_END + 2):         # 새해 첫 거래일을 두 번 돌려도
        await run(db, "US", raws, last)
        assert await one(db, "SELECT count(*), min(session_date), max(session_date) FROM check_outcomes") == (13, as_date(YEAR_END), as_date(YEAR_END))
    assert await one(db, "SELECT market, rule_version, reasons, reason_count, scored_at FROM check_outcomes WHERE stock_id = 1") == ("US", RULE_VERSION, ["HALF"], 1, None)


@in_db
async def test_outcomes_scored_after_sixty_one_sessions(db):
    path = np.full(len(DAYS), 100.0)
    path[YEAR_END + 1:] = 200                                       # 산 날의 값
    path[YEAR_END + 30], path[YEAR_END + 61] = 130, 250             # 도중 -35%, 60거래일 뒤 +25%
    raws = [stock("PATH", wobble=0, closes=path), *crowd("US")]
    raws[1].volume[YEAR_END + 1] = 0                                # 산 날 거래가 없던 종목
    await add_stocks(db, "US", raws)
    await run(db, "US", raws, YEAR_END)
    await run(db, "US", raws, YEAR_END + 1)
    await run(db, "US", raws, YEAR_END + 60)
    assert await one(db, "SELECT count(*) FROM check_outcomes WHERE scored_at IS NOT NULL AND session_date = :d", d=as_date(YEAR_END)) == (0,)
    await run(db, "US", raws, YEAR_END + 61)
    get = "SELECT entry_date, min_ret_60, ret_60, scored_at IS NOT NULL FROM check_outcomes WHERE stock_id = :i AND session_date = :d"
    entry, low, end, scored = await one(db, get, i=1, d=as_date(YEAR_END))
    assert (entry, float(low), float(end), scored) == (as_date(YEAR_END + 1), -0.35, 0.25, True)
    assert await one(db, get, i=2, d=as_date(YEAR_END)) == (as_date(YEAR_END + 1), None, None, True)
    raws[0].adj[YEAR_END + 30] = raws[0].close[YEAR_END + 30] = 150    # 나중에 시세가 고쳐져도 성적은 그대로
    await run(db, "US", raws, YEAR_END + 62)
    assert float((await one(db, get, i=1, d=as_date(YEAR_END)))[1]) == -0.35


@in_db
async def test_outcome_waits_while_the_price_is_doubted(db):
    """그 사이에 한 병합을 야후가 앞 가격에 반영하지 않았다 — 그대로 매기면 반토막 난 종목이 열 배가 된 것으로 남는다"""
    good = stock("MRGD", closes=np.where(np.arange(len(DAYS)) > YEAR_END + 30, 50.0, 100.0))
    old = np.arange(len(DAYS)) < YEAR_END + 31
    bad = good._replace(close=good.close / np.where(old, 20, 1), adj=good.adj / np.where(old, 20, 1), volume=good.volume * np.where(old, 20, 1))
    others = crowd("US", 50)
    await add_stocks(db, "US", [good, *others])
    await run(db, "US", [bad, *others], YEAR_END)
    await run(db, "US", [bad, *others], YEAR_END + 1)
    await run(db, "US", [bad, *others], YEAR_END + 61)
    get = "SELECT scored_at IS NOT NULL, round(min_ret_60, 2) FROM check_outcomes WHERE stock_id = :i AND session_date = :d"
    assert await one(db, get, i=1, d=as_date(YEAR_END)) == (False, None)
    assert (await one(db, get, i=2, d=as_date(YEAR_END)))[0]                  # 다른 종목은 제날에 매긴다
    await run(db, "US", [good, *others], YEAR_END + 62)
    assert await one(db, get, i=1, d=as_date(YEAR_END)) == (True, Decimal("-0.50"))


# ── 사실 ────────────────────────────────────────────────────
@in_db
async def test_numbers_behind_each_reason_are_saved(db):
    """화면은 '거래 폭증 — 평소의 4.2배' 처럼 이유 옆에 수치를 보여 준다"""
    get = "SELECT vol20, ret_year, volume_ratio, share_growth, listed_on FROM stock_facts WHERE stock_id = :i"
    busy, young = stock("BUSY", closes=np.where(np.arange(len(DAYS)) < TODAY - 100, 100.0, 60.0), wobble=0), stock("YOUNG", wobble=0)
    busy.volume[TODAY - 4:TODAY + 1] *= 4.2
    young = young._replace(**{k: getattr(young, k)[TODAY - 99:] for k in ("days", "close", "adj", "volume")})
    raws = [busy, young, *crowd("US")]
    await add_stocks(db, "US", raws)
    run_cache.reset("US")
    run_cache.save_prices("US", 0, [r._replace(**{k: getattr(r, k)[r.days <= DAYS[TODAY]] for k in ("days", "close", "adj", "volume")}) for r in raws],
                          {r.symbol: "EQUITY" for r in raws})
    assert (await checkup_store.run(db, "US"))["status"] == "OK"
    assert await one(db, get, i=1) == (0, Decimal("-0.4000"), Decimal("4.2000"), None, None)
    assert await one(db, get, i=2) == (0, None, 1, None, as_date(TODAY - 99))


@in_db
async def test_us_market_cap_uses_saved_shares_and_later_splits(db):
    raws = [stock("SPLIT", wobble=0, splits=[(int(DAYS[TODAY - 20]), 3.0), (int(DAYS[TODAY - 5]), 2.0)]), *crowd("US")]
    await add_stocks(db, "US", raws)
    await db.execute(text("INSERT INTO stock_facts (stock_id, shares, shares_date, fin_currency) VALUES (1, 1000, :d, 'USD')"), {"d": as_date(TODAY - 10)})
    for _ in range(2):                                              # 다시 돌려도 두 번 곱하지 않는다
        await run(db, "US", raws)
        cap, shares, day, currency = await one(db, "SELECT market_cap, shares, shares_date, fin_currency FROM stock_facts WHERE stock_id = 1")
        assert (float(cap), float(shares), day, currency) == (200_000, 1000, as_date(TODAY - 10), "USD")


@in_db
async def test_us_financials_come_from_the_latest_row(db):
    raws = crowd("US")
    await add_stocks(db, "US", raws)
    for month, per in ((1, 30), (2, 20)):
        await db.execute(text("""INSERT INTO financial_metrics (stock_id, period_type, period_end, net_income, per, pbr, debt_ratio)
                                 VALUES (1, 'annual', :d, -5000, :per, 3, 0.4)"""), {"d": date(2026, month, 1), "per": per})
    await run(db, "US", raws)
    got = await one(db, "SELECT income_period_end, fin_period_end, net_income_ttm, per, pbr, debt_ratio FROM stock_facts WHERE stock_id = 1")
    assert (*got[:2], *map(float, got[2:])) == (date(2026, 2, 1), date(2026, 2, 1), -5000, 20, 3, 0.4)


@in_db
async def test_kr_shares_fall_back_to_last_saved(db):
    raws = crowd("KR")
    await add_stocks(db, "KR", raws)
    assert (await run(db, "KR", raws, TODAY - 1, shares=2e6))["notes"] == ["한국 재무가 비어 있음"]
    got = await run(db, "KR", raws, listing=False)
    assert (got["status"], got["eligible"], got["notes"]) == ("OK", 12, ["한국 재무가 비어 있음"])      # 하루 빠진 것은 알리지 않고
    assert "거래소 목록" in (await one(db, "SELECT note FROM check_runs WHERE session_date = :d", d=as_date(TODAY)))[0]   # 기록만 남긴다
    cap, close, shares, day = await one(db, "SELECT market_cap, close, shares, shares_date FROM stock_facts WHERE stock_id = 1")
    assert (float(cap), float(shares), day) == (float(close) * 2e6, 2e6, as_date(TODAY - 1))


async def run_with(db, raws, listing, last=TODAY):
    """거래소 목록을 직접 정해 준다"""
    run_cache.reset("KR")
    run_cache.save_prices("KR", 0, cut(raws, last), {})
    run_cache.save_listing("KR", listing)
    return await checkup_store.run(db, "KR")


@in_db
async def test_listing_from_another_day_does_not_replace_saved_shares(db):
    """묵은 목록의 주식 수를 오늘 값으로 적으면, 그 사이 5주를 1주로 합친 종목의 시가총액이 다섯 배가 된다"""
    raws = [stock("000010.KS", wobble=0, splits=[(int(DAYS[TODAY]), 0.2)]), *crowd("KR")]
    await add_stocks(db, "KR", raws)
    await run(db, "KR", raws, TODAY - 1)
    got = await run_with(db, raws, {r.symbol: Listed(1e6, float(r.close[TODAY - 1]) * 1.1) for r in raws})
    assert got["status"] == "OK" and "거래소 목록" in (await one(db, "SELECT note FROM check_runs WHERE session_date = :d", d=as_date(TODAY)))[0]
    cap, shares, day = await one(db, "SELECT market_cap, shares, shares_date FROM stock_facts WHERE stock_id = 1")
    assert (float(cap), float(shares), day) == (100 * 2e5, 1e6, as_date(TODAY - 1))


@in_db
async def test_first_listing_is_used_even_if_it_cannot_be_compared(db):
    """저장해 둔 주식 수가 없는 첫날에는 장 전 목록이라도 쓴다. 오늘 값이라고 적지는 않는다"""
    raws = crowd("KR")
    await add_stocks(db, "KR", raws)
    got = await run_with(db, raws, {r.symbol: Listed(1e6, None) for r in raws})
    assert (got["status"], got["eligible"]) == ("OK", 12) and "오늘 자 거래소 목록을 받은 적이 없음" in got["notes"]
    assert await one(db, "SELECT market_cap IS NULL, shares, shares_date FROM stock_facts WHERE stock_id = 1") == (False, None, None)


@in_db
async def test_income_keeps_its_own_quarter(db):
    raws = crowd("KR")
    await add_stocks(db, "KR", raws)
    add = text("INSERT INTO kr_financials (code, period_end, quarter, available_from, net_income_ttm, equity) VALUES ('100000', :end, :q, :known, :income, 4e7)")
    await db.execute(add, {"end": date(2025, 12, 31), "q": 4, "known": date(2026, 4, 10), "income": 2e6})
    await db.execute(add, {"end": date(2026, 9, 30), "q": 3, "known": date(2026, 11, 29), "income": None})      # 은행처럼 분기 순이익이 없는 회사
    await run(db, "KR", raws)
    assert await one(db, "SELECT net_income_ttm, income_period_end, fin_period_end FROM stock_facts WHERE stock_id = 1") == (2_000_000, date(2025, 12, 31), date(2026, 9, 30))


@in_db
async def test_kr_financials_give_reasons_and_ratios(db):
    raws = [stock("000010.KS", wobble=0), *crowd("KR")]
    await add_stocks(db, "KR", raws)
    add = text("""INSERT INTO kr_financials (code, period_end, quarter, available_from, net_income_ttm, equity, total_equity, assets, capital, updated_at)
                  VALUES ('000010', :end, :q, :known, :income, 4e7, 5e7, 8e7, 100, :updated)""")
    await db.execute(add, {"end": date(2026, 9, 30), "q": 3, "known": date(2026, 11, 29), "income": -2e6, "updated": as_date(TODAY)})
    await db.execute(add, {"end": date(2026, 12, 31), "q": 4, "known": date(2027, 4, 10), "income": 9e9, "updated": as_date(TODAY)})
    got = await run(db, "KR", raws)
    assert (await one(db, "SELECT reasons, unknown FROM stock_checks WHERE stock_id = 1")) == (["LOSS", "PRICEY"], ["DILUTION"])   # 재무가 있는 종목이 하나뿐이라 순위도 꼭대기다
    end, *values = await one(db, "SELECT fin_period_end, net_income_ttm, equity, pbr, per, debt_ratio FROM stock_facts WHERE stock_id = 1")
    assert end == date(2026, 9, 30) and [v and float(v) for v in values] == [-2e6, 4e7, 2.5, None, 0.6]   # 시가총액 1억 ÷ 4천만, 적자라 PER 없음, 빚 3천만 ÷ 자본 5천만
    assert got["notes"] == []
    await db.execute(text("UPDATE kr_financials SET updated_at = :d"), {"d": date.today() - timedelta(days=15)})
    assert (await run(db, "KR", raws))["notes"] == ["한국 재무가 15일째 그대로임"]


@in_db
async def test_one_absurd_value_does_not_stop_the_day(db):
    raws = crowd("KR")
    await add_stocks(db, "KR", raws)
    await db.execute(text("""INSERT INTO kr_financials (code, period_end, quarter, available_from, net_income_ttm, equity, total_equity, assets)
                             VALUES ('100000', '2026-09-30', 3, '2026-11-29', 0.01, 0.01, 0.01, 9e15)"""))
    assert (await run(db, "KR", raws))["status"] == "OK"
    assert await one(db, "SELECT pbr, per, debt_ratio, equity FROM stock_facts WHERE stock_id = 1") == (None, None, None, Decimal("0.01"))


@in_db
async def test_listing_missing_for_weeks_is_told(db):
    raws = crowd("KR")
    await add_stocks(db, "KR", raws)
    await run(db, "KR", raws, TODAY - 15)
    last = as_date(TODAY - 15)
    old = {r.symbol: Listed(1e6, 1.0) for r in raws}                   # 묵은 목록이 되풀이해서 오는 것도 못 받은 것이다
    for got in (await run(db, "KR", raws, TODAY - 5, listing=False), await run(db, "KR", raws, TODAY - 4, listing=False), await run_with(db, raws, old, TODAY - 3)):
        days = (date.fromisoformat(got["session"]) - last).days
        assert [n for n in got["notes"] if "거래소 목록" in n] == ([f"오늘 자 거래소 목록을 {days}일째 못 받음"] if days > 14 else [])
    assert (as_date(TODAY - 5) - last).days <= 14 < (as_date(TODAY - 4) - last).days     # 두 날이 기준을 사이에 둔다
    assert not any("거래소 목록" in n for n in (await run(db, "KR", raws))["notes"])       # 다시 오면 그친다


@in_db
async def test_price_check_hides_the_price_but_not_the_financials(db):
    """목록이 없는 날 틀린 가격이 먼저 저장됐을 수도 있다 — '마지막 값' 이라며 남겨 두지 않는다"""
    raws = crowd("KR", 100)
    await add_stocks(db, "KR", raws)
    await db.execute(text("""INSERT INTO kr_financials (code, period_end, quarter, available_from, net_income_ttm, equity, total_equity, assets)
                             VALUES ('100000', '2026-09-30', 3, '2026-11-29', 1e7, 4e7, 5e7, 7e7)"""))
    await run(db, "KR", raws, TODAY - 2)
    got = await run_with(db, raws, {r.symbol: Listed(1e6, float(r.close[TODAY - 2]) * (0.9 if i == 0 else 1)) for i, r in enumerate(raws)}, TODAY - 1)   # 하나는 기준가가 10% 다르다
    for eligible in (got["eligible"], (await run(db, "KR", raws, listing=False))["eligible"]):          # 이튿날 목록이 없으면 그대로 의심한다
        assert eligible == 99
        assert await one(db, """SELECT status, num_nonnulls(session_date, close, change_pct, turnover20, ret20, from_high, vol20, share_growth, market_cap, pbr, per),
                                shares, net_income_ttm, debt_ratio, fin_period_end FROM stock_facts WHERE stock_id = 1""") == ("PRICE_CHECK", 0, 1_000_000, 10_000_000, Decimal("0.4"), date(2026, 9, 30))
        assert await one(db, "SELECT count(*) FROM stock_checks WHERE stock_id = 1") == (1,)
    assert (await run(db, "KR", raws))["eligible"] == 100                                               # 다시 견줘 맞으면 풀린다
    assert await one(db, "SELECT status, session_date FROM stock_facts WHERE stock_id = 1") == ("OK", as_date(TODAY))


@in_db
async def test_us_missed_split_hides_the_price_until_yahoo_repairs_it(db):
    """병합이 앞 가격에 반영되지 않은 종목. 야후의 PER·PBR 도 주식 수와 가격에서 나온 값이라 함께 비운다"""
    good, half = stock("MRGD"), TODAY - 10
    bad = good._replace(close=np.r_[good.close[:half] / 20, good.close[half:]], adj=np.r_[good.adj[:half] / 20, good.adj[half:]],
                        volume=np.r_[good.volume[:half] * 20, good.volume[half:]])
    others = crowd("US", 50)
    await add_stocks(db, "US", [good, *others])
    await db.execute(text("INSERT INTO financial_metrics (stock_id, period_type, period_end, net_income, debt_ratio, pbr, per) VALUES (1, 'annual', '2026-09-30', 5e6, 0.4, 1.5, 12)"))
    get = """SELECT status, num_nonnulls(session_date, close, change_pct, turnover20, ret20, from_high, vol20, ret_year, volume_ratio, market_cap, pbr, per),
                    net_income_ttm, debt_ratio FROM stock_facts WHERE stock_id = 1"""
    assert (await run(db, "US", [bad, *others], TODAY - 1))["eligible"] == 50
    assert await one(db, get) == ("PRICE_CHECK", 0, 5_000_000, Decimal("0.4"))
    assert (await run(db, "US", [good, *others]))["eligible"] == 51                    # 앞 가격이 고쳐져 오면 그날부터 다시 점검한다
    assert await one(db, "SELECT status, session_date, pbr, per FROM stock_facts WHERE stock_id = 1") == ("OK", as_date(TODAY), Decimal("1.5"), Decimal("12"))


@in_db
async def test_stock_without_todays_price(db):
    raws = [stock("GONE"), stock("MISSED"), *crowd("US", 50)]
    await add_stocks(db, "US", raws)
    await run(db, "US", raws, TODAY - 9)
    gone, today = cut(raws[:1], TODAY - 7), raws[2:]                # GONE 은 이틀 더 거래되고 끝, MISSED 는 오늘 한 줄도 못 받음
    run_cache.reset("US")
    run_cache.save_prices("US", 0, gone + cut(today, TODAY), {r.symbol: "EQUITY" for r in raws})
    assert (await checkup_store.run(db, "US"))["eligible"] == 50
    get = "SELECT status, session_date, close IS NULL, num_nulls(change_pct, turnover20, ret20, from_high, vol20, ret_year, volume_ratio) FROM stock_facts WHERE stock_id = :i"
    assert await one(db, get, i=1) == ("NO_DATA", as_date(TODAY - 7), False, 7)
    assert await one(db, get, i=2) == ("NO_DATA", as_date(TODAY - 9), False, 0)   # 지난 사실을 그 날짜와 함께 남긴다


@in_db
async def test_never_priced_stock_is_listed_as_no_data(db):
    raws = [stock("NEVER"), *crowd("US")]
    await add_stocks(db, "US", raws)
    await run(db, "US", raws[1:])
    assert await one(db, "SELECT status, session_date, close FROM stock_facts WHERE stock_id = 1") == ("NO_DATA", None, None)


@in_db
async def test_us_shares_are_saved_with_the_report_currency(db):
    await add_stocks(db, "US", crowd("US"))
    get = "SELECT status, shares, shares_date, fin_currency FROM stock_facts WHERE stock_id = 1"
    await _upsert_shares(db, 1, {"marketCap": 4000, "currentPrice": 20, "financialCurrency": "TWD"})
    assert await one(db, get) == ("NO_DATA", 200, date.today(), "TWD")
    await db.execute(text("UPDATE stock_facts SET status = 'OK', shares_date = '2026-01-01'"))
    await _upsert_shares(db, 1, {"financialCurrency": "TWD"})       # 이번에는 시가총액이 없다 → 지난 값을 둔다
    assert await one(db, get) == ("OK", 200, date(2026, 1, 1), "TWD")
    await _upsert_shares(db, 1, {"marketCap": 9000, "currentPrice": 30, "financialCurrency": "USD"})
    assert await one(db, get) == ("OK", 300, date.today(), "USD")


# ── 한국 재무 넣기 ──────────────────────────────────────────
@in_db
async def test_kr_financials_upsert_replaces_same_quarter(db):
    fin = Fin("000010", date(2026, 9, 30), 3, date(2026, 11, 29), -5.0, 40.0, 50.0, 80.0, 100.0, None)
    assert await checkup_store.save_kr_financials(db, [fin, fin._replace(code="0126Z0")]) == 2
    await db.execute(text("UPDATE kr_financials SET updated_at = '2026-01-01'"))
    await checkup_store.save_kr_financials(db, [fin._replace(net_income_ttm=7.0, capital=None)])     # 회사가 보고서를 고쳐 냈다
    get = "SELECT net_income_ttm, equity, capital, available_from, updated_at > '2026-01-01' FROM kr_financials WHERE code = :c"
    assert await rows(db, get, c="000010") == [(7, 40, None, date(2026, 11, 29), True)]
    assert await rows(db, get, c="0126Z0") == [(-5, 40, 100, date(2026, 11, 29), False)]
