"""Local ONVIF and RTSP bridge for one go2rtc source."""

import asyncio
import http.client
import json
import logging
import os
import re
import shutil
import signal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

from fast_codec import _LIB
from onvif import _parse, respond
from relay import MEDIA_TOTAL, REVISION, relay
from settings import HOST, PROFILE, SETTINGS
from speaker_codec import DEFAULT, PROFILES
from voice import Voice

LOG = logging.getLogger("bridge")
HTTP, RTSP = SETTINGS.onvif_port, SETTINGS.rtsp_port
BASE = f"http://{HOST}:{HTTP}"
STREAM = f"rtsp://{HOST}:{RTSP}/{PROFILE}"
TARGET = SETTINGS.upstream
UPSTREAM = TARGET
ROOT = Path(__file__).resolve().parents[1] / "config"
CHECKS = ROOT.parent / "checks"
ENDPOINTS = {
    "/onvif/" + path
    for path in (
        "device_service",
        "media_service",
        "media2_service",
        "deviceio_service",
        "deviceio",
        "media",
        "media2",
        "device",
    )
}


def silent_only():
    # Never infer permission from an environment variable or a missing file.
    try:
        return (ROOT / "mode.txt").read_text(encoding="ascii").strip() != "talk-enabled"
    except (OSError, UnicodeError):
        return True


def speaker_profile():
    # Re-read between talk sessions. Do not change a call in progress.
    try:
        name = (ROOT / "speaker-profile.txt").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return DEFAULT
    except (OSError, UnicodeError):
        return "legacy20"
    return name if name in PROFILES else "legacy20"


def speaker_info():
    name = speaker_profile()
    rate, channels, ms, bitrate = PROFILES[name]
    return dict(
        profile=name,
        encoder_hz=rate,
        channels=channels,
        packet_ms=ms,
        bitrate=bitrate,
        noise_reduction=name == "clean40",
    )


def snapshot():
    # Retrieve only when requested by the local NVR. Do not save frames.
    conn = http.client.HTTPConnection(HOST, SETTINGS.api_port, timeout=7)
    try:
        conn.request("GET", f"/api/frame.jpeg?src={SETTINGS.stream}")
        res = conn.getresponse()
        data = res.read(4194305)
        if res.status != 200 or not data.startswith(b"\xff\xd8") or len(data) > 4194304:
            raise ValueError("Snapshot unavailable")
        return data
    finally:
        conn.close()


def audit(action, result):
    # Only method names and counters. Never log URLs, credentials, SDP or media.
    LOG.info("%s %s", action, result)


def local_only(handler):
    async def checked(reader, writer):
        peer = writer.get_extra_info("peername")
        if not peer or peer[0] not in {HOST, "127.0.0.1"}:
            writer.close()
            return
        await handler(reader, writer)

    return checked


async def handle_http(reader, writer):
    try:
        async with asyncio.timeout(10):
            raw = await reader.readuntil(b"\r\n\r\n")
            start, *rows = raw.decode("latin-1").strip().split("\r\n")
            method, target, _ = start.split()
            path = urlsplit(target).path.rstrip("/")
            fields = {}
            for row in rows:
                key, value = row.split(":", 1)
                key = key.strip().lower()
                if key == "transfer-encoding" or (key == "content-length" and key in fields):
                    raise ValueError("Unsupported headers")
                fields[key] = value.strip()
            length = int(fields.get("content-length", 0))
            if not 0 <= length <= 131072:
                raise ValueError("Message too large")
            if fields.get("expect", "").lower() == "100-continue":
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await writer.drain()
            body = await reader.readexactly(length)
        status, content, mime = 404, b"", "text/plain"
        if method == "POST" and path.lower() in ENDPOINTS:
            status, content = respond(
                body, BASE, STREAM, SETTINGS.width, SETTINGS.height, SETTINGS.fps
            )
            mime = "application/soap+xml; charset=utf-8"
            try:
                _, namespace, call, _, _ = _parse(body)
                if not re.fullmatch("[a-zA-Z0-9_]{1,72}", call):
                    call = "SOAP"
                version = "M2" if "/ver20/" in namespace else "M1"
                audit(version + " " + call, status)
            except Exception:
                audit("SOAP", status)
        elif method == "POST":
            audit("Unknown endpoint", 404)
        elif method == "GET" and path == "/health":
            status, mime = 200, "application/json"
            content = json.dumps(
                {
                    "revision": REVISION,
                    "silent_only": silent_only(),
                    "checks_writable": CHECKS.is_dir() and os.access(CHECKS, os.W_OK),
                    "opus": bool(_LIB),
                    **speaker_info(),
                    "direct": True,
                    "ffmpeg": bool(shutil.which("ffmpeg")),
                }
            ).encode()
        elif method == "GET" and path == "/snapshot.jpg":
            try:
                status, content, mime = 200, await asyncio.to_thread(snapshot), "image/jpeg"
            except Exception:
                status = 503
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 503: "Service Unavailable"}.get(
            status, "Server Error"
        )
        writer.write(
            (
                f"HTTP/1.1 {status} {reason}\r\nContent-Type: {mime}\r\n"
                f"Content-Length: {len(content)}\r\nCache-Control: no-store\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            + content
        )
        await asyncio.wait_for(writer.drain(), 5)
    except (
        OSError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ValueError,
        TimeoutError,
    ):
        pass
    finally:
        writer.close()


def read_request():
    try:
        marker = (ROOT / "test.request").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if re.fullmatch(r"(preview|read|silent|timing)-[0-9]{1,10}", marker):
        return marker
    return None


async def verify_requested():
    """One check per new local request. Ignore pre-existing files after restart."""
    from verify import verify

    last = read_request()
    while True:
        await asyncio.sleep(2)
        marker = read_request()
        if not marker or marker == last:
            continue
        last = marker
        mode = marker.split("-")[0]
        try:
            result = await asyncio.to_thread(verify, mode)
            result.update(
                request=marker, revision=REVISION, silent_only=silent_only(), **speaker_info()
            )
            audit("selftest", json.dumps(result, ensure_ascii=True))
            # Four fixed filenames. The mounted directory may be read-only.
            tmp = CHECKS / (mode + ".tmp")
            tmp.write_text(json.dumps(result, indent=2), encoding="ascii")
            tmp.replace(CHECKS / (mode + ".json"))
        except Exception as err:
            LOG.error("Verification issue: %s", type(err).__name__)


async def continuity():
    # Separate, bounded minute summaries survive verbose reconnect storms.
    # A successful transfer is not evidence that the NAS wrote a recording.
    last = MEDIA_TOTAL.copy()
    while True:
        await asyncio.sleep(60)
        current = MEDIA_TOTAL.copy()
        logging.getLogger("continuity").info(
            "Forward video=%d audio=%d", current[0] - last[0], current[1] - last[1]
        )
        last = current


async def main():
    os.environ.setdefault("SS_G711_FALLBACK", "1")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        log = RotatingFileHandler(
            CHECKS / "events.log", maxBytes=2097152, backupCount=3, encoding="utf8"
        )
        log.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
        for tag in ("relay", "voice", "bridge"):
            logging.getLogger(tag).addHandler(log)
        talks = RotatingFileHandler(
            CHECKS / "talk.log", maxBytes=262144, backupCount=2, encoding="utf8"
        )
        talks.setFormatter(log.formatter)
        logging.getLogger("voice").addHandler(talks)
        stats = RotatingFileHandler(
            CHECKS / "continuity.log", maxBytes=1048576, backupCount=2, encoding="utf8"
        )
        stats.setFormatter(log.formatter)
        logging.getLogger("continuity").addHandler(stats)
        logging.getLogger("continuity").propagate = False
    except OSError:
        LOG.warning("Using container log only")
    if not _LIB:
        raise RuntimeError("Direct media needs libopus")
    if not shutil.which("ffmpeg"):
        LOG.error("FFmpeg missing in runtime")

    # Accept connections only from the NAS itself, before parsing any data.
    async def video(reader, writer):
        await relay(
            reader, writer, UPSTREAM, lambda: Voice(TARGET, silent_only(), speaker_profile())
        )

    http = await asyncio.start_server(local_only(handle_http), HOST, HTTP, limit=16384)
    async with http:
        rtsp = await asyncio.start_server(local_only(video), HOST, RTSP, limit=16384)
        async with rtsp:
            stop = asyncio.Event()
            for sig in [signal.SIGINT, signal.SIGTERM]:
                try:
                    asyncio.get_running_loop().add_signal_handler(sig, stop.set)
                except NotImplementedError:
                    pass
            audit(
                "started",
                f"NAS-only {HOST} {HTTP}/{RTSP} silent={silent_only()} direct=True profile={speaker_profile()} {REVISION}",
            )
            watcher = asyncio.create_task(verify_requested())
            counter = asyncio.create_task(continuity())
            try:
                await stop.wait()
            finally:
                watcher.cancel()
                counter.cancel()
                await asyncio.gather(watcher, counter, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
