"""HTTP API & File-transfer client for Shad (my.shad.ir) messenger."""

from __future__ import annotations

import json
import mimetypes
import os
import random
import secrets
import threading
from pathlib import Path
from typing import Any, Callable

import requests

from . import crypto

GET_DC_URL = "https://shgetdcmess.iranlms.ir"
DEFAULT_API_URL = "https://shadmessenger2.iranlms.ir"
DEFAULT_SOCKET_URL = "wss://shsocket1.iranlms.ir:80"

DEFAULT_CLIENT_INFO = {
    "app_name": "Main",
    "app_version": "3.0.8",
    "platform": "PWA",
    "package": "my.shad.ir",
    "lang_code": "fa",
}


class ShadApiError(Exception):
    """Raised when the Shad API returns a non-OK status or transport error."""

    def __init__(
        self,
        status: str,
        status_det: str | None = None,
        message: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        self.status = status
        self.status_det = status_det
        self.client_message = message
        self.raw = raw or {}
        detail = status_det or status
        if message:
            detail = f"{detail}: {message}"
        super().__init__(detail)

    @property
    def error_code(self) -> str:
        """Match `.success()` JS behavior: return `status_det` on GENERIC/ACTION errors."""
        if self.status in ("ERROR_GENERIC", "ERROR_ACTION") and self.status_det:
            return self.status_det
        return self.status

    @property
    def is_invalid_session(self) -> bool:
        """True only when Shad revokes/rejects the session (`ERROR_ACTION` + `INVALID_AUTH`)."""
        return self.status == "ERROR_ACTION" and self.status_det == "INVALID_AUTH"

    @property
    def is_access_denied(self) -> bool:
        """True when a specific chat/object denies access (`ERROR_GENERIC` + `INVALID_AUTH`)."""
        return self.status == "ERROR_GENERIC" and self.status_det == "INVALID_AUTH"


class ShadClient:
    """Thread-safe RPC and media download client for Shad messenger."""

    def __init__(
        self,
        auth: str | None = None,
        private_key_pem: str | None = None,
        user: dict[str, Any] | None = None,
        dcs: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._lock = threading.RLock()
        self._http = requests.Session()
        self._http.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://my.shad.ir",
                "Referer": "https://my.shad.ir/",
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            }
        )
        self.auth = auth
        self.private_key_pem = private_key_pem
        self.user: dict[str, Any] = user or {}
        self.phone_number: str = ""
        self.device_hash: str = self._generate_device_hash()
        self.tmp_session = crypto.generate_tmp_session()
        self.timeout = timeout
        self.dcs: dict[str, Any] = {
            "default_api_urls": [DEFAULT_API_URL],
            "default_sockets": [DEFAULT_SOCKET_URL],
            "storages": {},
        }
        if dcs:
            self.dcs.update(dcs)
        self._api_index = 0

    @property
    def is_authenticated(self) -> bool:
        return bool(self.auth)

    @property
    def my_user_guid(self) -> str:
        return str(self.user.get("user_guid") or "")

    @staticmethod
    def _generate_device_hash() -> str:
        # Match React shell's numeric device_hash shape (digits string)
        return "2" + "".join(str(secrets.randbelow(10)) for _ in range(21))

    def export_session(self, phone_number: str | None = None) -> dict[str, Any]:
        with self._lock:
            return {
                "auth": self.auth,
                "private_key_pem": self.private_key_pem,
                "user": self.user,
                "dcs": self.dcs,
                "phone_number": self.phone_number if phone_number is None else phone_number,
                "device_hash": self.device_hash,
            }

    def load_session(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.auth = data.get("auth")
            self.private_key_pem = data.get("private_key_pem")
            self.user = data.get("user") or {}
            self.phone_number = str(data.get("phone_number") or "")
            if data.get("device_hash"):
                self.device_hash = str(data["device_hash"])
            if isinstance(data.get("dcs"), dict):
                self.dcs.update(data["dcs"])

    def clear_session(self) -> None:
        with self._lock:
            self.auth = None
            self.private_key_pem = None
            self.user = {}
            self.phone_number = ""
            self.device_hash = self._generate_device_hash()
            self.tmp_session = crypto.generate_tmp_session()

    def _api_urls(self) -> list[str]:
        urls = self.dcs.get("default_api_urls") or []
        return [u for u in urls if isinstance(u, str) and u.startswith("http")] or [DEFAULT_API_URL]

    def socket_urls(self) -> list[str]:
        urls = self.dcs.get("default_sockets") or []
        return [u for u in urls if isinstance(u, str) and u.startswith("ws")] or [DEFAULT_SOCKET_URL]

    def refresh_dcs(self) -> dict[str, Any]:
        """Fetch active API, WebSocket, and storage DC URLs via `getDCs`."""
        payload = {
            "api_version": "4",
            "method": "getDCs",
            "data": {},
            "client": DEFAULT_CLIENT_INFO,
        }
        try:
            resp = self._http.post(
                GET_DC_URL,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            parsed = resp.json()
        except requests.RequestException as exc:
            raise ShadApiError("CONNECTION_ERROR", message=str(exc)) from exc
        except ValueError as exc:
            raise ShadApiError("INVALID_RESPONSE", message=str(exc)) from exc

        if parsed.get("status") != "OK":
            raise ShadApiError(
                str(parsed.get("status") or "ERROR"),
                parsed.get("status_det"),
                parsed.get("client_show_message"),
                parsed,
            )
        data = parsed.get("data") or {}
        with self._lock:
            for key, val in data.items():
                self.dcs[key] = val
            self._api_index = 0
        return data

    def call(
        self,
        method: str,
        model: dict[str, Any] | None = None,
        *,
        not_authorized: bool = False,
        api_version: str | None = None,
        timeout: float | None = None,
        _retry_register: bool = True,
    ) -> dict[str, Any]:
        """Invoke an encrypted/signed Shad messenger RPC method and return `data`."""
        inner = {
            "method": method,
            "input": model if model is not None else {},
            "client": DEFAULT_CLIENT_INFO,
        }

        with self._lock:
            use_auth = (not not_authorized) and bool(self.auth)
            secret = self.auth if use_auth else self.tmp_session
            assert secret is not None
            data_enc = crypto.encrypt_aes_cbc(inner, secret)

            envelope: dict[str, Any] = {
                "api_version": api_version or "5",
                "data_enc": data_enc,
            }
            if use_auth:
                assert self.auth is not None
                if self.private_key_pem and envelope["api_version"] != "4":
                    envelope["api_version"] = "6"
                    envelope["auth"] = crypto.transform_auth(self.auth)
                    envelope["sign"] = crypto.rsa_sign_sha256(data_enc, self.private_key_pem)
                else:
                    envelope["auth"] = self.auth
            else:
                envelope["tmp_session"] = self.tmp_session

            urls = self._api_urls()
            start_idx = self._api_index % len(urls)

        body = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
        last_exc: Exception | None = None

        for attempt in range(max(len(urls), 2)):
            url = urls[(start_idx + attempt) % len(urls)]
            try:
                resp = self._http.post(
                    url,
                    data=body.encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    timeout=timeout or self.timeout,
                )
                if resp.status_code >= 500:
                    last_exc = ShadApiError("HTTP_ERROR", message=f"HTTP {resp.status_code}")
                    continue
                resp.raise_for_status()
                raw = resp.json()
                with self._lock:
                    self._api_index = (start_idx + attempt) % len(urls)
                break
            except (requests.RequestException, ValueError) as exc:
                last_exc = exc
        else:
            raise ShadApiError("CONNECTION_ERROR", message=str(last_exc))

        if isinstance(raw, dict) and raw.get("data_enc"):
            try:
                decrypted_text = crypto.decrypt_aes_cbc(raw["data_enc"], secret)
                decrypted = json.loads(decrypted_text)
            except Exception as exc:
                raise ShadApiError("DECRYPT_ERROR", message=str(exc), raw=raw) from exc
        else:
            decrypted = raw

        if not isinstance(decrypted, dict):
            raise ShadApiError("RESPONSE_EMPTY")

        status = str(decrypted.get("status") or "ERROR")
        if status != "OK":
            err = ShadApiError(
                status=status,
                status_det=decrypted.get("status_det"),
                message=decrypted.get("client_show_message"),
                raw=decrypted,
            )
            if (
                _retry_register
                and use_auth
                and method != "registerDevice"
                and err.error_code == "NOT_REGISTERED"
            ):
                self.register_device()
                return self.call(
                    method,
                    model,
                    not_authorized=not_authorized,
                    api_version=api_version,
                    timeout=timeout,
                    _retry_register=False,
                )
            raise err

        data = decrypted.get("data")
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    # Authentication Flow (Phone + Optional 2FA PassKey + OTP)
    # ------------------------------------------------------------------

    def send_code(
        self,
        phone_number: str,
        send_type: str = "SMS",
        pass_key: str | None = None,
    ) -> dict[str, Any]:
        """Request an OTP code via `sendCode` (v6 unauthenticated)."""
        if not self.dcs.get("storages"):
            try:
                self.refresh_dcs()
            except ShadApiError:
                pass

        model: dict[str, Any] = {
            "phone_number": phone_number,
            "send_type": send_type,
        }
        if pass_key:
            model["pass_key"] = pass_key

        return self.call(
            "sendCode",
            model,
            not_authorized=True,
            api_version="6",
        )

    def sign_in(
        self,
        phone_number: str,
        phone_code_hash: str,
        phone_code: str,
    ) -> dict[str, Any]:
        """Verify OTP, exchange 1024-bit RSA key, and activate API v6 session."""
        public_pem, private_pem = crypto.generate_rsa_keypair(1024)
        model = {
            "phone_number": phone_number,
            "phone_code_hash": phone_code_hash,
            "phone_code": phone_code,
            "public_key": crypto.encode_public_key_for_signin(public_pem),
        }
        data = self.call(
            "signIn",
            model,
            not_authorized=True,
            api_version="6",
        )
        status = str(data.get("status") or "")
        if status != "OK":
            raise ShadApiError(status or "SIGNIN_FAILED", raw=data)

        enc_auth = data.get("auth")
        if not enc_auth:
            raise ShadApiError("AUTH_MISSING", raw=data)

        raw_auth = crypto.rsa_decrypt_oaep(enc_auth, private_pem)
        raw_auth = raw_auth.split("@", 1)[0]

        with self._lock:
            self.auth = raw_auth
            self.private_key_pem = private_pem
            self.phone_number = phone_number
            if isinstance(data.get("user"), dict):
                self.user = data["user"]

        # Required by Shad API before getChats / getMessages calls
        self.register_device()

        # Return normalized copy with decrypted auth
        result = dict(data)
        result["auth"] = raw_auth
        return result

    def register_device(self, token: str = "") -> dict[str, Any]:
        """Register this client session/device with Shad (`registerDevice`)."""
        model: dict[str, Any] = {
            "device_model": "Chrome 131",
            "system_version": "Linux",
            "app_version": f"PW_{DEFAULT_CLIENT_INFO['app_version']}",
            "lang_code": DEFAULT_CLIENT_INFO["lang_code"],
            "token": token,
            "token_type": "Web",
            "device_hash": self.device_hash,
        }
        return self.call("registerDevice", model, api_version="6", _retry_register=False)

    def logout(self) -> None:
        """Attempt remote logout and always clear local credentials."""
        try:
            if self.auth:
                self.call("logout", {})
        except ShadApiError:
            pass
        finally:
            self.clear_session()

    # ------------------------------------------------------------------
    # Messenger Queries & Actions
    # ------------------------------------------------------------------

    def get_chats(self, start_id: str | None = None) -> dict[str, Any]:
        model: dict[str, Any] = {}
        if start_id is not None:
            model["start_id"] = start_id
        return self.call("getChats", model)

    def get_chats_updates(self, state: str | int) -> dict[str, Any]:
        return self.call("getChatsUpdates", {"state": state})

    def get_chats_by_id(self, chats_guids: list[str]) -> dict[str, Any]:
        return self.call("getChatsByID", {"chats_guids": chats_guids})

    def get_folders(self, last_state: str = "") -> dict[str, Any]:
        return self.call("getFolders", {"last_state": last_state})

    def get_messages(
        self,
        object_guid: str,
        *,
        sort: str = "FromMax",
        max_id: int | str | None = None,
        min_id: int | str | None = None,
        limit: int | None = None,
        filter_type: str | None = None,
    ) -> dict[str, Any]:
        model: dict[str, Any] = {
            "object_guid": object_guid,
            "sort": sort,
        }
        if max_id is not None:
            model["max_id"] = max_id
        if min_id is not None:
            model["min_id"] = min_id
        if limit is not None:
            model["limit"] = limit
        if filter_type is not None:
            model["filter_type"] = filter_type
        return self.call("getMessages", model)

    def get_messages_interval(
        self,
        object_guid: str,
        middle_message_id: int | str,
        filter_type: str | None = None,
    ) -> dict[str, Any]:
        model: dict[str, Any] = {
            "object_guid": object_guid,
            "middle_message_id": middle_message_id,
        }
        if filter_type is not None:
            model["filter_type"] = filter_type
        return self.call("getMessagesInterval", model)

    def get_messages_updates(self, object_guid: str, state: str | int) -> dict[str, Any]:
        return self.call("getMessagesUpdates", {"object_guid": object_guid, "state": state})

    def get_messages_by_id(
        self,
        object_guid: str,
        message_ids: list[str | int],
    ) -> dict[str, Any]:
        return self.call(
            "getMessagesByID",
            {"object_guid": object_guid, "message_ids": message_ids},
        )

    def search_chat_messages(
        self,
        object_guid: str,
        search_text: str,
        search_type: str = "Text",
    ) -> dict[str, Any]:
        return self.call(
            "searchChatMessages",
            {
                "object_guid": object_guid,
                "search_text": search_text,
                "type": search_type,
            },
        )

    def get_abs_objects(self, object_guids: list[str]) -> list[dict[str, Any]]:
        """Fetch object metadata in chunks of 50 GUIDs."""
        unique = [g for g in dict.fromkeys(object_guids) if g]
        results: list[dict[str, Any]] = []
        for idx in range(0, len(unique), 50):
            batch = unique[idx : idx + 50]
            res = self.call("getAbsObjects", {"objects_guids": batch})
            objs = res.get("abs_objects") or []
            if isinstance(objs, list):
                results.extend(objs)
        return results

    def get_user_info(self, user_guid: str) -> dict[str, Any]:
        return self.call("getUserInfo", {"user_guid": user_guid})

    def get_group_info(self, group_guid: str) -> dict[str, Any]:
        return self.call("getGroupInfo", {"group_guid": group_guid})

    def get_channel_info(self, channel_guid: str) -> dict[str, Any]:
        return self.call("getChannelInfo", {"channel_guid": channel_guid})

    def seen_chats(self, seen_list: dict[str, int | str]) -> dict[str, Any]:
        return self.call("seenChats", {"seen_list": seen_list})

    def send_text_message(
        self,
        object_guid: str,
        text: str,
        reply_to_message_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Send a text message (auto-splitting cleanly at 4096 chars)."""
        text = text.strip()
        if not text:
            raise ValueError("متن پیام خالی است")

        last_res: dict[str, Any] = {}
        for i in range(0, len(text), 4096):
            chunk = text[i : i + 4096]
            model: dict[str, Any] = {
                "object_guid": object_guid,
                "rnd": str(random.randint(100000, 999999999)),
                "text": chunk,
            }
            if reply_to_message_id is not None and i == 0:
                model["reply_to_message_id"] = str(reply_to_message_id)
            last_res = self.call("sendMessage", model)
        return last_res

    def set_action_chat(self, object_guid: str, action: str) -> dict[str, Any]:
        """Perform chat action: Pin, Unpin, Mute, Unmute, Archive, UnArchive, Block, Unblock."""
        return self.call("setActionChat", {"object_guid": object_guid, "action": action})

    def delete_chat_history(self, object_guid: str, last_message_id: str | int) -> dict[str, Any]:
        return self.call(
            "deleteChatHistory",
            {"object_guid": object_guid, "last_message_id": str(last_message_id)},
        )

    def delete_user_chat(self, user_guid: str, last_deleted_message_id: str | int = "0") -> dict[str, Any]:
        return self.call(
            "deleteUserChat",
            {"user_guid": user_guid, "last_deleted_message_id": str(last_deleted_message_id or "0")},
        )

    def leave_group(self, group_guid: str) -> dict[str, Any]:
        return self.call("leaveGroup", {"group_guid": group_guid})

    def leave_channel(self, channel_guid: str) -> dict[str, Any]:
        return self.call("joinChannelAction", {"channel_guid": channel_guid, "action": "Leave"})

    def edit_message(self, object_guid: str, message_id: str | int, text: str) -> dict[str, Any]:
        return self.call(
            "editMessage",
            {"object_guid": object_guid, "message_id": str(message_id), "text": text},
        )

    def delete_messages(
        self,
        object_guid: str,
        message_ids: list[str | int],
        delete_type: str = "Local",
    ) -> dict[str, Any]:
        return self.call(
            "deleteMessages",
            {
                "object_guid": object_guid,
                "message_ids": [str(m) for m in message_ids],
                "type": delete_type,
            },
        )

    def forward_messages(
        self,
        from_object_guid: str,
        to_object_guid: str,
        message_ids: list[str | int],
    ) -> dict[str, Any]:
        return self.call(
            "forwardMessages",
            {
                "from_object_guid": from_object_guid,
                "to_object_guid": to_object_guid,
                "message_ids": [str(m) for m in message_ids],
                "rnd": str(random.randint(100000, 999999999)),
            },
        )

    def set_pin_message(
        self,
        object_guid: str,
        message_id: str | int,
        action: str = "Pin",
    ) -> dict[str, Any]:
        return self.call(
            "setPinMessage",
            {"object_guid": object_guid, "message_id": str(message_id), "action": action},
        )

    def get_message_share_url(self, object_guid: str, message_id: str | int) -> dict[str, Any]:
        return self.call(
            "getMessageShareUrl",
            {"object_guid": object_guid, "message_id": str(message_id)},
        )

    def get_available_reactions(self) -> list[dict[str, Any]]:
        res = self.call("getAvailableReactions", {})
        return list(res.get("reactions") or [])

    def action_on_message_reaction(
        self,
        object_guid: str,
        message_id: str | int,
        action: str,
        reaction_id: str | int | None = None,
    ) -> dict[str, Any]:
        model: dict[str, Any] = {
            "object_guid": object_guid,
            "message_id": str(message_id),
            "action": action,
        }
        if action == "Add" and reaction_id is not None:
            model["reaction_id"] = str(reaction_id)
        return self.call("actionOnMessageReaction", model)

    def vote_poll(self, poll_id: str, selection_index: int) -> dict[str, Any]:
        return self.call(
            "votePoll",
            {"poll_id": poll_id, "selection_index": int(selection_index)},
        )

    def get_group_message_read_participants(
        self,
        group_guid: str,
        message_id: str | int,
    ) -> dict[str, Any]:
        return self.call(
            "getGroupMessageReadParticipants",
            {"group_guid": group_guid, "message_id": str(message_id)},
        )

    def search_global_objects(
        self,
        search_text: str,
        filter_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        model: dict[str, Any] = {"search_text": search_text}
        if filter_types:
            model["filter_types"] = filter_types
        res = self.call("searchGlobalObjects", model)
        return list(res.get("objects") or [])

    def get_object_by_username(self, username: str) -> dict[str, Any]:
        clean = username.lstrip("@").strip()
        return self.call("getObjectByUsername", {"username": clean})

    def send_chat_activity(self, object_guid: str, activity: str = "Typing") -> dict[str, Any]:
        return self.call("sendChatActivity", {"object_guid": object_guid, "activity": activity})

    def request_send_file(self, file_name: str, size: int, mime: str) -> dict[str, Any]:
        return self.call(
            "requestSendFile",
            {"file_name": file_name, "size": int(size), "mime": mime},
        )

    def send_file_message(
        self,
        object_guid: str,
        file_path: str | Path,
        *,
        caption: str = "",
        reply_to_message_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Upload a local file in 128 KiB chunks and send it as a Shad message."""
        if not self.auth:
            raise ShadApiError("INVALID_AUTH", message="Not authenticated")

        p = Path(file_path)
        raw_bytes = p.read_bytes()
        size = len(raw_bytes)
        ext = p.suffix.lstrip(".").lower() or "bin"
        req = self.request_send_file(p.name, size, ext)

        file_id = str(req["id"])
        dc_id = req["dc_id"]
        access_hash_send = str(req["access_hash_send"])
        upload_url = str(req["upload_url"])

        chunk_size = 131072
        total_parts = max(1, (size + chunk_size - 1) // chunk_size)
        access_hash_rec = ""

        for part_idx in range(total_parts):
            chunk = raw_bytes[part_idx * chunk_size : (part_idx + 1) * chunk_size]
            headers = {
                "access-hash-send": access_hash_send,
                "auth": self.auth,
                "file-id": file_id,
                "part-number": str(part_idx + 1),
                "total-part": str(total_parts),
                "chunk-size": str(len(chunk)),
            }
            resp = self._http.post(
                upload_url,
                data=chunk,
                headers=headers,
                timeout=max(self.timeout, 30.0),
            )
            resp.raise_for_status()
            rj = resp.json()
            if rj.get("status") != "OK" and rj.get("status_det") != "OK":
                raise ShadApiError(
                    str(rj.get("status") or "UPLOAD_FAILED"),
                    rj.get("status_det"),
                )
            if part_idx == total_parts - 1:
                access_hash_rec = str((rj.get("data") or {}).get("access_hash_rec") or "")

        guessed_mime, _ = mimetypes.guess_type(p.name)
        ftype = "File"
        if guessed_mime:
            if guessed_mime.startswith("image/gif"):
                ftype = "Gif"
            elif guessed_mime.startswith("image/"):
                ftype = "Image"
            elif guessed_mime.startswith("video/"):
                ftype = "Video"
            elif guessed_mime.startswith("audio/"):
                ftype = "Music"

        file_inline: dict[str, Any] = {
            "file_id": file_id,
            "dc_id": dc_id,
            "access_hash_rec": access_hash_rec,
            "file_name": p.name,
            "size": size,
            "mime": ext,
            "type": ftype,
        }
        model: dict[str, Any] = {
            "object_guid": object_guid,
            "rnd": str(random.randint(100000, 999999999)),
            "file_inline": file_inline,
        }
        if caption.strip():
            model["text"] = caption.strip()
        if reply_to_message_id is not None:
            model["reply_to_message_id"] = str(reply_to_message_id)
        return self.call("sendMessage", model)

    # ------------------------------------------------------------------
    # Media / Avatar Download (`getFile`)
    # ------------------------------------------------------------------

    def get_storage_url(self, dc_id: str | int) -> str:
        key = str(dc_id)
        with self._lock:
            storages = self.dcs.get("storages") or {}
            if key in storages:
                return str(storages[key])

        self.refresh_dcs()
        with self._lock:
            storages = self.dcs.get("storages") or {}
            if key in storages:
                return str(storages[key])
        raise ShadApiError("DC_NOT_FOUND", message=f"Storage DC {key} not found")

    def download_file(
        self,
        file_inline: dict[str, Any],
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Download a file or avatar thumbnail via Shad's chunked `getFile` POST protocol."""
        if not self.auth:
            raise ShadApiError("INVALID_AUTH", message="Not authenticated")

        file_id = file_inline.get("file_id")
        dc_id = file_inline.get("dc_id")
        access_hash_rec = file_inline.get("access_hash_rec")
        if not file_id or dc_id is None or not access_hash_rec:
            raise ShadApiError("INVALID_FILE", message="Missing file_id, dc_id, or access_hash_rec")

        dc_url = file_inline.get("dc_url") or self.get_storage_url(dc_id)
        total_size = int(file_inline.get("size") or 0)
        chunk_size = 262144 if total_size > 1_024_000 else 131072

        buf = bytearray()
        start = 0

        while True:
            last = start + chunk_size
            if total_size > 0 and last >= total_size:
                last = total_size

            headers = {
                "access-hash-rec": str(access_hash_rec),
                "auth": self.auth,
                "file-id": str(file_id),
                "start-index": str(start),
                "last-index": str(last),
                "Content-Type": "text/plain",
            }
            resp = self._http.post(
                dc_url,
                data=None,
                headers=headers,
                timeout=max(self.timeout, 30.0),
            )
            if resp.status_code != 200 or not resp.content:
                if len(buf) > 0 and total_size == 0 and resp.status_code == 200:
                    break
                raise ShadApiError("FAILED_GET_FILE", message=f"HTTP {resp.status_code}")

            buf.extend(resp.content)

            hdr_total = resp.headers.get("total_length")
            if hdr_total and hdr_total.isdigit():
                total_size = max(total_size, int(hdr_total))

            if progress_cb:
                progress_cb(len(buf), total_size or len(buf))

            if total_size > 0 and len(buf) >= total_size:
                break
            if len(resp.content) < chunk_size:
                break
            start = len(buf)

        return bytes(buf[:total_size] if total_size > 0 else buf)
