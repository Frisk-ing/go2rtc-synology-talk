"""Check portability, fail-closed settings, log isolation and local diagnostics."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bridge
import relay
import smoke
from settings import DIRECT_AGENT, load_settings


class PublicConfig(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(bridge, "ROOT", self.folder))

    def test_custom_stream_uses_direct_audio(self):
        cfg = load_settings({"GO2RTC_STREAM": "hallway-2.hq", "GO2RTC_RTSP_PORT": "9554"})
        self.assertEqual(cfg.upstream, "rtsp://127.0.0.1:9554/hallway-2.hq")
        self.assertTrue(relay._Relay(None, None, cfg.upstream, None).direct)

    def test_reject_remote_or_ambiguous_source(self):
        for name in (
            "",
            "http://example.invalid/",
            "a/b",
            "a?x",
            "a#b",
            "..",
            "x y",
            "a\nb",
            "a@b",
            "a" * 97,
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                load_settings({"GO2RTC_STREAM": name})
        with self.assertRaises(ValueError):
            load_settings({"NAS_LISTEN": "0.0.0.0"})

    def test_validate_numeric_config(self):
        for key, value in (
            ("ONVIF_PORT", "0"),
            ("RTSP_PORT", "8554"),
            ("GO2RTC_API_PORT", "65536"),
            ("VIDEO_WIDTH", "0"),
            ("GO2RTC_RTSP_PORT", "x"),
            ("VIDEO_FPS", "20.0"),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                load_settings({key: value})

    def test_explicit_permission_only(self):
        mode = self.folder / "mode.txt"
        with patch.dict(bridge.os.environ, {"SILENT_ONLY": "0"}):
            self.assertTrue(bridge.silent_only())
        for text in ("enabled", "talk-enabled-extra", "", "talk-enabled\nother"):
            mode.write_text(text, encoding="ascii")
            self.assertTrue(bridge.silent_only())
        mode.write_text("talk-enabled\n", encoding="ascii")
        self.assertFalse(bridge.silent_only())
        mode.unlink()
        self.assertTrue(bridge.silent_only())

    def test_marker_is_bounded(self):
        marker = self.folder / "test.request"
        self.assertIsNone(bridge.read_request())
        for value in ("../silent-1", "read", "silent-12345678901", "start-0"):
            marker.write_text(value, encoding="ascii")
            self.assertIsNone(bridge.read_request())
        for mode in ("preview", "read", "silent", "timing"):
            marker.write_text(f"{mode}-123\n", encoding="ascii")
            self.assertEqual(bridge.read_request(), f"{mode}-123")

    def test_counters_from_selected_stream_only(self):
        data = {
            "example": {
                "consumers": [{"id": 1, "user_agent": DIRECT_AGENT, "bytes_send": 6}],
                "producers": [{"id": 8, "bytes_send": 77}],
            },
            "other": {"consumers": [{"id": 2, "user_agent": DIRECT_AGENT}]},
        }
        cfg = load_settings({"GO2RTC_STREAM": "example", "GO2RTC_API_PORT": "9191"})
        with (
            patch.object(smoke, "SETTINGS", cfg),
            patch.object(smoke, "_http", return_value=json.dumps(data)) as request,
        ):
            self.assertEqual(smoke._status(), ({1: 6}, {8: 77}, set()))
            request.assert_called_once_with(9191, "/api/streams")

    def test_muted_check_refuses_live_mode(self):
        soap = (
            b'<env><GetAudioOutputConfigurationsResponse><Configurations token="ao">'
            b"<OutputToken>s</OutputToken></Configurations></GetAudioOutputConfigurationsResponse></env>"
        )
        with (
            patch.object(smoke, "_http", side_effect=[soap, b'{"silent_only":false}']),
            patch.object(smoke, "_send_silence") as send,
        ):
            result = smoke.check(18089, 18554, silent=True)
            self.assertEqual(result["error"], "mute_required")
            send.assert_not_called()

    def test_snapshot_uses_configured_name_and_port(self):
        cfg = load_settings({"GO2RTC_STREAM": "entry-2", "GO2RTC_API_PORT": "9191"})
        with (
            patch.object(bridge, "SETTINGS", cfg),
            patch.object(bridge.http.client, "HTTPConnection") as create,
        ):
            conn = create.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = b"\xff\xd8example"
            self.assertEqual(bridge.snapshot(), response.read.return_value)
            create.assert_called_once_with("127.0.0.1", 9191, timeout=7)
            conn.request.assert_called_once_with("GET", "/api/frame.jpeg?src=entry-2")
            conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
