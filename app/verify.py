"""Operator checks. All calls use the same validated settings as the service."""

import argparse
import json

from settings import SETTINGS
from smoke import _http, check


def verify(mode):
    if mode == "health":
        try:
            status = json.loads(_http(SETTINGS.onvif_port, "/health"))
            status["ok"] = status.get("opus") is True and status.get("ffmpeg") is True
            return status
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}
    if mode == "timing":
        from compare_local import compare

        return compare(SETTINGS.rtsp_port, 20)
    if mode not in {"preview", "read", "silent"}:
        raise ValueError("Invalid mode")
    return check(
        SETTINGS.onvif_port,
        SETTINGS.rtsp_port,
        silent=mode == "silent",
        udp_talk=True,
        preview_only=mode == "preview",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=("health", "preview", "read", "silent", "timing"),
        help="Only silent sends 300 ms of digital silence to the speaker",
    )
    report = verify(parser.parse_args().mode)
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report.get("ok") else 1)
