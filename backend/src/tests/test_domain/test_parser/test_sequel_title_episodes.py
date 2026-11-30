"""Real prod titles: a sequel title number before ``- NN`` is not a batch range.

Cases are the audit of the 20 prod rename conflicts (§6.1, §6.2) and its
at-risk bangumi (§7). Before the fix ``3 - 04`` read as range 3-4, so episodes
4-12 of a ``season=1`` sequel all named ``S01E03``.
"""

import pytest

from module.domain.parser.analyser import torrent_parser
from module.domain.parser.analyser.bangumi_parser import BangumiParser
from module.domain.parser.release import release_title_key

GRAND_BLUE = "[ANi] Grand Blue Dreaming /  GRAND BLUE 碧蓝之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
GRAND_BLUE_FILE = "[ANi] GRAND BLUE 碧藍之海 3 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
YOUJO = "[ANi] Youjo Senki /  幼女战记 2 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
YOUJO_FILE = "[ANi] 幼女戰記 2 - {ep} [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"


@pytest.fixture
def parser() -> BangumiParser:
    return BangumiParser()


class TestSequelTitleSingleEpisode:
    @pytest.mark.parametrize(
        "torrent_name, season, episode",
        [
            pytest.param(GRAND_BLUE.format(ep="04"), 1, 4, id="grand_blue_04"),
            pytest.param(GRAND_BLUE_FILE.format(ep="12"), 1, 12, id="grand_blue_file_12"),
            pytest.param(GRAND_BLUE.format(ep="03"), 1, 3, id="grand_blue_03"),
            pytest.param(
                "[ANi]  GRAND BLUE 碧蓝之海 3 - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]",
                1,
                1,
                id="grand_blue_01",
            ),
            pytest.param(YOUJO.format(ep="03"), 1, 3, id="youjo_03"),
            pytest.param(YOUJO_FILE.format(ep="12"), 1, 12, id="youjo_file_12"),
            pytest.param(YOUJO.format(ep="02"), 1, 2, id="youjo_02"),
            pytest.param(
                "[LoliHouse] Isekai Nonbiri Nouka 2 - 05 [WebRip 1080p HEVC-10bit AAC ASSx2].mkv",
                1,
                5,
                id="nonbiri_season_1",
            ),
            pytest.param(
                "[LoliHouse] Isekai Nonbiri Nouka 2 - 05 [WebRip 1080p HEVC-10bit AAC ASSx2].mkv",
                3,
                5,
                id="nonbiri_season_3",
            ),
            pytest.param(
                "[LoliHouse] 异世界悠闲农家 2 / Isekai Nonbiri Nouka 2 - 05 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]",
                2,
                5,
                id="nonbiri_slash_title",
            ),
            pytest.param(
                "[LoliHouse] 夜樱家的大作战 第二季 / Yozakura-san Chi no Daisakusen Season 2 - 30 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]",
                2,
                30,
                id="yozakura_season_word",
            ),
            pytest.param(
                "[LoliHouse] 夜樱家的大作战 第二季 / Yozakura-san Chi no Daisakusen Season 2 - 39 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕][END]",
                2,
                39,
                id="yozakura_last_with_end_tag",
            ),
            pytest.param("[Sub] Show S2 - 01 [1080p].mkv", 2, 1, id="s_prefixed_sequel"),
        ],
    )
    def test_episode_does_not_depend_on_season(self, torrent_name, season, episode):
        media_path = torrent_name if torrent_name.endswith((".mp4", ".mkv")) else f"{torrent_name}.mp4"
        parsed = torrent_parser(media_path, torrent_name=torrent_name, season=season)
        assert parsed.episode == episode

    @pytest.mark.parametrize("ep", [f"{n:02d}" for n in range(1, 13)])
    def test_grand_blue_torrent_and_file_agree(self, parser: BangumiParser, ep):
        torrent = parser.parse(GRAND_BLUE.format(ep=ep))
        media = parser.parse(GRAND_BLUE_FILE.format(ep=ep))
        assert (torrent.episode, torrent.episode_end) == (int(ep), None)
        assert (media.episode, media.episode_end) == (int(ep), None)

    @pytest.mark.parametrize("ep", [f"{n:02d}" for n in range(1, 13)])
    def test_youjo_torrent_and_file_agree(self, parser: BangumiParser, ep):
        torrent = parser.parse(YOUJO.format(ep=ep))
        media = parser.parse(YOUJO_FILE.format(ep=ep))
        assert (torrent.episode, torrent.episode_end) == (int(ep), None)
        assert (media.episode, media.episode_end) == (int(ep), None)


class TestBatchStaysBatch:
    @pytest.mark.parametrize(
        "title, episode, episode_end",
        [
            pytest.param(
                "[LoliHouse] 小手指同学，请别乱摸 / Sawaranaide Kotesashi-kun [01-12 合集][WebRip 1080p HEVC-10bit AAC][简繁内封字幕][Fin]",
                1,
                12,
                id="bracket_collection",
            ),
            pytest.param(
                "[动漫国&KNA&轻之国度字幕组&LoliHouse] Re:从零开始的异世界生活 / Re:Zero kara Hajimeru Isekai Seikatsu - 26-38 合集 [WebRip 1080p HEVC-10bit AAC][简繁]",
                26,
                38,
                id="dash_then_range",
            ),
            pytest.param(
                "[桜都字幕组] 有栖川炼原来是女孩子啊。 / Arisugawa Ren tte Honto wa Onna Nanda yo ne. [01-08 Fin][1080P][简繁内封]",
                1,
                8,
                id="bracket_fin",
            ),
            pytest.param(
                "[LoliHouse] 怪兽8号 鸣海的平日 / Kaijuu 8-gou Narumi no Heijitsu [01-04 合集][WebRip 1080p HEVC-10bit AAC][简繁内封字幕][Fin]",
                1,
                4,
                id="title_digit_then_bracket_collection",
            ),
            pytest.param("[Group] Title 01 - 12 合集 [1080p]", 1, 12, id="spaced_range_marked_collection"),
            pytest.param("[Group] Title 01 - 12 [Fin][1080p]", 1, 12, id="spaced_range_marked_fin"),
            pytest.param("[Group] Title 2 - 01-12 [1080p]", 1, 12, id="sequel_number_then_range"),
            pytest.param("[Sub] Frieren 01 - 12 [1080p][CHS]", 1, 12, id="padded_spaced_range"),
            pytest.param("[Sub] Bocchi the Rock 01 - 12 (WebRip 1080p)", 1, 12, id="padded_spaced_range_parens"),
            pytest.param("[Sub] Show 01 - 24 [BDRip 1080p]", 1, 24, id="padded_spaced_range_24"),
            pytest.param("[Sub] Show 13 - 24 [1080p]", 13, 24, id="second_cour_range"),
        ],
    )
    def test_batch(self, parser: BangumiParser, title, episode, episode_end):
        parsed = parser.parse(title)
        assert (parsed.episode, parsed.episode_end) == (episode, episode_end)


class TestStarAndFullwidthEpisodes:
    @pytest.mark.parametrize(
        "title, episode",
        [
            pytest.param(
                "六四位元字幕组★最强的职业不是勇者也不是贤者好像是鉴定士（暂）的样子 Saikyou no Shokugyou wa Yuusha demo Kenja demo Naku Kanteishi (Kari) Rashii desu yo★04★1920x1080★AVC AAC MP4★繁体中文",
                4,
                id="star_episode",
            ),
            pytest.param(
                "六四位元字幕组★最强的职业不是勇者也不是贤者好像是鉴定士（暂）的样子 Saikyou no Shokugyou wa Yuusha demo Kenja demo Naku Kanteishi (Kari) Rashii desu yo★12(完)★1920x1080★AVC AAC MP4★繁体中文",
                12,
                id="star_episode_final",
            ),
            pytest.param("【DBFC字幕组】【龙珠超 比鲁斯】【004】【中日双语字幕】【1080P】【MP4】", 4, id="fullwidth_bracket"),
        ],
    )
    def test_episode(self, parser: BangumiParser, title, episode):
        parsed = parser.parse(title)
        assert (parsed.episode, parsed.episode_end) == (episode, None)

    def test_star_decorators_are_not_episodes(self, parser: BangumiParser):
        parsed = parser.parse("【喵萌奶茶屋】★剧场版★[Virgin Punk Clockwork Girl][BDRip][1080p][繁体]")
        assert parsed.episode is None
        assert parsed.is_movie


class TestEpisodeToken:
    @pytest.mark.parametrize(
        "title, token",
        [
            pytest.param(GRAND_BLUE.format(ep="04"), "3 - 04", id="sequel_number_dash"),
            pytest.param(YOUJO_FILE.format(ep="03"), "2 - 03", id="sequel_number_dash_file"),
            pytest.param("[Group] 女友的朋友 [06][1080p]", "06", id="bracket"),
            pytest.param("[Group] Title [06v2][1080p]", "06", id="bracket_with_version"),
            pytest.param("[Group] Title - 01v2 [1080p]", "01", id="dash_with_version"),
            pytest.param("[Group] Title [01-12 合集]", "01-12", id="range"),
            pytest.param("【DBFC字幕组】【龙珠超 比鲁斯】【004】【1080P】", "004", id="fullwidth"),
            pytest.param("【喵萌奶茶屋】★剧场版★[Virgin Punk Clockwork Girl][BDRip][1080p][繁体][v2]", None, id="movie"),
        ],
    )
    def test_token(self, parser: BangumiParser, title, token):
        assert parser.parse(title).episode_token == token

    def test_tokens_differ_for_neighbour_episodes(self, parser: BangumiParser):
        tokens = {parser.parse(GRAND_BLUE.format(ep=f"{n:02d}")).episode_token for n in range(1, 13)}
        assert len(tokens) == 12


class TestReleaseTitleKey:
    @pytest.mark.parametrize(
        "first, second",
        [
            pytest.param(
                "【喵萌奶茶屋】★剧场版★[Virgin Punk Clockwork Girl][BDRip][1080p][繁体]",
                "【喵萌奶茶屋】★剧场版★[Virgin Punk Clockwork Girl][BDRip][1080p][繁体][v2]",
                id="bracketed_version",
            ),
            pytest.param(
                "[桜都字幕组] 不擅交际的未亡人雪女与诅咒戒指 / Hitozukiai ga Nigate na Miboujin no Yukionna-san to Noroi no Yubiwa [01][1080P][繁体内嵌]",
                "[桜都字幕组] 不擅交际的未亡人雪女与诅咒戒指 / Hitozukiai ga Nigate na Miboujin no Yukionna-san to Noroi no Yubiwa [01v2][1080P][繁体内嵌]",
                id="episode_suffix_version",
            ),
            pytest.param(
                "[SweetSub&LoliHouse] 小书痴的下克上 领主的养女 / Honzuki no Gekokujou S04 - 01 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]（第四季）",
                "[SweetSub&LoliHouse] 小书痴的下克上 领主的养女 / Honzuki no Gekokujou S04 - 01v2 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]（第四季）",
                id="dash_episode_version",
            ),
            pytest.param("[Group] Title - 06 V2 [1080p]", "[Group] Title - 06 [1080p]", id="spaced_upper_version"),
            pytest.param("[Group] Title_v2 [06]", "[Group] Title [06]", id="underscore_version"),
        ],
    )
    def test_version_mark_removed(self, first, second):
        assert release_title_key(first) == release_title_key(second)

    def test_neighbour_episodes_keep_distinct_keys(self):
        assert release_title_key(GRAND_BLUE.format(ep="03")) != release_title_key(GRAND_BLUE.format(ep="04"))

    def test_parsed_title_key_matches_function(self, parser: BangumiParser):
        raw = "[Group] Title [06v2][1080p]"
        assert parser.parse(raw).title_key == release_title_key(raw) == "[Group] Title [06][1080p]"


class TestVersionMark:
    @pytest.mark.parametrize(
        "title, version",
        [
            pytest.param("[Group] Show - 06v2 [1080p]", 2, id="after_episode"),
            pytest.param("[Group] Show [06v3][1080p]", 3, id="bracketed_episode"),
            pytest.param("[Group] Show - 06 [v2][1080p]", 2, id="own_bracket"),
            pytest.param("[Group] Show - 06 (v2) [1080p]", 2, id="own_parens"),
            pytest.param("[Group] Show 第06集v2 [1080p]", 2, id="chinese_episode"),
            pytest.param("[Group] Show - 06 V2 [1080p]", 2, id="spaced"),
            pytest.param("[Group] Show - 06 [1080p][AV1]", None, id="av1_codec"),
            pytest.param("[Group] Show - 06 [2160p AV1 OPUS]", None, id="av1_in_tags"),
            pytest.param("[Group] Lv2 Kara Cheat - 01 [1080p]", None, id="lv2_title"),
            pytest.param("[Group] Show Lv99 - 03 [HEVC AVC]", None, id="lv99_title"),
            pytest.param("[Group] Show E06v2 [1080p]", 2, id="e_episode"),
            pytest.param("[Group] Show EP06v2 [1080p]", 2, id="ep_episode"),
            pytest.param("[Group] Show S01E06v2 [1080p]", 2, id="season_episode"),
            pytest.param("[Group] Show - 06 [x264v2]", None, id="x264_tag"),
            pytest.param("[Group] Show - 06 [h264v2]", None, id="h264_tag"),
            pytest.param("[Group] Show - 06 [h265v2]", None, id="h265_tag"),
            pytest.param("[Group] Show - 06 [vp9v2]", None, id="vp9_tag"),
            pytest.param("[Group] Show - 06 [av1v2]", None, id="av1_tag"),
        ],
    )
    def test_version(self, parser: BangumiParser, title, version):
        assert parser.parse(title).version == version

    def test_lv2_title_keeps_its_name_and_episode(self, parser: BangumiParser):
        parsed = parser.parse("[Group] Lv2 Kara Cheat - 01v2 [1080p]")
        assert (parsed.episode, parsed.version, parsed.episode_token) == (1, 2, "01")
        assert "Lv2" in release_title_key("[Group] Lv2 Kara Cheat - 01v2 [1080p]")

    def test_a_codec_tag_ending_in_v2_stays_in_the_title_key(self):
        assert release_title_key("[Group] Show - 06 [x264v2]") == "[Group] Show - 06 [x264v2]"
        assert release_title_key("[Group] Show - 06 [x264v2]") != release_title_key("[Group] Show - 06 [x264]")

    def test_codec_tags_stay_in_the_title_key(self):
        assert release_title_key("[Group] Show - 06 [1080p][AV1]") == "[Group] Show - 06 [1080p][AV1]"
