"""Loopback-only, receive-only timing comparison. No audio/video is saved.

Positive extra_audio_ms means the relay added more delay to sound than picture.
This measures the bridge's contribution, not the absolute lip sync of a camera.
"""

import ctypes as C
import hashlib
import math
import re
import socket
import statistics
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress

from fast_codec import _LIB, TABLES
from settings import HOST, PROFILE, SETTINGS


@contextmanager
def _decoder():
    # Index lookup produces private function objects. Don't overwrite the
    # signatures that another thread using the same library may have set.
    create, decode, destroy = (
        _LIB[n] for n in ("opus_decoder_create", "opus_decode", "opus_decoder_destroy")
    )
    create.argtypes = [C.c_int32, C.c_int, C.POINTER(C.c_int)]
    create.restype = C.c_void_p
    decode.argtypes = [C.c_void_p, C.c_char_p, C.c_int32, C.POINTER(C.c_int16), C.c_int, C.c_int]
    decode.restype = C.c_int
    destroy.argtypes, destroy.restype = [C.c_void_p], None
    pcm = (C.c_int16 * 960)()
    decoder = create(8000, 1, None)
    if not decoder:
        raise RuntimeError

    def unpack(payload):
        count = decode(decoder, payload, len(payload), pcm, len(pcm), 0)
        return pcm[:count] if count > 0 else ()

    try:
        yield unpack
    finally:
        destroy(decoder)


def _track(sdp, kind, fmt):
    for section in re.split(r"(?m)^m=", sdp.replace("\r", ""))[1:]:
        lines = section.splitlines()
        if not section.startswith(kind + " ") or "a=recvonly" not in lines:
            continue
        if any(a in lines for a in ("a=sendonly", "a=sendrecv", "a=inactive")):
            continue
        control = re.search(r"(?m)^a=control:(?:[^\n]*/)?(trackID=[01])$", section)
        codec = re.search(r"(?im)^a=rtpmap:(\d+) " + fmt + r"(?:/\d+)?$", section)
        if control and codec and codec[1] in lines[0].split()[3:]:
            return control[1], int(codec[1])
    raise ValueError


@contextmanager
def _receive(port, raw):
    # No supplied URLs, redirects, reverse tracks or backchannel negotiation.
    url = f"rtsp://{HOST}:{port}/" + (SETTINGS.stream if raw else PROFILE)
    session, seq = "", 0
    with socket.create_connection((HOST, port), timeout=6) as sock, sock.makefile("rb") as r:

        def request(method, header="", suffix=""):
            nonlocal session, seq
            seq += 1
            lines = [f"{method} {url}{suffix} RTSP/1.0", f"CSeq: {seq}"]
            if session:
                lines.append("Session: " + session)
            if header:
                lines.append(header)
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            if method == "TEARDOWN":
                return
            if r.readline(512).split()[:2] != [b"RTSP/1.0", b"200"]:
                raise ConnectionError
            headers = {}
            for _ in range(64):
                line = r.readline(2048)
                if line == b"\r\n":
                    break
                key, value = line.decode("latin1").split(":", 1)
                headers[key.lower()] = value.strip()
            else:
                raise ValueError
            if headers.get("cseq") != str(seq):
                raise ValueError
            if "session" in headers:
                sid = headers["session"].split(";")[0]
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", sid) or session and session != sid:
                    raise ValueError
                session = sid
            length = int(headers.get("content-length", 0))
            if not 0 <= length <= 65536:
                raise ValueError
            return headers, r.read(length).decode("latin1")

        try:
            _, sdp = request("DESCRIBE", "Accept: application/sdp")
            video = _track(sdp, "video", "H265/90000")
            audio = _track(sdp, "audio", "OPUS/48000" if raw else "PCMA/8000")
            if video[0] == audio[0] or not raw and audio[1] != 8:
                raise ValueError
            channels = {}
            for i, (track, pt) in enumerate((video, audio)):
                tr = f"Transport: RTP/AVP/TCP;unicast;interleaved={2 * i}-{2 * i + 1}"
                headers, _ = request("SETUP", tr, "/" + track)
                pair = re.search(r"interleaved=(\d+)-(\d+)", headers["transport"], re.I)
                if (
                    not session
                    or not pair
                    or int(pair[1]) not in (0, 2)
                    or int(pair[1]) in channels
                ):
                    raise ValueError
                channels[int(pair[1])] = (i, pt)
            request("PLAY")
            yield r, channels
        finally:
            if session:
                with suppress(OSError):
                    request("TEARDOWN")


def _collect(port, seconds, decode=None):
    videos, audios = [], []
    counts = dict(video=0, markers=0, audio=0, bad_audio=0)
    with _receive(port, decode is not None) as (reader, channels):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            marker, ch, n = struct.unpack("!BBH", reader.read(4))
            if marker != 36:
                raise ValueError
            p = reader.read(n)
            arrival = time.perf_counter()
            if len(p) != n:
                raise EOFError
            if ch not in channels or n < 13:
                continue
            kind, pt = channels[ch]
            flags, payload_type, seq, ts = struct.unpack_from("!BBHI", p)
            if flags >> 6 != 2 or payload_type & 127 != pt:
                continue
            start = 12 + 4 * (flags & 15)
            if flags & 16:
                start += 4 + 4 * int.from_bytes(p[start + 2 : start + 4], "big")
            stop = n - (p[-1] if flags & 32 else 0)
            if start >= stop:
                continue
            if kind == 0:
                counts["video"] += 1
                if payload_type & 128:
                    # Last bytes are invariant under H.265 re-packetization.
                    digest = hashlib.blake2s(
                        p[max(start, stop - 32) : stop], digest_size=12
                    ).digest()
                    videos.append((ts, digest, arrival))
                continue
            counts["audio"] += 1
            data = p[start:stop]
            samples = decode(data) if decode else [TABLES["PCMA"][b] for b in data]
            if len(samples) != 320:
                counts["bad_audio"] += 1
                continue
            rms = math.sqrt(sum(x * x for x in samples) / 320)
            audios.append((seq, rms, arrival))
    counts["markers"] = len(videos)
    return counts, videos, audios


def _unique(records):
    result = {}
    for key, *value in records:
        result[key] = None if key in result else value
    return {k: v for k, v in result.items() if v is not None}


def _summarize(raw, relay):
    # Disambiguate static images with the original RTP timestamp. If the sender
    # rebases its timestamps, only use marker hashes unique on both paths.
    rv, sv = [_unique(((ts, h), t) for ts, h, t in path[1]) for path in (raw, relay)]
    shared = rv.keys() & sv.keys()
    if len(shared) < 5:
        rv, sv = [_unique((h, t) for _, h, t in path[1]) for path in (raw, relay)]
        shared = rv.keys() & sv.keys()
    videos = [sv[k][0] - rv[k][0] for k in shared]
    ra, sa = [_unique(path[2]) for path in (raw, relay)]
    seqs = ra.keys() & sa.keys()
    # RMS tolerance covers G.711 quantization, minor Opus state differences
    # when readers start on adjacent packets, and digital silence (+/-8).
    audios = [
        sa[k][1] - ra[k][1]
        for k in seqs
        if abs(sa[k][0] - ra[k][0]) <= max(20, 0.12 * max(sa[k][0], ra[k][0]))
    ]
    va = statistics.median(videos) * 1000 if videos else None
    aa = statistics.median(audios) * 1000 if audios else None
    valid = (
        len(videos) >= max(5, min(len(raw[1]), len(relay[1])) / 2)
        and len(audios) >= max(5, min(raw[0]["audio"], relay[0]["audio"]) / 2)
        and len(audios) >= 0.8 * len(seqs)
    )
    return {
        "ok": valid,
        "valid": valid,
        "raw": raw[0],
        "relay": relay[0],
        "video_matches": len(videos),
        "audio_matches": len(audios),
        "audio_seq_pairs": len(seqs),
        "video_ms": round(va, 3) if videos else None,
        "audio_ms": round(aa, 3) if audios else None,
        "extra_audio_ms": round(aa - va, 3) if valid else None,
    }


def compare(port, seconds=12):
    """Compare two local receive streams in parallel, returning JSON-safe statistics."""
    try:
        port, seconds = int(port), float(seconds)
        if not 1 <= port <= 65535 or not 1 <= seconds <= 60:
            raise ValueError
        if _LIB is None:
            return {"ok": False, "valid": False, "error": "opus_unavailable"}
        with _decoder() as decode, ThreadPoolExecutor(max_workers=2) as pool:
            raw = pool.submit(_collect, SETTINGS.upstream_port, seconds, decode)
            relay = pool.submit(_collect, port, seconds)
            return _summarize(raw.result(), relay.result())
    except Exception as exc:
        return {"ok": False, "valid": False, "error": type(exc).__name__}
