"""Local session persistence and file/avatar disk cache."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any


def get_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "shadgui"


def get_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "shadgui"


class SessionStore:
    """Stores Shad authentication material with user-only permissions (0600)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (get_config_dir() / "session.json")

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data.get("auth"):
                return data
        except (OSError, ValueError):
            return None
        return None

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp_path = self.path.with_suffix(".tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def clear(self) -> None:
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass


class MediaCache:
    """Simple disk cache for downloaded avatars and media attachments."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (get_cache_dir() / "files")

    @staticmethod
    def _safe_key(file_id: str | int, suffix: str = "") -> str:
        safe_id = re.sub(r"[^a-zA-Z0-9._-]", "_", str(file_id))
        safe_suffix = re.sub(r"[^a-zA-Z0-9._-]", "", suffix)
        return f"{safe_id}{safe_suffix}"

    def path_for(self, file_id: str | int, ext: str = "") -> Path:
        clean_ext = ext.split("/")[-1].strip() if ext else ""
        suffix = f".{clean_ext.lstrip('.')}" if clean_ext else ""
        return self.root / self._safe_key(file_id, suffix)

    def get(self, file_id: str | int, ext: str = "") -> bytes | None:
        p = self.path_for(file_id, ext)
        if p.is_file():
            try:
                return p.read_bytes()
            except OSError:
                return None
        return None

    def put(self, file_id: str | int, data: bytes, ext: str = "") -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        p = self.path_for(file_id, ext)
        tmp = p.with_suffix(p.suffix + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        return p


class SettingsStore:
    """Persists UI preferences such as language, color scheme, and auto-seen."""

    DEFAULT_SETTINGS: dict[str, Any] = {
        "language": "auto",  # "auto" | "en" | "fa"
        "color_scheme": "default",  # "default" | "light" | "dark"
        "auto_mark_read": False,
    }

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (get_config_dir() / "settings.json")

    def load(self) -> dict[str, Any]:
        settings = dict(self.DEFAULT_SETTINGS)
        if not self.path.exists():
            return settings
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for key in self.DEFAULT_SETTINGS:
                    if key in raw:
                        settings[key] = raw[key]
        except (OSError, ValueError):
            pass
        if settings.get("language") not in ("auto", "en", "fa"):
            settings["language"] = "auto"
        if settings.get("color_scheme") not in ("default", "light", "dark"):
            settings["color_scheme"] = "default"
        settings["auto_mark_read"] = bool(settings.get("auto_mark_read", False))
        return settings

    def save(self, settings: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(settings, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.path)
