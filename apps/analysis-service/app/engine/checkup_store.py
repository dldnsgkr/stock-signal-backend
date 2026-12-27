"""점검 결과의 DB 읽기·쓰기. 계산은 checkup.py 가 하고, 여기서는 재료를 모으고 결과를 남긴다.

표의 뜻은 prisma/migrations/20261223_add_checkup_tables/migration.sql 에 적었다(Prisma 모델 없음).
한 번의 저장은 한 트랜잭션이다 — 화면이 반만 바뀐 날을 읽는 일이 없다.
"""
import json
import math
from datetime import date, datetime, timedelta
from statistics import median

import numpy as np
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.collectors.dart_math import Fin
from app.engine import run_cache
from app.engine.checkup import EPOCH, RULE_VERSION, Before, Panel, Result, build_panel, evaluate, is_common, listing_is_current, outcome

NEW_WINDOW = 20           # 직전 이만큼의 거래일에 없던 이유만 '새로 생김'
SCORE_SESSIONS = 60       # 산 날부터 세는 거래일
USUAL_RUNS, USUAL_MIN = 20, 5
STALE_DAYS = 14           # 재무(매주)나 거래소 목록(매일)이 이보다 오래 안 오면 알린다

FIN_COLUMNS = {
    "code": "text", "period_end": "date", "quarter": "int", "available_from": "date",
    "net_income_ttm": "numeric", "equity": "numeric", "total_equity": "numeric", "assets": "numeric",
    "capital": "numeric", "capital_common": "numeric",
}
CHECK_COLUMNS = {
    "stock_id": "int", "session_date": "date", "market": "text", "run_id": "int", "vol_grade": "int",
    "reasons": "text[]", "new_reasons": "text[]", "unknown": "text[]", "reason_count": "int",
    "loss_two_years": "boolean", "turnover20": "numeric",
}
FACT_COLUMNS = {
    "stock_id": "int", "session_date": "date", "status": "text", "close": "numeric", "change_pct": "numeric",
    "turnover20": "numeric", "ret20": "numeric", "from_high": "numeric", "vol20": "numeric", "ret_year": "numeric",
    "volume_ratio": "numeric", "share_growth": "numeric", "listed_on": "date", "shares": "numeric", "shares_date": "date",
    "market_cap": "numeric", "equity": "numeric", "net_income_ttm": "numeric", "debt_ratio": "numeric",
    "pbr": "numeric", "per": "numeric", "income_period_end": "date", "fin_period_end": "date",
}
TODAY_ONLY = ("change_pct", "turnover20", "ret20", "from_high", "vol20", "ret_year", "volume_ratio")   # 오늘 시세가 있어야 뜻이 있는 값
FROM_PRICE = ("close", *TODAY_ONLY, "share_growth", "market_cap")                                       # 가격이나 분할 기록에서 나온 값
# 칸에 들어가는 가장 큰 값. 넘치는 값 하나가 그날 전체를 멈추지 않게 비워 둔다
LIMITS = dict.fromkeys(("change_pct", "ret20", "from_high", "vol20", "ret_year", "volume_ratio", "share_growth", "debt_ratio", "pbr", "per"), 1e8) \
    | {"close": 1e14, "min_ret_60": 1e5, "ret_60": 1e5}


async def run(db: AsyncSession, market: str) -> dict:
    """이번 실행에서 받은 시세로 마지막 거래일을 점검하고 저장한다. notes 는 운영 알림으로 갈 말만 담는다"""
    raws, kinds = run_cache.load_prices(market)
    panel = build_panel(market, raws)
    session = _date(max(panel.days[-1], panel.last_open))       # 시세가 오지 않은 거래일은 그날의 보류로 남긴다

    stocks = {r.symbol: r for r in await _rows(db, """
        SELECT s.id, s.symbol, s.name, s.created_at, f.session_date, f.status, f.shares, f.shares_date FROM stocks s
        JOIN markets m ON m.id = s.market_id LEFT JOIN stock_facts f ON f.stock_id = s.id
        WHERE m.code = :market AND s.is_active""", market=market)}
    panel_stocks = [stocks.get(symbol) for symbol in panel.symbols]
    common = np.array([s is not None and is_common(market, s.symbol, s.name, kinds.get(s.symbol)) for s in panel_stocks])
    received = run_cache.load_listing(market) or {}
    listing = received if listing_is_current(panel, common, received) else None     # 오늘 것이 아니면 못 받은 것으로 친다
    shares = np.array([_shares_today(panel, j, s, listing, received) for j, s in enumerate(panel_stocks)])
    fins, alerts = await _kr_financials(db) if market == "KR" else (None, [])
    if market == "KR" and listing is None:
        alerts += _listing_age(stocks.values(), session)
    if sum(r.last_trade is None for r in raws) > len(raws) / 2:
        alerts.append("마지막 체결일을 모르는 종목이 절반 넘음(장중에 돌렸으면 정상) — 시세가 한 줄도 오지 않은 거래일을 휴장일로 읽을 수 있음")

    last_ok = await _last_ok(db, market)
    result = evaluate(panel, common, shares, listing, fins, Before(
        priced=[s.symbol for s in stocks.values() if s.session_date == last_ok] if last_ok else await _priced_on(db, market, _date(panel.days[-2])),
        usual_count=await _usual_count(db, market, session),
        doubted=[s.symbol for s in stocks.values() if s.status == "PRICE_CHECK"],
        seen={s.symbol: (s.created_at.date() - EPOCH).days for s in stocks.values()}))
    hold = list(result.hold)
    if last_ok and session < last_ok:
        hold.append(f"이미 점검한 {last_ok} 보다 앞선 시세만 있음")

    eligible = result.status.count("OK")
    run_id = await _save_run(db, market, session, "HELD" if hold else "OK", eligible, " · ".join(hold + alerts + result.notes) or None)
    if not hold:
        await _save_checks(db, market, session, run_id, panel, result, panel_stocks)
        await _save_facts(db, market, session, panel, result, panel_stocks, stocks, listing)
        await _copy_month_end(db, market, session)
        await _score(db, market, panel, result.status)
    streak = await not_ok_streak(db, market)
    await db.commit()
    return {"status": "HELD" if hold else "OK", "session": session.isoformat(), "eligible": eligible,
            "hold": hold, "notes": alerts, "not_ok_streak": streak}


async def record_failure(db: AsyncSession, market: str, error: Exception) -> int:
    """점검이 오류로 끝난 날을 남기고, 며칠째인지 돌려준다"""
    ((session,),) = await _rows(db, """
        SELECT max(p.date) FROM price_daily p JOIN stocks s ON s.id = p.stock_id
        JOIN markets m ON m.id = s.market_id WHERE m.code = :market""", market=market)
    await _save_run(db, market, session or date.today(), "FAILED", None, str(error)[:500])
    streak = await not_ok_streak(db, market)
    await db.commit()
    return streak


async def not_ok_streak(db: AsyncSession, market: str) -> int:
    """마지막으로 정상이던 날 뒤로 보류·실패가 이어진 거래일 수"""
    ((count,),) = await _rows(db, """
        SELECT count(DISTINCT session_date) FROM check_runs WHERE market = :market AND session_date > coalesce(
            (SELECT max(session_date) FROM check_runs WHERE market = :market AND status = 'OK'), '-infinity')""", market=market)
    return count


# ── 재료 ────────────────────────────────────────────────────
def _shares_today(panel: Panel, j: int, stock, listing, received) -> float:
    """오늘의 주식 수. 오늘 자 거래소 목록에 없으면 마지막으로 받은 값에 그 뒤의 분할을 곱한다"""
    row = (listing or {}).get(panel.symbols[j])
    if row and row.shares > 0:
        return row.shares
    if stock is not None and stock.shares:
        return float(stock.shares) * math.prod(x for d, x in panel.splits[j] if _date(d) > stock.shares_date)
    row = received.get(panel.symbols[j])            # 저장해 둔 값이 없는 종목은 묵은 목록이라도 쓴다
    return row.shares if row and row.shares > 0 else math.nan


async def _kr_financials(db: AsyncSession) -> tuple[dict[str, list[Fin]], list[str]]:
    fins: dict[str, list[Fin]] = {}
    updated = None
    for r in await _rows(db, "SELECT * FROM kr_financials ORDER BY code, period_end, quarter"):
        amounts = (None if v is None else float(v) for v in (r.net_income_ttm, r.equity, r.total_equity, r.assets, r.capital, r.capital_common))
        fins.setdefault(r.code, []).append(Fin(r.code, r.period_end, r.quarter, r.available_from, *amounts))
        updated = max(updated or r.updated_at, r.updated_at)
    if updated is None:
        return fins, ["한국 재무가 비어 있음"]
    days = (datetime.now() - updated).days
    return fins, [f"한국 재무가 {days}일째 그대로임"] if days > STALE_DAYS else []


def _listing_age(stocks, session: date) -> list[str]:
    """오늘 자 목록은 이레에 하루쯤 빠진다(정상) — 오래 이어질 때만 알린다"""
    last = max((s.shares_date for s in stocks if s.shares_date), default=None)
    if last is None:
        return ["오늘 자 거래소 목록을 받은 적이 없음"]
    days = (session - last).days
    return [f"오늘 자 거래소 목록을 {days}일째 못 받음"] if days > STALE_DAYS else []


async def _priced_on(db: AsyncSession, market: str, day: date) -> list[str]:
    """그날 시세가 있는 종목. 견줄 지난 점검이 없는 첫날에만 쓴다"""
    return [r.symbol for r in await _rows(db, """
        SELECT s.symbol FROM price_daily p JOIN stocks s ON s.id = p.stock_id JOIN markets m ON m.id = s.market_id
        WHERE m.code = :market AND s.is_active AND p.date = :day""", market=market, day=day)]


async def _usual_count(db: AsyncSession, market: str, session: date) -> float | None:
    """이날보다 앞서 정상이던 날의 대상 종목 수(중앙값). 견줄 날이 적으면 None"""
    counts = [r.eligible_count for r in await _rows(db, """
        SELECT eligible_count FROM check_runs WHERE market = :market AND rule_version = :rule AND status = 'OK' AND session_date < :session
        ORDER BY session_date DESC LIMIT :n""", market=market, rule=RULE_VERSION, session=session, n=USUAL_RUNS)]
    return median(counts) if len(counts) >= USUAL_MIN else None


async def _last_ok(db: AsyncSession, market: str, before: date = date.max) -> date | None:
    ((day,),) = await _rows(db, "SELECT max(session_date) FROM check_runs WHERE market = :market AND status = 'OK' AND session_date < :before",
                            market=market, before=before)
    return day


async def save_kr_financials(db: AsyncSession, fins: list[Fin]) -> int:
    """회사 × 분기를 넣는다. 이미 있으면 새 값으로 바꾼다(회사가 보고서를 고쳐 내기도 한다)"""
    values = ", ".join(f"{c} = excluded.{c}" for c in FIN_COLUMNS if c not in ("code", "period_end", "quarter"))
    await db.execute(text(f"""{_insert("kr_financials", FIN_COLUMNS)}
        ON CONFLICT (code, period_end, quarter) DO UPDATE SET {values}, updated_at = now()"""), {"rows": _json([f._asdict() for f in fins])})
    await db.commit()
    return len(fins)


# ── 저장 ────────────────────────────────────────────────────
async def _save_run(db, market: str, session: date, status: str, eligible: int | None, note: str | None) -> int | None:
    """이미 정상으로 끝난 날은 나중의 보류·실패로 덮지 않는다(그때는 None)"""
    saved = await _rows(db, """
        INSERT INTO check_runs AS c (market, session_date, rule_version, status, eligible_count, note, finished_at)
        VALUES (:market, :session, :rule, :status, :eligible, :note, now())
        ON CONFLICT (market, session_date, rule_version) DO UPDATE
        SET status = excluded.status, eligible_count = excluded.eligible_count, note = excluded.note, finished_at = excluded.finished_at
        WHERE c.status <> 'OK' OR excluded.status = 'OK' RETURNING c.id""",
        market=market, session=session, rule=RULE_VERSION, status=status, eligible=eligible, note=note)
    return saved[0].id if saved else None


async def _save_checks(db, market: str, session: date, run_id: int, panel: Panel, result: Result, panel_stocks) -> None:
    since = _date(panel.days[-1 - NEW_WINDOW])
    seen = {r.stock_id: set(r.reasons) for r in await _rows(db, """
        SELECT c.stock_id, array_remove(array_agg(DISTINCT x), NULL) AS reasons FROM stock_checks c LEFT JOIN LATERAL unnest(c.reasons) x ON true
        WHERE c.market = :market AND c.session_date >= :since AND c.session_date < :session GROUP BY 1""",
        market=market, since=since, session=session)}
    checks = []
    for j, status in enumerate(result.status):
        if status != "OK":
            continue
        sid, reasons = panel_stocks[j].id, result.reasons[j]
        checks.append({
            "stock_id": sid, "session_date": session, "market": market, "run_id": run_id, "vol_grade": int(result.vol_grade[j]),
            "reasons": reasons, "new_reasons": [c for c in reasons if c not in seen[sid]] if sid in seen else [],
            "unknown": result.unknown[j], "reason_count": len(reasons), "loss_two_years": bool(result.loss_two_years[j]),
            "turnover20": _number(result.facts["turnover20"][j]),
        })
    await db.execute(text("DELETE FROM stock_checks WHERE market = :market AND session_date = :session"), {"market": market, "session": session})
    await db.execute(text(_insert("stock_checks", CHECK_COLUMNS)), {"rows": _json(checks)})


async def _save_facts(db, market: str, session: date, panel: Panel, result: Result, panel_stocks, stocks, listing) -> None:
    us = {} if market == "KR" else {r.stock_id: r for r in await _rows(db, """
        SELECT DISTINCT ON (f.stock_id) f.stock_id, f.period_end, f.net_income, f.debt_ratio, f.pbr, f.per FROM financial_metrics f
        JOIN stocks s ON s.id = f.stock_id JOIN markets m ON m.id = s.market_id
        WHERE m.code = :market ORDER BY f.stock_id, f.period_end DESC""", market=market)}
    facts, not_received = [], {s.id for s in stocks.values()}
    for j, stock in enumerate(panel_stocks):
        if stock is None:
            continue
        not_received.remove(stock.id)
        f = {k: _number(v[j]) for k, v in result.facts.items()}
        doubted = result.status[j] == "PRICE_CHECK"
        if doubted:                                 # 지난번에 저장한 가격도 같은 잘못일 수 있어 남겨 두지 않는다
            f |= dict.fromkeys(FROM_PRICE)
        elif not panel.present[-1, j]:              # 오늘 시세가 없다 — 마지막으로 거래된 날의 종가만 남긴다
            f |= dict.fromkeys(TODAY_ONLY)
        listed = (listing or {}).get(stock.symbol)
        own_shares = listed.shares if listed and listed.shares > 0 else None
        facts.append({
            "stock_id": stock.id, "status": result.status[j],
            "session_date": None if doubted else _date(panel.days[np.where(panel.present[:, j])[0][-1]]),
            **{k: f[k] for k in FROM_PRICE},
            "listed_on": None if f["listed_on"] is None else _date(f["listed_on"]),
            "shares": own_shares, "shares_date": session if own_shares else None,
            **(_kr_ratios(f) if market == "KR" else _us_ratios(us.get(stock.id))),
            **({"pbr": None, "per": None} if doubted else {}),      # 미국 것은 야후가 그 가격으로 셈해 준 값이라 따로 비운다
        })
    kept = ("stock_id", "shares", "shares_date")
    updates = ", ".join(f"{c} = excluded.{c}" for c in FACT_COLUMNS if c not in kept)
    await db.execute(text(f"""{_insert("stock_facts", FACT_COLUMNS)} ON CONFLICT (stock_id) DO UPDATE SET {updates}, updated_at = now(),
        shares = coalesce(excluded.shares, stock_facts.shares),
        shares_date = CASE WHEN excluded.shares IS NULL THEN stock_facts.shares_date ELSE excluded.shares_date END"""), {"rows": _json(facts)})
    # 이번에 한 줄도 못 받은 종목은 까닭만 바꾸고 지난 사실을 그 날짜와 함께 둔다
    await db.execute(text(f"""{_insert("stock_facts", {"stock_id": "int", "status": "text"})}
        ON CONFLICT (stock_id) DO UPDATE SET status = excluded.status, updated_at = now()"""),
        {"rows": _json([{"stock_id": i, "status": "NO_DATA"} for i in sorted(not_received)])})


def _kr_ratios(f: dict) -> dict:
    ratio = lambda a, b: a / b if a is not None and b is not None and b > 0 else None
    debt = None if f["assets"] is None or f["total_equity"] is None else f["assets"] - f["total_equity"]
    return {"equity": f["equity"], "net_income_ttm": f["net_income_ttm"], "debt_ratio": ratio(debt, f["total_equity"]),
            "pbr": ratio(f["market_cap"], f["equity"]), "per": ratio(f["market_cap"], f["net_income_ttm"]),
            **{k: None if f[k] is None else _date(f[k]) for k in ("income_period_end", "fin_period_end")}}


def _us_ratios(row) -> dict:
    if row is None:
        return dict.fromkeys(("equity", "net_income_ttm", "debt_ratio", "pbr", "per", "income_period_end", "fin_period_end"))
    amount = lambda v: None if v is None else float(v)
    return {"equity": None, "net_income_ttm": amount(row.net_income), "debt_ratio": amount(row.debt_ratio),
            "pbr": amount(row.pbr), "per": amount(row.per), "income_period_end": row.period_end, "fin_period_end": row.period_end}


# ── 출시 뒤 채점 ────────────────────────────────────────────
async def _copy_month_end(db, market: str, session: date) -> None:
    """달이 바뀐 첫 거래일에, 지난달 마지막 점검 결과를 채점용 표에 옮긴다"""
    previous = await _last_ok(db, market, session)
    if previous is None or (previous.year, previous.month) == (session.year, session.month):
        return
    await db.execute(text("""
        INSERT INTO check_outcomes (stock_id, session_date, rule_version, market, vol_grade, reasons, reason_count)
        SELECT c.stock_id, c.session_date, r.rule_version, c.market, c.vol_grade, c.reasons, c.reason_count
        FROM stock_checks c JOIN check_runs r ON r.id = c.run_id
        WHERE c.market = :market AND c.session_date = :previous ON CONFLICT DO NOTHING"""), {"market": market, "previous": previous})


async def _score(db, market: str, panel: Panel, status: list[str]) -> None:
    """산 날부터 60거래일이 지난 결과를 시험과 같은 방법으로 채점한다. 한 번 매긴 성적은 바꾸지 않으므로,
    가격을 확인 중인 종목은 맞는 가격이 올 때까지 미룬다"""
    column = {symbol: j for j, symbol in enumerate(panel.symbols) if status[j] != "PRICE_CHECK"}
    scored = []
    for r in await _rows(db, """
            SELECT o.stock_id, o.session_date, s.symbol FROM check_outcomes o JOIN stocks s ON s.id = o.stock_id
            WHERE o.market = :market AND o.scored_at IS NULL AND o.session_date <= :last""",
            market=market, last=_date(panel.days[-2 - SCORE_SESSIONS])):
        got = outcome(panel, column[r.symbol], (r.session_date - EPOCH).days, SCORE_SESSIONS) if r.symbol in column else None
        if got:
            scored.append({"stock_id": r.stock_id, "session_date": r.session_date, "entry_date": _date(got[0]),
                           "min_ret_60": _number(got[1]), "ret_60": _number(got[2])})
    if scored:
        await db.execute(text("""
            UPDATE check_outcomes o SET entry_date = x.entry_date, min_ret_60 = x.min_ret_60, ret_60 = x.ret_60, scored_at = now()
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS x(stock_id int, session_date date, entry_date date, min_ret_60 numeric, ret_60 numeric)
            WHERE o.stock_id = x.stock_id AND o.session_date = x.session_date AND o.scored_at IS NULL"""), {"rows": _json(scored)})


# ── 작은 도우미 ─────────────────────────────────────────────
async def _rows(db: AsyncSession, sql: str, **params):
    return (await db.execute(text(sql), params)).all()


def _date(days) -> date:
    return EPOCH + timedelta(days=int(days))


def _number(x) -> float | None:
    x = float(x)
    return x if math.isfinite(x) else None


def _json(rows: list[dict]) -> str:
    fits = lambda k, v: not isinstance(v, float) or abs(v) < LIMITS.get(k, 1e20)
    return json.dumps([{k: v if fits(k, v) else None for k, v in row.items()} for row in rows], default=date.isoformat, allow_nan=False)


def _insert(table: str, columns: dict[str, str]) -> str:
    """여러 행을 JSON 하나로 보내 한 번에 넣는다 — 원격 DB 왕복이 종목 수만큼 늘지 않게"""
    names = ", ".join(columns)
    types = ", ".join(f"{name} {kind}" for name, kind in columns.items())
    return f"INSERT INTO {table} ({names}) SELECT {names} FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS x({types})"
