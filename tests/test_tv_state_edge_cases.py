"""Tests for TV replies that are late, partial, malformed or missing."""

import json
from contextlib import asynccontextmanager

import pytest
from aiohttp import web

from tv_cast import tv_state

SCREEN = "<service><additionalData><screenId>s1</screenId></additionalData></service>"
NOW_PLAYING = {"videoId": "vid1", "currentTime": "5", "duration": "60", "state": "1"}


@asynccontextmanager
async def serve(*routes):
    app = web.Application()
    app.router.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield runner.addresses[0][1]
    finally:
        await runner.cleanup()


def chunk(*events):
    payload = json.dumps([[i, e] for i, e in enumerate(events)])
    return f"{len(payload)}\n{payload}\n"


class FakeYouTube:
    """DIAL + Lounge + Samsung REST server with switchable behaviour."""

    def __init__(self, *, join=None, stream=None, running=True):
        self.join = [["c", "SID"], ["S", "GS"]] if join is None else join
        self.stream = stream
        self.running = running
        self.token = {"screens": [{"loungeToken": "t"}]}
        self.commands = []
        self.launch_status = 200

    async def dial(self, request):
        return web.Response(text=SCREEN if self.running else "<service/>")

    async def launch(self, request):
        self.running = self.launch_status == 200
        return web.Response(status=self.launch_status)

    async def get_token(self, request):
        return web.json_response(self.token)

    async def bind(self, request):
        form = await request.post()
        if "req0__sc" in form:
            self.commands.append(form["req0__sc"])
            return web.Response()
        return web.Response(text=chunk(*self.join))

    async def listen(self, request):
        return web.Response(text=self.stream or "")

    async def oembed(self, request):
        return web.Response(status=404)

    def routes(self):
        return (
            web.get("/ws/apps/YouTube", self.dial),
            web.post("/ws/apps/YouTube", self.launch),
            web.post("/api/v2/applications/{id}", self.launch),
            web.post("/pairing/get_lounge_token_batch", self.get_token),
            web.post("/bc/bind", self.bind),
            web.get("/bc/bind", self.listen),
            web.get("/oembed", self.oembed),
        )


async def query(tv):
    async with serve(*tv.routes()) as port:
        base = f"http://127.0.0.1:{port}"
        return await tv_state.get_youtube_now_playing(
            "127.0.0.1", dial_port=port, lounge_base=base, oembed_base=f"{base}/oembed"
        )


async def play(tv, **kwargs):
    async with serve(*tv.routes()) as port:
        base = f"http://127.0.0.1:{port}"
        return await tv_state.play_youtube_on_tv(
            "127.0.0.1",
            "vid1",
            api_port=port,
            dial_port=port,
            lounge_base=base,
            oembed_base=f"{base}/oembed",
            **kwargs,
        )


# --- YouTube ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "stream",
    [
        chunk(["nowPlaying", NOW_PLAYING]),
        json.dumps([1, ["nowPlaying", NOW_PLAYING]]) + "\n",
    ],
    ids=["length-prefixed", "line-json"],
)
async def test_now_playing_from_live_stream(stream):
    tv = FakeYouTube(stream=stream)
    yt = await query(tv)
    assert yt is not None
    assert (yt.video_id, yt.current_time, yt.state_label) == ("vid1", 5.0, "playing")
    assert yt.title is None  # oEmbed was unavailable
    assert tv.commands == ["getNowPlaying"]


async def test_now_playing_keeps_known_video_when_stream_breaks():
    """A stream line over aiohttp's limit raises; the video ID is still useful."""
    join = [
        ["c", "SID"],
        ["S", "GS"],
        ["playlistModified", {"videoId": "vid1", "listId": "L"}],
    ]
    yt = await query(FakeYouTube(join=join, stream="x" * 2_000_000))
    assert yt is not None
    assert (yt.video_id, yt.list_id) == ("vid1", "L")


@pytest.mark.parametrize(
    "token", [{}, [], {"screens": []}, {"screens": ["x"]}, {"screens": [{}]}]
)
async def test_lounge_rejects_bad_token_replies(token):
    tv = FakeYouTube()
    tv.token = token
    assert await query(tv) is None
    assert await play(tv) is False


async def test_now_playing_without_video_or_session():
    assert await query(FakeYouTube(running=False)) is None
    assert await query(FakeYouTube(join=[])) is None
    assert await play(FakeYouTube(join=[["c", "SID"]])) is False


async def test_play_youtube_launches_app_when_closed():
    tv = FakeYouTube(running=False)
    assert await play(tv) is True
    assert tv.commands == ["setPlaylist"]

    tv = FakeYouTube(running=False)
    tv.launch_status = 500
    assert await play(tv) is False


def test_lounge_parser_stops_on_malformed_lengths():
    good = chunk(["a", 1])
    assert tv_state._parse_lounge_chunks(good + "-5\nxxxxxxxx\n") == [("a", [1])]
    assert tv_state._parse_lounge_chunks("abc\n[]") == []
    assert tv_state._parse_lounge_chunks("12") == []
    assert tv_state._parse_lounge_chunks("3\n{x}\n2\n{}\n7\n[1,[2]]") == []


# --- pairing and app launch --------------------------------------------------------


def ws_route(*replies, close=True):
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        for reply in replies:
            if isinstance(reply, bytes):
                await ws.send_bytes(reply)
            else:
                await ws.send_str(
                    reply if isinstance(reply, str) else json.dumps(reply)
                )
        if close:
            await ws.close()
        else:
            async for _ in ws:
                pass
        return ws

    return web.get("/api/v2/channels/samsung.remote.control", handler)


CONNECT = {"event": "ms.channel.connect", "data": {"token": 123}}


async def pair(*replies, **kwargs):
    async with serve(ws_route(*replies, close=kwargs.pop("close", True))) as port:
        return await tv_state.pair_and_fetch_installed_apps(
            "127.0.0.1", scheme="ws", ws_port=port, **kwargs
        )


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        "[1]",
        b"binary",
        {"event": "ed.installedApp.get", "data": "unsupported"},
        {"event": "ed.installedApp.get", "data": {"data": ["x", {"appId": "1"}]}},
    ],
)
async def test_pairing_token_survives_odd_app_list_replies(reply):
    """Losing the token would make the user approve pairing on the TV again."""
    assert await pair(CONNECT, reply) == ("123", {})


async def test_pairing_failures():
    with pytest.raises(PermissionError):
        await pair("junk", b"binary", {"event": "ms.channel.unauthorized"})
    with pytest.raises(RuntimeError, match="before pairing completed"):
        await pair()
    with pytest.raises(TimeoutError, match="pairing approval"):
        await pair(close=False, pair_timeout=0.2)


@pytest.mark.parametrize("first", ["junk", b"binary", {"event": "ms.error"}])
async def test_launch_needs_a_connect_event(first):
    async with serve(ws_route(first)) as port:
        assert not await tv_state._launch_app_via_ws(
            "127.0.0.1", "1", "tok", scheme="ws", ws_port=port
        )
    assert not await tv_state._launch_app_via_ws(
        "127.0.0.1", "1", "tok", scheme="ws", ws_port=port
    )


# --- restore and formatting ----------------------------------------------------------


class Transport:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def action(self, name):
        transport = self

        class Action:
            async def async_call(self, **kwargs):
                transport.calls.append((name, kwargs.get("CurrentURI")))
                if transport.fail:
                    raise RuntimeError("rejected")
                return {
                    "GetTransportInfo": {"CurrentTransportState": "PLAYING"},
                    "GetMediaInfo": {
                        "CurrentURI": "http://nas/a.mkv",
                        "CurrentURIMetaData": "<d><title> Film </title></d>",
                    },
                }.get(name, {})

        return Action()


async def test_dlna_stream_is_captured_and_restored():
    async with serve() as port:  # No Samsung API: a generic DLNA renderer
        snapshot = await tv_state.get_tv_state(
            "127.0.0.1", Transport(), api_port=port, apps={"1": "App"}
        )
    assert (snapshot.dlna_state, snapshot.dlna_title) == ("PLAYING", "Film")

    transport = Transport()
    assert await tv_state.restore_tv_state(snapshot, transport) is True
    assert transport.calls == [
        ("SetAVTransportURI", "http://nas/a.mkv"),
        ("Play", None),
    ]
    assert await tv_state.restore_tv_state(snapshot, Transport(fail=True)) is False
    assert await tv_state.restore_tv_state(snapshot) is False
    assert await tv_state.restore_tv_state(None) is False


async def test_restore_resumes_youtube_only_if_it_was_playing(monkeypatch):
    resumed = []

    async def resume(ip, yt):
        resumed.append(yt.video_id)
        return True

    monkeypatch.setattr(tv_state, "resume_youtube_via_lounge", resume)
    async with serve(*FakeYouTube().routes()) as port:
        for state in ("2", "1"):
            snapshot = tv_state.TVStateSnapshot(
                device_ip="127.0.0.1",
                visible_app_id=tv_state.YOUTUBE_APP_ID,
                youtube=tv_state.YouTubeNowPlaying("vid1", state=state),
            )
            assert await tv_state.restore_tv_state(snapshot, api_port=port) is True
    assert resumed == ["vid1"]


def test_format_tv_state_shows_everything():
    text = tv_state.format_tv_state(
        tv_state.TVStateSnapshot(
            device_ip="10.0.0.5",
            power_state="on",
            model_name="QN90",
            visible_app_id=tv_state.YOUTUBE_APP_ID,
            visible_app_name="YouTube",
            running_apps=[(tv_state.YOUTUBE_APP_ID, "YouTube"), ("2", "Plex")],
            dlna_state="STOPPED",
            dlna_title="Film",
            youtube=tv_state.YouTubeNowPlaying(
                "vid1", "Song", "Band", current_time=65, duration=3725, state="2"
            ),
        )
    )
    for expected in (
        "QN90 (10.0.0.5)",
        "Power: on",
        "YouTube video: Song — Band",
        "paused (1:05 / 1:02:05)",
        "watch?v=vid1",
        "Background apps: Plex",
        "DLNA state: STOPPED (Film)",
    ):
        assert expected in text
    assert "none detected" in tv_state.format_tv_state(
        tv_state.TVStateSnapshot(device_ip="10.0.0.5")
    )
    assert tv_state._format_mmss(None) == "?"
    assert tv_state._extract_didl_title("<broken") is None


async def test_app_probe_ignores_bad_replies():
    async def reply(request):
        if request.match_info["id"] == "list":
            return web.json_response([])
        return web.Response(text="oops")

    async with serve(web.get("/api/v2/applications/{id}", reply)) as port:
        catalog = {"list": "A", "text": "B"}
        assert (
            await tv_state.discover_installed_apps_via_rest(
                "127.0.0.1", api_port=port, catalog=catalog
            )
            == []
        )
