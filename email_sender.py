"""SMTP email delivery with STARTTLS, connection verification, retries, and throttling protection."""

from __future__ import annotations

from email.message import Message
import logging
import smtplib
import socket
import ssl
import time
from typing import Callable

from config import CampaignConfig


logger = logging.getLogger("email_campaign")


class EmailSendError(Exception):
    """Base exception for email sending failures."""


class AuthenticationError(EmailSendError):
    """Raised when SMTP authentication fails."""


class ProviderThrottledError(EmailSendError):
    """Raised when the email provider throttles, rate-limits, or rejects the campaign."""


class RecipientDeliveryError(EmailSendError):
    """Raised when delivery fails permanently for an individual recipient."""


_THROTTLE_KEYWORDS = (
    "5.4.5",
    "daily user sending limit",
    "daily sending quota",
    "sending limit exceeded",
    "rate limit",
    "too many messages",
    "too many recipients",
    "throttl",
    "unusual activity",
    "bulk sender",
    "blocked",
)

_TRANSIENT_SMTP_CODES = {421, 450, 451, 452, 454}


def _extract_smtp_details(exc: Exception) -> tuple[int | None, str]:
    """Extract an SMTP status code and human-readable message from an exception."""
    if isinstance(exc, smtplib.SMTPResponseException):
        decoded = (
            exc.smtp_error.decode("utf-8", errors="replace")
            if isinstance(exc.smtp_error, bytes)
            else str(exc.smtp_error)
        )
        return exc.smtp_code, f"SMTP {exc.smtp_code}: {decoded.strip()}"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        parts: list[str] = []
        first_code: int | None = None
        for addr, (code, msg) in exc.recipients.items():
            if first_code is None:
                first_code = code
            text = msg.decode("utf-8", errors="replace") if isinstance(msg, bytes) else str(msg)
            parts.append(f"{addr} -> {code} {text.strip()}")
        return first_code, "; ".join(parts)
    return None, str(exc)


def _is_throttle_or_rejection(code: int | None, message: str) -> bool:
    """Return True if the SMTP response indicates provider rate limiting or campaign rejection."""
    lowered = message.lower()
    if any(keyword in lowered for keyword in _THROTTLE_KEYWORDS):
        return True
    if code == 421:
        return True
    return False


def _is_transient_error(exc: Exception, code: int | None) -> bool:
    """Return True if an exception is likely transient and safe to retry."""
    # Note: in Python, smtplib.SMTPException inherits from OSError, so check SMTP types first.
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)):
        return True
    if code in _TRANSIENT_SMTP_CODES:
        return True
    if not isinstance(exc, smtplib.SMTPException) and isinstance(
        exc, (socket.timeout, TimeoutError, ConnectionError, OSError)
    ):
        return True
    return False


class EmailSender:
    """Handles SMTP connection management, verification, and single-recipient delivery."""

    def __init__(
        self,
        config: CampaignConfig,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._server: smtplib.SMTP | None = None

    def __enter__(self) -> EmailSender:
        if not self.config.dry_run:
            self.connect()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.disconnect()

    def connect(self) -> None:
        """Open an authenticated SMTP connection using STARTTLS."""
        if self.config.dry_run:
            logger.info("Dry-run mode active: skipping live SMTP connection.")
            return

        self.disconnect()
        logger.info(
            "Connecting to SMTP server %s:%s (TLS=%s)...",
            self.config.smtp_server,
            self.config.smtp_port,
            self.config.use_tls,
        )
        try:
            server = smtplib.SMTP(
                host=self.config.smtp_server,
                port=self.config.smtp_port,
                timeout=self.config.smtp_timeout_seconds,
            )
            server.ehlo()
            if self.config.use_tls:
                ssl_context = ssl.create_default_context()
                server.starttls(context=ssl_context)
                server.ehlo()
            server.login(self.config.sender_email, self.config.gmail_app_password)
            self._server = server
            logger.info("SMTP authentication verified for %s.", self.config.sender_email)
        except smtplib.SMTPAuthenticationError as exc:
            _, detail = _extract_smtp_details(exc)
            raise AuthenticationError(
                "SMTP authentication failed. Verify SENDER_EMAIL and GMAIL_APP_PASSWORD "
                f"(must be a 16-character Gmail App Password). Details: {detail}"
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            _, detail = _extract_smtp_details(exc)
            raise EmailSendError(f"Failed to connect to SMTP server: {detail}") from exc

    def disconnect(self) -> None:
        """Gracefully close any active SMTP connection."""
        if self._server is not None:
            try:
                self._server.quit()
            except Exception:
                try:
                    self._server.close()
                except Exception:
                    pass
            finally:
                self._server = None

    def verify_connection(self) -> None:
        """Verify that SMTP server connectivity and authentication succeed."""
        if self.config.dry_run:
            return
        self.connect()

    def _ensure_connected(self) -> smtplib.SMTP:
        """Return an active SMTP connection, reconnecting if needed."""
        if self._server is None:
            self.connect()
        assert self._server is not None
        return self._server

    @staticmethod
    def _validate_single_recipient(message: Message, recipient_email: str) -> None:
        """Enforce privacy guarantees: exactly one To recipient and zero CC/BCC headers."""
        to_headers = message.get_all("To", [])
        if len(to_headers) != 1 or to_headers[0].strip() != recipient_email.strip():
            raise ValueError("Email must have exactly one recipient in the To header.")
        if message.get_all("Cc") or message.get_all("Bcc"):
            raise ValueError("CC and BCC headers are strictly prohibited.")

    def send_email(self, message: Message, recipient_email: str) -> None:
        """Send a single personalized email with retry logic for transient failures.

        Raises:
            AuthenticationError: If SMTP credentials are rejected.
            ProviderThrottledError: If the provider throttles, rate-limits, or hits sending quota.
            RecipientDeliveryError: If delivery permanently fails for this specific recipient.
            EmailSendError: If transient retries are exhausted.
        """
        self._validate_single_recipient(message, recipient_email)

        if self.config.dry_run:
            logger.info("[DRY-RUN] Simulated email to %s (Subject: %s)", recipient_email, message["Subject"])
            return

        max_attempts = self.config.max_retries + 1
        last_error_detail = ""
        last_was_throttle = False

        for attempt in range(1, max_attempts + 1):
            try:
                server = self._ensure_connected()
                # Explicitly pass single-element to_addrs so SMTP envelope also contains 1 recipient.
                server.send_message(
                    message,
                    from_addr=self.config.sender_email,
                    to_addrs=[recipient_email],
                )
                logger.info("Sent email to %s (attempt %d/%d).", recipient_email, attempt, max_attempts)
                return

            except smtplib.SMTPAuthenticationError as exc:
                _, detail = _extract_smtp_details(exc)
                raise AuthenticationError(f"SMTP authentication failed: {detail}") from exc

            except (smtplib.SMTPException, OSError) as exc:
                code, detail = _extract_smtp_details(exc)
                last_error_detail = detail
                is_throttle = _is_throttle_or_rejection(code, detail)
                last_was_throttle = last_was_throttle or is_throttle

                # Immediate halt on explicit daily quota / hard policy rejection
                if is_throttle and code == 550:
                    logger.error("Provider rejected/throttled sending: %s", detail)
                    raise ProviderThrottledError(
                        f"Provider quota or sending policy limit reached: {detail}"
                    ) from exc

                # Reconnect on dropped connections before retrying
                if isinstance(exc, smtplib.SMTPServerDisconnected) or (
                    not isinstance(exc, smtplib.SMTPException)
                    and isinstance(exc, (ConnectionError, OSError))
                ):
                    self.disconnect()

                if _is_transient_error(exc, code) and attempt < max_attempts:
                    wait_seconds = self.config.retry_backoff_seconds * attempt
                    logger.warning(
                        "Transient error sending to %s (attempt %d/%d): %s. Retrying in %.1fs...",
                        recipient_email,
                        attempt,
                        max_attempts,
                        detail,
                        wait_seconds,
                    )
                    self._sleep(wait_seconds)
                    continue

                if is_throttle:
                    logger.error("Provider throttling persisted for %s: %s", recipient_email, detail)
                    raise ProviderThrottledError(
                        f"Provider throttled or rejected the campaign: {detail}"
                    ) from exc

                if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError)) and not _is_transient_error(exc, code):
                    logger.warning("Permanent recipient failure for %s: %s", recipient_email, detail)
                    raise RecipientDeliveryError(detail) from exc

                if attempt < max_attempts:
                    wait_seconds = self.config.retry_backoff_seconds * attempt
                    logger.warning(
                        "Retryable error sending to %s (attempt %d/%d): %s. Retrying in %.1fs...",
                        recipient_email,
                        attempt,
                        max_attempts,
                        detail,
                        wait_seconds,
                    )
                    self._sleep(wait_seconds)
                    continue

                break

        if last_was_throttle:
            raise ProviderThrottledError(
                f"Provider throttled sending after {max_attempts} attempts: {last_error_detail}"
            )
        raise EmailSendError(
            f"Failed after {max_attempts} attempts: {last_error_detail}"
        )
