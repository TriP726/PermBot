"""48 kHz local/stream audio source construction and metadata helpers."""

import math
import logging
import os
import threading
from typing import Any

import discord

LOGGER = logging.getLogger(__name__)

try:
    import mutagen
except ImportError:  # pragma: no cover
    mutagen = None

SUPPORTED_MEDIA_EXTENSIONS = (
    ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus", ".wma", ".alac", ".aiff"
)
# Use libswresample's built-in high-quality filter options. Unlike `precision`,
# these do not silently require an FFmpeg build with the optional soxr backend.
HQ_RESAMPLE = "aresample=48000:filter_size=64:phase_shift=10:cutoff=0.97:osf=fltp"
FINAL_LIMITER = "alimiter=limit=0.98:attack=5:release=50:asc=1:level=0,aresample=48000:osf=s16:dither_method=triangular"

EQ_PRESETS = {
    "off": f"{HQ_RESAMPLE},alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "studio": f"{HQ_RESAMPLE},equalizer=f=60:width_type=q:w=1.2:g=2.5,equalizer=f=280:width_type=q:w=1.5:g=-1.8,equalizer=f=3200:width_type=q:w=1.1:g=2.0,equalizer=f=12000:width_type=q:w=1.0:g=3.0,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "bass": f"{HQ_RESAMPLE},equalizer=f=55:width_type=q:w=1.1:g=6.5,equalizer=f=110:width_type=q:w=1.0:g=4.0,equalizer=f=300:width_type=q:w=1.5:g=-2.5,volume=0.88,alimiter=limit=0.98:attack=5:release=60:asc=1:level=0",
    "heavybass": f"{HQ_RESAMPLE},equalizer=f=45:width_type=q:w=1.0:g=9.5,equalizer=f=95:width_type=q:w=1.2:g=6.5,equalizer=f=320:width_type=q:w=1.5:g=-3.5,volume=0.76,alimiter=limit=0.98:attack=4:release=80:asc=1:level=0",
    "vocal": f"{HQ_RESAMPLE},highpass=f=85,equalizer=f=300:width_type=q:w=1.5:g=-2.5,equalizer=f=2800:width_type=q:w=1.2:g=4.5,equalizer=f=6500:width_type=q:w=1.3:g=3.0,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "treble": f"{HQ_RESAMPLE},highpass=f=100,equalizer=f=3800:width_type=q:w=1.0:g=3.5,equalizer=f=10000:width_type=q:w=1.0:g=6.0,volume=0.90,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "electronic": f"{HQ_RESAMPLE},equalizer=f=50:width_type=q:w=1.2:g=7.0,equalizer=f=125:width_type=q:w=1.0:g=3.5,equalizer=f=500:width_type=q:w=1.5:g=-2.0,equalizer=f=5500:width_type=q:w=1.2:g=3.5,equalizer=f=13000:width_type=q:w=1.0:g=4.0,volume=0.85,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "rock": f"{HQ_RESAMPLE},equalizer=f=75:width_type=q:w=1.0:g=4.0,equalizer=f=2400:width_type=q:w=1.2:g=3.5,equalizer=f=7000:width_type=q:w=1.0:g=3.0,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "nightcore": f"{HQ_RESAMPLE},asetrate=48000*1.25,aresample=48000:filter_size=64:phase_shift=10:cutoff=0.97:osf=fltp,equalizer=f=10000:width_type=q:w=1.0:g=3.0,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "vaporwave": f"{HQ_RESAMPLE},asetrate=48000*0.82,aresample=48000:filter_size=64:phase_shift=10:cutoff=0.97:osf=fltp,equalizer=f=350:width_type=q:w=1.5:g=3.0,equalizer=f=4000:width_type=q:w=1.5:g=-4.0,aecho=0.8:0.88:60:0.4,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "8d": f"{HQ_RESAMPLE},apulsator=hz=0.125:amount=1:offset_l=0:offset_r=0.5:width=1,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
    "normalized": f"{HQ_RESAMPLE},dynaudnorm=f=150:g=15:m=8:r=0.9:b=1,alimiter=limit=0.98:attack=5:release=50:asc=1:level=0",
}

EQ_DESCRIPTIONS = {
    "off": "Flat-response audio with studio resampling and anti-clipping limiting.",
    "studio": "Audiophile master with wide stereo soundstage and clarity.",
    "bass": "Punchy sub-bass and kick with clean low-mids.",
    "heavybass": "Subwoofer bass drive with automatic peak control.",
    "vocal": "Acoustic and vocal clarity.",
    "treble": "Airy top-end sparkle and open highs.",
    "electronic": "EDM curve with punchy kicks and bright synths.",
    "rock": "Warm rhythm bass and driving lead mids.",
    "nightcore": "+25% speed and pitch.",
    "vaporwave": "-18% slowed and reverberant texture.",
    "8d": "Rotating binaural audio.",
    "normalized": "Dynamic volume leveling.",
}


def create_audio_source(
    url_or_path: str,
    is_local: bool = False,
    eq_preset: str = "off",
    volume: float = 1.0,
    seek_seconds: float = 0.0,
) -> discord.AudioSource:
    is_remote = not is_local and url_or_path.startswith(("http://", "https://"))
    try:
        safe_seek = float(seek_seconds)
    except (TypeError, ValueError):
        safe_seek = 0.0
    if not math.isfinite(safe_seek):
        safe_seek = 0.0
    safe_seek = max(0.0, safe_seek)

    before_options = []
    if safe_seek:
        before_options.append(f"-ss {safe_seek:.2f}")
    if is_remote:
        before_options.extend(("-reconnect 1", "-reconnect_streamed 1", "-reconnect_delay_max 5"))
    before_options.append("-nostdin")

    preset = EQ_PRESETS.get((eq_preset or "off").lower().strip(), EQ_PRESETS["off"])
    # Presets historically carried a limiter. Remove it so user gain cannot be
    # applied after limiting; one final limiter always terminates the DSP chain.
    if ",alimiter=" in preset:
        preset = preset.rsplit(",alimiter=", 1)[0]
    filters = [preset] if preset else []
    try:
        safe_volume = float(volume)
    except (TypeError, ValueError):
        safe_volume = 1.0
    if not math.isfinite(safe_volume):
        safe_volume = 1.0
    safe_volume = max(0.0, min(2.0, safe_volume))
    if safe_volume != 1.0:
        filters.append(f"volume={safe_volume:.2f}")
    filters.append(FINAL_LIMITER)

    return discord.FFmpegPCMAudio(
        url_or_path,
        before_options=" ".join(before_options),
        options=f'-vn -af "{",".join(filters)}" -f s16le -ar 48000 -ac 2',
    )


def get_local_file_metadata(filepath: str) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "title": os.path.splitext(os.path.basename(filepath))[0],
        "artist": "Local Audio",
        "duration": 0,
        "path": filepath,
    }
    if not mutagen:
        return metadata
    try:
        audio = mutagen.File(filepath)
        if audio is not None:
            if hasattr(audio.info, "length"):
                metadata["duration"] = int(audio.info.length)
            if "title" in audio:
                metadata["title"] = str(audio["title"][0])
            elif "TIT2" in audio:
                metadata["title"] = str(audio["TIT2"].text[0])
            if "artist" in audio:
                metadata["artist"] = str(audio["artist"][0])
            elif "TPE1" in audio:
                metadata["artist"] = str(audio["TPE1"].text[0])
    except Exception:
        LOGGER.debug("Could not read metadata from %s", filepath, exc_info=True)
    return metadata


# Tag reads open every file, which is slow for large libraries (and OneDrive folders). Rescans reuse the
# previous result for any file whose size and modification time are unchanged.
_METADATA_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_METADATA_CACHE_LOCK = threading.Lock()


def _cached_file_metadata(filepath: str) -> dict[str, Any]:
    try:
        stat = os.stat(filepath)
        signature = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        return get_local_file_metadata(filepath)
    with _METADATA_CACHE_LOCK:
        cached = _METADATA_CACHE.get(filepath)
    if cached and cached[0] == signature:
        return dict(cached[1])
    metadata = get_local_file_metadata(filepath)
    with _METADATA_CACHE_LOCK:
        _METADATA_CACHE[filepath] = (signature, dict(metadata))
    return metadata


def scan_library(directory: str) -> list[dict[str, Any]]:
    found = []
    if not os.path.isdir(directory):
        return found
    for root, _, files in os.walk(directory):
        for filename in files:
            if filename.lower().endswith(SUPPORTED_MEDIA_EXTENSIONS):
                found.append(_cached_file_metadata(os.path.join(root, filename)))
    return found


scan_local_library = scan_library
get_file_metadata = get_local_file_metadata
