"""Servidor HTTP da ponte (só stdlib).

Rotas:
- GET  /health            -> {"status": "ok"} (para o healthcheck do Docker)
- GET  /                  -> página de status (QR, verificação, contadores, log)
- GET  /login/screenshot  -> foto do quebra-cabeça (via TikSocket)
- POST /login/code        -> envia o código de verificação ao TikTok
- POST /login/tap         -> arrasta no quebra-cabeça (coordenadas 0 a 1)
- POST /login/qr          -> pede um QR novo
- POST /webhook/chatwoot  -> recebe message_created do Chatwoot

O webhook é autenticado pela assinatura HMAC do Chatwoot:
  X-Chatwoot-Signature: sha256=<HMAC-SHA256(secret, "<timestamp>.<corpo>")>
  X-Chatwoot-Timestamp: <unix>
com tolerância de 5 minutos para o relógio. Sem assinatura válida, 401.

A página de status é protegida por token quando BRIDGE_STATUS_TOKEN está
definido (?token= ou Authorization: Bearer).
"""

import hashlib
import hmac
import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

_SIGNATURE_TOLERANCE_SECONDS = 300


def verify_signature(secret, timestamp_header, signature_header, body):
    """Confere a assinatura HMAC que o Chatwoot manda no webhook."""
    if not timestamp_header or not signature_header:
        return False
    try:
        timestamp = int(timestamp_header)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - timestamp) > _SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _esc(value):
    return html.escape(str(value if value is not None else ""))


class BridgeHTTPServer:
    def __init__(self, config, service):
        self.config = config
        self.service = service

    def build_server(self):
        config = self.config
        service = self.service

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D102 - silencia o log padrão
                pass

            # -- helpers -------------------------------------------------

            def _send(self, status, body, content_type="text/html; charset=utf-8"):
                if isinstance(body, str):
                    body = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status, payload):
                self._send(status, json.dumps(payload), "application/json")

            def _redirect(self, location):
                self.send_response(303)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _read_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _status_token_ok(self):
                token = self.config_status_token
                if not token:
                    return True
                query = parse_qs(urlparse(self.path).query)
                given = (query.get("token") or [""])[0]
                auth = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
                return bool(given and given == token) or bool(auth and auth == token)

            def _token_suffix(self):
                token = self.config_status_token
                return f"?token={token}" if token else ""

            # -- rotas ---------------------------------------------------

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(200, {"status": "ok"})
                    return
                if parsed.path == "/login/screenshot":
                    self._handle_screenshot()
                    return
                if parsed.path == "/":
                    self._handle_status_page()
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self):
                parsed = urlparse(self.path)
                if parsed.path == "/webhook/chatwoot":
                    self._handle_webhook()
                    return
                if parsed.path in ("/login/code", "/login/tap", "/login/qr"):
                    self._handle_login_action(parsed.path)
                    return
                self._send_json(404, {"error": "not_found"})

            # -- página de status ----------------------------------------

            def _handle_status_page(self):
                if not self._status_token_ok():
                    self._send(401, "<h1>Não autorizado</h1><p>Abra a página com o token.</p>")
                    return
                view = service.login_display()
                self._send(200, render_status_page(service, view, self._token_suffix()))

            def _handle_screenshot(self):
                if not self._status_token_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                try:
                    image = service.tiktok.puzzle_screenshot()
                except Exception as exc:  # noqa: BLE001
                    self._send_json(502, {"error": str(exc)})
                    return
                self._send(200, image, "image/jpeg")

            def _handle_login_action(self, path):
                if not self._status_token_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                body = self._read_body()
                form = parse_qs(body.decode("utf-8", "replace"))
                try:
                    if path == "/login/code":
                        code = (form.get("code") or [""])[0].strip()
                        service.tiktok.submit_code(code)
                    elif path == "/login/tap":
                        x = float((form.get("x") or ["0.5"])[0])
                        y = float((form.get("y") or ["0.5"])[0])
                        x2_raw = (form.get("x2") or [""])[0]
                        y2_raw = (form.get("y2") or [""])[0]
                        if x2_raw:
                            service.tiktok.tap(x, y, float(x2_raw), float(y2_raw or "0.5"))
                        else:
                            service.tiktok.tap(x, y)
                    elif path == "/login/qr":
                        service.tiktok.request_qr()
                except Exception as exc:  # noqa: BLE001
                    self._send(502, f"<h1>Erro</h1><p>{_esc(exc)}</p>")
                    return
                self._redirect("/" + self._token_suffix())

            # -- webhook do Chatwoot --------------------------------------

            def _handle_webhook(self):
                body = self._read_body()
                if not verify_signature(
                    config.chatwoot_webhook_secret,
                    self.headers.get("X-Chatwoot-Timestamp"),
                    self.headers.get("X-Chatwoot-Signature"),
                    body,
                ):
                    self._send_json(401, {"error": "invalid_signature"})
                    return
                try:
                    payload = json.loads(body)
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                threading.Thread(
                    target=service.handle_outbound, args=(payload,), daemon=True
                ).start()
                self._send_json(200, {"ok": True})

        Handler.config_status_token = config.bridge_status_token
        server = ThreadingHTTPServer((config.bridge_host, config.bridge_port), Handler)
        server.daemon_threads = True
        return server

    def start(self):
        server = self.build_server()
        self.service.note(
            f"Ponte ouvindo em {self.config.bridge_host}:{self.config.bridge_port}"
        )
        server.serve_forever()


def render_status_page(service, view, token_suffix):
    """Página simples, pensada para abrir no celular (é por ela que o QR é
    escaneado). Sem JavaScript, sem dependência externa."""
    state = _esc(view.get("state") or service.connection)
    status = _esc(view.get("status") or "")
    profile = view.get("profile") or {}
    username = _esc(profile.get("username") or profile.get("nickname") or "")
    qr = view.get("qr") or {}
    prompt = view.get("prompt") or {}
    error = view.get("error")

    if state == "open":
        state_text = "Conectado — o robô está logado no TikTok."
    elif state == "qr":
        state_text = "Aguardando login — escaneie o QR abaixo com o celular."
    elif state == "verify":
        state_text = "Verificação — o TikTok pediu para confirmar que é você."
    elif state == "starting":
        state_text = "Iniciando login..."
    else:
        state_text = f"Estado: {state or service.connection}"

    qr_html = ""
    if qr.get("image"):
        qr_html = (
            '<p>Escaneie com o TikTok no celular: Perfil, ícone de escanear no canto superior.</p>'
            f'<img src="{_esc(qr["image"])}" alt="QR de login do TikTok" style="width:100%;max-width:320px;">'
            '<form method="post" action="/login/qr' + token_suffix + '">'
            '<button type="submit">Gerar outro QR</button></form>'
        )
    elif state == "qr":
        qr_html = (
            '<p>O QR ainda não apareceu. Aguarde alguns segundos e atualize a página.</p>'
            '<form method="post" action="/login/qr' + token_suffix + '">'
            '<button type="submit">Pedir QR</button></form>'
        )

    prompt_html = ""
    if prompt:
        title = _esc(prompt.get("title") or "Verificação do TikTok")
        lines = "".join(f"<li>{_esc(line)}</li>" for line in prompt.get("lines") or [])
        buttons = "".join(
            f"<li>{_esc(button.get('label') or button.get('text') or '')}</li>"
            for button in prompt.get("buttons") or []
        )
        prompt_html = f"<h2>{title}</h2><ul>{lines}</ul>"
        if buttons:
            prompt_html += f"<p>Botões: </p><ul>{buttons}</ul>"
        if prompt.get("needs_code"):
            prompt_html += (
                '<form method="post" action="/login/code' + token_suffix + '">'
                '<label>Código recebido por SMS ou e-mail: '
                '<input name="code" inputmode="numeric" autocomplete="one-time-code"></label> '
                '<button type="submit">Enviar código</button></form>'
            )
        if prompt.get("captcha") or prompt.get("has_screenshot"):
            prompt_html += (
                '<p>Quebra-cabeça: arraste a peça até o buraco. Veja a foto e informe '
                "as coordenadas (0 a 1) de onde a peça está e para onde ela vai.</p>"
                f'<img src="/login/screenshot{token_suffix}" alt="Quebra-cabeça" style="width:100%;max-width:480px;">'
                '<form method="post" action="/login/tap' + token_suffix + '">'
                '<label>De x: <input name="x" value="0.3" size="4"></label> '
                '<label>y: <input name="y" value="0.5" size="4"></label><br>'
                '<label>Para x: <input name="x2" value="0.7" size="4"></label> '
                '<label>y: <input name="y2" value="0.5" size="4"></label> '
                '<button type="submit">Arrastar</button></form>'
            )

    error_html = f'<p style="color:#b91c1c;">Erro: {_esc(error)}</p>' if error else ""
    counters = service.counters
    lines = "".join(f"<li>{_esc(line)}</li>" for line in reversed(service.recent_lines))

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TikTok — ponte para o Chatwoot</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 1em auto; max-width: 640px; padding: 0 1em; line-height: 1.5; }}
button, input {{ font-size: 1rem; padding: 0.5em; margin: 0.25em 0; }}
button {{ cursor: pointer; }}
h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.15rem; }}
ul {{ padding-left: 1.2em; }}
.log {{ background: #f3f4f6; padding: 0.5em; font-size: 0.85rem; }}
</style>
</head>
<body>
<h1>TikTok — ponte para o Chatwoot</h1>
<p><strong>{state_text}</strong>{f" ({status})" if status else ""}</p>
{f"<p>Conta: @{username}</p>" if username else ""}
{error_html}
{qr_html}
{prompt_html}
<h2>Números</h2>
<ul>
<li>DMs recebidas: {counters["dm_recebida"]}</li>
<li>Comentários recebidos: {counters["comentario_recebido"]}</li>
<li>Respostas enviadas: {counters["enviada"]}</li>
<li>Erros: {counters["erro"]}</li>
<li>Última DM: {_esc(service.last_dm_at or "-")}</li>
<li>Último comentário: {_esc(service.last_comment_at or "-")}</li>
<li>Último envio: {_esc(service.last_send_at or "-")}</li>
</ul>
<h2>Últimos eventos</h2>
<ul class="log">{lines or "<li>Nada ainda.</li>"}</ul>
<p><a href="/{token_suffix}">Atualizar</a></p>
</body>
</html>"""
