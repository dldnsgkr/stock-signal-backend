"""
이번 실행에서 받은 원자료(600일치 가격, 거래소 목록)를 실행 중인 컴퓨터의 임시 파일로 남긴다.

점검을 DB 의 price_daily 로 계산하지 않는 까닭: 그 표는 행마다 조정 시점이 달라 가짜 급등락이 섞여 있고
120일치뿐이다. 받는 일과 계산이 같은 실행 안에 있으므로 표를 따로 두지 않는다.
"""
import json
import os
import tempfile
from pathlib import Path

import numpy as np

from app.engine.checkup import Listed, Raw


def _folder(market: str) -> Path:
    return Path(os.getenv("CHECKUP_CACHE_DIR") or Path(tempfile.gettempdir()) / "checkup-cache") / market


def reset(market: str) -> None:
    """종목 목록을 받을 때(실행의 첫 순서) 부른다 — 지난 실행의 값이 섞이지 않게"""
    for pattern in ("prices-*.npz", ".prices-*.npz", "listing.json"):
        for path in _folder(market).glob(pattern):
            path.unlink()


def save_prices(market: str, offset: int, raws: list[Raw], kinds: dict[str, str | None]) -> None:
    """수집 배치 하나. 같은 offset 을 다시 저장하면(재시도) 덮어쓴다"""
    def joined(name: str, kind) -> np.ndarray:
        return np.concatenate([getattr(r, name) for r in raws]).astype(kind) if raws else np.empty(0, kind)

    splits = [(i, d, x) for i, r in enumerate(raws) for d, x in r.splits]
    folder = _folder(market)
    folder.mkdir(parents=True, exist_ok=True)
    half_written = folder / f".prices-{offset:06d}.npz"
    np.savez(
        half_written,
        symbols=np.array([r.symbol for r in raws], str),
        kinds=np.array([kinds.get(r.symbol) or "" for r in raws], str),
        sizes=np.array([len(r.days) for r in raws], np.int64),
        last_trade=np.array([-1 if r.last_trade is None else r.last_trade for r in raws], np.int64),
        days=joined("days", np.int64), close=joined("close", float), adj=joined("adj", float), volume=joined("volume", float),
        split_of=np.array([s[0] for s in splits], np.int64),
        split_day=np.array([s[1] for s in splits], np.int64),
        split_ratio=np.array([s[2] for s in splits], float),
    )
    os.replace(half_written, folder / f"prices-{offset:06d}.npz")


def load_prices(market: str) -> tuple[list[Raw], dict[str, str | None]]:
    raws: dict[str, Raw] = {}
    kinds: dict[str, str | None] = {}
    for path in sorted(_folder(market).glob("prices-*.npz")):
        with np.load(path, allow_pickle=False) as z:
            a = {name: z[name] for name in z.files}
        ends = np.cumsum(a["sizes"])
        for i, symbol in enumerate(a["symbols"].tolist()):
            part = slice(ends[i] - a["sizes"][i], ends[i])
            mine = a["split_of"] == i
            splits = tuple(zip(a["split_day"][mine].tolist(), a["split_ratio"][mine].tolist()))
            last_trade = a["last_trade"][i].item()
            raws[symbol] = Raw(symbol, a["days"][part], a["close"][part], a["adj"][part], a["volume"][part], splits,
                               last_trade if last_trade >= 0 else None)
            kinds[symbol] = a["kinds"][i].item() or None
    return list(raws.values()), kinds


def save_listing(market: str, listing: dict[str, Listed]) -> None:
    folder = _folder(market)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "listing.json").write_text(json.dumps(listing))


def load_listing(market: str) -> dict[str, Listed] | None:
    path = _folder(market) / "listing.json"
    if not path.exists():
        return None
    return {symbol: Listed(*row) for symbol, row in json.loads(path.read_text()).items()}
