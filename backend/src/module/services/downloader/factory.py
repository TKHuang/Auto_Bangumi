"""Factory for creating downloader instances based on configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from .interface import DownloaderProtocol, DownloaderUnsupported, PathDownloaderProtocol

if TYPE_CHECKING:
    from module.conf import Config


def create_downloader(config: Config) -> DownloaderProtocol:
    """Create a downloader instance based on configuration.

    A new instance is created per call. PikPak instances share one login
    through the token file on disk.

    Args:
        config: Application configuration containing downloader settings.

    Returns:
        A downloader instance implementing DownloaderProtocol.

    Raises:
        ValueError: If downloader type is not supported.
    """
    downloader_type = config.downloader.type.lower()

    if downloader_type == "qbittorrent":
        from module.services.downloader.qbittorrent import QBittorrentDownloader

        return QBittorrentDownloader(
            host=config.downloader.host,
            username=config.downloader.username,
            password=config.downloader.password,
            ssl=config.downloader.ssl,
        )
    elif downloader_type == "pikpak":
        from module.services.downloader.pikpak import PikPakDownloader

        return PikPakDownloader(
            username=config.downloader.username,
            password=config.downloader.password,
        )
    else:
        raise ValueError(
            f"Unsupported downloader type: {downloader_type}. "
            f"Supported types: qbittorrent, pikpak"
        )


def path_downloader(downloader: DownloaderProtocol) -> PathDownloaderProtocol:
    """``downloader`` for a caller that adds, renames, moves or removes
    downloads by torrent hash and file path.

    Raises:
        DownloaderUnsupported: for PikPak, whose downloads and files the file
            ledger handles by file ID.
    """
    from module.services.downloader.pikpak import PikPakDownloader

    if isinstance(downloader, PikPakDownloader):
        raise DownloaderUnsupported(
            "PikPak adds, renames, moves and removes nothing by hash or path: the file ledger does, by file ID"
        )
    return cast(PathDownloaderProtocol, downloader)
