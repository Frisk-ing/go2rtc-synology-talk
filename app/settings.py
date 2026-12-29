"""Shared configuration. All network endpoints stay on the same host."""

import os
import re
from dataclasses import dataclass

HOST = "127.0.0.1"
PROFILE = "camera01"
DIRECT_AGENT = "go2rtc-ss-bridge"


@dataclass(frozen=True)
class Settings:
    stream: str
    upstream_port: int
    api_port: int
    onvif_port: int
    rtsp_port: int
    width: int
    height: int
    fps: int

    @property
    def upstream(self):
        return f"rtsp://{HOST}:{self.upstream_port}/{self.stream}"


def load_settings(env):
    def number(key, default, low, high):
        raw = env.get(key, str(default))
        if not re.fullmatch(r"[0-9]{1,5}", raw) or not low <= int(raw) <= high:
            raise ValueError(f"{key} must be an integer from {low} to {high}")
        return int(raw)

    if env.get("NAS_LISTEN", HOST) != HOST:
        raise ValueError("This service only supports IPv4 loopback")
    name = env.get("GO2RTC_STREAM", "camera")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}", name):
        raise ValueError("GO2RTC_STREAM must be a single local stream name, not a URL")
    ports = (
        number("GO2RTC_RTSP_PORT", 8554, 1, 65535),
        number("GO2RTC_API_PORT", 1984, 1, 65535),
        number("ONVIF_PORT", 18089, 1024, 65535),
        number("RTSP_PORT", 18554, 1024, 65535),
    )
    if len(set(ports)) != len(ports):
        raise ValueError("Bridge and go2rtc ports must all be different")
    return Settings(
        name,
        *ports,
        number("VIDEO_WIDTH", 1920, 1, 16384),
        number("VIDEO_HEIGHT", 1080, 1, 16384),
        number("VIDEO_FPS", 20, 1, 240),
    )


SETTINGS = load_settings(os.environ)
