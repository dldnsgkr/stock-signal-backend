import logging
from datetime import datetime, timedelta
import numpy as np
import yfinance as yf
from yfinance.exceptions import YFRateLimitError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text
from app.models.db_models import Stock, Market
from app.collectors.price_math import db_rows, fill_last_close, raw_series
from app.collectors.session_math import exchange_timezone, first_unclosed_date
from app.engine import run_cache
from app.engine.checkup import HISTORY_DAYS

logger = logging.getLogger(__name__)

# 점검 계산이 쓰는 기간. 휴장으로 기준일이 오늘보다 며칠 앞설 때도 모자라지 않게 조금 더 받는다
FETCH_DAYS = HISTORY_DAYS + 10
# price_daily 에 넣는 기간 — neon-retention.sql 의 가격 보존과 같은 값.
# 보관된 모든 행을 매번 다시 쓰므로 행마다 조정 시점이 달라지던 문제가 생기지 않는다.
KEEP_DAYS = 120
_COLUMNS = {"open": "Open", "high": "High", "low": "Low", "close": "Close", "adj": "Adj Close",
            "volume": "Volume", "split": "Stock Splits"}


def _bars(df) -> dict[str, np.ndarray]:
    """yfinance 표 → price_math 가 읽는 배열. 날짜는 거래소 현지 날짜"""
    days = df.index.tz_localize(None).values.astype("datetime64[D]").astype(np.int64)
    return {"days": days, **{name: df[column].to_numpy(float) for name, column in _COLUMNS.items()}}


async def collect_prices(
    db: AsyncSession,
    market_code: str = "US",
    days: int = FETCH_DAYS,
    offset: int = 0,
    limit: int = 300,
) -> dict:
    result = await db.execute(
        # 객체가 아니라 값으로 읽는다 — 한 종목이 DB 오류로 rollback 되면 객체는 만료돼
        # 뒤따르는 종목까지 모두 실패한다.
        select(Stock.id, Stock.symbol)
        .join(Market)
        .where(Market.code == market_code, Stock.is_active == True)
        # ⚠️ ORDER BY 필수 — 워커가 offset 0,100,200... 으로 나눠 부르는데, 정렬이 없으면
        # Postgres 가 배치마다 다른 순서를 줘 일부 종목은 안 받고 일부는 두 번 받는다.
        # EC2 에선 행 순서가 우연히 안정적이라 드러나지 않다가, 새로 적재한 Neon 에서
        # US 가격 최신일 커버리지가 87%→75% 로 빠졌다(2026-10-15, 1,286종목 누락).
        .order_by(Stock.id)
        .offset(offset)
        .limit(limit)
    )
    stocks = result.all()

    if not stocks:
        return {"collected": 0, "skipped": 0, "errors": 0, "total_in_batch": 0}

    now = datetime.now()
    start_date = now - timedelta(days=days)
    # yfinance 의 end 는 exclusive → +1 해야 당일 종가까지 포함된다.
    # (KST 거래소는 타임존 차이로 하루를 더 잃어 KR 가격이 이틀씩 밀려 있었음)
    end_date = now + timedelta(days=1)
    start_str = start_date.strftime("%Y-%m-%d")
    end_str = end_date.strftime("%Y-%m-%d")
    keep_from = now.date() - timedelta(days=KEEP_DAYS)
    # 거래소 현지 기준 아직 마감 안 된 세션의 봉은 버린다 — 배치 도중 현지 자정을 넘기면
    # 뒤쪽 종목만 다음 날짜 봉을 받아 데이터 계약이 끊긴다(session_math 참조).
    # 배치 시작 시 한 번만 잡는다 — 같은 배치 안에서 경계가 바뀌지 않게.
    unclosed_from = first_unclosed_date(market_code)
    timezone = exchange_timezone(market_code)

    collected = 0
    skipped = 0
    errors = 0
    filled = 0        # 비어 온 마지막 종가를 채운 종목
    refused_at = None  # 야후가 요청이 많다고 거절한 자리
    raws, kinds = [], {}

    for i, stock in enumerate(stocks):
        try:
            ticker = yf.Ticker(stock.symbol)
            # 비워 두면 yfinance 가 시간대를 묻느라 종목마다 요청을 한 번 더 보낸다(파이프라인은 늘 새 컴퓨터라 기억해 둔 것이 없다).
            # 2026-12-24 에 야후는 미국 실행의 요청 11,000여 번째에서 거절했다. 한 번씩이면 전체가 7,700여 번이다.
            ticker._tz = timezone
            # 조정하지 않은 값으로 받는다 — 점검 계산에는 분할만 조정한 종가(거래대금)와
            # 모두 조정한 종가(수익률)가 둘 다 필요하다. DB 에 넣는 값은 전과 같다(db_rows).
            df = ticker.history(start=start_str, end=end_str, auto_adjust=False, actions=True)

            if df is None or df.empty:
                skipped += 1
                continue
            if unclosed_from is not None:
                df = df[df.index.date < unclosed_from]

            received, meta = _bars(df), ticker.history_metadata
            traded_at = meta.get("regularMarketTime")
            traded_on = traded_at.date() if hasattr(traded_at, "date") else None
            if traded_on and unclosed_from and traded_on >= unclosed_from:
                traded_on = None    # 아직 마감되지 않은 장의 체결이다. 그 장의 봉은 위에서 버렸다
            bars = fill_last_close(received, meta.get("regularMarketPrice"), traded_on)
            filled += bars is not received
            raw = raw_series(stock.symbol, bars, traded_on)
            if raw is not None:
                raws.append(raw)
                kinds[stock.symbol] = meta.get("instrumentType")

            # 장중이거나 미완성 봉이면 yfinance 가 OHLC 를 NaN 으로 준다.
            # 그대로 저장하면 수익률 계산이 오염되므로 db_rows 가 버린다.
            rows = db_rows(stock.id, bars, keep_from)
            if not rows:
                skipped += 1
            else:
                await db.execute(
                    text("""
                        INSERT INTO price_daily (stock_id, date, open, high, low, close, volume, adj_close)
                        VALUES (:stock_id, :date, :open, :high, :low, :close, :volume, :adj_close)
                        ON CONFLICT (stock_id, date) DO UPDATE SET
                            open = EXCLUDED.open, high = EXCLUDED.high,
                            low = EXCLUDED.low, close = EXCLUDED.close,
                            volume = EXCLUDED.volume, adj_close = EXCLUDED.adj_close
                        -- 매 런 120일치를 다시 쓰므로 값이 같은 행까지 UPDATE 하면 런마다 수십만
                        -- 행이 새로 써져 죽은 행이 쌓인다(Neon 512MB 한도에서 price_daily 115→139MB).
                        -- 소급 조정(배당·스플릿)이나 당일 거래량 보정처럼 바뀐 행만 쓴다.
                        WHERE (price_daily.open, price_daily.high, price_daily.low,
                               price_daily.close, price_daily.volume, price_daily.adj_close)
                              IS DISTINCT FROM
                              (EXCLUDED.open, EXCLUDED.high, EXCLUDED.low,
                               EXCLUDED.close, EXCLUDED.volume, EXCLUDED.adj_close)
                    """),
                    rows,
                )
                await db.commit()
                collected += len(rows)

        except YFRateLimitError:
            # 더 두드리지 않고 어디서 멈췄는지 알린다. 워커가 쉬었다가 거기서부터 다시 부른다(worker.processor.ts)
            refused_at = offset + i
            break
        except Exception as e:
            logger.error(f"Error collecting prices for {stock.symbol}: {e}")
            await db.rollback()
            errors += 1

    try:
        run_cache.save_prices(market_code, offset, raws, kinds)
    except Exception as e:  # 점검용 파일 때문에 가격 수집이 멈추면 안 된다
        logger.error(f"점검용 가격 저장 실패 [offset={offset}]: {e}")

    logger.info(f"Price batch [offset={offset} limit={limit}]: {collected} rows, {skipped} skipped, {errors} errors, {filled} filled")
    return {"collected": collected, "skipped": skipped, "errors": errors, "filled": filled, "total_in_batch": len(stocks), "refused_at": refused_at}
