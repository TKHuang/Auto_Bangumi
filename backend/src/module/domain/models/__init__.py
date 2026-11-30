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
from .merge_history import BangumiMergeHistory
from .mikan_ref import MikanEpisodeRef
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
    "EpisodeSlot",
    "MemberFileState",
    "MikanEpisodeRef",
    "PendingTorrentEnrichment",
    "RenameStatus",
    "SlotMember",
    "SwapStep",
    "SwapTrigger",
    "Torrent",
    "TorrentState",
    "RSSItem",
    "Series",
    "User",
    "VersionSwap",
]
