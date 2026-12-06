"""Personalized email template rendering and MIME message construction."""

from __future__ import annotations

from email.message import Message
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
import re


DEFAULT_SUBJECT = "Welcome to VBIT Tech Coding Round!"

DEFAULT_BODY_TEMPLATE = (
    "Dear {name},\n\n"
    "Welcome to VBIT Tech Coding Round!\n\n"
    "We are excited to have you participate.\n\n"
    "Best of luck!\n\n"
    "Regards,\n"
    "Team VBIT"
)

_CONTROL_CHARS_RE = re.compile(r"[\r\n\t]+")


def sanitize_header_text(value: str) -> str:
    """Remove line breaks and excess whitespace to prevent email header injection."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", value).strip()
    return re.sub(r"\s{2,}", " ", cleaned)


class EmailTemplate:
    """Renders personalized single-recipient email messages."""

    def __init__(
        self,
        subject: str = DEFAULT_SUBJECT,
        body_template: str = DEFAULT_BODY_TEMPLATE,
    ) -> None:
        self.subject = sanitize_header_text(subject)
        self.body_template = body_template

    def render_body(self, name: str) -> str:
        """Render the personalized plain-text email body for a candidate."""
        safe_name = sanitize_header_text(name)
        return self.body_template.format(name=safe_name)

    def build_message(
        self,
        sender_email: str,
        sender_name: str,
        recipient_email: str,
        recipient_name: str,
    ) -> Message:
        """Build a plain-text MIME message with strictly one recipient in the To header.

        Never sets CC or BCC headers, ensuring candidate email addresses are never exposed.
        """
        safe_sender_email = sanitize_header_text(sender_email)
        safe_sender_name = sanitize_header_text(sender_name)
        safe_recipient_email = sanitize_header_text(recipient_email)
        safe_recipient_name = sanitize_header_text(recipient_name)

        body = self.render_body(safe_recipient_name)
        message = MIMEText(body, "plain", "utf-8")
        message["From"] = (
            formataddr((safe_sender_name, safe_sender_email))
            if safe_sender_name
            else safe_sender_email
        )
        # Strictly single recipient in To; no Cc or Bcc headers.
        message["To"] = safe_recipient_email
        message["Subject"] = self.subject
        message["Message-ID"] = make_msgid()

        return message
