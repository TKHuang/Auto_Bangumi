"""Which downloads go through the file ledger, and its services for one tick.

With PikPak (``downloader.type``) every new download goes to the inbox
(``InboxService.submit``) and is placed by ``TidyService``; the renamer,
version swaps and ``download_submit``'s ``add_torrents`` no longer touch
PikPak files. qBittorrent keeps the paths it had.

The inbox must be beside the library (``domain/inbox_paths.py``): a
configured ``downloader.inbox_path`` in or holding ``downloader.path``
raises ``InboxPathError`` here, and nothing is submitted or placed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from module.conf import Config
    from module.services.downloader.cloud_drive import CloudDrive
    from module.services.inbox import InboxService
    from module.services.tidy import TidyService

logger = logging.getLogger(__name__)


def ledger_enabled(config: Config) -> bool:
    """Whether downloads go through the inbox and the file ledger."""
    return config.downloader.type.lower() == "pikpak"


def ledger_drive(config: Config) -> CloudDrive:
    """The PikPak drive of the configured account. It shares the login of
    every ``PikPakSession`` in the process (the token file)."""
    from module.services.downloader.pikpak.drive import PikPakDrive, pikpak_account_key
    from module.services.downloader.pikpak.session import PikPakSession

    username = config.downloader.username
    return PikPakDrive(PikPakSession(username, config.downloader.password), pikpak_account_key(username))


def inbox_service(session: AsyncSession, config: Config, drive: CloudDrive | None = None) -> InboxService:
    """Raises ``InboxPathError`` for an inbox that is not beside the library."""
    from module.services.inbox import InboxService

    return InboxService(session, drive or ledger_drive(config), library_path=config.downloader.path,
                        inbox=config.downloader.inbox_path)


def tidy_service(session: AsyncSession, config: Config, drive: CloudDrive | None = None) -> TidyService:
    from module.services.tidy import TidyService

    return TidyService(session, drive or ledger_drive(config), library_path=config.downloader.path,
                       inbox=config.downloader.inbox_path)


async def ledger_tick(session: AsyncSession, config: Config, drive: CloudDrive | None = None) -> None:
    """One pass of the ledger, as the rename job runs it for PikPak: finish
    interrupted submits and move downloads on (``InboxService.run_once``),
    run ops a crash left (``recover_running_ops``), tidy complete attempts,
    take a few files the owner kept over a discarded download as their
    episodes' official videos (``NameHolders.run_once``), read what a few
    downloads given up left behind (``InboxLeftovers.look_over``), then trash a
    few empty inbox folders of finished attempts (``clean_inbox_folders``) and
    the empty Season folders relocates left (``clean_old_folders``). Each
    part runs even when one before it failed. The owner is told last what
    this pass left waiting for them (``HoldNotices``)."""
    from module.services.inbox_leftovers import InboxLeftovers
    from module.services.ledger_holds import HoldNotices
    from module.services.name_holder import NameHolders
    from module.services.relocate import clean_old_folders

    drive = drive or ledger_drive(config)
    inbox = inbox_service(session, config, drive)
    tidy = tidy_service(session, config, drive)
    holders = NameHolders(session, drive, library_path=tidy.executor.library)
    leftovers = InboxLeftovers(session, tidy.ops, inbox)
    notices = HoldNotices(session, config, drive.account_key)
    for name, step in (("waiting items", notices.remember),
                       ("inbox", inbox.run_once), ("recovery", tidy.executor.recover_running_ops),
                       ("tidy", tidy.run_once), ("kept files", holders.run_once),
                       ("leftovers", leftovers.look_over), ("cleanup", inbox.clean_inbox_folders),
                       ("old folders", lambda: clean_old_folders(session, drive,
                                                                 library_path=config.downloader.path)),
                       ("notices", notices.send_new)):
        try:
            await step()
        except Exception as e:
            await session.rollback()
            logger.exception("[ledger] the %s pass failed: %s", name, e)
