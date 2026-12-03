from os.path import expandvars
from typing import Literal, Optional

from pydantic import BaseModel, Field


class Program(BaseModel):
    rss_time: int = Field(900, description="Sleep time")
    rename_time: int = Field(60, description="Rename times in one loop")
    enrichment_retry_time: int = Field(300, description="Enrichment retry interval in seconds")
    webui_port: int = Field(7892, description="WebUI port")


class Downloader(BaseModel):
    type: str = Field("qbittorrent", description="Downloader type")
    host_: str = Field("172.17.0.1:8080", alias="host", description="Downloader host")
    username_: str = Field("admin", alias="username", description="Downloader username")
    password_: str = Field(
        "adminadmin", alias="password", description="Downloader password"
    )
    path: str = Field("/downloads/Bangumi", description="Downloader path")
    inbox_path: Optional[str] = Field(
        None,
        description="Download inbox outside the library; None means '<path>-inbox'"
        " (see domain/inbox_paths.py)",
    )
    ssl: bool = Field(False, description="Downloader ssl")

    @property
    def host(self):
        return expandvars(self.host_)

    @property
    def username(self):
        return expandvars(self.username_)

    @property
    def password(self):
        return expandvars(self.password_)


class RSSParser(BaseModel):
    enable: bool = Field(True, description="Enable RSS parser")
    filter: list[str] = Field(["720", r"\d+-\d"], description="Filter")
    language: str = "zh"


class BangumiManage(BaseModel):
    enable: bool = Field(True, description="Enable bangumi manage")
    eps_complete: bool = Field(False, description="Enable eps complete")
    eps_complete_from_source: bool = Field(
        True, description="Only collect from source RSS, not search"
    )
    rename_method: str = Field("pn", description="Rename method")
    group_tag: bool = Field(False, description="Enable group tag")
    remove_bad_torrent: bool = Field(False, description="Remove bad torrent")
    auto_upgrade_release: bool = Field(
        True, description="Switch to a newer v2/v3 of the same group on its own"
    )
    auto_upgrade_silent_repost: bool = Field(
        True,
        description="Also switch to a silent repost (same name, no vN); needs auto_upgrade_release",
    )
    replaced_file_action: Literal["trash", "delete"] = Field(
        "trash", description="What happens to a replaced file: recycle bin or deleted for good"
    )
    notify_version_conflict: bool = Field(
        True, description="Send a notification when a release is held for you"
    )


class Log(BaseModel):
    debug_enable: bool = Field(False, description="Enable debug")


class Proxy(BaseModel):
    enable: bool = Field(False, description="Enable proxy")
    type: str = Field("http", description="Proxy type")
    host: str = Field("", description="Proxy host")
    port: int = Field(0, description="Proxy port")
    username_: str = Field("", alias="username", description="Proxy username")
    password_: str = Field("", alias="password", description="Proxy password")

    @property
    def username(self):
        return expandvars(self.username_)

    @property
    def password(self):
        return expandvars(self.password_)


class Notification(BaseModel):
    enable: bool = Field(False, description="Enable notification")
    type: str = Field("telegram", description="Notification type")
    token_: str = Field("", alias="token", description="Notification token")
    chat_id_: str = Field("", alias="chat_id", description="Notification chat id")

    @property
    def token(self):
        return expandvars(self.token_)

    @property
    def chat_id(self):
        return expandvars(self.chat_id_)


class Mikan(BaseModel):
    base_url: str = Field(
        "https://mikanani.me",
        description="Mikan site base URL (change here when domain migrates)",
    )
    timeout_seconds: int = Field(
        10,
        description="HTTP timeout per Mikan request",
    )
    max_concurrent: int = Field(
        2,
        description="Max concurrent Mikan requests (base rate for dynamic limiter)",
    )
    min_interval_ms: int = Field(
        500,
        description="Minimum gap between Mikan requests in milliseconds",
    )
    health_ok_window_hours: int = Field(
        1,
        description="Dashboard banner shows 'ok' if last success within this window",
    )
    health_down_threshold_hours: int = Field(
        24,
        description="Dashboard banner shows 'down' if no success within this window",
    )


class Config(BaseModel):
    program: Program = Field(default_factory=lambda: Program())
    downloader: Downloader = Field(default_factory=lambda: Downloader())
    rss_parser: RSSParser = Field(default_factory=lambda: RSSParser())
    bangumi_manage: BangumiManage = Field(default_factory=lambda: BangumiManage())
    log: Log = Field(default_factory=lambda: Log())
    proxy: Proxy = Field(default_factory=lambda: Proxy())
    notification: Notification = Field(default_factory=lambda: Notification())
    mikan: Mikan = Field(default_factory=lambda: Mikan())

    def model_dump(self, *args, by_alias=True, **kwargs):
        return super().model_dump(*args, by_alias=by_alias, **kwargs)
