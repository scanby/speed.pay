import email

import pytest

from app.domain.email_auth import is_authenticated_sender, resolve_authserv_id
from app.domain.entities import ServerSettings
from app.infrastructure.email_listener import EmailImapService

DOMAINS = ("nequi.com.co", "nequi.com")
PASS = "mx.google.com; dkim=pass header.i=@nequi.com.co header.s=s1; dmarc=pass (p=REJECT dis=NONE) header.from=nequi.com.co"
BODY = "Recibiste $500.000 de Juan Perez en tu Nequi."


def _raw(sender: str, *auth: str) -> bytes:
    headers = "".join(f"Authentication-Results: {a}\r\n" for a in auth)
    return f"{headers}From: {sender}\r\nSubject: Nequi\r\nContent-Type: text/plain\r\n\r\n{BODY}".encode()


def _ok(sender: str, *auth: str) -> bool:
    return is_authenticated_sender(email.message_from_bytes(_raw(sender, *auth)), DOMAINS, "mx.google.com")


def test_genuine_sender_is_accepted() -> None:
    assert _ok("Nequi <notificaciones@nequi.com.co>", PASS)
    assert _ok("n@nequi.com.co", "mx.google.com; dkim=pass header.i=@nequi.com.co")


@pytest.mark.parametrize("sender,auth", [
    ("estafador@gmail.com", ["mx.google.com; dmarc=pass header.from=gmail.com"]),
    ('"pagos@nequi.com.co" <estafador@gmail.com>', ["mx.google.com; dmarc=pass header.from=gmail.com"]),
    ("n@nequi.com.co.estafa.co", ["mx.google.com; dmarc=pass header.from=nequi.com.co.estafa.co"]),
    ("n@falsonequi.com.co", ["mx.google.com; dmarc=pass header.from=falsonequi.com.co"]),
    ("n@nequi.com.co", []),
    ("n@nequi.com.co", ["mx.google.com; dkim=pass header.i=@estafa.co; dmarc=fail header.from=nequi.com.co"]),
    ("n@nequi.com.co", ["mx.google.com; dkim=pass header.i=@estafa.co"]),
    # Resultado inventado por el remitente, debajo del que añadió Gmail
    ("n@nequi.com.co", ["mx.google.com; dmarc=fail header.from=nequi.com.co", PASS]),
    ("n@nequi.com.co", ["mx.estafa.co; dmarc=pass header.from=nequi.com.co"]),
    # Resultado inventado dentro de un comentario o de unas comillas
    ("n@nequi.com.co", ["mx.google.com; spf=fail (x; dmarc=pass header.from=nequi.com.co) smtp.mailfrom=a.co"]),
    ("n@nequi.com.co", ['mx.google.com; spf=fail smtp.mailfrom="x; dmarc=pass header.from=nequi.com.co"']),
])
def test_forged_senders_are_rejected(sender, auth) -> None:
    assert not _ok(sender, *auth)


def test_duplicated_from_header_is_rejected() -> None:
    msg = email.message_from_bytes(b"From: a@gmail.com\r\n" + _raw("n@nequi.com.co", PASS))
    assert not is_authenticated_sender(msg, DOMAINS, "mx.google.com")


class _FakeImap:
    def __init__(self, messages):
        self._messages = messages

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in self._messages)]
        return "OK", [(b"", self._messages[int(args[0])])]

    def logout(self):
        return None


def _settings(host: str) -> ServerSettings:
    return ServerSettings(
        api_token="t", server_port=8000, tts_enabled=False, tts_voice="v", email_enabled=True,
        email_imap_host=host, email_username="u", email_password="p", email_last_uid=1,
    )


def test_listener_only_returns_authenticated_payments(monkeypatch) -> None:
    fake = _FakeImap({
        2: _raw("estafador@gmail.com", "mx.google.com; dmarc=pass header.from=gmail.com"),
        3: _raw("n@nequi.com.co", PASS),
    })
    monkeypatch.setattr(EmailImapService, "_open_ssl_connection", staticmethod(lambda *a: fake))
    items, last_uid = EmailImapService.fetch_new_deposits(_settings("imap.gmail.com"))
    assert [i["uid"] for i in items] == [3]
    assert last_uid == 3


def test_unverifiable_provider_stops_the_channel() -> None:
    assert resolve_authserv_id("imap.otro.com") is None
    assert resolve_authserv_id("imap.otro.com", "mx.otro.com") == "mx.otro.com"
    with pytest.raises(ValueError, match="EMAIL_AUTHSERV_ID"):
        EmailImapService.fetch_new_deposits(_settings("imap.otro.com"))
