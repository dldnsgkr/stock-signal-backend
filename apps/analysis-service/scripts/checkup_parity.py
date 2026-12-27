"""
점검 계산(app/engine/checkup.py)이 시험할 때의 계산과 같은 답을 내는지 본다.

시험에 쓴 원자료를 2026-12-21 까지, 그 앞 600일치만 잘라(운영에서 받는 만큼) 새 코드에 넣고
시험 코드가 남긴 결과(final/reference_*_20261221_<규칙>.csv)와 종목마다 비교한다.
하나라도 다르면 화면의 '100개 중 몇 개' 가 거짓이 되므로 종료코드 1 로 끝난다.

  python scripts/checkup_parity.py --archive ~/stock-signal-archive/longterm-20261222 --market KR
"""
import argparse
import csv
import gzip
import json
import sys
from datetime import date, timedelta
from multiprocessing import Pool
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.collectors.dart_math import derive, read_zip  # noqa: E402
from app.engine.checkup import (  # noqa: E402
    EPOCH, FIN_MAX_AGE_DAYS, HISTORY_DAYS, REASONS, RULE_VERSION, YEAR, Listed, Raw, build_panel, evaluate, is_common,
)

SESSION = date(2026, 12, 21)
SKIPPED_BY_TEST = 30          # 시험 코드는 시세가 30일치 미만인 종목을 아예 뺐다. 순위가 밀리지 않게 여기서도 뺀다
UTC_OFFSET = {"KR": 32400, "US": -18000}
FACTS = {"vol20": "vol20", "turnover20": "turnover20", "ret20": "ret20", "from_high": "from_high", "close": "close",
         "mcap": "market_cap", "equity": "equity", "net_income_ttm": "net_income_ttm"}


def read(job: tuple[str, str]) -> tuple[Raw, str | None] | None:
    path, market = job
    result = json.loads(gzip.open(path).read())["chart"]["result"]
    if not result or not result[0].get("timestamp"):
        return None
    r, offset, last = result[0], UTC_OFFSET[market], (SESSION - EPOCH).days
    number = lambda values: np.array([np.nan if v is None else v for v in values], float)
    days = (np.array(r["timestamp"]) + offset) // 86400
    close, adj = number(r["indicators"]["quote"][0]["close"]), number(r["indicators"]["adjclose"][0]["adjclose"])
    volume = np.nan_to_num(number(r["indicators"]["quote"][0]["volume"]))
    ok = (close > 0) & (adj > 0) & (days <= last) & (days > last - HISTORY_DAYS)
    days, close, adj, volume = days[ok], close[ok], adj[ok], volume[ok]
    days, first = np.unique(days, return_index=True)
    splits = sorted(((int(k) + offset) // 86400, s["numerator"] / s["denominator"])
                    for k, s in (r.get("events") or {}).get("splits", {}).items()
                    if s.get("numerator") and s.get("denominator"))
    splits = tuple((d, x) for d, x in splits if last - HISTORY_DAYS < d <= last)
    symbol = Path(path).name.removesuffix(".json.gz")
    return Raw(symbol, days, close[first], adj[first], volume[first], splits), r["meta"].get("instrumentType")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", type=Path, required=True)
    ap.add_argument("--market", choices=["KR", "US"], required=True)
    args = ap.parse_args()
    root, market = args.archive.expanduser(), args.market
    kr = market == "KR"
    files = sorted((root / ("with_letters/dl/yh" if kr else "dl/yus")).glob("[!^]*.json.gz"))
    listing, fins, names, shares = None, None, {}, {}
    with Pool(8) as pool:
        got = [x for x in pool.map(read, [(str(f), market) for f in files], chunksize=40) if x and len(x[0].days) >= SKIPPED_BY_TEST]
        if kr:
            zips = [f for f in sorted((root / "dl/dart").glob("20*Q_*.zip")) if f.name[:7] >= "2023_4Q"]
            fins = {}
            for f in derive(i for part in pool.map(read_zip, zips) for i in part):
                fins.setdefault(f.code, []).append(f)
    if kr:
        with open(root / "dl/list/krx_2026-12-21.csv", encoding="utf-8-sig") as f:
            rows = {r["Code"]: r for r in csv.DictReader(f)}
        listing = {}
        for raw, _ in got:
            r = rows.get(raw.symbol[:6])
            if r:
                listing[raw.symbol] = Listed(float(r["Stocks"]), float(r["Close"]) - float(r["Changes"]))
                names[raw.symbol], shares[raw.symbol] = r["Name"], float(r["Stocks"])
    kinds = {raw.symbol: kind for raw, kind in got}

    panel = build_panel(market, [raw for raw, _ in got])
    common = np.array([is_common(market, s, names.get(s, ""), kinds[s]) for s in panel.symbols])
    result = evaluate(panel, common, np.array([shares.get(s, np.nan) for s in panel.symbols]), listing, fins)

    with open(root / f"final/reference_{market.lower()}_20261221_{RULE_VERSION}.csv") as f:
        want = {r["symbol"]: r for r in csv.DictReader(f)}
    index = {s: j for j, s in enumerate(panel.symbols)}
    ours = {s for s, j in index.items() if result.status[j] == "OK"}
    theirs = {s for s, r in want.items() if r["eligible"] == "True"}
    # 가격이 의심스러워 뺀 종목. 시험에는 없던 자료 검사라 따로 센다(순위에는 그대로 들어가 다른 종목의 답은 같다)
    aside = {s for s in theirs if s in index and result.status[index[s]] == "PRICE_CHECK"}
    theirs -= aside
    lines = []
    lines += [f"{s}: 새 코드만 대상" for s in sorted(ours - theirs)]
    lines += [f"{s}: 시험 코드만 대상 (새 코드 {result.status[index[s]] if s in index else '시세 없음'})" for s in sorted(theirs - ours)]
    both = sorted(ours & theirs)
    # 시험 코드가 '아님' 으로 답한 두 경우를 새 코드는 '모름' 으로 적는다(해당 개수는 같다): 묵은 자본금, 1년이 안 돼 고점을 모르는 종목
    oldest = SESSION - timedelta(days=FIN_MAX_AGE_DAYS)
    stale = {s for s in both if kr and max((f.period_end for f in fins.get(s[:6], []) if f.capital or f.capital_common),
                                           default=EPOCH) < oldest}
    grade = item = old = 0
    worst = dict.fromkeys(FACTS, (0.0, ""))
    for s in both:
        j, r = index[s], want[s]
        if int(r["vol_grade"]) != result.vol_grade[j]:
            grade += 1
            lines.append(f"{s}: 등급 시험 {r['vol_grade']} / 새 코드 {result.vol_grade[j]}")
        for c in REASONS[market]:
            new = "" if c in result.unknown[j] else str(c in result.reasons[j])
            short = c == "HALF" and int(float(r["sessions_listed"])) < YEAR - 1
            if (r[c], new) == ("False", "") and (short or c == "DILUTION" and s in stale):
                old += 1
            elif r[c] != new:
                item += 1
                lines.append(f"{s}: {c} 시험 {r[c] or '모름'} / 새 코드 {new or '모름'}")
        for column, name in FACTS.items():
            if r.get(column):
                a, b = float(r[column]), float(result.facts[name][j])
                gap = 1.0 if np.isnan(b) else abs(a - b) / max(abs(a), 1e-12) if abs(a) > 1e-9 else abs(a - b)
                worst[column] = max(worst[column], (gap, s))
    print(f"{market} {EPOCH + timedelta(days=result.session)} · 시세 {len(panel.symbols)}종목 {len(panel.days)}거래일 · "
          f"대상 새 코드 {len(ours)} / 시험 {len(theirs)} · 등급 다름 {grade} · 항목 다름 {item}"
          + (f" ('아님' 이 '모름' 으로 바뀐 것 {old})" if old else ""))
    print("보류 사유", result.hold or "없음", "| 알릴 말", result.notes or "없음", "| 가격 확인으로 뺀 대상", sorted(aside) or "없음")
    print("값의 가장 큰 차이", {k: f"{g:.1e} {s}" for k, (g, s) in worst.items() if s})
    print("\n".join(lines[:60]) or "다른 종목 없음")
    return 1 if lines or result.hold or len(aside) > len(theirs) / 200 else 0


if __name__ == "__main__":
    sys.exit(main())
