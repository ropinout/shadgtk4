"""Mocked integration tests for ShadClient, ShadSocketClient, SessionStore, and models."""

import base64
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
import pytest

from shadgui import crypto
from shadgui.client import ShadApiError, ShadClient
from shadgui.models import (
    chat_sort_key,
    extract_message_preview,
    folder_matches_chat,
    format_event_text,
    normalize_iran_phone,
)
from shadgui.socket_client import ShadSocketClient
from shadgui.storage import MediaCache, SessionStore


def test_normalize_iran_phone() -> None:
    assert normalize_iran_phone("09123456789") == "989123456789"
    assert normalize_iran_phone("۰۹۱۲۳۴۵۶۷۸۹") == "989123456789"
    assert normalize_iran_phone("+98 912 345 6789") == "989123456789"
    assert normalize_iran_phone("9123456789") == "989123456789"
    with pytest.raises(ValueError):
        normalize_iran_phone("02112345678")


def test_client_auth_and_v6_signed_requests() -> None:
    client = ShadClient()
    captured_requests: list[tuple[str, dict[str, Any]]] = []
    server_priv_ref: dict[str, Any] = {}
    server_auth = "zxcvbnmlkjhgfdsaqwertyuiop123456"

    def fake_post(url: str, data=None, json=None, headers=None, timeout=None):  # type: ignore[no-untyped-def]
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()

        if url == "https://shgetdcmess.iranlms.ir":
            assert json["method"] == "getDCs"
            resp.json.return_value = {
                "status": "OK",
                "data": {
                    "default_api_urls": ["https://shadmessenger2.iranlms.ir"],
                    "default_sockets": ["wss://shsocket1.iranlms.ir:80"],
                    "storages": {"1": "https://shstorage1.iranlms.ir/GetFile.ashx"},
                },
            }
            return resp

        import json as stdjson

        body = stdjson.loads(data.decode("utf-8"))
        captured_requests.append((url, body))

        if "tmp_session" in body:
            inner = stdjson.loads(crypto.decrypt_aes_cbc(body["data_enc"], body["tmp_session"]))
            method = inner["method"]
            if method == "sendCode":
                out_data = {
                    "status": "OK",
                    "phone_code_hash": "hash123",
                    "code_digits_count": 5,
                    "send_type": "SMS",
                }
            elif method == "signIn":
                # Reverse Xg on public_key, decode base64, encrypt server_auth via RSA-OAEP
                # Verify client sent transformed public key
                assert inner["input"]["phone_code"] == "12345"
                # Recover PEM by generating matching public key check via inverse transform
                # Inverse Xg check: let's verify client signed with its private key later,
                # and encrypt server_auth using the PEM we obtain via inverse transform:
                enc_pub = inner["input"]["public_key"]
                inv = _inverse_xg(enc_pub)
                pub_pem = base64.b64decode(inv).decode("utf-8")
                pub_key = serialization.load_pem_public_key(pub_pem.encode("ascii"))
                server_priv_ref["pub_key"] = pub_key
                enc_auth = base64.b64encode(
                    pub_key.encrypt(
                        server_auth.encode("utf-8"),
                        asym_padding.OAEP(
                            mgf=asym_padding.MGF1(algorithm=hashes.SHA1()),
                            algorithm=hashes.SHA1(),
                            label=None,
                        ),
                    )
                ).decode("ascii")
                out_data = {
                    "status": "OK",
                    "auth": enc_auth,
                    "user": {"user_guid": "u0ABC", "first_name": "کاربر"},
                }
            else:
                raise AssertionError(f"Unexpected unauth method: {method}")

            enc_resp = crypto.encrypt_aes_cbc({"status": "OK", "data": out_data}, body["tmp_session"])
            resp.json.return_value = {"data_enc": enc_resp}
            return resp

        # Authenticated API v6 call
        assert body["api_version"] == "6"
        assert body["auth"] == crypto.transform_auth(server_auth)
        assert "sign" in body
        server_priv_ref["pub_key"].verify(
            base64.b64decode(body["sign"]),
            body["data_enc"].encode("utf-8"),
            asym_padding.PKCS1v15(),
            hashes.SHA256(),
        )
        inner = stdjson.loads(crypto.decrypt_aes_cbc(body["data_enc"], server_auth))
        if inner["method"] == "registerDevice":
            assert inner["input"]["token_type"] == "Web"
            assert inner["input"]["app_version"] == "PW_3.0.8"
            assert inner["input"]["device_hash"]
            out = {"status": "OK", "data": {}}
        elif inner["method"] == "getChats":
            if not server_priv_ref.get("registered"):
                server_priv_ref["registered"] = True
                out = {"status": "ERROR_GENERIC", "status_det": "NOT_REGISTERED"}
            else:
                out = {"status": "OK", "data": {"chats": [{"object_guid": "g01"}], "has_continue": False, "state": "s1"}}
        elif inner["method"] == "badMethod":
            out = {"status": "ERROR_ACTION", "status_det": "INVALID_AUTH"}
        else:
            out = {"status": "OK", "data": {}}
        resp.json.return_value = {"data_enc": crypto.encrypt_aes_cbc(out, server_auth)}
        return resp

    client._http.post = fake_post  # type: ignore[method-assign]

    sc = client.send_code("989123456789")
    assert sc["phone_code_hash"] == "hash123"

    si = client.sign_in("989123456789", "hash123", "12345")
    assert si["auth"] == server_auth
    assert client.my_user_guid == "u0ABC"

    chats = client.get_chats()
    assert chats["chats"][0]["object_guid"] == "g01"

    with pytest.raises(ShadApiError) as exc_info:
        client.call("badMethod", {})
    assert exc_info.value.error_code == "INVALID_AUTH"
    assert exc_info.value.is_invalid_session is True
    assert exc_info.value.is_access_denied is False

    access_err = ShadApiError("ERROR_GENERIC", status_det="INVALID_AUTH")
    assert access_err.is_invalid_session is False
    assert access_err.is_access_denied is True


def _inverse_xg(s: str) -> str:
    # Xg / Ee is a self-inverse involution
    return crypto.transform_auth(s)


def test_download_file_chunked() -> None:
    client = ShadClient(
        auth="abcdef0123456789abcdef0123456789",
        dcs={"storages": {"3": "https://shstorage3.iranlms.ir/GetFile.ashx"}},
    )
    payload = b"HELLO_SHAD_FILE_BYTES" * 100

    def fake_post(url: str, data=None, headers=None, timeout=None):  # type: ignore[no-untyped-def]
        assert url == "https://shstorage3.iranlms.ir/GetFile.ashx"
        assert headers["auth"] == client.auth
        assert headers["access-hash-rec"] == "rec123"
        start = int(headers["start-index"])
        last = int(headers["last-index"])
        resp = MagicMock()
        resp.status_code = 200
        resp.content = payload[start : last + 1]
        resp.headers = {"total_length": str(len(payload))}
        return resp

    client._http.post = fake_post  # type: ignore[method-assign]
    downloaded = client.download_file(
        {"file_id": "999", "dc_id": 3, "access_hash_rec": "rec123", "size": len(payload)}
    )
    assert downloaded == payload


def test_websocket_frame_decryption() -> None:
    auth = "abcdef0123456789abcdef0123456789"
    received: list[dict[str, Any]] = []
    ws = ShadSocketClient(
        auth_provider=lambda: auth,
        urls_provider=lambda: ["wss://shsocket1.iranlms.ir:80"],
        on_push=received.append,
        on_status=lambda *_: None,
    )
    push_inner = {"message_updates": [{"action": "New", "object_guid": "g01"}]}
    frame = json.dumps(
        {
            "type": "messenger",
            "data_enc": crypto.encrypt_aes_cbc(push_inner, auth),
        }
    )
    ws._handle_frame(frame, auth)
    assert received == [push_inner]


def test_session_store_and_media_cache(tmp_path: Path) -> None:
    sess_file = tmp_path / "session.json"
    store = SessionStore(sess_file)
    store.save({"auth": "abc" * 11, "phone_number": "989123456789"})
    loaded = store.load()
    assert loaded is not None
    assert loaded["phone_number"] == "989123456789"
    if os.name != "nt":
        assert (os.stat(sess_file).st_mode & 0o777) == 0o600

    cache = MediaCache(tmp_path / "cache")
    cache.put("12345", b"imgbytes", "jpg")
    assert cache.get("12345", "jpg") == b"imgbytes"

    store.clear()
    assert store.load() is None


def test_models_helpers() -> None:
    from shadgui import i18n

    abs_map = {"u01": {"object_guid": "u01", "first_name": "علی", "last_name": "رضایی"}}
    prev_lang = i18n.get_language()
    try:
        i18n.set_language("fa")
        assert (
            format_event_text(
                {"type": "JoinedGroupByLink", "performer_object": {"object_guid": "u01"}},
                abs_map,
            )
            == "علی رضایی از طریق لینک به گروه پیوست."
        )
        i18n.set_language("en")
        assert (
            format_event_text(
                {"type": "JoinedGroupByLink", "performer_object": {"object_guid": "u01"}},
                abs_map,
            )
            == "علی رضایی joined the group via invite link."
        )
    finally:
        i18n.set_language(prev_lang)

    assert extract_message_preview(
        {"file_inline": {"type": "File", "file_name": "lesson.pdf"}}, abs_map
    ) == "📎 lesson.pdf"

    chats = [
        {"object_guid": "u1", "time": 200, "is_pinned": False},
        {"object_guid": "u2", "time": 50, "is_pinned": True},
        {"object_guid": "u3", "time": 300, "is_pinned": False},
    ]
    ordered = [c["object_guid"] for c in sorted(chats, key=chat_sort_key, reverse=True)]
    assert ordered == ["u2", "u3", "u1"]


def test_folder_matches_chat() -> None:
    user_chat = {"object_guid": "u1"}
    group_chat = {"object_guid": "g1"}
    channel_chat = {"object_guid": "c1"}
    abs_map = {
        "u1": {"type": "User", "object_guid": "u1"},
        "g1": {"type": "Group", "object_guid": "g1"},
        "c1": {"type": "Channel", "object_guid": "c1"},
    }
    folder = {
        "folder_id": "f1",
        "name": "Groups Only",
        "include_chat_types": ["Groups"],
        "exclude_chat_types": ["Channels"],
        "include_object_guids": ["u1"],
        "exclude_object_guids": [],
    }
    assert folder_matches_chat(folder, group_chat, abs_map["g1"]) is True
    assert folder_matches_chat(folder, user_chat, abs_map["u1"]) is True
    assert folder_matches_chat(folder, channel_chat, abs_map["c1"]) is False

    folder_excl = {**folder, "exclude_object_guids": ["g1"]}
    assert folder_matches_chat(folder_excl, group_chat, abs_map["g1"]) is False


def test_client_messenger_actions_and_chunked_upload(tmp_path: Path) -> None:
    auth = "abcdef0123456789abcdef0123456789"
    client = ShadClient(auth=auth, private_key_pem="dummy")
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(method: str, inp: dict[str, Any], *, require_auth: bool = True) -> dict[str, Any]:
        assert require_auth is True
        calls.append((method, inp))
        if method == "requestSendFile":
            return {
                "id": "file777",
                "dc_id": 2,
                "access_hash_send": "hs_tok",
                "upload_url": "https://shupload2.iranlms.ir/UploadFile.ashx",
            }
        if method == "sendMessage":
            return {"message_update": {"message_id": "m900"}}
        return {"ok": True}

    client.call = fake_call  # type: ignore[method-assign]

    client.set_action_chat("g1", "Pin")
    client.edit_message("g1", "101", "edited")
    client.delete_messages("g1", ["101"], delete_type="Global")
    client.forward_messages("g1", "u2", ["101", "102"])
    client.action_on_message_reaction("g1", "101", "Add", "1")
    client.vote_poll("p1", 0)
    client.search_global_objects("math")
    client.get_object_by_username("school_news")
    client.send_chat_activity("g1", "Typing")

    assert [c[0] for c in calls] == [
        "setActionChat",
        "editMessage",
        "deleteMessages",
        "forwardMessages",
        "actionOnMessageReaction",
        "votePoll",
        "searchGlobalObjects",
        "getObjectByUsername",
        "sendChatActivity",
    ]
    assert calls[0][1] == {"object_guid": "g1", "action": "Pin"}
    assert calls[3][1]["from_object_guid"] == "g1"
    assert calls[3][1]["to_object_guid"] == "u2"
    assert calls[4][1] == {"object_guid": "g1", "message_id": "101", "action": "Add", "reaction_id": "1"}

    # Test 2-part chunked upload (>128 KiB) + sendMessage
    calls.clear()
    upload_headers: list[dict[str, str]] = []
    payload = b"A" * (131072 + 500)
    sample_file = tmp_path / "lesson.pdf"
    sample_file.write_bytes(payload)

    def fake_post(url: str, data=None, headers=None, timeout=None):  # type: ignore[no-untyped-def]
        assert url == "https://shupload2.iranlms.ir/UploadFile.ashx"
        upload_headers.append(dict(headers or {}))
        resp = MagicMock()
        resp.status_code = 200
        if len(upload_headers) == 2:
            resp.json.return_value = {"status": "OK", "status_det": "OK", "data": {"access_hash_rec": "rec999"}}
        else:
            resp.json.return_value = {"status": "OK", "status_det": "OK", "data": {}}
        return resp

    client._http.post = fake_post  # type: ignore[method-assign]
    res = client.send_file_message("g1", sample_file, caption="فایل درس")
    assert len(upload_headers) == 2
    assert upload_headers[0]["part-number"] == "1"
    assert upload_headers[0]["total-part"] == "2"
    assert upload_headers[0]["chunk-size"] == "131072"
    assert upload_headers[1]["part-number"] == "2"
    assert upload_headers[1]["chunk-size"] == "500"
    assert calls[0][0] == "requestSendFile"
    assert calls[1][0] == "sendMessage"
    assert calls[1][1]["file_inline"]["access_hash_rec"] == "rec999"
    assert calls[1][1]["file_inline"]["type"] == "File"
    assert res["message_update"]["message_id"] == "m900"
