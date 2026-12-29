"""
종목 점검 계산(check_v3) — numpy 만 쓴다. 네트워크·DB·pandas 를 타지 않는다(CI 가 numpy 만 설치한다).

2016~2026년 자료로 시험해 합격한 규칙을 그대로 옮긴 것이다. 정의와 근거는 워크스페이스
`docs/superpowers/specs/2026-12-22-stock-checkup-design.md` 5장·7장, 시험 코드는
`~/stock-signal-archive/longterm-20261222/code/`(base.py flags.py us_base.py us_run.py).
이름이 올라간 것은 미국 가격 정리뿐이고 한국 식은 v1 부터 그대로다: check_v2 는 분할 기록이 있을 때만 고치고(시험은 같은 곳의 `v2-us-splits/`),
check_v3 은 기록이 있어도 그날 거래가 폭발했으면 고치지 않는다(`v3-real-moves/`).

⚠️ 식을 고치면 화면의 '100개 중 몇 개' 가 거짓이 된다. 고친 뒤에는 scripts/checkup_parity.py 가
   여전히 '다름 0' 이어야 하고, 정의 자체를 바꾸려면 새로 시험한 뒤 RULE_VERSION 을 올린다.
"""
import re
from dataclasses import dataclass
from datetime import date
from typing import Collection, Mapping, NamedTuple, Sequence

import numpy as np

from app.collectors.dart_math import Fin

RULE_VERSION = "check_v3"
# 시장마다 시험에 합격한 일곱 개. 이 순서로 저장하고 보여 준다
REASONS = {
    "KR": ("VOLATILE", "LOSS", "PRICEY", "SPIKE", "HALF", "DILUTION", "NEW"),
    "US": ("VOLATILE", "DOWNTREND", "SPIKE", "PLUNGE", "VOLUME", "HALF", "NEW"),
}
MIN_TURNOVER = {"KR": 1e9, "US": 5e6}      # 최근 20거래일 평균 거래대금(원, 달러)
MIN_SESSIONS = 20                          # 첫 거래일부터 이만큼 지나야 대상
YEAR = 252
NEW_SESSIONS = 245                         # 첫 거래일부터 이만큼이 안 됐으면 '상장 1년 미만'
KNOWN_BEFORE_DAYS = 30                     # 이보다 앞서 알던 종목이면 첫 가격은 상장한 날이 아니다. 새로 상장한 종목은 29일 앞이 가장 일렀다
FIN_MAX_AGE_DAYS = 550                     # 18개월 넘게 묵은 재무는 쓰지 않는다
SPLIT_NEAR = 10                            # 미국: 분할 기록과 가격이 바뀐 날이 이만큼 어긋나도 같은 일로 본다
REAL_TURNOVER = 150                        # 미국: 그날 거래대금이 평소의 이 배를 넘으면 분할 곁이라도 진짜 급등락이다. 10년 동안 분할이 빠진 날은 66배 이하, 진짜는 319배 이상이었다
HISTORY_DAYS = 600                         # 가격과 분할 기록을 이만큼 받는다. 1년 전에 알던 자본금(보통 555일 전까지)을 덮는다

# 자료가 이상한 날을 가려내는 기준 (spec 7.2, 7.3)
LOST_VOLUME = {"KR": 0.5, "US": 0.25}      # 시장 거래대금이 직전 20거래일 중앙값의 이 비율 미만
MAX_REPEATED = 0.20                        # 종가가 전날과 똑같은 대상 종목 비율
MAX_MISSING = 0.05                         # 마지막으로 정상이던 날 있던 시세가 오늘 없는 비율
MAX_SILENT = 0.02                          # 거래가 있던 종목 가운데 기준일 거래량이 없는 비율. 10년 동안 정상인 날은 0.9% 이하였다
MIN_OF_USUAL = 0.70                        # 대상 종목 수 ÷ 최근 정상이던 날의 수. 10년 동안 정상인 날은 86% 이상이었다
MAX_DISAGREE = 0.02                        # 어제 종가가 거래소 기준가와 3% 넘게 다른 대상 종목 비율
BURST_VOLUME = 0.25                        # 10년 동안 하루 500만 달러 넘게 거래되는 종목이 정말로 두 배 뛴 날에는 앞 닷새의 0.53배 아래로 준 적이 없다
SPLIT_VOLUME = 10                          # 10년 동안 잘못 반영된 병합은 거의 9배 이하, 병합 곁의 진짜 급등은 230배, 급락은 45배 이상이었다
LISTING_GAP, LISTING_SAME, LISTING_FRESH = 0.03, 0.002, 0.70

EPOCH = date(1970, 1, 1)
_RATIOS = np.array([2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 50, 100.0])


class Raw(NamedTuple):
    """한 종목이 이번 실행에서 받은 그대로. 날짜는 거래소 현지 날짜(1970-01-01 부터의 일수), 오름차순"""
    symbol: str
    days: np.ndarray
    close: np.ndarray      # 분할만 조정한 종가
    adj: np.ndarray        # 분할·배당을 조정한 종가
    volume: np.ndarray
    splits: tuple[tuple[int, float], ...]   # (날짜, 새 주식 수 ÷ 옛 주식 수), 날짜순
    last_trade: int | None = None           # 야후가 시세와 함께 알려 준 마지막 체결일. 모르면 None


class Listed(NamedTuple):
    """거래소 목록 한 줄"""
    shares: float
    base: float | None     # 오늘의 기준가(보통 어제 종가, 권리락이면 낮춘 값). 장 전 목록에는 없다


class Before(NamedTuple):
    """지난 점검에서 가져와 오늘과 견줄 것"""
    priced: Collection[str] = ()       # 마지막으로 정상이던 날 시세가 있던 종목
    usual_count: float | None = None   # 최근 정상이던 날들의 대상 종목 수
    doubted: Collection[str] = ()      # 가격 확인 중이던 종목
    seen: Mapping[str, int] = {}       # 우리 종목 목록에 처음 들어온 날(1970-01-01 부터의 일수)


@dataclass
class Panel:
    """거래일(T) × 종목(N) 행렬. 빈 날은 앞 값으로 채운다"""
    market: str
    days: np.ndarray
    symbols: list[str]
    close: np.ndarray      # 분할만 조정, 가격 정리 뒤
    adj: np.ndarray        # 분할·배당 조정, 가격 정리 뒤
    ret: np.ndarray        # adj 의 일별 수익률
    volume: np.ndarray     # 빠진 거래량을 메운 뒤
    turnover: np.ndarray
    present: np.ndarray    # 그날 시세를 실제로 받았는가
    first: np.ndarray
    lost: np.ndarray       # 거래량이 통째로 빠진 날인가 [T]
    splits: list[tuple[tuple[int, float], ...]]
    last_open: int         # 장이 마지막으로 열린 날. 시세가 절반도 오지 않아 days 에 없는 거래일일 수 있다


@dataclass
class Result:
    session: int
    status: list[str]      # OK LOW_TURNOVER TOO_NEW HALTED NOT_COMMON PRICE_CHECK NO_DATA
    vol_grade: np.ndarray  # 1~5, 대상이 아니면 0
    reasons: list[list[str]]
    unknown: list[list[str]]
    loss_two_years: np.ndarray
    facts: dict[str, np.ndarray]
    hold: list[str]        # 비어 있으면 내보낸다
    notes: list[str]       # check_runs 에 남길 말


def is_common(market: str, symbol: str, name: str, kind: str | None) -> bool:
    """보통주인가. 한국은 코드와 이름으로, 미국은 야후가 준 종류로 가린다"""
    if market == "KR":
        return bool(re.fullmatch(r"[0-8A-Z][0-9A-Z]{4}0", symbol[:6])) and not re.search("스팩|기업인수목적", name)
    return kind == "EQUITY"


def rank_pct(x: np.ndarray) -> np.ndarray:
    """작은 것부터의 순위 ÷ 개수. 같은 값은 평균 순위, NaN 은 뺀다 — pandas 의 rank(pct=True) 와 같다"""
    out = np.full(len(x), np.nan)
    ok = ~np.isnan(x)
    if ok.any():
        _, inverse, counts = np.unique(x[ok], return_inverse=True, return_counts=True)
        out[ok] = (np.cumsum(counts) - (counts - 1) / 2)[inverse] / ok.sum()
    return out


# ── 행렬 만들기 ─────────────────────────────────────────────
def _forward_fill(x: np.ndarray) -> np.ndarray:
    row = np.where(np.isnan(x), 0, np.arange(len(x))[:, None])
    np.maximum.accumulate(row, axis=0, out=row)
    return np.take_along_axis(x, row, axis=0)


def _find_lost_days(turnover: np.ndarray, market: str) -> np.ndarray:
    """시장 전체 거래대금이 갑자기 꺼진 날 = 야후가 거래량을 빠뜨린 날"""
    lost = np.zeros(len(turnover), bool)
    for t in range(10, len(turnover)):
        lost[t] = turnover[t] < LOST_VOLUME[market] * np.median(turnover[max(0, t - 20):t])
    return lost


def _fix_kr(q: float, day: int, traded_before: bool, splits) -> float | None:
    """하루 31% 를 넘는 움직임. 상·하한가가 30% 라 전날 거래가 있었다면 자료 오류다"""
    if traded_before:
        return 1 / q
    for d, x in splits:
        if abs(d - day) <= 60 and abs(np.log(x)) > .26 and abs(np.log(q * x)) < .45:
            return x                       # 거래 정지 중에 병합·분할했는데 가격에 반영되지 않았다
    if min(np.min(np.abs(q / _RATIOS - 1)), np.min(np.abs(q * _RATIOS - 1))) < .03:
        return 1 / q
    return None                            # 거래 재개 뒤의 진짜 급변


def _fix_us(q: float, day: int, turnover: np.ndarray, splits) -> float | None:
    """2배 이상·절반 이하 움직임 가운데 분할 기록과 맞는 것. turnover 는 앞 20거래일과 그날(마지막)의 거래대금이다.
    기록이 없으면 진짜 급등락이다 — v1 은 정수 비율에 가까워도 고쳤는데 거의 모두 진짜 급락을 지운 것이었다(10년 466건, 그날 거래대금이 평소의 637배).
    기록이 있어도 거래가 폭발했으면 진짜다 — v2 는 병합 닷새 뒤의 12.9배 급등(2026-09-22 의 JAGX)과 65% 급락(12-02 의 IMCC)을 분할로 읽었다"""
    if turnover[-1] > REAL_TURNOVER * np.median(turnover[:-1]):
        return None
    for d, x in splits:
        if abs(d - day) <= SPLIT_NEAR and (abs(q * x - 1) < .15 or abs(q / x - 1) < .15):
            return min((x, 1 / x), key=lambda k: abs(np.log(q * k)))
    return None


def build_panel(market: str, raws: Sequence[Raw]) -> Panel:
    raws = sorted((r for r in raws if len(r.days)), key=lambda r: r.symbol)
    if not raws:
        raise ValueError("받은 시세가 없습니다")
    # 거래일 = 값이 있는 종목 수가 앞뒤 60칸 최대의 절반 이상인 날
    days, count = np.unique(np.concatenate([r.days for r in raws]), return_counts=True)
    days = days[[count[i] >= .5 * count[max(0, i - 60):i + 61].max() for i in range(len(days))]]
    T, N = len(days), len(raws)
    close, adj, volume = (np.full((T, N), np.nan) for _ in range(3))
    for j, r in enumerate(raws):
        i = np.searchsorted(days, r.days)
        ok = i < T
        ok[ok] = days[i[ok]] == r.days[ok]
        close[i[ok], j], adj[i[ok], j], volume[i[ok], j] = r.close[ok], r.adj[ok], r.volume[ok]
    present = ~np.isnan(adj)
    keep = present.any(0)                  # 거래일로 인정된 날에 값이 하나도 없는 종목은 뺀다
    raws = [r for r, k in zip(raws, keep) if k]
    close, adj, volume, present = close[:, keep], adj[:, keep], np.nan_to_num(volume[:, keep]), present[:, keep]
    first = np.argmax(present, 0)
    close, adj = _forward_fill(close), _forward_fill(adj)

    lost = _find_lost_days(np.nansum(close * volume, 1), market)
    good = np.where(~lost)[0]
    for t in np.where(lost)[0]:            # 빠진 거래량은 앞뒤 거래일 평균으로 메운다
        i = np.searchsorted(good, t)
        before, after = good[max(i - 1, 0)], good[min(i, len(good) - 1)]
        k = (volume[t] == 0) & (volume[before] > 0) & (volume[after] > 0)
        volume[t, k] = (volume[before, k] + volume[after, k]) / 2
    turnover = close * volume

    ret = np.vstack([np.full(len(raws), np.nan), adj[1:] / adj[:-1] - 1])
    move = np.nan_to_num(ret)
    fix = np.ones_like(ret)
    for t, j in zip(*np.where(np.abs(move) > .31 if market == "KR" else (move >= 1) | (move <= -.5))):
        q, day, splits = 1 + ret[t, j], int(days[t]), raws[j].splits
        m = _fix_kr(q, day, volume[t - 1, j] > 0, splits) if market == "KR" else _fix_us(q, day, turnover[max(t - 20, 0):t + 1, j], splits)
        if m is not None:
            fix[t, j] = m
    ret = np.where(np.isnan(ret), 0, (1 + np.nan_to_num(ret)) * fix - 1)
    # t 뒤의 보정을 모두 곱해 과거 가격을 지금 단위로 맞춘다. 마지막 날 값은 바뀌지 않는다
    later = np.cumsum(np.log(fix[::-1]), 0)[::-1]
    scale = np.vstack([np.exp(-later[1:]), np.ones(len(raws))])
    # 종목 절반이 거래됐거나 1% 넘게 시세가 온 날은 장이 열린 날이다. 휴장일에도 장외 종목 한둘의 시세는 온다(미국 2026-09-07, 12-25)
    traded = sorted((-1 if r.last_trade is None else r.last_trade for r in raws), reverse=True)
    came = sorted((int(r.days[-1]) for r in raws), reverse=True)
    last_open = max(traded[(len(raws) - 1) // 2], came[len(raws) // 100])
    return Panel(market, days, [r.symbol for r in raws], close * scale, adj * scale, ret, volume, turnover,
                 present, first, lost, [r.splits for r in raws], last_open)


# ── 한국 재무: 그날 알 수 있던 것만 ─────────────────────────
def _known_on(fins: list[Fin], day: int) -> dict[str, float]:
    """항목마다 가장 최근 분기의 값과 그 분기의 끝(순이익, 재무상태표 따로). fins 는 종료일 순서"""
    out: dict[str, float] = {}
    for f in fins:
        end = (f.period_end - EPOCH).days
        if (f.available_from - EPOCH).days > day or end < day - FIN_MAX_AGE_DAYS:
            continue
        for name in ("net_income_ttm", "equity", "total_equity", "assets"):
            if getattr(f, name) is not None:
                out[name] = getattr(f, name)
                out["income_period_end" if name == "net_income_ttm" else "fin_period_end"] = end
    return out


def _share_growth(fins: list[Fin], splits, day: int, day_before: int) -> float | None:
    """주식 수가 몇 배가 됐나(분할·병합 몫은 뺀다). 자본금 비율로 구한다. 모르면 None"""
    name = "capital" if any(f.capital is not None for f in fins) else "capital_common"
    rows = [(f, getattr(f, name)) for f in fins if (getattr(f, name) or 0) > 0]
    if len(rows) < 2:
        return None
    ends = np.array([(f.period_end - EPOCH).days for f, _ in rows])
    capital = np.array([v for _, v in rows], float)
    shares = capital.copy()
    for d, x in splits:
        i = int(np.searchsorted(ends, d, "left"))
        if i == 0 or i >= len(ends) or x <= 0:
            continue
        jump = np.log(capital[i] / capital[i - 1])
        if abs(jump) > .02 and abs(jump - np.log(x)) < abs(jump):
            shares[:i] *= x                # 자본금이 분할 비율만큼 뛴 것 — 늘어난 게 아니다
    known = np.maximum.accumulate([(f.available_from - EPOCH).days for f, _ in rows])
    now, then = (int(np.searchsorted(known, d, "right")) - 1 for d in (day, day_before))
    if then < 0 or ends[now] < day - FIN_MAX_AGE_DAYS:
        return None
    for i in range(then + 1, now + 1):     # 분할 기록이 없는 때에 뛴 자본금은 무상증자였는지 알 수 없다
        if ends[i - 1] < day - HISTORY_DAYS and abs(np.log(capital[i] / capital[i - 1])) > .02:
            return None
    return float(shares[now] / shares[then])


# ── 점검 ────────────────────────────────────────────────────
def _turnover20(p: Panel) -> np.ndarray:
    t = len(p.days) - 1
    return np.where(t - p.first >= MIN_SESSIONS - 1, p.turnover[t - 19:t + 1].mean(0), np.nan)


def _liquid(p: Panel, common: np.ndarray) -> np.ndarray:
    """오늘 거래가 있고 충분히 거래되는 보통주 — 대상 조건에서 주식 수만 뺀 것"""
    t = len(p.days) - 1
    return common & p.present[t] & (p.volume[t] > 0) & (t - p.first >= MIN_SESSIONS) & (_turnover20(p) >= MIN_TURNOVER[p.market])


def _still_halted(p: Panel) -> np.ndarray:
    """오늘 행은 없지만 마지막으로 온 행(닷새 안)에도 거래가 없던 종목. 못 받은 것이 아니다 —
    야후는 거래가 없던 종목의 행을 그날 저녁에는 주지 않고 이튿날 아침에야 거래량 0 으로 준다(2026-12-22 실측: 117종목 중 111종목)"""
    t = len(p.days) - 1
    last = t - np.argmax(p.present[::-1], 0)
    return ~p.present[t] & (last >= t - 5) & (p.volume[last, np.arange(len(p.symbols))] == 0)


def evaluate(panel: Panel, common: np.ndarray, shares: np.ndarray,
             listing: dict[str, Listed] | None, fins: dict[str, list[Fin]] | None,
             before: Before = Before()) -> Result:
    """마지막 거래일의 점검 결과. common·shares 는 panel.symbols 순서. listing 은 listing_is_current 를 통과한 것만 넣는다"""
    p, kr = panel, panel.market == "KR"
    T, N = p.adj.shape
    t = T - 1
    if t < YEAR:
        raise ValueError(f"거래일이 {T}일뿐입니다 — 1년치가 필요합니다")
    age = t - p.first
    blank = np.full(N, np.nan)
    trading = p.present[t] & (p.volume[t] > 0)
    turnover20 = _turnover20(p)
    has_shares = (shares > 0) if kr else np.ones(N, bool)   # 미국은 주식 수를 점검에 쓰지 않는다
    eligible = _liquid(p, common) & has_shares
    status = np.select(
        [~common, ~(p.present[t] | _still_halted(p)) | ~has_shares, ~trading, age < MIN_SESSIONS, ~eligible],
        ["NOT_COMMON", "NO_DATA", "HALTED", "TOO_NEW", "LOW_TURNOVER"], "OK").tolist()

    with np.errstate(all="ignore"):
        volatility = np.where(age >= MIN_SESSIONS, np.log1p(np.maximum(p.ret[t - 19:t + 1], -.999)).std(0, ddof=1), np.nan)
        ret20 = np.where(age >= MIN_SESSIONS, p.adj[t] / p.adj[t - 20] - 1, np.nan)
        from_high = np.where(age >= YEAR - 1, p.adj[t] / p.adj[t - YEAR + 1:t + 1].max(0) - 1, np.nan)
        change = p.close[t] / p.close[t - 1] - 1
    rank = lambda x: rank_pct(np.where(eligible, x, np.nan))
    vol_rank = rank(volatility)
    grade = np.where(eligible, np.minimum((np.nan_to_num(vol_rank) * 5 - 1e-9).astype(int), 4) + 1, 0)
    everyone = np.ones(N, bool)
    # 야후가 지난 기록을 잃은 종목(2026-07-16 의 KB발해인프라, MSGS …)은 첫 가격이 상장한 날이 아니다
    cut = p.days[p.first] - np.array([before.seen.get(s, np.inf) for s in p.symbols]) > KNOWN_BEFORE_DAYS
    hit = {"VOLATILE": vol_rank > .8, "SPIKE": ret20 >= .3, "PLUNGE": ret20 <= -.2, "HALF": from_high <= -.5, "NEW": age < NEW_SESSIONS}
    known = dict.fromkeys(hit, everyone) | {"HALF": age >= YEAR - 1, "NEW": ~cut | (age >= NEW_SESSIONS)}

    net_income, equity, total_equity, assets, income_end, period_end, growth, trend, volume_ratio = (blank.copy() for _ in range(9))
    two_years = np.zeros(N, bool)
    if kr:
        year_ago = max(int(np.searchsorted(p.days, p.days[t] - 365, "right")) - 1, 0)
        for j, symbol in enumerate(p.symbols):
            rows = (fins or {}).get(symbol[:6])
            if not rows:
                continue
            now, then = _known_on(rows, int(p.days[t])), _known_on(rows, int(p.days[year_ago]))
            net_income[j], equity[j], total_equity[j], assets[j], income_end[j], period_end[j] = (
                now.get(k, np.nan) for k in ("net_income_ttm", "equity", "total_equity", "assets", "income_period_end", "fin_period_end"))
            two_years[j] = now.get("net_income_ttm", 0) < 0 and then.get("net_income_ttm", 0) < 0
            if p.first[j] <= year_ago:
                g = _share_growth(rows, p.splits[j], int(p.days[t]), int(p.days[year_ago]))
                growth[j] = np.nan if g is None else g
        with np.errstate(all="ignore"):
            price_to_book = np.where(equity > 0, shares * p.close[t] / equity, np.nan)
        hit |= {"LOSS": net_income < 0, "PRICEY": rank(price_to_book) > .8, "DILUTION": growth >= 1.2}
        known |= {"LOSS": ~np.isnan(net_income), "PRICEY": ~np.isnan(price_to_book), "DILUTION": ~np.isnan(growth)}
    else:
        with np.errstate(all="ignore"):
            trend = np.where(age >= YEAR, p.adj[t - 21] / p.adj[t - YEAR] - 1, np.nan)
            recent, usual = p.volume[t - 4:t + 1].mean(0), p.volume[t - 64:t - 4].mean(0)
            volume_ratio = np.where((age >= 65) & (usual > 0), recent / usual, np.nan)
        hit |= {"DOWNTREND": rank(trend) <= .2, "VOLUME": volume_ratio >= 3}
        known |= {"DOWNTREND": ~np.isnan(trend), "VOLUME": age >= 65}

    hold, notes = _inspect(p, common, eligible, listing, status, before)
    codes = REASONS[p.market]
    out = [s == "OK" for s in status]
    return Result(
        session=int(p.days[t]), status=status,
        vol_grade=np.where(out, grade, 0),
        reasons=[[c for c in codes if hit[c][j] and known[c][j]] if out[j] else [] for j in range(N)],
        unknown=[[c for c in codes if not known[c][j]] if out[j] else [] for j in range(N)],
        loss_two_years=two_years & np.array(out),
        facts={"close": p.close[t], "change_pct": np.where(age >= 1, change, np.nan), "turnover20": turnover20,
               "ret20": ret20, "from_high": from_high, "vol20": volatility, "ret_year": trend, "volume_ratio": volume_ratio,
               "share_growth": growth, "listed_on": np.where((age < NEW_SESSIONS) & ~cut, p.days[p.first], np.nan), "market_cap": shares * p.close[t],
               "equity": equity, "total_equity": total_equity, "net_income_ttm": net_income,
               "assets": assets, "income_period_end": income_end, "fin_period_end": period_end},
        hold=hold, notes=notes)


def _base_gap(p: Panel, listing: dict[str, Listed]) -> np.ndarray:
    """우리 어제 종가가 거래소 기준가와 얼마나 다른가(0.03 = 3%). 견줄 값이 없으면 NaN.
    목록의 '현재가' 는 쓰지 않는다 — 파이프라인이 도는 시각에는 장중 값이거나 시간외 가격이 섞여 있다(2026-12 실측).
    기준가는 언제 만들어진 목록이든 같다"""
    rows = [listing.get(s) for s in p.symbols]
    return np.abs(p.close[-2] / np.array([r.base if r and r.base else np.nan for r in rows]) - 1)


def listing_is_current(p: Panel, common: np.ndarray, listing: dict[str, Listed]) -> bool:
    """오늘 목록인가 — 거래되는 종목의 70% 이상에서 기준가가 우리 어제 종가와 같은가.
    장 전 목록, 며칠 묵은 목록, 코스피나 코스닥 한쪽만 온 목록이 여기서 걸러진다"""
    same = _base_gap(p, listing)[_liquid(p, common)] < LISTING_SAME
    return same.size > 0 and same.mean() >= LISTING_FRESH


def _split_mismatch(p: Panel) -> np.ndarray:
    """야후가 병합(여러 주를 한 주로 합침)을 앞 가격에 반영하지 않은 종목. 그대로 두면 '20일 동안 +1,316%' 같은 거짓을 보여 준다(2026-12 의 CAN).
    1년 안에 값이 두 배 넘게 뛰었는데 거래된 주식 수는 평소보다 준 날이 있는지 본다. 진짜로 뛴 날에는 몇 배로 는다(10년 동안 2,132번 가운데 1,811번이 5배 넘음).
    곁에 분할·병합 기록이 있고 그 비율이 움직임의 절반 넘게 설명하면 SPLIT_VOLUME 배까지, 떨어진 날도 본다 — 병합한 날 거래가 함께 는 종목도 있고,
    앞 가격만 고쳐지고 실제 가격은 그대로라 하루 −99% 로 보이는 종목도 있다(2026-12-18 의 BFLR). 기록이 없으면 급락은 진짜다.
    병합 직전에 거래가 폭발했으면 평소보다는 늘어 보이므로 바로 앞 닷새와도 견준다(2026-12-18 의 COOT)"""
    start = len(p.days) - YEAR
    out = np.zeros(len(p.symbols), bool)
    for i, j in zip(*np.where((p.ret[start:] >= 1) | (p.ret[start:] <= -.5))):
        t = start + i
        move = np.log1p(p.ret[t, j])
        recorded = any(abs(d - p.days[t]) <= SPLIT_NEAR and min(abs(move + np.log(x)), abs(move - np.log(x))) < abs(move) / 2 for d, x in p.splits[j])
        limit = SPLIT_VOLUME if recorded else 1 if move > 0 else 0
        before = p.volume[:t, j][p.present[:t, j]]
        if len(before) < MIN_SESSIONS:
            continue
        calmed = move > 0 and p.volume[t, j] < np.median(before[-5:]) * BURST_VOLUME
        out[j] |= calmed or p.volume[t, j] < np.median(before[-20:]) * limit
    return out


def _inspect(p: Panel, common: np.ndarray, eligible: np.ndarray,
             listing: dict[str, Listed] | None, status: list[str], before: Before) -> tuple[list[str], list[str]]:
    """그날 자료를 믿을 수 있는가 (spec 7.3). 한 종목만 어긋나면 status 를 PRICE_CHECK 로 바꾼다"""
    hold, notes = [], []
    t, count = len(p.days) - 1, max(int(eligible.sum()), 1)
    if p.last_open > p.days[t]:
        # 앞 거래일을 또 점검해 정상이라고 하면 하루가 조용히 빠지고, 워커는 휴장일로 읽는다
        hold.append("장이 열렸는데 시세가 절반도 오지 않음")
    if p.lost[t]:
        hold.append("시장 전체 거래량이 비어 있음")
    repeated = float((p.close[t, eligible] == p.close[t - 1, eligible]).mean()) if eligible.any() else 0.0
    if repeated > MAX_REPEATED:
        hold.append(f"종가가 전날과 똑같은 종목 {repeated:.0%}")
    # 요청이 실패한 종목은 받은 자료에 아예 없다 — 우리 안에서 세지 않고 지난번에 있던 종목과 견준다
    here = {s for s, ok in zip(p.symbols, p.present[t] | _still_halted(p)) if ok}
    missing = sum(s not in here for s in before.priced) / max(len(before.priced), 1)
    if missing > MAX_MISSING:
        hold.append(f"오늘 시세를 못 받은 종목 {missing:.0%}")
    # 일부 종목의 거래량만 0 으로 온 날. 그대로 내보내면 멀쩡한 종목이 '거래 정지' 로 보인다
    r = int(np.where(~p.lost[:t])[0][-1])
    traded = common & (p.volume[r] > 0) & (p.turnover[max(r - 19, 0):r + 1].mean(0) >= MIN_TURNOVER[p.market])
    silent = float((traded & p.present[t] & (p.volume[t] == 0)).sum() / max(traded.sum(), 1))
    if silent > MAX_SILENT:
        hold.append(f"오늘 거래량이 비어 있는 종목 {silent:.0%}")
    if not eligible.any():
        hold.append("대상 종목이 하나도 없음")
    elif before.usual_count and eligible.sum() < MIN_OF_USUAL * before.usual_count:
        hold.append(f"대상 종목이 {int(eligible.sum()):,}개뿐(보통 {before.usual_count:,.0f}개)")
    if p.market != "KR":                                    # 견줄 거래소 기준가가 없어 가격의 모양으로 본다
        for j in np.where(_split_mismatch(p))[0]:
            status[j] = "PRICE_CHECK"
        return hold, notes
    if listing is None:
        notes.append("거래소 목록이 없거나 다른 날의 것이라 비교하지 않음")
    # 기준가와 어긋나면 어제 종가가 틀렸거나 권리락·분할이 반영되지 않은 것이다. 등급이 없는 종목도 가격은 보여 주므로 모두 견준다
    gap = _base_gap(p, listing or {})
    wrong = ((gap > LISTING_GAP) & eligible).sum() / count
    if wrong > MAX_DISAGREE:
        hold.append(f"어제 종가가 거래소와 다른 종목 {wrong:.0%}")
    doubted = np.isin(p.symbols, list(before.doubted))      # 견줄 값이 없으면 지난번 판단을 그대로 둔다
    for j in np.where(np.where(np.isnan(gap), doubted, gap > LISTING_GAP))[0]:
        status[j] = "PRICE_CHECK"
    return hold, notes


def outcome(panel: Panel, column: int, session: int, horizon: int = 60) -> tuple[int, float, float] | None:
    """session 다음 거래일 종가에 샀다면: (산 날, 그 뒤 60거래일 안 최저, 60거래일 뒤).
    아직 기간이 안 찼으면 None, 산 날 거래가 없었으면 값이 NaN"""
    t = int(np.searchsorted(panel.days, session))
    if t >= len(panel.days) or panel.days[t] != session or t + 1 + horizon >= len(panel.days):
        return None
    entry = panel.adj[t + 1, column]
    if not panel.volume[t + 1, column] > 0 or np.isnan(entry):
        return int(panel.days[t + 1]), float("nan"), float("nan")
    path = panel.adj[t + 1:t + 2 + horizon, column] / entry - 1
    return int(panel.days[t + 1]), float(path.min()), float(path[-1])
