"""What a decision of the owner still owes outside AutoBangumi.

A row is written in the turn that decides, before anything is sent, and
deleted in the turn that saw it done. What PikPak still owes is a
``ledger_op`` or an ``unwanted`` ``download_attempt`` instead.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Enum, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

_NOW = text("(strftime('%Y-%m-%d %H:%M:%f','now'))")


class DownloaderRemoval(Base):
    """A torrent qBittorrent still has to delete with its files. Done before
    the same hash is looked up or submitted again. For some minutes after
    ``created_at`` a torrent qBittorrent does not hold may still arrive
    (``FETCH_GRACE``, ``services/download_removal.py``): it is never before
    the torrent was sent, unless qBittorrent was seen holding it."""

    __tablename__ = "downloader_removal"

    info_hash: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=_NOW)


class MikanWanted(str, enum.Enum):
    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"


class MikanCommand(Base):
    """A subscribe or unsubscribe the owner asked for, until its local half
    is done."""

    __tablename__ = "mikan_command"
    __table_args__ = ({"sqlite_autoincrement": True},)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    login_id: Mapped[str] = mapped_column(String, nullable=False)
    """The login it was asked under (random, new with every login the owner
    makes): never finished under another."""
    mikan_bangumi_id: Mapped[int] = mapped_column(Integer, nullable=False)
    mikan_subgroup_id: Mapped[Optional[int]] = mapped_column(Integer)
    """None: the whole show."""
    wanted: Mapped[MikanWanted] = mapped_column(
        Enum(MikanWanted, name="mikan_wanted", create_constraint=True,
             values_callable=lambda e: [x.value for x in e]),
        nullable=False,
    )
    local: Mapped[str] = mapped_column(String, nullable=False)
    """JSON: what to do here once Mikan has it, with the identity and version
    of each card the owner saw."""
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=_NOW)
