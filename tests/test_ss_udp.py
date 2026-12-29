"""Surveillance Station UDP talkback. Local fake RTSP, camera and speaker only."""

import asyncio
import re
import socket
import unittest

import test_relay as fixture

LOCAL = "127.0.0.1"
MULAW = fixture.RTP
ALAW = b"\x80\x08\x00\x01\x00\x00\x00\xa0" + bytes(4) + b"\xd5" * 160


class TestTalkUDP(unittest.IsolatedAsyncioTestCase):
    # Reuse the loopback harness without collecting its existing TCP cases twice.
    asyncSetUp = fixture.TestRelay.asyncSetUp
    asyncTearDown = fixture.TestRelay.asyncTearDown
    handle = fixture.TestRelay.handle
    factory = fixture.TestRelay.factory
    fake_camera = fixture.TestRelay.fake_camera
    call = fixture.TestRelay.call

    def udp(self, host=LOCAL, port=0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.bind((host, port))
        return sock

    def client_port(self):
        for _ in range(64):
            s = self.udp()
            port = s.getsockname()[1]
            if port % 2 == 0:
                try:
                    self.udp(port=port + 1)
                    return s, port
                except OSError:
                    pass
            s.close()
        self.fail("Cannot reserve adjacent loopback UDP ports")

    async def prepare(self, proto):
        _, body = await self.call("DESCRIBE", fields=fixture.REQUIRE)
        self.assertIn(b"a=sendonly", body)
        self.assertIn(b"a=control:trackID=2", body)
        sender, port = self.client_port()
        pair = f"client_port={port}-{port + 1}"
        h, _ = await self.call(
            "SETUP", fixture.CLIENT + "/trackID=2", {"Transport": f"{proto};unicast;{pair}"}
        )
        transport = h["transport"].lower()
        self.assertIn("unicast", transport)
        self.assertIn(pair, transport)
        self.assertNotIn("interleaved=", transport)
        m = re.search(r"(?:^|;)\s*server_port=(\d+)-(\d+)(?:;|$)", transport)
        self.assertIsNotNone(m)
        rtp, rtcp = map(int, m.groups())
        self.assertTrue(1024 <= rtp < rtcp <= 65535)
        self.assertEqual(rtcp, rtp + 1)
        self.assertTrue(self.session)
        return sender, rtp, rtcp

    async def roundtrip(self, proto):
        sender, rtp, rtcp = await self.prepare(proto)
        sender.sendto(MULAW, (LOCAL, rtp))
        await asyncio.sleep(0.04)
        await self.call("PLAY")
        sender.sendto(MULAW, (LOCAL, rtcp))
        sender.sendto(fixture.RR, (LOCAL, rtp))
        sender.sendto(b"short", (LOCAL, rtp))
        sender.sendto(b"\x80\x63" + MULAW[2:], (LOCAL, rtp))
        await asyncio.sleep(0.05)
        self.assertFalse(self.voices)
        # Some SS builds originate media from another local ephemeral port.
        source = self.udp()
        source.sendto(MULAW, (LOCAL, rtp))
        source.sendto(ALAW, (LOCAL, rtp))
        async with asyncio.timeout(2):
            while not self.voices or len(self.voices[0].packets) < 2:
                await asyncio.sleep(0.01)
        await self.call("TEARDOWN")
        await asyncio.wait_for(self.done.wait(), 2)
        self.assertEqual(len(self.voices), 1)
        self.assertEqual(self.voices[0].packets, [MULAW, ALAW])
        self.assertTrue(self.voices[0].closed)
        self.assertEqual([request[0] for request in self.requests], ["DESCRIBE"])
        # The event loop can finish closing datagram transports on its next tick.
        await asyncio.sleep(0.03)
        for port in (rtp, rtcp):
            self.udp(port=port).close()

    async def test_implicit_udp(self):
        await self.roundtrip("RTP/AVP")

    async def test_explicit_udp(self):
        await self.roundtrip("RTP/AVP/UDP")

    async def test_reject_wrong_source_address(self):
        # No off-device traffic. Use a different 127/8 alias as a non-peer.
        try:
            other = self.udp("127.0.0.2")
        except OSError:
            self.skipTest("No secondary loopback source on this platform")
        _, rtp, _ = await self.prepare("RTP/AVP")
        await self.call("PLAY")
        other.sendto(MULAW, (LOCAL, rtp))
        await asyncio.sleep(0.05)
        self.assertFalse(self.voices)
        await self.call("TEARDOWN")

    async def test_no_udp_for_media_multicast_or_remote_destination(self):
        await self.call("DESCRIBE", fields=fixture.REQUIRE)
        _, port = self.client_port()
        pair = f"client_port={port}-{port + 1}"
        for track, mode in (
            (0, "unicast"),
            (1, "unicast"),
            (2, "multicast"),
            (2, "unicast;destination=192.0.2.10"),
        ):
            with self.subTest(track=track, mode=mode):
                await self.call(
                    "SETUP",
                    f"{fixture.CLIENT}/trackID={track}",
                    {"Transport": f"RTP/AVP;{mode};{pair}"},
                    461,
                )
        self.assertFalse(self.voices)
        self.assertEqual([r[0] for r in self.requests], ["DESCRIBE"])

    async def test_implicit_tcp_single_channel(self):
        await self.call("DESCRIBE", fields=fixture.REQUIRE)
        h, _ = await self.call(
            "SETUP",
            fixture.CLIENT + "/trackID=2",
            {**fixture.REQUIRE, "Transport": 'RTP/AVP;interleaved=3;mode="PLAY"'},
        )
        self.assertIn("interleaved=3-4", h["transport"])
        await self.call("PLAY", fields=fixture.REQUIRE)
        await fixture.relay._packet(self.writer, 3, MULAW)
        await self.call("TEARDOWN")
        await self.done.wait()
        self.assertEqual(self.voices[0].packets, [MULAW])

    async def test_tcp_channel_assignment_and_record(self):
        await self.call("DESCRIBE", fields=fixture.REQUIRE)
        h, _ = await self.call(
            "SETUP", fixture.CLIENT + "/trackID=2", {"Transport": "RTP/AVP/TCP;unicast"}
        )
        self.assertIn("interleaved=0-1", h["transport"])
        await self.call("RECORD", fields={"Session": "wrong"}, expected=454)
        await self.call("RECORD")
        await fixture.relay._packet(self.writer, 0, ALAW)
        await self.call("TEARDOWN")
        await self.done.wait()
        self.assertEqual(self.voices[0].packets, [ALAW])
        self.assertEqual([r[0] for r in self.requests], ["DESCRIBE"])

    async def test_early_disconnect_releases_ports(self):
        _, rtp, rtcp = await self.prepare("RTP/AVP")
        self.writer.close()
        await asyncio.wait_for(self.done.wait(), 2)
        await asyncio.sleep(0.03)
        for port in (rtp, rtcp):
            self.udp(port=port).close()
        self.assertFalse(self.voices)

    async def test_repeated_setup_and_source_pinning(self):
        sender, rtp, rtcp = await self.prepare("RTP/AVP")
        port = sender.getsockname()[1]
        h, _ = await self.call(
            "SETUP",
            fixture.CLIENT + "/trackID=2",
            {"Transport": f"RTP/AVP;unicast;client_port={port}-{port + 1}"},
        )
        self.assertIn(f"server_port={rtp}-{rtcp}", h["transport"])
        await self.call("PLAY")
        sender.sendto(MULAW, (LOCAL, rtp))
        async with asyncio.timeout(2):
            while not self.voices:
                await asyncio.sleep(0.01)
        self.udp().sendto(ALAW, (LOCAL, rtp))
        await asyncio.sleep(0.04)
        await self.call("TEARDOWN")
        self.assertEqual(self.voices[0].packets, [MULAW])
        self.assertEqual(fixture.relay._TalkUDP.active, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
