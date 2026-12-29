"""No device access. Includes synthetic camera resets and simultaneous talk."""

import unittest
import warnings
from array import array

import downlink as dl
import relay
import test_relay as rig
from fast_codec import TABLES, encode_opus


def rtp(seq, ts, ssrc, body, pt=97):
    return dl.HEADER.pack(128, pt, seq & 65535, ts & 0xFFFFFFFF, ssrc) + body


class Direct(unittest.TestCase):
    def setUp(self):
        self.tracks = dl.LiveTracks(97)
        self.addCleanup(self.tracks.close)

    def test_all_alaw(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                import audioop
            except ImportError:
                self.skipTest("reference for Python 3.12")
        self.assertEqual(dl.ALAW, audioop.lin2alaw(array("h", range(-32768, 32768)).tobytes(), 2))

    def test_sdp_direction_only(self):
        s = rig.SDP.replace(b"PCMA/8000", b"OPUS/48000/2") + (
            b"m=audio 0 RTP/AVP 98\r\na=rtpmap:98 OPUS/48000/2\r\na=sendonly\r\na=control:trackID=2\r\n"
        )
        sdp, ctrl, pt = relay._sdp(s, direct=True)
        self.assertEqual(pt, 97)
        self.assertEqual(ctrl, {0: "trackID=0", 1: "trackID=1"})
        self.assertIn(b"a=rtpmap:8 PCMA/8000", sdp)
        self.assertIn(b"sprop-vps=a", sdp)
        self.assertNotIn(b"OPUS", sdp)
        with self.assertRaises(relay.ProtocolError):
            relay._sdp(rig.SDP, direct=True)

    def test_20ms_decode_rebase_and_wrap(self):
        for i, body in enumerate(encode_opus([bytes([0xFF]) * 160 * 10])):
            p = rtp(65533 + i, 0xFFFFFF80 + i * 960, 23, body)
            out = self.tracks.forward(1, p, now=100 + i * 0.020)
            self.assertEqual(dl.HEADER.unpack_from(out), (128, 8, (65533 + i) & 65535, 160 * i, 23))
            self.assertEqual(len(out), 172)
            self.assertLessEqual(max(abs(TABLES["PCMA"][v]) for v in out[12:]), 24)

    def test_40ms_gap_clock_reset(self):
        audio = self.tracks.audio
        self.assertEqual(audio.stamp_for(321, 9000, 77, 0, 320), (321, 0, 77))
        self.assertEqual(audio.stamp_for(322, 10920, 77, 0.041, 320), (322, 320, 77))
        self.assertEqual(audio.stamp_for(8, 0, 78, 12.4, 320), (323, 99200, 77))
        self.assertEqual(audio.stamp_for(9, 1920, 78, 12.44, 320), (324, 99520, 77))
        self.assertEqual(audio.stamp_for(10, 0, 78, 12.48, 320), (325, 99840, 77))
        self.assertEqual(audio.resets, 2)

    def test_fragmented_h265_same_timestamp(self):
        p = rtp(1, 0xFFFFFF00, 3, b"nal", 96)
        out = self.tracks.forward(0, p, now=2)
        tail = self.tracks.forward(0, rtp(2, 0xFFFFFF00, 3, b"end", 224), now=2.004)
        self.assertEqual(out[4:8], tail[4:8])
        self.assertEqual(tail[12:], b"end")
        self.assertEqual(tail[1], 224)
        nxt = self.tracks.forward(0, rtp(3, 0xFFFFFF00 + 4500, 3, b"nal", 96), now=2.05)
        self.assertEqual(dl.HEADER.unpack_from(nxt)[3], 4500)

    def test_listen_gain_is_limited(self):
        def level(v, active):
            self.tracks.pcm[:320] = [v] * 320
            b = self.tracks._linear_to_pcma(320, active)
            return TABLES["PCMA"][b[-1]]

        self.assertEqual(level(0, True), 8)
        self.assertTrue(1300 < level(1000, True) < 1500)
        self.assertTrue(950 < level(1000, False) < 1080)
        self.assertEqual(level(32767, True), 32256)
        self.assertEqual(level(-32768, True), -32256)
        self.assertEqual(level(0, False), 8)

    def test_reject_malformed_and_recover(self):
        for p in (b"bad", rtp(1, 5, 2, b"\xff", 95), rtp(1, 5, 2, b"\x03\x00")):
            self.assertIsNone(self.tracks.forward(1, p))
        out = self.tracks.forward(1, rtp(2, 965, 2, b"\xf8\xff\xfe"))
        self.assertEqual(len(out), 172)
        self.tracks.close()
        self.assertIsNone(self.tracks.decoder)

    def test_24h_clock_drift_and_reconnect(self):
        a, v = self.tracks.audio, self.tracks.video
        now = 0.0
        for i in range(25000):
            if i in (500, 8000, 12000):
                now += 10.042
            j = i % 8000
            _, at, _ = a.stamp_for(j, j * 1920, i // 8000, now, 320)
            _, vt, _ = v.stamp_for(j, j * 3600, i // 8000, now)
            self.assertLess(abs(at / 8000 - vt / 90000), 0.002)
            now += 0.04
        # Model a long idle period and a fresh camera clock on the next packet.
        _, at, _ = a.stamp_for(501, 100, 300, 86400, 320)
        self.assertEqual(at, 86400 * 8000)


if __name__ == "__main__":
    unittest.main()
