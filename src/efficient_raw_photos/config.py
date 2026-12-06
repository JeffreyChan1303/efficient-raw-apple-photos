"""Strict JSON configuration. Unknown fields never silently enable behavior."""
from dataclasses import dataclass
from pathlib import Path
import json

from .model import SafetyError


@dataclass(frozen=True)
class Config:
    dry_run: bool = True
    photo_megapixels: int = 12
    video_height: int = 1080
    video_mbps: int = 8
    volume_uuid: str = ""
    mount_path: str = ""
    archive_name: str = "efficient-raw-apple-photos"

    def __post_init__(self) -> None:
        if self.dry_run is not True:
            raise SafetyError("Live pipeline is unavailable in the foundation release")
        for name, low, high in (("photo_megapixels", 1, 48), ("video_height", 720, 2160),
                                ("video_mbps", 1, 100)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise SafetyError("Invalid compression setting: " + name)
        if any(type(getattr(self, k)) is not str for k in ("volume_uuid", "mount_path", "archive_name")):
            raise SafetyError("Volume configuration must be text")

    @classmethod
    def load(cls, path: Path) -> "Config":
        try:
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise SafetyError("Duplicate configuration key")
                    result[key] = value
                return result
            return cls(**json.loads(path.read_text(), object_pairs_hook=unique))
        except (TypeError, ValueError) as exc:
            raise SafetyError("Invalid configuration") from exc
