"""DART 파일 내려받기. 가짜 서버로 돌린다(실제 DART 에 요청하지 않는다)"""
import asyncio
import io
import zipfile

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("sqlalchemy")

from app.collectors import dart_collector

NAMES = [f"{q}_{kind}_20261216.zip" for q in ("2025_3Q", "2025_4Q", "2026_1Q", "2026_2Q", "2026_3Q") for kind in ("BS", "PL")]
WANTED = sorted(n for n in NAMES if n[:7] in ("2025_4Q", "2026_2Q", "2026_3Q"))


def a_zip():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("a.txt", ("\t" * 12 + "당기").encode("cp949"))        # 머리줄만 있고 회사는 없다
    return data.getvalue()


def server(broken=lambda name, nth: False, listing="".join(f"<a>{n}</a>" for n in NAMES)):
    """broken(파일, 몇 번째 요청) 이 참이면 DART 처럼 오류 화면을 200 으로 준다"""
    asked = {}

    def answer(request):
        if request.url.path.endswith("/list.do"):
            return httpx.Response(200, text=listing)
        name = request.url.params["fl_nm"]
        asked[name] = asked.get(name, 0) + 1
        return httpx.Response(200, content=b"<html>error</html>" if broken(name, asked[name]) else a_zip())
    return httpx.MockTransport(answer), asked


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(dart_collector, "RETRY_WAIT", 0)


def test_downloads_only_what_is_needed_and_retries_error_pages(tmp_path):
    transport, asked = server(broken=lambda name, nth: name == WANTED[0] and nth < 3)
    files = asyncio.run(dart_collector.download(tmp_path, transport))
    assert sorted(f.name for f in files) == WANTED and all(zipfile.is_zipfile(f) for f in files)
    assert asked == {name: 3 if name == WANTED[0] else 1 for name in WANTED}


def test_gives_up_after_three_tries(tmp_path):
    transport, asked = server(broken=lambda name, nth: name == WANTED[0])
    with pytest.raises(RuntimeError, match=WANTED[0]):
        asyncio.run(dart_collector.download(tmp_path, transport))
    assert asked[WANTED[0]] == 3


def test_changed_list_page_is_an_error(tmp_path):
    with pytest.raises(RuntimeError, match="목록"):
        asyncio.run(dart_collector.download(tmp_path, server(listing="<html>점검 중</html>")[0]))


def test_too_few_companies_are_not_saved(tmp_path):
    path = tmp_path / NAMES[0]
    path.write_bytes(a_zip())
    with pytest.raises(RuntimeError, match="0개"):
        asyncio.run(dart_collector.update_kr_financials(None, [path]))      # DB 를 건드리기 전에 멈춘다
