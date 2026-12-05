"""Account emails (verification, password reset, security notices).

Agent emails to customers go through the email connector (Phase 6). These are the
platform's own emails to its users, so they use a separate, simpler sender:

- log: the email (with its link) is written to the log. For local development only.
- smtp: sent with the standard library over SMTP (STARTTLS optional), in a thread so the
  event loop isn't blocked. Works with any provider or with Mailpit locally.
- memory: kept in `sent`, for tests.

Sending never raises into the request: a failed email is logged, and the user can ask
for a new link. Otherwise "forgot password" would tell an attacker which emails exist.
"""

import asyncio
import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from app.core.config import Settings

logger = logging.getLogger("nexusai.mail")


@dataclass(frozen=True)
class Mail:
    to: str
    subject: str
    text: str


class Mailer(Protocol):
    async def send(self, mail: Mail) -> bool: ...


class LogMailer:
    async def send(self, mail: Mail) -> bool:
        logger.info(
            "email (log backend, not sent)",
            extra={"to": mail.to, "subject": mail.subject, "body": mail.text},
        )
        return True


class MemoryMailer:
    def __init__(self) -> None:
        self.sent: list[Mail] = []

    async def send(self, mail: Mail) -> bool:
        self.sent.append(mail)
        return True


class SmtpMailer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _send_sync(self, mail: Mail) -> None:
        s = self.settings
        message = EmailMessage()
        message["From"] = s.mail_from
        message["To"] = mail.to
        message["Subject"] = mail.subject
        message.set_content(mail.text)
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout_seconds) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            password = s.smtp_password.get_secret_value() if s.smtp_password else ""
            if s.smtp_username and password:
                smtp.login(s.smtp_username, password)
            smtp.send_message(message)

    async def send(self, mail: Mail) -> bool:
        try:
            await asyncio.to_thread(self._send_sync, mail)
        except (OSError, smtplib.SMTPException) as exc:
            logger.error(
                "email sending failed",
                extra={"subject": mail.subject, "error": type(exc).__name__},
            )
            return False
        return True


def build_mailer(settings: Settings) -> Mailer:
    if settings.mail_backend == "smtp":
        return SmtpMailer(settings)
    if settings.mail_backend == "memory":
        return MemoryMailer()
    return LogMailer()


_pending: set[asyncio.Task[bool]] = set()


def send_in_background(mailer: Mailer, mail: Mail) -> None:
    """Send without making the request wait, so response time doesn't depend on whether
    an email was sent (e.g. "forgot password" for an existing vs. unknown address)."""
    task = asyncio.create_task(mailer.send(mail))
    _pending.add(task)  # keep a reference until done
    task.add_done_callback(_pending.discard)
