import asyncio
import socket
from dataclasses import replace

import pytest

import app.infrastructure.email_listener as listener
import app.main as main
from app.infrastructure.email_listener import EmailImapService, MailboxRead, email_runtime_tracker
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from tests.helpers import T0, Voice, payments

MAIL = (
    b"From: Nequi <n@nequi.com.co>\r\nAuthentication-Results: mx.google.com; dmarc=pass header.from=nequi.com.co\r\n"
    b"Subject: Nequi\r\n\r\nRecibiste $20.000 de Carlos."
)


class Mailbox:
    def __init__(self, mails, broken=(), uidvalidity=b"7"):
        self.mails, self.broken, self.uidvalidity = mails, broken, uidvalidity

    def response(self, _code):
        return "UIDVALIDITY", [self.uidvalidity]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [" ".join(map(str, self.mails)).encode()]
        uid = int(args[0])
        return ("NO", []) if uid in self.broken else ("OK", [(b"", self.mails[uid])])

    def logout(self):
        return None


@pytest.fixture
def cfg(sessions):
    with sessions() as db:
        repo = SqlAlchemyConfigRepository(db)
        return repo.save_settings(
            replace(repo.get_settings(), email_enabled=True, email_username="u", email_password="p", email_last_uid=10)
        )


@pytest.fixture
def mailbox(monkeypatch):
    def use(box):
        monkeypatch.setattr(EmailImapService, "_open_ssl_connection", staticmethod(lambda *_a: box))

    return use


def saved_cursor(sessions):
    with sessions() as db:
        cfg = SqlAlchemyConfigRepository(db).get_settings()
        return cfg.email_last_uid, cfg.email_uidvalidity


def test_first_mail_of_an_empty_mailbox_is_read(cfg, mailbox):
    mailbox(Mailbox({}))
    first = EmailImapService.read_mailbox(replace(cfg, email_last_uid=0))
    mailbox(Mailbox({1: MAIL}))
    second = EmailImapService.read_mailbox(replace(cfg, email_last_uid=first.last_uid))
    assert [i["uid"] for i in second.items] == [1]


def test_failed_download_stops_the_cursor_and_is_shown(cfg, mailbox):
    mailbox(Mailbox({11: MAIL, 12: MAIL, 13: MAIL}, broken={12}))
    read = EmailImapService.read_mailbox(cfg)
    assert ([i["uid"] for i in read.items], read.last_uid) == ([11], 11)
    assert "12" in email_runtime_tracker.take_problem()


def test_deleted_mail_does_not_block_the_channel(cfg, mailbox):
    mailbox(Mailbox({11: None, 12: MAIL}))
    assert EmailImapService.read_mailbox(cfg).last_uid == 12


def test_renumbered_mailbox_restarts_the_cursor(cfg, mailbox):
    mailbox(Mailbox({1: MAIL, 2: MAIL}, uidvalidity=b"8"))
    read = EmailImapService.read_mailbox(replace(cfg, email_uidvalidity="7"))
    assert (read.items, read.last_uid, read.uidvalidity) == ([], 2, "8")
    assert "renumeró" in email_runtime_tracker.take_problem()


def _items(*uids):
    return [
        {"uid": u, "sender_name": f"Persona {u}", "amount_cop": 1000 * u, "raw_notification": f"n{u}", "captured_at": T0}
        for u in uids
    ]


def test_cursor_only_covers_registered_mails(sessions, cfg, monkeypatch):
    original = main.DepositUseCases.ingest_deposit

    async def fails_on_12(self, payload, client_ip):
        if payload.raw_notification == "n12":
            raise OSError("base bloqueada")
        return await original(self, payload, client_ip)

    monkeypatch.setattr(main.DepositUseCases, "ingest_deposit", fails_on_12)
    batch = MailboxRead(_items(11, 12, 13), 15, "7")
    with pytest.raises(OSError):
        asyncio.run(main._ingest_email_batch(cfg, batch, Voice()))
    assert saved_cursor(sessions) == (11, "7")

    monkeypatch.setattr(main.DepositUseCases, "ingest_deposit", original)
    asyncio.run(main._ingest_email_batch(replace(cfg, email_last_uid=11, email_uidvalidity="7"), batch, Voice()))
    assert saved_cursor(sessions) == (15, "7")
    assert len(payments(sessions)) == 3


def test_changing_the_mailbox_while_reading_keeps_the_new_cursor(sessions, cfg):
    with sessions() as db:
        SqlAlchemyConfigRepository(db).save_settings(replace(cfg, email_username="otro", email_last_uid=0))
    with pytest.raises(RuntimeError):
        asyncio.run(main._ingest_email_batch(cfg, MailboxRead([], 50, "7"), Voice()))
    assert saved_cursor(sessions)[0] == 0


class IdleBox(Mailbox):
    capabilities = ("IMAP4REV1", "IDLE")

    def __init__(self, reply, mails=None):
        super().__init__(mails or {})
        self.sock, self._server = socket.socketpair()
        # Un socket TLS informa además de los datos ya descifrados
        self.sock = type("Tls", (), {
            "pending": lambda _s: 0, "recv": self.sock.recv, "fileno": self.sock.fileno, "keep": self.sock,
        })()
        self._reply = reply

    def send(self, data):
        assert data.endswith(b"IDLE\r\n")
        self._server.sendall(self._reply)

    def shutdown(self):
        self._server.close()


def wait(cfg, seconds=1.0):
    return EmailImapService.wait_for_mail(cfg, seconds, lambda: True)


def test_idle_wakes_up_with_a_new_mail(cfg, mailbox):
    mailbox(IdleBox(b"+ idling\r\n* 23 EXISTS\r\n"))
    assert wait(cfg, 30) is True


def test_idle_does_not_miss_a_mail_that_arrived_before(cfg, mailbox):
    mailbox(IdleBox(b"", {11: MAIL}))
    assert wait(cfg, 30) is True


def test_servers_without_idle_are_polled(cfg, mailbox):
    refused = IdleBox(b"NQP1 BAD no\r\n")
    mailbox(refused)
    assert wait(cfg, 30) is False
    refused.capabilities = ("IMAP4REV1",)
    assert wait(cfg, 30) is False


def test_idle_stops_when_the_server_shuts_down(cfg, mailbox):
    mailbox(IdleBox(b"+ idling\r\n"))
    assert EmailImapService.wait_for_mail(cfg, 60, lambda: False) is True
