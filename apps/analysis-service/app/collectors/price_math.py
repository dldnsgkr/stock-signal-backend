"""
받은 일봉을 ① DB 에 넣을 행(모두 조정한 값)과 ② 점검 계산용 원자료로 나눈다. 거래소 목록도 여기서 읽는다.

수집기에서 떼어낸 이유는 `session_math` 와 같다 — CI 시험이 yfinance·DB 를 import 하지 않게 한다.
`bars` 는 열 이름별 배열이다: days(거래소 현지 날짜, 1970-01-01 부터의 일수) open high low close adj volume split
"""
from datetime import date, timedelta
from typing import Iterable, Mapping

import numpy as np

from app.engine.checkup import EPOCH, Listed, Raw

Bars = Mapping[str, np.ndarray]


def db_rows(stock_id: int, bars: Bars, keep_from: date) -> list[dict]:
    """price_daily 행. 시가·고가·저가에 종가와 같은 조정 비율을 곱한다(yfinance auto_adjust=True 와 같은 값)"""
    prices = np.array([bars[k] for k in ("open", "high", "low", "close", "adj")], float)
    keep = (bars["days"] >= (keep_from - EPOCH).days) & np.isfinite(prices).all(0) & (prices[3] > 0)
    open_, high, low, close, adj = prices[:, keep]
    ratio = adj / close
    volume = np.nan_to_num(bars["volume"][keep].astype(float))
    return [
        {"stock_id": stock_id, "date": EPOCH + timedelta(days=int(d)), "open": float(o), "high": float(h),
         "low": float(l), "close": float(c), "volume": int(v), "adj_close": float(c)}
        for d, o, h, l, c, v in zip(bars["days"][keep], open_ * ratio, high * ratio, low * ratio, adj, volume)
    ]


def raw_series(symbol: str, bars: Bars) -> Raw | None:
    """점검 계산이 쓰는 값. 시험 때처럼 종가와 조정 종가만 있으면 그날을 쓴다. 가격이 하나도 없으면 None"""
    keep = np.isfinite(bars["close"]) & np.isfinite(bars["adj"]) & (bars["close"] > 0) & (bars["adj"] > 0)
    if not keep.any():
        return None
    # 분할은 가격이 빈 날(거래 정지 중)에 적혀 오기도 한다 — 빈 날을 버리기 전에 뽑는다
    splits = tuple((int(d), float(x)) for d, x in zip(bars["days"], np.nan_to_num(bars["split"])) if x > 0)
    return Raw(symbol, bars["days"][keep], bars["close"][keep], bars["adj"][keep],
               np.nan_to_num(bars["volume"][keep].astype(float)), splits)


def _number(value) -> float | None:
    """'71,900' 도 읽는다. 마감 전 목록의 '-' 나 빈 칸은 None"""
    try:
        x = float(str(value).replace(",", ""))
    except ValueError:
        return None
    return x if np.isfinite(x) else None


def parse_listing(rows: Iterable[Mapping], suffix: str) -> dict[str, Listed]:
    """FinanceDataReader 거래소 목록 → 종목별 주식 수와 기준가(현재가 - 전일 대비)"""
    out = {}
    for row in rows:
        shares, price, change = (_number(row.get(k)) for k in ("Stocks", "Close", "Changes"))
        if row.get("Code") and shares:
            base = price - change if price and change is not None else 0
            out[f"{str(row['Code']).zfill(6)}{suffix}"] = Listed(shares, base if base > 0 else None)
    return out
