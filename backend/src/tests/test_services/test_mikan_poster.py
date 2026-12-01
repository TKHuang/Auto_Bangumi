"""The Mikan poster proxy only ever fetches a poster path on the Mikan site
and only ever writes inside its cache directory."""
import pytest

from module.services.mikan_errors import ServiceError
from module.services.mikan_poster import cache_file_for, poster_file, safe_poster_path
from tests.fake_mikan import PNG, FakeMikan

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("path", [
    "/images/Bangumi/202607/936c616f.jpg",
    "/images/Bangumi/202610/8e2c071c.webp",
    "/images/Bangumi/a.png",
])
async def test_accepts_poster_paths(path):
    assert safe_poster_path(path) == path


@pytest.mark.parametrize("path", [
    None, "",
    "https://evil.example/images/Bangumi/a.jpg",
    "//evil.example/images/Bangumi/a.jpg",
    "/images/Bangumi/../../Account/Manage.jpg",
    "/images/Bangumi/%2e%2e/a.jpg",
    "/images/Bangumi/a.jpg?x=1",
    "/images/Bangumi/a.jpg#frag",
    "/images/Bangumi\\..\\a.jpg",
    "/images/Bangumi/a.jpg\x00.png",
    "/images/Other/a.jpg",
    "/Home/Bangumi/4031",
    "/images/Bangumi/a.svg",
    "/images/Bangumi/a b.jpg",
    "/images/Bangumi/@evil.example/a.jpg",
    "/images/Bangumi/" + "a" * 300 + ".jpg",
    "images/Bangumi/a.jpg",
])
async def test_refuses_everything_else(path, tmp_path):
    assert safe_poster_path(path) is None
    site = FakeMikan()
    with pytest.raises(ServiceError) as err:
        await poster_file(site.client(tmp_path / "s.enc"), path, tmp_path / "cache")
    assert err.value.status_code == 400
    assert err.value.error_code == "invalid_poster_path"
    assert site.calls == []


async def test_fetches_once_then_serves_the_cache(tmp_path):
    site = FakeMikan()
    account = site.client(tmp_path / "s.enc")
    cache = tmp_path / "cache"

    first, media = await poster_file(account, "/images/Bangumi/202607/936c616f.jpg", cache)
    second, _ = await poster_file(account, "/images/Bangumi/202607/936c616f.jpg", cache)

    assert first == second == (cache / "202607" / "936c616f.jpg").resolve()
    assert first.read_bytes() == PNG
    assert media == "image/jpeg"
    assert [c for c in site.calls if c[1].startswith("/images/")] == [
        ("GET", "/images/Bangumi/202607/936c616f.jpg")
    ]


async def test_non_image_answer_is_not_cached(tmp_path):
    site = FakeMikan()
    site.page_overrides["/images/Bangumi/x.jpg"] = "<html>login</html>"
    with pytest.raises(ServiceError) as err:
        await poster_file(site.client(tmp_path / "s.enc"), "/images/Bangumi/x.jpg", tmp_path / "c")
    assert err.value.status_code == 502
    assert not (tmp_path / "c" / "x.jpg").exists()


async def test_unreachable_mikan_is_502(tmp_path):
    site = FakeMikan()
    site.fail = "timeout"
    with pytest.raises(ServiceError) as err:
        await poster_file(site.client(tmp_path / "s.enc"), "/images/Bangumi/x.jpg", tmp_path / "c")
    assert (err.value.status_code, err.value.error_code) == (502, "mikan_unreachable")


async def test_cache_file_stays_inside_the_cache(tmp_path):
    assert cache_file_for("/images/Bangumi/a/b.jpg", tmp_path).is_relative_to(tmp_path.resolve())
    link = tmp_path / "evil"
    link.symlink_to(tmp_path.parent)
    assert cache_file_for("/images/Bangumi/evil/b.jpg", tmp_path) is None
