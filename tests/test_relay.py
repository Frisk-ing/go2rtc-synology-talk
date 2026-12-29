"""RTSP relay tests with loopback-only fake NAS and go2rtc endpoints."""

import asyncio
import os
import unittest
from unittest.mock import patch

import relay

SDP = b"""v=0
o=- 1 1 IN IP4 0.0.0.0
s=go2rtc
t=0 0
a=control:rtsp://upstream/stream/
m=video 0 RTP/AVP 96
a=rtpmap:96 H265/90000
a=fmtp:96 sprop-vps=a
a=recvonly
a=control:rtsp://upstream/stream/trackID=0
m=audio 0 RTP/AVP 97
a=rtpmap:97 PCMA/8000
a=control:trackID=1
""".replace(b"\n", b"\r\n")
CLIENT = "rtsp://localhost:8664/camera01"
REQUIRE = {"Require": "www.onvif.org/ver20/backchannel"}
RTP = b"\x80\x80" + bytes(10) + bytes([255]) * 160
RR = b"\x80\xc9\x00\x01" + bytes(4)


class Voice:
    def __init__(self):
        self.packets = []
        self.closed = False

    def feed(self, packet):
        self.packets.append(packet)

    def close(self):
        self.closed = True


class TestRelay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = patch.dict(os.environ, {"ALWAYS_BACKCHANNEL": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.requests, self.feedback, self.voices = [], [], []
        self.done = asyncio.Event()
        self.server_answer = asyncio.Event()
        self.closed = asyncio.Event()
        self.seq = 201
        self.session = ""
        self.relay_errors = []
        self.up = await asyncio.start_server(self.fake_camera, "127.0.0.1", 0)
        self.url = "rtsp://127.0.0.1:%d/test_pcma" % self.up.sockets[0].getsockname()[1]
        self.proxy = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.reader, self.writer = await asyncio.open_connection(
            "127.0.0.1", self.proxy.sockets[0].getsockname()[1]
        )

    def factory(self):
        voice = Voice()
        self.voices.append(voice)
        return voice

    async def handle(self, reader, writer):
        try:
            await relay.relay(reader, writer, self.url, self.factory, direct=False)
        except Exception as exc:
            self.relay_errors.append(exc)
        finally:
            self.done.set()

    async def asyncTearDown(self):
        self.writer.close()
        await self.writer.wait_closed()
        await asyncio.wait_for(self.done.wait(), 2)
        self.up.close()
        self.proxy.close()
        await self.up.wait_closed()
        await self.proxy.wait_closed()
        if self.requests:
            await asyncio.wait_for(self.closed.wait(), 2)
        self.assertFalse(self.relay_errors)

    async def fake_camera(self, reader, writer):
        try:
            while True:
                msg = await relay._read(reader)
                if len(msg) == 2:
                    self.feedback.append(msg)
                    continue
                line, fields, _ = msg
                if line.startswith("RTSP/"):
                    if fields["cseq"] == "941":
                        self.server_answer.set()
                    continue
                method, uri, _ = line.split()
                self.requests.append((method, uri, fields))
                hdr, body = {}, b""
                if method == "DESCRIBE":
                    hdr = {"Content-Type": "application/sdp", "Content-Base": "rtsp://upstream/"}
                    body = SDP
                elif method == "SETUP":
                    index = int(uri[-1])
                    hdr["Transport"] = relay._pair((10 + index * 2, 11 + index * 2))
                    hdr["Session"] = f"fake-{index};timeout=60"
                elif method == "TEARDOWN":
                    break
                await relay._write(writer, "RTSP/1.0 200 OK", fields["cseq"], hdr, body)
                if method == "PLAY":
                    for ch in (10, 11, 12, 13):
                        await relay._packet(writer, ch, bytes([ch]) * 1400)
                    await relay._write(writer, "OPTIONS * RTSP/1.0", 941)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            self.closed.set()

    async def call(self, method, uri=CLIENT, fields=None, expected=200):
        self.seq += 3
        headers = {"Session": self.session} if self.session else {}
        headers.update(fields or {})
        await relay._write(self.writer, f"{method} {uri} RTSP/1.0", self.seq, headers)
        line, h, body = await asyncio.wait_for(relay._read(self.reader), 2)
        self.assertEqual(int(line.split()[1]), expected)
        self.assertEqual(h["cseq"], str(self.seq))
        if "session" in h:
            session = h["session"].split(";")[0]
            self.assertEqual(session, self.session or session)
            self.session = session
        return h, body

    async def setup(self, track, channel, expected=200):
        tr = {"Transport": relay._pair((channel, channel + 1))}
        h, _ = await self.call("SETUP", f"{CLIENT}/trackID={track}", tr, expected)
        if expected == 200:
            self.assertEqual(h["transport"], tr["Transport"])

    async def test_recording(self):
        with patch.object(relay, "KEEPALIVE", 0.04):
            await self.call("OPTIONS", "*")
            h, body = await self.call("DESCRIBE", fields={"Authorization": "Basic test"})
            self.assertEqual(h["content-base"], CLIENT + "/")
            self.assertNotIn(b"upstream", body)
            self.assertEqual(body.count(b"a=recvonly"), 2)
            self.assertNotIn(b"sendonly", body)
            self.assertIn(b"sprop-vps=a", body)
            await self.setup(2, 4, 404)
            await self.setup(1, 6)
            await self.setup(0, 2)
            await self.call("PLAY")
            for down, up in ((2, 10), (3, 11), (6, 12), (7, 13)):
                self.assertEqual(
                    await asyncio.wait_for(relay._read(self.reader), 1), (down, bytes([up]) * 1400)
                )
            await relay._packet(self.writer, 7, RR)
            await relay._packet(self.writer, 2, RTP)
            await asyncio.wait_for(self.server_answer.wait(), 1)
            await asyncio.sleep(0.10)
            await self.call("GET_PARAMETER")
            await self.call("OPTIONS")
            await self.call("TEARDOWN")
            await asyncio.wait_for(self.closed.wait(), 1)
            self.assertEqual(self.feedback, [(13, RR)])
            self.assertEqual(self.requests[1][1], self.url + "/trackID=1")
            self.assertEqual(self.requests[3][2]["session"], "fake-0")
            self.assertIn("OPTIONS", [method for method, *_ in self.requests])
            self.assertEqual(self.requests[-1][0], "TEARDOWN")
            for i, (_, uri, fields) in enumerate(self.requests, 1):
                self.assertTrue(uri.startswith(self.url))
                self.assertEqual(fields["cseq"], str(i))
                self.assertNotIn("authorization", fields)
            self.assertFalse(self.voices)

    async def test_talk_only(self):
        _, body = await self.call("DESCRIBE", fields=REQUIRE)
        self.assertIn(b"m=audio 0 RTP/AVP 0 8", body)
        self.assertEqual(body.count(b"a=sendonly"), 1)
        await self.setup(2, 10)
        await relay._packet(self.writer, 10, RTP)
        await self.call("PLAY")
        await asyncio.wait_for(self.closed.wait(), 1)
        for payload in (
            b"short",
            b"\x80\x63" + RTP[2:],
            b"\x90\x00" + RTP[2:12],
            b"\xa0\x00" + RTP[2:12] + b"\x00",
            RR,
        ):
            await relay._packet(self.writer, 10, payload)
        await relay._packet(self.writer, 11, RTP)
        await self.call("GET_PARAMETER")
        self.assertFalse(self.voices)
        alaw = b"\x80\x08" + RTP[2:]
        await relay._packet(self.writer, 10, RTP)
        await relay._packet(self.writer, 10, alaw)
        await self.call("TEARDOWN")
        await asyncio.wait_for(self.done.wait(), 1)
        self.assertEqual(len(self.voices), 1)
        self.assertEqual(self.voices[0].packets, [RTP, alaw])
        self.assertTrue(self.voices[0].closed)
        self.assertEqual([r[0] for r in self.requests], ["DESCRIBE"])

    async def test_combined(self):
        await self.call("DESCRIBE", fields=REQUIRE)
        await self.setup(2, 0)
        await self.setup(0, 0, 461)
        await self.setup(0, 14)
        await self.call("PLAY")
        for channel in (14, 15):
            msg = await asyncio.wait_for(relay._read(self.reader), 1)
            self.assertEqual(msg[0], channel)
        await relay._packet(self.writer, 0, RTP)
        await self.call("GET_PARAMETER")
        self.assertEqual(self.voices[0].packets, [RTP])
        self.writer.close()
        await asyncio.wait_for(self.done.wait(), 1)
        self.assertTrue(self.voices[0].closed)

    async def test_disallowed(self):
        for method in ("RECORD", "ANNOUNCE", "SET_PARAMETER", "DELETE"):
            await self.call(method, expected=405)
        await self.call("DESCRIBE", "rtsp://example.org/other", expected=404)
        await self.call("PLAY", expected=455)
        await self.call(
            "SETUP", CLIENT + "/trackID=0", {"Transport": "RTP/AVP;unicast;client_port=80-81"}, 461
        )
        self.writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 7\r\nX: " + b"x" * 17000 + b"\r\n\r\n")
        await asyncio.wait_for(self.done.wait(), 1)
        self.assertFalse(self.requests)

    async def test_compatibility(self):
        with patch.dict(os.environ, {"ALWAYS_BACKCHANNEL": "1"}):
            self.assertTrue(relay._Relay(None, None, self.url, self.factory).backchannel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
