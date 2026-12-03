"""fetch_manifest: a network read out of the queue that believes the bytes
only when their info-hash is the tracked one, and never reaches the network
in tests (an injected fetcher, or AB_MANIFEST_FIXTURE_DIR)."""

import asyncio

import httpx
import pytest

from module.concurrency.mutation import mutation
from module.domain.ledger_states import FileKind, ManifestSource
from module.repositories.ledger import LedgerRepository
from module.services import torrent_manifest as service
from module.services.torrent_manifest import (
    MAX_TORRENT_BYTES,
    TorrentRefused,
    TorrentTooLarge,
    fetch_manifest,
    fixture_fetcher,
    http_fetcher,
    save_fetched,
)
from tests.inbox_helpers import ledger_session, torrent_bytes

URL = "https://mikan.invalid/Download/x.torrent"


def fetcher_of(data=None, error=None, delay=0.0):
    calls = []

    async def fetch(url, info_hash):
        calls.append((url, info_hash))
        if delay:
            await asyncio.sleep(delay)
        if error:
            raise error
        return data

    fetch.calls = calls
    return fetch


async def test_the_torrent_of_the_tracked_hash_is_read():
    data, info_hash = torrent_bytes("[A] Show", {"Show - 11.mkv": 500, "Show - 11.ass": 5})
    manifest = await fetch_manifest(URL, info_hash.upper(), fetcher=fetcher_of(data))
    assert manifest.info_hash == info_hash
    assert [(f.rel_path, f.kind) for f in manifest.files] == [
        ("[A] Show/Show - 11.mkv", FileKind.VIDEO), ("[A] Show/Show - 11.ass", FileKind.SUBTITLE)]


async def test_another_torrents_bytes_are_refused():
    data, _ = torrent_bytes("[A] Show - 11.mkv", length=5)
    _, other = torrent_bytes("[A] Show - 12.mkv", length=5)
    assert await fetch_manifest(URL, other, fetcher=fetcher_of(data)) is None


@pytest.mark.parametrize("data", [b"", b"not bencode", b"d4:infoi1ee", b"x" * 10], ids=str)
async def test_malformed_bytes_give_none(data):
    _, info_hash = torrent_bytes("a.mkv", length=5)
    assert await fetch_manifest(URL, info_hash, fetcher=fetcher_of(data)) is None


@pytest.mark.parametrize("error", [OSError("down"), RuntimeError("500"), KeyError("x")], ids=str)
async def test_a_fetch_error_gives_none(error):
    _, info_hash = torrent_bytes("a.mkv", length=5)
    assert await fetch_manifest(URL, info_hash, fetcher=fetcher_of(error=error)) is None


async def test_a_slow_fetch_times_out():
    data, info_hash = torrent_bytes("a.mkv", length=5)
    assert await fetch_manifest(URL, info_hash, fetcher=fetcher_of(data, delay=1), timeout=0.01) is None


async def test_too_many_bytes_give_none():
    _, info_hash = torrent_bytes("a.mkv", length=5)
    assert await fetch_manifest(URL, info_hash, fetcher=fetcher_of(b"x" * (MAX_TORRENT_BYTES + 1))) is None


@pytest.mark.parametrize("url", ["magnet:?xt=urn:btih:abc", "", "ftp://x/y.torrent"])
async def test_a_url_with_no_torrent_is_never_fetched(url):
    _, info_hash = torrent_bytes("a.mkv", length=5)
    fetch = fetcher_of(b"")
    assert await fetch_manifest(url, info_hash, fetcher=fetch) is None
    assert fetch.calls == []


async def test_a_bad_hash_is_never_fetched():
    fetch = fetcher_of(b"")
    assert await fetch_manifest(URL, "nothex", fetcher=fetch) is None
    assert fetch.calls == []


async def test_never_inside_the_change_queue():
    _, info_hash = torrent_bytes("a.mkv", length=5)
    async with mutation():
        with pytest.raises(RuntimeError, match="never inside mutation"):
            await fetch_manifest(URL, info_hash, fetcher=fetcher_of(b""))


async def test_the_fixture_fetcher_and_the_fixture_dir_never_use_the_network(tmp_path, monkeypatch):
    data, info_hash = torrent_bytes("a.mkv", length=5)
    (tmp_path / f"{info_hash}.torrent").write_bytes(data)
    assert (await fetch_manifest(URL, info_hash, fetcher=fixture_fetcher(tmp_path))).info_hash == info_hash

    def no_network(*_args, **_kwargs):
        raise AssertionError("the network was used")

    monkeypatch.setattr(service.httpx, "AsyncClient", no_network)
    monkeypatch.setenv(service.FIXTURE_DIR_ENV, str(tmp_path))
    assert await http_fetcher(URL, info_hash.upper()) == data
    assert (await fetch_manifest(URL, info_hash)).info_hash == info_hash
    _, missing = torrent_bytes("b.mkv", length=5)
    assert await fetch_manifest(URL, missing) is None


async def test_saving_one_manifest_twice_keeps_the_first(tmp_path):
    data, info_hash = torrent_bytes("[A] Show", {"Show - 11.mkv": 500})
    manifest = await fetch_manifest(URL, info_hash, fetcher=fetcher_of(data))
    async with ledger_session(tmp_path / "m.db") as session:
        repo = LedgerRepository(session)
        assert await save_fetched(repo, manifest)
        await session.commit()
        assert not await save_fetched(repo, manifest)
        await session.commit()
        source, saved = await repo.manifest(info_hash)
        assert source is ManifestSource.TORRENT_FILE and saved == manifest


async def test_an_integer_too_long_to_read_gives_none():
    """Sol U3 review P2: Python's integer digit limit raised ValueError out of fetch_manifest."""
    _, info_hash = torrent_bytes("a.mkv", length=5)
    data = b"d4:infoi" + b"1" * 4500 + b"ee"
    assert await fetch_manifest(URL, info_hash, fetcher=fetcher_of(data)) is None


async def test_a_fixture_reached_through_a_symlink_is_never_read(tmp_path):
    data, info_hash = torrent_bytes("a.mkv", length=5)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.torrent").write_bytes(data)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / f"{info_hash}.torrent").symlink_to(outside / "secret.torrent")
    with pytest.raises(TorrentRefused):
        await fixture_fetcher(fixtures)(URL, info_hash)
    assert await fetch_manifest(URL, info_hash, fetcher=fixture_fetcher(fixtures)) is None


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.sent = chunks, 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.sent += 1
            yield chunk


def offline_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("proxy", None)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.delenv(service.FIXTURE_DIR_ENV, raising=False)
    monkeypatch.setattr(service.httpx, "AsyncClient", client)


async def test_the_size_limit_is_checked_before_a_chunk_is_kept(monkeypatch):
    """Sol U3 review P2: the size was checked only after the chunk was kept."""
    kept = []

    class Kept(bytearray):
        def extend(self, chunk):
            super().extend(chunk)
            kept.append(len(self))

    monkeypatch.setattr(service, "bytearray", Kept, raising=False)
    stream = _Chunks([b"x" * (MAX_TORRENT_BYTES - 10), b"y" * 20, b"z" * MAX_TORRENT_BYTES])
    offline_http(monkeypatch, lambda request: httpx.Response(200, stream=stream))
    with pytest.raises(TorrentTooLarge):
        await http_fetcher(URL, "a" * 40)
    assert stream.sent == 2 and kept == [MAX_TORRENT_BYTES - 10]


async def test_a_redirect_is_followed_to_http_only(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.path.endswith("x.torrent"):
            return httpx.Response(302, headers={"Location": "https://mirror.invalid/y.torrent"})
        if request.url.path.endswith(("y.torrent", "z.torrent")):
            return httpx.Response(200, content=b"d4:infode")
        return httpx.Response(302, headers={"Location": "ftp://mirror.invalid/z.torrent"})

    offline_http(monkeypatch, handler)
    assert await http_fetcher(URL, "a" * 40) == b"d4:infode"
    assert seen == [URL, "https://mirror.invalid/y.torrent"]
    with pytest.raises(TorrentRefused):
        await http_fetcher("https://mikan.invalid/Download/w.torrent", "a" * 40)
    _, info_hash = torrent_bytes("a.mkv", length=5)
    assert await fetch_manifest("https://mikan.invalid/Download/w.torrent", info_hash) is None


@pytest.mark.parametrize("coding", ["gzip", "deflate", "identity, gzip"])
async def test_a_compressed_answer_is_refused_before_it_is_decoded(monkeypatch, coding):
    """Sol U3 round-2 P2: ``aiter_bytes`` decoded a chunk before its size was
    checked, so a small gzip could grow far past the limit in memory."""
    import gzip

    bomb = gzip.compress(b"\0" * (MAX_TORRENT_BYTES + 1))
    stream = _Chunks([bomb])
    offline_http(monkeypatch, lambda request: httpx.Response(200, stream=stream,
                                                             headers={"Content-Encoding": coding}))
    with pytest.raises(TorrentRefused):
        await http_fetcher(URL, "a" * 40)
    assert stream.sent == 0


async def test_an_identity_answer_is_read_as_sent(monkeypatch):
    offline_http(monkeypatch, lambda request: httpx.Response(200, stream=_Chunks([b"d4:", b"infode"]),
                                                             headers={"Content-Encoding": "identity"}))
    assert await http_fetcher(URL, "a" * 40) == b"d4:infode"


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
async def test_a_redirects_body_is_never_read(monkeypatch, coding):
    """Verify R3 #3: HTTPX read the first chunk of each compressed 3xx body
    while it followed the redirect, before ``http_fetcher`` saw an answer."""
    import gzip
    import zlib

    packed = gzip.compress(b"\0" * 1024) if coding == "gzip" else zlib.compress(b"\0" * 1024)
    hops = []

    def handler(request):
        if request.url.path.endswith("y.torrent"):
            return httpx.Response(200, content=b"d4:infode")
        stream = _Chunks([packed])
        hops.append(stream)
        return httpx.Response(302, stream=stream, headers={"Location": "/y.torrent", "Content-Encoding": coding})

    offline_http(monkeypatch, handler)
    assert await http_fetcher(URL, "a" * 40) == b"d4:infode"
    assert [hop.sent for hop in hops] == [0]


async def test_too_many_redirects_are_refused(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(302, stream=_Chunks([b"x"]), headers={"Location": f"/hop{len(seen)}.torrent"})

    offline_http(monkeypatch, handler)
    with pytest.raises(TorrentRefused):
        await http_fetcher(URL, "a" * 40)
    assert len(seen) == service.MAX_REDIRECTS + 1


async def test_a_redirect_with_no_location_is_refused(monkeypatch):
    offline_http(monkeypatch, lambda request: httpx.Response(302, stream=_Chunks([b"x"])))
    with pytest.raises((TorrentRefused, httpx.HTTPStatusError)):
        await http_fetcher(URL, "a" * 40)
