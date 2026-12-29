"""Test NVR simulator -> real bridge -> official go2rtc -> RTSP sink.

Only an isolated 127.0.0.1 RTSP module. No vendor credentials, no real speaker,
camera, NAS, local network, browser, API or microphone. The RTSP sink replaces
the proprietary camera transport. Simulated video is just RTP traffic.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import socket
import struct
import subprocess
import sys
import time
from importlib import import_module
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "app"))
relay = import_module("relay")
smoke = import_module("smoke")
voice = import_module("voice")
TABLES = import_module("fast_codec").TABLES
sc = import_module("speaker_codec")

IP = "127.0.0.1"
EXE = Path(os.environ.get("GO2RTC_BIN", BASE / "lab" / "go2rtc.exe")).resolve()
BIN_SHA = os.environ.get(
    "GO2RTC_SHA256", "2bd3bbeceb099eb24474e00efdb3f50477eb252295cd30c2ea2ee99709e7af96"
).lower()


def check_binary():
    if not __debug__:
        raise RuntimeError("Run tests with assertions enabled")
    if not EXE.is_file() or hashlib.sha256(EXE.read_bytes()).hexdigest() != BIN_SHA:
        raise RuntimeError("Supply a verified go2rtc binary as described in docs/testing.md")


SDP = b"""v=0
o=- 1 1 IN IP4 127.0.0.1
s=lab
c=IN IP4 127.0.0.1
t=0 0
a=control:*
m=video 0 RTP/AVP 96
a=rtpmap:96 H265/90000
a=recvonly
a=control:trackID=0
m=audio 0 RTP/AVP 97
a=rtpmap:97 OPUS/48000/2
a=recvonly
a=control:trackID=1
m=audio 0 RTP/AVP 98
a=rtpmap:98 OPUS/48000/2
a=sendonly
a=control:trackID=2
""".replace(b"\n", b"\r\n")


def reserve():
    with socket.socket() as s:
        s.bind((IP, 0))
        return s.getsockname()[1]


class Camera:
    def __init__(self, startup):
        self.payloads = []
        self.seq = []
        self.ts = []
        self.times = []
        self.first_open = 0
        self.startup = startup
        self.errors = []
        self.tasks = set()

    async def stream(self, writer, tracks):
        ix = 0
        begin = time.perf_counter()
        try:
            while True:
                for track in (0, 1):
                    if track not in tracks:
                        continue
                    s = ix * (3600 if track == 0 else 1920)
                    packet = struct.pack(
                        "!BBHII", 128, 224 + track, ix % 65536, s & 0xFFFFFFFF, 100 + track
                    )
                    packet += (
                        b"\x26\x01\x80" + bytes(800) if track == 0 else b"\xf9\xff\xfe\xff\xfe"
                    )
                    writer.write(struct.pack("!BBH", 36, tracks[track], len(packet)) + packet)
                await writer.drain()
                ix += 1
                await asyncio.sleep(max(0, begin + 0.04 * ix - time.perf_counter()))
        except OSError:
            pass

    async def serve(self, r, w):
        tracks = {}
        tx = None
        self.tasks.add(asyncio.current_task())
        try:
            while True:
                first = await r.readexactly(1)
                if first == b"$":
                    ch, n = struct.unpack("!BH", await r.readexactly(3))
                    p = await r.readexactly(n)
                    if ch == tracks.get(2):
                        seq, ts = struct.unpack_from("!HI", p, 2)
                        self.seq.append(seq)
                        self.ts.append(ts)
                        self.payloads.append(p[12:])
                        self.times.append(time.perf_counter())
                    continue
                start = (first + await r.readline()).decode().split()
                headers = {}
                while (line := await r.readline()) not in (b"", b"\r\n"):
                    k, v = line.decode().split(":", 1)
                    headers[k.lower()] = v.strip()
                await r.readexactly(int(headers.get("content-length", 0)))
                logging.debug("source: %s %s", start[0], start[1].split("/")[-1])
                data = b""
                h = ["RTSP/1.0 200 OK", "CSeq: " + headers["cseq"]]
                if start[0] == "OPTIONS":
                    h += ["Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"]
                elif start[0] == "DESCRIBE":
                    h += [
                        "Content-Type: application/sdp",
                        "Content-Base: " + start[1].rstrip("/") + "/",
                    ]
                    data = SDP
                elif start[0] == "SETUP":
                    tid = int(start[1].split("trackID=")[1][0])
                    spec = headers["transport"]
                    tracks[tid] = int(re.search(r"interleaved=(\d+)", spec)[1])
                    h += ["Transport: " + spec]
                    if tid == 2:
                        await asyncio.sleep(self.startup)
                if tracks:
                    h += ["Session: 12345678;timeout=60"]
                h += ["Content-Length: " + str(len(data))]
                w.write(("\r\n".join(h) + "\r\n\r\n").encode() + data)
                await w.drain()
                if start[0] == "PLAY" and (0 in tracks or 1 in tracks) and tx is None:
                    tx = asyncio.create_task(self.stream(w, tracks))
                if start[0] == "PLAY" and 2 in tracks:
                    self.first_open = time.perf_counter()
                if start[0] == "TEARDOWN":
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:
            self.errors.append(str(exc))
        finally:
            if tx:
                tx.cancel()
                await asyncio.gather(tx, return_exceptions=True)
            w.close()
            self.tasks.discard(asyncio.current_task())


def monitor(port, stop, state):
    with smoke._client(port) as c:
        c.request("DESCRIBE", extra=["Accept: application/sdp"])
        c.setup("trackID=0", 0)
        c.setup("trackID=1", 2)
        c.request("PLAY")
        keep = time.perf_counter() + 22
        while not stop.is_set():
            if time.perf_counter() > keep:
                c.cseq += 1
                c.sock.sendall(
                    (
                        f"OPTIONS {c.url} RTSP/1.0\r\nCSeq: {c.cseq}\r\n"
                        f"Session: {c.session}\r\n\r\n"
                    ).encode("ascii")
                )
                keep = time.perf_counter() + 22
            mark, ch, n = struct.unpack("!BBH", c.reader.read(4))
            if mark == ord("R"):
                assert c.reader.readline().startswith(b"/1.0 200")
                while (line := c.reader.readline()) != b"\r\n":
                    assert line
                state["options"] += 1
                continue
            assert mark == 36
            data = c.reader.read(n)
            if mark == 36 and ch in (0, 2):
                seq = int.from_bytes(data[2:4], "big")
                series = state[ch]
                if series and (seq - series[-1]) & 65535 != 1:
                    state["gaps"] += 1
                series.append(seq)


def client(port, raw, udp, plan, packet_ms, law, schedule_lag=None):
    with smoke._client(port) as c, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        _, sdp = c.request("DESCRIBE", extra=[smoke.REQUIRE, "Accept: application/sdp"])
        track, pt = smoke._section(sdp, "audio", "sendonly", law + "/8000")
        if udp:
            smoke._udp_setup(c, track, tx)
        else:
            c.setup(track, 4, True)
        c.request("PLAY", extra=[smoke.REQUIRE])
        start = time.perf_counter()
        for at, i in plan:
            time.sleep(max(0, start + at - time.perf_counter()))
            if schedule_lag is not None:
                schedule_lag.append(max(0.0, time.perf_counter() - start - at) * 1000)
            offset = i * packet_ms * 8
            p = (
                struct.pack(
                    "!BBHII",
                    128,
                    (128 | pt) if i == 0 else pt,
                    (65531 + i) & 65535,
                    (0xFFFFF000 + offset) & 0xFFFFFFFF,
                    5312,
                )
                + raw[offset : offset + packet_ms * 8]
            )
            if udp:
                tx.send(p)
            else:
                c.sock.sendall(struct.pack("!BBH", 36, 4, len(p)) + p)
        if udp:
            time.sleep(0.025)
        return start


async def run(opt):
    import threading

    check_binary()
    camera = Camera(opt.startup)
    port = reserve()
    source = await asyncio.start_server(camera.serve, IP, 0)
    url = f"rtsp://{IP}:{port}/sample_hevc"
    config = dict(
        app=dict(modules=["rtsp"]),
        rtsp=dict(listen=f"{IP}:{port}"),
        streams=dict(
            sample_hevc=f"rtsp://{IP}:{source.sockets[0].getsockname()[1]}/test#backchannel=1"
        ),
        log=dict(level="debug" if opt.debug else "warn"),
    )
    raw = bytes(range(256)) * 70
    if opt.seconds > 0:
        raw = (raw * (int(8000 * opt.seconds / len(raw)) + 1))[: int(8000 * opt.seconds)]
    sz = opt.packet_ms * 8
    plan = [(i * opt.packet_ms / 1000, i) for i in range((len(raw) + sz - 1) // sz)]
    if opt.pattern == "swapped":
        plan[3] = (plan[4][0] + 0.022, 3)
    if opt.pattern == "burst":
        plan[3] = (plan[5][0] + 0.065, 3)
        plan[4] = (plan[5][0] + 0.04, 4)
    if opt.pattern == "first":
        plan[0] = (plan[1][0] + 0.03, 0)
    if opt.pattern == "late":
        plan[3] = (plan[4][0] + 0.130, 3)
    if opt.pattern == "missing":
        plan.pop(3)
    if opt.pattern == "chaotic":
        rng = random.Random(opt.seed)
        limit = min(0.49, 12 * opt.packet_ms / 1000)
        plan = [
            (t + (rng.uniform(0.02, limit) if rng.random() < 0.45 else rng.random() * 0.017), i)
            for t, i in plan
        ]
        plan += [(t + 0.027, i) for t, i in plan[7::13]]
    plan.sort()
    talks, metrics = [], []

    if opt.stall_ms:
        # Stall only the synthetic speaker worker. The mock NVR, recorder,
        # RTSP server, go2rtc and producer keep running independently.
        class BlockedSender(voice.Uplink):
            def send(self, packet, duration_ms=20):
                if self.count in (18, 47, 86, 162):
                    time.sleep(opt.stall_ms / 1000)
                super().send(packet, duration_ms)

        voice.Uplink = BlockedSender

    def factory():
        v = voice.Voice(url, opt.silent, opt.profile)
        talks.append(v)
        metrics.append(v.stats)
        return v

    async def serve(r, w):
        await relay.relay(r, w, url, factory)

    relay_server = await asyncio.start_server(serve, IP, 0)
    proxy = relay_server.sockets[0].getsockname()[1]
    stop = threading.Event()
    state = {0: [], 2: [], "gaps": 0, "options": 0}
    watch = probe = None
    client_lag, loop_lag = [], []

    async def measure():
        while not stop.is_set():
            begin = time.perf_counter()
            await asyncio.sleep(0.05)
            loop_lag.append(max(0.0, time.perf_counter() - begin - 0.05) * 1000)

    proc = subprocess.Popen(
        [str(EXE), "-c", json.dumps(config)],
        cwd=BASE / "lab",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(200):
            if proc.poll() is not None:
                raise RuntimeError("isolated RTSP server exited")
            try:
                _, w = await asyncio.open_connection(IP, port)
                w.close()
                break
            except OSError:
                await asyncio.sleep(0.015)
        watch = asyncio.create_task(asyncio.to_thread(monitor, proxy, stop, state))
        for _ in range(120):
            if watch.done():
                await watch
            if len(state[2]) >= 3:
                break
            await asyncio.sleep(0.025)
        assert len(state[2]) >= 3
        if opt.timing:
            probe = asyncio.create_task(measure())
        start = await asyncio.to_thread(
            client,
            proxy,
            raw,
            opt.udp,
            plan,
            opt.packet_ms,
            opt.law,
            client_lag if opt.timing else None,
        )
        for _ in range(250):
            if talks and not talks[0].active:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.25)
        assert talks and not talks[0].active
        stop.set()
        await watch
    finally:
        stop.set()
        if probe:
            await probe
        proc.terminate()
        try:
            raw_log = proc.communicate(timeout=3)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            raw_log = proc.communicate()[0]
        if opt.debug:
            print(raw_log.decode(errors="replace")[-3100:], file=sys.stderr)
        if watch and not watch.done():
            await asyncio.gather(watch, return_exceptions=True)
        source.close()
        relay_server.close()
        if camera.tasks:
            await asyncio.gather(*camera.tasks, return_exceptions=True)
    assert not camera.errors, camera.errors
    period = sc.PROFILES[opt.profile][2]
    expected = list(sc.encode_speaker([raw], opt.law, opt.profile))
    if opt.silent:
        expected = [sc.silent_packet(opt.profile)] * len(expected)
        assert metrics[0].peak <= 8
    gap_match = None
    if opt.pattern == "missing" and not opt.silent and opt.profile != "legacy20":
        from playout import bridge_gap

        table = TABLES[opt.law]
        pad = bridge_gap(opt.law, sz, table[raw[3 * sz - 1]], table[raw[4 * sz]])
        lost = raw[: 3 * sz] + pad + raw[4 * sz :]
        gap_match = list(sc.encode_speaker([lost], opt.law, opt.profile)) == camera.payloads
    gaps = [(b - a) * 1000 for a, b in zip(camera.times, camera.times[1:])]

    def contiguous(values, mask, step):
        return all((b - a) & mask == step for a, b in zip(values, values[1:]))

    jitter = sorted(abs(x - period) for x in gaps)
    report = dict(
        tool="go2rtc",
        profile=opt.profile,
        pattern=opt.pattern,
        source="synthetic",
        seed=opt.seed if opt.pattern == "chaotic" else None,
        stall_ms=opt.stall_ms,
        nvr_schedule_max_ms=round(max(client_lag), 2) if client_lag else None,
        nvr_schedule_gt50ms=sum(t > 50 for t in client_lag) if client_lag else None,
        loop_schedule_max_ms=round(max(loop_lag), 2) if loop_lag else None,
        loop_schedule_gt50ms=sum(t > 50 for t in loop_lag) if loop_lag else None,
        law=opt.law,
        sent_rtp=len(plan),
        input_ms=len(raw) / 8,
        version=relay.REVISION,
        options=state["options"],
        expected_gap=gap_match,
        silent=opt.silent,
        payload_sizes=sorted(set(map(len, camera.payloads)))[:6],
        p95_abs_jitter_ms=round(jitter[int(len(jitter) * 0.95)], 2) if jitter else None,
        p99_abs_jitter_ms=round(jitter[int(len(jitter) * 0.99)], 2) if jitter else None,
        transport="udp" if opt.udp else "tcp",
        packet_ms=opt.packet_ms,
        opening_ms=round(1000 * opt.startup),
        expected=len(expected),
        received=len(camera.times),
        exact=expected == camera.payloads,
        audio_return=len(state[2]),
        video_return=len(state[0]),
        recording_seq_gaps=state["gaps"],
        seq=contiguous(camera.seq, 65535, 1),
        ts=contiguous(camera.ts, 0xFFFFFFFF, period * 48),
        onset_ms=round((camera.times[0] - start) * 1000, 1) if camera.times else None,
        hold_ms=round((camera.times[0] - camera.first_open) * 1000, 1) if camera.times else None,
        drift_ms=round(sum(gaps) - period * len(gaps), 2),
        min_gap_ms=round(min(gaps, default=0), 2),
        queue_max_ms=round(1000 * metrics[0].wait_max, 1),
        losses=metrics[0].missing,
        rejected=metrics[0].rejected,
        gap_wait_ms=getattr(metrics[0], "gap_wait_ms", 0),
        idle_flush_samples=getattr(metrics[0], "idle_flush", 0),
        duplicates=getattr(metrics[0], "duplicates", None),
        behind=getattr(metrics[0], "behind", None),
        reordered=getattr(metrics[0], "reordered", 0),
        discarded=metrics[0].expired + metrics[0].overflow,
        silence_fill_ms=round(metrics[0].padded / 8, 2),
        sender_late=getattr(metrics[0], "late_frames", None),
        sender_max_gap_ms=getattr(metrics[0], "max_gap_ms", None),
        max_gap_ms=round(max(gaps, default=0), 2),
        over_15ms_late=sum(g > period + 15 for g in gaps),
    )
    print(json.dumps(report), flush=True)
    if opt.pattern != "missing":
        assert report["exact"]
    if gap_match is not None:
        assert gap_match
    assert report["seq"] and report["ts"] and report["received"] and not state["gaps"]


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--startup", type=float, default=1.0)
    p.add_argument("--udp", action="store_true")
    p.add_argument("--law", choices=["PCMU", "PCMA"], default="PCMU")
    p.add_argument("--profile", default=sc.DEFAULT, choices=list(sc.PROFILES))
    p.add_argument("--seed", type=int, default=302912)
    p.add_argument("--timing", action="store_true")
    p.add_argument("--stall-ms", type=int, choices=[0, 250, 600, 700], default=0)
    p.add_argument("--packet-ms", type=int, choices=[20, 40, 140], default=140)
    p.add_argument(
        "--pattern",
        choices=["normal", "swapped", "burst", "first", "late", "missing", "chaotic"],
        default="normal",
    )
    p.add_argument("--debug", action="store_true")
    p.add_argument("--silent", action="store_true", help="Check double muting with nonzero input")
    p.add_argument("--seconds", type=float, default=0.0)
    opt = p.parse_args()
    if not (0 <= opt.startup <= 3 and 0 <= opt.seconds <= 600):
        p.error("Use a startup of 0..3 and a duration of 0..600 seconds")
    if opt.seconds and opt.seconds < 1:
        p.error("Use at least one second so each pattern has enough packets")
    if opt.pattern == "missing" and (opt.silent or opt.profile == "legacy20"):
        p.error("Gap concealment test requires a non-legacy profile with synthetic input")
    logging.basicConfig(level=logging.DEBUG if opt.debug else logging.WARNING)
    logging.getLogger("voice").setLevel(logging.INFO)
    asyncio.run(asyncio.wait_for(run(opt), max(22, 1.3 * opt.seconds + 14)))
