import asyncio
import sys
from threading import Barrier

from src.youtube import server
from src.youtube.helpers import safe_remove


async def test_overlapping_youtube_calls_leave_stdout_usable(monkeypatch):
    stdout = sys.stdout
    both_workers = Barrier(2, timeout=5)

    class Downloader:
        def __init__(self, options):
            assert options["quiet"] and options["noprogress"]
            assert options["logger"] is server.logger

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, url, *, download):
            assert not download
            both_workers.wait()
            assert sys.stdout is stdout and not stdout.closed
            return {"title": url}

    monkeypatch.setattr(server.yt_dlp, "YoutubeDL", Downloader)
    urls = ("https://example.test/one", "https://example.test/two")
    results = await asyncio.gather(*(server.get_info.fn(url) for url in urls))
    assert [result["metadata"]["title"] for result in results] == list(urls)
    assert sys.stdout is stdout and not stdout.closed


def test_cover_cleanup_removes_the_sidecar(tmp_path):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"image")
    assert safe_remove(str(cover))
    assert not cover.exists()
