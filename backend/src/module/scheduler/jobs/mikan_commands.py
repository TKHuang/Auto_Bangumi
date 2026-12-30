"""Scheduled job: finish the subscribes and unsubscribes a crash, a lost
answer of Mikan or a held card left open (``services/subscription.py``
``finish_commands``)."""

from __future__ import annotations

from module.database.engine import AsyncSessionLocal
from module.mikan.account_client import get_mikan_account
from module.services.subscription import finish_commands


async def mikan_commands_job() -> None:
    async with AsyncSessionLocal() as session:
        await finish_commands(session, get_mikan_account())
