"""Parsers for the Mikan pages the WebUI's Mikan page shows, on pages
trimmed from the real site (fixtures/mikan/)."""
from pathlib import Path

from module.mikan.catalog_parser import (
    Subscription,
    parse_bangumi_page,
    parse_catalog,
    parse_episode_table,
    parse_expand_bangumi,
    parse_search_cards,
    poster_path_of,
    subscription_on_page,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "mikan"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_home_has_current_season_season_list_and_nine_day_groups():
    page = parse_catalog(_read("catalog_home.html"))

    assert (page.year, page.season) == (2026, "秋")
    assert page.seasons[0].year == 2026 and page.seasons[0].season == "秋"
    assert page.seasons[0].label == "2026 秋季番组"
    assert {(s.year, s.season) for s in page.seasons} >= {(2026, "春"), (2025, "冬"), (2012, "春")}
    assert sorted(g.day_of_week for g in page.groups) == list(range(9))
    labels = {g.day_of_week: g.label for g in page.groups}
    assert labels[0] == "星期日" and labels[2] == "星期二" and labels[7] == "剧场版" and labels[8] == "OVA"


def test_home_cards():
    page = parse_catalog(_read("catalog_home.html"))
    tuesday = next(g for g in page.groups if g.day_of_week == 2)
    first = tuesday.cards[0]

    assert first.bangumi_id == 4031
    assert first.title == "天是红河岸"
    assert first.poster_path == "/images/Bangumi/202607/936c616f.jpg"
    assert first.update_date == "2026/11/25"
    assert first.mikan_subscribed is True
    assert tuesday.cards[1].mikan_subscribed is False
    assert all(c.bangumi_id and c.title for g in page.groups for c in g.cards)


def test_coverflow_fragment_has_groups_but_no_season_list():
    page = parse_catalog(_read("catalog_coverflow_2026_spring.html"))

    assert page.seasons == [] and page.year is None
    assert [g.day_of_week for g in page.groups][:3] == [1, 2, 3]
    assert all(len(g.cards) == 2 for g in page.groups)


def test_search_cards():
    cards = parse_search_cards(_read("search_page.html"))
    assert cards and cards[0].bangumi_id == 3099
    assert cards[0].poster_path.startswith("/images/Bangumi/")
    assert "?" not in cards[0].poster_path


def test_expand_bangumi():
    expand = parse_expand_bangumi(_read("expand_bangumi_4031.html"))

    assert expand.jp_title == "天は赤い河のほとり"
    assert expand.title == "天是红河岸"
    assert expand.poster_path == "/images/Bangumi/202607/936c616f.jpg"
    assert [(s.subgroup_id, s.name) for s in expand.subgroups] == [(615, "Kirara Fantasia"), (583, "ANi")]
    kirara, ani = expand.subgroups
    assert (kirara.mikan_subscribed, kirara.language) == (False, None)
    assert (ani.mikan_subscribed, ani.language) == (True, 2)
    episode = kirara.episodes[0]
    assert episode.size == "846.6 MB"
    assert episode.title.endswith("(CR 1920x1080 AVC AAC MKV)")
    assert episode.published_at == "2026/11/25"
    assert episode.info_hash == "073d19ba69b2a75a24f34fe44e947a76a04b685b"
    assert episode.magnet.startswith("magnet:?xt=urn:btih:073d19ba")
    assert "&amp;" not in episode.magnet
    assert episode.torrent_path == "/Download/20261125/073d19ba69b2a75a24f34fe44e947a76a04b685b.torrent"
    assert episode.episode_path == "/Home/Episode/073d19ba69b2a75a24f34fe44e947a76a04b685b"
    assert len(kirara.episodes) == 3 and len(ani.episodes) == 3


def test_bangumi_page_details_and_tables():
    page = parse_bangumi_page(_read("bangumi_page_4031.html"))

    assert page.title == "天是红河岸"
    assert page.poster_path == "/images/Bangumi/202607/936c616f.jpg"
    assert page.air_day == "星期二"
    assert page.start_date == "7/7/2026"
    assert page.official_url == "https://www.vap.co.jp/sorahaakaikawanohotori/"
    assert page.bgm_url == "https://bgm.tv/subject/627648"
    assert page.rss_path == "/RSS/Bangumi?bangumiId=4031"
    kirara, ani = page.subgroups
    assert (kirara.subgroup_id, kirara.name, kirara.mikan_subscribed) == (615, "Kirara Fantasia", False)
    assert (ani.subgroup_id, ani.mikan_subscribed) == (583, True)
    assert kirara.rss_path == "/RSS/Bangumi?bangumiId=4031&subgroupid=615"
    assert kirara.episodes_truncated is True
    row = kirara.episodes[0]
    assert (row.size, row.published_at) == ("846.6 MB", "2026/11/25 03:45")
    assert row.info_hash == "073d19ba69b2a75a24f34fe44e947a76a04b685b"
    assert kirara.updated_at == "2026/11/25 03:45"


def test_episode_table_fragment():
    rows = parse_episode_table(_read("episode_table_4031_583.html"))
    assert len(rows) == 3
    assert rows[0].title.startswith("[ANi]")
    assert rows[0].size == "393.6 MB"


def test_empty_and_foreign_pages_parse_to_nothing():
    assert parse_catalog("").groups == []
    assert parse_search_cards("<html></html>") == []
    assert parse_expand_bangumi("").subgroups == []
    assert parse_bangumi_page("<html></html>").subgroups == []
    assert parse_episode_table("") == []


def test_a_subgroups_subscription_is_read_from_its_own_control():
    page = _read("bangumi_page_4031.html")

    assert subscription_on_page(page, 4031, 583) is Subscription.SUBSCRIBED
    assert subscription_on_page(page, 4031, 615) is Subscription.UNSUBSCRIBED
    assert subscription_on_page(page, 4031, 999) is None, "no control for it"
    assert subscription_on_page(page, 4032, 583) is None, "another show's control"
    assert subscription_on_page("", 4031, 583) is None


def test_the_whole_show_is_unsubscribed_only_with_every_subgroup():
    page = _read("bangumi_page_4031.html")

    assert subscription_on_page(page, 4031, None) is Subscription.PARTLY, "583 is still subscribed"
    nothing = page.replace("js-subscribe_bangumi_page active", "js-subscribe_bangumi_page").replace(
        '<span class="subscribed">', '<span class="subscribed" style="display:none;">')
    assert subscription_on_page(nothing, 4031, None) is Subscription.UNSUBSCRIBED
    whole = nothing.replace(
        'js-subscribe_bangumi_page" data-bangumiid="4031" data-subtitlegroupid=""',
        'js-subscribe_bangumi_page active" data-bangumiid="4031" data-subtitlegroupid=""')
    assert subscription_on_page(whole, 4031, None) is Subscription.SUBSCRIBED


def test_poster_path_drops_resize_query():
    assert poster_path_of("/images/Bangumi/1/a.jpg?width=400&amp;height=400") == "/images/Bangumi/1/a.jpg"
    assert poster_path_of("") is None
