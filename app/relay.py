"""One fixed go2rtc feed. RTSP/TCP, with receive-only loopback UDP for talk.

The caller restricts the listening interface and peer address. No client URI,
credentials, transport destinations or request bodies are forwarded upstream.
"""

import asyncio
import logging
import os
import re
import secrets
import socket
import time
from urllib.parse import urlsplit

from downlink import LiveTracks
from settings import DIRECT_AGENT, PROFILE
from voice import SPEAKER, parse_rtp

LOG = logging.getLogger("relay")
PATH = "/" + PROFILE
BACK = "www.onvif.org/ver20/backchannel"
PUBLIC = "OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN"
MAX_HEADER = 16384
MAX_BODY = 65536
KEEPALIVE = 22
VIDEO_TIMEOUT = 30
_startup_errors = {}
LOOPBACK = "127.0.0.1"
REVISION = "ss-talk-6"
MEDIA_TOTAL = [0, 0]  # Aggregate successful forward packets, no media content.


class ProtocolError(Exception):
    pass


def _startup_error(stage, reason, status):
    """One warning per fixed negotiation stage per minute, even during retries."""
    now = time.monotonic()
    previous, suppressed = _startup_errors.get(stage, (None, 0))
    if previous is not None and now - previous < 60:
        _startup_errors[stage] = previous, suppressed + 1
        return
    _startup_errors[stage] = now, 0
    LOG.warning(
        "RTSP startup stage=%s reason=%s status=%s suppressed=%d", stage, reason, status, suppressed
    )


async def _read(reader):
    """Return (channel, payload) or (first line, headers, body)."""
    first = await reader.readexactly(1)
    if first == b"$":
        header = await reader.readexactly(3)
        return header[0], await reader.readexactly(int.from_bytes(header[1:], "big"))
    # RTSP requests are infrequent compared to RTP. Bound both each line
    # (StreamReader limit) and the total before consuming any request body.
    lines = []
    size = 1
    while True:
        raw = await reader.readuntil(b"\r\n")
        size += len(raw)
        if size > MAX_HEADER or len(lines) > 100:
            raise ProtocolError("header limit")
        if raw == b"\r\n":
            break
        lines.append(raw[:-2].decode("latin-1"))
    if not lines:
        raise ProtocolError("missing start line")
    h = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        key = key.strip().lower()
        if (
            not sep
            or not key
            or key in ("transfer-encoding", "content-length", "cseq")
            and (key in h or key == "transfer-encoding")
        ):
            raise ProtocolError("invalid header")
        h[key] = (h[key] + ", " if key in h else "") + value.strip()
    length = h.get("content-length", "0")
    if not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > MAX_BODY:
        raise ProtocolError("body limit")
    if not re.fullmatch(r"[0-9]{1,12}", h.get("cseq", "")):
        raise ProtocolError("missing sequence")
    return first.decode("latin-1") + lines[0], h, await reader.readexactly(int(length))


async def _write(writer, start, seq, fields=None, body=b""):
    lines = [start, "CSeq: " + str(seq)]
    lines.extend(f"{k}: {v}" for k, v in (fields or {}).items())
    if body:
        lines.append("Content-Length: " + str(len(body)))
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
    async with asyncio.timeout(5):
        await writer.drain()


async def _packet(writer, channel, payload):
    writer.write(bytes((36, channel)) + len(payload).to_bytes(2, "big") + payload)
    if writer.transport.get_write_buffer_size() >= 65536:
        async with asyncio.timeout(8):
            await writer.drain()


def _transport(value, talk=False):
    for option in value.split(","):
        fields = [s.strip().lower() for s in option.split(";")]
        implicit = (
            talk and fields[0] == "rtp/avp" and any(s.startswith("interleaved") for s in fields)
        )
        if (fields[0] != "rtp/avp/tcp" and not implicit) or "multicast" in fields:
            continue
        if talk and not any(s.startswith("interleaved") for s in fields):
            return 0, 1
        for field in fields[1:]:
            match = re.fullmatch(r"interleaved\s*=\s*(\d{1,3})(?:\s*-\s*(\d{1,3}))?", field)
            if match:
                a = int(match[1])
                b = int(match[2]) if match[2] else a + 1
                if a != b and max(a, b) <= 255:
                    return a, b
    return None


def _pair(channels):
    return "RTP/AVP/TCP;unicast;interleaved=%d-%d" % channels


def _udp_offer(value):
    """Parse only a local unicast receive offer. No remote send destinations."""
    for option in value.split(","):
        fields = [s.strip().lower() for s in option.split(";")]
        if fields[0] not in ("rtp/avp", "rtp/avp/udp") or "multicast" in fields:
            continue
        params = {}
        for field in fields[1:]:
            key, _, val = field.partition("=")
            key = key.strip()
            if key in params or key in ("interleaved", "server_port", "port", "multicast"):
                break
            params[key] = val.strip()
        else:
            if any(params.get(k, LOOPBACK) != LOOPBACK for k in ("source", "destination")):
                continue
            ports = re.fullmatch(r"(\d{1,5})(?:\s*-\s*(\d{1,5}))?", params.get("client_port", ""))
            if ports:
                a = int(ports[1])
                b = int(ports[2]) if ports[2] else a + 1
                if (1024 <= a <= 65535 and 1024 <= b <= 65535 and a != b) or (a, b) == (0, 1):
                    return fields[0].upper(), a, b
    return None


class _TalkUDP(asyncio.DatagramProtocol):
    """One ephemeral receive pair per NAS RTSP session. Never sends UDP."""

    active = 0

    def __init__(self, owner, offer):
        self.owner, self.offer = owner, offer
        self.rtp = self.rtcp = None
        self.pinned = None
        self.response = ""

    async def open(self):
        if _TalkUDP.active >= 8:
            raise OSError("Too many talk sessions")
        for _ in range(32):
            rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                rtp.bind((LOOPBACK, 0))
                n = rtp.getsockname()[1]
                if n % 2:
                    rtp, rtcp = rtcp, rtp
                    n -= 1
                    rtp.bind((LOOPBACK, n))
                else:
                    rtcp.bind((LOOPBACK, n + 1))
            except OSError:
                rtp.close()
                rtcp.close()
                continue
            # Reserve RTCP as a separate socket. Never parse RTCP as speech.
            _TalkUDP.active += 1
            self.rtcp = rtcp
            try:
                self.rtp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: self, sock=rtp
                )
            except BaseException:
                self.close()
                rtp.close()
                raise
            proto, a, b = self.offer
            self.response = (
                f"{proto};unicast;client_port={a}-{b};server_port={n}-{n + 1};source={LOOPBACK}"
            )
            return
        raise OSError("Loopback port pair unavailable")

    def datagram_received(self, data, addr):
        if self.owner is None or addr[0] != LOOPBACK or addr[1] < 1024:
            return
        if self.pinned is not None and addr != self.pinned:
            return
        if self.owner.talk_packet(data, "udp") and self.pinned is None:
            # Some clients use a separate local socket for their outgoing RTP.
            # Pin that socket after the first valid packet. No replies are sent.
            self.pinned = addr
            LOG.info("UDP peer declared_port_match=%s", addr[1] == self.offer[1])

    def close(self):
        self.owner = None
        if self.rtp is not None:
            self.rtp.close()
            self.rtp = None
        if self.rtcp is not None:
            self.rtcp.close()
            self.rtcp = None
            _TalkUDP.active -= 1


def _sdp(body, *, direct=False):
    """Map go2rtc control IDs privately, exposing fixed track IDs to the NAS."""
    sections = []
    base = []
    for line in body.decode("latin-1").splitlines():
        if line.startswith("m="):
            sections.append([])
        if line and not sections:
            if not line.startswith(("a=control:", "a=recvonly", "a=sendonly", "a=sendrecv")):
                base.append(line)
        elif line:
            sections[-1].append(line)
    if not base or base[0] != "v=0":
        raise ProtocolError("invalid SDP")
    base.append("a=control:*")
    controls = {}
    opus_pt = None
    for section in sections:
        kind = section[0].split()[0]
        if kind not in ("m=video", "m=audio") or "a=sendonly" in section:
            continue
        track = 0 if kind == "m=video" else 1
        if track in controls:
            continue
        # Never follow an absolute SDP URI. Only go2rtc's numeric suffix
        # can be appended to the configured upstream URL.
        control = next((s[10:] for s in section if s.startswith("a=control:")), "")
        suffix = control.rsplit("/", 1)[-1]
        if not re.fullmatch(r"trackID=[0-9]{1,5}", suffix):
            raise ProtocolError("unsupported go2rtc control")
        controls[track] = suffix
        if direct and track == 1:
            match = next(
                (
                    m
                    for line in section
                    if (m := re.fullmatch(r"a=rtpmap:(\d+) opus/48000(?:/[12])?", line, re.I))
                    and m[1] in section[0].split()[3:]
                ),
                None,
            )
            if not match or int(match[1]) > 127:
                raise ProtocolError("expected camera Opus")
            opus_pt = int(match[1])
            base += [
                "m=audio 0 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "a=ptime:40",
                "a=recvonly",
                "a=control:trackID=1",
            ]
            continue
        base.extend(
            s
            for s in section
            if not s.startswith(
                ("a=control:", "a=recvonly", "a=sendonly", "a=sendrecv", "a=inactive")
            )
        )
        base += ["a=recvonly", f"a=control:trackID={track}"]
    if not controls:
        raise ProtocolError("no usable media")
    sdp = ("\r\n".join(base) + "\r\n").encode("latin-1")
    if direct:
        if 0 not in controls or opus_pt is None or b"H265/90000" not in sdp.upper():
            raise ProtocolError("camera media missing")
        return sdp, controls, opus_pt
    return sdp, controls


TALK_SDP = (
    b"m=audio 0 RTP/AVP 0 8\r\na=rtpmap:0 PCMU/8000\r\n"
    b"a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendonly\r\na=control:trackID=2\r\n"
)


class _Relay:
    def __init__(self, reader, writer, upstream, voice_factory, *, direct=True):
        self.reader, self.writer = reader, writer
        self.voice_factory = voice_factory
        self.voice = None
        self.url = upstream
        self.up_reader = self.up_writer = None
        self.direct = direct
        self.tracks = None
        self.track_channels = {}
        self.up_seq = 0
        self.up_session = ""
        self.session = str(secrets.randbelow(900000000) + 100000000)
        self.udp = None
        self.received = self.early = self.invalid = 0
        self.last_audio = 0
        self.media_start = None
        self.media_packets = [0, 0]  # Forwarded video and audio RTP only.
        self.media_last = [None, None]
        self.stage = "client"
        self.status = "-"
        self.sdp = None
        self.controls = {}
        self.backchannel = os.getenv("ALWAYS_BACKCHANNEL") == "1"
        self.play = False
        self.client_channels = {}
        self.outgoing = {}  # upstream source RTP/RTCP -> client channel
        self.reports = {}  # client RTCP -> upstream channel

    async def request(self, method, suffix="", headers=None, wait=True):
        # One upstream reader during negotiation, then only pump() reads.
        if wait:
            self.stage = method  # Only internal DESCRIBE, SETUP, PLAY calls.
        async with asyncio.timeout(10):
            if self.up_writer is None:
                url = urlsplit(self.url)
                if url.scheme != "rtsp" or not url.hostname or url.username is not None:
                    raise ProtocolError("expected a local RTSP upstream")
                self.up_reader, self.up_writer = await asyncio.open_connection(
                    url.hostname, url.port or 554, limit=MAX_HEADER
                )
            self.up_seq += 1
            fields = {
                "User-Agent": DIRECT_AGENT if self.direct else "test-relay",
                **(headers or {}),
            }
            if self.up_session:
                fields["Session"] = self.up_session
            target = self.url + ("/" + suffix if suffix else "")
            await _write(self.up_writer, f"{method} {target} RTSP/1.0", self.up_seq, fields)
            if not wait:
                return
            while True:
                msg = await _read(self.up_reader)
                if len(msg) == 2:
                    continue
                start, h, body = msg
                if not start.startswith("RTSP/"):
                    await self.server_request(start, h)
                    continue
                parts = start.split()
                if h["cseq"] != str(self.up_seq) or parts[:2] != ["RTSP/1.0", "200"]:
                    if len(parts) > 1 and re.fullmatch(r"[1-5][0-9]{2}", parts[1]):
                        self.status = parts[1]
                    raise ProtocolError("unexpected upstream response")
                if h.get("session"):
                    self.up_session = h["session"].split(";")[0].strip()
                self.stage = "client"
                return h, body

    async def describe(self):
        if self.sdp is None:
            _, body = await self.request("DESCRIBE", headers={"Accept": "application/sdp"})
            self.stage = "sdp"
            if self.direct:
                self.sdp, self.controls, pt = _sdp(body, direct=True)
                self.tracks = LiveTracks(pt)
            else:
                self.sdp, self.controls = _sdp(body)
            self.stage = "client"

    async def server_request(self, start, headers):
        ok = start.startswith(("OPTIONS ", "GET_PARAMETER "))
        status = "200 OK" if ok else "405 Method Not Allowed"
        await _write(self.up_writer, "RTSP/1.0 " + status, headers["cseq"])

    async def pump(self):
        loop = asyncio.get_running_loop()
        while True:
            msg = await _read(self.up_reader)
            if len(msg) == 2:
                channel, payload = msg
                if channel in self.outgoing:
                    track = self.track_channels.get(channel)
                    if self.tracks is not None:
                        # Original sender reports use a different clock. Do not
                        # inject their Opus/48k mapping into the PCMA/8k track.
                        if track is None:
                            continue
                        payload = self.tracks.forward(track, payload, SPEAKER.locked())
                        if payload is None:
                            continue
                    await _packet(self.writer, self.outgoing[channel], payload)
                    if track is not None and len(payload) > 12 and payload[0] >> 6 == 2:
                        self.media_packets[track] += 1
                        MEDIA_TOTAL[track] += 1
                        self.media_last[track] = loop.time()
            elif not msg[0].startswith("RTSP/"):
                await self.server_request(msg[0], msg[1])
            elif msg[0].split()[:2] != ["RTSP/1.0", "200"]:
                raise ProtocolError("upstream keepalive failed")

    async def heartbeat(self):
        while True:
            await asyncio.sleep(KEEPALIVE)
            # go2rtc only responds to OPTIONS once PLAY has started.
            await self.request("OPTIONS", wait=False)

    async def watch_video(self):
        """End just this session if no video arrives, even while control and audio flow."""
        loop = asyncio.get_running_loop()
        while True:
            last = self.media_last[0]
            deadline = (self.media_start if last is None else last) + VIDEO_TIMEOUT
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)

    def media_summary(self, reason):
        now = asyncio.get_running_loop().time()
        ages = [-1 if last is None else round((now - last) * 1000) for last in self.media_last]
        LOG.info(
            "Media ended reason=%s stage=%s duration_ms=%d video=%d audio=%d "
            "video_age_ms=%d audio_age_ms=%d",
            reason,
            self.stage,
            round((now - self.media_start) * 1000),
            *self.media_packets,
            *ages,
        )

    async def setup(self, track, channels):
        if not channels or (
            track not in self.client_channels
            and any(c in pair for pair in self.client_channels.values() for c in channels)
        ):
            return "461 Unsupported Transport"
        if track in self.client_channels:
            return (
                "200 OK"
                if self.client_channels[track] == channels
                else "455 Method Not Valid in This State"
            )
        if track == 2:
            if not self.backchannel:
                return "404 Not Found"
        else:
            if self.play:
                return "455 Method Not Valid in This State"
            await self.describe()
            if track not in self.controls:
                return "404 Not Found"
            h, _ = await self.request(
                "SETUP", self.controls[track], {"Transport": _pair((2 * track, 2 * track + 1))}
            )
            actual = _transport(h.get("transport", ""))
            if not actual or any(c in self.outgoing for c in actual):
                self.stage = "transport"
                raise ProtocolError("invalid upstream channels")
            self.outgoing.update(zip(actual, channels))
            self.track_channels[actual[0]] = track
            self.reports[channels[1]] = actual[1]
        self.client_channels[track] = channels
        return "200 OK"

    def local_pair(self):
        return all(
            (self.writer.get_extra_info(k) or ("",))[0] == LOOPBACK
            for k in ("peername", "sockname")
        )

    async def negotiate(self, track, spec):
        talk = track == 2
        tcp = _transport(spec, talk=talk)
        if talk:
            udp = _udp_offer(spec)
            if tcp and "interleaved" not in spec.lower():
                taken = {ch for pair in self.client_channels.values() for ch in pair}
                tcp = self.client_channels.get(2) or next(
                    ((i, i + 1) for i in range(0, 255, 2) if i not in taken and i + 1 not in taken),
                    None,
                )
            kind = "interleaved" if tcp else "udp" if udp else "unknown"
            LOG.info(
                "Talk offer type=%s client_port=%s interleaved=%s multicast=%s",
                kind,
                "client_port" in spec.lower(),
                "interleaved" in spec.lower(),
                "multicast" in spec.lower(),
            )
            if not self.backchannel:
                return "404 Not Found", None
            if self.udp is not None:
                if udp == self.udp.offer:
                    return "200 OK", self.udp.response
                return "455 Method Not Valid in This State", None
            if not tcp and udp and self.local_pair() and 2 not in self.client_channels:
                pair = _TalkUDP(self, udp)
                try:
                    await pair.open()
                except OSError:
                    return "453 Not Enough Bandwidth", None
                self.udp = pair
                return "200 OK", pair.response
        status = await self.setup(track, tcp)
        return status, _pair(tcp) if status == "200 OK" else None

    def talk_packet(self, payload, mode):
        if not self.play:
            self.early += 1
            return False
        packet = parse_rtp(payload)
        if not packet:
            self.invalid += 1
            if self.invalid == 1:
                LOG.info(
                    "Talk ignored malformed packet transport=%s pt=%d",
                    mode,
                    (payload[1] & 127) if len(payload) > 1 else -1,
                )
            return False
        self.received += 1
        self.last_audio = time.monotonic()
        if self.received == 1:
            LOG.info("Talk RTP transport=%s pt=%d samples=%d", mode, packet[0], len(packet[-1]))
        if self.voice is None:
            self.voice = self.voice_factory()
        self.voice.feed(payload)
        return True

    async def client_packet(self, channel, payload):
        if channel == self.client_channels.get(2, (-1, -1))[0]:
            self.talk_packet(payload, "tcp")
        elif self.play and channel in self.reports:
            await _packet(self.up_writer, self.reports[channel], payload)

    async def command(self, start, h, body):
        method = ""

        async def reply(status="200 OK", fields=None, data=b""):
            if not status.startswith("2") or (
                self.backchannel and method not in ("GET_PARAMETER", "OPTIONS")
            ):
                safe_method = (
                    method
                    if method in PUBLIC.split(", ") + ["RECORD", "SET_PARAMETER"]
                    else "other"
                )
                LOG.info("RTSP reply %s status=%s", safe_method, status[:3])
            await _write(self.writer, "RTSP/1.0 " + status, h["cseq"], fields, data)

        parts = start.split()
        if len(parts) != 3 or parts[2] != "RTSP/1.0":
            return await reply("400 Bad Request")
        method, uri, _ = parts
        dedicated = (
            self.backchannel and not self.outgoing and (self.udp or 2 in self.client_channels)
        )
        record = method == "RECORD" and dedicated and self.local_pair() and "session" in h
        if method not in PUBLIC.split(", ") and not record:
            return await reply("405 Method Not Allowed", {"Allow": PUBLIC})
        if body and method != "GET_PARAMETER":
            return await reply("400 Bad Request")
        if "session" in h and h["session"].split(";")[0].strip() != self.session:
            return await reply("454 Session Not Found")
        url = urlsplit(uri)
        path = url.path.rstrip("/")
        match = re.fullmatch(PATH + r"/trackID=([012])", path)
        if not (path == PATH or match or (uri == "*" and method in ("OPTIONS", "GET_PARAMETER"))):
            return await reply("404 Not Found")
        required = BACK in (t.strip().lower() for t in h.get("require", "").split(","))
        track = int(match[1]) if match else None
        if method == "TEARDOWN":
            LOG.info(
                "RTSP %s Require=%s track=%s",
                method,
                required,
                ("video", "audio", "talk")[track] if track is not None else "-",
            )
        fields = {"Session": self.session} if self.client_channels or self.udp else {}
        if method == "OPTIONS":
            return await reply(fields={**fields, "Public": PUBLIC})
        if method == "GET_PARAMETER":
            return await reply(fields=fields)
        if method == "DESCRIBE":
            await self.describe()
            self.backchannel |= required
            host = url.netloc.rsplit("@", 1)[-1]
            if not host:
                addr, port, *_ = self.writer.get_extra_info("sockname")
                host = f"[{addr}]:{port}" if ":" in addr else f"{addr}:{port}"
            if not re.fullmatch(r"[A-Za-z0-9._:\[\]-]+", host):
                return await reply("400 Bad Request")
            return await reply(
                fields={"Content-Type": "application/sdp", "Content-Base": f"rtsp://{host}{PATH}/"},
                data=self.sdp + (TALK_SDP if self.backchannel else b""),
            )
        if method == "SETUP":
            if track is None:
                return await reply("459 Aggregate Operation Not Allowed")
            self.backchannel |= required
            status, response = await self.negotiate(track, h.get("transport", ""))
            if status != "200 OK":
                return await reply(status)
            LOG.info("RTSP SETUP Require=%s track=%s", required, ("video", "audio", "talk")[track])
            return await reply(
                fields={"Session": self.session + ";timeout=60", "Transport": response}
            )
        if method == "PLAY" or record:
            if not self.client_channels and not self.udp:
                return await reply("455 Method Not Valid in This State")
            if not self.play and self.outgoing:
                await self.request("PLAY")
            elif not self.outgoing and self.up_writer:
                # A dedicated talk session needs no reader on the camera.
                self.up_writer.close()
                self.up_writer = None
            await reply(fields=fields)
            self.play = True
            LOG.info("RTSP %s Require=%s track=-", method, required)
            return
        if method == "TEARDOWN":
            await reply(fields=fields)
            if track == 2 and self.outgoing:
                # Ending just the speaker must not end a combined recorder.
                if self.udp:
                    self.udp.close()
                    self.udp = None
                if self.voice:
                    self.voice.close()
                    self.voice = None
                self.client_channels.pop(2, None)
                return
            return "stop"

    async def client_loop(self):
        streaming = self.play
        while streaming == self.play:
            try:
                async with asyncio.timeout(90 if streaming else 20):
                    msg = await _read(self.reader)
            except TimeoutError:
                if streaming and self.udp and time.monotonic() - self.last_audio < 10:
                    continue
                raise
            if len(msg) == 2:
                await self.client_packet(*msg)
            elif await self.command(*msg) == "stop":
                return

    async def run(self):
        await self.client_loop()
        if self.play:
            tasks = [asyncio.create_task(self.client_loop(), name="client")]
            if self.outgoing:
                self.media_start = asyncio.get_running_loop().time()
                tasks.extend(
                    [
                        asyncio.create_task(self.pump(), name="pump"),
                        asyncio.create_task(self.heartbeat(), name="heartbeat"),
                    ]
                )
                if 0 in self.client_channels:
                    tasks.append(asyncio.create_task(self.watch_video(), name="video"))
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in tasks:
                    if task in done:
                        self.stage = task.get_name()
                        task.result()
                        return "video_stall" if self.stage == "video" else "teardown"
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def relay(reader, writer, upstream: str, voice_factory, *, direct=True):
    """Serve one source-restricted NAS connection and close both ends on exit."""
    conn = _Relay(reader, writer, upstream, voice_factory, direct=direct)
    reason = "error"
    try:
        reason = await conn.run() or "teardown"
    except asyncio.CancelledError:
        reason = "cancelled"
        raise
    except asyncio.IncompleteReadError:
        reason = "eof"
    except TimeoutError:
        reason = "timeout"
    except ConnectionRefusedError:
        reason = "refused"
    except ConnectionError:
        reason = "connection"
    except (ProtocolError, asyncio.LimitOverrunError, ValueError):
        reason = "protocol"
    except OSError:
        reason = "io"
    finally:
        if conn.media_start is not None:
            conn.media_summary(reason)
        elif conn.stage != "client" and reason not in ("cancelled", "teardown"):
            _startup_error(conn.stage, reason, conn.status)
        if conn.tracks:
            conn.tracks.close()
        if conn.udp:
            conn.udp.close()
        if conn.backchannel:
            LOG.info(
                "Talk session transport=%s play=%s packets=%d early=%d invalid=%d",
                "udp" if conn.udp else "tcp" if 2 in conn.client_channels else "none",
                conn.play,
                conn.received,
                conn.early,
                conn.invalid,
            )
        writer.close()
        try:
            if conn.voice is not None:
                conn.voice.close()
            if conn.up_writer and conn.up_session:
                try:
                    async with asyncio.timeout(1):
                        await conn.request("TEARDOWN", wait=False)
                except (OSError, TimeoutError):
                    pass
        finally:
            if conn.up_writer:
                conn.up_writer.close()
            try:
                async with asyncio.timeout(2):
                    await writer.wait_closed()
                    if conn.up_writer:
                        await conn.up_writer.wait_closed()
            except (OSError, TimeoutError):
                pass
