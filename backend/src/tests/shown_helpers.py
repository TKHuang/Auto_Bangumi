"""What a page that was just loaded shows (``services/shown.py``): the
``Shown`` a test sends with a change when the page is meant to be current."""
from module.services.shown import FeedChange, Shown, shown_now


async def shown_of(session, *, feeds=(), cards=(), change: FeedChange = "delete") -> Shown:
    shown = await shown_now(session, feeds=feeds, cards=cards, change=change)
    await session.commit()
    return shown


def http_cards(client, *ids) -> dict:
    """The ``shown`` of cards as the bangumi list showed them."""
    cards = {}
    for i in ids:
        resp = client.get(f"/api/v1/bangumi/get/{i}")
        if resp.status_code == 200:
            cards[str(i)] = resp.json()["version"]
    return {"cards": cards}


def http_feeds(client, *ids, change: FeedChange = "delete") -> dict:
    """The ``shown`` of feeds as a delete or recreate dialog showed them."""
    query = "&".join(f"rss_id={i}" for i in ids)
    return client.get(f"/api/v1/rss/targets?{query}&change={change}").json()["shown"]


def _flag(file) -> str:
    return "true" if file else "false"


def disable_card(client, bangumi_id, file=False):
    """``DELETE /bangumi/disable/{id}`` as the card menu sends it."""
    return client.request(
        "DELETE", f"/api/v1/bangumi/disable/{bangumi_id}?file={_flag(file)}",
        json={"shown": http_cards(client, bangumi_id)},
    )


def delete_card(client, bangumi_id, file=False):
    """``DELETE /bangumi/delete/{id}`` as the card menu sends it."""
    return client.request(
        "DELETE", f"/api/v1/bangumi/delete/{bangumi_id}?file={_flag(file)}",
        json={"shown": http_cards(client, bangumi_id)},
    )


def disable_cards(client, ids, file=False):
    return client.request(
        "DELETE", f"/api/v1/bangumi/disable?file={_flag(file)}",
        json={"bangumi_id": list(ids), "shown": http_cards(client, *ids)},
    )


def delete_cards(client, ids, file=False):
    return client.request(
        "DELETE", f"/api/v1/bangumi/delete?file={_flag(file)}",
        json={"bangumi_id": list(ids), "shown": http_cards(client, *ids)},
    )


def delete_feed(client, rss_id, file=False):
    """``DELETE /rss/delete/{id}`` after the dialog listed what it deletes."""
    return client.request(
        "DELETE", f"/api/v1/rss/delete/{rss_id}?file={_flag(file)}",
        json={"shown": http_feeds(client, rss_id)},
    )


def delete_feeds(client, ids, file=False):
    return client.post(
        f"/api/v1/rss/delete/many?file={_flag(file)}",
        json={"rss_ids": list(ids), "shown": http_feeds(client, *ids)},
    )


async def unsub_shown(session, bangumi_id: int):
    """What the unsubscribe dialog of a card shows (None for no card)."""
    from module.services.subscription import unsubscribe_shown

    shown = await unsubscribe_shown(session, bangumi_id)
    await session.commit()
    return shown


async def mikan_shown(session, mikan_bangumi_id: int, subgroup_id) -> Shown:
    """A subgroup's ``ab_shown`` on the Mikan page."""
    from module.services.subscription import mikan_unsubscribe_cards

    return await shown_of(session, cards=await mikan_unsubscribe_cards(session, mikan_bangumi_id, subgroup_id))


async def season_shown(session, data) -> Shown:
    """What a subscribe of ``data`` shows: the feed it names (by id, else
    by URL) with its cards, or nothing for a feed not saved yet."""
    from module.repositories.rss import RSSRepository

    repo = RSSRepository(session)
    feed = await repo.get_by_id(data.rss_id) if data.rss_id else None
    if feed is None:
        feed = next((f for f in await repo.get_all() if f.url == data.rss_link), None)
    if feed is None:
        await session.commit()
        return Shown()
    return await shown_of(session, feeds=[feed.id], change="recreate")


async def page_choice(session, rss_id: int):
    """The ``FeedChoice`` of a recreate preview loaded now."""
    from module.concurrency.mutation import serialized
    from module.services.collector import FeedChoice

    async with serialized(session):
        choice = await FeedChoice.take(
            session, rss_id, None, await shown_now(session, feeds=[rss_id], change="recreate"),
        )
        await session.commit()
    return choice
