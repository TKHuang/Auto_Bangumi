"""Domain models package."""

from .bangumi import Bangumi
from .base import Base, TimestampMixin, VersionMixin
from .episode_version import (
    EpisodeSlot,
    MemberFileState,
    SlotMember,
    SwapStep,
    SwapTrigger,
    VersionSwap,
)
from .jellyfin import TitleChange
from .ledger import (
    CloudFile,
    DownloadAttempt,
    LedgerOp,
    LedgerStep,
    LegacyBindCandidate,
    ManifestEntry,
    OfficialTarget,
    TorrentManifest,
)
from .merge_history import BangumiMergeHistory
from .mikan_ref import MikanEpisodeRef
from .owed import (
    DownloaderAdd,
    DownloaderRemoval,
    MikanCommand,
    MikanCommandState,
    MikanWanted,
)
from .pending_enrichment import PendingTorrentEnrichment
from .rss import RSSItem
from .series import Series
from .torrent import RenameStatus, Torrent, TorrentState
from .user import User

__all__ = [
    "Base",
    "TimestampMixin",
    "VersionMixin",
    "Bangumi",
    "BangumiMergeHistory",
    "CloudFile",
    "DownloadAttempt",
    "DownloaderAdd",
    "DownloaderRemoval",
    "EpisodeSlot",
    "LedgerOp",
    "LedgerStep",
    "LegacyBindCandidate",
    "ManifestEntry",
    "MemberFileState",
    "MikanCommand",
    "MikanCommandState",
    "MikanEpisodeRef",
    "MikanWanted",
    "OfficialTarget",
    "PendingTorrentEnrichment",
    "RenameStatus",
    "SlotMember",
    "SwapStep",
    "SwapTrigger",
    "TitleChange",
    "Torrent",
    "TorrentManifest",
    "TorrentState",
    "RSSItem",
    "Series",
    "User",
    "VersionSwap",
]
