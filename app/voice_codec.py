"""G.711 to raw Opus for a single talk session. Requires FFmpeg with libopus."""

import os
import subprocess
import threading


def _read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise RuntimeError("Truncated FFmpeg Ogg output")
    return data


def _opus_packets(stream):
    """Strip Ogg headers and reassemble packets across lacing boundaries."""
    pending = bytearray()
    index = 0
    pre_skip = 0
    while header := stream.read(27):
        if len(header) != 27 or header[:5] != b"OggS\x00":
            raise RuntimeError("Invalid Ogg page from FFmpeg")
        granule = int.from_bytes(header[6:14], "little")
        for size in _read_exact(stream, header[26]):
            pending.extend(_read_exact(stream, size))
            if size == 255:
                continue
            packet = bytes(pending)
            pending.clear()
            if index == 0:
                if len(packet) < 19 or not packet.startswith(b"OpusHead"):
                    raise RuntimeError("Missing OpusHead")
                pre_skip = int.from_bytes(packet[10:12], "little")
            elif index == 1:
                if not packet.startswith(b"OpusTags"):
                    raise RuntimeError("Missing OpusTags")
            else:
                # RTP has no Ogg pre-skip metadata. Cap the final page at
                # ceil(source samples / 160) packets to avoid a 20 ms overrun.
                if not header[5] & 4 or (index - 2) * 960 < granule - pre_skip:
                    yield packet
            index += 1
    if pending:
        raise RuntimeError("Incomplete Opus packet")


def encode_opus(chunks, codec="PCMU"):
    """Yield one 20 ms mono Opus payload per 160 G.711 samples (RTP step 960).

    Feed only 8 kHz G.711 payloads, without RTP headers. The input is read
    from a worker thread and may use arbitrary chunk sizes. For a live source
    use a cancellable iterable and close this generator when hanging up.
    FFmpeg may emit two packets together. Pace RTP separately if required.
    """
    formats = {"PCMU": "mulaw", "PCMA": "alaw"}
    if not isinstance(codec, str) or codec.upper() not in formats:
        raise ValueError("Expected PCMU or PCMA at 8000 Hz")
    args = [
        os.environ.get("FFMPEG_BIN", "ffmpeg"),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-f",
        formats[codec.upper()],
        "-ar",
        "8000",
        "-ac",
        "1",
        "-probesize",
        "32",
        "-analyzeduration",
        "1",
        "-blocksize",
        "160",
        "-i",
        "pipe:0",
        "-ar",
        "8000",
        "-ac",
        "1",
        "-c:a",
        "libopus",
        "-application",
        "voip",
        "-frame_duration",
        "20",
        "-b:a",
        "24k",
        "-f",
        "opus",
        "-page_duration",
        "20000",
        "-flush_packets",
        "1",
        "pipe:1",
    ]
    process = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    closed = threading.Event()
    input_errors = []
    errors = bytearray()

    def feed():
        try:
            with process.stdin as stream:
                for chunk in chunks:
                    if closed.is_set():
                        break
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise TypeError("Expected G.711 payload bytes")
                    if chunk:
                        stream.write(chunk)
                        stream.flush()
        except Exception as exc:
            if not closed.is_set():
                input_errors.append(exc)

    def drain_errors():
        while block := process.stderr.read(2048):
            errors.extend(block)
            del errors[:-4096]

    writer = threading.Thread(target=feed, daemon=True)
    reader = threading.Thread(target=drain_errors, daemon=True)
    try:
        reader.start()
        writer.start()
        yield from _opus_packets(process.stdout)
        status = process.wait(timeout=2)
        reader.join(timeout=1)
        writer.join(timeout=0.1)
        if status:
            message = errors.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg exited {status}: {message}")
        if input_errors:
            raise input_errors[0]
    finally:
        closed.set()
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                stream.close()
            except BrokenPipeError:
                pass
        if writer.is_alive():
            writer.join(timeout=0.1)
        if reader.is_alive():
            reader.join(timeout=0.1)
