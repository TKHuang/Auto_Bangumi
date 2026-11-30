"""Factory for creating downloader instances based on configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .interface import DownloaderCapabilities, DownloaderProtocol

if TYPE_CHECKING:
    from module.conf import Config


def downloader_capabilities(config: Config) -> DownloaderCapabilities:
    """What the configured downloader can do for a version swap, read from
    its class: no client is created and nothing is asked over the network."""
    downloader_type = config.downloader.type.lower()
    if downloader_type == "qbittorrent":
        from module.services.downloader.qbittorrent import QBittorrentDownloader

        return QBittorrentDownloader.capabilities
    if downloader_type == "pikpak":
        from module.services.downloader.pikpak import PikPakDownloader

        return PikPakDownloader.capabilities
    raise ValueError(f"Unsupported downloader type: {downloader_type}")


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
