"""RSS bytes in legacy encodings, served as application/rss+xml with no HTTP
charset, read through the real httpx response (Wave 3B review P1 #3)."""

import codecs

import httpx
import pytest

from module.network.request_contents import RequestContent
from module.network.xml_text import decode_xml

TITLE = "[字幕組] 葬送的芙莉蓮 第二季 - 06 [1080p][繁體中文]"
CHANNEL = "Mikan Project - 我獨自升級"


def feed(declared: str) -> str:
    return (
        f'<?xml version="1.0" encoding="{declared}"?>\n'
        f"<rss version=\"2.0\"><channel><title>{CHANNEL}</title>"
        f"<item><title>{TITLE}</title><link>https://example.test/e/1</link>"
        '<enclosure url="https://example.test/d/0123456789abcdef0123456789abcdef01234567.torrent"'
        ' type="application/x-bittorrent"/></item></channel></rss>'
    )


CASES = {
    "big5": feed("big5").encode("big5"),
    "gb18030": feed("gb18030").encode("gb18030"),
    "utf-16-le-bom": codecs.BOM_UTF16_LE + feed("utf-16").encode("utf-16-le"),
    "utf-16-be-bom": codecs.BOM_UTF16_BE + feed("utf-16").encode("utf-16-be"),
    "utf-8": feed("utf-8").encode("utf-8"),
    "utf-8-bom": codecs.BOM_UTF8 + feed("utf-8").encode("utf-8"),
}


def client_serving(body: bytes, content_type: str = "application/rss+xml") -> RequestContent:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    rc = RequestContent()
    rc.session = httpx.Client(transport=httpx.MockTransport(handler))
    return rc


@pytest.mark.parametrize("case", list(CASES))
def test_rss_titles_survive_every_encoding_without_an_http_charset(case):
    rc = client_serving(CASES[case])
    try:
        root = rc.get_xml("https://example.test/RSS/Bangumi")
        torrents = rc.get_torrents("https://example.test/RSS/Bangumi", _filter="")
        title = rc.get_rss_title("https://example.test/RSS/Bangumi")
    finally:
        rc.session.close()
    assert root is not None
    assert root.find("./channel/item/title").text == TITLE
    assert [t.name for t in torrents] == [TITLE]
    assert title == "我獨自升級"


def test_the_http_charset_wins_over_the_declaration():
    body = feed("utf-8").encode("big5")
    assert TITLE in decode_xml(body, "application/rss+xml; charset=Big5")


def test_a_bom_wins_over_the_http_charset():
    body = codecs.BOM_UTF8 + feed("utf-8").encode("utf-8")
    assert TITLE in decode_xml(body, "application/rss+xml; charset=big5")


def test_a_utf16_feed_without_a_bom_is_read_from_its_declaration():
    assert TITLE in decode_xml(feed("utf-16le").encode("utf-16-le"), "application/xml")


def test_an_unknown_or_wrong_charset_falls_back_to_utf8():
    body = feed("utf-8").encode("utf-8")
    assert TITLE in decode_xml(body, "text/xml; charset=x-no-such-charset")
    assert TITLE in decode_xml(feed("big5").encode("utf-8"), None)
