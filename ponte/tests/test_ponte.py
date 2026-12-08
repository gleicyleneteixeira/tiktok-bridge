"""Testes da ponte TikTok <-> Chatwoot (só stdlib, sem rede externa).

Roda com:  python3 -m unittest discover -s tests -v   (dentro de ponte/)

O teste de fumaça (TestSmoke) sobe um TikSocket falso e um Chatwoot falso
em localhost e prova a ida e a volta completas: DM chegando pelo SSE e
resposta saindo pelo webhook assinado.
"""

import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.chatwoot import ChatwootClient, encode_multipart  # noqa: E402
from app.config import Config  # noqa: E402
from app.server import BridgeHTTPServer, verify_signature  # noqa: E402
from app.service import BridgeService  # noqa: E402
from app.store import Store  # noqa: E402
from app.tiksocket_client import parse_sse_lines  # noqa: E402


def _test_config(**overrides):
    values = {
        "TIKSOCKET_TOKEN": "token-teste",
        "CHATWOOT_URL": "http://127.0.0.1:9",
        "CHATWOOT_INBOX_IDENTIFIER": "TESTE",
        "CHATWOOT_WEBHOOK_SECRET": "segredo-teste",
        "BRIDGE_DATA_DIR": tempfile.mkdtemp(),
        "COMMENT_POLL_SECONDS": "300",
    }
    values.update(overrides)
    return Config(values)


def _service(**overrides):
    config = _test_config(**overrides)
    store = Store(config.sqlite_path)
    tiktok = mock.MagicMock()
    chatwoot = mock.MagicMock()
    service = BridgeService(config, store, tiktok, chatwoot)
    service.tiktok = tiktok
    service.chatwoot = chatwoot
    return service, store, tiktok, chatwoot


class TestVerifySignature(unittest.TestCase):
    def test_assinatura_valida(self):
        secret = "segredo"
        body = b'{"event":"message_created"}'
        ts = str(int(time.time()))
        signature = "sha256=" + hmac.new(
            secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertTrue(verify_signature(secret, ts, signature, body))

    def test_segredo_errado(self):
        body = b'{"event":"message_created"}'
        ts = str(int(time.time()))
        signature = "sha256=" + hmac.new(
            b"outro", f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertFalse(verify_signature("segredo", ts, signature, body))

    def test_timestamp_velho(self):
        secret = "segredo"
        body = b"{}"
        ts = str(int(time.time()) - 3600)
        signature = "sha256=" + hmac.new(
            secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertFalse(verify_signature(secret, ts, signature, body))

    def test_sem_cabecalhos(self):
        self.assertFalse(verify_signature("segredo", None, None, b"{}"))


class TestParseSSE(unittest.TestCase):
    def test_envelope_com_evento(self):
        lines = [
            b": connected",
            b"",
            b'data: {"account": "default", "event": "messages.upsert", "data": {"chat": {"id": "1"}}}',
            b"",
            b": ping",
            b"",
        ]
        events = list(parse_sse_lines(lines))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "messages.upsert")
        self.assertEqual(events[0][1], {"chat": {"id": "1"}})

    def test_json_invalido_nao_quebra(self):
        events = list(parse_sse_lines([b"data: nao-json", b""]))
        self.assertEqual(events[0][0], "message")
        self.assertIn("_raw", events[0][1])


class TestOutbound(unittest.TestCase):
    def test_dm_de_saida_envia_texto(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 42,
                "content": "Olá, tudo bem?",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
        )
        tiktok.send_message.assert_called_once_with(
            "0:1:2:3", "Olá, tudo bem?", client_id="chatwoot-42"
        )

    def test_nota_privada_nao_envia(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": True,
                "id": 1,
                "content": "nota interna",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
        )
        tiktok.send_message.assert_not_called()

    def test_mensagem_de_entrada_nao_envia(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "incoming",
                "private": False,
                "id": 1,
                "content": "oi",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
        )
        tiktok.send_message.assert_not_called()

    def test_comentario_ate_150_envia(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 5,
                "content": "Obrigada pelo comentário!",
                "conversation": {
                    "id": 9,
                    "custom_attributes": {
                        "tiktok_tipo": "comentario",
                        "tiktok_post_id": "123",
                        "tiktok_comment_id": "456",
                    },
                },
            }
        )
        tiktok.reply_comment.assert_called_once_with("123", "456", "Obrigada pelo comentário!")

    def test_comentario_maior_que_150_nao_envia_e_avisa(self):
        service, _, tiktok, chatwoot = _service()
        service.store.save_display_map(9, "tiktok-user-maria")
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 5,
                "content": "x" * 151,
                "conversation": {
                    "id": 9,
                    "custom_attributes": {
                        "tiktok_tipo": "comentario",
                        "tiktok_post_id": "123",
                        "tiktok_comment_id": "456",
                    },
                },
            }
        )
        tiktok.reply_comment.assert_not_called()
        chatwoot.create_message.assert_called_once()
        args = chatwoot.create_message.call_args
        self.assertIn("150 caracteres", args[0][2])


class TestMultipart(unittest.TestCase):
    def test_anexo_vai_no_corpo(self):
        body, content_type = encode_multipart(
            [("content", "oi"), ("echo_id", "abc")],
            [("attachments[]", "imagem.jpg", "image/jpeg", b"\xff\xd8\xff")],
        )
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="attachments[]"; filename="imagem.jpg"', body)
        self.assertIn(b"\xff\xd8\xff", body)
        self.assertIn(b'name="content"\r\n\r\noi\r\n', body)


class TestEnsureConversation(unittest.TestCase):
    def test_reusa_conversa_aberta(self):
        client = ChatwootClient("http://x", "T")
        with mock.patch.object(
            client, "list_conversations", return_value=[{"id": 5, "status": "resolved"}, {"id": 7, "status": "open"}]
        ), mock.patch.object(client, "create_conversation") as create:
            self.assertEqual(client.ensure_conversation("s1"), 7)
            create.assert_not_called()

    def test_cria_quando_nao_ha_aberta(self):
        client = ChatwootClient("http://x", "T")
        with mock.patch.object(client, "list_conversations", return_value=[]), mock.patch.object(
            client, "create_conversation", return_value={"id": 9}
        ) as create:
            self.assertEqual(client.ensure_conversation("s1", {"a": "b"}), 9)
            create.assert_called_once()


# ---------------------------------------------------------------------------
# Teste de fumaça com TikSocket e Chatwoot falsos em localhost
# ---------------------------------------------------------------------------


def _free_port():
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _StubState:
    def __init__(self):
        self.chatwoot_calls = []
        self.tiksocket_sends = []
        self.lock = threading.Lock()


def _make_stub_tiksocket(state, chatwoot_port_holder):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._json({"ok": True})
            elif parsed.path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                event = {
                    "account": "default",
                    "event": "messages.upsert",
                    "data": {
                        "chat": {"id": "0:1:2:3", "name": "Maria", "unread": True, "avatar": ""},
                        "messages": [
                            {
                                "id": "m100",
                                "chat_id": "0:1:2:3",
                                "kind": "text",
                                "text": "Oi, quero saber do curso",
                                "from_me": False,
                            }
                        ],
                    },
                }
                self.wfile.write(b": connected\n\n")
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
                time.sleep(1.5)
            elif parsed.path == "/api/accounts/default/chats":
                self._json({"chats": [{"id": "0:1:2:3", "name": "Maria", "unread": False, "avatar": ""}]})
            elif parsed.path.endswith("/messages"):
                self._json({"messages": []})
            elif parsed.path == "/api/accounts/default/login":
                self._json({"state": "open", "status": "open", "profile": {"username": "nexia"}})
            elif parsed.path == "/api/accounts/default/notifications":
                self._json({"notifications": []})
            elif parsed.path == "/api/accounts/default/me":
                self._json({"connected": True, "profile": {"username": "nexia"}})
            elif "/users/nexia/posts" in parsed.path:
                self._json({"posts": []})
            else:
                self._json({"error": "not_found"}, status=404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if self.path.endswith("/messages"):
                with state.lock:
                    state.tiksocket_sends.append(json.loads(body))
                self._json({"id": "sent1", "pending": False, "repeated": False})
            else:
                self._json({"ok": True})

    return Handler


def _make_stub_chatwoot(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.endswith("/conversations"):
                self._json([])
            else:
                self._json({"error": "not_found"}, status=404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            path = unquote(urlparse(self.path).path)
            with state.lock:
                state.chatwoot_calls.append((path, body))
            if path.endswith("/contacts"):
                self._json({"source_id": "x"})
            elif path.endswith("/conversations"):
                self._json({"id": 7, "status": "open"})
            elif path.endswith("/messages"):
                self._json({"id": 99})
            else:
                self._json({"ok": True})

    return Handler


def _wait_until(predicate, timeout=8.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class TestSmoke(unittest.TestCase):
    def test_ida_e_volta(self):
        state = _StubState()
        tiktok_port = _free_port()
        chatwoot_port = _free_port()
        bridge_port = _free_port()

        tiktok_server = ThreadingHTTPServer(
            ("127.0.0.1", tiktok_port), _make_stub_tiksocket(state, None)
        )
        chatwoot_server = ThreadingHTTPServer(
            ("127.0.0.1", chatwoot_port), _make_stub_chatwoot(state)
        )
        threading.Thread(target=tiktok_server.serve_forever, daemon=True).start()
        threading.Thread(target=chatwoot_server.serve_forever, daemon=True).start()

        config = _test_config(
            TIKSOCKET_URL=f"http://127.0.0.1:{tiktok_port}",
            CHATWOOT_URL=f"http://127.0.0.1:{chatwoot_port}",
            BRIDGE_HOST="127.0.0.1",
            BRIDGE_PORT=str(bridge_port),
            COMMENT_POLL_SECONDS="3600",
        )
        store = Store(config.sqlite_path)
        from app.chatwoot import ChatwootClient
        from app.tiksocket_client import TikSocketClient

        tiktok = TikSocketClient(config.tiksocket_url, config.tiksocket_token, config.tiktok_account)
        chatwoot = ChatwootClient(config.chatwoot_url, config.chatwoot_inbox_identifier)
        service = BridgeService(config, store, tiktok, chatwoot)
        http_server = BridgeHTTPServer(config, service).build_server()
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        threading.Thread(target=service.sse_loop, daemon=True).start()
        threading.Thread(target=service.comment_loop, daemon=True).start()
        try:
            # IDA: a DM do stub precisa chegar no Chatwoot falso.
            delivered = _wait_until(
                lambda: any(
                    call[0].endswith("/messages") and b"Oi, quero saber do curso" in call[1]
                    for call in state.chatwoot_calls
                ),
                timeout=10,
            )
            self.assertTrue(delivered, f"DM não chegou no Chatwoot: {state.chatwoot_calls}")
            self.assertTrue(store.was_delivered("dm", "m100"))

            # VOLTA: webhook assinado do Chatwoot precisa enviar no TikTok falso.
            payload = {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 55,
                "content": "Olá Maria, o curso está aberto!",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
            body = json.dumps(payload).encode()
            ts = str(int(time.time()))
            signature = "sha256=" + hmac.new(
                b"segredo-teste", f"{ts}.".encode() + body, hashlib.sha256
            ).hexdigest()
            import urllib.request

            req = urllib.request.Request(
                f"http://127.0.0.1:{bridge_port}/webhook/chatwoot",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Chatwoot-Timestamp": ts,
                    "X-Chatwoot-Signature": signature,
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            sent = _wait_until(
                lambda: any(
                    send.get("text") == "Olá Maria, o curso está aberto!"
                    and send.get("client_id") == "chatwoot-55"
                    for send in state.tiksocket_sends
                ),
                timeout=5,
            )
            self.assertTrue(sent, f"Resposta não chegou no TikTok: {state.tiksocket_sends}")

            # Webhook sem assinatura tem que ser recusado.
            bad = urllib.request.Request(
                f"http://127.0.0.1:{bridge_port}/webhook/chatwoot",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(Exception):
                urllib.request.urlopen(bad, timeout=5)

            # Health e página de status respondem.
            with urllib.request.urlopen(
                f"http://127.0.0.1:{bridge_port}/health", timeout=5
            ) as resp:
                self.assertEqual(json.loads(resp.read()), {"status": "ok"})
            with urllib.request.urlopen(
                f"http://127.0.0.1:{bridge_port}/", timeout=5
            ) as resp:
                page = resp.read().decode()
                self.assertIn("TikTok", page)
                self.assertIn("Conectado", page)
        finally:
            service.stop()
            http_server.shutdown()
            http_server.server_close()
            tiktok_server.shutdown()
            tiktok_server.server_close()
            chatwoot_server.shutdown()
            chatwoot_server.server_close()


if __name__ == "__main__":
    unittest.main()
