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
    """A torrent qBittorrent has to delete, and the files the owner decided
    about (``services/download_removal.py``). Done before the same hash is
    looked up or submitted again. The row goes once the torrent and these
    files read gone, or once the torrent came for a row that wants it again:
    while that one is on its way, nothing is deleted."""

    __tablename__ = "downloader_removal"

    info_hash: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    """What the owner knows it by."""
    folders: Mapped[str] = mapped_column(String, nullable=False)
    """JSON: where AutoBangumi put it. A torrent of this hash in none of them
    and not in AutoBangumi's category is the owner's own."""
    may_arrive_until: Mapped[Optional[datetime]] = mapped_column(DateTime)
    """Until then a torrent qBittorrent does not hold may still come. None:
    qBittorrent was seen holding it."""
    files: Mapped[Optional[str]] = mapped_column(String)
    """JSON: the full path of each of its files, written before the first
    delete. None: qBittorrent was not seen holding it yet."""
    left_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    """Since then qBittorrent has the torrent no more while ``files`` are
    still on the disk: nothing but the owner can delete them, and the row
    holds no download back."""


class MikanWanted(str, enum.Enum):
    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"


class MikanCommandState(str, enum.Enum):
    ASKED = "asked"
    """Its local half is still owed, and Mikan has not said it did it."""
    ON_MIKAN = "on_mikan"
    """Mikan said it did it. Its local half is still owed."""
    IN_FORCE = "in_force"
    """The local half is done. An older opposite request may still arrive at
    Mikan, so Mikan is read once more after that."""
    OVER = "over"
    """Finished, or a newer one took its place. What Mikan did, or may still
    do, with its request matters to a newer one only."""


class MikanCommand(Base):
    """A subscribe or unsubscribe the owner asked for, until its local half
    is done and no request of it can arrive at Mikan any more."""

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
    state: Mapped[MikanCommandState] = mapped_column(
        Enum(MikanCommandState, name="mikan_command_state", create_constraint=True,
             values_callable=lambda e: [x.value for x in e]),
        nullable=False, default=MikanCommandState.ASKED, server_default=MikanCommandState.ASKED.value,
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    """When its last request was about to be sent, while Mikan has not
    answered it: it may arrive for ``NEVER_DONE_AFTER``
    (``services/subscription.py``). None: no request of it is under way."""
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=_NOW)
