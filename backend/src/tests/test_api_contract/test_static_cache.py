"""Static files: Cache-Control per kind, gzip, poster thumbnails, and an SSE
stream that gzip leaves alone."""
import asyncio
import gzip
import importlib
import io
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import module.conf  # noqa: F401  (load settings from the backend folder, not tmp)
from module.api import static
from module.utils import poster_thumbs

IMMUTABLE = "public, max-age=31536000, immutable"


def _image_bytes(size, mode="RGB", fmt="JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30)).save(
        buffer, format=fmt
    )
    return buffer.getvalue()


@pytest.fixture
def site(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "images").mkdir()
    (dist / "index.html").write_text("<html><body>" + "app " * 400 + "</body></html>")
    (dist / "sw.js").write_text("self.registration.unregister();")
    (dist / "favicon.svg").write_text("<svg/>")
    (dist / "assets" / "index-abc123.js").write_text("console.log('x');\n" * 200)
    (dist / "images" / "logo.svg").write_text("<svg/>")
    posters = tmp_path / "data" / "posters"
    posters.mkdir(parents=True)
    (posters / "big.jpg").write_bytes(_image_bytes((1200, 1700)))
    (posters / "small.png").write_bytes(_image_bytes((200, 100), "RGBA", "PNG"))
    (posters / "same.jpg").write_bytes(_image_bytes((900, 1200)))
    (posters / "same.png").write_bytes(_image_bytes((600, 300), "RGB", "PNG"))
    (posters / "broken.jpg").write_bytes(b"not an image at all")
    (tmp_path / "data" / "secret.jpg").write_bytes(_image_bytes((400, 400)))
    monkeypatch.chdir(tmp_path)
    poster_thumbs._unreadable.clear()
    return tmp_path


@pytest.fixture
def client(site):
    with patch("module.conf.VERSION", "9.9.9"):
        import main as main_module

        importlib.reload(main_module)
        app = main_module.create_app()
    yield TestClient(app)
    importlib.reload(main_module)


def _size(content: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(content)) as image:
        return image.size


class TestCacheControl:
    def test_hashed_assets_are_immutable_and_gzipped(self, client):
        response = client.get("/assets/index-abc123.js", headers={"Accept-Encoding": "gzip"})
        assert response.status_code == 200
        assert response.headers["cache-control"] == IMMUTABLE
        assert response.headers["content-encoding"] == "gzip"
        assert response.text == "console.log('x');\n" * 200

    def test_images_are_cached_a_day(self, client):
        response = client.get("/images/logo.svg")
        assert response.headers["cache-control"] == "public, max-age=86400"

    def test_posters_are_immutable(self, client, site):
        response = client.get("/posters/big.jpg")
        assert response.status_code == 200
        assert response.headers["cache-control"] == IMMUTABLE
        assert response.content == (site / "data/posters/big.jpg").read_bytes()
        assert "cache-control" not in client.get("/posters/missing.jpg").headers

    @pytest.mark.parametrize("path", ["/", "/index.html", "/sw.js", "/bangumi/3", "/config"])
    def test_entry_page_and_service_worker_revalidate(self, client, path):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"

    def test_other_top_level_files_keep_default_caching(self, client):
        response = client.get("/favicon.svg")
        assert response.status_code == 200
        assert "cache-control" not in response.headers

    def test_spa_fallback_reads_dist_once(self, site):
        with patch("module.conf.VERSION", "9.9.9"):
            import main as main_module

            importlib.reload(main_module)
            with patch.object(static.os, "scandir", wraps=static.os.scandir) as scandir:
                client = TestClient(main_module.create_app())
                for path in ("/", "/a", "/sw.js", "/b/c"):
                    assert client.get(path).status_code == 200
        importlib.reload(main_module)
        assert scandir.call_count == 1

    def test_directory_name_falls_back_to_index(self, client):
        response = client.get("/assets")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"


class TestGzip:
    def test_large_json_is_gzipped(self, client):
        response = client.get("/openapi.json", headers={"Accept-Encoding": "gzip"})
        assert response.headers["content-encoding"] == "gzip"
        assert response.json()["info"]["title"] == "Auto Bangumi"

    def test_small_body_is_not_gzipped(self, client):
        response = client.get("/sw.js", headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in response.headers

    def test_no_gzip_without_accept_encoding(self, client):
        response = client.get("/openapi.json", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in response.headers

    async def test_sse_stream_is_neither_gzipped_nor_buffered(self, site):
        """Drive the app at the ASGI level: the first event must reach the
        client while the stream still waits for its second one."""
        import main as main_module
        from module.api.middleware.auth import get_current_user

        release = asyncio.Event()
        finished = asyncio.Event()
        first_sent_while_open: list[bool] = []
        messages: list[dict] = []

        async def fake_search(keywords, provider):
            yield '{"n": 1, "pad": "' + "x" * 4000 + '"}'
            await asyncio.wait_for(release.wait(), 5)
            yield '{"n": 2}'
            finished.set()

        app = main_module.create_app()
        app.dependency_overrides[get_current_user] = lambda: "admin"
        done = asyncio.Event()
        requested = False

        async def receive():
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and b'"n": 1' in message.get("body", b""):
                first_sent_while_open.append(not finished.is_set())
                release.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": "/api/v1/search/bangumi",
            "raw_path": b"/api/v1/search/bangumi", "query_string": b"keywords=abc",
            "root_path": "", "client": ("127.0.0.1", 1), "server": ("test", 80),
            "headers": [(b"host", b"test"), (b"accept-encoding", b"gzip")],
        }
        with patch("module.api.v1.search.search", fake_search):
            try:
                await asyncio.wait_for(app(scope, receive, send), 10)
            finally:
                done.set()

        start = next(m for m in messages if m["type"] == "http.response.start")
        headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
        assert headers["content-type"].startswith("text/event-stream")
        assert "content-encoding" not in headers
        assert first_sent_while_open == [True]
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        assert b'data: {"n": 1' in body and b'data: {"n": 2}' in body
        with pytest.raises(OSError):
            gzip.decompress(body)


class TestPosterThumbnail:
    def test_first_request_makes_a_300px_webp(self, client, site):
        response = client.get("/posters/thumb/big.jpg")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/webp"
        assert response.headers["cache-control"] == IMMUTABLE
        assert _size(response.content) == (300, 425)
        thumb = site / "data/posters/thumbs/big.jpg.webp"
        assert thumb.read_bytes() == response.content
        assert [p.name for p in thumb.parent.iterdir()] == ["big.jpg.webp"]

    def test_existing_thumbnail_is_served_as_is(self, client, site):
        thumbs = site / "data/posters/thumbs"
        thumbs.mkdir()
        (thumbs / "big.jpg.webp").write_bytes(b"prebuilt")
        with patch.object(poster_thumbs, "make_thumbnail") as make:
            response = client.get("/posters/thumb/big.jpg")
        make.assert_not_called()
        assert response.content == b"prebuilt"
        assert response.headers["content-type"] == "image/webp"
        assert response.headers["cache-control"] == IMMUTABLE

    def test_small_poster_is_not_enlarged_and_keeps_alpha(self, client):
        response = client.get("/posters/thumb/small.png")
        with Image.open(io.BytesIO(response.content)) as image:
            assert image.size == (200, 100)
            assert image.mode == "RGBA"

    def test_same_stem_other_extension_gets_its_own_thumbnail(self, client, site):
        jpg = client.get("/posters/thumb/same.jpg")
        png = client.get("/posters/thumb/same.png")
        assert (_size(jpg.content), _size(png.content)) == ((300, 400), (300, 150))
        names = sorted(p.name for p in (site / "data/posters/thumbs").iterdir())
        assert names == ["same.jpg.webp", "same.png.webp"]

    def test_unreadable_poster_falls_back_to_the_original(self, client, site):
        for _ in range(2):
            response = client.get("/posters/thumb/broken.jpg")
            assert response.status_code == 200
            assert response.content == b"not an image at all"
            assert response.headers["content-type"] == "image/jpeg"
            assert response.headers["cache-control"] == IMMUTABLE
        thumbs = site / "data/posters/thumbs"
        assert not thumbs.exists() or list(thumbs.iterdir()) == []

    def test_unreadable_poster_is_decoded_once_until_replaced(self, client, site):
        with patch.object(
            poster_thumbs, "make_thumbnail", wraps=poster_thumbs.make_thumbnail
        ) as make:
            client.get("/posters/thumb/broken.jpg")
            client.get("/posters/thumb/broken.jpg")
            assert make.call_count == 1
            poster = site / "data/posters/broken.jpg"
            poster.write_bytes(_image_bytes((640, 480)))
            import os

            os.utime(poster, (1, 1))
            response = client.get("/posters/thumb/broken.jpg")
        assert make.call_count == 2
        assert response.headers["content-type"] == "image/webp"

    @pytest.mark.parametrize("link", ["../secret.jpg", "{site}/data/secret.jpg"])
    def test_a_poster_symlink_leading_outside_is_404(self, client, site, link):
        (site / "data/posters/evil.jpg").symlink_to(link.format(site=site))
        response = client.get("/posters/thumb/evil.jpg")
        assert response.status_code == 404
        assert not (site / "data/posters/thumbs/evil.jpg.webp").exists()

    def test_a_thumbs_folder_symlink_leading_outside_is_404(self, client, site):
        outside = site / "elsewhere"
        outside.mkdir()
        (site / "data/posters/thumbs").symlink_to(outside)
        response = client.get("/posters/thumb/big.jpg")
        assert response.status_code == 404
        assert list(outside.iterdir()) == []

    def test_a_thumbnail_symlink_leading_outside_is_404(self, client, site):
        thumbs = site / "data/posters/thumbs"
        thumbs.mkdir()
        (thumbs / "big.jpg.webp").symlink_to(site / "data/secret.jpg")
        assert client.get("/posters/thumb/big.jpg").status_code == 404

    def test_a_symlink_inside_the_posters_folder_is_served(self, client, site):
        (site / "data/posters/alias.jpg").symlink_to("big.jpg")
        response = client.get("/posters/thumb/alias.jpg")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/webp"

    def test_a_failed_write_is_retried_and_its_fallback_is_not_cached(self, client, site):
        blocker = site / "data/posters/thumbs"
        blocker.write_bytes(b"a file where the thumbs folder goes")
        failed = client.get("/posters/thumb/big.jpg")
        assert failed.status_code == 200
        assert failed.headers["content-type"] == "image/jpeg"
        assert failed.headers["cache-control"] == "no-cache"

        blocker.unlink()
        recovered = client.get("/posters/thumb/big.jpg")
        assert recovered.headers["content-type"] == "image/webp"
        assert recovered.headers["cache-control"] == IMMUTABLE
        assert _size(recovered.content) == (300, 425)

    @pytest.mark.parametrize("mask, mode", [(0o077, 0o600), (0o022, 0o644), (0o027, 0o640)])
    def test_the_thumbnail_honours_the_umask(self, client, site, mask, mode):
        import os

        poster_thumbs._umask.cache_clear()
        previous = os.umask(mask)
        try:
            assert client.get("/posters/thumb/big.jpg").status_code == 200
        finally:
            os.umask(previous)
            poster_thumbs._umask.cache_clear()
        thumb = site / "data/posters/thumbs/big.jpg.webp"
        assert thumb.stat().st_mode & 0o777 == mode

    def test_save_image_never_writes_through_an_outside_thumbs_link(self, site):
        outside = site / "elsewhere"
        outside.mkdir()
        (site / "data/posters/thumbs").symlink_to(outside)
        assert poster_thumbs.make_thumbnail_of("big.jpg") is False
        assert list(outside.iterdir()) == []

    def test_missing_poster_is_404(self, client):
        assert client.get("/posters/thumb/nope.jpg").status_code == 404

    @pytest.mark.parametrize(
        "path",
        [
            "/posters/thumb/..%2Fsecret.jpg",
            "/posters/thumb/..%2F..%2Fdata%2Fsecret.jpg",
            "/posters/thumb/%2E%2E",
            "/posters/thumb/a..b.jpg",
            "/posters/thumb/..%5Csecret.jpg",
            "/posters/thumb/big.jpg%00.png",
        ],
    )
    def test_traversal_is_404(self, client, path):
        response = client.get(path)
        assert response.status_code == 404
        assert response.headers.get("content-type") != "image/webp"

    @pytest.mark.parametrize(
        "name, ok",
        [
            ("abc12345.jpg", True), ("a b.png", True), ("", False), (".", False),
            ("..", False), ("../x.jpg", False), ("a/b.jpg", False), ("a\\b.jpg", False),
            ("x\0.jpg", False), ("a..jpg", False),
        ],
    )
    def test_is_poster_name(self, name, ok):
        assert poster_thumbs.is_poster_name(name) is ok

    async def test_concurrent_requests_encode_once(self, site):
        with patch.object(
            poster_thumbs, "make_thumbnail", wraps=poster_thumbs.make_thumbnail
        ) as make:
            results = await asyncio.gather(
                *(poster_thumbs.thumbnail_for("big.jpg") for _ in range(8))
            )
        assert make.call_count == 1
        assert len(set(results)) == 1
        assert _size(results[0].read_bytes()) == (300, 425)
        assert [p.name for p in results[0].parent.iterdir()] == ["big.jpg.webp"]


class TestSaveImageMakesThumbnail:
    def test_new_poster_gets_its_thumbnail(self, site):
        from module.utils import save_image

        link = save_image(_image_bytes((1000, 1500)), "jpg")
        name = link.removeprefix("posters/")
        assert _size((site / "data/posters/thumbs" / f"{name}.webp").read_bytes()) == (300, 450)

    def test_thumbnail_failure_keeps_the_poster(self, site):
        from module.utils import save_image

        link = save_image(b"garbage", "jpg")
        assert (site / "data" / link).read_bytes() == b"garbage"
