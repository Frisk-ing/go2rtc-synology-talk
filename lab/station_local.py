"""Run a mock NAS, a local go2rtc child and a synthetic RTSP sink.

Everything, including the temporary go2rtc API, stays on IPv4 loopback.
No production config, microphone, real media or external connection is used.
"""

import asyncio
import json
import logging
import os
import subprocess
import tempfile
import threading
from importlib import import_module
from pathlib import Path
from xml.etree import ElementTree as ET

import loopback as lab

IP = lab.IP
os.environ.update(NAS_LISTEN=IP)
bridge = import_module("bridge")
sc = lab.sc
smoke = lab.smoke
voice = lab.voice


def discover(http, rtsp):
    assert smoke.HOST == IP == "127.0.0.1"
    health = json.loads(smoke._http(http, "/health"))
    assert health["silent_only"] and health["opus"] and health["revision"] == "ss-talk-6"
    assert health["profile"] == sc.DEFAULT == "clean40" and health["noise_reduction"]
    service = "/onvif/media_service"
    outputs = ET.fromstring(smoke._http(http, service, smoke.SOAP))
    token = outputs.findtext(".//{*}Configurations/{*}OutputToken")
    assert token
    soap = smoke.SOAP.replace(
        b"<trt:GetAudioOutputConfigurations/>",
        b"<trt:GetStreamUri><trt:ProfileToken>camera01</trt:ProfileToken></trt:GetStreamUri>",
    )
    uri = ET.fromstring(smoke._http(http, service, soap)).findtext(".//{*}MediaUri/{*}Uri")
    assert uri == f"rtsp://{IP}:{rtsp}/camera01"
    return health


async def until(pred, timeout=4):
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.01)


async def run(root):
    lab.check_binary()
    assert bridge.HOST == IP
    bridge.CHECKS = bridge.ROOT = root
    camera = lab.Camera(0.07)
    origin = await asyncio.start_server(camera.serve, IP, 0)
    go = lab.reserve()
    api = lab.reserve()
    bridge.HTTP = lab.reserve()
    bridge.RTSP = lab.reserve()
    assert len({go, api, bridge.HTTP, bridge.RTSP}) == 4
    bridge.BASE = f"http://{IP}:{bridge.HTTP}"
    bridge.STREAM = f"rtsp://{IP}:{bridge.RTSP}/camera01"
    import verify
    from settings import load_settings

    bridge.SETTINGS = smoke.SETTINGS = verify.SETTINGS = load_settings(
        {
            "GO2RTC_STREAM": "sample_hevc",
            "GO2RTC_RTSP_PORT": str(go),
            "GO2RTC_API_PORT": str(api),
            "ONVIF_PORT": str(bridge.HTTP),
            "RTSP_PORT": str(bridge.RTSP),
        }
    )
    bridge.UPSTREAM = bridge.TARGET = bridge.SETTINGS.upstream
    fake_port = origin.sockets[0].getsockname()[1]
    config = dict(
        app=dict(modules=["api", "rtsp"]),
        api=dict(listen=f"{IP}:{api}"),
        rtsp=dict(listen=f"{IP}:{go}"),
        streams=dict(sample_hevc=f"rtsp://{IP}:{fake_port}/test#backchannel=1"),
        log=dict(level="warn"),
    )
    proc = subprocess.Popen(
        [str(lab.EXE), "-c", json.dumps(config)],
        cwd=root,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    task = asyncio.create_task(bridge.main())
    stop = threading.Event()
    state = {0: [], 2: [], "gaps": 0, "options": 0}
    watch = None
    result = {}
    try:
        for port in (bridge.HTTP, bridge.RTSP, go, api):
            for _ in range(250):
                assert proc.poll() is None
                if task.done():
                    await task
                    raise RuntimeError("bridge unavailable")
                try:
                    _, w = await asyncio.open_connection(IP, port)
                    w.close()
                    await w.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.015)
            else:
                raise RuntimeError("local test port not available")
        health = await asyncio.to_thread(discover, bridge.HTTP, bridge.RTSP)
        result.update(health=health, onvif_output=True, rtsp_uri=True)
        assert (await asyncio.to_thread(verify.verify, "health"))["ok"]
        preview = await asyncio.to_thread(verify.verify, "preview")
        assert preview["ok"] and preview["backchannel"] and not preview["silent_frames"], preview
        assert not camera.payloads
        result["preview"] = preview
        watch = asyncio.create_task(asyncio.to_thread(lab.monitor, bridge.RTSP, stop, state))
        await until(lambda: len(state[2]) >= 4)
        # Exercise the same diagnostic a user can request from File Station.
        (root / "test.request").write_text("read-1", encoding="ascii")
        await until((root / "read.json").exists, timeout=15)
        read = json.loads((root / "read.json").read_text(encoding="ascii"))
        assert read["ok"] and read["recording_advanced"] and read["request"] == "read-1", read
        assert not camera.payloads
        result["read"] = read
        received = []
        report = []
        path = root / "speaker-profile.txt"
        calls = [
            ("clean40", True, "PCMU"),
            ("mono20", False, "PCMA"),
            ("native40", True, "PCMA"),
            ("stereo20", True, "PCMU"),
            ("compact40", False, "PCMU"),
            ("legacy20", True, "PCMA"),
        ]
        for index, (name, udp, law) in enumerate(calls):
            if index:
                # Switch settings while the last session is still draining.
                path.write_text(name, encoding="ascii")
            info = json.loads(await asyncio.to_thread(smoke._http, bridge.HTTP, "/health"))
            assert info["profile"] == name and info["silent_only"]
            assert info["noise_reduction"] == (name == "clean40")
            # Deliberately nonzero test data must *never* arrive at the sink.
            raw = bytes(range(256)) * 17 + bytes(range(128))
            assert len(raw) == 4480
            schedule = [(0.14 * i, i) for i in range(4)]
            await asyncio.to_thread(lab.client, bridge.RTSP, raw, udp, schedule, 140, law)
            n = 560 // sc.PROFILES[name][2]
            received.extend([sc.silent_packet(name)] * n)
            report.append(
                dict(
                    profile=name,
                    transport="udp" if udp else "tcp",
                    law=law,
                    packets=n,
                    bytes=len(received[-1]),
                )
            )
            if index == 0:
                await asyncio.sleep(0.085)
                assert voice.SPEAKER.locked()
                assert len(camera.payloads) < n
            else:
                await until(lambda: not voice.SPEAKER.locked(), timeout=6)
                await until(lambda: len(camera.payloads) >= len(received))
                assert camera.payloads == received
        assert not camera.errors
        assert not state["gaps"] and len(state[2]) > 60 and len(state[0]) > 60
        path.write_text("clean40", encoding="ascii")
        silent = await asyncio.to_thread(verify.verify, "silent")
        assert silent["ok"] and silent["released"] and silent["recording_advanced"], silent
        assert silent["silent_frames"] == 15 and silent["silent_bytes_sent"] > 0
        tail = camera.payloads[len(received) :]
        assert tail and all(p == sc.silent_packet("clean40") for p in tail)
        assert not state["gaps"]
        result["silent"] = silent
        result["extra_check_packets"] = len(tail)
        mode = root / "mode.txt"
        mode.write_text("talk-enabled\n", encoding="ascii")
        assert not (await asyncio.to_thread(verify.verify, "health"))["silent_only"]
        blocked = await asyncio.to_thread(verify.verify, "silent")
        assert blocked.get("error") == "mute_required"
        mode.unlink()
        assert (await asyncio.to_thread(verify.verify, "health"))["silent_only"]
        result["muted_guard"] = True
        stop.set()
        await watch
        text = (root / "talk.log").read_text(encoding="utf8")
        assert text.count("Talk ended:") == len(calls) + 1
        assert text.count("test_mode=True") == len(calls) + 1
        assert not any(
            token in text for token in ("rtsp://", "127.0.0.1", "sample_hevc", "Traceback")
        )
        result.update(
            calls=report,
            interleaved_reopen=True,
            muted_exact=camera.payloads == received + tail,
            silent_packets=len(received),
            recording_seq_gaps=state["gaps"],
            audio=len(state[2]),
            video=len(state[0]),
            channel_free=not voice.SPEAKER.locked(),
            session_summaries=text.count("Talk ended:"),
        )
        return result
    finally:
        stop.set()
        if watch and not watch.done():
            await asyncio.gather(watch, return_exceptions=True)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        origin.close()
        await origin.wait_closed()
        if camera.tasks:
            await asyncio.gather(*camera.tasks, return_exceptions=True)
        logging.shutdown()


if __name__ == "__main__":
    folder = lab.BASE / "eval"
    folder.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        data = asyncio.run(asyncio.wait_for(run(Path(tmp)), 45))
    (folder / "station.json").write_text(json.dumps(data, indent=2), encoding="utf8")
    print(json.dumps(data))
