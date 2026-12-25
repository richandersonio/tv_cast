"""Tests for the playback flow: connecting, stopping, restoring and live streaming."""

import asyncio
import errno
import functools
import logging
import socket
import struct
import sys
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from tv_cast import casting, config

IP = "192.168.4.22"
NETFLIX = casting.TVStateSnapshot(
    device_ip=IP, visible_app_id="3201907018807", visible_app_name="Netflix"
)
YOUTUBE_URL = "https://www.youtube.com/watch?v=yvsoeyqCIU8"


class FakeTransport:
    """Records AVTransport actions; actions listed in ``failing`` raise."""

    def __init__(self, failing=()):
        self.calls = []
        self.failing = set(failing)

    def action(self, name):
        async def async_call(**kwargs):
            self.calls.append(name)
            if name in self.failing:
                raise RuntimeError(f"{name} rejected")
            return {}

        return SimpleNamespace(async_call=async_call)


@pytest.fixture
def tv(tmp_path, monkeypatch):
    """A selected fake TV with a prepared HLS directory and recorded restores."""
    hls = tmp_path / "hls"
    hls.mkdir()
    (hls / "playlist.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    env = SimpleNamespace(
        transport=FakeTransport(), restored=[], hls=hls, foreground=None
    )

    async def get_av_transport(interactive=None):
        return env.transport, "Fake TV"

    async def capture(device, av_transport, restore, app_state=None):
        return NETFLIX if restore else None

    async def get_state(ip, av_transport=None, **kwargs):
        return casting.TVStateSnapshot(device_ip=ip, visible_app_id=env.foreground)

    async def restore(snapshot, **kwargs):
        env.restored.append(snapshot)
        return True

    monkeypatch.setattr(casting, "HTTP_PORT", 0)
    monkeypatch.setattr(casting, "get_local_ip", lambda _target=None: "127.0.0.1")
    monkeypatch.setattr(casting, "get_av_transport", get_av_transport)
    monkeypatch.setattr(casting, "_capture_previous_state", capture)
    monkeypatch.setattr(casting, "get_tv_state", get_state)
    monkeypatch.setattr(casting, "restore_tv_state", restore)
    monkeypatch.setattr(
        casting, "convert_to_hls", lambda path, cancel=None: str(hls / "playlist.m3u8")
    )
    config.set_current_device({"name": "TV", "ip": IP})
    return env


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"data")
    return str(path)


async def _wait_until(predicate, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not predicate():  # noqa: ASYNC110 - polling plain test state
            await asyncio.sleep(0.02)


# --- file casting --------------------------------------------------------------


async def test_cast_plays_for_duration_then_stops_and_restores(tv, video):
    assert await casting.cast_video(video, duration=0.05) is True
    assert tv.transport.calls == ["Stop", "SetAVTransportURI", "Play", "Stop"]
    assert tv.restored == [NETFLIX]
    assert casting._active_playback_control_url is None


async def test_cast_ctrl_c_stops_and_restores(tv, video):
    task = asyncio.create_task(casting.cast_video(video))
    await _wait_until(lambda: "Play" in tv.transport.calls)
    assert casting._active_playback_control_url is not None
    task.cancel()
    assert await task is True
    assert tv.transport.calls[-1] == "Stop"
    assert tv.restored == [NETFLIX]
    assert casting._active_playback_control_url is None


async def test_cast_without_restore_leaves_tv_alone(tv, video):
    assert await casting.cast_video(video, duration=0.05, restore=False) is True
    assert tv.restored == []


async def test_cast_restores_when_tv_rejects_the_stream(tv, video):
    """The initial Stop already interrupted the TV, so a failed load must be undone."""
    tv.transport.failing = {"SetAVTransportURI"}
    assert await casting.cast_video(video, duration=0.05) is False
    assert "Play" not in tv.transport.calls
    assert tv.restored == [NETFLIX]


async def test_failed_cast_does_not_relaunch_app_still_on_screen(tv, video):
    tv.transport.failing = {"SetAVTransportURI"}
    tv.foreground = NETFLIX.visible_app_id
    assert await casting.cast_video(video, duration=0.05) is False
    assert tv.restored == []


async def test_cast_stops_tv_when_play_reply_is_lost(tv, video):
    """The TV may be playing even though the Play call raised."""
    tv.transport.failing = {"Play"}
    assert await casting.cast_video(video, duration=0.05) is False
    assert tv.transport.calls[-2:] == ["Play", "Stop"]
    assert tv.restored == [NETFLIX]


async def test_cast_succeeds_when_tv_already_stopped(tv, video, capsys):
    tv.transport.failing = {"Stop"}
    assert await casting.cast_video(video, duration=0.05) is True
    assert "did not confirm the stop" in capsys.readouterr().out
    assert tv.restored == [NETFLIX]


@pytest.mark.parametrize(
    ("code", "message"),
    [(errno.EADDRINUSE, "already in use"), (errno.EACCES, "Could not start")],
)
async def test_cast_reports_server_start_failure(
    tv, video, monkeypatch, capsys, code, message
):
    def fail(*args):
        raise OSError(code, "nope")

    monkeypatch.setattr(casting, "ReusableThreadingHTTPServer", fail)
    assert await casting.cast_video(video) is False
    assert message in capsys.readouterr().out
    assert tv.transport.calls == []


async def test_cast_reports_missing_file_and_conversion_errors(
    tv, video, monkeypatch, capsys
):
    assert await casting.cast_video("/no/such/file.mp4") is False
    assert "File not found" in capsys.readouterr().out

    def disk_full(path, cancel=None):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(casting, "convert_to_hls", disk_full)
    assert await casting.cast_video(video) is False
    assert "No space left on device" in capsys.readouterr().out


# --- native YouTube fallback -----------------------------------------------------


async def test_restores_app_when_native_and_download_both_fail(tv, monkeypatch):
    """A failed native attempt can leave YouTube open; do not strand the user there."""

    async def app_state(device, restore):
        return NETFLIX

    async def native_fails(ip, video_id, samsung_token=None):
        return False

    monkeypatch.setattr(casting, "_capture_app_state", app_state)
    monkeypatch.setattr(casting, "play_youtube_on_tv", native_fails)
    monkeypatch.setattr(casting, "download_youtube", lambda url, cancel=None: None)

    tv.foreground = "111299001912"
    assert await casting.cast_video(YOUTUBE_URL) is False
    assert tv.restored == [NETFLIX]


async def test_ctrl_c_while_youtube_app_opens_restores(tv, monkeypatch):
    launching = asyncio.Event()
    stopped = []

    async def app_state(device, restore):
        return NETFLIX

    async def slow_launch(ip, video_id, samsung_token=None):
        launching.set()
        await asyncio.sleep(30)

    async def stop(ip):
        stopped.append(ip)
        return False

    monkeypatch.setattr(casting, "_capture_app_state", app_state)
    monkeypatch.setattr(casting, "play_youtube_on_tv", slow_launch)
    monkeypatch.setattr(casting, "stop_youtube_on_tv", stop)

    task = asyncio.create_task(casting.cast_video(YOUTUBE_URL))
    await launching.wait()
    task.cancel()
    await task
    assert stopped == [IP]
    assert tv.restored == [NETFLIX]


# --- state capture ----------------------------------------------------------------


async def test_capture_state_reports_app_and_dlna(monkeypatch, capsys):
    state = casting.TVStateSnapshot(device_ip=IP)

    async def get_state(ip, **kwargs):
        return state

    monkeypatch.setattr(casting, "get_tv_state", get_state)
    device = {"ip": IP, "installed_apps": {"1": "App"}}

    assert await casting._capture_app_state(device, restore=False) is None
    assert await casting._capture_previous_state(device, None, restore=False) is None
    assert await casting._capture_previous_state(device, None, restore=True) is None

    state.dlna_state, state.dlna_uri = "PLAYING", "http://nas/film.mkv"
    assert await casting._capture_previous_state(device, None, restore=True) is state
    assert "Currently playing DLNA: http://nas/film.mkv" in capsys.readouterr().out

    state.visible_app_id, state.visible_app_name = "9", "Plex"
    assert await casting._capture_app_state(device, restore=True) is state
    assert await casting._capture_previous_state(device, None, restore=True) is state
    assert capsys.readouterr().out.count("Currently open: Plex") == 2


async def test_capture_state_ignores_app_from_a_different_tv(monkeypatch):
    async def get_state(ip, **kwargs):
        return casting.TVStateSnapshot(device_ip=ip)

    monkeypatch.setattr(casting, "get_tv_state", get_state)
    result = await casting._capture_previous_state(
        {"ip": "192.168.4.99"}, None, restore=True, app_state=NETFLIX
    )
    assert result is None


# --- live streaming ----------------------------------------------------------------

READY = (
    "open(sys.argv[1],'w').write('#EXTM3U\\n#EXTINF:2,\\na.ts\\n#EXTINF:2,\\nb.ts\\n')"
)


def _encoder(tv, body):
    """A stand-in for ffmpeg: a Python process that writes the live playlist."""
    (tv.hls / "playlist.m3u8").unlink()
    code = f"import sys,time\n{body}"
    return [sys.executable, "-c", code, str(tv.hls / "playlist.m3u8")]


async def test_live_stream_plays_for_duration_then_restores(tv):
    cmd = _encoder(tv, f"{READY}\ntime.sleep(30)")
    assert await casting.cast_live_hls(cmd, str(tv.hls), duration=1) is True
    assert tv.transport.calls == ["Stop", "SetAVTransportURI", "Play", "Stop"]
    assert tv.restored == [NETFLIX]


async def test_live_stream_ctrl_c_stops_encoder_and_restores(tv, monkeypatch):
    processes = []
    real_spawn = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        processes.append(await real_spawn(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(casting.asyncio, "create_subprocess_exec", spawn)
    cmd = _encoder(tv, f"{READY}\ntime.sleep(30)")
    task = asyncio.create_task(casting.cast_live_hls(cmd, str(tv.hls)))
    await _wait_until(lambda: "Play" in tv.transport.calls)
    task.cancel()
    assert await task is True
    assert tv.restored == [NETFLIX]
    assert processes[0].returncode is not None


async def test_live_stream_reports_encoder_crash(tv, capsys):
    """An encoder that dies mid-stream is a failure, not a normal stop."""
    cmd = _encoder(
        tv, f"{READY}\ntime.sleep(1.5)\nsys.stderr.write('encoder boom')\nsys.exit(3)"
    )
    assert await casting.cast_live_hls(cmd, str(tv.hls)) is False
    out = capsys.readouterr().out
    assert "stopped unexpectedly" in out
    assert "encoder boom" in out
    assert tv.restored == [NETFLIX]


async def test_live_stream_startup_failures(tv, capsys):
    cmd = _encoder(tv, "sys.stderr.write('bad filter')\nsys.exit(1)")
    assert await casting.cast_live_hls(cmd, str(tv.hls)) is False
    assert "bad filter" in capsys.readouterr().out

    assert await casting.cast_live_hls(["/no/such/ffmpeg"], str(tv.hls)) is False
    assert "ffmpeg not found" in capsys.readouterr().out

    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert await casting.cast_live_hls(slow, str(tv.hls), startup_timeout=0.3) is False
    assert tv.transport.calls == []  # The TV was never touched


async def test_live_stream_ctrl_c_during_startup(tv):
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    (tv.hls / "playlist.m3u8").unlink()
    task = asyncio.create_task(casting.cast_live_hls(slow, str(tv.hls)))
    await asyncio.sleep(0.3)
    task.cancel()
    assert await task is False
    assert tv.transport.calls == []


async def test_cast_live_rio_builds_assets_and_cleans_up(monkeypatch):
    seen = {}

    async def fake_live(cmd, hls_dir, **kwargs):
        seen.update(cmd=cmd, hls_dir=hls_dir, **kwargs)
        return True

    monkeypatch.setattr(casting, "render_rio_assets", lambda path: None)
    monkeypatch.setattr(casting, "cast_live_hls", fake_live)
    assert await casting.cast_live_rio(duration=5, restore=False) is True
    assert seen["cmd"][0] == "ffmpeg"
    assert (seen["duration"], seen["restore"]) == (5, False)


async def test_casts_need_a_device_and_a_connection(tv, video, monkeypatch, capsys):
    async def unreachable(interactive=None):
        return None, None

    monkeypatch.setattr(casting, "get_av_transport", unreachable)
    assert await casting.cast_video(video) is False
    assert await casting.cast_live_hls(["ffmpeg"], str(tv.hls)) is False
    assert await casting.stop_playback() is False
    assert "Could not connect to TV" in capsys.readouterr().out

    config.set_current_device(None)
    assert await casting.cast_live_hls(["ffmpeg"], str(tv.hls)) is False
    assert await casting.stop_playback() is False


async def test_stop_playback_reports_tv_error(tv, capsys):
    tv.transport.failing = {"Stop"}
    assert await casting.stop_playback() is False
    assert "Stop rejected" in capsys.readouterr().out


# --- connecting --------------------------------------------------------------------


def _upnp_device(service_type="urn:schemas-upnp-org:service:AVTransport:1"):
    service = SimpleNamespace(service_type=service_type, control_url="/ctl")
    return SimpleNamespace(services={"a": service}, friendly_name="Den TV")


@pytest.fixture
def upnp(monkeypatch):
    """Fake UPnP layer: ``devices`` maps description URL to a device or exception."""
    env = SimpleNamespace(devices={}, reachable=True, tried=[])

    class Factory:
        def __init__(self, requester):
            pass

        async def async_create_device(self, location):
            env.tried.append(location)
            result = env.devices.get(location, ConnectionError("refused"))
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(casting, "UpnpFactory", Factory)
    monkeypatch.setattr(
        casting, "check_port", lambda ip, port, timeout: env.reachable or ip != IP
    )
    config.set_current_device({"name": "TV", "ip": IP, "port": 1234})
    return env


async def test_connect_falls_back_and_remembers_working_endpoint(upnp):
    upnp.devices = {
        f"http://{IP}:1234/dmr": TimeoutError(),
        f"http://{IP}:9197/dmr": _upnp_device("RenderingControl"),
        f"http://{IP}:7676/dmr": _upnp_device(),
    }
    service, name = await casting.get_av_transport(interactive=False)
    assert service is not None
    assert name == "Den TV"

    config.load_config()  # Persisted, not just in memory
    saved = config.get_current_device()
    assert saved["location"] == f"http://{IP}:7676/dmr"
    assert saved["control_url"] == f"http://{IP}:7676/ctl"

    upnp.tried.clear()
    await casting.get_av_transport(interactive=False)
    assert upnp.tried == [f"http://{IP}:7676/dmr"]


async def test_connect_failure_messages(upnp, capsys):
    assert await casting.get_av_transport(interactive=False) == (None, None)
    assert "Last error: refused" in capsys.readouterr().out

    upnp.reachable = False
    assert await casting.get_av_transport(interactive=False) == (None, None)
    assert "is not responding" in capsys.readouterr().out

    config.set_current_device(None)
    assert await casting.get_av_transport(interactive=False) == (None, None)


@pytest.mark.parametrize("reachable", [True, False])
async def test_connect_offers_another_tv(upnp, monkeypatch, reachable):
    other = {"name": "Other", "ip": "192.168.4.30", "location": "http://other/dmr"}
    upnp.reachable = reachable
    upnp.devices = {"http://other/dmr": _upnp_device()}

    async def discover(timeout):
        return [{"name": "TV", "ip": IP}, dict(other)]

    monkeypatch.setattr(casting, "discover_dlna_devices", discover)
    monkeypatch.setattr(casting, "prompt_input", lambda prompt: "1")
    service, _ = await casting.get_av_transport(interactive=True)
    assert service is not None
    assert config.get_current_device()["ip"] == other["ip"]


@pytest.mark.parametrize("answer", ["0", "", "9", "abc", EOFError(), None])
async def test_offer_alternatives_keeps_device(monkeypatch, answer):
    async def discover(timeout):
        return [] if answer is None else [{"name": "Other", "ip": "192.168.4.30"}]

    def prompt(_text):
        if isinstance(answer, Exception):
            raise answer
        return answer

    config.set_current_device({"name": "TV", "ip": IP})
    monkeypatch.setattr(casting, "discover_dlna_devices", discover)
    monkeypatch.setattr(casting, "prompt_input", prompt)
    assert await casting._scan_and_offer_alternatives(IP, "TV") is False
    assert config.get_current_device()["ip"] == IP


async def test_offer_alternatives_survives_scan_error(monkeypatch, capsys):
    async def discover(timeout):
        raise RuntimeError("no network")

    monkeypatch.setattr(casting, "discover_dlna_devices", discover)
    assert await casting._scan_and_offer_alternatives(IP, "TV") is False
    assert "Scan failed: no network" in capsys.readouterr().out


# --- HTTP server ---------------------------------------------------------------------


def test_server_survives_dropped_connections_and_bad_paths(tmp_path, capfd, caplog):
    (tmp_path / "big.ts").write_bytes(b"x" * 20_000_000)
    outside = tmp_path.parent / "outside.ts"
    outside.write_bytes(b"secret")
    (tmp_path / "link.ts").symlink_to(outside)

    handler = functools.partial(casting.QuietHandler, directory=str(tmp_path))
    server = casting.ReusableThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    dropped = threading.Event()
    real_handle_error = server.handle_error

    def handle_error(*args):
        real_handle_error(*args)
        dropped.set()

    server.handle_error = handle_error
    try:
        with socket.create_connection(server.server_address) as client:
            client.sendall(b"GET /big.ts HTTP/1.0\r\n\r\n")
            client.recv(100)
            client.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
        assert dropped.wait(3.0)

        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path, status in (("/%00.ts", 400), ("/link.ts", 403)):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(base + path)
            assert exc_info.value.code == status
            exc_info.value.close()
    finally:
        server.shutdown()
        server.server_close()
    assert "Traceback" not in capfd.readouterr().err


def test_cleanup_on_exit_ignores_unreachable_tv(monkeypatch, caplog):
    def fail(req, timeout):
        raise OSError("unreachable")

    monkeypatch.setattr(casting.urllib.request, "urlopen", fail)
    casting._active_playback_control_url = "http://192.168.4.22:9197/ctl"
    with caplog.at_level(logging.DEBUG):
        casting.cleanup_on_exit()
    assert casting._active_playback_control_url is None
