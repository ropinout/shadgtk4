"""Message bubble widget with right-click context menu, reactions, polls, and rich cards."""

from __future__ import annotations

import base64
import html
import re
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .. import i18n
from ..jalali import format_digits, format_message_time
from ..models import (
    extract_message_preview,
    format_duration,
    format_event_text,
    format_file_size,
    get_object_display_name,
)

URL_RE = re.compile(r"(https?://[^\s<>\"']+)")

DEFAULT_REACTIONS = [
    {"reaction_id": "1", "emoji": "👍"},
    {"reaction_id": "2", "emoji": "❤️"},
    {"reaction_id": "3", "emoji": "😂"},
    {"reaction_id": "4", "emoji": "😭"},
    {"reaction_id": "5", "emoji": "🙏"},
    {"reaction_id": "6", "emoji": "🔥"},
    {"reaction_id": "7", "emoji": "👏"},
]


def linkify_markup(text: str) -> str:
    """Escape text for Pango markup and turn HTTP(S) URLs into clickable links."""
    parts: list[str] = []
    last = 0
    for match in URL_RE.finditer(text):
        start, end = match.span()
        if start > last:
            parts.append(html.escape(text[last:start]))
        url = match.group(1)
        esc_url = html.escape(url, quote=True)
        parts.append(f'<a href="{esc_url}">{html.escape(url)}</a>')
        last = end
    if last < len(text):
        parts.append(html.escape(text[last:]))
    return "".join(parts)


class MessageBubble(Gtk.Box):
    """Visual representation of one Shad message inside the conversation pane."""

    def __init__(
        self,
        msg: dict[str, Any],
        *,
        chat_type: str,
        my_user_guid: str,
        abs_map: dict[str, dict[str, Any]],
        messages_by_id: dict[str, dict[str, Any]],
        on_download_media: Callable[[dict[str, Any], Gtk.Button, Gtk.Picture | None], None],
        on_reply_clicked: Callable[[dict[str, Any]], None] | None = None,
        on_context_action: Callable[[dict[str, Any], str, Any], None] | None = None,
        available_reactions: list[dict[str, Any]] | None = None,
        can_reply: bool = True,
        can_edit: bool = False,
        can_pin: bool = False,
        is_pinned: bool = False,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.msg = msg
        self.chat_type = chat_type
        self.my_user_guid = my_user_guid
        self.message_id = str(msg.get("message_id") or "")
        self._on_context_action = on_context_action
        self._available_reactions = available_reactions or DEFAULT_REACTIONS
        self._can_reply = can_reply
        self._can_edit = can_edit
        self._can_pin = can_pin
        self._is_pinned = is_pinned
        self._dl_btn: Gtk.Button | None = None
        self._dl_picture: Gtk.Picture | None = None
        self._on_download_media = on_download_media

        self.set_margin_top(3)
        self.set_margin_bottom(3)
        self.set_margin_start(8)
        self.set_margin_end(8)

        if msg.get("event_data"):
            self.set_halign(Gtk.Align.CENTER)
            pill = Gtk.Label(label=format_event_text(msg.get("event_data"), abs_map))
            pill.set_wrap(True)
            pill.set_justify(Gtk.Justification.CENTER)
            pill.add_css_class("event-pill")
            self.append(pill)
            return

        author_guid = str(msg.get("author_object_guid") or "")
        self._is_outgoing = bool(
            my_user_guid and author_guid == my_user_guid and chat_type != "Channel"
        )

        self.set_halign(Gtk.Align.END if self._is_outgoing else Gtk.Align.START)

        author_obj = abs_map.get(author_guid)
        author_name = (msg.get("author_title") or "").strip() or get_object_display_name(
            author_obj, author_guid, my_user_guid=my_user_guid
        )

        if not self._is_outgoing and chat_type == "Group":
            self.avatar = Adw.Avatar(size=30, text=author_name, show_initials=True)
            self.avatar.set_valign(Gtk.Align.END)
            self.append(self.avatar)
        else:
            self.avatar = None

        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bubble.add_css_class("bubble-outgoing" if self._is_outgoing else "bubble-incoming")

        # Sender header in groups
        if not self._is_outgoing and chat_type == "Group" and author_name:
            sender_lbl = Gtk.Label(label=author_name, xalign=0.0)
            sender_lbl.add_css_class("sender-name")
            sender_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            bubble.append(sender_lbl)

        # Forwarded attribution
        fwd = msg.get("forwarded_from")
        if isinstance(fwd, dict):
            fwd_guid = str(fwd.get("object_guid") or "")
            fwd_name = (
                fwd.get("object_title")
                or get_object_display_name(abs_map.get(fwd_guid), fwd_guid)
            )
            fwd_lbl = Gtk.Label(
                label=i18n.tr("forwarded_from", name=fwd_name),
                xalign=0.0,
            )
            fwd_lbl.add_css_class("forward-label")
            fwd_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            bubble.append(fwd_lbl)

        # Reply quote
        reply_mid = msg.get("reply_to_message_id")
        if reply_mid:
            reply_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            reply_box.add_css_class("reply-box")
            ref_msg = messages_by_id.get(str(reply_mid))
            if ref_msg:
                ref_author_guid = str(ref_msg.get("author_object_guid") or "")
                ref_author = (ref_msg.get("author_title") or "").strip() or get_object_display_name(
                    abs_map.get(ref_author_guid),
                    ref_author_guid,
                    my_user_guid=my_user_guid,
                )
                ref_preview = extract_message_preview(ref_msg, abs_map)
            else:
                ref_author = i18n.tr("reply_to_msg")
                ref_preview = i18n.tr("msg_id_label", id=format_digits(reply_mid))
            r_author_lbl = Gtk.Label(label=ref_author, xalign=0.0)
            r_author_lbl.add_css_class("sender-name")
            r_author_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            r_prev_lbl = Gtk.Label(label=ref_preview, xalign=0.0)
            r_prev_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            r_prev_lbl.add_css_class("dim-label")
            reply_box.append(r_author_lbl)
            reply_box.append(r_prev_lbl)
            bubble.append(reply_box)

        # File / Image / Voice / Video attachment
        fi = msg.get("file_inline")
        if isinstance(fi, dict):
            bubble.append(self._build_file_card(fi, on_download_media))

        # Sticker
        sticker = msg.get("sticker")
        if isinstance(sticker, dict):
            emoji = sticker.get("emoji_character") or "🧩"
            st_lbl = Gtk.Label(
                label=f"{emoji}  [{i18n.tr('sticker_label')}]",
                xalign=0.0,
            )
            st_lbl.add_css_class("title-3")
            bubble.append(st_lbl)

        # Poll
        poll = msg.get("poll")
        if isinstance(poll, dict):
            bubble.append(self._build_poll_card(poll))

        # Live broadcast card
        live_data = msg.get("live_data")
        if isinstance(live_data, dict):
            bubble.append(self._build_live_card(live_data))

        # Contact / Location
        if isinstance(msg.get("contact_message"), dict):
            cm = msg["contact_message"]
            cname = f"{cm.get('first_name', '')} {cm.get('last_name', '')}".strip()
            cphone = cm.get("phone_number") or ""
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            card.add_css_class("media-card")
            card.append(
                Gtk.Label(label=f"👤 {cname or i18n.tr('contact_default')}", xalign=0.0)
            )
            if cphone:
                card.append(Gtk.Label(label=cphone, xalign=0.0))
            bubble.append(card)

        if isinstance(msg.get("location"), dict):
            loc = msg["location"]
            lat = loc.get("latitude")
            lon = loc.get("longitude")
            loc_lbl = Gtk.Label(xalign=0.0)
            loc_lbl.set_use_markup(True)
            url = f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=15/{lat}/{lon}"
            loc_lbl.set_markup(
                f'📍 <a href="{html.escape(url, quote=True)}">'
                f"{html.escape(i18n.tr('location_label', lat=lat, lon=lon))}</a>"
            )
            bubble.append(loc_lbl)

        # Main text body
        text = (msg.get("text") or "").strip()
        if text:
            body_lbl = Gtk.Label(xalign=0.0)
            body_lbl.set_wrap(True)
            body_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            body_lbl.set_selectable(True)
            body_lbl.set_max_width_chars(58)
            body_lbl.set_use_markup(True)
            body_lbl.set_markup(linkify_markup(text))
            bubble.append(body_lbl)

        # Reactions
        reactions = msg.get("reactions")
        if isinstance(reactions, list) and reactions:
            emoji_by_id = {
                str(a.get("reaction_id") or ""): str(a.get("emoji") or a.get("title") or "")
                for a in self._available_reactions
                if isinstance(a, dict)
            }
            r_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            for r in reactions:
                count = r.get("count") or 0
                if count <= 0:
                    continue
                rid = str(r.get("reaction_id") or "")
                emoji = r.get("emoji") or r.get("title") or emoji_by_id.get(rid) or f"#{rid}"
                chip = Gtk.Label(label=f"{emoji} {format_digits(count)}")
                chip.add_css_class("reaction-chip")
                r_box.append(chip)
            if r_box.get_first_child() is not None:
                bubble.append(r_box)

        # Footer (time, edited, signature, views, reply button)
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.set_halign(Gtk.Align.END)

        if on_reply_clicked is not None and can_reply:
            reply_btn = Gtk.Button.new_from_icon_name("mail-reply-sender-symbolic")
            reply_btn.add_css_class("flat")
            reply_btn.add_css_class("circular")
            reply_btn.set_tooltip_text(i18n.tr("reply_tooltip"))
            reply_btn.connect("clicked", lambda *_: on_reply_clicked(msg))
            footer.append(reply_btn)

        if msg.get("author_signature"):
            sig_lbl = Gtk.Label(label=str(msg["author_signature"]))
            sig_lbl.add_css_class("msg-meta")
            footer.append(sig_lbl)

        count_seen = msg.get("count_seen")
        if isinstance(count_seen, int) and count_seen > 0 and chat_type == "Channel":
            seen_lbl = Gtk.Label(label=f"👁 {format_digits(count_seen)}")
            seen_lbl.add_css_class("msg-meta")
            footer.append(seen_lbl)

        if msg.get("is_edited"):
            ed_lbl = Gtk.Label(label=i18n.tr("edited"))
            ed_lbl.add_css_class("msg-meta")
            footer.append(ed_lbl)

        time_lbl = Gtk.Label(label=format_message_time(msg.get("time")))
        time_lbl.add_css_class("msg-meta")
        footer.append(time_lbl)

        bubble.append(footer)
        self.append(bubble)

        if self._on_context_action is not None:
            gesture = Gtk.GestureClick(button=3)
            gesture.connect("pressed", lambda g, n, x, y: self._on_right_click(bubble, x, y))
            bubble.add_controller(gesture)
        self._bubble_widget = bubble

    def _on_right_click(self, anchor: Gtk.Widget, x: float, y: float) -> None:
        popover = self.build_context_popover(anchor, x, y)
        if popover is not None and anchor.get_root() is not None:
            popover.popup()

    def build_context_popover(
        self,
        anchor: Gtk.Widget | None = None,
        x: float = 0.0,
        y: float = 0.0,
    ) -> Gtk.Popover | None:
        """Build the right-click context menu popover (reactions + message actions)."""
        if not self._on_context_action:
            return None
        target = anchor or self._bubble_widget
        popover = Gtk.Popover()
        popover.set_has_arrow(False)
        popover.set_parent(target)
        popover.connect("closed", lambda p: p.unparent())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        # Quick reaction bar
        react_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        existing_reactions = {
            str(r.get("reaction_id")): bool(r.get("is_mine") or r.get("is_chosen"))
            for r in (self.msg.get("reactions") or [])
            if isinstance(r, dict)
        }
        for r_item in self._available_reactions[:8]:
            rid = str(r_item.get("reaction_id") or "")
            emoji = str(r_item.get("emoji") or r_item.get("title") or "")
            if not rid or not emoji:
                continue
            rbtn = Gtk.Button(label=emoji)
            rbtn.add_css_class("flat")
            rbtn.add_css_class("ctx-reaction-btn")
            is_mine = existing_reactions.get(rid, False)
            if is_mine:
                rbtn.add_css_class("suggested-action")
            rbtn.connect(
                "clicked",
                lambda *_b, r_id=rid, mine=is_mine: (
                    popover.popdown(),
                    self._on_context_action(
                        self.msg,
                        "react",
                        {"reaction_id": r_id, "action": "Remove" if mine else "Add"},
                    ),
                ),
            )
            react_row.append(rbtn)
        if react_row.get_first_child() is not None:
            box.append(react_row)
            box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        def add_item(label: str, icon_name: str, action: str, payload: Any = None, destructive: bool = False) -> None:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.add_css_class("ctx-menu-btn")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            img = Gtk.Image.new_from_icon_name(icon_name)
            lbl = Gtk.Label(label=label, xalign=0.0)
            if destructive:
                img.add_css_class("destructive-label")
                lbl.add_css_class("destructive-label")
            row.append(img)
            row.append(lbl)
            btn.set_child(row)
            btn.connect(
                "clicked",
                lambda *_: (
                    popover.popdown(),
                    self._on_context_action(self.msg, action, payload),
                ),
            )
            box.append(btn)

        if self._can_reply:
            add_item(i18n.tr("reply_tooltip"), "mail-reply-sender-symbolic", "reply")
        if (self.msg.get("text") or "").strip():
            add_item(i18n.tr("msg_copy"), "edit-copy-symbolic", "copy")
        if self.chat_type in ("Channel", "Group"):
            add_item(i18n.tr("msg_copy_link"), "mail-forward-symbolic", "copy_link")
        add_item(i18n.tr("msg_forward"), "mail-forward-symbolic", "forward")
        if self._can_edit and (self.msg.get("text") or "").strip() and not self.msg.get("forwarded_from"):
            add_item(i18n.tr("msg_edit"), "document-edit-symbolic", "edit")
        if self._can_pin:
            add_item(
                i18n.tr("msg_unpin") if self._is_pinned else i18n.tr("msg_pin"),
                "view-pin-symbolic",
                "unpin" if self._is_pinned else "pin",
            )
        if isinstance(self.msg.get("file_inline"), dict) and self._dl_btn is not None:
            add_item(
                i18n.tr("download"),
                "mail-attachment-symbolic",
                "download",
                (self._dl_btn, self._dl_picture),
            )
        if self.chat_type == "Group" and self._is_outgoing:
            add_item(i18n.tr("msg_seen_by"), "system-users-symbolic", "seen_by")
        add_item(i18n.tr("msg_delete"), "user-trash-symbolic", "delete", destructive=True)

        popover.set_child(box)
        rect = Gdk.Rectangle()
        rect.x = int(x)
        rect.y = int(y)
        rect.width = 1
        rect.height = 1
        popover.set_pointing_to(rect)
        return popover

    def _build_file_card(
        self,
        fi: dict[str, Any],
        on_download_media: Callable[[dict[str, Any], Gtk.Button, Gtk.Picture | None], None],
    ) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.add_css_class("media-card")

        picture: Gtk.Picture | None = None
        ftype = str(fi.get("type") or "File")

        thumb_b64 = fi.get("thumb_inline")
        if thumb_b64 and isinstance(thumb_b64, str):
            try:
                raw_b64 = thumb_b64.split(",", 1)[-1]
                thumb_bytes = base64.b64decode(raw_b64)
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(thumb_bytes))
                picture = Gtk.Picture.new_for_paintable(tex)
                picture.set_content_fit(Gtk.ContentFit.CONTAIN)
                picture.set_size_request(240, 160)
                box.append(picture)
            except Exception:
                picture = None
        elif ftype in ("Image", "Gif"):
            picture = Gtk.Picture()
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_size_request(240, 160)
            picture.set_visible(False)
            box.append(picture)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon_name = {
            "Image": "image-x-generic-symbolic",
            "Gif": "image-x-generic-symbolic",
            "Video": "video-x-generic-symbolic",
            "Voice": "audio-input-microphone-symbolic",
            "Music": "audio-x-generic-symbolic",
        }.get(ftype, "text-x-generic-symbolic")

        row.append(Gtk.Image.new_from_icon_name(icon_name))

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)

        name = (fi.get("file_name") or "").strip() or (
            fi.get("music_performer") if ftype == "Music" else None
        ) or (
            i18n.tr(f"file_type_{ftype}")
            if ftype in ("Image", "Gif", "Video", "Voice", "Music")
            else i18n.tr("file_type_File")
        )

        name_lbl = Gtk.Label(label=name, xalign=0.0)
        name_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        name_lbl.set_max_width_chars(32)
        info.append(name_lbl)

        meta_parts: list[str] = []
        size_str = format_file_size(fi.get("size"))
        if size_str:
            meta_parts.append(size_str)
        dur_str = format_duration(fi.get("time"))
        if dur_str and ftype in ("Voice", "Video", "Music"):
            meta_parts.append(dur_str)
        if meta_parts:
            meta_lbl = Gtk.Label(label=" · ".join(meta_parts), xalign=0.0)
            meta_lbl.add_css_class("msg-meta")
            info.append(meta_lbl)

        row.append(info)

        dl_btn = Gtk.Button(
            label=i18n.tr("show_download") if ftype in ("Image", "Gif") else i18n.tr("download")
        )
        dl_btn.add_css_class("flat")
        dl_btn.connect("clicked", lambda b: on_download_media(fi, b, picture))
        self._dl_btn = dl_btn
        self._dl_picture = picture
        row.append(dl_btn)

        box.append(row)
        return box

    def _build_poll_card(self, poll: dict[str, Any]) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("media-card")
        q = poll.get("question") or i18n.tr("poll_default")
        q_lbl = Gtk.Label(label=f"📊 {q}", xalign=0.0)
        q_lbl.set_wrap(True)
        q_lbl.add_css_class("heading")
        box.append(q_lbl)

        status = poll.get("poll_status") or {}
        votes = status.get("selection_index_count_list") or []
        total = sum(int(v) for v in votes) if isinstance(votes, list) else 0
        pct_sym = "٪" if i18n.is_rtl() else "%"
        is_closed = bool(poll.get("is_closed") or status.get("state") == "Closed")
        my_sel = status.get("selection_index")

        for idx, opt in enumerate(poll.get("options") or []):
            suffix = ""
            if idx < len(votes):
                cnt = int(votes[idx])
                pct = int(round((cnt / total) * 100)) if total > 0 else 0
                suffix = f" ({format_digits(pct)}{pct_sym})"
            mark = "✓ " if my_sel == idx else "• "
            text = f"{mark}{opt}{suffix}"
            if self._on_context_action and not is_closed and poll.get("poll_id"):
                btn = Gtk.Button(label=text)
                btn.add_css_class("flat")
                btn.add_css_class("poll-option-btn")
                btn.set_halign(Gtk.Align.FILL)
                btn.get_child().set_xalign(0.0)  # type: ignore[union-attr]
                btn.connect(
                    "clicked",
                    lambda *_b, sel=idx: self._on_context_action(self.msg, "vote_poll", sel),
                )
                box.append(btn)
            else:
                opt_lbl = Gtk.Label(label=text, xalign=0.0)
                opt_lbl.set_wrap(True)
                box.append(opt_lbl)
        return box

    def _build_live_card(self, live: dict[str, Any]) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.add_css_class("media-card")
        title = live.get("title") or i18n.tr("live_default")
        status = live.get("status") or ""
        lbl = Gtk.Label(label=f"📡 {title}", xalign=0.0)
        lbl.set_wrap(True)
        lbl.add_css_class("heading")
        box.append(lbl)
        if status:
            st = Gtk.Label(label=i18n.tr("live_status", status=status), xalign=0.0)
            st.add_css_class("msg-meta")
            box.append(st)
        return box
