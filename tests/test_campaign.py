"""Automated unit and integration tests for the personalized email campaign."""

from __future__ import annotations

import csv
from pathlib import Path
import smtplib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import CampaignConfig, load_config
from csv_handler import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_SKIPPED,
    CampaignLogStore,
    is_valid_email,
    load_candidates,
)
from email_sender import (
    AuthenticationError,
    EmailSender,
    ProviderThrottledError,
    RecipientDeliveryError,
)
from email_template import EmailTemplate
import main as campaign_main


def _make_config(tmp_dir: Path, dry_run: bool = False, batch_size: int = 0) -> CampaignConfig:
    return CampaignConfig(
        smtp_server="smtp.gmail.com",
        smtp_port=587,
        use_tls=True,
        sender_email="sender@example.com",
        sender_name="Team VBIT",
        gmail_app_password="abcd1234efgh5678",
        dry_run=dry_run,
        batch_size=batch_size,
        send_delay_seconds=0.0,
        max_retries=2,
        retry_backoff_seconds=0.0,
        smtp_timeout_seconds=10,
        input_csv_path=tmp_dir / "candidates.csv",
        log_csv_path=tmp_dir / "campaign_log.csv",
        dry_run_log_csv_path=tmp_dir / "dry_run_log.csv",
        app_log_path=tmp_dir / "campaign.log",
    )


class TestCsvValidationAndResume(unittest.TestCase):
    def test_email_validation(self) -> None:
        self.assertTrue(is_valid_email("alice.smith+1@example.com"))
        self.assertFalse(is_valid_email(""))
        self.assertFalse(is_valid_email("not-an-email"))
        self.assertFalse(is_valid_email("bad..dots@example.com"))
        self.assertFalse(is_valid_email("alice@example"))
        self.assertFalse(is_valid_email("alice@example.com\nBcc:evil@example.com"))

    def test_load_candidates_filters_invalid_and_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "candidates.csv"
            csv_path.write_text(
                "candidate_id,name,email,company_or_event,email_status\n"
                "VBIT-001,Aarav Reddy,aarav@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-002,,missingname@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-003,No Email,,VBIT Tech Coding Round,PENDING\n"
                "VBIT-004,Bad Email,invalid@@example,VBIT Tech Coding Round,PENDING\n"
                "VBIT-005,Duplicate Aarav,AARAV@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-006,Opted Out,optout@example.com,VBIT Tech Coding Round,UNSUBSCRIBED\n"
                "VBIT-007,Aadhya Gupta,aadhya@example.com,VBIT Tech Coding Round,PENDING\n",
                encoding="utf-8",
            )

            loaded = load_candidates(csv_path)
            self.assertEqual(loaded.total_count, 7)
            self.assertEqual(loaded.valid_count, 2)
            self.assertEqual(loaded.invalid_count, 5)
            self.assertEqual([c.candidate_id for c in loaded.valid_candidates], ["VBIT-001", "VBIT-007"])

    def test_load_xlsx_candidates(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "candidates.xlsx"
            shared_strings = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="7" uniqueCount="7">'
                "<si><t>candidate_id</t></si>"
                "<si><t>name</t></si>"
                "<si><t>email</t></si>"
                "<si><t>company_or_event</t></si>"
                "<si><t>email_status</t></si>"
                "<si><t>Aarav Reddy</t></si>"
                "<si><t>aarav@example.com</t></si>"
                "</sst>"
            )
            sheet_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData>"
                '<row r="1">'
                '<c r="A1" t="s"><v>0</v></c>'
                '<c r="B1" t="s"><v>1</v></c>'
                '<c r="C1" t="s"><v>2</v></c>'
                '<c r="D1" t="s"><v>3</v></c>'
                '<c r="E1" t="s"><v>4</v></c>'
                "</row>"
                '<row r="2">'
                '<c r="A2"><v>1</v></c>'
                '<c r="B2" t="s"><v>5</v></c>'
                '<c r="C2" t="s"><v>6</v></c>'
                '<c r="D2" t="inlineStr"><is><t>VBIT Tech Coding Round</t></is></c>'
                '<c r="E2" t="inlineStr"><is><t>PENDING</t></is></c>'
                "</row>"
                "</sheetData>"
                "</worksheet>"
            )
            with zipfile.ZipFile(xlsx_path, "w") as z:
                z.writestr("xl/sharedStrings.xml", shared_strings)
                z.writestr("xl/worksheets/sheet1.xml", sheet_xml)

            loaded = load_candidates(xlsx_path)
            self.assertEqual(loaded.total_count, 1)
            self.assertEqual(loaded.valid_count, 1)
            self.assertEqual(loaded.valid_candidates[0].candidate_id, "1")
            self.assertEqual(loaded.valid_candidates[0].name, "Aarav Reddy")
            self.assertEqual(loaded.valid_candidates[0].email, "aarav@example.com")

    def test_resume_skips_already_sent_and_preserves_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_path = tmp_dir / "candidates.csv"
            csv_path.write_text(
                "candidate_id,name,email,company_or_event,email_status\n"
                "VBIT-001,Aarav Reddy,aarav@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-002,Aadhya Gupta,aadhya@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-003,Aditya Mehta,aditya@example.com,VBIT Tech Coding Round,PENDING\n",
                encoding="utf-8",
            )
            log_path = tmp_dir / "campaign_log.csv"
            log_path.write_text(
                "candidate_id,name,email,status,sent_timestamp,error_message\n"
                "VBIT-001,Aarav Reddy,aarav@example.com,SENT,2026-01-01T00:00:00Z,\n"
                "VBIT-002,Aadhya Gupta,aadhya@example.com,FAILED,,Temporary error\n",
                encoding="utf-8",
            )

            loaded = load_candidates(csv_path)
            store = CampaignLogStore(log_path)
            store.load_existing()
            store.initialize_candidates(loaded.all_candidates)

            self.assertTrue(store.is_already_sent(loaded.all_candidates[0]))
            self.assertFalse(store.is_already_sent(loaded.all_candidates[1]))
            self.assertFalse(store.is_already_sent(loaded.all_candidates[2]))

            entry_1 = store.get_entry(loaded.all_candidates[0])
            entry_2 = store.get_entry(loaded.all_candidates[1])
            entry_3 = store.get_entry(loaded.all_candidates[2])
            assert entry_1 and entry_2 and entry_3
            self.assertEqual(entry_1.status, STATUS_SENT)
            self.assertEqual(entry_2.status, STATUS_PENDING)
            self.assertEqual(entry_3.status, STATUS_PENDING)


class TestEmailTemplate(unittest.TestCase):
    def test_template_personalization_and_no_cc_bcc(self) -> None:
        template = EmailTemplate()
        msg = template.build_message(
            sender_email="team@example.com",
            sender_name="Team VBIT",
            recipient_email="aarav@example.com",
            recipient_name="Aarav\r\nReddy",
        )
        self.assertEqual(msg["Subject"], "Welcome to VBIT Tech Coding Round!")
        self.assertEqual(msg.get_all("To"), ["aarav@example.com"])
        self.assertIsNone(msg["Cc"])
        self.assertIsNone(msg["Bcc"])
        payload = msg.get_payload(decode=True).decode("utf-8")
        self.assertIn("Dear Aarav Reddy,", payload)
        self.assertIn("Welcome to VBIT Tech Coding Round!", payload)
        self.assertIn("Regards,\nTeam VBIT", payload)


class TestEmailSender(unittest.TestCase):
    def test_transient_retry_then_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp), dry_run=False)
            template = EmailTemplate()
            msg = template.build_message(
                sender_email=config.sender_email,
                sender_name=config.sender_name,
                recipient_email="aarav@example.com",
                recipient_name="Aarav Reddy",
            )

            mock_server = MagicMock()
            mock_server.send_message.side_effect = [
                smtplib.SMTPResponseException(450, b"Temporary busy"),
                {},
            ]

            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                with EmailSender(config, sleep_fn=lambda _: None) as sender:
                    sender.send_email(msg, "aarav@example.com")

            self.assertEqual(mock_server.send_message.call_count, 2)
            mock_server.starttls.assert_called_once()
            mock_server.login.assert_called_once_with(
                config.sender_email, config.gmail_app_password
            )

    def test_provider_quota_halts_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp), dry_run=False)
            template = EmailTemplate()
            msg = template.build_message(
                sender_email=config.sender_email,
                sender_name=config.sender_name,
                recipient_email="aarav@example.com",
                recipient_name="Aarav Reddy",
            )

            mock_server = MagicMock()
            mock_server.send_message.side_effect = smtplib.SMTPDataError(
                550, b"5.4.5 Daily user sending limit exceeded."
            )

            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                with EmailSender(config, sleep_fn=lambda _: None) as sender:
                    with self.assertRaises(ProviderThrottledError):
                        sender.send_email(msg, "aarav@example.com")

    def test_auth_failure_raises_authentication_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp), dry_run=False)
            mock_server = MagicMock()
            mock_server.login.side_effect = smtplib.SMTPAuthenticationError(
                535, b"5.7.8 Username and Password not accepted"
            )

            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                with self.assertRaises(AuthenticationError):
                    EmailSender(config).verify_connection()

    def test_recipient_refused_raises_recipient_delivery_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _make_config(Path(tmp), dry_run=False)
            template = EmailTemplate()
            msg = template.build_message(
                sender_email=config.sender_email,
                sender_name=config.sender_name,
                recipient_email="baduser@example.com",
                recipient_name="Bad User",
            )

            mock_server = MagicMock()
            mock_server.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                {"baduser@example.com": (550, b"5.1.1 User unknown")}
            )

            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                with EmailSender(config, sleep_fn=lambda _: None) as sender:
                    with self.assertRaises(RecipientDeliveryError):
                        sender.send_email(msg, "baduser@example.com")


class TestEndToEndDryRun(unittest.TestCase):
    def test_dry_run_100_candidates_preserves_live_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_path = tmp_dir / "candidates_100.csv"
            lines = ["candidate_id,name,email,company_or_event,email_status"]
            for i in range(1, 101):
                lines.append(
                    f"VBIT-{i:03d},Candidate {i},cand{i:03d}@example.com,VBIT Tech Coding Round,PENDING"
                )
            csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            live_log = tmp_dir / "email_campaign_log.csv"
            live_log.write_text(
                "candidate_id,name,email,status,sent_timestamp,error_message\n",
                encoding="utf-8",
            )
            dry_log = tmp_dir / "dry_run_log.csv"
            app_log = tmp_dir / "campaign.log"

            config = CampaignConfig(
                smtp_server="smtp.gmail.com",
                smtp_port=587,
                use_tls=True,
                sender_email="",
                sender_name="Team VBIT",
                gmail_app_password="",
                dry_run=True,
                batch_size=0,
                send_delay_seconds=0.0,
                max_retries=1,
                retry_backoff_seconds=0.0,
                smtp_timeout_seconds=10,
                input_csv_path=csv_path,
                log_csv_path=live_log,
                dry_run_log_csv_path=dry_log,
                app_log_path=app_log,
            )

            exit_code = campaign_main.run_campaign(config)
            self.assertEqual(exit_code, 0)
            self.assertTrue(dry_log.exists())

            with dry_log.open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 100)
            self.assertTrue(all(r["status"] == STATUS_SENT for r in rows))

            # Production log must remain untouched during dry-run.
            with live_log.open("r", encoding="utf-8", newline="") as f:
                live_rows = list(csv.DictReader(f))
            self.assertEqual(len(live_rows), 0)

    def test_load_config_defaults_dry_run_true(self) -> None:
        cfg = load_config(env_path=PROJECT_ROOT / ".env.example")
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.batch_size, 0)
        self.assertEqual(cfg.smtp_server, "smtp.gmail.com")
        self.assertEqual(cfg.smtp_port, 587)
        self.assertTrue(cfg.use_tls)

    def test_default_processes_all_candidates_in_csv_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_path = tmp_dir / "candidates_106.csv"
            lines = ["candidate_id,name,email,company_or_event,email_status"]
            for i in range(1, 107):
                lines.append(
                    f"VBIT-{i:03d},Candidate {i},cand{i:03d}@example.com,VBIT Tech Coding Round,PENDING"
                )
            csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            config = _make_config(tmp_dir, dry_run=False, batch_size=0)
            config = CampaignConfig(**{**config.__dict__, "input_csv_path": csv_path})

            mock_server = MagicMock()
            mock_server.send_message.return_value = {}
            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                exit_code = campaign_main.run_campaign(config, auto_confirm=True)
            self.assertEqual(exit_code, 0)
            self.assertEqual(mock_server.send_message.call_count, 106)

    def test_batch_size_100_at_a_time_and_resume_next_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_path = tmp_dir / "candidates_105.csv"
            lines = ["candidate_id,name,email,company_or_event,email_status"]
            for i in range(1, 106):
                lines.append(
                    f"VBIT-{i:03d},Candidate {i},cand{i:03d}@example.com,VBIT Tech Coding Round,PENDING"
                )
            csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            config = CampaignConfig(
                smtp_server="smtp.gmail.com",
                smtp_port=587,
                use_tls=True,
                sender_email="sender@example.com",
                sender_name="Team VBIT",
                gmail_app_password="abcd1234efgh5678",
                dry_run=False,
                batch_size=100,
                send_delay_seconds=0.0,
                max_retries=1,
                retry_backoff_seconds=0.0,
                smtp_timeout_seconds=10,
                input_csv_path=csv_path,
                log_csv_path=tmp_dir / "campaign_log.csv",
                dry_run_log_csv_path=tmp_dir / "dry_run_log.csv",
                app_log_path=tmp_dir / "campaign.log",
            )

            # Batch 1: sends exactly 100 emails, leaving 5 PENDING
            mock_server_1 = MagicMock()
            mock_server_1.send_message.return_value = {}
            with patch("email_sender.smtplib.SMTP", return_value=mock_server_1):
                exit_1 = campaign_main.run_campaign(config, auto_confirm=True)
            self.assertEqual(exit_1, 0)
            self.assertEqual(mock_server_1.send_message.call_count, 100)

            with config.log_csv_path.open("r", encoding="utf-8", newline="") as f:
                statuses_1 = {r["candidate_id"]: r["status"] for r in csv.DictReader(f)}
            self.assertEqual(sum(1 for s in statuses_1.values() if s == STATUS_SENT), 100)
            self.assertEqual(sum(1 for s in statuses_1.values() if s == STATUS_PENDING), 5)

            # Batch 2: sends the remaining 5 emails
            mock_server_2 = MagicMock()
            mock_server_2.send_message.return_value = {}
            with patch("email_sender.smtplib.SMTP", return_value=mock_server_2):
                exit_2 = campaign_main.run_campaign(config, auto_confirm=True)
            self.assertEqual(exit_2, 0)
            self.assertEqual(mock_server_2.send_message.call_count, 5)

            with config.log_csv_path.open("r", encoding="utf-8", newline="") as f:
                statuses_2 = {r["candidate_id"]: r["status"] for r in csv.DictReader(f)}
            self.assertEqual(sum(1 for s in statuses_2.values() if s == STATUS_SENT), 105)

    def test_live_campaign_halts_on_throttle_and_resumes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_path = tmp_dir / "candidates.csv"
            csv_path.write_text(
                "candidate_id,name,email,company_or_event,email_status\n"
                "VBIT-001,Aarav Reddy,aarav@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-002,Aadhya Gupta,aadhya@example.com,VBIT Tech Coding Round,PENDING\n"
                "VBIT-003,Aditya Mehta,aditya@example.com,VBIT Tech Coding Round,PENDING\n",
                encoding="utf-8",
            )
            config = _make_config(tmp_dir, dry_run=False)

            mock_server = MagicMock()
            # Run 1: 1st succeeds, 2nd triggers Gmail daily quota throttle, 3rd not attempted
            mock_server.send_message.side_effect = [
                {},
                smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded."),
            ]

            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                exit_code_1 = campaign_main.run_campaign(config, auto_confirm=True)
            self.assertEqual(exit_code_1, 1)
            self.assertEqual(mock_server.send_message.call_count, 2)

            with config.log_csv_path.open("r", encoding="utf-8", newline="") as f:
                rows_after_run1 = {r["candidate_id"]: r["status"] for r in csv.DictReader(f)}
            self.assertEqual(rows_after_run1["VBIT-001"], STATUS_SENT)
            self.assertEqual(rows_after_run1["VBIT-002"], STATUS_FAILED)
            self.assertEqual(rows_after_run1["VBIT-003"], STATUS_PENDING)

            # Run 2: resumes and sends ONLY VBIT-002 and VBIT-003 (VBIT-001 is skipped)
            mock_server_2 = MagicMock()
            mock_server_2.send_message.return_value = {}
            with patch("email_sender.smtplib.SMTP", return_value=mock_server_2):
                exit_code_2 = campaign_main.run_campaign(config, auto_confirm=True)
            self.assertEqual(exit_code_2, 0)
            self.assertEqual(mock_server_2.send_message.call_count, 2)

            with config.log_csv_path.open("r", encoding="utf-8", newline="") as f:
                rows_after_run2 = {r["candidate_id"]: r["status"] for r in csv.DictReader(f)}
            self.assertEqual(rows_after_run2["VBIT-001"], STATUS_SENT)
            self.assertEqual(rows_after_run2["VBIT-002"], STATUS_SENT)
            self.assertEqual(rows_after_run2["VBIT-003"], STATUS_SENT)

    def test_fresh_flag_resends_previously_sent_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            csv_path = tmp_dir / "candidates.csv"
            csv_path.write_text(
                "candidate_id,name,email,company_or_event,email_status\n"
                "1,Aarav Reddy,aarav@example.com,VBIT Tech Coding Round,PENDING\n"
                "2,Aadhya Gupta,aadhya@example.com,VBIT Tech Coding Round,PENDING\n",
                encoding="utf-8",
            )
            config = _make_config(tmp_dir, dry_run=False)
            config.log_csv_path.write_text(
                "candidate_id,name,email,status,sent_timestamp,error_message\n"
                "1,Aarav Reddy,aarav@example.com,SENT,2026-01-01T00:00:00Z,\n"
                "2,Aadhya Gupta,aadhya@example.com,SENT,2026-01-01T00:00:00Z,\n",
                encoding="utf-8",
            )

            mock_server = MagicMock()
            mock_server.send_message.return_value = {}
            with patch("email_sender.smtplib.SMTP", return_value=mock_server):
                exit_code = campaign_main.run_campaign(config, auto_confirm=True, fresh=True)

            self.assertEqual(exit_code, 0)
            self.assertEqual(mock_server.send_message.call_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
