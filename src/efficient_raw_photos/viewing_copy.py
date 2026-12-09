"""Generate a smaller, explicitly checked HEVC movie with the macOS encoder."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional, Tuple

from .model import SafetyError, digest
from .storage import durable

_SOURCE_CODECS = {"prores", "h264", "hevc"}
_ISO6709 = re.compile(
    r"([+-]\d{2}(?:\.\d+)?)([+-]\d{3}(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?/?"
)
_QUICKTIME_DATE = "com.apple.quicktime.creationdate"
_QUICKTIME_LOCATION = "com.apple.quicktime.location.iso6709"
_AVCONVERT = Path("/usr/bin/avconvert")


@dataclass(frozen=True)
class ViewingCopyResult:
    original_bytes: int
    viewing_bytes: int
    capture_date_verified: bool
    location_verified: bool


@dataclass(frozen=True)
class _Movie:
    codec: str
    width: int
    height: int
    rotation: int
    duration: float
    audio_channels: Tuple[int, ...]
    capture_date: Optional[str]
    container_creation_time: Optional[str]
    location: Optional[Tuple[Decimal, Decimal]]


def _timestamp(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", raw.replace("Z", "+00:00"))
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise SafetyError("The movie capture date does not include a time zone")
    # Compare the local time and offset as well as the instant.
    return date.isoformat()


def _location(tags: dict) -> Optional[Tuple[Decimal, Decimal]]:
    raw = tags.get(_QUICKTIME_LOCATION) or tags.get("location") or tags.get("location-eng")
    if raw is None:
        return None
    match = _ISO6709.fullmatch(raw)
    if match is None:
        raise SafetyError("The movie GPS coordinates are not in a supported format")
    latitude, longitude = map(Decimal, match.groups())
    if abs(latitude) > 90 or abs(longitude) > 180:
        raise SafetyError("The movie GPS coordinates are outside their valid range")
    return latitude, longitude


def _probe(path: Path, ffprobe: str) -> _Movie:
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file",
             "-show_format", "-show_streams", "-of", "json", "-i", str(path)],
            check=True, capture_output=True, timeout=30,
        )
        metadata = json.loads(result.stdout)
        streams = metadata["streams"]
        (video,) = (stream for stream in streams if stream["codec_type"] == "video")
        if (video.get("color_transfer") != "bt709" or video.get("color_primaries") != "bt709"
                or video.get("color_space") != "bt709"):
            raise SafetyError("Viewing copies currently support only tagged Rec. 709 SDR video")
        width, height = int(video["width"]), int(video["height"])
        duration = float(metadata["format"]["duration"])
        if width <= 0 or height <= 0 or not math.isfinite(duration) or duration <= 0:
            raise SafetyError("The movie dimensions or duration are invalid")
        rotations = [
            entry["rotation"] for entry in video.get("side_data_list", ()) if "rotation" in entry
        ]
        rotation = float(rotations[0] if rotations else video.get("tags", {}).get("rotate", 0))
        if rotation not in (0, 90, -90, 180, -180, 270, -270):
            raise SafetyError("The movie rotation is not supported")
        tags = {key.casefold(): value for key, value in metadata["format"].get("tags", {}).items()}
        capture_date = _timestamp(tags.get(_QUICKTIME_DATE))
        return _Movie(
            video["codec_name"], width, height, int(rotation) % 360, duration,
            tuple(int(stream["channels"]) for stream in streams if stream["codec_type"] == "audio"),
            capture_date, _timestamp(tags.get("creation_time")) if capture_date is None else None,
            _location(tags),
        )
    except (subprocess.SubprocessError, AttributeError, KeyError, OverflowError,
            TypeError, ValueError) as exc:
        raise SafetyError("Unable to inspect the movie with ffprobe") from exc


def _validate_copy(original: _Movie, viewing: _Movie) -> None:
    if viewing.codec != "hevc":
        raise SafetyError("The viewing copy is not an HEVC movie")
    if (original.rotation != viewing.rotation or not math.isclose(
        original.width / original.height, viewing.width / viewing.height, rel_tol=0.01
    )):
        raise SafetyError("The viewing copy changed the movie orientation or aspect ratio")
    if (abs(original.duration - viewing.duration) > 0.15
            or original.audio_channels != viewing.audio_channels):
        raise SafetyError("The viewing copy changed the movie duration or audio channel counts")
    if original.capture_date is not None and viewing.capture_date != original.capture_date:
        raise SafetyError("The viewing copy changed or lost the movie capture date")
    if (original.container_creation_time is not None
            and viewing.container_creation_time != original.container_creation_time):
        raise SafetyError("The viewing copy changed or lost the container creation time")
    if original.location is not None and viewing.location != original.location:
        raise SafetyError("The viewing copy changed or lost the movie GPS coordinates")


def _identity(info: os.stat_result) -> Tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def create_viewing_copy(source: Path, destination: Path, *,
                        expected_sha256: Optional[str] = None) -> ViewingCopyResult:
    """Create a new .mov file. Verify supported metadata before publication."""
    source, destination = source.absolute(), destination.absolute()
    if destination.suffix.lower() != ".mov":
        raise SafetyError("Choose a new .mov path for the viewing copy")
    source_info = source.lstat()
    if not stat.S_ISREG(source_info.st_mode):
        raise SafetyError("Choose a regular source video file")
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None or not _AVCONVERT.is_file():
        raise SafetyError("Viewing copies require macOS avconvert and ffprobe on PATH")

    if expected_sha256 is not None:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if _identity(os.fstat(stream.fileno())) != _identity(source_info):
                raise SafetyError("The source changed before checksum verification")
            if digest(stream) != (expected_sha256, source_info.st_size):
                raise SafetyError("The source does not match the selected archive manifest")
    original = _probe(source, ffprobe)
    if original.codec not in _SOURCE_CODECS:
        raise SafetyError("Viewing copies currently support ProRes, H.264 and HEVC source video")
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with tempfile.TemporaryDirectory(prefix=".viewing-", dir=destination.parent) as staging:
            output = Path(staging) / "viewing.mov"
            try:
                subprocess.run(
                    [str(_AVCONVERT), "--source", str(source), "--preset", "PresetHEVC1920x1080",
                     "--output", str(output), "--disableMetadataFilter"],
                    check=True, capture_output=True,
                )
            except subprocess.SubprocessError as exc:
                raise SafetyError("The macOS HEVC encoder failed") from exc
            output_info = output.lstat()
            if not stat.S_ISREG(output_info.st_mode) or not 0 < output_info.st_size < source_info.st_size:
                raise SafetyError("The encoder did not produce a smaller regular video file")
            _validate_copy(original, _probe(output, ffprobe))
            if _identity(source.lstat()) != _identity(source_info):
                raise SafetyError("The source movie changed during conversion")
            with output.open("rb") as movie:
                durable(movie.fileno())
            os.link(output, destination.name, dst_dir_fd=directory, follow_symlinks=False)
            os.fsync(directory)
            return ViewingCopyResult(
                source_info.st_size, output_info.st_size,
                original.capture_date is not None, original.location is not None,
            )
    finally:
        os.close(directory)
