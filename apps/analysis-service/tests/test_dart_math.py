"""DART 재무정보 일괄 파일 해석. 글은 손으로 만든 것이다(실제 회사 값이 아니다)."""
import zipfile
from datetime import date

import pytest

from app.collectors.dart_math import derive, parse, pick_files, read_zip

HEAD = ["재무제표종류", "종목코드", "회사명", "시장구분", "업종", "업종명", "결산월",
        "결산기준일", "보고서종류", "통화", "항목코드", "항목명"]
Q3_PL = HEAD + ["당기 3분기 3개월 ", "당기 3분기 누적 ", "전기 3분기 3개월 ", "전기 3분기 누적 ", "전기", "전전기"]
Q3_BANK = HEAD + ["당기 3분기말", "전기말", "전전기말", ""]
Q3_BS = HEAD + ["당기 3분기말", "전기말", "전전기말", ""]
ANNUAL_PL = HEAD + ["", "당기", "", "", "전기", "전전기", ""]

OWNER = "ifrs-full_ProfitLossAttributableToOwnersOfParent"
TOTAL = "ifrs-full_ProfitLoss"
Q3_FILE, ANNUAL_FILE, BS_FILE = "2026_3Q_PL_1.zip", "2025_4Q_PL_1.zip", "2026_3Q_BS_1.zip"
INCOME, COMPREHENSIVE = "2026_3분기보고서_02_손익계산서_x.txt", "2026_3분기보고서_03_포괄손익계산서_x.txt"
INCOME_CON = "2026_3분기보고서_02_손익계산서_연결_x.txt"
BS, BS_CON = "2026_3분기보고서_01_재무상태표_x.txt", "2026_3분기보고서_01_재무상태표_연결_x.txt"


def sheet(head, *rows):
    return "\r\n".join("\t".join(r) for r in (head, *rows))


def row(item, *values, code="[000001]", end="2026-09-30", currency="KRW"):
    return ["손익계산서", code, "가나", "유가", "1", "업", "12", end, "3분기보고서", currency, item, "이름", *values]


def annual(item, value, code="[000001]", end="2025-12-31"):
    return row(item, "", value, "", "", "1", "1", "", code=code, end=end)


def by_item(items):
    return {(i.code, i.item, i.consolidated): i for i in items}


def one(fins, quarter=3):
    return next(f for f in fins if f.quarter == quarter)


def test_reads_only_krw_rows_and_known_items():
    text = sheet(Q3_PL,
                 row(TOTAL, "1", "2", "3", "4", "", ""),
                 row(TOTAL, "1", "2", "3", "4", "", "", code="[000002]", currency="USD"),
                 row("dart_OperatingIncomeLoss", "1", "2", "3", "4", "", ""))
    assert [(i.code, i.item) for i in parse(Q3_FILE, INCOME, text)] == [("000001", "total_income")]


@pytest.mark.parametrize("read,listed,ok", [(20, 40, True), (19, 40, False), (0, 30, False), (0, 29, True)])
def test_sheet_that_is_mostly_unreadable_is_an_error(read, listed, ok):
    """형식은 새 파일부터 바뀐다. 못 읽은 채 성공으로 끝나면 옛 분기에 묶인 것을 아무도 모른다.
    회사가 몇 안 되는 표(갓 나온 분기, 은행·보험)는 달러로 보고하는 회사만 있을 수도 있어 따지지 않는다"""
    text = sheet(Q3_PL, *(row(TOTAL, "1", "2", "3", "4", "", "", code=f"[{i:06d}]", currency="KRW" if i < read else "원") for i in range(listed)))
    if ok:
        assert len(parse(Q3_FILE, INCOME, text)) == read
    else:
        with pytest.raises(ValueError, match=f"{listed}곳 가운데 {read}곳"):
            parse(Q3_FILE, INCOME, text)


def test_income_uses_cumulative_column():
    (i,) = parse(Q3_FILE, INCOME, sheet(Q3_PL, row(TOTAL, "10", "1,234", "20", "-5,678", "", "")))
    assert (i.current, i.prev_cumulative) == (1234.0, -5678.0)


def test_sheet_without_cumulative_column_has_no_previous():
    # 은행·보험·증권 양식에는 '누적' 칸이 없다. 전년 같은 기간을 모르면 네 분기 합을 만들 수 없다
    (i,) = parse(Q3_FILE, COMPREHENSIVE, sheet(Q3_BANK, row(OWNER, "500", "600", "700", "")))
    assert (i.current, i.prev_cumulative) == (500.0, None)


def zipped(path, sheets):
    """실제 파일처럼 안쪽 이름과 글이 모두 cp949 인 압축. 이름표가 없어 파이썬은 이름을 cp437 로 읽는다"""
    with zipfile.ZipFile(path, "w") as z:
        for name, text in sheets.items():
            z.writestr(name.encode("cp949").decode("cp437"), text.encode("cp949"))
    return path


def test_read_zip_tells_consolidated_sheets_by_korean_name(tmp_path):
    path = zipped(tmp_path / Q3_FILE, {INCOME: sheet(Q3_PL, row(TOTAL, "1", "2", "3", "4", "", "")),
                                       INCOME_CON: sheet(Q3_PL, row(TOTAL, "5", "6", "7", "8", "", ""))})
    assert {i.consolidated: i.current for i in read_zip(path)} == {False: 2.0, True: 6.0}


def test_changed_header_is_an_error():
    """머리줄이 바뀌면 조용히 건너뛰지 않는다 — 적자 항목이 통째로 '확인 못 함' 이 되고도 모르게 된다"""
    with pytest.raises(ValueError, match="당기"):
        parse(Q3_FILE, INCOME, sheet(HEAD + ["이번 분기", "지난 분기"], row(TOTAL, "1", "2")))


def test_annual_uses_current_year():
    (i,) = parse(ANNUAL_FILE, "2025_사업보고서_02_손익계산서_x.txt", sheet(ANNUAL_PL, annual(OWNER, "-149")))
    assert (i.quarter, i.current, i.period_end) == (4, -149.0, date(2025, 12, 31))


def test_consolidated_wins_per_item():
    alone = parse(BS_FILE, BS, sheet(Q3_BS, row("ifrs-full_Assets", "100", "", "", ""),
                                     row("ifrs-full_IssuedCapital", "7", "", "", "")))
    group = parse(BS_FILE, BS_CON, sheet(Q3_BS, row("ifrs-full_Assets", "300", "", "", "")))
    f = one(derive(alone + group))
    assert (f.assets, f.capital) == (300.0, 7.0)   # 연결에 없는 항목은 별도 값


def test_income_statement_wins_over_comprehensive():
    comp = parse(Q3_FILE, COMPREHENSIVE, sheet(Q3_PL, row(TOTAL, "9", "9", "9", "9", "", "")))
    inc = parse(Q3_FILE, INCOME, sheet(Q3_PL, row(TOTAL, "1", "2", "3", "4", "", "")))
    year = parse(ANNUAL_FILE, "2025_사업보고서_02_손익계산서_x.txt", sheet(ANNUAL_PL, annual(TOTAL, "10")))
    for order in (comp + inc + year, year + inc + comp):
        assert one(derive(order)).net_income_ttm == 2 + 10 - 4


def test_ttm_is_current_plus_last_annual_minus_prev():
    items = parse(Q3_FILE, INCOME_CON, sheet(Q3_PL, row(OWNER, "0", "176.1", "0", "40.3", "", "")))
    items += parse(ANNUAL_FILE, "2025_사업보고서_02_손익계산서_연결_x.txt", sheet(ANNUAL_PL, annual(OWNER, "-149.8")))
    assert round(one(derive(items)).net_income_ttm, 1) == -14.0
    assert one(derive(items), 4).net_income_ttm == -149.8


def test_ttm_missing_annual_is_none():
    q3 = parse(Q3_FILE, INCOME, sheet(Q3_PL, row(TOTAL, "1", "2", "3", "4", "", "")))
    assert one(derive(q3)).net_income_ttm is None
    old = parse("2024_4Q_PL_1.zip", "2024_사업보고서_02_손익계산서_x.txt", sheet(ANNUAL_PL, annual(TOTAL, "10", end="2024-12-31")))
    assert one(derive(q3 + old)).net_income_ttm is None   # 300일보다 앞선 연간은 직전 연간이 아니다


def test_ttm_falls_back_to_total_when_owner_share_missing():
    items = parse(Q3_FILE, INCOME, sheet(Q3_PL, row(OWNER, "1", "50", "1", "5", "", ""), row(TOTAL, "1", "60", "1", "6", "", "")))
    items += parse(ANNUAL_FILE, "2025_사업보고서_02_손익계산서_x.txt", sheet(ANNUAL_PL, annual(TOTAL, "100")))
    assert one(derive(items)).net_income_ttm == 60 + 100 - 6   # 지배주주 몫의 연간이 없다


def test_equity_prefers_owner_share():
    items = parse(BS_FILE, BS, sheet(Q3_BS, row("ifrs-full_Equity", "90", "", "", ""),
                                     row("ifrs-full_EquityAttributableToOwnersOfParent", "80", "", "", "")))
    assert (one(derive(items)).equity, one(derive(items)).total_equity) == (80.0, 90.0)
    items = parse(BS_FILE, BS, sheet(Q3_BS, row("ifrs-full_Equity", "90", "", "", "")))
    assert one(derive(items)).equity == 90.0


def test_available_from():
    items = parse(BS_FILE, BS, sheet(Q3_BS, row("ifrs-full_Assets", "1", "", "", "")))
    items += parse("2025_4Q_BS_1.zip", "2025_사업보고서_01_재무상태표_x.txt",
                   sheet(HEAD + ["당기", "전기", "전전기", ""], row("ifrs-full_Assets", "1", "", "", "", end="2025-12-31")))
    assert {f.quarter: f.available_from for f in derive(items)} == {3: date(2026, 11, 29), 4: date(2026, 4, 10)}


def test_bad_row_does_not_stop_the_file():
    text = sheet(Q3_PL, ["짧은 줄"], row(TOTAL, "1", "글자", "3", "4", "", ""), row(TOTAL, "1", "2", "3", "x", "", "", code="[000002]"),
                 row(TOTAL, "1", "2", "3", "4", "", "", code="[000003]", end="날짜아님"), row(TOTAL, "1", "7", "3", "4", "", "", code="[000004]"))
    got = by_item(parse(Q3_FILE, INCOME, text))
    assert [k[0] for k in got] == ["000002", "000004"]
    assert got[("000002", "total_income", False)].prev_cumulative is None


def test_letter_codes_are_kept_and_broken_codes_dropped():
    text = sheet(Q3_PL, row(TOTAL, "1", "2", "3", "4", "", "", code="[0126Z0]"), row(TOTAL, "1", "2", "3", "4", "", "", code="[12]"))
    assert [i.code for i in parse(Q3_FILE, INCOME, text)] == ["0126Z0"]


LISTING = "".join(f"<a onclick=\"download('{n}')\">" for n in (
    "2025_3Q_BS_20261216065236.zip", "2025_3Q_PL_20261216065550.zip", "2025_4Q_BS_20261222030320.zip", "2025_4Q_PL_20261222030644.zip",
    "2026_1Q_BS_20261216074349.zip", "2026_1Q_PL_20261216074717.zip", "2026_2Q_BS_20261216081047.zip", "2026_2Q_PL_20261216081438.zip",
    "2026_3Q_BS_20261215000000.zip", "2026_3Q_BS_20261222032722.zip", "2026_3Q_PL_20261222033027.zip", "2026_3Q_CF_20261222033500.zip"))


def test_pick_files_takes_two_latest_quarters_and_needed_annual():
    assert pick_files(LISTING) == [
        "2025_4Q_BS_20261222030320.zip", "2025_4Q_PL_20261222030644.zip",
        "2026_2Q_BS_20261216081047.zip", "2026_2Q_PL_20261216081438.zip",
        "2026_3Q_BS_20261222032722.zip", "2026_3Q_PL_20261222033027.zip"]


def test_pick_files_after_annual_report():
    more = LISTING + "2026_4Q_BS_20270401000000.zip 2026_4Q_PL_20270401000001.zip"
    assert sorted({f[:7] for f in pick_files(more)}) == ["2025_4Q", "2026_3Q", "2026_4Q"]


def test_pick_files_from_an_empty_page():
    assert pick_files("<html>점검 중</html>") == []
