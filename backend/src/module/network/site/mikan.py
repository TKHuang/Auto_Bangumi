def is_feed(soup) -> bool:
    """An RSS document, which may list nothing. A page a site shows while it is
    down can parse as XML too."""
    return soup.tag == "rss" and soup.find("channel") is not None


def rss_parser(soup):
    torrent_titles = []
    torrent_urls = []
    torrent_homepage = []
    for item in soup.findall("./channel/item"):
        torrent_titles.append(item.find("title").text)
        enclosure = item.find("enclosure")
        if enclosure is not None:
            torrent_homepage.append(item.find("link").text)
            torrent_urls.append(enclosure.attrib.get("url"))
        else:
            torrent_urls.append(item.find("link").text)
            torrent_homepage.append("")
    return torrent_titles, torrent_urls, torrent_homepage
