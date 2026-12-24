import logging
from datetime import datetime, date, timedelta
import yfinance as yf
from yfinance.exceptions import YFRateLimitError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, case, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from app.models.db_models import Stock, Market, FinancialMetrics, QuarterlyFinancials, AnalystEstimate
from app.collectors.financial_math import (
    PBR_MAX, PER_MAX, derive_ratio, extract_equity, implied_shares, safe_amount, safe_float,
)

logger = logging.getLogger(__name__)

# 분기 손익계산서 — 티커마다 행 이름이 다르다. 앞쪽을 우선한다.
Q_REVENUE_KEYS = ("Total Revenue", "Operating Revenue")
Q_OP_INCOME_KEYS = ("Total Operating Income As Reported", "Operating Income", "EBIT")
Q_NET_INCOME_KEYS = ("Net Income From Continuing Operation Net Minority Interest",
                     "Net Income Common Stockholders", "Net Income")
# 최신 분기가 이보다 오래됐을 때만 다시 받는다. 분기 실적은 3개월마다 갱신되므로
# 매일 받을 이유가 없다 — 첫 전수 수집 후에는 대부분 건너뛴다.
QUARTERLY_REFRESH_DAYS = 80


async def collect_financials(
    db: AsyncSession,
    market_code: str = "US",
    offset: int = 0,
    limit: int = 200,
) -> dict:
    stale_before = date.today() - timedelta(days=QUARTERLY_REFRESH_DAYS)
    this_month = date.today().replace(day=1)
    this_month_ts = datetime.combine(this_month, datetime.min.time())
    now_ts = datetime.utcnow()

    # ⚠️ 정렬 기준은 '분기 데이터 보유' 가 아니라 **이번 달 시도 여부** 다.
    #
    # v3.15.4 는 분기 미보유를 앞에 뒀는데 두 가지가 깨졌다(2026-08-16 실측):
    #   1) 워커가 한 런 안에서 offset 0,200,400... 으로 도는데, 앞 배치가 수집을
    #      끝내면 그 종목이 뒤로 밀려 **뒤 종목이 앞으로 당겨진다** → offset=200 이
    #      방금 당겨온 종목을 건너뛴다. 매 런 절반쯤 흘렸다(US 2,768종목 미시도).
    #   2) yfinance 에 분기 데이터가 아예 없는 종목(US 491개)은 아무리 받아도
    #      '미보유' 라 **영원히 앞에 남는다** → offset 을 0 으로 고정하면 그 자리에 갇힌다.
    #
    # 그래서 "이번 달에 financial_metrics 를 쓴 적 있는가" 로 나눈다. 분기 데이터가
    # 없는 종목도 한 번 시도하면 뒤로 가므로 갇히지 않고, 다음 달이면 다시 앞에 온다.
    # 워커는 offset 을 0 으로 고정하고 pending 이 0 이 되면 멈춘다.
    # ⚠️ '시도함' 표시는 **결과와 무관하게** 남아야 한다.
    # v3.15.6 은 financial_metrics 행 존재로 판단했는데, yfinance 에 데이터가 없어
    # skip 된 종목은 행이 안 생겨 **영원히 맨 앞에 남았다.** offset 이 0 고정이라
    # 같은 200개를 매 배치 다시 받아 한 런(2,000슬롯·약 46분)을 통째로 낭비했다
    # (2026-08-26 로그: collected:0, skipped:200, pending:200 이 10회 반복).
    # → 처리한 종목은 성공/실패와 무관하게 `stocks.updated_at` 을 찍어 뒤로 보낸다.
    tried_this_month = case((Stock.updated_at < this_month_ts, 0),
                            (Stock.updated_at.is_(None), 0), else_=1)
    result = await db.execute(
        select(Stock)
        .join(Market)
        .where(Market.code == market_code, Stock.is_active == True)
        .order_by(tried_this_month, Stock.id)
        .offset(offset)
        .limit(limit)
    )
    stocks = result.scalars().all()

    # 이번 달에 아직 손대지 않은 종목이 몇 개인가 — 워커가 이 값으로 루프를 멈춘다.
    # (0 이면 이번 달 전수를 한 바퀴 돈 것이다)
    pending = sum(
        1 for s in stocks
        if s.updated_at is None or s.updated_at < this_month_ts
    )

    # 종목마다 쿼리하면 배치당 수백 번이 되므로 한 번에 읽는다.
    latest_q: dict[int, date] = {}
    if stocks:
        q_rows = await db.execute(
            select(QuarterlyFinancials.stock_id, func.max(QuarterlyFinancials.period_end))
            .where(QuarterlyFinancials.stock_id.in_([s.id for s in stocks]))
            .group_by(QuarterlyFinancials.stock_id)
        )
        latest_q = {sid: pe for sid, pe in q_rows.all()}

    # 종목 점검이 미국 시가총액에 쓸 주식 수를 함께 남긴다(한국은 거래소 목록이 준다). 표가 없는 DB 면 넘어간다
    keep_shares = market_code == "US" and (await db.execute(text("SELECT to_regclass('stock_facts')"))).scalar() is not None

    collected = 0
    quarters_saved = 0
    skipped = 0
    errors = 0
    refused = False    # 야후가 요청이 많다고 거절했다

    for stock in stocks:
        # ⚠️ 결과와 무관하게 **먼저** 찍는다. 아래에서 skip/에러로 빠져나가도 이 종목은
        # '이번 달 확인함' 이 되어 다음 배치에서 뒤로 밀린다. 이걸 성공 경로에만 두면
        # 데이터 없는 종목이 큐 앞에 영원히 남아 런 전체를 낭비한다(v3.15.6 회귀).
        tried_at, stock.updated_at = stock.updated_at, now_ts

        try:
            ticker = yf.Ticker(stock.symbol)
            info = ticker.info or {}

            # 섹터·업종은 종목 목록 수집기(SEC EDGAR / FinanceDataReader)가 주지 않아
            # `stocks.sector` 가 US 0.9% / KR 1.3% 만 채워져 있었다 — `/sectors` 섹터 분석과
            # 성과 리포트의 섹터별 집계가 사실상 1% 표본으로 돌고 있었다(2026-08-09 발견).
            # yfinance `info` 에는 들어 있고 여기서 이미 호출하므로 **추가 API 비용 없이** 채운다.
            # 이미 값이 있으면 덮어쓰지 않는다.
            if not stock.sector and info.get("sector"):
                stock.sector = str(info["sector"])[:100]
            if not stock.industry and info.get("industry"):
                stock.industry = str(info["industry"])[:100]

            # 분기 손익계산서 — 최신 분기가 오래됐을 때만 받는다(별도 API 호출이라 비싸다).
            # ⚠️ period_end 는 회계 분기 종료일이지 공시일이 아니다. 쓰는 쪽에서 공시 지연을 적용할 것.
            last_q = latest_q.get(stock.id)
            if last_q is None or last_q < stale_before:
                quarters_saved += await _upsert_quarterly(db, stock.id, ticker)

            roe = safe_float(info.get("returnOnEquity"))
            per = safe_float(info.get("trailingPE"))
            pbr = safe_float(info.get("priceToBook"))
            revenue = safe_amount(info.get("totalRevenue"))
            net_income = safe_amount(info.get("netIncomeToCommon"))
            operating_income = safe_amount(info.get("operatingIncome") or info.get("ebitda"))
            debt_ratio = safe_float(info.get("debtToEquity"))
            if debt_ratio is not None:
                debt_ratio = debt_ratio / 100

            # ── PER/PBR 폴백 (2026-08-03) ──
            # yfinance 는 `.KS` 티커에 trailingPE·priceToBook 을 주지 않는다(실측).
            # 그래서 KR 은 financial_metrics 5,011행 전체에 PER/PBR 이 0건이었고,
            # 가치 전략이 통째로 죽어 앙상블이 모멘텀 단일 모델로 붕괴했다
            # (KR 모멘텀 가중치 0.889, 모멘텀 100%로 채점되는 종목 40.7%).
            # 시총·순이익·자기자본은 정상 제공되므로 없을 때만 직접 계산해 채운다.
            #
            # 반사실 검증(scripts/counterfactual_value.py, KR 42런·채점 112,104건):
            # 임계값 65 기준 알파 PER+PBR +0.18~0.37%p, 적중률도 전 구성 양수.
            # BUY 신호는 약 25% 늘어난다.
            #
            # **있는 값은 절대 덮어쓰지 않는다.** US 는 trailingPE 가 없으면 대개
            # 적자라 이 폴백으로도 None 이 나와, 실제로 채워지는 건 5,584종목 중
            # 108개뿐이다(2026-08-03 측정). 즉 사실상 KR 전용이다.
            market_cap = safe_amount(info.get("marketCap"))

            # 애널리스트 추정치 — 종목 상세의 Forward P/E·시나리오 표시용(스코어링 미사용).
            # 같은 `info` 에 있으므로 추가 호출 없이 적재한다. 값이 하나라도 있을 때만.
            await _upsert_estimates(db, stock.id, info)
            if keep_shares:
                await _upsert_shares(db, stock.id, info)

            if per is None:
                per = derive_ratio(market_cap, net_income, PER_MAX)
            if pbr is None and market_cap:
                # balance_sheet 는 info 와 별도 네트워크 호출이라, 결과를 쓸 수 있을
                # 때(시총이 있을 때)만 부른다. KR 배치 200종목 기준 약 +80초.
                pbr = derive_ratio(market_cap, _fetch_equity(ticker), PBR_MAX)

            # 데이터가 하나도 없으면 스킵
            if all(v is None for v in [roe, per, pbr, revenue, net_income]):
                logger.debug(f"{stock.symbol}: no financial data available")
                skipped += 1
                continue

            period_end = date.today().replace(day=1)
            period_type = "annual"

            existing = await db.execute(
                select(FinancialMetrics).where(
                    FinancialMetrics.stock_id == stock.id,
                    FinancialMetrics.period_type == period_type,
                    FinancialMetrics.period_end == period_end,
                )
            )
            fm = existing.scalar_one_or_none()

            if fm:
                fm.roe = roe
                fm.per = per
                fm.pbr = pbr
                fm.revenue = revenue
                fm.operating_income = operating_income
                fm.net_income = net_income
                fm.debt_ratio = debt_ratio
            else:
                fm = FinancialMetrics(
                    stock_id=stock.id,
                    period_type=period_type,
                    period_end=period_end,
                    roe=roe,
                    per=per,
                    pbr=pbr,
                    revenue=revenue,
                    operating_income=operating_income,
                    net_income=net_income,
                    debt_ratio=debt_ratio,
                )
                db.add(fm)

            await db.flush()
            collected += 1
            logger.info(f"{stock.symbol}: ROE={roe}, PER={per}, PBR={pbr}")

        except YFRateLimitError:
            # 거절은 그 종목 탓이 아니다. '확인함' 을 되돌리지 않으면 다음 달까지 건너뛴다.
            # 받은 것은 저장하고 멈춘다 — 남은 종목은 다음 실행이 이어 받는다.
            stock.updated_at = tried_at
            refused = True
            break
        except Exception as e:
            logger.error(f"Error collecting financials for {stock.symbol}: {e}")
            # ⚠️ 이 rollback 은 **배치 전체**의 미커밋 변경을 되돌린다(기존 동작).
            # 실측 errors=0 이라 드러난 적은 없지만, 중간에 한 건 터지면 앞선 종목들의
            # 수집분과 '확인함' 표시가 함께 날아간다. 트랜잭션 구조를 savepoint 로
            # 바꾸는 게 정석이나 범위가 커서 지금은 두고, 최소한 **이 종목은 다시 찍어**
            # 큐 앞에 영원히 남지 않게 한다.
            await db.rollback()
            stock.updated_at = now_ts
            errors += 1
            continue

    await db.commit()
    logger.info(f"Financial batch [offset={offset} limit={limit}]: {collected} collected, {skipped} skipped, {errors} errors")
    return {"collected": collected, "skipped": skipped, "errors": errors,
            "quarters_saved": quarters_saved, "total_in_batch": len(stocks),
            "pending": pending, "refused": refused}


async def _upsert_estimates(db: AsyncSession, stock_id: int, info: dict) -> None:
    """yfinance info 의 애널리스트 추정치를 종목당 1행으로 upsert (표시 전용)."""
    count = info.get("numberOfAnalystOpinions")
    vals = {
        "forward_eps": safe_float(info.get("forwardEps")),
        "trailing_eps": safe_float(info.get("trailingEps")),
        "trailing_pe": safe_float(info.get("trailingPE")),
        "target_mean": safe_float(info.get("targetMeanPrice")),
        "target_high": safe_float(info.get("targetHighPrice")),
        "target_low": safe_float(info.get("targetLowPrice")),
        "analyst_count": int(count) if isinstance(count, (int, float)) and count == count else None,
    }
    if all(v is None for v in vals.values()):
        return
    vals["updated_at"] = datetime.utcnow()
    stmt = pg_insert(AnalystEstimate).values(stock_id=stock_id, **vals)
    await db.execute(stmt.on_conflict_do_update(index_elements=["stock_id"], set_=vals))


async def _upsert_shares(db: AsyncSession, stock_id: int, info: dict) -> None:
    """상장 주식 수와 재무 통화를 stock_facts 에 남긴다. 값이 없으면 지난 값을 둔다.

    통화를 함께 두는 까닭: 달러로 거래되지만 재무는 다른 통화로 내는 회사(TSM 등)의
    순이익을 달러로 보여 주면 틀린다."""
    shares = implied_shares(info)
    if shares is None:
        return
    await db.execute(text("""
        INSERT INTO stock_facts (stock_id, shares, shares_date, fin_currency) VALUES (:id, :shares, :today, :currency)
        ON CONFLICT (stock_id) DO UPDATE SET shares = excluded.shares, shares_date = excluded.shares_date, fin_currency = excluded.fin_currency"""),
        {"id": stock_id, "shares": shares, "today": date.today(), "currency": (info.get("financialCurrency") or "")[:3] or None})


async def _upsert_quarterly(db: AsyncSession, stock_id: int, ticker) -> int:
    """분기 손익계산서를 quarterly_financials 에 upsert. 저장한 분기 수를 반환."""
    try:
        q = ticker.quarterly_income_stmt
    except Exception as e:
        logger.debug(f"quarterly_income_stmt 실패 (stock {stock_id}): {e}")
        return 0
    if q is None or getattr(q, "empty", True):
        return 0

    def row_map(keys):
        row = next((k for k in keys if k in q.index), None)
        if row is None:
            return {}
        out = {}
        for col in q.columns:
            v = safe_amount(q.loc[row][col])
            if v is not None:
                out[col] = v
        return out

    rev, opi, net = row_map(Q_REVENUE_KEYS), row_map(Q_OP_INCOME_KEYS), row_map(Q_NET_INCOME_KEYS)
    periods = set(rev) | set(opi) | set(net)
    saved = 0
    for col in periods:
        try:
            period_end = col.date() if hasattr(col, "date") else col
        except Exception:
            continue
        existing = await db.execute(
            select(QuarterlyFinancials).where(
                QuarterlyFinancials.stock_id == stock_id,
                QuarterlyFinancials.period_end == period_end,
            )
        )
        qf = existing.scalar_one_or_none()
        if qf:
            qf.revenue = rev.get(col)
            qf.operating_income = opi.get(col)
            qf.net_income = net.get(col)
        else:
            db.add(QuarterlyFinancials(
                stock_id=stock_id, period_end=period_end,
                revenue=rev.get(col), operating_income=opi.get(col), net_income=net.get(col),
            ))
        saved += 1
    return saved


def _fetch_equity(ticker) -> float | None:
    """yfinance balance_sheet 조회. 실패해도 수집 전체를 막지 않는다."""
    try:
        return extract_equity(ticker.balance_sheet)
    except Exception as e:
        logger.debug(f"balance_sheet fetch failed: {e}")
        return None
