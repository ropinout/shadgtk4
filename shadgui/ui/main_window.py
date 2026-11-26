"""Main GTK4 + Libadwaita application window with split sidebar, context menus, folders, and media."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .. import i18n
from ..client import ShadApiError, ShadClient
from ..jalali import date_key, format_date_separator, format_digits
from ..models import (
    chat_sort_key,
    extract_guid,
    extract_message_preview,
    folder_matches_chat,
    format_file_size,
    get_object_display_name,
    infer_object_type,
)
from ..socket_client import ShadSocketClient
from ..storage import MediaCache, SessionStore, SettingsStore
from .chat_row import ChatRow
from .login_view import LoginView
from .message_row import DEFAULT_REACTIONS, MessageBubble


def load_shad_logo_paintable() -> Gdk.Paintable | None:
    """Load the bundled Shad SVG logo as a Gdk.Paintable, or return None."""
    logo_path = Path(__file__).resolve().parent / "shad-logo.svg"
    if not logo_path.is_file():
        return None
    try:
        return Gdk.Texture.new_from_filename(str(logo_path))
    except Exception:
        return None


class MainWindow(Adw.ApplicationWindow):
    """Primary desktop window hosting login flow and split-pane messenger."""

    def __init__(
        self,
        application: Adw.Application,
        client: ShadClient | None = None,
        session_store: SessionStore | None = None,
        media_cache: MediaCache | None = None,
        settings_store: SettingsStore | None = None,
        on_language_change: Callable[[str], None] | None = None,
        initial_state: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(application=application)
        self.set_title(i18n.tr("app_title"))
        self.set_default_size(1120, 740)

        self.client = client or ShadClient()
        self.session_store = session_store or SessionStore()
        self.media_cache = media_cache or MediaCache()
        self.settings_store = settings_store or SettingsStore()
        self.settings = self.settings_store.load()
        self._on_language_change = on_language_change
        self._avatar_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="shad-avatar")

        # In-memory messenger state (optionally restored across live language switch)
        state = initial_state or {}
        self.chats: dict[str, dict[str, Any]] = state.get("chats") or {}
        self.abs_map: dict[str, dict[str, Any]] = state.get("abs_map") or {}
        self.folders: list[dict[str, Any]] = state.get("folders") or []
        self.available_reactions: list[dict[str, Any]] = (
            state.get("available_reactions") or list(DEFAULT_REACTIONS)
        )
        self.chat_state: dict[str, Any] = state.get("chat_state") or {
            "has_continue": False,
            "start_id": None,
            "state": None,
        }
        self.convs: dict[str, dict[str, Any]] = state.get("convs") or {}
        self.active_chat_guid: str | None = state.get("active_chat_guid")
        self.filter_category: str = state.get("filter_category") or "all"
        self.search_query: str = state.get("search_query") or ""
        self.chat_search_query: str = state.get("chat_search_query") or ""
        self.reply_to_msg: dict[str, Any] | None = None
        self.auto_mark_read: bool = bool(self.settings.get("auto_mark_read", False))
        self._activity_timers: dict[str, int] = {}
        self._poll_timer_id: int | None = None
        self._last_typing_sent: float = 0.0
        self._avatar_inflight: set[str] = set()
        self._texture_cache: dict[str, Gdk.Texture] = state.get("texture_cache") or {}
        self._rows_by_guid: dict[str, ChatRow] = {}
        self._folder_toggles: list[Adw.Toggle] = []

        self.socket_client = ShadSocketClient(
            auth_provider=lambda: self.client.auth,
            urls_provider=self.client.socket_urls,
            on_push=lambda payload: GLib.idle_add(self._on_ws_push, payload),
            on_status=lambda ok, detail: GLib.idle_add(self._on_ws_status, ok, detail),
        )

        self._setup_actions()
        self._build_ui()
        self.connect("close-request", self._on_close_request)

        if state.get("has_restored_session") and self.client.is_authenticated:
            self.root_stack.set_visible_child_name("messenger")
            self.socket_client.start()
            self._start_poll_timer()
            self._sync_folder_toggles()
            if self.chats:
                self._rebuild_chat_list()
                self.load_more_chats_btn.set_visible(bool(self.chat_state.get("has_continue")))
            else:
                self.sidebar_stack.set_visible_child_name("loading")
                self._refresh_all()
            if self.active_chat_guid and self.active_chat_guid in self.chats:
                self.content_stack.set_visible_child_name("chat")
                self.split_view.set_show_content(True)
                self._update_active_header()
                if self.active_chat_guid in self.convs:
                    self._render_messages(scroll_to_bottom=True)
        else:
            saved = self.session_store.load()
            if saved:
                self.client.load_session(saved)
                self._enter_messenger()
            else:
                self.root_stack.set_visible_child_name("login")

    def export_ui_state(self) -> dict[str, Any]:
        """Snapshot in-memory messenger state for seamless live language switching."""
        return {
            "has_restored_session": self.client.is_authenticated,
            "chats": self.chats,
            "abs_map": self.abs_map,
            "folders": self.folders,
            "available_reactions": self.available_reactions,
            "chat_state": self.chat_state,
            "convs": self.convs,
            "active_chat_guid": self.active_chat_guid,
            "filter_category": self.filter_category,
            "search_query": self.search_query,
            "chat_search_query": self.chat_search_query,
            "texture_cache": self._texture_cache,
        }

    def stop_background_tasks(self) -> None:
        """Stop timers, WebSocket, and avatar pool without clearing saved session."""
        self._stop_poll_timer()
        self.socket_client.stop()
        self._avatar_pool.shutdown(wait=False)

    # ------------------------------------------------------------------
    # Actions & UI Construction
    # ------------------------------------------------------------------

    def _setup_actions(self) -> None:
        act_refresh = Gio.SimpleAction.new("refresh", None)
        act_refresh.connect("activate", lambda *_: self._refresh_all())
        self.add_action(act_refresh)

        act_profile = Gio.SimpleAction.new("profile", None)
        act_profile.connect("activate", lambda *_: self._show_profile_dialog())
        self.add_action(act_profile)

        act_logout = Gio.SimpleAction.new("logout", None)
        act_logout.connect("activate", lambda *_: self._confirm_logout())
        self.add_action(act_logout)

        act_auto_seen = Gio.SimpleAction.new_stateful(
            "auto-seen",
            None,
            GLib.Variant.new_boolean(self.auto_mark_read),
        )
        act_auto_seen.connect("change-state", self._on_toggle_auto_seen)
        self.add_action(act_auto_seen)

        act_theme = Gio.SimpleAction.new_stateful(
            "color-scheme",
            GLib.VariantType.new("s"),
            GLib.Variant.new_string(str(self.settings.get("color_scheme") or "default")),
        )
        act_theme.connect("change-state", self._on_change_color_scheme)
        self.add_action(act_theme)

        act_lang = Gio.SimpleAction.new_stateful(
            "language",
            GLib.VariantType.new("s"),
            GLib.Variant.new_string(str(self.settings.get("language") or "auto")),
        )
        act_lang.connect("change-state", self._on_change_language)
        self.add_action(act_lang)

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        self.root_stack = Gtk.Stack()
        self.root_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        self.login_view = LoginView(self.client, self._on_login_success)
        self.root_stack.add_named(self.login_view, "login")

        self.split_view = Adw.NavigationSplitView()
        self.split_view.set_min_sidebar_width(300)
        self.split_view.set_max_sidebar_width(420)
        self.split_view.set_sidebar_width_fraction(0.34)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 740sp"))
        bp.add_setter(self.split_view, "collapsed", True)
        self.add_breakpoint(bp)

        self.split_view.set_sidebar(self._build_sidebar_page())
        self.split_view.set_content(self._build_content_page())
        self.root_stack.add_named(self.split_view, "messenger")

        self.toast_overlay.set_child(self.root_stack)
        self.set_content(self.toast_overlay)

    def _build_sidebar_page(self) -> Adw.NavigationPage:
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        title_lbl = Gtk.Label(label=i18n.tr("chats_title"))
        title_lbl.add_css_class("heading")
        title_box.append(title_lbl)

        self.ws_status_lbl = Gtk.Label(label=i18n.tr("ws_connecting"))
        self.ws_status_lbl.add_css_class("ws-dot-offline")
        title_box.append(self.ws_status_lbl)
        header.set_title_widget(title_box)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.set_tooltip_text(i18n.tr("refresh_chats_tooltip"))
        refresh_btn.connect("clicked", lambda *_: self._refresh_all())
        header.pack_start(refresh_btn)

        menu = Gio.Menu()
        menu.append(i18n.tr("menu_profile"), "win.profile")
        menu.append(i18n.tr("menu_auto_seen"), "win.auto-seen")

        lang_menu = Gio.Menu()
        lang_menu.append(i18n.tr("menu_lang_auto"), "win.language::auto")
        lang_menu.append(i18n.tr("menu_lang_en"), "win.language::en")
        lang_menu.append(i18n.tr("menu_lang_fa"), "win.language::fa")
        menu.append_submenu(i18n.tr("menu_language"), lang_menu)

        theme_menu = Gio.Menu()
        theme_menu.append(i18n.tr("menu_theme_system"), "win.color-scheme::default")
        theme_menu.append(i18n.tr("menu_theme_light"), "win.color-scheme::light")
        theme_menu.append(i18n.tr("menu_theme_dark"), "win.color-scheme::dark")
        menu.append_submenu(i18n.tr("menu_theme"), theme_menu)

        menu.append(i18n.tr("menu_logout"), "win.logout")

        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu_btn.set_menu_model(menu)
        header.pack_end(menu_btn)
        toolbar.add_top_bar(header)

        # Search + Filter bar
        controls_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        controls_box.set_margin_top(6)
        controls_box.set_margin_bottom(6)
        controls_box.set_margin_start(10)
        controls_box.set_margin_end(10)

        self.search_entry = Gtk.SearchEntry(placeholder_text=i18n.tr("search_chats_placeholder"))
        if self.search_query:
            self.search_entry.set_text(self.search_query)
        self.search_entry.connect("search-changed", self._on_search_changed)
        controls_box.append(self.search_entry)

        self.global_search_btn = Gtk.Button(label=i18n.tr("global_search_btn"))
        self.global_search_btn.add_css_class("flat")
        self.global_search_btn.set_visible(bool(self.search_query.strip()))
        self.global_search_btn.connect("clicked", lambda *_: self._run_global_search())
        controls_box.append(self.global_search_btn)

        self.filter_group = Adw.ToggleGroup()
        self.filter_group.set_homogeneous(False)
        for name, label in (
            ("all", i18n.tr("filter_all")),
            ("unread", i18n.tr("filter_unread")),
            ("user", i18n.tr("filter_user")),
            ("group", i18n.tr("filter_group")),
            ("channel", i18n.tr("filter_channel")),
        ):
            t = Adw.Toggle(name=name, label=label)
            self.filter_group.add(t)
        self.filter_group.set_active_name(self.filter_category)
        self.filter_group.connect("notify::active-name", self._on_filter_changed)

        filter_scroll = Gtk.ScrolledWindow()
        filter_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        filter_scroll.set_child(self.filter_group)
        controls_box.append(filter_scroll)

        toolbar.add_top_bar(controls_box)

        # Chat List
        self.sidebar_stack = Gtk.Stack()

        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        loading_box.set_valign(Gtk.Align.CENTER)
        loading_box.set_halign(Gtk.Align.CENTER)
        loading_box.append(Adw.Spinner())
        loading_box.append(Gtk.Label(label=i18n.tr("loading_chats")))
        self.sidebar_stack.add_named(loading_box, "loading")

        list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.chat_scroll = Gtk.ScrolledWindow(vexpand=True)
        self.chat_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        list_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.chat_listbox = Gtk.ListBox()
        self.chat_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.chat_listbox.add_css_class("navigation-sidebar")
        self.chat_listbox.connect("row-selected", self._on_chat_row_selected)
        list_inner.append(self.chat_listbox)

        self.load_more_chats_btn = Gtk.Button(label=i18n.tr("load_more_chats"))
        self.load_more_chats_btn.add_css_class("flat")
        self.load_more_chats_btn.set_margin_bottom(10)
        self.load_more_chats_btn.set_visible(False)
        self.load_more_chats_btn.connect("clicked", lambda *_: self._load_more_chats())
        list_inner.append(self.load_more_chats_btn)

        self.chat_scroll.set_child(list_inner)
        list_container.append(self.chat_scroll)
        self.sidebar_stack.add_named(list_container, "list")

        empty_chats = Adw.StatusPage(
            icon_name="system-search-symbolic",
            title=i18n.tr("no_chats_title"),
            description=i18n.tr("no_chats_desc"),
        )
        self.sidebar_stack.add_named(empty_chats, "empty")

        toolbar.set_content(self.sidebar_stack)
        return Adw.NavigationPage.new(toolbar, i18n.tr("chats_title"))

    def _build_content_page(self) -> Adw.NavigationPage:
        self.content_stack = Gtk.Stack()

        empty_page = Adw.StatusPage(
            title=i18n.tr("empty_chat_title"),
            description=i18n.tr("empty_chat_desc"),
        )
        logo = load_shad_logo_paintable()
        if logo is not None:
            empty_page.set_paintable(logo)
        else:
            empty_page.set_icon_name("chat-message-new-symbolic")
        self.content_stack.add_named(empty_page, "empty")

        chat_toolbar = Adw.ToolbarView()

        chat_header = Adw.HeaderBar()
        header_title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.active_avatar = Adw.Avatar(size=32, show_initials=True)
        header_title_box.append(self.active_avatar)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.active_title_lbl = Gtk.Label(xalign=0.0)
        self.active_title_lbl.add_css_class("heading")
        self.active_title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.active_subtitle_lbl = Gtk.Label(xalign=0.0)
        self.active_subtitle_lbl.add_css_class("msg-meta")
        self.active_subtitle_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_col.append(self.active_title_lbl)
        title_col.append(self.active_subtitle_lbl)
        header_title_box.append(title_col)
        chat_header.set_title_widget(header_title_box)

        self.inchat_search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic")
        self.inchat_search_btn.set_tooltip_text(i18n.tr("inchat_search_tooltip"))
        self.inchat_search_btn.connect("toggled", self._on_inchat_search_toggled)
        chat_header.pack_end(self.inchat_search_btn)

        self.mark_read_btn = Gtk.Button.new_from_icon_name("object-select-symbolic")
        self.mark_read_btn.set_tooltip_text(i18n.tr("mark_read_tooltip"))
        self.mark_read_btn.connect("clicked", lambda *_: self._mark_active_chat_read())
        chat_header.pack_end(self.mark_read_btn)

        info_btn = Gtk.Button.new_from_icon_name("dialog-information-symbolic")
        info_btn.set_tooltip_text(i18n.tr("chat_info_tooltip"))
        info_btn.connect("clicked", lambda *_: self._show_chat_info_dialog())
        chat_header.pack_end(info_btn)

        refresh_msgs_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_msgs_btn.set_tooltip_text(i18n.tr("refresh_msgs_tooltip"))
        refresh_msgs_btn.connect("clicked", lambda *_: self._reload_active_messages())
        chat_header.pack_end(refresh_msgs_btn)

        chat_toolbar.add_top_bar(chat_header)

        # In-chat search bar
        self.inchat_search_bar = Gtk.SearchBar()
        self.inchat_search_entry = Gtk.SearchEntry(
            placeholder_text=i18n.tr("inchat_search_placeholder")
        )
        self.inchat_search_entry.connect("search-changed", self._on_inchat_search_changed)
        self.inchat_search_bar.set_child(self.inchat_search_entry)
        self.inchat_search_bar.connect_entry(self.inchat_search_entry)
        chat_toolbar.add_top_bar(self.inchat_search_bar)

        # Pinned message bar
        self.pinned_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.pinned_bar.add_css_class("pinned-bar")
        self.pinned_bar.set_visible(False)
        self.pinned_bar.append(Gtk.Image.new_from_icon_name("view-pin-symbolic"))
        self.pinned_lbl = Gtk.Label(xalign=0.0)
        self.pinned_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.pinned_lbl.set_hexpand(True)
        self.pinned_bar.append(self.pinned_lbl)
        chat_toolbar.add_top_bar(self.pinned_bar)

        # Messages scroll area
        self.msg_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.msg_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=600)
        clamp.set_margin_top(12)
        clamp.set_margin_bottom(12)

        msg_outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self.older_msgs_btn = Gtk.Button(label=i18n.tr("load_older_msgs"))
        self.older_msgs_btn.add_css_class("flat")
        self.older_msgs_btn.set_halign(Gtk.Align.CENTER)
        self.older_msgs_btn.set_visible(False)
        self.older_msgs_btn.connect("clicked", lambda *_: self._load_older_messages())
        msg_outer.append(self.older_msgs_btn)

        self.msg_loading_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.msg_loading_box.set_halign(Gtk.Align.CENTER)
        self.msg_loading_box.append(Adw.Spinner())
        self.msg_loading_box.append(Gtk.Label(label=i18n.tr("loading_msgs")))
        self.msg_loading_box.set_visible(False)
        msg_outer.append(self.msg_loading_box)

        self.msg_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        msg_outer.append(self.msg_list_box)

        clamp.set_child(msg_outer)
        self.msg_scroll.set_child(clamp)
        chat_toolbar.set_content(self.msg_scroll)

        # Bottom composer (hidden automatically for read-only channels)
        composer_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.reply_preview_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.reply_preview_bar.add_css_class("pinned-bar")
        self.reply_preview_bar.set_visible(False)
        self.reply_preview_lbl = Gtk.Label(xalign=0.0)
        self.reply_preview_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.reply_preview_lbl.set_hexpand(True)
        self.reply_preview_bar.append(self.reply_preview_lbl)
        cancel_reply_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        cancel_reply_btn.add_css_class("flat")
        cancel_reply_btn.connect("clicked", lambda *_: self._set_reply_target(None))
        self.reply_preview_bar.append(cancel_reply_btn)
        composer_container.append(self.reply_preview_bar)

        self.composer_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.composer_box.add_css_class("composer-box")

        self.attach_btn = Gtk.Button.new_from_icon_name("mail-attachment-symbolic")
        self.attach_btn.add_css_class("flat")
        self.attach_btn.set_tooltip_text(i18n.tr("attach_tooltip"))
        self.attach_btn.connect("clicked", lambda *_: self._on_attach_file())
        self.composer_box.append(self.attach_btn)

        self.msg_entry = Gtk.Entry(placeholder_text=i18n.tr("composer_placeholder"))
        self.msg_entry.set_hexpand(True)
        self.msg_entry.connect("activate", lambda *_: self._on_send_message())
        self.msg_entry.connect("changed", self._on_composer_typing)
        self.composer_box.append(self.msg_entry)

        self.send_msg_btn = Gtk.Button.new_from_icon_name("mail-send-symbolic")
        self.send_msg_btn.add_css_class("suggested-action")
        self.send_msg_btn.add_css_class("circular")
        self.send_msg_btn.set_tooltip_text(i18n.tr("send_tooltip"))
        self.send_msg_btn.connect("clicked", lambda *_: self._on_send_message())
        self.composer_box.append(self.send_msg_btn)
        composer_container.append(self.composer_box)

        chat_toolbar.add_bottom_bar(composer_container)

        self.content_stack.add_named(chat_toolbar, "chat")
        self.content_stack.set_visible_child_name("empty")
        return Adw.NavigationPage.new(self.content_stack, i18n.tr("messages_page_title"))

    # ------------------------------------------------------------------
    # Lifecycle & Auth Transitions
    # ------------------------------------------------------------------

    def _on_close_request(self, *_args: Any) -> bool:
        self.stop_background_tasks()
        return False

    def _on_login_success(self, session_data: dict[str, Any], _phone: str) -> None:
        self.session_store.save(session_data)
        self._enter_messenger()
        self.show_toast(i18n.tr("login_success_toast"))

    def _enter_messenger(self) -> None:
        self.root_stack.set_visible_child_name("messenger")
        self.sidebar_stack.set_visible_child_name("loading")
        self.socket_client.start()
        self._start_poll_timer()
        self._refresh_all()

    def _start_poll_timer(self) -> None:
        self._stop_poll_timer()
        self._poll_timer_id = GLib.timeout_add_seconds(45, self._on_poll_timer)

    def _stop_poll_timer(self) -> None:
        if self._poll_timer_id is not None:
            GLib.source_remove(self._poll_timer_id)
            self._poll_timer_id = None

    def _on_poll_timer(self) -> bool:
        if not self.client.is_authenticated:
            self._poll_timer_id = None
            return False
        self._poll_updates()
        return True

    def _confirm_logout(self) -> None:
        dlg = Adw.AlertDialog(
            heading=i18n.tr("logout_heading"),
            body=i18n.tr("logout_body"),
        )
        dlg.add_response("cancel", i18n.tr("cancel_btn"))
        dlg.add_response("logout", i18n.tr("logout_btn"))
        dlg.set_response_appearance("logout", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")
        dlg.connect("response", self._on_logout_dialog_response)
        dlg.present(self)

    def _on_logout_dialog_response(self, _dlg: Adw.AlertDialog, response: str) -> None:
        if response != "logout":
            return
        self._stop_poll_timer()
        self.socket_client.stop()

        def worker() -> None:
            self.client.logout()
            GLib.idle_add(self._finish_logout)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_logout(self) -> None:
        self.session_store.clear()
        self.chats.clear()
        self.convs.clear()
        self.abs_map.clear()
        self.folders.clear()
        self._rows_by_guid.clear()
        self.active_chat_guid = None
        while child := self.chat_listbox.get_first_child():
            self.chat_listbox.remove(child)
        self.content_stack.set_visible_child_name("empty")
        self.root_stack.set_visible_child_name("login")
        self.show_toast(i18n.tr("logged_out_toast"))

    def _on_toggle_auto_seen(self, action: Gio.SimpleAction, value: GLib.Variant) -> None:
        action.set_state(value)
        self.auto_mark_read = value.get_boolean()
        self.settings["auto_mark_read"] = self.auto_mark_read
        self.settings_store.save(self.settings)

    def _on_change_color_scheme(self, action: Gio.SimpleAction, value: GLib.Variant) -> None:
        action.set_state(value)
        mode = value.get_string()
        self.settings["color_scheme"] = mode
        self.settings_store.save(self.settings)
        mgr = Adw.StyleManager.get_default()
        if mode == "light":
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        elif mode == "dark":
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        else:
            mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)

    def _on_change_language(self, action: Gio.SimpleAction, value: GLib.Variant) -> None:
        pref = value.get_string()
        action.set_state(value)
        if self._on_language_change is not None:
            self._on_language_change(pref)
        else:
            self.settings["language"] = pref
            self.settings_store.save(self.settings)
            lang = i18n.resolve_language(pref)
            i18n.set_language(lang)
            Gtk.Widget.set_default_direction(
                Gtk.TextDirection.RTL if lang == "fa" else Gtk.TextDirection.LTR
            )

    def show_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast.new(message))

    # ------------------------------------------------------------------
    # Data Sync: Chats, Folders, Reactions, Updates & Avatars
    # ------------------------------------------------------------------

    def _refresh_all(self) -> None:
        if not self.client.is_authenticated:
            return

        def worker() -> None:
            try:
                if not self.client.dcs.get("storages"):
                    try:
                        self.client.refresh_dcs()
                    except ShadApiError:
                        pass
                res = self.client.get_chats(start_id=None)
                folders: list[dict[str, Any]] = []
                try:
                    f_res = self.client.get_folders()
                    folders = list(f_res.get("folders") or [])
                except Exception:
                    folders = []
                reactions: list[dict[str, Any]] = []
                try:
                    reactions = self.client.get_available_reactions()
                except Exception:
                    reactions = []
                GLib.idle_add(self._on_chats_loaded, res, False, folders, reactions)
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)
            except Exception as exc:
                GLib.idle_add(self.show_toast, i18n.tr("chats_load_error", err=exc))

        threading.Thread(target=worker, daemon=True).start()

    def _load_more_chats(self) -> None:
        start_id = self.chat_state.get("start_id")
        if not start_id:
            return
        self.load_more_chats_btn.set_sensitive(False)

        def worker() -> None:
            try:
                res = self.client.get_chats(start_id=start_id)
                GLib.idle_add(self._on_chats_loaded, res, True, None, None)
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)
            finally:
                GLib.idle_add(self.load_more_chats_btn.set_sensitive, True)

        threading.Thread(target=worker, daemon=True).start()

    def _poll_updates(self) -> None:
        state = self.chat_state.get("state")
        if not state:
            return

        def worker() -> None:
            try:
                res = self.client.get_chats_updates(state)
                GLib.idle_add(self._on_chats_updates, res)
            except ShadApiError as exc:
                if exc.is_invalid_session:
                    GLib.idle_add(self._handle_api_error, exc)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_chats_loaded(
        self,
        res: dict[str, Any],
        append: bool,
        folders: list[dict[str, Any]] | None = None,
        reactions: list[dict[str, Any]] | None = None,
    ) -> None:
        chats_list = res.get("chats") or []
        if not append:
            self.chats.clear()

        for chat in chats_list:
            guid = str(chat.get("object_guid") or "")
            if not guid:
                continue
            self.chats[guid] = chat
            abs_obj = chat.get("abs_object")
            if isinstance(abs_obj, dict):
                self.abs_map[guid] = abs_obj

        if folders is not None and not append:
            self.folders = folders
            self._sync_folder_toggles()
        if reactions:
            self.available_reactions = reactions

        self.chat_state["has_continue"] = bool(res.get("has_continue"))
        self.chat_state["start_id"] = res.get("next_start_id")
        if not append and res.get("state") is not None:
            self.chat_state["state"] = res.get("state")

        self.load_more_chats_btn.set_visible(self.chat_state["has_continue"])
        self._rebuild_chat_list()
        self.session_store.save(self.client.export_session())

    def _sync_folder_toggles(self) -> None:
        for t in self._folder_toggles:
            self.filter_group.remove(t)
        self._folder_toggles.clear()

        for folder in self.folders:
            fid = str(folder.get("folder_id") or "")
            name = (folder.get("name") or "").strip()
            if not fid or not name or fid == "all_chats":
                continue
            t = Adw.Toggle(name=f"folder:{fid}", label=name)
            self.filter_group.add(t)
            self._folder_toggles.append(t)

        if self.filter_category.startswith("folder:"):
            valid_names = {f"folder:{f.get('folder_id')}" for f in self.folders}
            if self.filter_category not in valid_names:
                self.filter_category = "all"
                self.filter_group.set_active_name("all")

    def _on_chats_updates(self, res: dict[str, Any]) -> None:
        if res.get("status") == "OldState":
            self._refresh_all()
            return
        if res.get("new_state") is not None:
            self.chat_state["state"] = res.get("new_state")
        updated = res.get("chats") or []
        if updated:
            for chat in updated:
                guid = str(chat.get("object_guid") or "")
                if guid:
                    self.chats[guid] = chat
                    if isinstance(chat.get("abs_object"), dict):
                        self.abs_map[guid] = chat["abs_object"]
            self._rebuild_chat_list()

    def _rebuild_chat_list(self) -> None:
        selected_guid = self.active_chat_guid

        while child := self.chat_listbox.get_first_child():
            self.chat_listbox.remove(child)
        self._rows_by_guid.clear()

        sorted_chats = sorted(self.chats.values(), key=chat_sort_key, reverse=True)
        q = self.search_query.strip().lower()
        cat = self.filter_category

        active_folder: dict[str, Any] | None = None
        if cat.startswith("folder:"):
            target_fid = cat.split(":", 1)[1]
            active_folder = next(
                (f for f in self.folders if str(f.get("folder_id") or "") == target_fid),
                None,
            )

        visible_count = 0
        for chat in sorted_chats:
            guid = str(chat.get("object_guid") or "")
            abs_obj = chat.get("abs_object") or self.abs_map.get(guid)
            obj_type = infer_object_type(guid, abs_obj)

            if active_folder is not None:
                if not folder_matches_chat(active_folder, chat, abs_obj):
                    continue
            elif cat == "unread" and int(chat.get("count_unseen") or 0) <= 0:
                continue
            elif cat == "user" and obj_type != "User":
                continue
            elif cat == "group" and obj_type != "Group":
                continue
            elif cat == "channel" and obj_type != "Channel":
                continue

            if q:
                title = get_object_display_name(abs_obj, guid, self.client.my_user_guid).lower()
                preview = extract_message_preview(chat.get("last_message"), self.abs_map).lower()
                if q not in title and q not in preview:
                    continue

            row = ChatRow(guid, on_context_action=self._on_chat_context_action)
            row.update_data(chat, self.abs_map, my_user_guid=self.client.my_user_guid)
            self._rows_by_guid[guid] = row
            self.chat_listbox.append(row)
            visible_count += 1
            self._ensure_row_avatar(row)
            if selected_guid == guid:
                self.chat_listbox.select_row(row)

        if visible_count == 0:
            self.sidebar_stack.set_visible_child_name("empty")
        else:
            self.sidebar_stack.set_visible_child_name("list")

    def _ensure_row_avatar(self, row: ChatRow) -> None:
        desc = row.avatar_descriptor
        if not desc:
            return
        file_id = str(desc["file_id"])
        if file_id in self._texture_cache:
            row.set_avatar_texture(self._texture_cache[file_id])
            return

        cached = self.media_cache.get(file_id, "avatar")
        if cached:
            tex = self._bytes_to_texture(cached)
            if tex:
                self._texture_cache[file_id] = tex
                row.set_avatar_texture(tex)
            return

        if file_id in self._avatar_inflight:
            return
        self._avatar_inflight.add(file_id)

        def worker() -> None:
            try:
                data = self.client.download_file(desc)
                self.media_cache.put(file_id, data, "avatar")
                GLib.idle_add(self._apply_avatar_bytes, file_id, data)
            except Exception:
                pass
            finally:
                self._avatar_inflight.discard(file_id)

        self._avatar_pool.submit(worker)

    def _apply_avatar_bytes(self, file_id: str, data: bytes) -> None:
        tex = self._bytes_to_texture(data)
        if not tex:
            return
        self._texture_cache[file_id] = tex
        for guid, row in self._rows_by_guid.items():
            if row.avatar_file_id == file_id:
                row.set_avatar_texture(tex)
                if guid == self.active_chat_guid:
                    self.active_avatar.set_custom_image(tex)

    @staticmethod
    def _bytes_to_texture(data: bytes) -> Gdk.Texture | None:
        try:
            return Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Chat Right-Click Context Actions & Global Search
    # ------------------------------------------------------------------

    def _on_chat_context_action(self, chat: dict[str, Any], action: str) -> None:
        guid = str(chat.get("object_guid") or "")
        if not guid:
            return
        abs_obj = chat.get("abs_object") or self.abs_map.get(guid)
        title = get_object_display_name(abs_obj, guid, my_user_guid=self.client.my_user_guid)

        if action in ("pin", "unpin", "mute", "unmute"):
            api_action = {"pin": "Pin", "unpin": "Unpin", "mute": "Mute", "unmute": "Unmute"}[action]

            def worker() -> None:
                try:
                    res = self.client.set_action_chat(guid, api_action)
                    cu = res.get("chat_update") or {
                        "action": "Edit",
                        "object_guid": guid,
                        "is_pinned": action == "pin" if action in ("pin", "unpin") else chat.get("is_pinned"),
                        "is_mute": action == "mute" if action in ("mute", "unmute") else chat.get("is_mute"),
                    }
                    GLib.idle_add(self._apply_chat_updates, [cu])
                except ShadApiError as exc:
                    GLib.idle_add(self._handle_api_error, exc)

            threading.Thread(target=worker, daemon=True).start()
            return

        if action == "mark_read":
            last_mid = chat.get("last_message_id") or (chat.get("last_message") or {}).get("message_id")
            if last_mid:
                def worker() -> None:
                    try:
                        self.client.seen_chats({guid: str(last_mid)})
                        GLib.idle_add(self._on_chat_marked_read, guid, str(last_mid))
                    except Exception:
                        pass

                threading.Thread(target=worker, daemon=True).start()
            return

        if action in ("clear_history", "leave_group", "leave_channel"):
            body = (
                i18n.tr("ctx_clear_history_body", title=title)
                if action == "clear_history"
                else i18n.tr("ctx_leave_body", title=title)
            )
            dlg = Adw.AlertDialog(heading=title, body=body)
            dlg.add_response("cancel", i18n.tr("cancel_btn"))
            dlg.add_response("confirm", i18n.tr("ctx_confirm"))
            dlg.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.set_default_response("cancel")
            dlg.set_close_response("cancel")
            dlg.connect("response", lambda _d, resp: self._exec_destructive_chat_action(chat, action) if resp == "confirm" else None)
            dlg.present(self)

    def _exec_destructive_chat_action(self, chat: dict[str, Any], action: str) -> None:
        guid = str(chat.get("object_guid") or "")
        last_mid = chat.get("last_message_id") or "0"

        def worker() -> None:
            try:
                if action == "clear_history":
                    self.client.delete_chat_history(guid, last_mid)
                    GLib.idle_add(self._on_chat_cleared_local, guid)
                elif action == "leave_group":
                    self.client.leave_group(guid)
                    GLib.idle_add(self._apply_chat_updates, [{"action": "Delete", "object_guid": guid}])
                elif action == "leave_channel":
                    self.client.leave_channel(guid)
                    GLib.idle_add(self._apply_chat_updates, [{"action": "Delete", "object_guid": guid}])
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)

        threading.Thread(target=worker, daemon=True).start()

    def _on_chat_cleared_local(self, guid: str) -> None:
        if guid in self.convs:
            self.convs[guid]["messages"].clear()
        if guid == self.active_chat_guid:
            self._render_messages(scroll_to_bottom=False)
        self._refresh_all()

    def _run_global_search(self) -> None:
        query = self.search_query.strip()
        if not query:
            return

        dlg = Adw.Dialog(title=i18n.tr("global_search_results"), content_width=440, content_height=460)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        stack = Gtk.Stack()

        spin_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        spin_box.set_valign(Gtk.Align.CENTER)
        spin_box.set_halign(Gtk.Align.CENTER)
        spin_box.append(Adw.Spinner())
        stack.add_named(spin_box, "loading")

        scroll = Gtk.ScrolledWindow(vexpand=True)
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")
        listbox.set_margin_top(12)
        listbox.set_margin_bottom(12)
        listbox.set_margin_start(12)
        listbox.set_margin_end(12)
        scroll.set_child(listbox)
        stack.add_named(scroll, "list")

        empty = Adw.StatusPage(
            icon_name="system-search-symbolic",
            title=i18n.tr("global_search_empty"),
        )
        stack.add_named(empty, "empty")
        toolbar.set_content(stack)
        dlg.set_child(toolbar)
        dlg.present(self)

        def worker() -> None:
            try:
                objs: list[dict[str, Any]] = []
                if query.startswith("@") and len(query) >= 5:
                    res = self.client.get_object_by_username(query)
                    if res.get("exist") and isinstance(res.get("chat"), dict):
                        c = res["chat"]
                        ao = c.get("abs_object") or {}
                        objs.append({"object_guid": c.get("object_guid"), "type": ao.get("type"), **ao})
                if not objs:
                    objs = self.client.search_global_objects(query)
                GLib.idle_add(populate, objs)
            except Exception:
                GLib.idle_add(populate, [])

        def populate(objs: list[dict[str, Any]]) -> None:
            if not objs:
                stack.set_visible_child_name("empty")
                return
            for obj in objs:
                g = extract_guid(obj)
                if not g:
                    continue
                self.abs_map[g] = obj
                name = get_object_display_name(obj, g)
                uname = obj.get("username")
                row = Adw.ActionRow(
                    title=name,
                    subtitle=f"@{uname}" if uname else i18n.tr(f"type_{infer_object_type(g, obj)}"),
                    activatable=True,
                )
                row.add_prefix(Adw.Avatar(size=36, text=name, show_initials=True))
                row.connect(
                    "activated",
                    lambda *_r, guid=g, ao=obj: (
                        dlg.close(),
                        self.chats.setdefault(guid, {"object_guid": guid, "abs_object": ao}),
                        self._rebuild_chat_list(),
                        self._open_chat(guid),
                    ),
                )
                listbox.append(row)
            stack.set_visible_child_name("list")

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Active Chat & Messages
    # ------------------------------------------------------------------

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self.search_query = entry.get_text()
        self.global_search_btn.set_visible(bool(self.search_query.strip()))
        self._rebuild_chat_list()

    def _on_filter_changed(self, group: Adw.ToggleGroup, _pspec: Any) -> None:
        self.filter_category = group.get_active_name() or "all"
        self._rebuild_chat_list()

    def _on_chat_row_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if not isinstance(row, ChatRow):
            return
        if row.object_guid == self.active_chat_guid and self.content_stack.get_visible_child_name() == "chat":
            self.split_view.set_show_content(True)
            return
        self._open_chat(row.object_guid)

    def _open_chat(self, object_guid: str) -> None:
        self.active_chat_guid = object_guid
        self.chat_search_query = ""
        self.inchat_search_entry.set_text("")
        self.inchat_search_btn.set_active(False)
        self._set_reply_target(None)

        self.content_stack.set_visible_child_name("chat")
        self.split_view.set_show_content(True)
        self._update_active_header()

        conv = self.convs.get(object_guid)
        if conv and conv.get("messages"):
            self._render_messages(scroll_to_bottom=True)
            self._fetch_message_updates(object_guid)
        else:
            self._load_initial_messages(object_guid)

        if self.auto_mark_read:
            self._mark_active_chat_read()

    def _chat_permissions(self, chat: dict[str, Any], obj_type: str) -> dict[str, bool]:
        access = set(chat.get("access") or [])
        can_send = True
        if obj_type == "Channel" and "SendMessages" not in access:
            can_send = False
        can_pin = "PinMessages" in access or obj_type == "User"
        return {
            "can_send": can_send,
            "can_pin": can_pin,
            "edit_all": "EditAllMessages" in access,
            "edit_my": "EditMyMessages" in access or obj_type == "User" or "SendMessages" in access,
        }

    def _update_active_header(self) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        chat = self.chats.get(guid) or {}
        abs_obj = chat.get("abs_object") or self.abs_map.get(guid) or {}
        title = get_object_display_name(abs_obj, guid, my_user_guid=self.client.my_user_guid)
        self.active_title_lbl.set_text(title)
        self.active_avatar.set_text(title)

        thumb = abs_obj.get("avatar_thumbnail") or {}
        fid = str(thumb.get("file_id") or "")
        self.active_avatar.set_custom_image(self._texture_cache.get(fid))

        obj_type = infer_object_type(guid, abs_obj)
        subtitle = (
            i18n.tr(f"type_{obj_type}")
            if obj_type in ("User", "Group", "Channel", "Bot", "Service")
            else ""
        )
        count_members = chat.get("count_members") or abs_obj.get("count_members")
        if count_members:
            subtitle = i18n.tr("members_count", n=format_digits(count_members))
        self.active_subtitle_lbl.set_text(subtitle)

        # Pinned banner
        pin_msg = chat.get("last_pinned_message")
        if isinstance(pin_msg, dict):
            self.pinned_lbl.set_text(
                i18n.tr("pinned_prefix", preview=extract_message_preview(pin_msg, self.abs_map))
            )
            self.pinned_bar.set_visible(True)
        else:
            self.pinned_bar.set_visible(False)

        perms = self._chat_permissions(chat, obj_type)
        self.composer_box.set_visible(perms["can_send"])

    def _load_initial_messages(self, object_guid: str) -> None:
        self.msg_loading_box.set_visible(True)
        self.older_msgs_btn.set_visible(False)
        while child := self.msg_list_box.get_first_child():
            self.msg_list_box.remove(child)

        chat = self.chats.get(object_guid) or {}
        last_mid = chat.get("last_message_id") or (chat.get("last_message") or {}).get("message_id")

        def worker() -> None:
            try:
                max_id_arg: int | None = None
                if last_mid:
                    try:
                        max_id_arg = int(str(last_mid)) + 1
                    except ValueError:
                        max_id_arg = None

                res = self.client.get_messages(
                    object_guid,
                    sort="FromMax",
                    max_id=max_id_arg,
                    limit=35,
                )
                msgs = res.get("messages") or []
                if not msgs and last_mid:
                    res = self.client.get_messages_interval(object_guid, str(last_mid))
                    msgs = res.get("messages") or []

                self._fetch_missing_abs_for_messages(msgs)
                GLib.idle_add(self._on_messages_loaded, object_guid, res, False)
            except ShadApiError as exc:
                GLib.idle_add(self._on_messages_error, object_guid, exc)
            except Exception as exc:
                GLib.idle_add(self._on_messages_generic_error, object_guid, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _load_older_messages(self) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        conv = self.convs.get(guid) or {}
        min_id = conv.get("min_id")
        if min_id is None:
            return
        self.older_msgs_btn.set_sensitive(False)

        def worker() -> None:
            try:
                res = self.client.get_messages(
                    guid,
                    sort="FromMax",
                    max_id=int(min_id) - 1,
                    limit=35,
                )
                msgs = res.get("messages") or []
                self._fetch_missing_abs_for_messages(msgs)
                GLib.idle_add(self._on_messages_loaded, guid, res, True)
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)
            finally:
                GLib.idle_add(self.older_msgs_btn.set_sensitive, True)

        threading.Thread(target=worker, daemon=True).start()

    def _reload_active_messages(self) -> None:
        if self.active_chat_guid:
            self._load_initial_messages(self.active_chat_guid)

    def _fetch_message_updates(self, object_guid: str) -> None:
        conv = self.convs.get(object_guid) or {}
        state = conv.get("state")
        if not state:
            return

        def worker() -> None:
            try:
                res = self.client.get_messages_updates(object_guid, state)
                if res.get("status") == "OldState":
                    GLib.idle_add(self._load_initial_messages, object_guid)
                    return
                updates = res.get("updated_messages") or []
                new_msgs = [u["message"] for u in updates if isinstance(u.get("message"), dict)]
                self._fetch_missing_abs_for_messages(new_msgs)
                GLib.idle_add(self._apply_message_updates, object_guid, updates, res.get("new_state"))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _fetch_missing_abs_for_messages(self, msgs: list[dict[str, Any]]) -> None:
        needed: list[str] = []
        for m in msgs:
            for cand in (
                m.get("author_object_guid"),
                (m.get("forwarded_from") or {}).get("object_guid"),
                (m.get("contact_message") or {}).get("user_guid"),
            ):
                if cand and str(cand) not in self.abs_map:
                    needed.append(str(cand))
            ev = m.get("event_data") or {}
            perf = extract_guid(ev.get("performer_object"))
            if perf and perf not in self.abs_map:
                needed.append(perf)
            for p in ev.get("peer_objects") or []:
                pg = extract_guid(p)
                if pg and pg not in self.abs_map:
                    needed.append(pg)
        if needed:
            try:
                objs = self.client.get_abs_objects(needed)
                for obj in objs:
                    g = extract_guid(obj)
                    if g:
                        self.abs_map[g] = obj
            except Exception:
                pass

    def _on_messages_loaded(self, object_guid: str, res: dict[str, Any], older: bool) -> None:
        conv = self.convs.setdefault(
            object_guid,
            {"messages": {}, "min_id": None, "max_id": None, "has_continue": False, "state": None},
        )
        for msg in res.get("messages") or []:
            mid = str(msg.get("message_id") or "")
            if mid:
                conv["messages"][mid] = msg

        if conv["messages"]:
            ids = [int(k) for k in conv["messages"] if k.lstrip("-").isdigit()]
            if ids:
                conv["min_id"] = min(ids)
                conv["max_id"] = max(ids)

        conv["has_continue"] = bool(res.get("has_continue"))
        if res.get("state") is not None:
            conv["state"] = res.get("state")

        if object_guid == self.active_chat_guid:
            self.msg_loading_box.set_visible(False)
            self.older_msgs_btn.set_visible(conv["has_continue"])
            self._render_messages(scroll_to_bottom=not older)

    def _on_messages_error(self, object_guid: str, exc: ShadApiError) -> None:
        if object_guid == self.active_chat_guid:
            self.msg_loading_box.set_visible(False)
        self._handle_api_error(exc)

    def _on_messages_generic_error(self, object_guid: str, detail: str) -> None:
        if object_guid == self.active_chat_guid:
            self.msg_loading_box.set_visible(False)
        self.show_toast(i18n.tr("msgs_load_error", err=detail))

    def _render_messages(self, *, scroll_to_bottom: bool = False) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        conv = self.convs.get(guid)
        if not conv:
            return

        while child := self.msg_list_box.get_first_child():
            self.msg_list_box.remove(child)

        chat = self.chats.get(guid) or {}
        abs_obj = chat.get("abs_object") or self.abs_map.get(guid)
        chat_type = infer_object_type(guid, abs_obj)
        perms = self._chat_permissions(chat, chat_type)
        pinned_mid = str((chat.get("last_pinned_message") or {}).get("message_id") or "")

        msgs_map: dict[str, dict[str, Any]] = conv["messages"]
        sorted_msgs = sorted(
            msgs_map.values(),
            key=lambda m: int(m["message_id"]) if str(m.get("message_id", "")).lstrip("-").isdigit() else 0,
        )

        q = self.chat_search_query.strip().lower()
        prev_day: tuple[int, int, int] | None = None

        for msg in sorted_msgs:
            if q:
                text = (msg.get("text") or "").lower()
                fname = ((msg.get("file_inline") or {}).get("file_name") or "").lower()
                if q not in text and q not in fname:
                    continue

            cur_day = date_key(msg.get("time"))
            if cur_day and cur_day != prev_day:
                prev_day = cur_day
                sep = Gtk.Label(label=format_date_separator(msg.get("time")))
                sep.add_css_class("date-separator")
                sep.set_halign(Gtk.Align.CENTER)
                sep.set_margin_top(8)
                sep.set_margin_bottom(4)
                self.msg_list_box.append(sep)

            is_mine = str(msg.get("author_object_guid") or "") == self.client.my_user_guid
            can_edit = perms["edit_all"] or (perms["edit_my"] and is_mine)
            bubble = MessageBubble(
                msg,
                chat_type=chat_type,
                my_user_guid=self.client.my_user_guid,
                abs_map=self.abs_map,
                messages_by_id=msgs_map,
                on_download_media=self._on_download_media,
                on_reply_clicked=self._set_reply_target,
                on_context_action=self._on_message_context_action,
                available_reactions=self.available_reactions,
                can_reply=perms["can_send"],
                can_edit=can_edit,
                can_pin=perms["can_pin"],
                is_pinned=(bool(pinned_mid) and str(msg.get("message_id") or "") == pinned_mid),
            )
            self.msg_list_box.append(bubble)

        if scroll_to_bottom:
            GLib.idle_add(self._scroll_messages_to_bottom)

    def _scroll_messages_to_bottom(self) -> bool:
        adj = self.msg_scroll.get_vadjustment()
        adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
        return False

    def _is_near_bottom(self) -> bool:
        adj = self.msg_scroll.get_vadjustment()
        return (adj.get_upper() - adj.get_page_size() - adj.get_value()) < 140

    # ------------------------------------------------------------------
    # Message Right-Click Context Actions
    # ------------------------------------------------------------------

    def _on_message_context_action(
        self,
        msg: dict[str, Any],
        action: str,
        payload: Any = None,
    ) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        mid = str(msg.get("message_id") or "")

        if action == "reply":
            self._set_reply_target(msg)
            return

        if action == "copy":
            text = (msg.get("text") or "").strip()
            if text:
                display = Gdk.Display.get_default()
                if display is not None:
                    display.get_clipboard().set(text)
                    self.show_toast(i18n.tr("msg_copied_toast"))
            return

        if action == "copy_link":
            def worker() -> None:
                try:
                    res = self.client.get_message_share_url(guid, mid)
                    url = res.get("share_url") if res.get("has_share_url") else None
                    GLib.idle_add(self._copy_url_result, url)
                except Exception:
                    GLib.idle_add(self.show_toast, i18n.tr("msg_link_unavailable"))

            threading.Thread(target=worker, daemon=True).start()
            return

        if action == "download" and isinstance(payload, tuple):
            btn, picture = payload
            fi = msg.get("file_inline")
            if isinstance(fi, dict):
                self._on_download_media(fi, btn, picture)
            return

        if action == "react" and isinstance(payload, dict):
            rid = str(payload.get("reaction_id") or "")
            act = str(payload.get("action") or "Add")

            def worker() -> None:
                try:
                    res = self.client.action_on_message_reaction(guid, mid, act, rid)
                    GLib.idle_add(self._on_reactions_updated, guid, mid, res.get("reactions"))
                except ShadApiError as exc:
                    GLib.idle_add(self._handle_api_error, exc)

            threading.Thread(target=worker, daemon=True).start()
            return

        if action == "vote_poll":
            poll_id = str((msg.get("poll") or {}).get("poll_id") or "")
            if poll_id and payload is not None:
                def worker() -> None:
                    try:
                        res = self.client.vote_poll(poll_id, int(payload))
                        GLib.idle_add(self._on_poll_voted, guid, mid, res.get("poll_status"))
                    except ShadApiError as exc:
                        GLib.idle_add(self._handle_api_error, exc)

                threading.Thread(target=worker, daemon=True).start()
            return

        if action in ("pin", "unpin"):
            api_act = "Unpin" if action == "unpin" else "Pin"

            def worker() -> None:
                try:
                    res = self.client.set_pin_message(guid, mid, api_act)
                    cu = res.get("chat_update")
                    if isinstance(cu, dict):
                        GLib.idle_add(self._apply_chat_updates, [cu])
                    else:
                        GLib.idle_add(self._refresh_all)
                except ShadApiError as exc:
                    GLib.idle_add(self._handle_api_error, exc)

            threading.Thread(target=worker, daemon=True).start()
            return

        if action == "seen_by":
            def worker() -> None:
                try:
                    res = self.client.get_group_message_read_participants(guid, mid)
                    GLib.idle_add(self._show_seen_by_dialog, res)
                except ShadApiError as exc:
                    GLib.idle_add(self._handle_api_error, exc)

            threading.Thread(target=worker, daemon=True).start()
            return

        if action == "edit":
            self._open_edit_message_dialog(guid, msg)
            return

        if action == "forward":
            self._open_forward_dialog(guid, mid)
            return

        if action == "delete":
            self._confirm_delete_message(guid, msg)
            return

    def _copy_url_result(self, url: str | None) -> None:
        if not url:
            self.show_toast(i18n.tr("msg_link_unavailable"))
            return
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(url)
            self.show_toast(i18n.tr("msg_copied_toast"))

    def _on_reactions_updated(self, guid: str, mid: str, reactions: Any) -> None:
        conv = self.convs.get(guid)
        if not conv or mid not in conv["messages"]:
            return
        conv["messages"][mid]["reactions"] = reactions or []
        if guid == self.active_chat_guid:
            self._render_messages(scroll_to_bottom=False)

    def _on_poll_voted(self, guid: str, mid: str, poll_status: Any) -> None:
        conv = self.convs.get(guid)
        if not conv or mid not in conv["messages"]:
            return
        poll = conv["messages"][mid].get("poll")
        if isinstance(poll, dict) and isinstance(poll_status, dict):
            poll["poll_status"] = poll_status
        if guid == self.active_chat_guid:
            self._render_messages(scroll_to_bottom=False)
        self.show_toast(i18n.tr("poll_voted_toast"))

    def _show_seen_by_dialog(self, res: dict[str, Any]) -> None:
        participants = res.get("read_participants") or res.get("participants") or []
        names: list[str] = []
        for p in participants:
            if isinstance(p, dict):
                g = extract_guid(p)
                names.append(get_object_display_name(self.abs_map.get(g) or p, g))
        body = "\n".join(names) if names else i18n.tr("msg_seen_by_empty")
        dlg = Adw.AlertDialog(heading=i18n.tr("msg_seen_by"), body=body)
        dlg.add_response("ok", i18n.tr("close_btn"))
        dlg.present(self)

    def _open_edit_message_dialog(self, guid: str, msg: dict[str, Any]) -> None:
        mid = str(msg.get("message_id") or "")
        entry = Gtk.Entry()
        entry.set_text(msg.get("text") or "")

        dlg = Adw.AlertDialog(heading=i18n.tr("msg_edit_title"))
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", i18n.tr("cancel_btn"))
        dlg.add_response("save", i18n.tr("save_btn"))
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("save")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "save":
                return
            new_text = entry.get_text().strip()
            if not new_text:
                return

            def worker() -> None:
                try:
                    res = self.client.edit_message(guid, mid, new_text)
                    mu = res.get("message_update") or {
                        "action": "Edit",
                        "message_id": mid,
                        "message": {**msg, "text": new_text, "is_edited": True},
                    }
                    GLib.idle_add(self._apply_message_updates, guid, [mu], None)
                except ShadApiError as exc:
                    GLib.idle_add(self._handle_api_error, exc)

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self)

    def _open_forward_dialog(self, from_guid: str, mid: str) -> None:
        dlg = Adw.Dialog(title=i18n.tr("forward_title"), content_width=400, content_height=460)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        hint = Gtk.Label(label=i18n.tr("forward_choose_chat"), xalign=0.0)
        hint.add_css_class("dim-label")
        box.append(hint)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")

        sorted_chats = sorted(self.chats.values(), key=chat_sort_key, reverse=True)
        for chat in sorted_chats:
            to_guid = str(chat.get("object_guid") or "")
            if not to_guid:
                continue
            ao = chat.get("abs_object") or self.abs_map.get(to_guid)
            obj_type = infer_object_type(to_guid, ao)
            if obj_type == "Channel" and "SendMessages" not in (chat.get("access") or []):
                continue
            title = get_object_display_name(ao, to_guid, my_user_guid=self.client.my_user_guid)
            row = Adw.ActionRow(title=title, activatable=True)
            row.add_prefix(Adw.Avatar(size=32, text=title, show_initials=True))
            row.connect(
                "activated",
                lambda *_r, dest=to_guid: (
                    dlg.close(),
                    self._do_forward(from_guid, dest, mid),
                ),
            )
            listbox.append(row)

        scroll.set_child(listbox)
        box.append(scroll)
        toolbar.set_content(box)
        dlg.set_child(toolbar)
        dlg.present(self)

    def _do_forward(self, from_guid: str, to_guid: str, mid: str) -> None:
        def worker() -> None:
            try:
                res = self.client.forward_messages(from_guid, to_guid, [mid])
                updates = res.get("message_updates") or []
                if updates:
                    GLib.idle_add(self._apply_message_updates, to_guid, updates, None)
                cu = res.get("chat_update")
                if isinstance(cu, dict):
                    GLib.idle_add(self._apply_chat_updates, [cu])
                GLib.idle_add(self.show_toast, i18n.tr("forwarded_toast"))
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)

        threading.Thread(target=worker, daemon=True).start()

    def _confirm_delete_message(self, guid: str, msg: dict[str, Any]) -> None:
        mid = str(msg.get("message_id") or "")
        chat = self.chats.get(guid) or {}
        access = set(chat.get("access") or [])
        is_mine = str(msg.get("author_object_guid") or "") == self.client.my_user_guid
        obj_type = infer_object_type(guid, chat.get("abs_object") or self.abs_map.get(guid))
        can_global = (
            is_mine
            or "DeleteGlobalAllMessages" in access
            or (is_mine and "DeleteGlobalMyMessages" in access)
            or obj_type == "User"
        )

        dlg = Adw.AlertDialog(
            heading=i18n.tr("msg_delete"),
            body=i18n.tr("msg_delete_body"),
        )
        dlg.add_response("cancel", i18n.tr("cancel_btn"))
        dlg.add_response("local", i18n.tr("msg_delete_local"))
        if can_global:
            dlg.add_response("global", i18n.tr("msg_delete_global"))
            dlg.set_response_appearance("global", Adw.ResponseAppearance.DESTRUCTIVE)
        else:
            dlg.set_response_appearance("local", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp not in ("local", "global"):
                return
            del_type = "Global" if resp == "global" else "Local"

            def worker() -> None:
                try:
                    self.client.delete_messages(guid, [mid], delete_type=del_type)
                    GLib.idle_add(
                        self._apply_message_updates,
                        guid,
                        [{"action": "Delete", "message_id": mid}],
                        None,
                    )
                except ShadApiError as exc:
                    GLib.idle_add(self._handle_api_error, exc)

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self)

    # ------------------------------------------------------------------
    # Sending, File Upload, Typing, Seen & Media Download
    # ------------------------------------------------------------------

    def _on_composer_typing(self, entry: Gtk.Entry) -> None:
        guid = self.active_chat_guid
        if not guid or not entry.get_text().strip():
            return
        now = time.monotonic()
        if now - self._last_typing_sent < 4.5:
            return
        self._last_typing_sent = now
        threading.Thread(
            target=lambda: self._safe_send_activity(guid),
            daemon=True,
        ).start()

    def _safe_send_activity(self, guid: str) -> None:
        try:
            self.client.send_chat_activity(guid, "Typing")
        except Exception:
            pass

    def _on_attach_file(self) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        fd = Gtk.FileDialog()
        fd.open(self, None, lambda d, res: self._on_file_picked(d, res, guid))

    def _on_file_picked(self, dialog: Gtk.FileDialog, res: Gio.AsyncResult, guid: str) -> None:
        try:
            gfile = dialog.open_finish(res)
        except Exception:
            return
        if gfile is None:
            return
        path = gfile.get_path()
        if not path:
            return

        caption = self.msg_entry.get_text().strip()
        reply_mid = self.reply_to_msg.get("message_id") if self.reply_to_msg else None
        self.show_toast(i18n.tr("uploading_toast"))

        def worker() -> None:
            try:
                out = self.client.send_file_message(
                    guid,
                    path,
                    caption=caption,
                    reply_to_message_id=reply_mid,
                )
                GLib.idle_add(self._on_message_sent, guid, out)
                GLib.idle_add(self.show_toast, i18n.tr("upload_done_toast"))
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)
            except Exception as exc:
                GLib.idle_add(self.show_toast, i18n.tr("upload_err_toast", err=exc))

        threading.Thread(target=worker, daemon=True).start()

    def _set_reply_target(self, msg: dict[str, Any] | None) -> None:
        self.reply_to_msg = msg
        if msg:
            prev = extract_message_preview(msg, self.abs_map)
            self.reply_preview_lbl.set_text(i18n.tr("reply_to_prefix", preview=prev))
            self.reply_preview_bar.set_visible(True)
            self.msg_entry.grab_focus()
        else:
            self.reply_preview_bar.set_visible(False)

    def _on_send_message(self) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        text = self.msg_entry.get_text().strip()
        if not text:
            return

        reply_mid = self.reply_to_msg.get("message_id") if self.reply_to_msg else None
        self.msg_entry.set_sensitive(False)
        self.send_msg_btn.set_sensitive(False)

        def worker() -> None:
            try:
                res = self.client.send_text_message(guid, text, reply_to_message_id=reply_mid)
                GLib.idle_add(self._on_message_sent, guid, res)
            except ShadApiError as exc:
                GLib.idle_add(self._handle_api_error, exc)
            except Exception as exc:
                GLib.idle_add(self.show_toast, i18n.tr("send_msg_error", err=exc))
            finally:
                GLib.idle_add(self._reset_composer_controls)

        threading.Thread(target=worker, daemon=True).start()

    def _reset_composer_controls(self) -> None:
        self.msg_entry.set_sensitive(True)
        self.send_msg_btn.set_sensitive(True)

    def _on_message_sent(self, guid: str, res: dict[str, Any]) -> None:
        self.msg_entry.set_text("")
        self._set_reply_target(None)
        mu = res.get("message_update")
        if isinstance(mu, dict):
            self._apply_message_updates(guid, [mu], None)
        cu = res.get("chat_update")
        if isinstance(cu, dict):
            self._apply_chat_updates([cu])

    def _mark_active_chat_read(self) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        chat = self.chats.get(guid)
        if not chat:
            return
        last_mid = chat.get("last_message_id") or (chat.get("last_message") or {}).get("message_id")
        if not last_mid:
            return

        def worker() -> None:
            try:
                self.client.seen_chats({guid: str(last_mid)})
                GLib.idle_add(self._on_chat_marked_read, guid, str(last_mid))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_chat_marked_read(self, guid: str, mid: str) -> None:
        chat = self.chats.get(guid)
        if chat:
            chat["count_unseen"] = 0
            chat["last_seen_my_mid"] = mid
            row = self._rows_by_guid.get(guid)
            if row:
                row.update_data(chat, self.abs_map, my_user_guid=self.client.my_user_guid)

    def _on_download_media(
        self,
        fi: dict[str, Any],
        btn: Gtk.Button,
        picture: Gtk.Picture | None,
    ) -> None:
        file_id = str(fi.get("file_id") or "")
        ext = str(fi.get("mime") or "")
        cached = self.media_cache.get(file_id, ext)
        if cached:
            self._present_downloaded_media(fi, cached, btn, picture)
            return

        btn.set_sensitive(False)
        btn.set_label(i18n.tr("downloading"))

        def worker() -> None:
            try:
                data = self.client.download_file(fi)
                self.media_cache.put(file_id, data, ext)
                GLib.idle_add(self._present_downloaded_media, fi, data, btn, picture)
            except Exception as exc:
                GLib.idle_add(self._on_media_download_failed, btn, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _present_downloaded_media(
        self,
        fi: dict[str, Any],
        data: bytes,
        btn: Gtk.Button,
        picture: Gtk.Picture | None,
    ) -> None:
        btn.set_sensitive(True)
        ftype = str(fi.get("type") or "File")
        file_id = str(fi.get("file_id") or "")
        ext = str(fi.get("mime") or "")
        path = self.media_cache.path_for(file_id, ext)

        if picture is not None and ftype in ("Image", "Gif"):
            tex = self._bytes_to_texture(data)
            if tex:
                picture.set_paintable(tex)
                picture.set_visible(True)
                btn.set_label(i18n.tr("open_file"))
                return

        btn.set_label(i18n.tr("open_file"))
        try:
            if sys.platform == "win32" and hasattr(os, "startfile"):
                os.startfile(str(path))
            else:
                Gio.AppInfo.launch_default_for_uri(Path(path).as_uri(), None)
        except Exception:
            self.show_toast(i18n.tr("file_saved_toast", path=path))

    def _on_media_download_failed(self, btn: Gtk.Button, err: str) -> None:
        btn.set_sensitive(True)
        btn.set_label(i18n.tr("retry"))
        self.show_toast(i18n.tr("file_dl_error", err=err))

    # ------------------------------------------------------------------
    # Search & Info Dialogs (with Shared Media/Files Browser)
    # ------------------------------------------------------------------

    def _on_inchat_search_toggled(self, btn: Gtk.ToggleButton) -> None:
        active = btn.get_active()
        self.inchat_search_bar.set_search_mode(active)
        if active:
            self.inchat_search_entry.grab_focus()
        else:
            self.inchat_search_entry.set_text("")

    def _on_inchat_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self.chat_search_query = entry.get_text()
        self._render_messages(scroll_to_bottom=False)

    def _show_profile_dialog(self) -> None:
        u = self.client.user or {}
        name = get_object_display_name(u, self.client.my_user_guid)
        username = u.get("username") or "—"
        phone = u.get("phone") or self.client.phone_number or "—"
        body = i18n.tr(
            "profile_body",
            name=name,
            username=username,
            phone=phone,
            guid=self.client.my_user_guid or "—",
        )
        dlg = Adw.AlertDialog(heading=i18n.tr("profile_heading"), body=body)
        dlg.add_response("ok", i18n.tr("close_btn"))
        dlg.present(self)

    def _show_chat_info_dialog(self) -> None:
        guid = self.active_chat_guid
        if not guid:
            return
        chat = self.chats.get(guid) or {}
        abs_obj = chat.get("abs_object") or self.abs_map.get(guid) or {}
        title = get_object_display_name(abs_obj, guid, my_user_guid=self.client.my_user_guid)
        obj_type = infer_object_type(guid, abs_obj)
        type_label = (
            i18n.tr(f"type_{obj_type}")
            if obj_type in ("User", "Group", "Channel", "Bot", "Service")
            else obj_type
        )
        unseen = int(chat.get("count_unseen") or 0)

        dlg = Adw.Dialog(title=i18n.tr("chat_info_heading"), content_width=460, content_height=500)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(14)
        root.set_margin_end(14)

        tabs = Adw.ToggleGroup()
        tabs.set_homogeneous(True)
        for name, lbl in (
            ("info", i18n.tr("tab_info")),
            ("Media", i18n.tr("tab_media")),
            ("File", i18n.tr("tab_files")),
            ("Voice", i18n.tr("tab_voice")),
            ("Music", i18n.tr("tab_music")),
        ):
            tabs.add(Adw.Toggle(name=name, label=lbl))
        tabs.set_active_name("info")
        root.append(tabs)

        stack = Gtk.Stack()
        stack.set_vexpand(True)

        info_lbl = Gtk.Label(
            label=i18n.tr(
                "chat_info_body",
                title=title,
                obj_type=type_label,
                guid=guid,
                unseen=format_digits(unseen),
                pinned=i18n.tr("yes") if chat.get("is_pinned") else i18n.tr("no"),
                muted=i18n.tr("yes") if chat.get("is_mute") else i18n.tr("no"),
            ),
            xalign=0.0,
            yalign=0.0,
        )
        info_lbl.set_wrap(True)
        info_lbl.set_selectable(True)
        stack.add_named(info_lbl, "info")

        media_scroll = Gtk.ScrolledWindow(vexpand=True)
        media_list = Gtk.ListBox()
        media_list.add_css_class("boxed-list")
        media_scroll.set_child(media_list)
        stack.add_named(media_scroll, "shared")

        spin = Adw.Spinner()
        spin.set_halign(Gtk.Align.CENTER)
        spin.set_valign(Gtk.Align.CENTER)
        stack.add_named(spin, "loading")

        root.append(stack)
        toolbar.set_content(root)
        dlg.set_child(toolbar)

        def on_tab_changed(grp: Adw.ToggleGroup, _p: Any) -> None:
            active = grp.get_active_name() or "info"
            if active == "info":
                stack.set_visible_child_name("info")
                return
            stack.set_visible_child_name("loading")
            while child := media_list.get_first_child():
                media_list.remove(child)

            def worker() -> None:
                try:
                    lm = chat.get("last_message_id")
                    res = self.client.get_messages(
                        guid,
                        sort="FromMax",
                        max_id=(int(str(lm)) + 1) if lm else None,
                        filter_type=active,
                        limit=30,
                    )
                    msgs = res.get("messages") or []
                except Exception:
                    msgs = []
                GLib.idle_add(populate_shared, msgs)

            threading.Thread(target=worker, daemon=True).start()

        def populate_shared(msgs: list[dict[str, Any]]) -> None:
            if not msgs:
                row = Adw.ActionRow(title=i18n.tr("no_shared_items"))
                media_list.append(row)
            else:
                for m in msgs:
                    fi = m.get("file_inline")
                    if not isinstance(fi, dict):
                        continue
                    fname = (fi.get("file_name") or "").strip() or i18n.tr("file_type_File")
                    fsize = format_file_size(fi.get("size"))
                    row = Adw.ActionRow(title=fname, subtitle=fsize)
                    dl = Gtk.Button(label=i18n.tr("download"))
                    dl.add_css_class("flat")
                    dl.set_valign(Gtk.Align.CENTER)
                    dl.connect("clicked", lambda b, item=fi: self._on_download_media(item, b, None))
                    row.add_suffix(dl)
                    media_list.append(row)
            stack.set_visible_child_name("shared")

        tabs.connect("notify::active-name", on_tab_changed)
        dlg.present(self)

    # ------------------------------------------------------------------
    # WebSocket Real-Time Event Handlers
    # ------------------------------------------------------------------

    def _on_ws_status(self, connected: bool, detail: str) -> None:
        self.ws_status_lbl.set_text(detail)
        if connected:
            self.ws_status_lbl.remove_css_class("ws-dot-offline")
            self.ws_status_lbl.add_css_class("ws-dot-online")
        else:
            self.ws_status_lbl.remove_css_class("ws-dot-online")
            self.ws_status_lbl.add_css_class("ws-dot-offline")

    def _on_ws_push(self, payload: dict[str, Any]) -> None:
        chat_updates = payload.get("chat_updates")
        if isinstance(chat_updates, list) and chat_updates:
            self._apply_chat_updates(chat_updates)

        msg_updates = payload.get("message_updates")
        if isinstance(msg_updates, list) and msg_updates:
            grouped: dict[str, list[dict[str, Any]]] = {}
            for u in msg_updates:
                g = str(u.get("object_guid") or "")
                if g:
                    grouped.setdefault(g, []).append(u)
            for g, items in grouped.items():
                self._apply_message_updates(g, items, None)

        activities = payload.get("show_activities")
        if isinstance(activities, list) and activities:
            self._handle_activities(activities)

    def _apply_chat_updates(self, updates: list[dict[str, Any]]) -> None:
        changed = False
        missing_guids: list[str] = []
        for u in updates:
            action = u.get("action")
            guid = str(u.get("object_guid") or "")
            if not guid:
                continue
            if action == "Delete":
                if guid in self.chats:
                    del self.chats[guid]
                    if self.active_chat_guid == guid:
                        self.active_chat_guid = None
                        self.content_stack.set_visible_child_name("empty")
                    changed = True
            elif action == "New" and isinstance(u.get("chat"), dict):
                self.chats[guid] = u["chat"]
                if isinstance(u["chat"].get("abs_object"), dict):
                    self.abs_map[guid] = u["chat"]["abs_object"]
                changed = True
            elif action == "Edit":
                if isinstance(u.get("chat"), dict):
                    existing = self.chats.get(guid, {})
                    existing.update(u["chat"])
                    self.chats[guid] = existing
                    changed = True
                elif guid in self.chats:
                    for key in (
                        "last_message",
                        "last_message_id",
                        "count_unseen",
                        "last_seen_my_mid",
                        "time",
                        "is_pinned",
                        "is_mute",
                        "last_pinned_message",
                    ):
                        if key in u:
                            self.chats[guid][key] = u[key]
                    changed = True
                else:
                    missing_guids.append(guid)

        if missing_guids:
            def worker() -> None:
                try:
                    res = self.client.get_chats_by_id(missing_guids)
                    for c in res.get("chats") or []:
                        g = str(c.get("object_guid") or "")
                        if g:
                            self.chats[g] = c
                            if isinstance(c.get("abs_object"), dict):
                                self.abs_map[g] = c["abs_object"]
                    GLib.idle_add(self._rebuild_chat_list)
                except Exception:
                    pass

            threading.Thread(target=worker, daemon=True).start()

        if changed:
            self._rebuild_chat_list()
            if self.active_chat_guid:
                self._update_active_header()

    def _apply_message_updates(
        self,
        object_guid: str,
        updates: list[dict[str, Any]],
        new_state: Any,
    ) -> None:
        conv = self.convs.get(object_guid)
        if not conv:
            chat = self.chats.get(object_guid)
            if chat is not None:
                sidebar_touched = False
                for u in updates:
                    m = u.get("message")
                    if u.get("action") == "New" and isinstance(m, dict):
                        chat["last_message"] = m
                        chat["last_message_id"] = str(m.get("message_id") or "")
                        chat["time"] = m.get("time") or chat.get("time")
                        if str(m.get("author_object_guid") or "") != self.client.my_user_guid:
                            chat["count_unseen"] = int(chat.get("count_unseen") or 0) + 1
                        sidebar_touched = True
                if sidebar_touched:
                    self._rebuild_chat_list()
            return
        if new_state is not None:
            conv["state"] = new_state

        was_near_bottom = object_guid == self.active_chat_guid and self._is_near_bottom()
        msgs_map = conv["messages"]
        touched = False

        for u in updates:
            action = u.get("action")
            if action == "Delete":
                mid = str(u.get("message_id") or "")
                if mid in msgs_map:
                    del msgs_map[mid]
                    touched = True
            elif action in ("New", "Edit") or ("message" in u and isinstance(u["message"], dict)):
                m = u.get("message")
                if isinstance(m, dict):
                    mid = str(m.get("message_id") or u.get("message_id") or "")
                    if mid:
                        m["message_id"] = mid
                        msgs_map[mid] = m
                        touched = True

        if touched and object_guid == self.active_chat_guid:
            self._render_messages(scroll_to_bottom=was_near_bottom)
            if self.auto_mark_read:
                self._mark_active_chat_read()

    def _handle_activities(self, activities: list[dict[str, Any]]) -> None:
        if not self.active_chat_guid:
            return
        for act in activities:
            if str(act.get("object_guid") or "") != self.active_chat_guid:
                continue
            atype = str(act.get("type") or "")
            label = {
                "Typing": i18n.tr("activity_typing"),
                "Recording": i18n.tr("activity_recording"),
                "Uploading": i18n.tr("activity_uploading"),
            }.get(atype)
            if not label:
                continue
            self.active_subtitle_lbl.set_text(label)
            old_timer = self._activity_timers.pop(self.active_chat_guid, None)
            if old_timer is not None:
                GLib.source_remove(old_timer)
            guid = self.active_chat_guid
            self._activity_timers[guid] = GLib.timeout_add_seconds(
                5, lambda g=guid: self._clear_activity(g)
            )

    def _clear_activity(self, guid: str) -> bool:
        self._activity_timers.pop(guid, None)
        if guid == self.active_chat_guid:
            self._update_active_header()
        return False

    def _handle_api_error(self, exc: ShadApiError) -> None:
        if exc.is_invalid_session:
            self.show_toast(i18n.tr("session_expired_toast"))
            self._finish_logout()
        elif exc.is_access_denied:
            self.show_toast(i18n.tr("access_denied_toast"))
            self.composer_box.set_visible(False)
        else:
            self.show_toast(i18n.tr("server_error_toast", err=exc))
