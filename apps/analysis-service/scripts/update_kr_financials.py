"""
한국 재무(DART)를 kr_financials 에 넣는다. 매주 .github/workflows/kr-financials.yml 이 돌린다.

  python scripts/update_kr_financials.py                      # DART 에서 받아 넣기
  python scripts/update_kr_financials.py --files a.zip b.zip   # 받아 둔 파일 넣기(첫 적재)
"""
import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.collectors.dart_collector import update_kr_financials  # noqa: E402
from app.database import AsyncSessionLocal, engine  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", type=Path, nargs="+")
    files = ap.parse_args().files
    async with AsyncSessionLocal() as db:
        print(await update_kr_financials(db, files))
    await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
