"""Bangumi wire shapes (Pydantic schemas, NOT ORM tables).

The ORM table lives in ``module.domain.models.bangumi``. Its title, season,
year and poster live on ``Series``; these schemas carry them flat
(``official_title``, ``season``, ``year``, ``poster_link``, ``save_path``),
because that is the JSON the WebUI reads and sends back.

- ``BangumiRead``: one saved row, built with ``BangumiRead.from_row``.
- ``BangumiCandidate``: a bangumi not yet in the database: parser and
  analyser output, search results, and the subscribe/collect request bodies.
- ``BangumiUpdate``: the PATCH /bangumi/update body.
"""

from typing import TYPE_CHECKING, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

if TYPE_CHECKING:
    from module.domain.models.bangumi import Bangumi


class _BangumiFields(BaseModel):
    """The flat bangumi shape the WebUI reads and sends back."""

    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = Field(default=None)
    rss_id: Optional[int] = Field(default=None, title="RSS订阅ID")
    official_title: str = Field(default="official_title", title="番剧中文名")
    year: Optional[str] = Field(default=None, title="番剧年份")
    title_raw: str = Field(default="title_raw", title="番剧原名")
    season: int = Field(default=1, title="番剧季度")
    season_raw: Optional[str] = Field(default=None, title="番剧季度原名")
    group_name: str = Field(default="Unknown", title="字幕组")
    dpi: Optional[str] = Field(default=None, title="分辨率")
    source: Optional[str] = Field(default=None, title="来源")
    subtitle: Optional[str] = Field(default=None, title="字幕")
    eps_collect: bool = Field(default=False, title="是否已收集")
    offset: int = Field(default=0, title="番剧偏移量")
    filter: str = Field(default="720,\\d+-\\d+", title="番剧过滤器")
    rss_link: str = Field(default="", title="番剧RSS链接")
    poster_link: Optional[str] = Field(default=None, title="番剧海报链接")
    added: bool = Field(default=False, title="是否已添加")
    rule_name: Optional[str] = Field(default=None, title="番剧规则名")
    save_path: Optional[str] = Field(default=None, title="番剧保存路径")
    deleted: bool = Field(default=False, title="是否已删除")
    pending_review: bool = Field(default=False, title="待审核")
    global_filter_matches: Optional[str] = Field(default=None, title="全局过滤匹配")
    torrent_count: int = Field(default=0, title="总种子数")
    # Several releases of one episode count once; see
    # TorrentRepository.card_episodes.
    episode_count: int = Field(default=0, title="总集数")
    # The episodes the database says are there, less those the last
    # downloader scan saw broken (services/card_status.py); None for a
    # disabled card.
    completed_count: Optional[int] = Field(default=None, title="已完成集数")


class BangumiCandidate(_BangumiFields):
    """A bangumi that is not in the database yet, or (``id`` set) a saved
    card a season collect is for: then ``version`` is the version the page
    showed (``services/shown.py``)."""

    version: Optional[int] = Field(default=None, title="番剧版本")


class BangumiRead(_BangumiFields):
    """One saved bangumi row as the API returns it."""

    version: int = Field(default=1, title="番剧版本")
    series_version: int = Field(default=1, title="系列版本")
    custom_save_path: bool = Field(default=False, title="自訂保存路徑")
    # With the file ledger: the RELOCATE op that moves the show's files
    # (``services/relocate.py`` ``progress``). A card no move holds leaves
    # it out, so its JSON is what it was before Wave 2.
    relocating: Optional[dict] = Field(default=None, title="搬移中")
    # Its own feed was not read since it was subscribed or activated, so its
    # episodes may still be missing; a refresh reads it. Left out otherwise.
    read_owed: bool = Field(default=False, title="订阅源待读取")

    @model_serializer(mode="wrap")
    def _leave_out_nothing_open(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            for key in ("relocating", "read_owed"):
                if not data.get(key):
                    data.pop(key, None)
        return data

    @classmethod
    def from_row(cls, row: "Bangumi") -> "BangumiRead":
        """Flatten ``row``; ``row.series`` must be loaded."""
        return cls(
            id=row.id,
            rss_id=row.rss_id,
            official_title=row.title,
            year=str(row.year) if row.year is not None else None,
            title_raw="",
            season=row.season,
            season_raw=None,
            group_name=row.group_name,
            dpi=row.dpi,
            source=row.source,
            subtitle=row.subtitle,
            eps_collect=row.eps_collect,
            offset=row.offset,
            filter=row.filter,
            rss_link=row.rss_link,
            poster_link=row.poster,
            added=row.added,
            rule_name=row.rule_name,
            save_path=row.save_path,
            deleted=row.deleted,
            pending_review=row.pending_review,
            global_filter_matches=row.global_filter_matches,
            read_owed=row.read_owed is not None,
            version=row.version,
            series_version=row.series.version,
            custom_save_path=bool(row.path_override),
        )


class BangumiUpdate(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rss_id: Optional[int] = Field(default=None, title="RSS订阅ID")
    official_title: str = Field(default="official_title", title="番剧中文名")
    year: Optional[str] = Field(default=None, title="番剧年份")
    title_raw: str = Field(default="title_raw", title="番剧原名")
    season: int = Field(default=1, title="番剧季度")
    season_raw: Optional[str] = Field(default=None, title="番剧季度原名")
    group_name: str = Field(default="Unknown", title="字幕组")
    dpi: Optional[str] = Field(default=None, title="分辨率")
    source: Optional[str] = Field(default=None, title="来源")
    subtitle: Optional[str] = Field(default=None, title="字幕")
    eps_collect: bool = Field(default=False, title="是否已收集")
    offset: int = Field(default=0, title="番剧偏移量")
    filter: str = Field(default="720,\\d+-\\d+", title="番剧过滤器")
    rss_link: str = Field(default="", title="番剧RSS链接")
    poster_link: Optional[str] = Field(default=None, title="番剧海报链接")
    added: bool = Field(default=False, title="是否已添加")
    rule_name: Optional[str] = Field(default=None, title="番剧规则名")
    save_path: Optional[str] = Field(default=None, title="番剧保存路径")
    deleted: bool = Field(default=False, title="是否已删除")
    # The versions the client loaded. When sent and stale, the update is
    # refused with 409 instead of overwriting a newer edit.
    version: Optional[int] = Field(default=None, title="番剧版本")
    series_version: Optional[int] = Field(default=None, title="系列版本")

    @field_validator("official_title")
    @classmethod
    def _title_is_not_blank(cls, title: str) -> str:
        if not title.strip():
            raise ValueError("title must not be blank")
        return title

    @field_validator("year")
    @classmethod
    def _year_is_a_number(cls, year: Optional[str]) -> Optional[str]:
        if year is not None and not year.strip():
            return None
        if year is not None:
            try:
                number = int(year)
            except ValueError:
                raise ValueError("year must be a number, such as 2023") from None
            if not 1 <= number <= 9999:
                raise ValueError("year must be between 1 and 9999")
            # " 2024 " and "02024" name the same year as "2024"; the folder
            # name and the series comparison both use this form.
            return str(number)
        return year
