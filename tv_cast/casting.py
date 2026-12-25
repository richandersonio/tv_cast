"""Video casting to Samsung TVs via DLNA."""

import asyncio
import contextlib
import errno
import functools
import html
import http.server
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urljoin, urlparse

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client_factory import UpnpFactory

from .config import (
    HTTP_PORT,
    get_current_device,
    save_config,
    save_discovered_devices,
    set_current_device,
)
from .conversion import convert_to_hls
from .discovery import discover_dlna_devices
from .rio import build_dancing_rio_live_hls_cmd, render_rio_assets
from .tv_state import (
    TVStateSnapshot,
    get_tv_state,
    play_youtube_on_tv,
    restore_tv_state,
    stop_youtube_on_tv,
)
from .utils import (
    check_port,
    extract_youtube_video_id,
    format_host_for_url,
    get_local_ip,
    is_youtube_url,
    prompt_input,
)
from .youtube import download_youtube

logger = logging.getLogger(__name__)

_ALLOWED_HLS_EXTENSIONS = frozenset({".m3u8", ".ts"})
_active_playback_control_url: str | None = None


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP handler that serves only HLS files from its configured directory."""

    extensions_map: dict[str, str] = {  # noqa: RUF012 - mirrors the base-class attribute
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".m3u8": "application/vnd.apple.mpegurl",
        ".ts": "video/MP2T",
    }

    def log_message(self, format: str, *args: Any) -> None:
        if args:
            print(f"   📥 TV: {args[0]}")

    def end_headers(self) -> None:
        # SimpleHTTPRequestHandler does not implement HTTP Range / 206 responses.
        self.send_header("Accept-Ranges", "none")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def list_directory(self, path: str | os.PathLike[str]) -> None:
        self.send_error(403, "Directory listing not allowed")
        return None

    def send_head(self):
        root = os.path.realpath(self.directory)
        try:
            real_path = os.path.realpath(self.translate_path(self.path))
        except ValueError:  # e.g. an encoded null byte
            self.send_error(400, "Bad path")
            return None

        if os.path.commonpath([root, real_path]) != root:
            self.send_error(403, "Forbidden")
            return None

        if os.path.isdir(real_path):
            self.send_error(403, "Directory listing not allowed")
            return None

        _, ext = os.path.splitext(real_path.lower())
        if ext not in _ALLOWED_HLS_EXTENSIONS:
            self.send_error(403, "Forbidden")
            return None

        return super().send_head()


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    """Multi-threaded HTTP server with immediate socket reuse."""

    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # TVs routinely drop connections mid-segment when seeking or stopping.
        if isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            logger.debug("TV closed a stream connection early", exc_info=True)
            return
        super().handle_error(request, client_address)


def _uncancel_current_task() -> None:
    """Clear cancellation state on the current asyncio task after deliberately handling cancellation."""
    task = asyncio.current_task()
    if task is not None:
        task.uncancel()


def _resolve_control_url(device: dict[str, Any]) -> str:
    """Determine the AVTransport SOAP control URL for a device."""
    saved_control_url = device.get("control_url")
    if saved_control_url:
        return str(saved_control_url)

    location = device.get("location")
    if not location:
        host = format_host_for_url(device["ip"])
        port = device.get("port", 9197)
        location = f"http://{host}:{port}/dmr"

    parsed = urlparse(location)
    scheme = parsed.scheme or "http"
    default_port = 443 if scheme == "https" else 80
    port = parsed.port or default_port
    host = format_host_for_url(parsed.hostname or "")
    return f"{scheme}://{host}:{port}/upnp/control/AVTransport1"


def _is_interactive(interactive: bool | None) -> bool:
    if interactive is not None:
        return interactive
    return sys.stdin.isatty()


async def get_av_transport(
    interactive: bool | None = None,
    max_attempts: int = 2,
) -> tuple[Any | None, str | None]:
    """Connect to selected device and get AVTransport service."""
    allow_prompt = _is_interactive(interactive)

    for attempt in range(max(1, max_attempts)):
        current_device = get_current_device()

        if not current_device:
            print("❌ No device selected. Use 'd' to select a device.")
            return None, None

        ip = current_device["ip"]
        device_name = current_device.get("name", ip)

        print(f"   Checking if {ip} is reachable...")

        test_ports = [9197, 8001, 8002, 7676, 7678, 80]
        saved_port = current_device.get("port")
        if isinstance(saved_port, int) and saved_port not in test_ports:
            test_ports.insert(0, saved_port)

        port_checks = await asyncio.gather(
            *(asyncio.to_thread(check_port, ip, port, 1.0) for port in test_ports)
        )
        reachable = any(port_checks)

        if not reachable:
            print(f"\n⚠️  Device '{device_name}' at {ip} is not responding.")
            print("   Possible causes:")
            print("   • TV is turned off or in deep standby")
            print("   • TV's IP address may have changed")

            if allow_prompt and attempt + 1 < max_attempts:
                switched = await _scan_and_offer_alternatives(ip, device_name)
                if switched:
                    print("\n📺 Connecting to new device...")
                    continue
            return None, None

        requester = AiohttpRequester()
        factory = UpnpFactory(requester)

        locations_to_try = []

        saved_location = current_device.get("location")
        if saved_location:
            locations_to_try.append(saved_location)

        port = current_device.get("port", 9197)
        url_host = format_host_for_url(ip)
        common_endpoints = [
            f"http://{url_host}:{port}/dmr",
            f"http://{url_host}:9197/dmr",
            f"http://{url_host}:9197/dmr/SamsungMRDesc.xml",
            f"http://{url_host}:7676/dmr",
            f"http://{url_host}:7678/dmr",
        ]

        for endpoint in common_endpoints:
            if endpoint not in locations_to_try:
                locations_to_try.append(endpoint)

        last_error = None
        for location in locations_to_try:
            try:
                device = await asyncio.wait_for(
                    factory.async_create_device(location),
                    timeout=10.0,
                )

                for service in device.services.values():
                    if "AVTransport" in service.service_type:
                        changed = False
                        if location != saved_location:
                            current_device["location"] = location
                            changed = True
                        raw_control_url = getattr(service, "control_url", None)
                        if raw_control_url:
                            resolved_control = urljoin(location, raw_control_url)
                            if current_device.get("control_url") != resolved_control:
                                current_device["control_url"] = resolved_control
                                changed = True
                        if changed:
                            save_config()
                        return service, device.friendly_name

            except TimeoutError:
                last_error = f"Connection timed out ({location})"
                continue
            except Exception as e:
                last_error = str(e)
                continue

        print(f"\n⚠️  Could not connect to DLNA service on {device_name}")
        print("   Possible causes:")
        print("   • TV's DLNA/media sharing is disabled")
        print("   • TV needs to accept connection (check for popup on TV)")
        print("   • TV firmware may need updating")
        if last_error:
            print(f"\n   Last error: {last_error[:100]}")

        if allow_prompt and attempt + 1 < max_attempts:
            switched = await _scan_and_offer_alternatives(ip, device_name)
            if switched:
                print("\n📺 Connecting to new device...")
                continue

        return None, None

    return None, None


async def _scan_and_offer_alternatives(failed_ip: str, failed_name: str) -> bool:
    """Scan for alternative DLNA devices and offer to switch."""
    print("\n🔍 Scanning for other TVs on the network...")

    try:
        alternative_devices = await discover_dlna_devices(timeout=4)
        alternatives = [d for d in alternative_devices if d.get("ip") != failed_ip]

        if not alternatives:
            print("   No other TVs found on the network.")
            print("\n   💡 Try:")
            print("   • Turn on the TV and wait a moment")
            print("   • Check that the TV is on the same WiFi network")
            print("   • Run a full scan from the 'Network Devices' menu")
            return False

        print(f"\n📺 Found {len(alternatives)} other TV(s):\n")
        for i, dev in enumerate(alternatives, 1):
            print(f"   {i}. {dev.get('name', 'Unknown')} ({dev.get('ip')})")

        print("\n   0. Cancel (don't switch)")
        print()

        try:
            choice = prompt_input(
                f"Switch to a different TV? (1-{len(alternatives)}, or 0 to cancel): "
            ).strip()

            if choice == "0" or choice.lower() in ("", "n", "no", "q"):
                print("   Keeping current device selection.")
                return False

            idx = int(choice) - 1
            if 0 <= idx < len(alternatives):
                selected = alternatives[idx]
                set_current_device(selected)
                save_config()
                save_discovered_devices(alternatives)
                print(
                    f"\n✅ Switched to: {selected.get('name')} ({selected.get('ip')})"
                )
                return True
            else:
                print("   Invalid selection. Keeping current device.")
                return False

        except (ValueError, EOFError, KeyboardInterrupt):
            print("\n   Keeping current device selection.")
            return False

    except Exception as e:
        print(f"   Scan failed: {e}")
        print("\n   💡 Try running a full scan from the 'Network Devices' menu")
        return False


async def stop_playback(interactive: bool | None = None) -> bool:
    """Stop current playback on TV."""
    global _active_playback_control_url

    current_device = get_current_device()
    if not current_device:
        print("❌ No device selected")
        return False

    print(f"📺 Connecting to {current_device['name']}...")

    try:
        av_transport, tv_name = await get_av_transport(interactive=interactive)
        if av_transport:
            print(f"   ✅ Connected: {tv_name}")
            print("⏹️  Stopping playback...")
            stop = av_transport.action("Stop")
            await stop.async_call(InstanceID=0)
            _active_playback_control_url = None
            print("   ✅ Stopped")
            return True
    except Exception as e:
        print(f"❌ Error: {e}")

    return False


async def _capture_app_state(
    device: dict[str, Any] | None,
    restore: bool,
) -> TVStateSnapshot | None:
    """Capture the TV's foreground app (without DLNA state) before casting."""
    if not restore or not device or not device.get("ip"):
        return None
    cached_apps = device.get("installed_apps")
    extra_apps = cached_apps if isinstance(cached_apps, dict) else None
    snapshot = await get_tv_state(device["ip"], extra_apps=extra_apps)
    if snapshot.visible_app_name:
        print(
            f"   💾 Currently open: {snapshot.visible_app_name} (will restore after playback)"
        )
    return snapshot


async def _capture_previous_state(
    device: dict[str, Any] | None,
    av_transport: Any,
    restore: bool,
    app_state: TVStateSnapshot | None = None,
) -> TVStateSnapshot | None:
    """Capture current TV app/DLNA state before casting if restore is enabled.

    When ``app_state`` is given (captured before an earlier cast attempt changed the
    foreground app), its app fields are kept and only the DLNA state is refreshed.
    """
    if not restore or not device or not device.get("ip"):
        return None
    cached_apps = device.get("installed_apps")
    extra_apps = cached_apps if isinstance(cached_apps, dict) else None
    snapshot = await get_tv_state(
        device["ip"], av_transport=av_transport, extra_apps=extra_apps
    )
    # Ignore app_state from another TV (the user may have switched while reconnecting).
    if app_state is not None and app_state.device_ip == snapshot.device_ip:
        snapshot.visible_app_id = app_state.visible_app_id
        snapshot.visible_app_name = app_state.visible_app_name
        snapshot.running_apps = list(app_state.running_apps)
        snapshot.youtube = app_state.youtube
    elif snapshot.visible_app_name:
        print(
            f"   💾 Currently open: {snapshot.visible_app_name} (will restore after playback)"
        )
    if (
        not snapshot.visible_app_name
        and snapshot.dlna_state == "PLAYING"
        and snapshot.dlna_uri
    ):
        label = snapshot.dlna_title or snapshot.dlna_uri
        print(f"   💾 Currently playing DLNA: {label} (will restore after playback)")
    return snapshot if snapshot.has_restorable_state else None


def _samsung_token() -> str | None:
    device = get_current_device()
    return device.get("samsung_token") if device else None


async def _restore_if_replaced(
    previous_state: TVStateSnapshot | None, av_transport: Any | None = None
) -> None:
    """Undo a cast that failed before playback, if it displaced what was on screen.

    Skips the restore when the previous app is still in front, so a failed cast does
    not relaunch an app the user is in the middle of using.
    """
    if previous_state is None or not previous_state.has_restorable_state:
        return
    app_id = previous_state.visible_app_id
    if app_id:
        now = await get_tv_state(
            previous_state.device_ip,
            apps={app_id: previous_state.visible_app_name or app_id},
            fetch_youtube=False,
        )
        if now.visible_app_id == app_id:
            return
    await restore_tv_state(
        previous_state, av_transport=av_transport, samsung_token=_samsung_token()
    )


async def _play_for(duration: int) -> bool:
    """Wait for the requested duration, or until Ctrl+C when duration is 0."""
    if duration > 0:
        print(f"\n⏱️  Playing for {duration} seconds...")
    else:
        print("\n⏱️  Press Ctrl+C to stop and return to menu")
    try:
        if duration > 0:
            await asyncio.sleep(duration)
        else:
            await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        _uncancel_current_task()
    return True


def _start_hls_server(
    hls_dir: str, tv_ip: str | None
) -> tuple[ReusableThreadingHTTPServer, str] | None:
    """Serve hls_dir to the TV. Returns (server, playlist URL), or None on failure."""
    local_ip = get_local_ip(tv_ip)
    handler_cls = functools.partial(QuietHandler, directory=hls_dir)
    try:
        server = ReusableThreadingHTTPServer((local_ip, HTTP_PORT), handler_cls)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            print(
                f"❌ Port {HTTP_PORT} is already in use. Stop the other tv-cast process and try again."
            )
        else:
            print(
                f"❌ Could not start local stream server on {local_ip}:{HTTP_PORT}: {e}"
            )
        return None

    # A short poll interval keeps server.shutdown() from stalling the event loop.
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    port = server.server_address[1]
    return server, f"http://{format_host_for_url(local_ip)}:{port}/playlist.m3u8"


def _build_didl(title: str, url: str) -> str:
    """Build the DIDL-Lite metadata describing an HLS stream."""
    return f"""<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
                    xmlns:dc="http://purl.org/dc/elements/1.1/"
                    xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">
            <item id="0" parentID="-1" restricted="1">
                <dc:title>{html.escape(title, quote=True)}</dc:title>
                <upnp:class>object.item.videoItem</upnp:class>
                <res protocolInfo="http-get:*:application/vnd.apple.mpegurl:*">{html.escape(url, quote=True)}</res>
            </item>
        </DIDL-Lite>"""


async def _stream_to_tv(
    av_transport: Any,
    hls_dir: str,
    title: str,
    previous_state: TVStateSnapshot | None,
    play_until_done: Callable[[], Awaitable[bool]],
) -> bool:
    """Serve an HLS directory, play it on the TV, then stop and restore the TV.

    ``play_until_done`` runs while the TV is playing and returns whether playback
    went well. However playback ends (finished, Ctrl+C or an error), the TV is
    stopped, its previous state is restored and the local server is shut down.
    """
    global _active_playback_control_url

    device = get_current_device() or {}
    started = _start_hls_server(hls_dir, device.get("ip"))
    if started is None:
        await _restore_if_replaced(previous_state, av_transport)
        return False
    server, hls_url = started
    print(f"\n🌐 Stream URL: {hls_url}")

    may_be_playing = False
    try:
        try:
            with contextlib.suppress(Exception):
                await av_transport.action("Stop").async_call(InstanceID=0)

            print("\n🎬 Loading stream...")
            await av_transport.action("SetAVTransportURI").async_call(
                InstanceID=0,
                CurrentURI=hls_url,
                CurrentURIMetaData=_build_didl(title, hls_url),
            )
            await asyncio.sleep(0.5)

            print("▶️  Starting playback...")
            # Set before the call: the TV may start playing even if its reply is lost.
            may_be_playing = True
            _active_playback_control_url = _resolve_control_url(device)
            await av_transport.action("Play").async_call(InstanceID=0, Speed="1")

            print("\n" + "=" * 60)
            print("🎉 NOW PLAYING ON YOUR TV!")
            print("=" * 60)
            ok = await play_until_done()
        except (KeyboardInterrupt, asyncio.CancelledError):
            _uncancel_current_task()
            may_be_playing = True
            ok = True
        except Exception as e:
            print(f"❌ Error: {e}")
            logger.debug("Casting failed", exc_info=True)
            ok = False

        if not may_be_playing:
            await _restore_if_replaced(previous_state, av_transport)
            return ok

        print("\n⏹️  Stopping playback...")
        try:
            await av_transport.action("Stop").async_call(InstanceID=0)
            print("   ✅ Stopped")
        except Exception as e:  # e.g. the TV already stopped by itself
            print(f"   ⚠️  TV did not confirm the stop: {e}")
        # Left set if a second Ctrl+C interrupts the stop, so exit cleanup retries it.
        _active_playback_control_url = None

        if previous_state is not None:
            await restore_tv_state(
                previous_state,
                av_transport=av_transport,
                samsung_token=_samsung_token(),
            )
        return ok
    finally:
        server.shutdown()
        with contextlib.suppress(OSError):
            server.server_close()


async def _connect_to_tv(interactive: bool | None) -> Any | None:
    """Connect to the selected TV, reporting progress. Returns its AVTransport service."""
    device = get_current_device()
    print(f"\n📺 Connecting to {device['name'] if device else 'TV'}...")
    av_transport, tv_name = await get_av_transport(interactive=interactive)
    if not av_transport:
        print("❌ Could not connect to TV")
        return None
    print(f"   ✅ Connected: {tv_name}")
    return av_transport


async def _cast_youtube_natively(
    device: dict[str, Any],
    video_id: str,
    duration: int,
    previous_state: TVStateSnapshot | None,
) -> bool:
    """Play a video in the TV's YouTube app, then stop it and restore the TV.

    Returns False if the TV could not play it, leaving any restore to the caller.
    """
    token = device.get("samsung_token")
    try:
        if not await play_youtube_on_tv(device["ip"], video_id, samsung_token=token):
            return False
        await _play_for(duration)
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Ctrl+C while the YouTube app was opening: clean up as if it had played.
        _uncancel_current_task()

    print("\n⏹️  Stopping YouTube playback...")
    if await stop_youtube_on_tv(device["ip"]):
        print("   ✅ Stopped")
    else:
        print("   ⚠️  Could not stop YouTube playback on the TV")
    if previous_state is not None and previous_state.has_restorable_state:
        await restore_tv_state(previous_state, samsung_token=token)
    return True


async def _prepare_hls(video_path: str) -> tuple[str, str] | None:
    """Download (if needed) and convert a video. Returns (HLS directory, video name)."""
    cancel_event = threading.Event()
    try:
        if is_youtube_url(video_path):
            downloaded = await asyncio.to_thread(
                download_youtube, video_path, cancel_event
            )
            if not downloaded:
                return None
            video_path = downloaded

        video_path = await asyncio.to_thread(os.path.abspath, video_path)
        video_name = os.path.basename(video_path)
        print(f"\n🎬 Video: {video_name}")
        playlist_path = await asyncio.to_thread(
            convert_to_hls, video_path, cancel_event
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        cancel_event.set()
        _uncancel_current_task()
        return None
    except OSError as e:  # e.g. disk full or unreadable file
        print(f"❌ Could not prepare video: {e}")
        logger.debug("Preparing video failed", exc_info=True)
        return None
    return (os.path.dirname(playlist_path), video_name) if playlist_path else None


async def cast_video(
    video_path: str,
    duration: int = 0,
    interactive: bool | None = None,
    restore: bool = True,
) -> bool:
    """Cast video to Samsung TV."""
    current_device = get_current_device()
    if not current_device:
        print("❌ No device selected. Use --scan and --device IP to set one.")
        return False

    print("=" * 60)
    print("📺 Samsung TV Video Caster")
    print("=" * 60)

    pre_native_state: TVStateSnapshot | None = None
    if is_youtube_url(video_path):
        print(f"\n🎬 YouTube: {video_path}")
        yt_id = extract_youtube_video_id(video_path)
        if yt_id and current_device.get("ip"):
            # Snapshot the TV *before* the native attempt: a failed attempt may still
            # have launched the YouTube app, which must not be mistaken for the
            # user's previous app when falling back to DLNA.
            pre_native_state = await _capture_app_state(current_device, restore=restore)
            if await _cast_youtube_natively(
                current_device, yt_id, duration, pre_native_state
            ):
                return True
            print(
                "   ⚠️  Native YouTube cast unavailable; falling back to yt-dlp + DLNA HLS..."
            )
    elif not await asyncio.to_thread(os.path.exists, video_path):
        print(f"❌ File not found: {video_path}")
        return False

    prepared = await _prepare_hls(video_path)
    av_transport = await _connect_to_tv(interactive) if prepared else None
    if prepared is None or av_transport is None:
        await _restore_if_replaced(pre_native_state)
        return False

    hls_dir, video_name = prepared
    previous_state = await _capture_previous_state(
        get_current_device(), av_transport, restore=restore, app_state=pre_native_state
    )
    return await _stream_to_tv(
        av_transport,
        hls_dir,
        video_name,
        previous_state,
        lambda: _play_for(duration),
    )


async def _drain_async_stream(
    stream: asyncio.StreamReader | None, buffer: deque[str]
) -> None:
    """Continuously drain an async subprocess stream into a bounded buffer."""
    if stream is None:
        return
    try:
        while True:
            line = await stream.readline()
            if not line:
                break
            buffer.append(line.decode("utf-8", errors="replace"))
    except Exception:
        logger.debug("Best-effort step failed", exc_info=True)


async def _wait_for_live_playlist(
    playlist_path: str,
    process: asyncio.subprocess.Process,
    min_segments: int = 2,
    timeout: float = 20.0,
) -> bool:
    """Wait until ffmpeg produces a live playlist with at least min_segments."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.returncode is not None:
            return False
        if await asyncio.to_thread(os.path.exists, playlist_path):
            try:
                content = await asyncio.to_thread(_read_text_file, playlist_path)
                if content.count("#EXTINF:") >= min_segments:
                    return True
            except OSError:
                pass
        await asyncio.sleep(0.2)
    return False


def _read_text_file(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


async def cast_live_hls(
    ffmpeg_cmd: list[str],
    hls_dir: str,
    title: str = "Live Stream",
    duration: int = 0,
    interactive: bool | None = None,
    startup_timeout: float = 20.0,
    restore: bool = True,
) -> bool:
    """Stream a real-time rolling HLS feed produced by ffmpeg directly to the TV."""
    if not get_current_device():
        print("❌ No device selected. Use --scan and --device IP to set one.")
        return False

    print("=" * 60)
    print(f"🔴 Live Casting: {title}")
    print("=" * 60)

    av_transport = await _connect_to_tv(interactive)
    if av_transport is None:
        return False
    previous_state = await _capture_previous_state(
        get_current_device(), av_transport, restore=restore
    )

    print("\n🎬 Starting real-time encoder...")
    try:
        process = await asyncio.create_subprocess_exec(
            *ffmpeg_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        print("❌ ffmpeg not found. Please install ffmpeg and try again.")
        return False

    stderr_lines: deque[str] = deque(maxlen=200)
    stderr_task = asyncio.create_task(_drain_async_stream(process.stderr, stderr_lines))

    async def encoder_errors() -> str:
        if process.returncode is not None:
            await asyncio.wait({stderr_task}, timeout=1.0)
        return "".join(stderr_lines)[-500:]

    async def play_until_done() -> bool:
        if duration > 0:
            print(f"\n⏱️  Streaming live for {duration} seconds...")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=duration)
        else:
            print("\n⏱️  Streaming live indefinitely — press Ctrl+C to stop")
            await process.wait()
        if process.returncode:
            print(f"❌ Live encoder stopped unexpectedly: {await encoder_errors()}")
            return False
        return True

    try:
        ready = await _wait_for_live_playlist(
            os.path.join(hls_dir, "playlist.m3u8"), process, timeout=startup_timeout
        )
        if not ready:
            print(f"❌ Live stream failed to start: {await encoder_errors()}")
            return False
        return await _stream_to_tv(
            av_transport, hls_dir, title, previous_state, play_until_done
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        _uncancel_current_task()
        print("\n❌ Live stream cancelled")
        return False
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except TimeoutError:
                process.kill()
                await process.wait()
        stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stderr_task


async def cast_live_rio(
    duration: int = 0,
    interactive: bool | None = None,
    restore: bool = True,
) -> bool:
    """Render and stream the dancing RIO logo live in real time to the TV."""
    with tempfile.TemporaryDirectory(prefix="tv_cast_rio_live_") as tmp_root:
        assets_dir = os.path.join(tmp_root, "assets")
        hls_dir = os.path.join(tmp_root, "hls")
        await asyncio.to_thread(os.makedirs, assets_dir, exist_ok=True)
        await asyncio.to_thread(os.makedirs, hls_dir, exist_ok=True)

        print("🎨 Preparing live RIO sprites...")
        await asyncio.to_thread(render_rio_assets, assets_dir)
        cmd = build_dancing_rio_live_hls_cmd(assets_dir, hls_dir)

        return await cast_live_hls(
            cmd,
            hls_dir=hls_dir,
            title="Dancing RIO (Live)",
            duration=duration,
            interactive=interactive,
            restore=restore,
        )


def cleanup_on_exit() -> None:
    """Stop playback when exiting the app while playback is active."""
    global _active_playback_control_url

    control_url = _active_playback_control_url
    if not control_url:
        return

    _active_playback_control_url = None
    print("\n⏹️  Stopping playback...")

    try:
        soap_body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
    <s:Body>
        <u:Stop xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
            <InstanceID>0</InstanceID>
        </u:Stop>
    </s:Body>
</s:Envelope>"""

        req = urllib.request.Request(
            control_url,
            data=soap_body.encode("utf-8"),
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#Stop"',
            },
        )

        with urllib.request.urlopen(req, timeout=2):
            pass
        print("   ✅ Stopped")
    except Exception:
        logger.debug("Best-effort step failed", exc_info=True)
