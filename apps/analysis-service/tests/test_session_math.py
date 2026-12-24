"""가격 수집의 '미마감 세션' 경계 테스트.

여기서 지키는 것: 런이 거래소 현지 자정을 넘겨도 직전 세션 봉은 남기고,
아직 열리지 않았거나 진행 중인 세션의 봉만 거르는가. 경계가 하루 어긋나면
매일 최신 봉을 버리거나(가격 정체) 미완성 봉을 저장한다(데이터 계약 중단).
"""
from datetime import date, datetime, timezone

from app.collectors.session_math import exchange_timezone, first_unclosed_date


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_kr_after_kst_midnight_drops_next_day_only():
    # 2026-10-19 실패 런: 15:10 UTC = 10-20 00:10 KST — 10-19 봉은 남기고 10-20 봉은 거른다
    assert first_unclosed_date("KR", utc(2026, 10, 19, 15, 10)) == date(2026, 10, 20)


def test_kr_evening_run_keeps_today():
    # 평소 런: 12:39 UTC = 21:39 KST — 당일 세션은 마감됐으므로 남긴다
    assert first_unclosed_date("KR", utc(2026, 10, 23, 12, 39)) == date(2026, 10, 24)


def test_kr_intraday_drops_today():
    # 11:00 KST 장중 수동 실행 — 진행 중인 당일 봉은 미완성이다
    assert first_unclosed_date("KR", utc(2026, 10, 26, 2, 0)) == date(2026, 10, 26)


def test_kr_close_boundary():
    # 15:30 KST 정각부터 당일 세션을 마감으로 본다
    assert first_unclosed_date("KR", utc(2026, 10, 26, 6, 29)) == date(2026, 10, 26)
    assert first_unclosed_date("KR", utc(2026, 10, 26, 6, 30)) == date(2026, 10, 27)


def test_us_scheduled_run_before_et_midnight_keeps_session():
    # cron 03:13 UTC = 전날 23:13 EDT — 10-26 세션은 마감됐다
    assert first_unclosed_date("US", utc(2026, 10, 27, 3, 13)) == date(2026, 10, 27)


def test_us_delayed_run_after_et_midnight_keeps_previous_session():
    # 7시간 지연 10:13 UTC = 06:13 EDT 10-27 — 10-26 봉은 남기고 10-27 봉은 거른다
    assert first_unclosed_date("US", utc(2026, 10, 27, 10, 13)) == date(2026, 10, 27)


def test_us_after_dst_ends_uses_est():
    # 11-02 부터 EST(UTC-5): 21:00 UTC = 16:00 EST — 마감 시각 정각
    assert first_unclosed_date("US", utc(2026, 11, 2, 20, 59)) == date(2026, 11, 2)
    assert first_unclosed_date("US", utc(2026, 11, 2, 21, 0)) == date(2026, 11, 3)


def test_unknown_market_does_not_filter():
    assert first_unclosed_date("JP", utc(2026, 10, 26, 0, 0)) is None


def test_exchange_timezone():
    assert [exchange_timezone(m) for m in ("US", "KR", "JP")] == ["America/New_York", "Asia/Seoul", None]
