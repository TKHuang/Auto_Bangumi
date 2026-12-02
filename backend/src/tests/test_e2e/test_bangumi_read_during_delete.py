"""A bangumi deleted while another request reads it never makes the read fail."""

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.util.concurrency import await_only

from module.database.engine import engine
from tests.shown_helpers import http_cards
from tests.test_e2e.conftest import add_non_aggregate_rss


@pytest.mark.parametrize("read_url", ["/get/all", "/get/1"])
def test_read_survives_delete_committed_mid_request(authed_client, read_url):
    client, _, token = authed_client
    assert add_non_aggregate_rss(client).status_code == 200
    assert client.get("/api/v1/bangumi/get/1").status_code == 200

    shown = http_cards(client, 1)
    deletes: list[int] = []
    triggered = False

    async def delete():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", cookies={"token": token}
        ) as writer:
            result = await writer.request("DELETE", "/api/v1/bangumi/delete/1", json={"shown": shown})
            deletes.append(result.status_code)

    def after_bangumi_read(conn, cursor, statement, *_):
        nonlocal triggered
        if not triggered and "FROM bangumi" in statement:
            triggered = True
            await_only(delete())

    event.listen(engine.sync_engine, "after_cursor_execute", after_bangumi_read)
    try:
        fetched = client.get("/api/v1/bangumi" + read_url)
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", after_bangumi_read)

    assert deletes == [200]
    assert fetched.status_code == 200, fetched.text
    assert client.get("/api/v1/bangumi/get/1").status_code == 404
