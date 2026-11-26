"""GTK4 + Libadwaita UI tests (CSS, LoginView, ChatRow, MessageBubble, MainWindow)."""

from __future__ import annotations

import os
from pathlib import Path
import re
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("GSK_RENDERER", "cairo")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

from shadgui import i18n
from shadgui.app import ShadApplication
from shadgui.client import ShadApiError, ShadClient
from shadgui.storage import MediaCache, SessionStore, SettingsStore
from shadgui.ui.chat_row import ChatRow
from shadgui.ui.login_view import LoginView
from shadgui.ui.main_window import MainWindow, load_shad_logo_paintable
from shadgui.ui.message_row import MessageBubble, linkify_markup


def _ensure_display() -> None:
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        pytest.skip("No GTK display backend available")
    Adw.init()


def test_linkify_markup_escapes_and_links() -> None:
    out = linkify_markup("سلام <test> https://my.shad.ir/foo?a=1&b=2 پایان")
    assert "&lt;test&gt;" in out
    assert '<a href="https://my.shad.ir/foo?a=1&amp;b=2">' in out


def test_css_loads_without_errors() -> None:
    _ensure_display()
    css_path = Path(__file__).resolve().parent.parent / "shadgui" / "ui" / "style.css"
    provider = Gtk.CssProvider()
    errors: list[str] = []
    provider.connect("parsing-error", lambda _p, _sec, err: errors.append(str(err)))
    provider.load_from_path(str(css_path))
    assert errors == []


def test_login_view_stages() -> None:
    _ensure_display()
    client = ShadClient()
    view = LoginView(client, lambda *_: None)
    assert view.stack.get_visible_child_name() == "phone"

    view._phone_full = "989123456789"
    view._handle_send_code_result(
        {"status": "SendPassKey", "hint_pass_key": "my-hint"}
    )
    assert view.stack.get_visible_child_name() == "password"

    view._handle_send_code_result(
        {
            "status": "OK",
            "phone_code_hash": "h1",
            "code_digits_count": 5,
            "send_type": "SMS",
        }
    )
    assert view.stack.get_visible_child_name() == "otp"
    view._stop_timer()


def test_ui_widgets_and_main_window_smoke(tmp_path: Path) -> None:
    _ensure_display()
    app = Adw.Application(application_id="ir.shad.MessengerViewer.Test")
    app.register(None)

    client = ShadClient(
        auth="abcdef0123456789abcdef0123456789",
        private_key_pem="dummy",
        user={"user_guid": "u0ME", "first_name": "کاربر"},
    )
    chats_payload = {
        "chats": [
            {
                "object_guid": "g0CLASS",
                "count_unseen": 3,
                "is_pinned": True,
                "last_message_id": "102",
                "time": 1795636487,
                "abs_object": {"object_guid": "g0CLASS", "type": "Group", "title": "دوازدهم ریاضی"},
                "last_message": {
                    "message_id": "102",
                    "author_object_guid": "u0TEACHER",
                    "text": "تکلیف فردا ارسال شد",
                    "time": 1795636487,
                },
            },
            {
                "object_guid": "c0NEWS",
                "count_unseen": 1,
                "is_pinned": False,
                "access": [],
                "last_message_id": "50",
                "time": 1795635000,
                "abs_object": {"object_guid": "c0NEWS", "type": "Channel", "title": "اطلاع‌رسانی مدرسه"},
                "last_message": {
                    "message_id": "50",
                    "text": "برنامه امتحانات",
                    "time": 1795635000,
                },
            },
        ],
        "has_continue": False,
        "state": "state1",
    }
    client.get_chats = MagicMock(return_value=chats_payload)  # type: ignore[method-assign]

    store = SessionStore(tmp_path / "session.json")
    cache = MediaCache(tmp_path / "cache")

    win = MainWindow(app, client=client, session_store=store, media_cache=cache)
    win.socket_client.stop()

    win._on_chats_loaded(chats_payload, append=False)
    assert len(win._rows_by_guid) == 2
    assert win.sidebar_stack.get_visible_child_name() == "list"

    win.active_chat_guid = "g0CLASS"
    win.abs_map["u0TEACHER"] = {"object_guid": "u0TEACHER", "first_name": "استاد", "last_name": "احمدی"}
    win._update_active_header()
    win._on_messages_loaded(
        "g0CLASS",
        {
            "messages": [
                {
                    "message_id": "101",
                    "author_object_guid": "u0TEACHER",
                    "text": "سلام به همه https://my.shad.ir",
                    "time": 1795636400,
                    "file_inline": {
                        "file_id": "555",
                        "dc_id": 1,
                        "access_hash_rec": "hr",
                        "type": "File",
                        "file_name": "Darse6.pdf",
                        "size": 204800,
                    },
                },
                {
                    "message_id": "102",
                    "author_object_guid": "u0ME",
                    "reply_to_message_id": "101",
                    "text": "ممنون استاد",
                    "time": 1795636487,
                },
                {
                    "message_id": "103",
                    "event_data": {"type": "PinnedMessageUpdated"},
                    "time": 1795636490,
                },
                {
                    "message_id": "104",
                    "author_object_guid": "u0TEACHER",
                    "poll": {"question": "ساعت امتحان؟", "options": ["۸", "۱۰"]},
                    "time": 1795636495,
                },
            ],
            "has_continue": False,
            "state": "mstate1",
        },
        older=False,
    )
    assert win.msg_list_box.get_first_child() is not None

    row = ChatRow("g0CLASS")
    row.update_data(win.chats["g0CLASS"], win.abs_map, my_user_guid="u0ME")
    assert row.unread_label.get_visible()

    bubble = MessageBubble(
        win.convs["g0CLASS"]["messages"]["102"],
        chat_type="Group",
        my_user_guid="u0ME",
        abs_map=win.abs_map,
        messages_by_id=win.convs["g0CLASS"]["messages"],
        on_download_media=lambda *_: None,
    )
    assert isinstance(bubble, Gtk.Box)

    win.filter_group.set_active_name("channel")
    assert len(win._rows_by_guid) == 1
    assert "c0NEWS" in win._rows_by_guid

    # Verify ERROR_GENERIC + INVALID_AUTH (access denied on deleted group) does NOT log out
    win.root_stack.set_visible_child_name("messenger")
    win._handle_api_error(ShadApiError("ERROR_GENERIC", status_det="INVALID_AUTH"))
    assert win.root_stack.get_visible_child_name() == "messenger"

    # Verify ERROR_ACTION + INVALID_AUTH logs out cleanly
    win._handle_api_error(ShadApiError("ERROR_ACTION", status_det="INVALID_AUTH"))
    assert win.root_stack.get_visible_child_name() == "login"

    win._on_close_request()
    win.destroy()


def test_live_language_and_direction_switching(tmp_path: Path, monkeypatch) -> None:
    _ensure_display()
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")

    settings_store = SettingsStore(tmp_path / "settings.json")
    app = ShadApplication(settings_store=settings_store)
    app.session_store = SessionStore(tmp_path / "session.json")
    app.media_cache = MediaCache(tmp_path / "cache")
    app.register(None)
    app._apply_saved_preferences()

    assert i18n.get_language() == "en"
    assert Gtk.Widget.get_default_direction() == Gtk.TextDirection.LTR

    app.do_activate()
    assert app._window is not None
    assert app._window.get_title() == "Shad Messenger"

    # Switch to Persian -> RTL + localized title
    app.switch_language("fa")
    assert i18n.get_language() == "fa"
    assert Gtk.Widget.get_default_direction() == Gtk.TextDirection.RTL
    assert app._window.get_title() == "پیام‌رسان شاد"

    # Switch back to English -> LTR
    app.switch_language("en")
    assert i18n.get_language() == "en"
    assert Gtk.Widget.get_default_direction() == Gtk.TextDirection.LTR
    assert app._window.get_title() == "Shad Messenger"

    app._window.stop_background_tasks()
    app._window.destroy()


def test_all_referenced_symbolic_icons_and_logo_exist() -> None:
    _ensure_display()
    display = Gdk.Display.get_default()
    assert display is not None
    theme = Gtk.IconTheme.get_for_display(display)

    ui_root = Path(__file__).resolve().parent.parent / "shadgui"
    missing: list[str] = []
    seen: set[str] = set()
    for py_file in ui_root.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        for icon_name in re.findall(r'["\']([a-z0-9-]+-symbolic)["\']', text):
            if icon_name not in seen:
                seen.add(icon_name)
                if not theme.has_icon(icon_name):
                    missing.append(icon_name)
    assert seen, "Expected at least one symbolic icon reference in shadgui/"
    assert missing == [], f"Missing GTK symbolic icons: {missing}"

    logo = load_shad_logo_paintable()
    assert isinstance(logo, Gdk.Paintable)


def test_context_menus_folders_and_reactions_smoke(tmp_path: Path) -> None:
    _ensure_display()
    app = Adw.Application(application_id="ir.shad.MessengerViewer.FeatureTest")
    app.register(None)

    client = ShadClient(
        auth="abcdef0123456789abcdef0123456789",
        private_key_pem="dummy",
        user={"user_guid": "u0ME", "first_name": "کاربر"},
    )
    chats_payload = {
        "chats": [
            {
                "object_guid": "g0CLASS",
                "count_unseen": 2,
                "is_pinned": False,
                "access": ["SendMessages"],
                "last_message_id": "10",
                "time": 1795636487,
                "abs_object": {"object_guid": "g0CLASS", "type": "Group", "title": "گروه کلاس"},
            },
            {
                "object_guid": "c0NEWS",
                "count_unseen": 0,
                "is_pinned": False,
                "access": [],
                "last_message_id": "20",
                "time": 1795635000,
                "abs_object": {"object_guid": "c0NEWS", "type": "Channel", "title": "کانال اخبار"},
            },
        ],
        "has_continue": False,
        "state": "s1",
    }
    client.get_chats = MagicMock(return_value=chats_payload)  # type: ignore[method-assign]

    win = MainWindow(
        app,
        client=client,
        session_store=SessionStore(tmp_path / "session.json"),
        media_cache=MediaCache(tmp_path / "cache"),
    )
    win.socket_client.stop()
    win._on_chats_loaded(
        chats_payload,
        append=False,
        folders=[
            {
                "folder_id": "fld1",
                "name": "کانال‌ها",
                "include_chat_types": ["Channels"],
                "exclude_chat_types": [],
            }
        ],
        reactions=[{"reaction_id": "1", "title": "❤️"}, {"reaction_id": "2", "title": "👍"}],
    )
    assert len(win.available_reactions) == 2

    win.filter_group.set_active_name("folder:fld1")
    assert set(win._rows_by_guid.keys()) == {"c0NEWS"}

    # ChatRow and MessageBubble context callbacks + interactive poll
    chat_actions: list[str] = []
    row = ChatRow("g0CLASS", on_context_action=lambda _c, act: chat_actions.append(act))
    row.update_data(win.chats["g0CLASS"], win.abs_map, my_user_guid="u0ME")
    assert any(isinstance(ctrl, Gtk.GestureClick) for ctrl in row.observe_controllers())
    row_popover = row.build_context_popover(8.0, 8.0)
    assert isinstance(row_popover, Gtk.Popover)
    row_popover.unparent()

    msg_actions: list[tuple[str, object]] = []
    poll_msg = {
        "message_id": "55",
        "author_object_guid": "u0ME",
        "text": "نظر سنجی",
        "time": 1795636495,
        "reactions": [{"reaction_id": "1", "count": 2, "is_chosen": True}],
        "poll": {
            "poll_id": "p99",
            "question": "کدام روز؟",
            "options": ["شنبه", "یکشنبه"],
            "poll_status": {
                "state": "Open",
                "total_vote": 3,
                "count_vote_list": [2, 1],
                "selection_index": 0,
            },
        },
    }
    bubble = MessageBubble(
        poll_msg,
        chat_type="Group",
        my_user_guid="u0ME",
        abs_map=win.abs_map,
        messages_by_id={"55": poll_msg},
        on_download_media=lambda *_: None,
        on_context_action=lambda _m, act, payload: msg_actions.append((act, payload)),
        available_reactions=win.available_reactions,
        can_edit=True,
        can_pin=True,
    )
    assert any(isinstance(ctrl, Gtk.GestureClick) for ctrl in bubble._bubble_widget.observe_controllers())
    msg_popover = bubble.build_context_popover(bubble._bubble_widget, 8.0, 8.0)
    assert isinstance(msg_popover, Gtk.Popover)
    msg_popover.unparent()

    win.convs["g0CLASS"] = {"messages": {"55": poll_msg}, "pinned_message_ids": set()}
    win._on_reactions_updated("g0CLASS", "55", [{"reaction_id": "2", "count": 1, "is_chosen": False}])
    assert win.convs["g0CLASS"]["messages"]["55"]["reactions"][0]["reaction_id"] == "2"

    win._on_poll_voted(
        "g0CLASS",
        "55",
        {"state": "Open", "total_vote": 4, "count_vote_list": [3, 1], "selection_index": 0},
    )
    assert win.convs["g0CLASS"]["messages"]["55"]["poll"]["poll_status"]["total_vote"] == 4

    win._on_close_request()
    win.destroy()
