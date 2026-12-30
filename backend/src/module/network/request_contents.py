import logging
import re
import xml.etree.ElementTree as ET

import defusedxml.ElementTree as DefusedET

from module.conf import settings
from module.domain.filters import bangumi_filter_pattern, global_filter_pattern
from module.domain.torrent_manifest import info_hash_in
from module.models import Torrent

from .request_url import RequestURL
from .site import is_feed, rss_parser
from .xml_text import decode_xml

logger = logging.getLogger(__name__)


class FeedUnread(Exception):
    """A feed that gave no answer, or one that is no feed: what it lists is
    not known. An empty feed lists nothing."""


class RequestContent(RequestURL):
    def _get_filter(self, _filter: str = None) -> str | None:
        # Handle filter: None uses default, empty string means no filter
        if _filter is None:
            return global_filter_pattern(settings.rss_parser.filter) or None
        elif _filter == "":
            # Empty string means don't filter anything
            return None
        else:
            return bangumi_filter_pattern(_filter)

    def get_torrents(
        self,
        _url: str,
        _filter: str = None,
        limit: int = None,
        retry: int = 3,
    ) -> list[Torrent]:
        """What the feed lists. Raises ``FeedUnread`` when it cannot be read."""
        soup = self.get_xml(_url, retry)
        if soup is not None and is_feed(soup):
            torrent_titles, torrent_urls, torrent_homepage = rss_parser(soup)
            torrents: list[Torrent] = []
            
            _filter = self._get_filter(_filter)
            
            for _title, torrent_url, homepage in zip(
                torrent_titles, torrent_urls, torrent_homepage
            ):
                # Only apply filter if it's not None
                if _filter is None or re.search(_filter, _title, re.IGNORECASE) is None:
                    torrents.append(
                        Torrent(name=_title, url=torrent_url, homepage=homepage, hash=info_hash_in(torrent_url))
                    )
                if isinstance(limit, int):
                    if len(torrents) >= limit:
                        break
            return torrents
        else:
            logger.warning(f"[Network] Failed to get torrents: {_url}")
            raise FeedUnread("The feed gave no answer, or none that is a feed.")

    def get_torrents_with_filter(
        self,
        _url: str,
        _filter: str = None,
        retry: int = 3,
    ) -> list[dict]:
        """Get torrents from RSS with optional filtering.

        Args:
            _url: RSS URL to fetch torrents from
            _filter: Regex pattern to exclude torrents (mark as filtered=True)
            retry: Number of retries for network requests
        """
        soup = self.get_xml(_url, retry)
        if soup is not None and is_feed(soup):
            torrent_titles, torrent_urls, torrent_homepage = rss_parser(soup)
            torrents: list[dict] = []
            
            _filter = self._get_filter(_filter)
            
            for _title, torrent_url, homepage in zip(
                torrent_titles, torrent_urls, torrent_homepage
            ):
                filtered = False
                if _filter and re.search(_filter, _title, re.IGNORECASE):
                    filtered = True

                torrents.append({
                    "name": _title,
                    "url": torrent_url,
                    "homepage": homepage,
                    "filter": filtered,
                    "hash": info_hash_in(torrent_url),
                })
            return torrents
        else:
            logger.warning(f"[Network] Failed to get torrents: {_url}")
            return []

    def get_xml(self, _url, retry: int = 3) -> ET.Element | None:
        """Parse XML from URL with XXE protection.

        Uses defusedxml to prevent XML External Entity (XXE) attacks
        from malicious RSS feeds.

        Returns None if URL is not valid XML (e.g., HTML page).
        """
        req = self.get_url(_url, retry)
        if req:
            try:
                return DefusedET.fromstring(
                    decode_xml(req.content, req.headers.get("content-type"))
                )
            except ET.ParseError:
                logger.warning(f"[Request] URL is not valid XML/RSS: {_url}")
                return None
        return None

    # API JSON
    def get_json(self, _url) -> dict:
        req = self.get_url(_url)
        if req:
            return req.json()

    def get_html(self, _url):
        return self.get_url(_url).text

    def get_content(self, _url):
        req = self.get_url(_url)
        if req:
            return req.content

    def get_rss_title(self, _url):
        soup = self.get_xml(_url)
        if soup is not None:
            title_elem = soup.find("./channel/title")
            if title_elem is not None:
                title = title_elem.text
                mikan_prefix = "Mikan Project - "
                if title and title.startswith(mikan_prefix):
                    title = title[len(mikan_prefix):]
                    for prefix in ("搜索结果: ", "搜索结果:"):
                        if title.startswith(prefix):
                            return f"{mikan_prefix}{title[len(prefix):]}"
                # Strip search result prefix from Mikan search RSS feeds
                # Mikan uses "搜索结果:" with or without trailing space
                for prefix in ("搜索结果: ", "搜索结果:"):
                    if title and title.startswith(prefix):
                        title = title[len(prefix):]
                        break
                return title
        return None
