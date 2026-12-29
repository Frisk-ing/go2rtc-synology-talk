"""Loopback-only protocol check. No media files or microphone access."""

import http.client
import json
import re
import secrets
import socket
import struct
import time
from contextlib import contextmanager, suppress
from xml.etree import ElementTree as ET

from settings import DIRECT_AGENT, HOST, PROFILE, SETTINGS

SOAP = b"""<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
    xmlns:trt="http://www.onvif.org/ver10/media/wsdl">
    <s:Body><trt:GetAudioOutputConfigurations/></s:Body></s:Envelope>"""
REQUIRE = "Require: www.onvif.org/ver20/backchannel"


def _require(condition, code):
    if not condition:
        raise _Failed(code)


class _Failed(Exception):
    """Only fixed, non-sensitive status strings may reach the report."""


def _http(port, path, body=None):
    conn = http.client.HTTPConnection(HOST, port, timeout=3)
    try:
        if body:
            conn.request(
                "POST", path, body, {"Content-Type": "application/soap+xml; charset=utf-8"}
            )
        else:
            conn.request("GET", path)
        response = conn.getresponse()
        _require(response.status == 200, "http_status")
        data = response.read(1048577)
        _require(len(data) <= 1048576, "http_limit")
        return data
    finally:
        conn.close()


def _status():
    streams = json.loads(_http(SETTINGS.api_port, "/api/streams"))
    raw = streams.get(SETTINGS.stream)
    _require(isinstance(raw, dict), "stream_not_found")
    clients = {
        c["id"]: int(c.get("bytes_send") or 0)
        for c in raw.get("consumers") or []
        if c.get("id") is not None and c.get("user_agent") == DIRECT_AGENT
    }
    tx = {
        p["id"]: int(p.get("bytes_send") or 0)
        for p in raw.get("producers") or []
        if p.get("id") is not None
    }
    # Keep diagnostics scoped to this stream. Refuse to compete with other readers.
    readers = {
        c["id"]
        for c in raw.get("consumers") or []
        if c.get("id") is not None
        and c.get("user_agent") not in ("go2rtc/ffmpeg", DIRECT_AGENT)
        and c.get("format_name") != "keyframe"
    }
    return clients, tx, readers


def _section(sdp, kind, direction, codec):
    for part in re.split(r"(?m)^m=", sdp.replace("\r", ""))[1:]:
        lines = part.splitlines()
        fields = lines[0].split()
        if fields[0] != kind or "a=" + direction not in lines:
            continue
        track = next((s[10:] for s in lines if s.startswith("a=control:")), "")
        if not re.fullmatch("trackID=[012]", track):
            continue
        for value in fields[3:]:
            if not value.isdecimal() or int(value) > 127:
                continue
            fmt = next(
                (
                    s.split(None, 1)[1].upper()
                    for s in lines
                    if s.startswith("a=rtpmap:" + value + " ") and len(s.split()) == 2
                ),
                {"0": "PCMU/8000", "8": "PCMA/8000"}.get(value, ""),
            )
            if fmt == codec or fmt == codec + "/1":
                return track, int(value)
    raise _Failed("missing_track_" + codec.split("/")[0])


class _Client:
    def __init__(self, sock, reader, port):
        self.sock, self.reader = sock, reader
        self.url = f"rtsp://{HOST}:{port}/{PROFILE}"
        self.session = ""
        self.cseq = 0

    def request(self, method, track="", extra=()):
        self.cseq += 1
        target = self.url + ("/" + track if track else "")
        lines = [f"{method} {target} RTSP/1.0", f"CSeq: {self.cseq}", *extra]
        if self.session:
            lines.append("Session: " + self.session)
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        if method == "TEARDOWN":
            return
        _require(self.reader.readline(512).split()[:2] == [b"RTSP/1.0", b"200"], "rtsp_" + method)
        fields = {}
        for _ in range(50):
            line = self.reader.readline(2048)
            if line == b"\r\n":
                break
            _require(b":" in line, "rtsp_headers")
            name, value = line.decode("latin1").split(":", 1)
            fields[name.lower()] = value.strip()
        else:
            raise _Failed("rtsp_headers")
        _require(fields.get("cseq") == str(self.cseq), "rtsp_sequence")
        if "session" in fields:
            sid = fields["session"].split(";")[0]
            _require(
                re.fullmatch("[a-zA-Z0-9_-]{1,128}", sid)
                and (not self.session or self.session == sid),
                "rtsp_session",
            )
            self.session = sid
        size = int(fields.get("content-length", "0"))
        _require(0 <= size <= 65536, "rtsp_length")
        data = self.reader.read(size)
        _require(len(data) == size, "rtsp_eof")
        return fields, data.decode("latin1")

    def setup(self, track, channel, back=False):
        transport = f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"
        opts = ["Transport: " + transport]
        if back:
            opts.append(REQUIRE)
        h, _ = self.request("SETUP", track, opts)
        _require(self.session and h.get("transport") == transport, "rtsp_channel")


@contextmanager
def _client(port):
    with socket.create_connection((HOST, port), timeout=6) as sock, sock.makefile("rb") as reader:
        client = _Client(sock, reader, port)
        try:
            yield client
        finally:
            if client.session:
                with suppress(OSError):
                    client.request("TEARDOWN")


def _preview(port, report):
    with _client(port) as client:
        _, sdp = client.request("DESCRIBE", extra=["Accept: application/sdp"])
        vtrack, vpt = _section(sdp, "video", "recvonly", "H265/90000")
        atrack, apt = _section(sdp, "audio", "recvonly", "PCMA/8000")
        client.setup(vtrack, 0)
        client.setup(atrack, 2)
        client.request("PLAY")
        deadline = time.monotonic() + 5
        pending = {0: (vpt, "video"), 2: (apt, "audio")}
        while pending:
            _require(time.monotonic() < deadline, "media_timeout")
            framing = client.reader.read(4)
            _require(len(framing) == 4 and framing[0] == 36, "rtp_framing")
            channel, size = struct.unpack("!BH", framing[1:])
            # Inspect RTP headers only. Discard the rest without retaining any frames.
            rtp = client.reader.read(min(size, 12))
            if size > 12:
                _require(len(client.reader.read(size - 12)) == size - 12, "rtp_eof")
            if channel in pending and size > 12 and rtp[0] >> 6 == 2:
                pt, name = pending[channel]
                _require(rtp[1] & 127 == pt, "rtp_codec")
                report[name] = True
                del pending[channel]


def _send_silence(client, pt, tx, report, udp=None):
    _require(pt == 0, "unexpected_pcmu_type")
    seq, ts, ssrc = secrets.randbits(16), secrets.randbits(32), secrets.randbits(32)
    for n in range(15):
        packet = (
            struct.pack(
                "!BBHII",
                128,
                128 if n == 0 else 0,
                (seq + n) & 65535,
                (ts + n * 160) & 0xFFFFFFFF,
                ssrc,
            )
            + b"\xff" * 160
        )
        if udp is None:
            client.sock.sendall(struct.pack("!BBH", 36, 4, len(packet)) + packet)
        else:
            udp.send(packet)
        time.sleep(0.020)
    report["silent_frames"] = 15
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        _, now, _ = _status()
        delta = sum(max(0, count - tx.get(pid, 0)) for pid, count in now.items())
        report["silent_bytes_sent"] = max(report["silent_bytes_sent"], delta)
        if delta > 0:
            # Keep the TCP session up long enough for all 15 frames to drain.
            time.sleep(0.5)
            _, final, _ = _status()
            delta = sum(max(0, count - tx.get(pid, 0)) for pid, count in final.items())
            report["silent_bytes_sent"] = max(report["silent_bytes_sent"], delta)
            return
        time.sleep(0.05)
    raise _Failed("no_uplink_bytes_observed")


def _udp_setup(client, track, udp):
    udp.bind((HOST, 0))
    port = udp.getsockname()[1]
    _require(1024 <= port <= 65534, "client_port")
    tr = f"RTP/AVP;unicast;client_port={port}-{port + 1}"
    h, _ = client.request("SETUP", track, [REQUIRE, "Transport: " + tr])
    transport = h.get("transport", "")
    match = re.search(r"(?:^|;)server_port=(\d+)-(\d+)(?:;|$)", transport)
    _require(client.session and transport.startswith(tr + ";") and match, "udp_transport")
    a, b = map(int, match.groups())
    _require(1024 <= a < b <= 65535 and b == a + 1, "server_port")
    udp.connect((HOST, a))
    return a, b


def check(http_port, rtsp_port, silent=False, udp_talk=False, preview_only=False):
    """Run in a worker thread. Only explicit silent=True transmits synthetic silence."""
    report = dict(
        ok=False,
        stage="onvif",
        onvif_audio_output=False,
        video=False,
        audio=False,
        backchannel=False,
        silent_frames=0,
        silent_bytes_sent=0,
        released=None,
        recording_advanced=False,
    )
    before = None
    try:
        http_port, rtsp_port = int(http_port), int(rtsp_port)
        _require(0 < http_port < 65536 and 0 < rtsp_port < 65536, "ports")
        answer = ET.fromstring(_http(http_port, "/onvif/media_service", SOAP))
        outputs = answer.findall(".//{*}GetAudioOutputConfigurationsResponse/{*}Configurations")
        _require(
            any(c.get("token") and c.findtext("{*}OutputToken") for c in outputs),
            "no_output_config",
        )
        report["onvif_audio_output"] = True
        if silent:
            _require(not preview_only, "preview_cannot_transmit")
            _require(
                json.loads(_http(http_port, "/health")).get("silent_only") is True, "mute_required"
            )
        if not preview_only:
            report["stage"] = "recording"
            before, _, _ = _status()
            _require(before, "no_recorder")
        report["stage"] = "preview"
        _preview(rtsp_port, report)
        report["stage"] = "talk_sdp"
        if udp_talk:
            # Check the existing TCP path as well, without sending any media.
            with _client(rtsp_port) as client:
                _, sdp = client.request("DESCRIBE", extra=["Accept: application/sdp", REQUIRE])
                track, pt = _section(sdp, "audio", "sendonly", "PCMU/8000")
                client.setup(track, 4, back=True)
                client.request("PLAY", extra=[REQUIRE])
                report["tcp_setup"] = True
        with _client(rtsp_port) as client, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            client.request("OPTIONS")
            _, sdp = client.request("DESCRIBE", extra=["Accept: application/sdp", REQUIRE])
            track, pt = _section(sdp, "audio", "sendonly", "PCMU/8000")
            if udp_talk:
                report["stage"] = "udp_setup"
                ports = _udp_setup(client, track, udp)
                report["udp_setup"] = True
            else:
                client.setup(track, 4, back=True)
            client.request("PLAY", extra=[REQUIRE])
            report["backchannel"] = True
            if silent is True:
                report["stage"] = "silent_uplink"
                _, tx, readers = _status()
                _require(not readers, "raw_busy")
                _send_silence(client, pt, tx, report, udp if udp_talk else None)
        if udp_talk:
            time.sleep(0.15)
            report["stage"] = "udp_release"
            for port in ports:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind((HOST, port))
            report["udp_released"] = True
        if silent is True:
            report["stage"] = "release"
            report["released"] = False
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                _, _, active = _status()
                if not active:
                    report["released"] = True
                    break
                time.sleep(0.12)
            _require(report["released"], "session_still_open")
        report["stage"] = "continuity"
        time.sleep(1.2)
    except Exception as exc:
        report["error"] = str(exc) if isinstance(exc, _Failed) else type(exc).__name__
    finally:
        if before:
            try:
                after, _, _ = _status()
                report["recording_advanced"] = all(after.get(i, 0) > n for i, n in before.items())
            except Exception:
                pass
            if not report["recording_advanced"]:
                report.setdefault("error", "recording_not_verified")
    if "error" not in report:
        report.update(ok=True, stage="complete")
    return report
