"""In-memory RTSP control and synthetic RTP. No camera, files or network."""

import asyncio
import unittest
from unittest.mock import patch

import relay
import test_relay as rig

SDP = rig.SDP.replace(b"PCMA/8000", b"OPUS/48000/2")
RTP = b"\x80\x60" + bytes(10) + b"synthetic"


def interleaved(channel, data):
    return bytes((36, channel)) + len(data).to_bytes(2, "big") + data


class Writer:
    """Fake go2rtc replies 200 to every heartbeat even when no media exists."""

    def __init__(self, upstream=None):
        self.upstream = upstream
        self.transport = self
        self.closed = False
        self.methods = []
        self.playing = asyncio.Event()
        self.status = b"200 OK"

    def write(self, data):
        if data[:1] == b"$" or self.upstream is None:
            return
        start, seq, *headers = data.split(b"\r\n")
        method = start.split()[0]
        self.methods.append(method)
        if method == b"TEARDOWN":
            return
        reply = [b"RTSP/1.0 " + self.status, seq]
        body = b""
        if method == b"DESCRIBE":
            body = SDP
            reply.append(b"Content-Length: %d" % len(body))
        elif method == b"SETUP":
            reply.append(b"Session: synthetic")
            reply.extend(h for h in headers if h.startswith(b"Transport: "))
        elif method == b"PLAY":
            self.playing.set()
        self.upstream.feed_data(b"\r\n".join(reply) + b"\r\n\r\n" + body)

    def get_write_buffer_size(self):
        return 0

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class Stall(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.source, self.client = asyncio.StreamReader(), asyncio.StreamReader()
        self.up, self.down = Writer(self.source), Writer()
        self.voice = rig.Voice()
        self.enterContext(patch.object(relay, "_startup_errors", {}))
        self.enterContext(patch.object(relay, "VIDEO_TIMEOUT", 0.20))
        self.enterContext(patch.object(relay, "KEEPALIVE", 0.04))
        self.enterContext(
            patch.object(asyncio, "open_connection", return_value=(self.source, self.up))
        )
        tracks = self.enterContext(patch.object(relay, "LiveTracks")).return_value
        tracks.forward.side_effect = lambda track, data, talking: data if data == RTP else None
        self.logs = self.enterContext(self.assertLogs("relay", level="INFO"))
        self.seq = 0

    def request(self, method, track=None, extra=""):
        self.seq += 1
        suffix = "" if track is None else "/trackID=%d" % track
        if track is not None:
            extra += "Transport: " + relay._pair((2 * track, 2 * track + 1)) + "\r\n"
        self.client.feed_data(
            (f"{method} {rig.CLIENT}{suffix} RTSP/1.0\r\nCSeq: {self.seq}\r\n{extra}\r\n").encode()
        )

    def connect(self, tracks):
        self.request("DESCRIBE", extra="Require: " + relay.BACK + "\r\n" if 2 in tracks else "")
        for track in tracks:
            self.request("SETUP", track)
        self.request("PLAY")
        self.task = asyncio.create_task(
            relay.relay(self.client, self.down, "rtsp://localhost/sample_hevc", lambda: self.voice)
        )
        self.addAsyncCleanup(self.stop, self.task)

    async def stop(self, task):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def finish(self, reason):
        await asyncio.wait_for(self.task, 2)
        self.assertTrue(self.down.closed and self.up.closed)
        summaries = [line for line in self.logs.output if "Media ended" in line]
        self.assertEqual(len(summaries), 1)
        self.assertIn("reason=" + reason, summaries[0])
        self.assertIn("duration_ms=", summaries[0])
        return summaries[0]

    async def test_no_media_with_upstream_keepalives(self):
        self.connect([0, 1])
        summary = await self.finish("video_stall")
        self.assertIn("video=0 audio=0 video_age_ms=-1 audio_age_ms=-1", summary)
        self.assertIn(b"OPTIONS", self.up.methods)
        self.assertEqual(self.up.methods[-1], b"TEARDOWN")

    async def test_audio_reports_invalid_video_and_keepalives_do_not_reset_watch(self):
        self.connect([0, 1])
        await asyncio.wait_for(self.up.playing.wait(), 1)
        for _ in range(20):
            if self.task.done():
                break
            self.request("GET_PARAMETER")
            self.source.feed_data(
                interleaved(2, RTP) + interleaved(1, rig.RR) + interleaved(0, b"invalid")
            )
            await asyncio.sleep(0.025)
        self.assertTrue(self.task.done())
        summary = await self.finish("video_stall")
        self.assertRegex(summary, r"video=0 audio=[1-9]\d* video_age_ms=-1 audio_age_ms=\d+")

    async def test_video_only_continues_and_later_stall_closes(self):
        self.connect([0])
        await asyncio.wait_for(self.up.playing.wait(), 1)
        for _ in range(12):
            self.source.feed_data(interleaved(0, RTP))
            await asyncio.sleep(0.03)
            self.assertFalse(self.task.done())
        summary = await self.finish("video_stall")
        self.assertRegex(summary, r"video=12 audio=0 video_age_ms=\d+ audio_age_ms=-1")

    async def test_no_video_subscription(self):
        self.connect([1])
        await asyncio.sleep(0.30)
        self.assertFalse(self.task.done())
        self.request("TEARDOWN")
        await self.finish("teardown")

    async def test_talk_only_never_watched(self):
        self.connect([2])
        await asyncio.sleep(0.30)
        self.assertFalse(self.task.done())
        self.client.feed_data(interleaved(4, rig.RTP))
        self.request("TEARDOWN")
        await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.voice.packets, [rig.RTP])
        self.assertTrue(self.voice.closed)
        self.assertFalse(any("Media ended" in line for line in self.logs.output))

    async def test_explicit_upstream_eof(self):
        self.connect([0])
        await asyncio.wait_for(self.up.playing.wait(), 1)
        self.source.feed_eof()
        summary = await self.finish("eof")
        self.assertIn("stage=pump", summary)

    async def test_setup_failure_redacted_and_throttled(self):
        self.up.status = b"503 private-token"
        for _ in range(3):
            self.client = asyncio.StreamReader()
            self.connect([0])
            await asyncio.wait_for(self.task, 1)
        self.assertEqual(len(self.logs.output), 1)
        self.assertIn("stage=DESCRIBE reason=protocol status=503", self.logs.output[0])
        self.assertNotIn("private-token", self.logs.output[0])
        self.assertNotIn("rtsp://", self.logs.output[0])


if __name__ == "__main__":
    unittest.main()
