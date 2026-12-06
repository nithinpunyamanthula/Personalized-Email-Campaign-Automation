# Personalized Email Campaign Automation — Complete Technical Interview Study Guide

> [!NOTE]
> **Implementation Scope vs. Original Goals:** Every explanation below is grounded strictly in the actual source files inside `personalized_email_campaign/`.
> - **Implemented:** Local `.csv` and `.xlsx` ingestion, email/name/duplicate/status validation, `{name}` plain-text MIME personalization (`MIMEText` typed as `email.message.Message`), Gmail SMTP `STARTTLS` authentication, single-recipient enforcement, dry-run simulation isolation, atomic CSV resume logging, rotating-safe file logging, retry with linear backoff, throttling/quota detection, and 14 `unittest` unit/integration tests.
> - **Not Implemented (Proposed Future Extensions):** Google Sheets API integration, `pandas`, HTML email templates/attachments, `EmailMessage` class (the code uses `MIMEText` returning `email.message.Message`), and async/multi-threaded sending.

---

## PART 1: PROJECT ARCHITECTURE

### End-to-End Architecture Summary

1. **Application Startup ([main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py))**:
   - Python executes `main()` via `if __name__ == "__main__": raise SystemExit(main())`.
   - `parse_args()` parses CLI flags (`--live`, `--dry-run`, `--yes`, `--csv`, `--delay`, `--limit`).
   - `load_config()` in [config.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/config.py) loads `.env` via `python-dotenv`, merges environment variables and CLI overrides, and returns an immutable `CampaignConfig` dataclass (with `dry_run=True` by default).
   - `run_campaign()` initializes `logging.FileHandler` (`logs/campaign.log`) via `setup_logging()` and guarantees handle cleanup in a `finally:` block via `teardown_logging()`.

2. **Candidate Data Ingestion & Validation ([csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py))**:
   - `load_candidates()` delegates to `_read_input_rows()`, which reads `.csv` via `csv.DictReader` or `.xlsx` via `_read_xlsx_rows()` (built-in `zipfile` + `xml.etree.ElementTree`).
   - Verifies all 5 `REQUIRED_COLUMNS`: `candidate_id`, `name`, `email`, `company_or_event`, `email_status`.
   - Validates each row for non-empty `candidate_id`/`name`/`email`, valid email syntax (`is_valid_email()`), authorized `email_status` (skipping `UNSUBSCRIBED`, `OPT_OUT`, etc.), and case-insensitive email uniqueness (`seen_emails`).
   - Returns `LoadedCandidates` splitting rows into `all_candidates`, `valid_candidates`, and `invalid_candidates`.

3. **Resume State & Tracking Initialization ([csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py))**:
   - Dry-run writes to `logs/dry_run_campaign_log.csv` without mutating the live resume log.
   - Live mode reads `logs/email_campaign_log.csv` via `CampaignLogStore.load_existing()`, collects already-`SENT` `candidate_id`s and lowercased emails, and runs `initialize_candidates()` to mark invalid rows `SKIPPED`, keep prior `SENT` rows intact, and mark remaining valid rows `PENDING`.
   - `_execute_campaign()` filters out already-`SENT` candidates and optionally slices by `effective_limit` (`--limit` or `BATCH_SIZE`; default `0` = all pending candidates in the CSV).

4. **Safety Gate & SMTP Authentication ([main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py), [email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py))**:
   - In live mode, `config.validate_for_live_send()` verifies credentials exist and aren't placeholders, then `confirm_live_campaign()` requires the user to type `YES` (unless `--yes` is passed).
   - `with EmailSender(config) as sender:` opens an `smtplib.SMTP(host, port, timeout)` connection, upgrades to TLS via `starttls(context=ssl.create_default_context())`, and calls `server.login(sender_email, gmail_app_password)`.

5. **Email Generation & Individual Transmission ([email_template.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_template.py), [email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py))**:
   - For each eligible candidate, `EmailTemplate.build_message()` sanitizes header inputs (`sanitize_header_text()`), formats `Dear {name}, ...`, creates a UTF-8 `MIMEText` object, sets `From`, a single `To`, `Subject`, and `Message-ID`, with **no `Cc` and no `Bcc`**.
   - `EmailSender.send_email()` asserts single-recipient invariants (`_validate_single_recipient()`), transmits via `server.send_message(message, from_addr=..., to_addrs=[recipient_email])`, retries transient errors with linear backoff, skips permanent single-recipient failures (`RecipientDeliveryError`), and halts immediately on `AuthenticationError` or `ProviderThrottledError`.

6. **Atomic Result Storage & Final Report ([csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py), [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py))**:
   - After every attempt, `log_store.record_attempt()` updates in-memory state and calls `flush()`, which writes to a temporary file in `logs/`, calls `os.fsync()`, and atomically replaces the log CSV via `os.replace()`.
   - Finally, `_print_final_report()` totals `Successfully Sent`, `Failed`, `Skipped`, and `Remaining` from `log_store`.

### Complete Execution Flow Diagram

```mermaid
flowchart TD
    A["CLI: python main.py"] --> B["parse_args() + load_config()"]
    B --> C{"dry_run == False?"}
    C -- Yes --> D["validate_for_live_send()"]
    C -- No --> E["load_candidates(input_csv_path)"]
    D --> E
    E --> F["Validate columns, fields, email regex, status, duplicates"]
    F --> G["CampaignLogStore: load_existing() if live + initialize_candidates()"]
    G --> H["Filter out SENT rows + apply effective_limit"]
    H --> I{"Eligible rows > 0?"}
    I -- No --> R["_print_final_report()"]
    I -- Yes --> J{"Live mode and not --yes?"}
    J -- Yes --> K["confirm_live_campaign(): prompt YES"]
    K -- Cancelled --> Z["Exit 0"]
    K -- Confirmed --> L["EmailSender.__enter__() -> connect() + STARTTLS + login()"]
    J -- No --> L
    L --> M["Loop candidate: EmailTemplate.build_message()"]
    M --> N["EmailSender.send_email()"]
    N -- Success --> O["record_attempt(SENT) -> atomic flush()"]
    N -- RecipientDeliveryError / EmailSendError --> P["record_attempt(FAILED) -> atomic flush()"]
    N -- AuthenticationError / ProviderThrottledError --> Q["record_attempt(FAILED) -> break loop"]
    O --> S{"More candidates?"}
    P --> S
    S -- Yes --> T["time.sleep(delay)"] --> M
    S -- No --> R
    Q --> R
    R --> U["teardown_logging() -> Exit code"]
```

---

## PART 2: EXPLAIN EVERY PYTHON FILE

The project contains **6 Python files**: [config.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/config.py), [csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py), [email_template.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_template.py), [email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py), [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py), and [test_campaign.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/tests/test_campaign.py).

---

### File 1: `config.py`

1. **File name**: [config.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/config.py) (160 lines)
2. **Main responsibility**: Loads `.env` and OS environment variables, parses typed configuration values, resolves relative file paths, applies CLI overrides, and validates live SMTP credentials.
3. **Why required**: Centralizes configuration so credentials and operational defaults (`DRY_RUN=true`, SMTP host/port, delays, retries) are never scattered or hardcoded across modules.
4. **Libraries imported**: `from __future__ import annotations`, `os`, `from dataclasses import dataclass`, `from pathlib import Path`, `from dotenv import load_dotenv`.
5. **Purpose of every import**:
   - `annotations`: Enables PEP 563 postponed evaluation of type hints (`str | None` on Python 3.10+ cleanly).
   - `os`: Reads environment variables via `os.getenv(...)`.
   - `dataclass`: Builds the immutable `CampaignConfig` value object (`@dataclass(frozen=True)`).
   - `Path`: Cross-platform Windows/POSIX path resolution (`BASE_DIR = Path(__file__).resolve().parent`).
   - `load_dotenv`: Loads `KEY=VALUE` pairs from `.env` into `os.environ`.
6. **Classes & functions defined**:
   - `_parse_bool(value, default)`, `_parse_int(value, default, name)`, `_parse_float(value, default, name)`, `_resolve_path(raw_path, default_rel_path)`
   - `CampaignConfig` (frozen dataclass) with method `validate_for_live_send(self) -> None`
   - `load_config(env_path=None, dry_run_override=None, input_csv_override=None, send_delay_override=None) -> CampaignConfig`
7. **Function parameters**: `env_path: Path | None`, `dry_run_override: bool | None`, `input_csv_override: Path | None`, `send_delay_override: float | None`.
8. **Return values**: Helpers return `bool`, `int`, `float`, `Path`; `validate_for_live_send()` returns `None` (raises `ValueError` on failure); `load_config()` returns `CampaignConfig`.
9. **Important variables**: `BASE_DIR`, `target_env`, `dry_run`, `send_delay`, `input_csv_path`, `errors` inside `validate_for_live_send()`.
10. **Execution flow**: `load_config()` resolves `.env`, calls `load_dotenv(..., override=False)` (so real OS env vars win over `.env`), parses each setting with safe defaults, applies CLI overrides, and returns `CampaignConfig`. Notice line 143 strips spaces from `GMAIL_APP_PASSWORD` (`.replace(" ", "").strip()`) because Google displays App Passwords in 4-character spaced groups.
11. **Communication with other files**: Imported by [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py) (`load_config`, `CampaignConfig`) and [email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py) (`CampaignConfig`).
12. **Real-world example**: User runs `python main.py --live --delay 2.0`. `load_config()` reads `SENDER_EMAIL` and `GMAIL_APP_PASSWORD` from `.env`, overrides `dry_run=False` and `send_delay_seconds=2.0`, and later `config.validate_for_live_send()` blocks execution if `GMAIL_APP_PASSWORD` is still blank or placeholder text.
13. **Possible errors & handling**: Invalid numeric env vars (e.g., `SMTP_PORT=abc`) raise `ValueError` with the exact config key name; negative CLI delay raises `ValueError`; missing/placeholder live credentials raise a combined `ValueError` listing all invalid fields.

---

### File 2: `csv_handler.py`

1. **File name**: [csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py) (463 lines)
2. **Main responsibility**: Reads candidate lists from `.csv` or `.xlsx`, validates every record, detects duplicates, and manages atomic crash-safe CSV campaign tracking logs.
3. **Why required**: Separates data validation and persistence from SMTP transport so invalid recipients never reach SMTP and interrupted runs can resume without duplicate emails.
4. **Libraries imported**: `annotations`, `csv`, `dataclass`, `datetime`/`timezone`, `os`, `Path`, `re`, `tempfile`, `Iterable`, `xml.etree.ElementTree as ET`, `zipfile`.
5. **Purpose of every import**:
   - `csv`: Reads input CSVs (`DictReader`) and writes log CSVs (`DictWriter`).
   - `dataclass`: Defines `Candidate`, `CampaignLogEntry`, `LoadedCandidates`.
   - `datetime, timezone`: Generates UTC ISO-8601 `sent_timestamp` (`2026-12-05T17:04:00Z`).
   - `os`: `os.fdopen`, `os.fsync`, and atomic `os.replace` during `flush()`.
   - `Path`: File existence checks and paths.
   - `re`: `_EMAIL_REGEX` syntax check.
   - `tempfile`: `tempfile.mkstemp` creates temp log file in the same directory as target log.
   - `xml.etree.ElementTree`, `zipfile`: Parses `.xlsx` (`xl/sharedStrings.xml` + `xl/worksheets/sheet1.xml`) with zero external dependencies.
6. **Classes & functions defined**:
   - Functions: `is_valid_email(email)`, `utc_timestamp_iso()`, `_xlsx_col_index(cell_ref)`, `_read_xlsx_rows(xlsx_path)`, `_read_input_rows(input_path)`, `load_candidates(csv_path)`.
   - Dataclasses: `Candidate`, `CampaignLogEntry`, `LoadedCandidates`.
   - Class: `CampaignLogStore` with `load_existing()`, `initialize_candidates(candidates)`, `is_already_sent(candidate)`, `record_attempt(candidate, status, error_message="", sent_timestamp="")`, `get_entry(candidate)`, `flush()`, `_make_key(candidate_id, email)`.
7. **Function parameters**: `load_candidates(csv_path: Path)`, `is_valid_email(email: str)`, `CampaignLogStore.__init__(log_path: Path)`, `record_attempt(candidate: Candidate, status: str, error_message: str = "", sent_timestamp: str = "")`.
8. **Return values**: `is_valid_email -> bool`, `load_candidates -> LoadedCandidates`, `is_already_sent -> bool`, `get_entry -> CampaignLogEntry | None`, `flush -> None`.
9. **Important variables**: Constants `REQUIRED_COLUMNS`, `LOG_COLUMNS`, `STATUS_PENDING/SENT/FAILED/SKIPPED`, `UNAUTHORIZED_INPUT_STATUSES`, `_EMAIL_REGEX`; instance dicts/sets `_entries`, `_sent_emails`, `_sent_candidate_ids`, `seen_emails`.
10. **Execution flow**: `load_candidates()` parses rows via `_read_input_rows()`, validates required headers, skips blank rows, checks missing fields, regex format, opt-out statuses, and case-insensitive duplicates. `CampaignLogStore` loads prior `SENT` keys, initializes all rows, and on every `record_attempt()` writes a full temp CSV, `fsync()`s, and atomically swaps via `os.replace()`.
11. **Communication with other files**: Imported by [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py) and [test_campaign.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/tests/test_campaign.py).
12. **Real-world example**: Row 1 has `nithinpunyamanthula@gmail.com` (`PENDING`); Row 2 repeats the same email in uppercase (`NITHINPUNYAMANTHULA@GMAIL.COM`). Row 2 is flagged `is_valid=False` (`Duplicate email address (first seen on 1)`), logged as `SKIPPED`, and never emailed.
13. **Possible errors & handling**: Missing file raises `FileNotFoundError`; empty file or missing required columns raises `ValueError`; failed `flush()` unlinks the temp file in `except:` before re-raising so the existing log CSV stays uncorrupted.

---

### File 3: `email_template.py`

1. **File name**: [email_template.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_template.py) (75 lines)
2. **Main responsibility**: Sanitizes header text, personalizes the plain-text email body with `{name}`, and builds a single-recipient MIME message.
3. **Why required**: Isolates message formatting and privacy/security rules (no CC/BCC, CRLF header injection prevention) from CSV parsing and SMTP networking.
4. **Libraries imported**: `annotations`, `from email.message import Message`, `from email.mime.text import MIMEText`, `from email.utils import formataddr, make_msgid`, `re`.
5. **Purpose of every import**:
   - `Message`: Return type annotation for `build_message()`.
   - `MIMEText`: Constructs the UTF-8 `text/plain` MIME email object (a subclass of `Message`).
   - `formataddr`: Properly formats `"Team VBIT <sender@gmail.com>"`.
   - `make_msgid`: Generates a unique RFC-compliant `Message-ID` header per email.
   - `re`: Collapses `\r`, `\n`, `\t`, and repeated spaces in `sanitize_header_text()`.
6. **Classes & functions defined**:
   - `sanitize_header_text(value: str) -> str`
   - `EmailTemplate` with `__init__(subject=DEFAULT_SUBJECT, body_template=DEFAULT_BODY_TEMPLATE)`, `render_body(name: str) -> str`, `build_message(sender_email, sender_name, recipient_email, recipient_name) -> Message`.
7. **Function parameters & Return values**: `build_message` accepts 4 strings (`sender_email`, `sender_name`, `recipient_email`, `recipient_name`) and returns `email.message.Message` (`MIMEText` instance).
8. **Important variables**: `DEFAULT_SUBJECT`, `DEFAULT_BODY_TEMPLATE`, `_CONTROL_CHARS_RE`.
9. **Execution flow**: `build_message()` runs `sanitize_header_text()` on all 4 inputs, calls `render_body()` (`body_template.format(name=safe_name)`), instantiates `MIMEText(body, "plain", "utf-8")`, sets `From`, single `To`, `Subject`, and `Message-ID`.
10. **Communication with other files**: Imported by [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py) (`EmailTemplate`). Its returned `Message` is passed directly to `EmailSender.send_email()` in [email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py).
11. **Real-world example**: If a candidate's CSV name contains `"Aarav\r\nBcc: attacker@evil.com"`, `sanitize_header_text()` strips `\r\n` into spaces so no extra headers can be injected, and `To` holds only that candidate's address.
12. **Possible errors & handling**: Malformed templates missing `{name}` or extra unescaped braces would raise `KeyError`/`ValueError`; header injection characters are stripped proactively.

---

### File 4: `email_sender.py`

1. **File name**: [email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py) (288 lines)
2. **Main responsibility**: Manages Gmail SMTP connections over `STARTTLS`, verifies authentication, enforces single-recipient delivery, retries transient errors, and detects provider throttling/quotas.
3. **Why required**: Encapsulates all network/SMTP protocol complexities and error classification so `main.py` stays clean and testable.
4. **Libraries imported**: `annotations`, `Message`, `logging`, `smtplib`, `socket`, `ssl`, `time`, `Callable`, `CampaignConfig`.
5. **Purpose of every import**:
   - `smtplib`: Implements the SMTP client (`smtplib.SMTP`, `starttls`, `login`, `send_message`, SMTP exception hierarchy).
   - `ssl`: `ssl.create_default_context()` validates server TLS certificates during `STARTTLS`.
   - `socket`: Catches `socket.timeout` as a transient network error.
   - `time` & `Callable`: Default `time.sleep` for retry backoff, injectable in unit tests (`sleep_fn=lambda _: None`).
   - `logging`: Logs connection, retries, and failures to `"email_campaign"` logger.
6. **Classes & functions defined**:
   - Exceptions: `EmailSendError`, `AuthenticationError`, `ProviderThrottledError`, `RecipientDeliveryError`.
   - Helpers: `_extract_smtp_details(exc)`, `_is_throttle_or_rejection(code, message)`, `_is_transient_error(exc, code)`.
   - Class `EmailSender`: `__init__(config, sleep_fn=time.sleep)`, `__enter__()`, `__exit__()`, `connect()`, `disconnect()`, `verify_connection()`, `_ensure_connected()`, `_validate_single_recipient(message, recipient_email)`, `send_email(message, recipient_email)`.
7. **Function parameters & Return values**: `send_email(message: Message, recipient_email: str) -> None`; `connect() -> None`; `disconnect() -> None`.
8. **Important variables**: `_THROTTLE_KEYWORDS`, `_TRANSIENT_SMTP_CODES = {421, 450, 451, 452, 454}`, `self._server`, `max_attempts = self.config.max_retries + 1`, `wait_seconds = self.config.retry_backoff_seconds * attempt`.
9. **Execution flow**:
   - Context manager `__enter__()` calls `connect()` (skipped in dry-run).
   - `send_email()` validates single `To` & zero `Cc`/`Bcc` first, returns immediately if `dry_run=True`, otherwise loops `attempt` `1..max_attempts`:
     - Calls `_ensure_connected()` and `server.send_message(message, from_addr=..., to_addrs=[recipient_email])`.
     - `SMTPAuthenticationError` -> raises `AuthenticationError` immediately.
     - `550` + throttle/quota keyword (e.g., `5.4.5 Daily user sending limit`) -> raises `ProviderThrottledError` immediately.
     - `SMTPServerDisconnected` or non-SMTP `OSError` -> disconnects so next attempt reconnects.
     - Transient error (`421`, `450`, `451`, `452`, `454`, disconnect, timeout) -> sleeps `retry_backoff_seconds * attempt` and retries.
     - Permanent single-recipient error (`SMTPRecipientsRefused` e.g. `550 5.1.1 User unknown`, non-quota `SMTPDataError`) -> raises `RecipientDeliveryError` immediately without wasting retries.
10. **Communication with other files**: Uses `CampaignConfig` from [config.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/config.py); receives `Message` from [email_template.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_template.py); called by [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py).
11. **Real-world example**: Candidate 2 hits `SMTP 450 Temporary busy`. `EmailSender` waits `5.0s`, retries on the existing connection, succeeds on attempt 2, and returns cleanly. If Candidate 10 hit `550 5.4.5 Daily user sending limit exceeded`, it immediately raises `ProviderThrottledError` to halt the campaign.
12. **Possible errors & handling**: Notably guards against Python's `SMTPException` inheriting from `OSError` (line 90: `not isinstance(exc, smtplib.SMTPException)`) so `550 5.1.1` is never misclassified as a transient OS socket error.

---

### File 5: `main.py`

1. **File name**: [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py) (378 lines)
2. **Main responsibility**: CLI entry point, logging lifecycle, interactive live-run confirmation, sequential campaign loop with delay, error/interrupt handling, and final console report.
3. **Why required**: Coordinates all modules (`config`, `csv_handler`, `email_template`, `email_sender`) into a single runnable application.
4. **Libraries imported**: `annotations`, `argparse`, `logging`, `Path`, `sys`, `time`, `Sequence`, plus project modules `config`, `csv_handler`, `email_sender`, `email_template`.
5. **Purpose of every import**: `argparse` parses CLI flags; `logging` writes `logs/campaign.log`; `sys` writes errors to `sys.stderr`; `time` sleeps `send_delay_seconds` between sends; `Sequence` types `argv`.
6. **Functions defined**: `setup_logging(app_log_path)`, `teardown_logging(logger)`, `parse_args(argv=None)`, `confirm_live_campaign(config, eligible_count)`, `run_campaign(config, auto_confirm=False, limit=None)`, `_execute_campaign(config, logger, auto_confirm=False, limit=None)`, `_print_final_report(all_candidates, log_store, halted)`, `main(argv=None)`.
7. **Return values**: `main()` and `run_campaign()` return integer exit codes (`0` = success/cancelled safely, `1` = config/CSV/SMTP error, `130` = `Ctrl+C` interrupt).
8. **Important variables**: `active_log_path`, `already_sent_candidates`, `eligible_candidates`, `effective_limit`, `eligible_to_process`, `halted_reason`, `exit_code`.
9. **Execution flow**: `main()` -> `parse_args()` -> `load_config()` -> `run_campaign()` (wraps `_execute_campaign()` with `setup_logging()`/`teardown_logging()`). Inside `_execute_campaign()`, loads candidates, initializes `CampaignLogStore`, prints header stats, prompts `YES` if live, loops `eligible_to_process`, updates `log_store` after each candidate, sleeps between sends (capped to `0.05s` in dry-run), and prints `_print_final_report()`.
10. **Communication with other files**: Top-level orchestrator calling every module.
11. **Real-world example**: User runs `python main.py --live` after sending 40 of 100 emails before a Wi-Fi drop. On restart, `main.py` prints `Already Sent (Resumed/Skipped): 40` and only sends `[1/60]` through `[60/60]`.
12. **Possible errors & handling**: Catches `ValueError`, `FileNotFoundError`, `AuthenticationError`, `ProviderThrottledError`, `RecipientDeliveryError`, `EmailSendError`, and `KeyboardInterrupt` cleanly with saved progress and non-zero exit codes where appropriate.

---

### File 6: `tests/test_campaign.py`

1. **File name**: [test_campaign.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/tests/test_campaign.py) (458 lines)
2. **Main responsibility**: Automated `unittest` suite verifying all modules without sending real network emails.
3. **Why required**: Proves correctness of validation, `.xlsx` parsing, header injection sanitization, SMTP retries/throttling via `unittest.mock`, batching, and resume behavior.
4. **Test classes & count**: 4 test classes (`TestCsvValidationAndResume`, `TestEmailTemplate`, `TestEmailSender`, `TestEndToEndDryRun`) containing **14 test methods**, all passing when executed via `python -m unittest discover -s tests -v`.

---

## PART 3: LINE-BY-LINE CODE EXPLANATION

### 1. `import smtplib` and `connect()` ([email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py#L7-L152))

- **What `smtplib` is**: Python's built-in client implementation of **SMTP (Simple Mail Transfer Protocol)** (RFC 5321).
- **Why used**: Zero external dependencies, full control over timeouts, TLS upgrades (`STARTTLS`), connection reuse across emails, and granular exception classes.
- **Line-by-line connection & authentication**:
  ```python
  server = smtplib.SMTP(
      host=self.config.smtp_server,      # "smtp.gmail.com"
      port=self.config.smtp_port,        # 587 (SMTP submission port)
      timeout=self.config.smtp_timeout_seconds,  # prevents hanging forever
  )
  server.ehlo()                          # Sends Extended HELO to learn server capabilities (e.g., STARTTLS)
  if self.config.use_tls:
      ssl_context = ssl.create_default_context()  # Loads OS/system trusted CA certificates
      server.starttls(context=ssl_context)        # Upgrades plaintext TCP socket to TLS encrypted tunnel
      server.ehlo()                      # Re-identifies over the encrypted channel (required by SMTP RFC)
  server.login(self.config.sender_email, self.config.gmail_app_password)  # Authenticates via AUTH LOGIN/PLAIN
  ```

### 2. Message Construction (`email.message.Message` & `email.mime.text.MIMEText`) ([email_template.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_template.py#L5-L75))

> [!IMPORTANT]
> **Actual Code Fact:** Our implementation uses `from email.mime.text import MIMEText` and `from email.message import Message` (for the return type hint), rather than `EmailMessage`. Both produce RFC 5322 compliant email messages; `MIMEText` is a subclass of `email.message.Message` specifically for `text/plain` bodies, whereas `EmailMessage` is Python 3.6+'s unified high-level class with `.set_content()`.

- **Line-by-line construction**:
  ```python
  body = self.render_body(safe_recipient_name)               # Substitutes {name} safely
  message = MIMEText(body, "plain", "utf-8")                 # Sets Content-Type: text/plain; charset="utf-8"
  message["From"] = formataddr((safe_sender_name, safe_sender_email))  # "Team VBIT <you@gmail.com>"
  message["To"] = safe_recipient_email                       # Strictly ONE email address
  message["Subject"] = self.subject                          # "Welcome to VBIT Tech Coding Round!"
  message["Message-ID"] = make_msgid()                       # Unique ID helps deliverability
  ```
- **Why this prevents exposing recipients**: A brand-new `MIMEText` object is constructed inside the loop for each candidate with only that candidate's email in `To` and no `Cc`/`Bcc` headers at all.

### 3. `server.starttls(context=ssl_context)` ([email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py#L138-L139))

- **What TLS means**: **Transport Layer Security** — cryptographic protocol encrypting data in transit and verifying server identity via X.509 certificates.
- **Why required**: Port `587` begins as unencrypted plaintext (`EHLO` -> `STARTTLS`). Without `starttls()`, your Gmail App Password and candidate email contents would travel over the network in cleartext, and Gmail rejects `login()` before `STARTTLS` anyway.
- **How `ssl.create_default_context()` protects it**: Enables certificate verification and hostname checking (`smtp.gmail.com`) against MITM interception, using modern TLS cipher suites.

### 4. `server.send_message(message, from_addr=..., to_addrs=[recipient_email])` ([email_sender.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/email_sender.py#L212-L216))

- **How transmitted**: Serializes `message` headers + UTF-8 body, sends `MAIL FROM:<sender>`, `RCPT TO:<recipient_email>`, and `DATA <payload>` over the TLS SMTP socket.
- **How recipient is selected**: Passing `to_addrs=[recipient_email]` explicitly overrides envelope recipient extraction so **both** the SMTP `RCPT TO` envelope and the MIME `To:` header strictly target 1 recipient.
- **Error handling**: Wrapped in `try / except` handling `SMTPAuthenticationError` (halt), `SMTPDataError`/`550` quota (halt), transient `4xx`/disconnects (reconnect + retry with backoff), and `SMTPRecipientsRefused` (`RecipientDeliveryError` -> mark `FAILED`, continue campaign).

### 5. Atomic Log Persistence (`CampaignLogStore.flush()`) ([csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py#L426-L456))

- Writes the entire updated status table to `tempfile.mkstemp(..., dir=log_path.parent)`, calls `handle.flush()` and `os.fsync(handle.fileno())` to push bytes to disk, and executes `os.replace(temp_path, self.log_path)`. Because `os.replace` is atomic on the same filesystem, even a mid-write power loss never leaves a half-written `email_campaign_log.csv`.

---

## PART 4: PYTHON CONCEPTS USED

| Concept | Definition | Where Used | Project Code Example | Interview Explanation |
| :--- | :--- | :--- | :--- | :--- |
| **Variables & Data Types** | Named references holding `str`, `int`, `float`, `bool`, `Path` | Every module | `dry_run: bool`, `smtp_port: int = 587`, `BASE_DIR = Path(...)` | "I use typed primitives and `pathlib.Path` rather than raw strings for cross-platform Windows paths." |
| **Lists & Dictionaries** | Ordered mutable sequences (`list`) & key-value hash maps (`dict`) | `csv_handler.py`, `main.py` | `seen_emails: dict[str, str] = {}`, `self._entries: dict[str, CampaignLogEntry] = {}` | "`dict` gives $O(1)$ duplicate detection and log upsert lookups by `candidate_id::email`." |
| **Sets & Tuples** | Unordered unique collections (`set`) & immutable sequences (`tuple`) | `csv_handler.py`, `email_sender.py` | `REQUIRED_COLUMNS: tuple[str, ...]`, `self._sent_emails: set[str]`, `_TRANSIENT_SMTP_CODES = {421, 450, ...}` | "Sets give $O(1)$ membership checks for `is_already_sent()`; tuples protect constant column schemas." |
| **Loops** | `for` iteration over collections & retry ranges | `main.py`, `csv_handler.py`, `email_sender.py` | `for index, candidate in enumerate(eligible_to_process, start=1):` | "`enumerate(..., start=1)` drives `[1/N]` console progress cleanly without manual counter bugs." |
| **Conditionals** | `if / elif / else` branching | Validation, routing, CLI | `if halted: ... elif remaining_count > 0: ... else: ...` | "Early-return conditionals keep nesting shallow in validation and SMTP error classification." |
| **Functions** | Reusable callable blocks with clear single responsibilities | All modules | `is_valid_email(email: str) -> bool`, `sanitize_header_text(value: str)` | "Pure helper functions like `is_valid_email()` are easy to unit-test in isolation." |
| **Classes, Dataclasses & Context Managers** | OOP encapsulation, `@dataclass(frozen=True)`, `__enter__`/`__exit__` | `config.py`, `csv_handler.py`, `email_sender.py`, `email_template.py` | `with EmailSender(config) as sender:` | "Using a context manager guarantees `sender.disconnect()` closes the SMTP socket even if an exception occurs." |
| **Exception Handling** | Custom exception hierarchy + `try/except/finally` | `email_sender.py`, `main.py`, `csv_handler.py` | `class ProviderThrottledError(EmailSendError):` | "Custom exceptions let `main.py` distinguish fatal quota halts from single-recipient bounces." |
| **File Handling** | UTF-8 context-managed reads/writes & atomic swaps | `csv_handler.py`, `main.py` | `with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:` | "`utf-8-sig` strips Excel BOM headers automatically; `newline=''` prevents blank rows on Windows CSVs." |
| **CSV & XLSX Processing** | Structured tabular I/O with `csv.DictReader`/`DictWriter` & `zipfile`+`ET` | `csv_handler.py` | `writer = csv.DictWriter(handle, fieldnames=list(LOG_COLUMNS))` | "Handling `csv` in stdlib avoids heavy dependencies and supports `.xlsx` XML parsing natively too." |
| **Environment Variables** | OS/process config outside source code | `config.py`, `.env` | `load_dotenv(dotenv_path=target_env, override=False)` | "Credentials live in `.env` (git-ignored) and load into `os.environ` without hardcoding secrets." |
| **Modules & Packages** | Modular `.py` files importing clean public interfaces | Project root | `from email_sender import EmailSender, ProviderThrottledError` | "Each file has one job: config, CSV/log storage, templating, SMTP delivery, and CLI orchestration." |
| **String Formatting** | f-strings, `.format()`, `%`-style lazy logging | All modules | `self.body_template.format(name=safe_name)`, `f"[{index}/{total_to_send}] ..."` | "Templates use `.format()`, UI uses f-strings, and `logger` uses `%s` lazy formatting." |
| **Type Hints** | Static type annotations (`|`, `Path`, `Callable`, `Sequence`) | All modules | `sleep_fn: Callable[[float], None] = time.sleep` | "Type hints document contracts clearly and enabled injecting a zero-sleep stub in tests." |
| **Logging** | Structured `logging` module with `FileHandler` | `main.py`, `email_sender.py` | `logging.FileHandler(app_log_path, encoding="utf-8")` | "App diagnostics go to `logs/campaign.log` while console stays clean for progress; handlers close in `finally`." |
| **Retry Mechanisms** | Bounded loop + linear backoff sleep | `email_sender.py` | `wait_seconds = self.config.retry_backoff_seconds * attempt` | "Temporary `4xx` / dropped connections retry `max_retries` times before failing; `550` quotas halt immediately." |
| **SMTP Communication** | TCP -> `EHLO` -> `STARTTLS` -> `EHLO` -> `LOGIN` -> `SEND` -> `QUIT` | `email_sender.py` | `server.send_message(message, from_addr=..., to_addrs=[recipient_email])` | "Reusing one authenticated TLS session per campaign avoids 100 redundant handshakes." |

---

## PART 5: LIBRARIES AND TECHNOLOGIES

### External Dependencies (`requirements.txt`)

- **`python-dotenv>=1.0.1`** ([requirements.txt](file:///e:/Downloads/email%20campagin/personalized_email_campaign/requirements.txt#L1)):
  - **External package** (installed via `pip install -r requirements.txt`).
  - Parses `.env` files into environment variables so secrets stay out of Git and source code.
  - Chosen over manual `.env` parsing because it properly handles quotes, comments, whitespace, and `override=False` precedence.

### Python Standard Library Modules Used (Zero Extra Install Required)

| Module | Role in Project | Why Chosen Over Alternatives |
| :--- | :--- | :--- |
| **`smtplib`** | Gmail SMTP client + `STARTTLS` + `login` + `send_message` | Standard, lightweight, battle-tested; avoids pulling third-party mail SDKs when SMTP is explicitly required. |
| **`email.mime.text` (`MIMEText`), `email.message` (`Message`), `email.utils`** | MIME construction, UTF-8 encoding, `formataddr`, `make_msgid` | Guarantees RFC-compliant headers and single-recipient isolation without external packages. |
| **`csv`** | `DictReader` / `DictWriter` for input CSV and tracking log | Chosen over **`pandas`** because the workload is row-by-row streaming/validation of ~100–1,000 rows; `csv` starts instantly with ~0 MB overhead and no C-extension build issues on Windows. |
| **`zipfile` & `xml.etree.ElementTree`** | Reads `.xlsx` workbooks natively | Avoids adding `openpyxl` just to read a 5-column candidate spreadsheet. |
| **`logging`** | Writes timestamped audit logs to `logs/campaign.log` | Built-in, thread-safe, configurable levels/formatters. |
| **`os` & `tempfile`** | `os.getenv`, `os.fsync`, `os.replace`, `mkstemp` | Enables crash-safe atomic CSV replacement on Windows & POSIX. |
| **`pathlib` (`Path`)** | Path joining and resolution | Cleaner and less error-prone on Windows (`\`) than `os.path.join`. |
| **`time`** | Configurable delay between sends & retry backoff | Simple synchronous rate pacing for sequential SMTP delivery. |
| **`re`** | Email syntax regex + header control-char sanitization | Fast deterministic validation without heavy external validators. |
| **`ssl` & `socket`** | `ssl.create_default_context()` + `socket.timeout` | Enforces verified TLS certificates and catches network timeouts. |
| **`dataclasses`, `argparse`, `datetime`, `sys`, `unittest`** | Config/models, CLI flags, UTC timestamps, exit codes, test suite | Idiomatic stdlib tools keeping `requirements.txt` minimal. |

> [!NOTE]
> **Not Used:** `pandas`, Google Sheets (`gspread`/`google-api-python-client`), `openpyxl`, and `yagmail` are **not** in `requirements.txt` or source code.

---

## PART 6: COMPLETE EXECUTION FLOW (`python main.py`)

When you run `python main.py`:

1. **Application Initialization**:
   - Python runs [main.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/main.py#L377): `main()` -> `parse_args(argv)` builds `argparse.Namespace` (`live=False`, `dry_run=False`, `yes=False`, `csv=None`, `delay=None`, `limit=None`).
2. **Configuration Loading**:
   - `main()` calls `load_config()` in [config.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/config.py#L100) -> loads `.env` via `load_dotenv()`, parses `DRY_RUN` (defaults `True`), `BATCH_SIZE` (defaults `0`), `SEND_DELAY_SECONDS` (`1.5`), paths, and returns `CampaignConfig`.
   - `main()` calls `run_campaign(config, auto_confirm=args.yes, limit=args.limit)` -> `setup_logging()` opens `logs/campaign.log` -> delegates to `_execute_campaign()`.
3. **Data Retrieval**:
   - In live mode, `config.validate_for_live_send()` runs first.
   - `_execute_campaign()` calls `load_candidates(config.input_csv_path)` in [csv_handler.py](file:///e:/Downloads/email%20campagin/personalized_email_campaign/csv_handler.py#L214) -> `_read_input_rows()` reads `.csv` or `.xlsx`.
4. **Data Validation & 5. Duplicate Detection**:
   - `load_candidates()` validates `REQUIRED_COLUMNS`, non-empty `candidate_id`/`name`/`email`, `is_valid_email(email)`, `email_status not in UNAUTHORIZED_INPUT_STATUSES`, and checks `email.lower()` against `seen_emails` dict.
   - Returns `LoadedCandidates(all_candidates, valid_candidates, invalid_candidates)`.
5. **Tracking Log Initialization & Resume Filtering**:
   - `CampaignLogStore(active_log_path)` is created (`logs/dry_run_campaign_log.csv` in dry-run, `logs/email_campaign_log.csv` in live).
   - If live, `log_store.load_existing()` loads prior `SENT` entries.
   - `log_store.initialize_candidates(loaded.all_candidates)` writes initial `PENDING`/`SKIPPED`/`SENT` states via `flush()`.
   - Loops `loaded.valid_candidates` to separate `already_sent_candidates` from `eligible_candidates`, then slices by `effective_limit` if `> 0`.
   - Prints header summary (`Total Candidates`, `Valid Candidates`, `Invalid Candidates`).
   - If live and not `--yes`, `confirm_live_campaign()` waits for exact `"YES"` input.
6. **Email Template Generation & 7. SMTP Connection**:
   - Instantiates `template = EmailTemplate()`.
   - Enters `with EmailSender(config) as sender:` -> `__enter__()` calls `sender.connect()` (skipped in dry-run) -> `smtplib.SMTP` -> `ehlo()` -> `starttls()` -> `ehlo()` -> `login()`.
7. **Individual Email Transmission & 9. Status Updates**:
   - Loops `enumerate(eligible_to_process, start=1)`:
     - Calls `template.build_message(...)` returning single-recipient `Message`.
     - Calls `sender.send_email(message, candidate.email)` -> `_validate_single_recipient()` -> `server.send_message(message, from_addr=..., to_addrs=[candidate.email])`.
     - Calls `log_store.record_attempt(candidate, status=STATUS_SENT)` -> `flush()` atomically updates the tracking CSV on disk.
     - Prints `[i/N] Sending email to <name>... SENT` (or `SENT (DRY-RUN)`).
     - Sleeps via `time.sleep(...)` between candidates.
8. **Error Handling**:
   - `AuthenticationError` / `ProviderThrottledError`: logs `FAILED`, sets `halted_reason`, breaks loop immediately so remaining candidates stay `PENDING`.
   - `RecipientDeliveryError` / `EmailSendError`: logs `FAILED`, continues to next candidate.
   - `KeyboardInterrupt`: saves progress (already flushed on every row), exits with code `130`.
9. **Campaign Completion**:
   - `EmailSender.__exit__()` calls `disconnect()` (`quit()`/`close()`).
   - `_print_final_report()` counts `SENT`, `FAILED`, `SKIPPED`, `PENDING` from `log_store` and prints the Final Report.
   - `finally:` calls `teardown_logging(logger)` to flush and close `logs/campaign.log`.

---

## PART 7: INTERVIEW PRESENTATION

### A. 30-Second Introduction
> "I built a modular Python email campaign automation tool that reads candidate records from CSV or Excel files, validates and deduplicates recipients, generates personalized plain-text emails, and sends them individually through Gmail SMTP over STARTTLS. To make it safe for production use, it defaults to dry-run mode, enforces single-recipient privacy with zero CC or BCC headers, retries transient SMTP failures with backoff, halts automatically on provider rate limits, and maintains an atomic CSV tracking log so interrupted runs resume without sending duplicates."

### B. 1-Minute Explanation
> "The project solves a common problem in campus recruitment and event outreach: sending personalized notifications to hundreds of candidates safely without exposing anyone's email address or risking duplicate sends if a script crashes midway.
>
> I structured it into five focused modules: `config.py` loads environment credentials and settings via `python-dotenv`; `csv_handler.py` validates schemas, email formats, opt-out statuses, and case-insensitive duplicates while persisting an atomic CSV log after every single send; `email_template.py` sanitizes inputs against header injection and constructs individual MIME messages; `email_sender.py` handles Gmail `STARTTLS`, retries transient `4xx` errors, and stops cleanly on `550` daily quota limits; and `main.py` orchestrates the CLI, dry-run/live confirmation, progress output, and final report. All core behaviors are covered by 14 `unittest` tests using mocked SMTP servers."

### C. 3-Minute Technical Explanation
> "Let me walk through the engineering decisions behind each layer.
>
> First, for **configuration and safety**, `config.py` uses an immutable `@dataclass(frozen=True)` called `CampaignConfig`. Dry-run mode is enabled by default (`DRY_RUN=true`), and live mode requires both passing `--live` and typing `YES` at an interactive confirmation gate after credential validation. Credentials come strictly from `.env` or environment variables—never hardcoded—and spaces in 16-character Gmail App Passwords are normalized automatically.
>
> Second, for **data integrity and crash recovery**, `csv_handler.py` supports both `.csv` and `.xlsx` files using only Python's standard library (`csv`, `zipfile`, and `xml.etree.ElementTree`), avoiding heavy external dependencies. Each row is validated for required columns, empty fields, RFC-aligned email regex, unauthorized statuses like `UNSUBSCRIBED`, and case-insensitive duplicates. After every send attempt, `CampaignLogStore.flush()` writes to a temporary file in the same directory, calls `os.fsync()`, and swaps it atomically with `os.replace()`. If the script crashes or hits Ctrl+C after 40 emails, restarting skips all `SENT` IDs and emails and resumes at candidate 41.
>
> Third, for **SMTP delivery and reliability**, `EmailTemplate.build_message()` strips `\r\n` control characters to block email header injection and sets only a single `To` header. `EmailSender` double-checks that `Cc` and `Bcc` are absent and passes `to_addrs=[recipient_email]` explicitly to `server.send_message()`. One subtle bug I caught during testing: in Python 3, `smtplib.SMTPException` actually inherits from `OSError`, so checking `isinstance(exc, OSError)` blindly caused permanent `550 5.1.1 User unknown` bounces to be misclassified as transient network errors. Checking `not isinstance(exc, smtplib.SMTPException)` fixed that cleanly. Finally, transient `4xx` codes retry with linear backoff, single-recipient bounces are logged as `FAILED` without crashing the batch, and `550 5.4.5` quota errors immediately halt the campaign to protect sender reputation."

### D. 5-Minute Complete Project Walkthrough
Speak through Parts 1 and 6 in order:
1. **Problem & Goal (30s)**: Individual personalized emails, zero recipient leakage, crash-safe resume.
2. **Project Layout (45s)**: Walk through `config.py` -> `csv_handler.py` -> `email_template.py` -> `email_sender.py` -> `main.py` -> `tests/test_campaign.py`.
3. **Startup & Safety (45s)**: CLI flags (`argparse`), `.env` via `python-dotenv`, `DRY_RUN=true` default, separate `dry_run_campaign_log.csv` so testing never pollutes live resume state.
4. **Validation & Atomic Resume (1m)**: Schema check, regex + duplicate dict, `CampaignLogStore` atomic `mkstemp` + `fsync` + `os.replace` on every attempt.
5. **Template & SMTP Lifecycle (1m15s)**: Header sanitization, `MIMEText` UTF-8, `EmailSender` context manager (`ehlo` -> `starttls` -> `ehlo` -> `login`), connection reuse, retry vs. permanent failure vs. quota halt.
6. **Testing & Verification (45s)**: Explain the 14 `unittest` cases mocking `smtplib.SMTP` to test retries, quota halts, recipient refusals, `.xlsx` ingestion, and batch resume without hitting real Gmail servers.

### E. Technical Architecture Explanation
> "It follows a **layered, single-responsibility modular architecture** with unidirectional dependencies: `main.py` is the composition root orchestrating `config`, `csv_handler`, `email_template`, and `email_sender`, while domain modules stay decoupled from CLI I/O. State transitions (`PENDING` -> `SENT`/`FAILED`/`SKIPPED`) are checkpointed to disk synchronously per item, giving idempotent restart semantics without needing a database."

### F. Real-World Business Use Case
> "Recruitment teams, university placement cells (like VBIT Tech Coding Round), hackathon organizers, and customer onboarding teams frequently maintain shortlists in CSV/Excel and need to send personalized invites or interview links where exposing other applicants' addresses via BCC mistakes or losing track of who already received an email after a network drop would cause serious compliance or operational issues."

### G. Challenges Faced During Development
1. **Python `SMTPException` inheriting from `OSError`**: Caused `SMTPRecipientsRefused` (`550 5.1.1`) and `450` responses to trigger socket-disconnect handling and extra retries.
2. **Dry-run polluting live resume logs**: If dry-run wrote `SENT` to `email_campaign_log.csv`, a subsequent `--live` run would skip every candidate.
3. **Windows `logging.FileHandler` file locking**: Temporary directories in unit tests threw `PermissionError: [WinError 32]` because the logger held `campaign.log` open after `run_campaign()` exited.
4. **Excel `.xlsx` saves & UTF-8 BOM**: Users editing CSVs in Excel often save `.xlsx` files or UTF-8 BOM headers (`\ufeffcandidate_id`).

### H. Solutions Implemented
1. Explicitly checked `not isinstance(exc, smtplib.SMTPException)` before treating `OSError` as a network/socket failure in `_is_transient_error()` and reconnect logic.
2. Separated `dry_run_log_csv_path` (`logs/dry_run_campaign_log.csv`) from `log_csv_path` (`logs/email_campaign_log.csv`).
3. Added `teardown_logging()` in a `finally:` block in `run_campaign()` to flush, close, and detach file handlers cleanly.
4. Opened CSVs with `encoding="utf-8-sig"` and added zero-dependency `.xlsx` XML parsing (`zipfile` + `ElementTree` + `zipfile.is_zipfile()` check).

### I. Future Improvements *(Proposed — Not Yet Implemented)*
- **Google Sheets API integration** (`gspread` / OAuth2 service account) as a pluggable input source alongside `.csv`/`.xlsx`.
- **HTML + plain-text `multipart/alternative` templates** using `EmailMessage` and Jinja2.
- **Token-bucket rate limiter** and Gmail daily quota tracking across runs.
- **Provider abstraction** (SendGrid, AWS SES, or Postmark APIs) for higher-volume campaigns beyond Gmail's ~500/day limit.

---

## PART 8: TECHNICAL INTERVIEW QUESTIONS (50 QUESTIONS & ANSWERS)

### Python Questions (15)

**1. Why did you use `@dataclass(frozen=True)` for `CampaignConfig`?**
A: `CampaignConfig` holds runtime configuration that shouldn't be mutated mid-campaign. `frozen=True` enforces immutability (raising `FrozenInstanceError` on accidental writes) and eliminates boilerplate `__init__`/`__repr__`.
```python
@dataclass(frozen=True)
class CampaignConfig:
    smtp_server: str
    dry_run: bool
```

**2. Why use `from __future__ import annotations` at the top of every file?**
A: It turns type annotations into strings at runtime (PEP 563), allowing modern `X | Y` union syntax cleanly in function signatures and avoiding circular/forward-reference evaluation issues.

**3. Why did you open CSV files with `encoding="utf-8-sig"` and `newline=""`?**
A: `utf-8-sig` automatically strips the UTF-8 Byte Order Mark (`\ufeff`) that Excel adds to CSVs so `"candidate_id"` isn't misread as `"\ufeffcandidate_id"`. `newline=""` is required by Python's `csv` module on Windows so `\r\n` inside fields isn't double-translated into blank lines.

**4. Why use `pathlib.Path` instead of `os.path`?**
A: `Path` provides object-oriented path joining (`BASE_DIR / path`), `.resolve()`, `.exists()`, `.parent.mkdir(parents=True, exist_ok=True)`, and consistent handling of Windows backslashes vs. forward slashes.

**5. How does `CampaignLogStore` achieve $O(1)$ lookups during resume?**
A: On startup, `load_existing()` populates `_entries: dict[str, CampaignLogEntry]` keyed by `f"{candidate_id}::{email.lower()}"` plus two hash sets: `_sent_emails` and `_sent_candidate_ids`. Checking `is_already_sent()` is $O(1)$.

**6. Explain `os.replace(temp_path, self.log_path)` vs. writing directly to `self.log_path`.**
A: Writing directly truncates the file first; a crash mid-write destroys previous `SENT` records. Writing to `tempfile.mkstemp` in the same directory, calling `os.fsync()`, and calling `os.replace()` swaps directory pointers atomically.

**7. Why pass `sleep_fn: Callable[[float], None] = time.sleep` into `EmailSender.__init__`?**
A: Dependency injection. In production it calls `time.sleep` for real backoff delays; in `tests/test_campaign.py` we pass `lambda _: None` so retry tests run in milliseconds.

**8. What is the difference between `set` and `list` for tracking `seen_emails` or `UNAUTHORIZED_INPUT_STATUSES`?**
A: Membership testing (`in`) is $O(1)$ average on a `set`/`dict` via hashing versus $O(n)$ linear scan on a `list`.

**9. Why does `setup_logging()` close and remove existing handlers before adding a new `FileHandler`?**
A: `logging.getLogger("email_campaign")` returns a global singleton logger. Calling `run_campaign()` twice in the same process (as in tests) would otherwise duplicate log lines and leak open file handles on Windows.

**10. What does `try ... finally` guarantee in `run_campaign()`?**
A: `teardown_logging(logger)` always executes—even if an exception occurs or `KeyboardInterrupt` is raised—ensuring buffered log records flush to disk and Windows file handles close.

**11. Explain `enumerate(eligible_to_process, start=1)`.**
A: `enumerate` yields `(index, item)` pairs lazily without indexing manually; `start=1` produces human-friendly `[1/100]` progress instead of `[0/100]`.

**12. Why does `EmailSender` implement `__enter__` and `__exit__`?**
A: Implementing the context manager protocol lets callers use `with EmailSender(config) as sender:`, guaranteeing `disconnect()` (`QUIT`/`close`) runs when exiting the block.

**13. What does `raise AuthenticationError(...) from exc` do?**
A: Explicit exception chaining (`__cause__`). It preserves the original `smtplib.SMTPAuthenticationError` traceback for debugging while exposing a clean domain exception to `main.py`.

**14. How does `dict.get(key, default)` help when reading CSV rows?**
A: `row.get("email_status", STATUS_PENDING)` safely provides a default if a column value is missing without raising `KeyError`.

**15. Why use `%s` placeholders in `logger.info("Sent email to %s", email)` instead of f-strings?**
A: Lazy formatting: Python only interpolates the string if the logger's active level (`INFO`, `WARNING`, `ERROR`) will actually emit the record.

---

### SMTP and Email Automation Questions (10)

**16. What is the difference between SMTP port 587 (`STARTTLS`) and port 465 (`SMTPS`)?**
A: Port 587 starts in plaintext and upgrades to TLS via `STARTTLS` (handled by `smtplib.SMTP` + `server.starttls()`). Port 465 uses implicit TLS from the first TCP packet (`smtplib.SMTP_SSL`).

**17. Why do we call `server.ehlo()` both before and after `server.starttls()`?**
A: The first `EHLO` announces client identity and discovers server extensions (including `STARTTLS`). After TLS negotiation, SMTP RFC 3207 discards prior session state, so a second `EHLO` is required to advertise `AUTH` mechanisms over the encrypted link.

**18. Why can't we use a regular Gmail password with `server.login()`?**
A: Google disabled "Less Secure Apps" password access. Authenticated SMTP requires either OAuth2 or a 16-character **App Password** generated under a 2-Step Verification-enabled Google Account.

**19. What is the difference between MIME `To:` header and SMTP `to_addrs` envelope?**
A: The `To:` header inside the message is what the mail client displays; `to_addrs` (`RCPT TO` commands) tells the SMTP server where to actually route the email. Passing `to_addrs=[recipient_email]` guarantees the envelope also contains only 1 recipient.

**20. Why set `Message-ID` via `email.utils.make_msgid()`?**
A: RFC 5322 recommends a globally unique `Message-ID`; missing or malformed `Message-ID` headers increase spam-filter scores at major providers like Gmail and Outlook.

**21. Why reuse one `smtplib.SMTP` connection across candidates instead of reconnecting per email?**
A: Opening a new TCP + TLS + `AUTH` handshake for every email adds seconds of latency per recipient and triggers suspicious login-burst alerts. Reusing `self._server` (and reconnecting only on `SMTPServerDisconnected`) is faster and cleaner.

**22. What do SMTP 4xx vs. 5xx status codes mean?**
A: `4xx` codes (`421`, `450`, `451`, `452`, `454`) indicate transient temporary failures safe to retry after waiting. `5xx` codes (`535`, `550`) indicate permanent failures—either auth failure, bad recipient (`5.1.1`), or hard quota/policy rejection (`5.4.5`).

**23. What happens if you send too fast to Gmail?**
A: Gmail enforces per-minute burst limits and a daily sending limit (~500 emails/day for standard Gmail, ~2,000/day for Google Workspace). Exceeding them returns `421` or `550 5.4.5 Daily user sending limit exceeded`.

**24. Why add a configurable `SEND_DELAY_SECONDS` between emails?**
A: Sequential pacing (`time.sleep(1.5)`) smooths traffic, avoids burst-rate triggers, and lowers spam classification risk.

**25. Why use `formataddr((sender_name, sender_email))` instead of raw string concatenation?**
A: `email.utils.formataddr` properly quotes/encodes display names containing commas, periods, or non-ASCII characters according to RFC 5322/2047.

---

### Project Architecture Questions (10)

**26. Why separate `csv_handler.py`, `email_template.py`, `email_sender.py`, and `config.py` instead of one `main.py`?**
A: Separation of concerns. Changing from Gmail SMTP to SendGrid only touches `email_sender.py`; adding `.xlsx` only touched `csv_handler.py`; each module can be unit-tested independently.

**27. Why choose Python's `csv` module instead of `pandas`?**
A: `pandas` adds ~100MB+ of NumPy/pandas dependencies and startup overhead for a task that only needs streaming row validation and small CSV log writes. Standard `csv` keeps `requirements.txt` to just `python-dotenv`.

**28. How did you prevent dry-run tests from breaking live resume?**
A: `main.py` routes dry-run writes to `config.dry_run_log_csv_path` (`logs/dry_run_campaign_log.csv`) and only calls `log_store.load_existing()` on the live log (`logs/email_campaign_log.csv`) when `dry_run=False`.

**29. How does the application support batching (e.g., 100 at a time) vs. full-CSV sending?**
A: `BATCH_SIZE` (`0` by default = all eligible rows in CSV) and `--limit <count>` slice `eligible_candidates[:effective_limit]`. Unprocessed rows stay `PENDING` in the log, so re-running picks up the next batch seamlessly.

**30. How does `_make_key(candidate_id, email)` handle resume integrity?**
A: Keying by `candidate_id::normalized_email` plus tracking `_sent_emails` and `_sent_candidate_ids` ensures that even if rows are reordered in the CSV before restart, already-emailed recipients are still skipped.

**31. Why separate `campaign.log` from `email_campaign_log.csv`?**
A: `email_campaign_log.csv` is structured machine-readable state (one row per candidate for resume and reporting); `campaign.log` is a chronological diagnostic trace of connections, retries, warnings, and stack events.

**32. How do CLI flags interact with `.env` values?**
A: `load_dotenv(..., override=False)` lets real OS env vars override `.env`, and `load_config()` lets CLI flags (`--live`, `--dry-run`, `--csv`, `--delay`) and `--limit` override env defaults for that invocation.

**33. What makes this architecture testable without internet access?**
A: Side effects are injected or isolated: `EmailSender` accepts `sleep_fn` and uses `smtplib.SMTP` (patched with `MagicMock` in `unittest`), while `run_campaign()` accepts `CampaignConfig` pointing at `tempfile.TemporaryDirectory()`.

**34. Why did you store all candidates (`PENDING`, `SKIPPED`, `SENT`, `FAILED`) in the log on initialization?**
A: Initializing the full roster up front guarantees `Total = Sent + Failed + Skipped + Remaining` always reconciles to 100% of the CSV even if the process stops on candidate #1.

**35. How would you swap Gmail SMTP for an API provider like AWS SES or SendGrid?**
A: Define a small sender protocol (`verify_connection()`, `send_email(message, recipient_email)`) and implement an `ApiEmailSender` without changing `csv_handler.py`, `email_template.py`, or `main.py`'s loop.

---

### Exception-Handling Questions (5)

**36. Why create a custom exception hierarchy (`EmailSendError` -> `AuthenticationError`, `ProviderThrottledError`, `RecipientDeliveryError`)?**
A: Different failures require different control flow: `AuthenticationError` and `ProviderThrottledError` must `break` the campaign loop immediately, whereas `RecipientDeliveryError` marks one candidate `FAILED` and continues.

**37. Explain the `SMTPException` vs. `OSError` pitfall in Python 3.**
A: In Python 3, `smtplib.SMTPException` is a subclass of `OSError` (`issubclass(smtplib.SMTPException, OSError) == True`). Therefore checking `isinstance(exc, OSError)` catches `SMTPRecipientsRefused` too unless you guard with `not isinstance(exc, smtplib.SMTPException)`.

**38. What happens on `KeyboardInterrupt` (Ctrl+C) mid-campaign?**
A: Because `record_attempt()` flushes atomically after every candidate, completed emails are already persisted. `_execute_campaign()` catches `KeyboardInterrupt`, prints a resume notice, prints the final report, and returns exit code `130`.

**39. Why does `EmailSender.disconnect()` swallow exceptions inside `quit()`/`close()`?**
A: If the remote SMTP server already dropped the TCP connection, `server.quit()` raises `SMTPServerDisconnected`. Cleanup in `__exit__` must still reset `self._server = None` without masking the original exception.

**40. Why not retry `SMTPAuthenticationError`?**
A: Bad credentials won't fix themselves in 5 seconds, and repeated failed logins can trigger Gmail account lockouts or security blocks.

---

### Security Questions (5)

**41. How do you protect Gmail credentials in this repository?**
A: Credentials are read from `.env` or OS env vars via `config.py`, `.env` is excluded in `.gitignore`, `.env.example` contains only placeholders, and `validate_for_live_send()` refuses to run with placeholder values.

**42. What is Email Header Injection, and how does `email_template.py` prevent it?**
A: If an attacker puts `\r\nBcc: victim@example.com` inside a name or subject field, naive string-built headers inject extra recipients. `sanitize_header_text()` strips all `\r`, `\n`, and `\t` characters before assigning any header.

**43. How do you guarantee candidate email addresses are never leaked to each other?**
A: Three layers: (1) `EmailTemplate.build_message()` creates a separate `MIMEText` per candidate with only `To = recipient_email` and no `Cc`/`Bcc`; (2) `EmailSender._validate_single_recipient()` asserts `len(To) == 1` and zero `Cc`/`Bcc`; (3) `server.send_message(..., to_addrs=[recipient_email])` restricts the SMTP envelope.

**44. Why is `DRY_RUN=true` enabled by default?**
A: Fail-safe defaults prevent accidental mass emailing when someone runs `python main.py` for the first time or tests CLI arguments.

**45. How does the app respect recipient consent and opt-outs?**
A: `load_candidates()` checks `email_status` against `UNAUTHORIZED_INPUT_STATUSES` (`UNSUBSCRIBED`, `OPT_OUT`, `DO_NOT_CONTACT`, `DNC`, `BOUNCED`, etc.) and marks them `SKIPPED` before sending.

---

### Scenario-Based Questions (5)

**46. Scenario: Your campaign crashed at candidate 67 out of 100 due to internet loss. What happens when you re-run `python main.py --live`?**
A: `load_existing()` loads `logs/email_campaign_log.csv`, sees 66 or 67 `SENT` records, skips them (`Already Sent (Resumed/Skipped)`), retries any `FAILED` or `PENDING` valid candidates, and finishes the rest without duplicate emails.

**47. Scenario: Candidate #15 has a non-existent address (`550 5.1.1 User unknown`), while #16–#100 are valid. What happens?**
A: `EmailSender` raises `RecipientDeliveryError` immediately (no retries), `main.py` logs #15 as `FAILED` in the CSV log, and continues sending #16 through #100.

**48. Scenario: At candidate #80, Gmail returns `550 5.4.5 Daily user sending limit exceeded`. What happens?**
A: `_is_throttle_or_rejection()` detects `5.4.5` + code `550` and raises `ProviderThrottledError` immediately. `main.py` marks #80 `FAILED`, breaks the loop leaving #81–#100 `PENDING`, prints the report, and exits `1` so you can resume after 24 hours.

**49. Scenario: Someone accidentally includes the same email twice—once lowercase and once uppercase—in the CSV. What happens?**
A: `load_candidates()` normalizes emails via `.lower()` in `seen_emails`. The first row is valid; the second row fails validation with `Duplicate email address (first seen on ...)` and is logged as `SKIPPED`.

**50. Scenario: An interviewer asks you to send to 10,000 users using this exact script. What limitations would you point out?**
A: Standard Gmail caps accounts at ~500 emails/day (2,000 for Workspace), and `SEND_DELAY_SECONDS=1.5` sequentially would take >4 hours. For 10,000+ recipients, I would keep the atomic state/validation design but swap `EmailSender` to an async/batched transactional API (AWS SES or SendGrid) with proper SPF/DKIM/DMARC DNS records.

---

## PART 9: LIVE CODING QUESTIONS (10 EXERCISES WITH REFERENCE SOLUTIONS)

Practice implementing each function from scratch in an interview, then compare with the concise reference patterns below.

1. **Read a CSV file** (`csv.DictReader` with `utf-8-sig`):
   ```python
   import csv
   from pathlib import Path

   def read_rows(path: Path) -> list[dict[str, str]]:
       with path.open("r", encoding="utf-8-sig", newline="") as f:
           return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
   ```

2. **Extract email addresses** (filtering non-empty):
   ```python
   def extract_emails(rows: list[dict[str, str]]) -> list[str]:
       return [r["email"].strip() for r in rows if r.get("email", "").strip()]
   ```

3. **Validate email addresses** (regex + length/newline guard):
   ```python
   import re
   EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}$")

   def is_valid_email(email: str) -> bool:
       s = email.strip()
       return bool(s and len(s) <= 254 and not any(c in s for c in "\r\n\t ") and EMAIL_RE.match(s))
   ```

4. **Remove duplicates** (preserving order, case-insensitive):
   ```python
   def deduplicate_candidates(rows: list[dict[str, str]]) -> list[dict[str, str]]:
       seen: set[str] = set()
       unique: list[dict[str, str]] = []
       for row in rows:
           norm = row.get("email", "").strip().lower()
           if norm and norm not in seen:
               seen.add(norm)
               unique.append(row)
       return unique
   ```

5. **Generate personalized email content** (header-safe MIME):
   ```python
   from email.mime.text import MIMEText
   import re

   def build_email(sender: str, to_email: str, name: str) -> MIMEText:
       safe_name = re.sub(r"[\r\n\t]+", " ", name).strip()
       msg = MIMEText(f"Dear {safe_name},\n\nWelcome to VBIT Tech Coding Round!", "plain", "utf-8")
       msg["From"] = sender
       msg["To"] = re.sub(r"[\r\n\t]+", " ", to_email).strip()
       msg["Subject"] = "Welcome to VBIT Tech Coding Round!"
       return msg
   ```

6. **Send an individual email** (`smtplib.SMTP` + `STARTTLS`):
   ```python
   import smtplib, ssl

   def send_one(host: str, port: int, user: str, password: str, to_email: str, msg: MIMEText) -> None:
       with smtplib.SMTP(host, port, timeout=30) as server:
           server.ehlo()
           server.starttls(context=ssl.create_default_context())
           server.ehlo()
           server.login(user, password)
           server.send_message(msg, from_addr=user, to_addrs=[to_email])
   ```

7. **Handle SMTP exceptions** (auth vs. permanent recipient vs. transient):
   ```python
   def classify_and_send(send_fn):
       try:
           send_fn()
       except smtplib.SMTPAuthenticationError as exc:
           raise RuntimeError("Bad credentials - stop campaign") from exc
       except smtplib.SMTPRecipientsRefused as exc:
           raise ValueError(f"Invalid recipient: {exc.recipients}") from exc
       except smtplib.SMTPResponseException as exc:
           if exc.smtp_code in {421, 450, 451, 452, 454}:
               raise TimeoutError(f"Transient SMTP {exc.smtp_code}") from exc
           raise
   ```

8. **Log email status** (CSV append/update):
   ```python
   def append_log(log_path: Path, cid: str, email: str, status: str, error: str = "") -> None:
       exists = log_path.exists()
       with log_path.open("a", encoding="utf-8", newline="") as f:
           writer = csv.DictWriter(f, fieldnames=["candidate_id", "email", "status", "error_message"])
           if not exists:
               writer.writeheader()
           writer.writerow({"candidate_id": cid, "email": email, "status": status, "error_message": error})
   ```

9. **Implement retry logic** (linear backoff):
   ```python
   import time

   def retry_call(fn, max_retries: int = 3, backoff: float = 2.0):
       for attempt in range(1, max_retries + 2):
           try:
               return fn()
           except TimeoutError:
               if attempt > max_retries:
                   raise
               time.sleep(backoff * attempt)
   ```

10. **Generate campaign statistics** (`Counter` / summary dict):
    ```python
    from collections import Counter

    def compute_stats(statuses: list[str]) -> dict[str, int]:
        counts = Counter(statuses)
        return {
            "total": len(statuses),
            "sent": counts["SENT"],
            "failed": counts["FAILED"],
            "skipped": counts["SKIPPED"],
            "remaining": counts["PENDING"],
        }
    ```
