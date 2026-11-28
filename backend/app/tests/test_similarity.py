"""Seed similarity: the ListenBrainz -> Navidrome -> Last.fm ladder.

These tests pin the ordering, because it encodes a real cost trade-off: Labs
answers per recording (one call per seed, cached 7 days) and is the primary
source, Navidrome's `getSimilarSongs2` is local and free but weak, and Last.fm
costs a Navidrome search per candidate so it is last.

The seed's own id must never come back in the result — a "more like this"
playlist that contains the seed again is a bug the caller cannot easily see.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.services.similarity as similarity


def _client(nav_ids=None):
    client = MagicMock()
    client.get_similar_songs2 = AsyncMock(
        return_value=[{"id": i} for i in (nav_ids or [])]
    )
    client.search = AsyncMock(return_value={"searchResult3": {"song": []}})
    return client


@pytest.mark.asyncio
async def test_unknown_source_is_rejected():
    with pytest.raises(ValueError):
        await similarity.similar_track_ids(MagicMock(), _client(), ["s1"], source="deezer")


@pytest.mark.asyncio
async def test_no_seeds_is_an_empty_result():
    out = await similarity.similar_track_ids(MagicMock(), _client(), [])
    assert out.ids == [] and out.source == "none"


@pytest.mark.asyncio
async def test_listenbrainz_wins_when_it_answers(monkeypatch):
    lb = MagicMock()
    monkeypatch.setattr(similarity, "lb_similar_for_track",
                        AsyncMock(return_value=["lb1", "lb2"]))
    client = _client(["nav1"])

    out = await similarity.similar_track_ids(
        MagicMock(), client, ["s1"], source="auto", lb_client=lb,
    )

    assert out.ids == ["lb1", "lb2"]
    assert out.source == "listenbrainz"
    client.get_similar_songs2.assert_not_awaited()


@pytest.mark.asyncio
async def test_navidrome_is_the_fallback(monkeypatch):
    monkeypatch.setattr(similarity, "lb_similar_for_track",
                        AsyncMock(return_value=[]))
    client = _client(["nav1"])

    out = await similarity.similar_track_ids(
        MagicMock(), client, ["s1"], source="auto", lb_client=MagicMock(),
    )

    assert out.ids == ["nav1"]
    assert out.source == "navidrome"


@pytest.mark.asyncio
async def test_lastfm_is_the_last_rung(monkeypatch):
    monkeypatch.setattr(similarity, "lb_similar_for_track",
                        AsyncMock(return_value=[]))
    client = _client([])
    client.search = AsyncMock(return_value={"searchResult3": {"song": [{"id": "lf1"}]}})
    lastfm = MagicMock()
    lastfm.get_similar = AsyncMock(return_value=[
        {"artist": {"#text": "A"}, "name": "T"},
    ])

    out = await similarity.similar_track_ids(
        MagicMock(), client, ["s1"], source="auto",
        lb_client=MagicMock(), lastfm_client=lastfm,
    )

    assert out.ids == ["lf1"]
    assert out.source == "lastfm"


@pytest.mark.asyncio
async def test_seeds_are_never_returned(monkeypatch):
    monkeypatch.setattr(similarity, "lb_similar_for_track",
                        AsyncMock(return_value=["s1", "lb1"]))
    out = await similarity.similar_track_ids(
        MagicMock(), _client(), ["s1"], source="auto", lb_client=MagicMock(),
    )
    assert out.ids == ["lb1"]


@pytest.mark.asyncio
async def test_naidrome_source_alone_does_not_touch_listenbrainz(monkeypatch):
    lb_call = AsyncMock(return_value=["lb1"])
    monkeypatch.setattr(similarity, "lb_similar_for_track", lb_call)

    out = await similarity.similar_track_ids(
        MagicMock(), _client(["nav1"]), ["s1"], source="navidrome",
    )

    assert out.ids == ["nav1"]
    lb_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_labs_client_is_created_unauthenticated_and_closed(monkeypatch):
    """Labs needs no token, which is what makes this work for a user who never
    linked ListenBrainz — but the throwaway client must still be closed."""
    created = []

    class FakeLB:
        def __init__(self, user_token, username):
            created.append((user_token, username))
            self.close = AsyncMock()

    monkeypatch.setattr(similarity, "ListenBrainzClient", FakeLB)
    monkeypatch.setattr(similarity, "lb_similar_for_track",
                        AsyncMock(return_value=[]))

    await similarity.similar_track_ids(MagicMock(), _client([]), ["s1"], source="auto")

    assert created == [("", "")]
