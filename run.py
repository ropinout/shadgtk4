#!/usr/bin/env python3
"""Launcher script for shadgui."""

import os
from pathlib import Path
import sys


def _configure_frozen_gtk_env() -> None:
    """Point GI, GSettings, icons, and DLL search paths into the PyInstaller bundle."""
    if not getattr(sys, "frozen", False):
        return

    base_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(str(base_dir))
        except OSError:
            pass

    typelib_dir = base_dir / "lib" / "girepository-1.0"
    if typelib_dir.is_dir():
        os.environ.setdefault("GI_TYPELIB_PATH", str(typelib_dir))

    schemas_dir = base_dir / "share" / "glib-2.0" / "schemas"
    if schemas_dir.is_dir():
        os.environ.setdefault("GSETTINGS_SCHEMA_DIR", str(schemas_dir))

    share_dir = base_dir / "share"
    if share_dir.is_dir():
        existing_xdg = os.environ.get("XDG_DATA_DIRS", "")
        os.environ["XDG_DATA_DIRS"] = (
            f"{share_dir}{os.pathsep}{existing_xdg}" if existing_xdg else str(share_dir)
        )

    pixbuf_root = base_dir / "lib" / "gdk-pixbuf-2.0"
    if pixbuf_root.is_dir():
        for cache_file in pixbuf_root.glob("*/loaders.cache"):
            os.environ.setdefault("GDK_PIXBUF_MODULE_FILE", str(cache_file))
            break


_configure_frozen_gtk_env()

if "--check-imports" in sys.argv:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk  # noqa: F401
    from shadgui.app import ShadApplication  # noqa: F401

    raise SystemExit(0)

from shadgui.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
