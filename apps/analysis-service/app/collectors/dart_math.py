"""
DART 재무정보 일괄 파일(opendart.fss.or.kr) 해석 — 네트워크·DB·pandas 를 타지 않는다.

시험할 때 쓴 해석(`~/stock-signal-archive/longterm-20261222/code/parse_dart.py`, `panel.py: fin()`)을 옮긴 것이다.
여기 식이 달라지면 화면의 '100개 중 몇 개' 가 거짓이 된다 — 고치면 scripts/checkup_parity.py 를 다시 돌릴 것.
"""
import re
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, NamedTuple

# 항목 코드(ifrs / ifrs-full / dart 접두어는 뗀다) → 우리가 부르는 이름
BALANCE = {
    "Assets": "assets",
    "Equity": "equity",
    "EquityAttributableToOwnersOfParent": "owner_equity",
    "IssuedCapital": "capital",
    "IssuedCapitalOfCommonStock": "capital_common",
}
INCOME = {
    "ProfitLoss": "total_income",
    "ProfitLossAttributableToOwnersOfParent": "owner_income",
}
FILE_NAME = re.compile(r"(20\d{2})_([1-4])Q_(BS|PL)_(\d+)\.zip")
ITEM_CODE = re.compile(r"^(?:ifrs|ifrs-full|dart)_(\w+)$")
STOCK_CODE = re.compile(r"^[0-9A-Z]{6}$")
# 직전 연간으로 인정하는 간격. 3분기말에서 앞 연말까지가 273일이다
MAX_DAYS_TO_ANNUAL = 300
# 결산일 뒤 이만큼 지나야 '그날 알 수 있던 재무' 로 친다
LAG_DAYS, ANNUAL_LAG_DAYS = 60, 100
# 회사가 이만큼 있는 표에서 절반도 못 읽으면 형식이 바뀐 것으로 본다(2015~2026년 파일은 모두 90% 넘게 읽힌다)
WORTH_CHECKING = 30


class Item(NamedTuple):
    """파일 한 줄에서 뽑은 값"""
    code: str
    period_end: date
    quarter: int
    consolidated: bool
    item: str
    current: float
    prev_cumulative: float | None   # 전년 같은 기간 누적(손익만)
    rank: int = 0                   # 손익계산서 0, 포괄손익계산서 1 — 작은 쪽을 쓴다


class Fin(NamedTuple):
    """kr_financials 한 행"""
    code: str
    period_end: date
    quarter: int
    available_from: date
    net_income_ttm: float | None
    equity: float | None         # 지배주주 몫. 없으면 전체 — 순자산 대비 가격용
    total_equity: float | None   # 전체 자본 — 부채비율용(지배주주 몫으로 나누면 크게 부풀려진다)
    assets: float | None
    capital: float | None
    capital_common: float | None


def _number(cells: list[str], index: int | None) -> float | None:
    if index is None or index >= len(cells):
        return None
    try:
        return float(cells[index].replace(",", "").strip())
    except ValueError:
        return None


def _columns(header: list[str], is_balance: bool) -> tuple[int, int | None]:
    """(당기 칸, 전년 같은 기간 누적 칸). 분기 손익은 '3개월' 이 아니라 '누적' 을 쓴다"""
    names = [h.strip() for h in header]
    current = [i for i, h in enumerate(names) if i > 11 and h.startswith("당기")]
    if not current:
        raise ValueError(f"머리줄에 '당기' 칸이 없음 — DART 파일 형식이 바뀌었는지 볼 것: {names[:16]}")
    if is_balance:
        return current[0], None
    previous = [i for i, h in enumerate(names) if i > 11 and h.startswith("전기") and "누적" in h]
    return (next((i for i in current if "누적" in names[i]), current[0]),
            previous[0] if previous else None)


def parse(file_name: str, inner_name: str, text: str) -> list[Item]:
    """압축 안의 글 파일 하나. 형식이 어긋난 줄은 그 줄만 건너뛴다"""
    _, quarter, sheet, _ = FILE_NAME.search(file_name).groups()
    known = BALANCE if sheet == "BS" else INCOME
    consolidated, rank = "연결" in inner_name, int("포괄" in inner_name)
    lines = text.split("\n")
    current, previous = _columns(lines[0].rstrip("\r").split("\t"), sheet == "BS")
    items, listed = [], set()
    for line in lines[1:]:
        cells = line.rstrip("\r").split("\t")
        if len(cells) < 13:
            continue
        listed.add(cells[1])
        if cells[9] != "KRW":
            continue
        match = ITEM_CODE.match(cells[10])
        code = cells[1].strip("[]")
        if not match or match.group(1) not in known or not STOCK_CODE.match(code):
            continue
        value = _number(cells, current)
        if value is None:
            continue
        try:
            end = date.fromisoformat(cells[7])
        except ValueError:
            continue
        items.append(Item(code, end, int(quarter), consolidated, known[match.group(1)], value,
                          _number(cells, previous), rank))
    read = len({i.code for i in items})
    if len(listed) >= WORTH_CHECKING and read < len(listed) / 2:
        raise ValueError(f"{inner_name}: 회사 {len(listed)}곳 가운데 {read}곳만 읽힘 — DART 파일 형식이 바뀌었는지 볼 것")
    return items


def read_zip(path: Path) -> list[Item]:
    """내려받은 압축 파일 하나. 안쪽 파일 이름의 '연결'·'포괄' 로 표의 종류를 가린다"""
    items = []
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            try:
                name = info.filename.encode("cp437").decode("cp949")
            except UnicodeError:
                name = info.filename
            items += parse(path.name, name, z.read(info).decode("cp949", "ignore"))
    return items


def derive(items: Iterable[Item]) -> list[Fin]:
    """회사 × 분기 한 행으로 모으고 최근 네 분기 순이익을 만든다"""
    best: dict[tuple, Item] = {}
    for i in items:
        key = (i.code, i.period_end, i.quarter, i.item)
        old = best.get(key)
        # 연결이 먼저, 같은 연결 여부면 손익계산서가 먼저, 그것도 같으면 먼저 나온 줄
        if old is None or (not i.consolidated, i.rank) < (not old.consolidated, old.rank):
            best[key] = i
    quarters: dict[tuple, dict[str, Item]] = {}
    annual: dict[tuple[str, str], list[tuple[date, float]]] = {}
    for (code, end, quarter, name), i in best.items():
        quarters.setdefault((code, end, quarter), {})[name] = i
        if quarter == 4 and name in INCOME.values():
            annual.setdefault((code, name), []).append((end, i.current))
    for years in annual.values():
        years.sort()

    def last_four(code: str, end: date, quarter: int, item: Item | None) -> float | None:
        if item is None:
            return None
        if quarter == 4:
            return item.current
        before = [v for e, v in annual.get((code, item.item), [])
                  if e < end and (end - e).days <= MAX_DAYS_TO_ANNUAL]
        if not before or item.prev_cumulative is None:
            return None
        return item.current + before[-1] - item.prev_cumulative

    out = []
    for (code, end, quarter), row in sorted(quarters.items()):
        value = lambda name: row[name].current if name in row else None
        income = last_four(code, end, quarter, row.get("owner_income"))
        if income is None:
            income = last_four(code, end, quarter, row.get("total_income"))
        equity = value("owner_equity")
        out.append(Fin(
            code, end, quarter,
            end + timedelta(days=ANNUAL_LAG_DAYS if quarter == 4 else LAG_DAYS),
            income, equity if equity is not None else value("equity"),
            value("equity"), value("assets"), value("capital"), value("capital_common")))
    return out


def pick_files(listing_html: str) -> list[str]:
    """최근 두 분기와, 그 네 분기 합에 필요한 직전 연간. 같은 파일이 여러 번 올라오면 마지막 것"""
    newest: dict[tuple[int, int, str], tuple[int, str]] = {}
    for m in FILE_NAME.finditer(listing_html):
        key = (int(m[1]), int(m[2]), m[3])
        newest[key] = max(newest.get(key, (0, "")), (int(m[4]), m[0]))
    recent = sorted({(y, q) for y, q, _ in newest})[-2:]
    wanted = set(recent) | {(y - 1, 4) for y, q in recent if q != 4}
    return [name for (y, q, _), (_, name) in sorted(newest.items()) if (y, q) in wanted]
