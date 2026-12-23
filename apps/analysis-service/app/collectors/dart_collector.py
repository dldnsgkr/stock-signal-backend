"""
한국 재무를 전자공시(DART) '재무정보 일괄 다운로드' 에서 받아 kr_financials 에 넣는다. 열쇠가 필요 없다.

⚠️ 이름표(User-Agent)에 `Chrome/<숫자>` 가 없으면 파일 대신 975바이트짜리 오류 화면이 200 으로 온다(2026-12-23 확인).
⚠️ 느리다 — 5MB 파일 하나에 5분쯤 걸린다. 이용약관이 과도한 접속을 막고 있으니 동시에 받는 수를 늘리지 말 것.
"""
import asyncio
import logging
import tempfile
import time
import zipfile
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.collectors.dart_math import derive, pick_files, read_zip
from app.engine.checkup_store import save_kr_financials

logger = logging.getLogger(__name__)

BASE = "https://opendart.fss.or.kr"
USER_AGENT = f"Mozilla/5.0 (compatible; python-httpx/{httpx.__version__}) Chrome/143.0"
AT_ONCE = 3
TRIES = 3
RETRY_WAIT = 20            # 초. 시도할 때마다 이만큼씩 더 기다린다
MIN_COMPANIES = 2000       # 이보다 적으면 파일 형식이 바뀐 것으로 보고 저장하지 않는다(보통 2,700곳)


async def update_kr_financials(db: AsyncSession, files: list[Path] | None = None) -> dict:
    """files 를 주면 그 파일들을, 없으면 DART 에서 최근 두 분기와 필요한 연간을 받아 넣는다"""
    with tempfile.TemporaryDirectory() as folder:
        files = files or await download(Path(folder))
        fins = derive(item for path in files for item in read_zip(path))
    companies = len({f.code for f in fins})
    if companies < MIN_COMPANIES:
        raise RuntimeError(f"회사가 {companies}개뿐이라 저장하지 않음 — DART 파일 형식이 바뀌었는지 볼 것")
    return {"files": len(files), "companies": companies, "rows": await save_kr_financials(db, fins)}


async def download(folder: Path, transport: httpx.AsyncBaseTransport | None = None) -> list[Path]:
    async with httpx.AsyncClient(base_url=BASE, headers={"User-Agent": USER_AGENT}, timeout=120, transport=transport) as client:
        page = await client.get("/disclosureinfo/fnltt/dwld/list.do")
        page.raise_for_status()
        names = pick_files(page.text)
        if not names:
            raise RuntimeError("DART 목록에 파일이 없음 — 화면이 바뀌었는지 볼 것")
        turn = asyncio.Semaphore(AT_ONCE)
        return list(await asyncio.gather(*(_fetch(client, turn, name, folder / name) for name in names)))


async def _fetch(client: httpx.AsyncClient, turn: asyncio.Semaphore, name: str, path: Path) -> Path:
    async with turn:
        for n in range(1, TRIES + 1):
            started = time.monotonic()
            try:
                async with client.stream("GET", "/cmm/downloadFnlttZip.do", params={"fl_nm": name}) as r:
                    r.raise_for_status()
                    with path.open("wb") as f:
                        async for chunk in r.aiter_bytes():
                            f.write(chunk)
                with zipfile.ZipFile(path) as z:
                    broken = z.testzip()
                if broken is None:
                    logger.info(f"{name}: {path.stat().st_size:,}바이트, {time.monotonic() - started:.0f}초")
                    return path
                problem = "압축이 깨짐"
            except (httpx.HTTPError, zipfile.BadZipFile) as e:
                problem = f"{type(e).__name__} {e}"
            logger.warning(f"{name}: {n}번째 시도 실패 — {problem}")
            await asyncio.sleep(RETRY_WAIT * n)
    raise RuntimeError(f"{name} 을 {TRIES}번 받지 못함 — {problem}")
