"""A series deleted while another request edits it gives that edit a 404."""

from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.util.concurrency import await_only

from module.database.engine import engine
from tests.shown_helpers import http_cards
from tests.test_e2e.conftest import add_non_aggregate_rss


@pytest.mark.parametrize(
    "body", [{"poster_url": "/test-poster.jpg"}, {"canonical_title": "Renamed Series"}]
)
def test_edit_returns_404_when_the_series_is_deleted_after_its_commit(
    authed_client, body
):
    """Issue 13 item 12."""
    client, mock_dl, token = authed_client
    assert add_non_aggregate_rss(client).status_code == 200
    series_id = client.get("/api/v1/series/").json()["items"][0]["id"]

    shown = http_cards(client, 1)
    deletes: list[int] = []
    series_reads = 0
    triggered = False

    async def delete():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", cookies={"token": token}
        ) as writer:
            result = await writer.request("DELETE", "/api/v1/bangumi/delete/1", json={"shown": shown})
            deletes.append(result.status_code)

    def before_second_series_read(conn, cursor, statement, *_):
        nonlocal series_reads, triggered
        if "FROM series" in statement:
            series_reads += 1
        if not triggered and series_reads == 2:
            triggered = True
            await_only(delete())

    event.listen(engine.sync_engine, "before_cursor_execute", before_second_series_read)
    try:
        with patch("module.api.v1.series.create_downloader", return_value=mock_dl):
            edited = client.patch(f"/api/v1/series/{series_id}", json=body)
    finally:
        event.remove(
            engine.sync_engine, "before_cursor_execute", before_second_series_read
        )

    assert deletes == [200]
    assert edited.status_code == 404, edited.text
    assert client.get(f"/api/v1/series/{series_id}").status_code == 404
