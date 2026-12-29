# go2rtc-synology-talk

[中文首页](../README.md) · [Tests](testing.md) · [MIT license](../LICENSE)

Use the microphone button in **Synology Surveillance Station Client** or **DS cam** to talk through a compatible camera already connected to go2rtc. Both clients continue to connect to the NAS.

**Compatibility is narrow.** Run the bridge, Surveillance Station and go2rtc on the same trusted Linux NAS. The selected go2rtc stream must expose H.265 video, Opus camera audio and a reverse Opus audio track at a 48 kHz RTP clock. A viewable RTSP stream alone is insufficient. The prototype was tried with a Xiaomi camera, go2rtc 1.10.0, Surveillance Station 9.3, Device Pack 6.3.1 and DS cam on Android. The public configuration was tested with synthetic endpoints. No claim of universal ONVIF compatibility is made.

The bridge forwards HEVC, converts camera audio to PCMA and translates incoming G.711 talkback to Opus. It reorders late packets, handles short losses and offers optional noise reduction. One instance serves one camera. No PTZ, automatic discovery, camera provisioning or credential storage is included.

## Install

1. Back up settings and important recordings before changing an existing device. Prefer a spare license for a trial. Switching models can reset settings and interrupt recording.
2. Extract the [source ZIP](https://github.com/Frisk-ing/go2rtc-synology-talk/archive/refs/heads/main.zip) in its own directory. Keep `config/` and `checks/`. Copy `.env.example` to `.env`. Set `GO2RTC_STREAM` to a simple stream **name**, never a URL. Match the actual video dimensions, frame rate and port numbers. Pick a non-root UID and GID that can read `config/` and write to `checks/`.
3. Use a Container Manager project built from `docker-compose.yml` or run the following commands on the NAS.

```sh
docker compose up -d --build
docker compose exec bridge python -B verify.py health
docker compose exec bridge python -B verify.py preview
```

4. Check that `silent_only` and the preview's `ok` are both true. Manually add an **ONVIF / All functions** device in Surveillance Station using `127.0.0.1` and HTTP port `18089`. The RTSP URI returned by ONVIF defaults to `rtsp://127.0.0.1:18554/camera01`. Do not enter NAS or camera passwords. Confirm the recording duration advances in Surveillance Station.
5. With the people near the camera informed and the speaker idle, run the checks below. The second opens the speaker briefly and transmits 300 ms of digital silence. Some devices play their own activation sound.

```sh
docker compose exec bridge python -B verify.py read
docker compose exec bridge python -B verify.py silent
```

6. Require `ok=true` for both results, plus `released=true` and `recording_advanced=true` for the silent test. To enable speech, create the plain text file `config/mode.txt` with the single line `talk-enabled` on the host. Confirm `silent_only=false` with the health command. Start a new call and ask someone at the camera to check speech. End the call and replace the line with `muted` to restore silent mode.

**Without SSH**, use File Station to write a fresh line to `config/test.request` after startup. Use `preview-1`, then `read-2` once recording, then `silent-3` when ready. Wait for a matching request ID in `checks/preview.json`, `checks/read.json` or `checks/silent.json` before continuing. Use a new numeric suffix for retries. Stale requests are ignored at startup.

Default `clean40` uses mono 16 kHz Opus with 40 ms packets, mild noise reduction and an 80 kb/s target. Put `native40` in `config/speaker-profile.txt` to compare without noise reduction, or `mono20` to try a shorter frame duration. Changes apply to new talk sessions.

## Network and privacy

The host-networked bridge listens only on IPv4 loopback and does not authenticate other local processes. Only use a trusted host. Do not publish, proxy or forward the ports. The bridge expects go2rtc's local RTSP and HTTP services on `127.0.0.1:8554` and `127.0.0.1:1984` without credentials. Do not disable authentication on a network-facing service to make it work.

There is no microphone archive or mixing of the operator's voice into recordings. Simultaneous listening while speaking depends on client and camera behavior. Transport counters cannot prove audibility or disk writes. Recheck playback, recording growth and the next segment after any change. Restore the original source in Surveillance Station before stopping the bridge. Do not share private addresses, device IDs, logs or media in issues.
