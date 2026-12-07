"""RSSAnalyser.analyse_torrents: title_raw matching on a real feed; and
link_to_data on a feed of batches only."""

import xml.etree.ElementTree as ET
from unittest.mock import patch

from module.conf import settings
from module.domain.filters import excludes_by_filter
from module.models import BangumiCandidate, RSSItem
from module.network.request_contents import RequestContent
from module.rss.analyser import RSSAnalyser

FEED = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Mikan Project - Test</title>
<item><title>[SubGroup] Test Anime - 01 [1080p]</title>
<link>https://mikanani.me/Home/Episode/a1</link>
<enclosure url="https://mikanani.me/Download/20240101/deadbeefdeadbeefdeadbeefdeadbeefdeadbeef.torrent"/></item>
<item><title>[SubGroup] Other Show - 01 [1080p]</title>
<link>https://mikanani.me/Home/Episode/a2</link>
<enclosure url="https://mikanani.me/Download/20240102/cafebabecafebabecafebabecafebabecafebabe.torrent"/></item>
<item><title>no episode here</title>
<link>https://mikanani.me/Home/Episode/a3</link>
<enclosure url="https://mikanani.me/Download/20240103/1111111111111111111111111111111111111111.torrent"/></item>
</channel></rss>"""


def _analyse(title_raw):
    rss = RSSItem(url="http://example.com/rss", parser="mikan")
    with (
        patch.object(RequestContent, "get_xml", return_value=ET.fromstring(FEED)),
        patch("module.network.request_contents.settings") as mock_settings,
    ):
        mock_settings.rss_parser.filter = []
        return RSSAnalyser().analyse_torrents(rss, _filter="", title_raw=title_raw)


def test_analyse_torrents_title_raw_matches_substring():
    names = [t["name"] for t in _analyse("Test Anime")]
    assert names == ["[SubGroup] Test Anime - 01 [1080p]"]


def test_analyse_torrents_skips_unparseable():
    names = [t["name"] for t in _analyse("no episode")]
    assert names == []


def test_analyse_torrents_without_title_raw_returns_all():
    assert len(_analyse(None)) == 3


BATCH = "[SubGroup] Test Anime [01-12 合集][1080p]"
BATCH_ONLY_FEED = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Mikan Project - Test</title>
<item><title>{BATCH}</title>
<link>https://mikanani.me/Home/Episode/b1</link>
<enclosure url="https://mikanani.me/Download/20240104/2222222222222222222222222222222222222222.torrent"/></item>
</channel></rss>"""


def test_a_batch_only_feed_makes_a_bangumi_whose_filter_still_keeps_the_batch_out(monkeypatch):
    """Analysis drops the filters to find one torrent that names the bangumi;
    the bangumi keeps the global filter, so the batch is not downloaded."""
    monkeypatch.setattr(settings.rss_parser, "filter", ["720", r"\d+-\d", "合集"])
    rss = RSSItem(url="http://example.com/rss", parser="mikan")
    with (
        patch.object(RequestContent, "get_xml", return_value=ET.fromstring(BATCH_ONLY_FEED)),
        patch.object(RSSAnalyser, "official_title_parser"),
    ):
        candidate = RSSAnalyser().link_to_data(rss)

    assert isinstance(candidate, BangumiCandidate), candidate
    assert candidate.title_raw == "Test Anime"
    assert excludes_by_filter(BATCH, candidate.filter)
