"""점검 계산(check_v3). 가격은 모두 손으로 만든 것이다.

여기 규칙은 2016~2026년 자료로 시험해 합격한 것이라, 식이 조금만 달라져도 화면의
'100개 중 몇 개' 가 거짓이 된다. 실제 자료와의 대조는 scripts/checkup_parity.py 가 한다.
"""
from datetime import date, timedelta

import numpy as np
import pytest

from app.collectors.dart_math import Fin
from app.engine.checkup import Before, Listed, Raw, build_panel, evaluate, is_common, listing_is_current, outcome, rank_pct

START = date(2025, 6, 2)
EPOCH = date(1970, 1, 1)
N = 300


def sessions(n=N):
    """주말을 뺀 거래일 n 개(1970-01-01 부터의 일수)"""
    out, d = [], START
    while len(out) < n:
        if d.weekday() < 5:
            out.append((d - EPOCH).days)
        d += timedelta(days=1)
    return np.array(out)


DAYS = sessions()
TODAY = int(DAYS[-1])


def raw(symbol, wobble=0.01, n=N, price=100.0, volume=1e8, closes=None, splits=(), skip=()):
    """마지막 n 거래일의 시세. 하루 걸러 ±wobble 로 움직인다"""
    c = np.array(closes, float) if closes is not None else price * np.where(np.arange(n) % 2, 1 + wobble, 1.0)
    keep = np.array([i not in skip for i in range(len(c))])
    v = np.broadcast_to(np.asarray(volume, float), c.shape).copy()
    return Raw(symbol, DAYS[-len(c):][keep], c[keep], c[keep].copy(), v[keep], tuple(splits))


def crowd(n=12, suffix="0.KS", **kw):
    """순위를 매길 상대. 출렁임이 조금씩 다르다"""
    return [raw(f"1{i:04d}{suffix}", wobble=0.010 + i * 0.0005, **kw) for i in range(n)]


def run(market, raws, listing=None, fins=None, shares=1e6, common=None, before=Before()):
    panel = build_panel(market, raws)
    n = len(panel.symbols)
    return panel, evaluate(panel, np.ones(n, bool) if common is None else common,
                           np.full(n, float(shares)), listing, fins, before)


def check(market, stock, **kw):
    """종목 하나를 보통 종목들과 함께 넣고 그 종목의 결과만 꺼낸다"""
    panel, r = run(market, [stock, *crowd(suffix="0.KS" if market == "KR" else "")], **kw)
    j = panel.symbols.index(stock.symbol)
    return r, j


def flat_then(last_values, base=100.0, n=N):
    return np.concatenate([np.full(n - len(last_values), base), last_values])


# ── 순위와 등급 ─────────────────────────────────────────────
def test_rank_ties_like_pandas():
    got = rank_pct(np.array([1, 1, 2, np.nan]))
    assert np.allclose(got[:3], [0.5, 0.5, 1.0]) and np.isnan(got[3])


def test_grades_are_even_fifths():
    panel, r = run("US", crowd(10, suffix=""))
    assert r.vol_grade.tolist() == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert [("VOLATILE" in x) for x in r.reasons] == [False] * 8 + [True] * 2


# ── 가격 정리 ───────────────────────────────────────────────
def test_us_unadjusted_split_is_repaired():
    c = flat_then(np.full(10, 50.0))           # 2대 1 분할인데 앞 가격이 안 고쳐져 반토막처럼 보인다
    r, j = check("US", raw("SPLT", closes=c, splits=[(int(DAYS[-10]), 2.0)]))
    assert "PLUNGE" not in r.reasons[j] and "HALF" not in r.reasons[j]
    assert r.facts["ret20"][j] == pytest.approx(0, abs=1e-9)


@pytest.mark.parametrize("last", [50.0, 35.7, 10.0])   # 정확히 반토막이나 10분의 1 이어도 분할 기록이 없으면 진짜 급락이다
def test_us_crash_without_a_split_record_is_kept(last):
    r, j = check("US", raw("CRSH", closes=flat_then(np.full(10, last))))
    assert r.facts["ret20"][j] == pytest.approx(last / 100 - 1)
    assert {"VOLATILE", "PLUNGE", "HALF"} <= set(r.reasons[j])


def test_us_surge_without_a_split_record_is_kept():
    r, j = check("US", raw("SURG", closes=flat_then(np.full(10, 200.0))))
    assert r.facts["ret20"][j] == pytest.approx(1.0) and "SPIKE" in r.reasons[j]


@pytest.mark.parametrize("surge,real", [(149, False), (151, True)])
@pytest.mark.parametrize("times,code", [(3.0, "SPIKE"), (1 / 3, "PLUNGE")])
def test_us_move_beside_a_split_is_real_when_trading_explodes(times, code, surge, real):
    """병합한 종목은 그 무렵에 진짜로도 크게 움직여, 비율이 기록과 우연히 맞는 날이 있다(2026년의 JAGX·STKH 급등, IMCC 급락).
    분할이 앞 가격에 빠졌을 뿐이라면 그날 거래대금은 평소와 비슷하다"""
    r, j = check("US", merged(times=times, traded=surge / times, splits=[(MERGED_ON - 5, 1 / 3)]))
    assert r.status[j] == "OK" and (code in r.reasons[j]) is real
    assert r.facts["ret20"][j] == pytest.approx(times - 1 if real else 0, abs=1e-9)


@pytest.mark.parametrize("traded,real", [(1.0, True), (0.0, False)])
def test_us_first_trade_after_a_silent_split(traded, real):
    """앞 20거래일에 거래가 없었다면 처음 거래된 날의 움직임은 진짜고(2026-06-03 의 TJGC), 그날도 거래가 없으면 야후가 값만 옮긴 것이다"""
    s = merged(times=2.79, traded=1.0, splits=[(MERGED_ON - 5, 1 / 3)])
    s.volume[-31:-11] = 0; s.volume[-11] *= traded
    r, j = check("US", s)
    assert r.facts["ret20"][j] == pytest.approx(1.79 if real else -.07, abs=1e-9)


def test_kr_move_beyond_limit_is_flattened():
    r, j = check("KR", raw("000010.KS", closes=flat_then(np.full(10, 145.0))))   # 하루 상한은 30% 다
    assert r.facts["ret20"][j] == pytest.approx(0, abs=1e-9)


def test_kr_jump_after_halt_is_kept():
    v = np.full(N, 1e8); v[-15:-10] = 0
    r, j = check("KR", raw("000010.KS", closes=flat_then(np.full(10, 59.0)), volume=v))
    assert r.facts["ret20"][j] == pytest.approx(-0.41)


def test_kr_reverse_split_during_a_halt_is_repaired():
    """정지 중에 10주를 1주로 합쳤는데 앞 가격이 안 고쳐졌다. 재개한 날의 진짜 움직임(-15%)만 남아야 한다"""
    v = np.full(N, 1e8); v[-40:-10] = 0
    r, j = check("KR", raw("000010.KS", closes=flat_then(np.full(10, 850.0)), volume=v, splits=[(int(DAYS[-35]), 0.1)]))
    assert r.facts["ret20"][j] == pytest.approx(-0.15)


def test_dividend_day_changes_adj_not_change_pct():
    s = raw("000010.KS", closes=flat_then([95.0]))     # 5원 배당락. 조정 종가는 앞이 95 로 내려가 있다
    s = s._replace(adj=np.full(N, 95.0))
    r, j = check("KR", s)
    assert r.facts["change_pct"][j] == pytest.approx(-0.05)
    assert r.facts["ret20"][j] == pytest.approx(0)


# ── 대상 ────────────────────────────────────────────────────
def test_kr_common_rule():
    ok = [("005930.KS", "가전자"), ("0126Z0.KS", "나홀딩스")]
    no = [("005935.KS", "가전자우"), ("900140.KQ", "외국회사"), ("123450.KQ", "다제12호스팩"), ("123460.KQ", "라기업인수목적5호")]
    assert all(is_common("KR", s, n, "EQUITY") for s, n in ok)
    assert not any(is_common("KR", s, n, "EQUITY") for s, n in no)
    assert is_common("US", "AAPL", "", "EQUITY") and not is_common("US", "SPY", "", "ETF") and not is_common("US", "X", "", None)


def test_status_codes():
    stopped = np.full(N, 1e8); stopped[-1] = 0
    raws = [raw("000010.KS", volume=stopped), raw("000020.KS", n=20), raw("000030.KS", volume=1e3),
            raw("000040.KS"), raw("000050.KS"), *crowd()]
    panel = build_panel("KR", raws)
    common = np.ones(len(raws), bool); common[panel.symbols.index("000040.KS")] = False
    shares = np.full(len(raws), 1e6); shares[panel.symbols.index("000050.KS")] = np.nan
    r = evaluate(panel, common, shares, None, None)
    got = {s: r.status[panel.symbols.index(s)] for s in ("000010.KS", "000020.KS", "000030.KS", "000040.KS", "000050.KS", "100000.KS")}
    assert got == {"000010.KS": "HALTED", "000020.KS": "TOO_NEW", "000030.KS": "LOW_TURNOVER",
                   "000040.KS": "NOT_COMMON", "000050.KS": "NO_DATA", "100000.KS": "OK"}
    assert all(not r.reasons[j] and r.vol_grade[j] == 0 for j, s in enumerate(r.status) if s != "OK")


def test_missing_row_today_is_no_data_not_halted():   # 우리가 못 받은 것을 거래 정지라고 하면 거짓이다
    r, j = check("KR", raw("000010.KS", skip=(N - 1,)))
    assert r.status[j] == "NO_DATA"


def halted(symbol, missing):
    """열흘째 거래가 없고, 마지막 missing 거래일은 행도 안 온 종목"""
    return raw(symbol, volume=np.where(np.arange(N) < N - 10, 1e8, 0), skip=range(N - missing, N))


@pytest.mark.parametrize("missing,status", [(0, "HALTED"), (1, "HALTED"), (5, "HALTED"), (6, "NO_DATA")])
def test_halted_stock_without_todays_row_is_still_halted(missing, status):
    """야후는 거래가 없던 종목의 오늘 행을 저녁에는 주지 않는다. 이튿날 아침에야 거래량 0 으로 온다"""
    r, j = check("KR", halted("000010.KS", missing))
    assert r.status[j] == status


def test_listed_twenty_sessions_is_eligible():
    r, j = check("KR", raw("000010.KS", n=21))   # 첫 거래일 + 20거래일
    assert r.status[j] == "OK" and "NEW" in r.reasons[j]


# ── 항목의 경계 ─────────────────────────────────────────────
@pytest.mark.parametrize("last,hit", [(130.0, True), (129.9, False)])
def test_spike_boundary(last, hit):
    r, j = check("KR", raw("000010.KS", closes=flat_then([115.0, last])))
    assert ("SPIKE" in r.reasons[j]) is hit


@pytest.mark.parametrize("last,hit", [(79.9, True), (80.1, False)])
def test_plunge_boundary(last, hit):
    r, j = check("US", raw("FALL", closes=flat_then([90.0, last])))
    assert ("PLUNGE" in r.reasons[j]) is hit


def flagged(r, code):
    return [j for j, reasons in enumerate(r.reasons) if code in reasons]


def test_ranked_items_take_exactly_a_fifth():
    """순위로 정하는 항목은 열 종목이면 꼭 두 종목, 스무 종목이면 꼭 네 종목이다"""
    _, r = run("KR", crowd(10), fins={s.symbol[:6]: [fin(-90, equity=1000.0 / (i + 1), code=s.symbol[:6])] for i, s in enumerate(crowd(10))})
    assert flagged(r, "VOLATILE") == [8, 9] == [j for j in range(10) if r.vol_grade[j] == 5]
    assert flagged(r, "PRICEY") == [8, 9]
    steps = [raw(f"S{i:02d}", closes=np.where(np.arange(N) < N - 100, 100.0, 100.0 + 3 * i)) for i in range(20)]
    _, r = run("US", steps)
    assert flagged(r, "DOWNTREND") == [0, 1, 2, 3]


@pytest.mark.parametrize("last,hit", [(50.0, True), (50.1, False)])
def test_half_boundary(last, hit):
    slide = np.linspace(99, last, 40)
    r, j = check("KR", raw("000010.KS", closes=flat_then(slide)))
    assert ("HALF" in r.reasons[j]) is hit


@pytest.mark.parametrize("n,known", [(251, False), (252, True)])
def test_half_is_unknown_without_a_years_high(n, known):   # '해당 없음' 이라고 하면, 상장 뒤 80% 빠진 종목을 두고 반토막이 아니라고 말하게 된다
    r, j = check("KR", raw("000010.KS", closes=np.linspace(100, 45, n)))
    assert ("HALF" in r.reasons[j], "HALF" in r.unknown[j]) == (known, not known)


@pytest.mark.parametrize("n,hit", [(245, True), (246, False)])
def test_new_boundary(n, hit):   # 첫 거래일부터 센 거래일 수 = n - 1
    r, j = check("KR", raw("000010.KS", n=n))
    assert ("NEW" in r.reasons[j]) is hit


@pytest.mark.parametrize("ago,cut", [(31, True), (30, False)])
def test_listing_day_is_unknown_when_we_knew_the_stock_before_its_first_price(ago, cut):   # 야후가 지난 기록을 잃은 종목(2026-07-16: KB발해인프라, MSGS …)
    r, j = check("KR", raw("000010.KS", n=100), before=Before(seen={"000010.KS": int(DAYS[-100]) - ago}))
    assert ("NEW" in r.reasons[j], "NEW" in r.unknown[j]) == (not cut, cut)
    assert np.isnan(r.facts["listed_on"][j]) == cut


@pytest.mark.parametrize("times,hit", [(3.0, True), (2.99, False)])
def test_volume_boundary(times, hit):
    v = np.full(N, 1e8); v[-5:] = times * 1e8
    r, j = check("US", raw("BUSY", volume=v))
    assert ("VOLUME" in r.reasons[j]) is hit


# 화면은 이유마다 그 수치를 한 줄로 보여 준다
def test_numbers_behind_the_price_items():
    v = np.full(N, 1e8); v[-5:] = 4.2e8
    c = np.full(N, 100.0); c[-22:-2] = 60.0; c[-2:] = 61.0         # 21거래일 전에는 60, 그 뒤에 조금 오름
    r, j = check("US", raw("DOWN", closes=c, volume=v))
    assert r.facts["ret_year"][j] == pytest.approx(-0.4)
    assert r.facts["volume_ratio"][j] == pytest.approx(4.2)
    r, j = check("KR", raw("000010.KS", wobble=0.03))
    assert r.facts["vol20"][j] == pytest.approx(np.log(1.03) * np.sqrt(20 / 19))
    assert np.isnan(r.facts["ret_year"][j]) and np.isnan(r.facts["volume_ratio"][j])      # 한국에서는 쓰지 않는 항목이다


@pytest.mark.parametrize("n,known", [(20, (False, False, False)), (21, (True, False, False)), (65, (True, False, False)),
                                     (66, (True, True, False)), (252, (True, True, False)), (253, (True, True, True))])
def test_numbers_wait_for_enough_history(n, known):
    r, j = check("US", raw("YOUNG", n=n))
    assert tuple(not np.isnan(r.facts[k][j]) for k in ("vol20", "volume_ratio", "ret_year")) == known


@pytest.mark.parametrize("n,known", [(10, True), (245, True), (246, False)])
def test_first_day_is_told_only_for_new_stocks(n, known):          # 그보다 오래된 종목은 우리가 받는 기간의 첫날일 뿐이다
    r, j = check("KR", raw("000010.KS", n=n))
    assert (r.facts["listed_on"][j] == DAYS[-n]) if known else np.isnan(r.facts["listed_on"][j])


def test_downtrend_unknown_when_short_history():
    r, j = check("US", raw("YOUNG", n=252))
    assert "DOWNTREND" in r.unknown[j] and "DOWNTREND" not in r.reasons[j]
    r, j = check("US", raw("ADULT", n=253))
    assert "DOWNTREND" not in r.unknown[j]


def test_each_market_uses_only_its_own_items():
    fall = raw("FALL", closes=flat_then(np.linspace(95, 70, 15)))
    r, j = check("US", fall)
    assert "PLUNGE" in r.reasons[j]
    r, j = check("KR", fall._replace(symbol="000010.KS"))
    assert "PLUNGE" not in r.reasons[j] + r.unknown[j]


# ── 한국 재무 ───────────────────────────────────────────────
def day(offset):
    return EPOCH + timedelta(days=TODAY + offset)


def fin(offset, income=10.0, equity=1000.0, capital=100.0, quarter=3, code="000010", lag=60):
    end = day(offset)
    return Fin(code, end, quarter, end + timedelta(days=lag), income, equity, equity, 2000.0, capital, None)


def kr(fins, **kw):
    others = {s.symbol[:6]: [fin(-90, code=s.symbol[:6]), fin(-455, code=s.symbol[:6])] for s in crowd()}
    r, j = check("KR", kw.pop("stock", raw("000010.KS")), fins={**others, **({"000010": fins} if fins else {})}, **kw)
    return r, j


def test_missing_financials_are_unknown():
    r, j = kr(None)
    assert r.unknown[j] == ["LOSS", "PRICEY", "DILUTION"] and "LOSS" not in r.reasons[j]


def test_loss_and_two_years():
    r, j = kr([fin(-455, -1), fin(-90, -1)])
    assert "LOSS" in r.reasons[j] and r.loss_two_years[j]
    r, j = kr([fin(-455, 1), fin(-90, -1)])
    assert "LOSS" in r.reasons[j] and not r.loss_two_years[j]


def test_negative_equity_makes_pricey_unknown():
    r, j = kr([fin(-455), fin(-90, equity=-5)])
    assert "PRICEY" in r.unknown[j]


def test_pricey_is_top_fifth():
    r, j = kr([fin(-455), fin(-90, equity=1.0)])
    assert "PRICEY" in r.reasons[j]


def test_income_and_balance_sheet_keep_their_own_dates():
    """은행·보험은 분기 순이익이 안 읽혀 지난 연간 값이 남는다. 자본의 날짜를 붙이면 작년 이익이 최근 것으로 보인다"""
    r, j = kr([fin(-365, 10), fin(-90, None)])
    assert r.facts["net_income_ttm"][j] == 10
    assert (r.facts["income_period_end"][j], r.facts["fin_period_end"][j]) == (TODAY - 365, TODAY - 90)


def test_old_financials_are_ignored():
    r, j = kr([fin(-551, -1), fin(-900, -1)])
    assert "LOSS" in r.unknown[j]
    r, j = kr([fin(-550, -1), fin(-900, -1)])
    assert "LOSS" in r.reasons[j]


def test_report_not_yet_available_is_ignored():
    r, j = kr([fin(-455, 1), fin(-150, 1), fin(-59, -1)])   # 결산 59일째 — 아직 모른다
    assert "LOSS" not in r.reasons[j]
    r, j = kr([fin(-455, 1), fin(-150, 1), fin(-60, -1)])
    assert "LOSS" in r.reasons[j]


@pytest.mark.parametrize("now,hit", [(120.0, True), (119.9, False)])
def test_dilution_boundary(now, hit):
    r, j = kr([fin(-455, capital=100), fin(-90, capital=now)])
    assert ("DILUTION" in r.reasons[j]) is hit
    assert r.facts["share_growth"][j] == pytest.approx(now / 100)


def test_split_does_not_count_as_dilution():
    split = [(TODAY - 200, 5.0)]
    r, j = kr([fin(-455, capital=100), fin(-90, capital=500)], stock=raw("000010.KS", splits=split))
    assert "DILUTION" not in r.reasons[j]


def test_old_capital_is_unknown():
    r, j = kr([fin(-916), fin(-551)])     # 원화 보고를 그만둔 회사: '안 늘었다' 가 아니라 모르는 것이다
    assert "DILUTION" in r.unknown[j]
    r, j = kr([fin(-915), fin(-550)])
    assert "DILUTION" not in r.unknown[j] + r.reasons[j]


def test_capital_jump_before_our_split_history_is_unknown():
    r, j = kr([fin(-601, capital=100), fin(-90, capital=250)])   # 무상증자였는지 알 길이 없다
    assert "DILUTION" in r.unknown[j]
    r, j = kr([fin(-700, capital=100), fin(-400, capital=250), fin(-90, capital=250)])
    assert "DILUTION" in r.unknown[j]
    r, j = kr([fin(-600, capital=100), fin(-90, capital=250)])
    assert "DILUTION" in r.reasons[j]


def test_flat_capital_before_our_split_history_is_still_known():
    r, j = kr([fin(-700, capital=100), fin(-400, capital=100), fin(-90, capital=100)])
    assert "DILUTION" not in r.unknown[j] and "DILUTION" not in r.reasons[j]
    r, j = kr([fin(-700, capital=100), fin(-400, capital=100), fin(-90, capital=250)])
    assert "DILUTION" in r.reasons[j]


def test_one_quarter_of_capital_is_unknown():
    r, j = kr([fin(-90)])
    assert "DILUTION" in r.unknown[j] and np.isnan(r.facts["share_growth"][j])


# ── 자료가 이상한 날 ────────────────────────────────────────
@pytest.mark.parametrize("market,share,held", [("KR", .49, True), ("KR", .51, False), ("US", .24, True), ("US", .26, False)])
def test_hold_when_session_lost_volume(market, share, held):
    v = np.full(N, 1e8); v[-1] *= share
    _, r = run(market, crowd(volume=v, suffix="0.KS" if market == "KR" else ""))
    assert bool(r.hold) is held


def test_lost_day_inside_window_is_filled():
    v = np.full(N, 1e8); v[-6] = 0
    _, r = run("KR", crowd(volume=v))
    _, clean = run("KR", crowd())
    assert not r.hold and np.allclose(r.facts["turnover20"], clean.facts["turnover20"], rtol=0.01)


@pytest.mark.parametrize("same,held", [(21, True), (20, False)])
def test_hold_when_prices_repeat(same, held):
    raws = [raw(f"1{i:04d}0.KS", closes=np.concatenate([raw("x").close[:-1], [100.0 if i < same else 101.5]])) for i in range(100)]
    raws = [s._replace(close=np.concatenate([s.close[:-2], [100.0], s.close[-1:]]), adj=np.concatenate([s.adj[:-2], [100.0], s.adj[-1:]])) for s in raws]
    _, r = run("KR", raws)
    assert bool(r.hold) is held


@pytest.mark.parametrize("arrived", ["어제까지만", "하나도 안 옴"])
@pytest.mark.parametrize("missing,held", [(6, True), (5, False)])
def test_hold_when_prices_did_not_arrive(missing, held, arrived):
    """수집이 끊긴 날. 요청이 실패한 종목은 받은 자료에 아예 없으므로 지난번에 있던 종목과 견준다"""
    raws = [raw(f"1{i:04d}0.KS", wobble=.01 + i * 1e-4, skip=(N - 1,) if i < missing else ()) for i in range(100)]
    _, r = run("KR", raws if arrived == "어제까지만" else raws[missing:], before=Before(priced=[s.symbol for s in raws]))
    assert any("못 받은" in h for h in r.hold) is held


def test_halted_stocks_are_not_counted_as_missing():
    raws = [halted(f"1{i:04d}0.KS", 1) if i < 20 else raw(f"1{i:04d}0.KS", wobble=.01 + i * 1e-4) for i in range(100)]
    _, r = run("KR", raws, before=Before(priced=[s.symbol for s in raws]))
    assert not r.hold


@pytest.mark.parametrize("traded,arrived,held", [(90, 0, True), (50, 0, True), (49, 0, False), (1, 1, False), (2, 2, True), (None, 1, False), (None, 4, True)])
def test_hold_when_the_market_opened_but_its_bars_did_not_come(traded, arrived, held):
    """장이 열렸는데 봉이 절반도 안 오면 그날은 거래일로 서지 못하고 앞 거래일이 마지막이 된다. 그것을 정상이라고 하면 하루가 조용히 빠진다.
    열린 날인지는 체결일(절반)이나 온 봉(1%)으로 안다. 휴장일에도 장외 종목 한둘의 봉은 온다(미국 2026-12-25)"""
    raws = [raw(f"1{i:04d}0.KS", wobble=.01 + i * 1e-4, skip=() if i < arrived else (N - 1,))
            ._replace(last_trade=None if traded is None else int(DAYS[-1 if i < traded else -2])) for i in range(100)]
    panel, r = run("KR", raws)
    assert panel.days[-1] == DAYS[-2]
    assert any("오지 않음" in h for h in r.hold) is held
    assert bool(panel.last_open == DAYS[-1]) is held


@pytest.mark.parametrize("silent,held", [(3, True), (2, False)])
def test_hold_when_many_stocks_lost_volume(silent, held):
    """시장 거래대금은 멀쩡한데 일부 종목의 거래량만 0 으로 온 날 (2017-09-04 에 43%).
    그대로 내보내면 멀쩡한 종목이 '거래 정지' 로 보인다"""
    raws = [raw(f"1{i:04d}0.KS", wobble=.01 + i * 1e-4) for i in range(100)]
    for s in raws[:silent]:
        s.volume[-1] = 0
    _, r = run("KR", raws)
    assert bool(r.hold) is held


@pytest.mark.parametrize("usual,held", [(143, True), (142, False), (None, False)])
def test_hold_when_far_fewer_stocks_than_usual(usual, held):
    """종목 목록이나 가격 묶음이 통째로 빠졌거나 거래량이 몇십 분의 일로 온 날"""
    _, r = run("KR", [raw(f"1{i:04d}0.KS", wobble=.01 + i * 1e-4) for i in range(100)], before=Before(usual_count=usual))
    assert bool(r.hold) is held


def test_hold_when_nothing_is_eligible():
    """거래소 목록을 한 번도 못 받아 주식 수를 모르는 첫날 — 0종목을 '정상' 으로 내보내지 않는다"""
    _, r = run("KR", crowd(), shares=np.nan)
    assert r.hold and "OK" not in r.status


def listing_for(raws, wrong=0, off=0):
    """거래소 기준가(= 어제 종가). wrong 종목은 5%, off 종목은 1% 어긋난다"""
    return {s.symbol: Listed(1e6, s.close[-2] * (1.05 if i < wrong else 1.01 if i < off else 1.0)) for i, s in enumerate(raws)}


def test_one_wrong_price_is_only_that_stock():
    raws = crowd(100)
    panel, r = run("KR", raws, listing=listing_for(raws, wrong=1))
    assert r.status.count("PRICE_CHECK") == 1 and not r.hold
    assert r.reasons[r.status.index("PRICE_CHECK")] == []


def test_hold_when_listing_disagrees():
    raws = crowd(100)
    assert run("KR", raws, listing=listing_for(raws, wrong=3))[1].hold
    assert not run("KR", raws, listing=listing_for(raws, wrong=2))[1].hold


def test_wrong_price_is_caught_on_stocks_without_a_grade_too():
    """정지됐거나 거래가 적은 종목도 가격은 보여 준다. 야후가 병합을 잘못 넣은 종목은 4,200원이 2,108만 원으로 온다"""
    quiet = np.full(N, 1e6); quiet[-5:] = 0
    others = [raw(f"0{i:04d}0.KS", volume=quiet if i % 2 else 10, price=5000.0) for i in range(10)]
    raws = [*crowd(100), *others]
    listing = listing_for(raws) | {s.symbol: Listed(1e6, 1.0) for s in others}
    panel, r = run("KR", raws, listing=listing)
    assert {s for s, st in zip(panel.symbols, r.status) if st == "PRICE_CHECK"} == {s.symbol for s in others}
    assert not r.hold                                   # 보류는 등급을 매길 종목으로만 정한다


def test_doubted_price_stays_doubted_until_it_can_be_compared():
    raws = crowd(100)
    full = listing_for(raws)
    without = {symbol: row for symbol, row in full.items() if symbol != raws[7].symbol}
    for listing, status in ((None, "PRICE_CHECK"), (without, "PRICE_CHECK"), (full, "OK")):
        panel, r = run("KR", raws, listing=listing, before=Before(doubted=[raws[7].symbol]))
        assert [r.status[panel.symbols.index(raws[i].symbol)] for i in (7, 8)] == [status, "OK"]


def test_day_without_a_listing_is_only_noted():
    raws = crowd(100)
    r = run("KR", raws)[1]
    assert not r.hold and "PRICE_CHECK" not in r.status and r.notes
    assert run("KR", raws, listing=listing_for(raws))[1].notes == []


def test_only_todays_listing_is_used():
    """다른 날의 목록(기준가가 대부분 다르다), 장 전 목록(기준가가 없다), 한쪽 시장만 온 목록은 오늘 것으로 치지 않는다"""
    raws = crowd(100)
    panel, common = build_panel("KR", raws), np.ones(100, bool)
    current = lambda listing: listing_is_current(panel, common, listing)
    assert current(listing_for(raws)) and current(listing_for(raws, off=30))
    assert not current(listing_for(raws, wrong=20, off=31))
    assert not current({s.symbol: Listed(1e6, None) for s in raws})
    assert not current(dict(list(listing_for(raws).items())[:69]))
    assert not listing_is_current(panel, ~common, listing_for(raws))


def test_ex_rights_day_yahoo_missed_is_price_check():
    """권리락으로 기준가가 10% 낮아졌는데 야후가 어제 종가를 고치지 않은 종목 — 등락률이 틀리게 나온다"""
    raws = crowd(100)
    listing = listing_for(raws) | {raws[7].symbol: Listed(1e6, raws[7].close[-2] * .9)}
    panel, r = run("KR", raws, listing=listing)
    assert [panel.symbols[j] for j, s in enumerate(r.status) if s == "PRICE_CHECK"] == [raws[7].symbol]


def merged(ago=10, times=20.0, traded=0.1, before=N, **kw):
    """ago 거래일 전에 times 주를 한 주로 합쳤는데 앞 가격이 그대로인 종목. 거래된 주식 수는 앞의 traded 배가 된다"""
    c, v = np.full(N, 100.0), np.full(N, 1e8)
    c[-ago - 1:] *= times; v[-ago - 1:] *= traded
    return raw("MRGD", closes=c[-(ago + 1) - before:], volume=v[-(ago + 1) - before:], **kw)


@pytest.mark.parametrize("traded,status", [(0.99, "PRICE_CHECK"), (1.0, "OK"), (50.0, "OK")])   # 진짜로 두 배가 오르는 날에는 거래가 몇 배로 는다
def test_us_reverse_split_yahoo_missed_is_price_check(traded, status):
    r, j = check("US", merged(traded=traded))
    assert r.status[j] == status and not r.hold
    assert ("SPIKE" in r.reasons[j]) is (status == "OK")


MERGED_ON = int(DAYS[-11])


@pytest.mark.parametrize("left,status", [(0.24, "PRICE_CHECK"), (0.26, "OK")])
def test_us_reverse_split_right_after_a_burst_is_price_check(left, status):
    """병합 직전 며칠에 거래가 폭발하면 20거래일 가운데 값보다는 늘어 보인다(2026-12-18 의 COOT, 야후에 기록이 없었다). 바로 앞 닷새와도 견준다"""
    s = merged(traded=1.0)
    s.volume[-16:-11] = 3e10; s.volume[-11:] = 3e10 * left
    r, j = check("US", s)
    assert r.status[j] == status and not r.hold


def test_us_recorded_reverse_split_is_repaired_when_it_fits():
    r, j = check("US", merged(times=20 * 1.05, splits=[(MERGED_ON, 1 / 20)]))
    assert r.status[j] == "OK" and "SPIKE" not in r.reasons[j]


# 기록이 있어도 그날의 진짜 움직임이 크면 앞 가격을 맞춰 고칠 수 없다. 병합한 날 거래까지 는 종목도 있다(2026-11-17 의 NCT)
@pytest.mark.parametrize("real,traded,ago,status", [
    (1.23, 0.4, 0, "PRICE_CHECK"), (1.6, 9.9, 0, "PRICE_CHECK"), (0.7, 9.9, 0, "PRICE_CHECK"), (1.6, 9.9, 10, "PRICE_CHECK"),
    (1.6, 10.0, 0, "OK"),           # 병합 뒤에 정말로 뛴 날에는 거래가 수백 배로 는다
    (1.6, 9.9, 11, "OK"),           # 기록이 멀리 있으면 상관없는 일이다
    (0.2, 9.9, 0, "OK"),            # 20대 1 병합인데 4배만 뛰었다 — 병합으로는 설명되지 않는다
])
def test_us_recorded_reverse_split_that_does_not_fit_is_price_check(real, traded, ago, status):
    r, j = check("US", merged(times=20 * real, traded=traded, splits=[(MERGED_ON - ago, 1 / 20)]))
    assert r.status[j] == status and not r.hold


@pytest.mark.parametrize("traded,recorded,status", [(9.9, True, "PRICE_CHECK"), (10.0, True, "OK"), (0.5, False, "OK")])
def test_us_reverse_split_in_the_past_prices_only_is_price_check(traded, recorded, status):
    """기록과 앞 가격에는 100대 1 병합이 들어갔는데 실제 가격은 그대로다 — 하루 −99% 로 보인다(2026-12-18 의 BFLR). 기록이 없으면 진짜 폭락이다"""
    r, j = check("US", merged(times=0.008, traded=traded, splits=[(MERGED_ON, 1 / 100)] if recorded else []))
    assert r.status[j] == status and not r.hold


@pytest.mark.parametrize("ago,status", [(251, "PRICE_CHECK"), (252, "OK")])
def test_us_missed_split_matters_only_inside_the_year_we_look_at(ago, status):
    assert (lambda r, j: r.status[j])(*check("US", merged(ago=ago, before=30))) == status


@pytest.mark.parametrize("before,status", [(20, "PRICE_CHECK"), (19, "OK")])
def test_us_doubling_right_after_listing_is_not_doubted(before, status):       # 상장 첫 주에는 거래가 줄면서도 두 배가 뛴다
    assert (lambda r, j: r.status[j])(*check("US", merged(ago=40, before=before))) == status


def test_us_quiet_stock_with_a_missed_split_hides_its_price_too():
    """거래가 적어 등급이 없는 종목도 가격과 등락은 보여 준다 — '20일 동안 +1,316%' 같은 거짓을 막는다"""
    quiet = merged(); quiet = quiet._replace(volume=quiet.volume / 1e6)
    r, j = check("US", quiet)
    assert r.status[j] == "PRICE_CHECK" and not r.hold


def test_kr_does_not_use_the_us_rule():
    """한국은 하루 30% 를 넘게 못 움직여 이런 날은 앞 가격을 고쳐 쓴다"""
    s = merged(); r, j = check("KR", s._replace(symbol="000010.KS"))
    assert r.status[j] == "OK"


# ── 출시 뒤 채점 ────────────────────────────────────────────
def test_outcome_buys_next_session():
    t0 = N - 62                                     # 산 날 + 60거래일 = 마지막 날
    # 정수 배로 뛰면 분할로 보고 고치므로 피한다
    c = np.full(N, 100.0); c[t0] = 40; c[t0 + 1] = 150; c[t0 + 30] = 130; c[-1] = 165
    panel = build_panel("US", [raw("ONE", closes=c), *crowd(suffix="")])
    j = panel.symbols.index("ONE")
    entry, low, end = outcome(panel, j, int(DAYS[t0]))
    assert (entry, low, end) == (int(DAYS[t0 + 1]), pytest.approx(-1 / 3), pytest.approx(0.1))   # 산 날보다 앞선 40 은 세지 않는다
    assert outcome(panel, j, int(DAYS[t0 + 1])) is None                                        # 아직 61거래일이 안 지났다
    assert outcome(panel, j, TODAY + 1) is None


def test_outcome_without_trade_on_entry_day_has_no_result():
    v = np.full(N, 1e8); v[N - 61] = 0
    panel = build_panel("US", [raw("ONE", volume=v), *crowd(suffix="")])
    entry, low, end = outcome(panel, panel.symbols.index("ONE"), int(DAYS[N - 62]))
    assert np.isnan(low) and np.isnan(end)
