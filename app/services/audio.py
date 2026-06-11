"""WAV generation / concatenation / duration probing.

The mock provider produces real playable WAV files (sine tone) so the whole
pipeline — assets, signed URLs, project assembly, export — works end-to-end
without an AI provider. ffmpeg/ffprobe are used when available (uploaded
mp3/m4a/mp4 duration probing and mp3 export); otherwise we fall back to
estimates and wav-only export.
"""

import io
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

SAMPLE_RATE = 22050
SAMPLE_WIDTH = 2  # 16-bit
CHANNELS = 1


def generate_tone_wav(duration_sec: float, freq: float = 220.0, volume: float = 0.25) -> bytes:
    """Playable mono WAV with a soft sine tone of the given duration."""
    n_frames = max(1, int(duration_sec * SAMPLE_RATE))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(SAMPLE_RATE)
        amp = int(32767 * volume)
        frames = bytearray()
        for i in range(n_frames):
            # gentle fade in/out to avoid clicks
            fade = min(1.0, i / 1000, (n_frames - i) / 1000)
            sample = int(amp * fade * math.sin(2 * math.pi * freq * i / SAMPLE_RATE))
            frames += struct.pack("<h", sample)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def silence_frames(duration_sec: float) -> bytes:
    return b"\x00" * (int(duration_sec * SAMPLE_RATE) * SAMPLE_WIDTH * CHANNELS)


def wav_duration(data: bytes) -> float:
    with wave.open(io.BytesIO(data), "rb") as w:
        return w.getnframes() / w.getframerate()


def concat_wavs(parts: list[tuple[bytes, float, float]]) -> bytes:
    """Concatenate WAV files with pauses: parts = [(wav_bytes, before_sec, after_sec)].
    All inputs are produced by this module, so formats match."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(CHANNELS)
        out.setsampwidth(SAMPLE_WIDTH)
        out.setframerate(SAMPLE_RATE)
        for data, before_sec, after_sec in parts:
            if before_sec > 0:
                out.writeframes(silence_frames(before_sec))
            with wave.open(io.BytesIO(data), "rb") as part:
                out.writeframes(part.readframes(part.getnframes()))
            if after_sec > 0:
                out.writeframes(silence_frames(after_sec))
    return buf.getvalue()


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def probe_duration(path: Path, size_bytes: int) -> float:
    """Duration of an uploaded media file. Tries wave, then ffprobe; falls back
    to a bitrate-based estimate (mock-mode acceptable)."""
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, OSError):
        pass
    if shutil.which("ffprobe"):
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, timeout=30,
            )
            return float(out.stdout.strip())
        except (subprocess.SubprocessError, ValueError):
            pass
    # ~16 KB/s — rough compressed-audio estimate for dev mode
    return max(1.0, size_bytes / 16_000)


def transcode(src: Path, dst: Path) -> bool:
    """ffmpeg transcode; returns False when ffmpeg is missing or fails."""
    if not ffmpeg_available():
        return False
    res = subprocess.run(
        ["ffmpeg", "-y", "-i", str(src), str(dst)],
        capture_output=True, timeout=300,
    )
    return res.returncode == 0 and dst.is_file()
