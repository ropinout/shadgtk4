"""GTK4 + Libadwaita application entrypoint for shadgui."""

from __future__ import annotations

from pathlib import Path
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk

from . import i18n
from .storage import MediaCache, SessionStore, SettingsStore
from .ui.main_window import MainWindow

APP_ID = "ir.shad.MessengerViewer"


class ShadApplication(Adw.Application):
    """Main Libadwaita application managing window lifecycle, CSS, and localization."""

    def __init__(self, settings_store: SettingsStore | None = None) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._window: MainWindow | None = None
        self.settings_store = settings_store or SettingsStore()
        self.session_store = SessionStore()
        self.media_cache = MediaCache()

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self._apply_saved_preferences()
        self._load_css()

    def _apply_saved_preferences(self) -> None:
        settings = self.settings_store.load()
        lang = i18n.resolve_language(settings.get("language"))
        i18n.set_language(lang)
        Gtk.Widget.set_default_direction(
            Gtk.TextDirection.RTL if lang == "fa" else Gtk.TextDirection.LTR
        )

        scheme = settings.get("color_scheme")
        mgr = Adw.StyleManager.get_default()
        if scheme == "light":
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        elif scheme == "dark":
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        else:
            mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)

    def _load_css(self) -> None:
        css_path = Path(__file__).resolve().parent / "ui" / "style.css"
        if not css_path.is_file():
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(str(css_path))
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def switch_language(self, pref: str) -> None:
        """Persist language preference, update LTR/RTL direction, and rebuild the window."""
        settings = self.settings_store.load()
        settings["language"] = pref if pref in ("auto", "en", "fa") else "auto"
        self.settings_store.save(settings)

        lang = i18n.resolve_language(settings["language"])
        i18n.set_language(lang)
        Gtk.Widget.set_default_direction(
            Gtk.TextDirection.RTL if lang == "fa" else Gtk.TextDirection.LTR
        )

        old_win = self._window
        if old_win is None:
            return

        state = old_win.export_ui_state()
        client = old_win.client
        old_win.stop_background_tasks()

        new_win = MainWindow(
            self,
            client=client,
            session_store=old_win.session_store,
            media_cache=old_win.media_cache,
            settings_store=self.settings_store,
            on_language_change=self.switch_language,
            initial_state=state,
        )
        self._window = new_win
        new_win.present()
        old_win.destroy()

    def do_activate(self) -> None:
        if self._window is None:
            self._window = MainWindow(
                self,
                session_store=self.session_store,
                media_cache=self.media_cache,
                settings_store=self.settings_store,
                on_language_change=self.switch_language,
            )
        self._window.present()


def main(argv: list[str] | None = None) -> int:
    app = ShadApplication()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
