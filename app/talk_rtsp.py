"""Opus RTP uplink for go2rtc 1.10.x. Open only for the lifetime of a talk button."""

import re
import secrets
import socket
import struct
import time
from contextlib import suppress
from urllib.parse import urlsplit


class TalkError(Exception):
    pass


def voice_track(sdp):
    # go2rtc generates SDP in the client's direction. Only send on the explicitly
    # signalled reverse audio track. A recording track must never be selected.
    for part in re.split(r"(?m)^m=", sdp.replace("\r", ""))[1:]:
        lines = part.splitlines()
        fields = lines[0].split()
        if fields[:1] != ["audio"] or "a=sendonly" not in lines:
            continue
        control = next((x[10:] for x in lines if x.startswith("a=control:")), "")
        if not re.fullmatch(r"trackID=[0-9]{1,3}", control):
            continue
        for line in lines:
            m = re.fullmatch(r"a=rtpmap:(\d{1,3}) opus/48000(?:/[12])?", line, re.I)
            if m and m[1] in fields[3:] and int(m[1]) < 128:
                return control, int(m[1])
    raise TalkError("No Opus/48000 reverse track advertised by go2rtc")


class Uplink:
    def __init__(self, url, timeout=5):
        target = urlsplit(url)
        if (
            target.scheme != "rtsp"
            or not target.hostname
            or target.username
            or target.query
            or target.fragment
            or not re.fullmatch(r"/[\w.-]+", target.path)
        ):
            raise ValueError("Expected a local go2rtc RTSP URL with one named stream")
        self.base = url
        self.uri = url + "?audio=all&backchannel=1"
        self.address = (target.hostname, target.port or 8554)
        self.timeout = timeout
        self.sock = self.reader = None
        self.session = ""
        self.cseq = 0
        self.seq = secrets.randbits(16)
        self.ts, self.ssrc = secrets.randbits(32), secrets.randbits(32)
        self.count = 0
        self.duration_ms = None
        self.buffered_ms = 0
        self._last_done = None
        self.max_send_ms = self.max_gap_ms = self.late_frames = 0

    def request(self, method, uri, extra=()):
        self.cseq += 1
        lines = [f"{method} {uri} RTSP/1.0", f"CSeq: {self.cseq}", "User-Agent: go2rtc-ss-talk/1"]
        if self.session:
            lines.append("Session: " + self.session)
        lines.extend(extra)
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        if method == "TEARDOWN":
            return
        status = self.reader.readline(1024).decode("ascii", "replace").split()
        if status[:2] != ["RTSP/1.0", "200"]:
            raise TalkError(f"{method}: RTSP error {status[1] if len(status) > 1 else 'EOF'}")
        headers = {}
        for _ in range(64):
            line = self.reader.readline(4096)
            if line in (b"\n", b"\r\n"):
                break
            if not line or b":" not in line:
                raise TalkError("Malformed RTSP response")
            key, value = line.decode("latin1").split(":", 1)
            headers[key.strip().lower()] = value.strip()
        else:
            raise TalkError("Too many RTSP headers")
        if headers.get("cseq") != str(self.cseq):
            raise TalkError("Unexpected RTSP sequence")
        size = int(headers.get("content-length", 0))
        if not 0 <= size <= 65536:
            raise TalkError("Invalid RTSP body size")
        body = self.reader.read(size)
        if len(body) != size:
            raise TalkError("Truncated SDP")
        return headers, body.decode("utf-8", "replace")

    def __enter__(self):
        self.sock = socket.create_connection(self.address, timeout=self.timeout)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.reader = self.sock.makefile("rb")
            _, sdp = self.request("DESCRIBE", self.uri, ["Accept: application/sdp"])
            ctrl, self.pt = voice_track(sdp)
            headers, _ = self.request(
                "SETUP", self.base + "/" + ctrl, ["Transport: RTP/AVP/TCP;unicast;interleaved=0-1"]
            )
            session = headers.get("session", "").split(";")[0]
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", session):
                raise TalkError("No RTSP session")
            self.session = session
            match = re.search(r"interleaved=(\d+)-(\d+)", headers.get("transport", ""), re.I)
            if (
                not match
                or int(match[1]) > 254
                or int(match[1]) % 2
                or int(match[2]) != int(match[1]) + 1
            ):
                raise TalkError("No RTSP/TCP channel")
            self.channel = int(match[1])
            self.request("PLAY", self.uri)
            self.next_frame = self._ideal = time.perf_counter()
            return self
        except BaseException:
            self.close()
            raise

    def send(self, packet, duration_ms=20):
        """Pace one Opus packet. A session uses a single 20 or 40 ms duration."""
        if not isinstance(duration_ms, int) or duration_ms not in (20, 40):
            raise TalkError("Expected a 20 or 40 ms Opus packet")
        if self.duration_ms is not None and self.duration_ms != duration_ms:
            raise TalkError("Opus packet duration changed within a session")
        if not 0 < len(packet) <= 1275:
            raise TalkError("Invalid Opus frame size")
        period = duration_ms / 1000
        delay = self.next_frame - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        mark_pt = self.pt | (0x80 if self.count == 0 else 0)
        header = struct.pack(
            "!BBHBBHII",
            0x24,
            self.channel,
            len(packet) + 12,
            0x80,
            mark_pt,
            self.seq,
            self.ts,
            self.ssrc,
        )
        wire = header + packet
        start = time.perf_counter()
        try:
            self.sock.sendall(wire)
        finally:
            done = time.perf_counter()
            self.max_send_ms = max(self.max_send_ms, round((done - start) * 1000))
        if self._last_done is not None:
            gap_ns = round((done - self._last_done) * 1_000_000_000)
            self.max_gap_ms = max(self.max_gap_ms, round(gap_ns / 1_000_000))
            if gap_ns > (duration_ms + 15) * 1_000_000:
                self.late_frames += 1
        self._last_done = done
        self.duration_ms = duration_ms
        # Do not turn a series of small scheduler delays into permanent lag.
        # Follow the sample clock, recover at <=5% per interval, never burst.
        # A scheduler stall can happen with plenty of speech in the queue.
        # Distinguish this from a genuine pause. Retain at most 300 ms of
        # timing error, and recover no more than 2 ms per 40 ms packet.
        buffered = self.buffered_ms >= 280
        if self.count == 0 or (delay < -0.100 and not buffered):
            self._ideal = done
        debt = 0.300 if buffered else 0.150
        self._ideal = max(self._ideal, done - debt) + period
        if round((done - self.next_frame) * 1e9) >= 15_000_000:
            self.next_frame = done + period
        else:
            self.next_frame = max(self._ideal, done + 0.95 * period)
        self.seq = (self.seq + 1) & 0xFFFF
        self.ts = (self.ts + 48 * duration_ms) & 0xFFFFFFFF
        self.count += 1

    def close(self):
        if self.session:
            with suppress(OSError):
                self.request("TEARDOWN", self.uri)
            self.session = ""
        if self.reader:
            self.reader.close()
            self.reader = None
        if self.sock:
            self.sock.close()
            self.sock = None

    def __exit__(self, *args):
        self.close()
