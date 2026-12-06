"""CSV ingestion, validation, deduplication, and campaign log persistence."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import tempfile
from typing import Iterable
import xml.etree.ElementTree as ET
import zipfile


REQUIRED_COLUMNS: tuple[str, ...] = (
    "candidate_id",
    "name",
    "email",
    "company_or_event",
    "email_status",
)

LOG_COLUMNS: tuple[str, ...] = (
    "candidate_id",
    "name",
    "email",
    "status",
    "sent_timestamp",
    "error_message",
)

STATUS_PENDING = "PENDING"
STATUS_SENT = "SENT"
STATUS_FAILED = "FAILED"
STATUS_SKIPPED = "SKIPPED"

UNAUTHORIZED_INPUT_STATUSES = {
    "UNSUBSCRIBED",
    "OPT_OUT",
    "OPTOUT",
    "DO_NOT_CONTACT",
    "DNC",
    "UNAUTHORIZED",
    "BOUNCED",
    "BLOCKED",
    "INVALID",
    "SKIPPED",
}

# Practical RFC-aligned email regex checking local-part, domain labels, and >= 2-char TLD.
_EMAIL_REGEX = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}$"
)


@dataclass
class Candidate:
    """Represents a single candidate record parsed from the input CSV."""

    row_number: int
    candidate_id: str
    name: str
    email: str
    company_or_event: str
    email_status: str
    is_valid: bool
    validation_error: str = ""

    @property
    def normalized_email(self) -> str:
        """Return lowercased, trimmed email for comparison and deduplication."""
        return self.email.strip().lower()


@dataclass
class CampaignLogEntry:
    """Represents a tracked state entry in the campaign CSV log."""

    candidate_id: str
    name: str
    email: str
    status: str
    sent_timestamp: str = ""
    error_message: str = ""


@dataclass
class LoadedCandidates:
    """Result of loading and validating an input candidate CSV file."""

    all_candidates: list[Candidate]
    valid_candidates: list[Candidate]
    invalid_candidates: list[Candidate]

    @property
    def total_count(self) -> int:
        return len(self.all_candidates)

    @property
    def valid_count(self) -> int:
        return len(self.valid_candidates)

    @property
    def invalid_count(self) -> int:
        return len(self.invalid_candidates)


def is_valid_email(email: str) -> bool:
    """Validate an email address format and basic length/header-safety constraints."""
    if not email:
        return False
    stripped = email.strip()
    if len(stripped) > 254 or any(ch in stripped for ch in ("\r", "\n", " ", "\t")):
        return False
    if ".." in stripped.split("@")[0]:
        return False
    return bool(_EMAIL_REGEX.match(stripped))


def utc_timestamp_iso() -> str:
    """Return the current UTC timestamp formatted in ISO-8601."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_XLSX_NS_URI = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_NS = {"m": _XLSX_NS_URI}


def _xlsx_col_index(cell_ref: str) -> int:
    """Convert an Excel cell reference (e.g., 'C4') to a zero-based column index."""
    idx = 0
    for ch in cell_ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return max(idx - 1, 0)


def _read_xlsx_rows(xlsx_path: Path) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Parse the first worksheet of an .xlsx file into headers and numbered row dicts."""
    with zipfile.ZipFile(xlsx_path) as archive:
        if "xl/worksheets/sheet1.xml" not in archive.namelist():
            raise ValueError(f"Excel workbook has no worksheet at xl/worksheets/sheet1.xml: {xlsx_path}")

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            ss_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for si in ss_root.findall("m:si", _XLSX_NS):
                text = "".join(t.text or "" for t in si.iter(f"{{{_XLSX_NS_URI}}}t"))
                shared_strings.append(text)

        sheet_root = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        raw_rows: list[tuple[int, list[str]]] = []
        for row_idx, row_elem in enumerate(sheet_root.findall(".//m:sheetData/m:row", _XLSX_NS), start=1):
            cells: dict[int, str] = {}
            for cell in row_elem.findall("m:c", _XLSX_NS):
                ref = cell.attrib.get("r", "")
                col_idx = _xlsx_col_index(ref) if ref else len(cells)
                ctype = cell.attrib.get("t", "")
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in cell.iter(f"{{{_XLSX_NS_URI}}}t"))
                else:
                    v_elem = cell.find("m:v", _XLSX_NS)
                    val = v_elem.text if (v_elem is not None and v_elem.text is not None) else ""
                    if ctype == "s" and val != "":
                        val = shared_strings[int(val)]
                cells[col_idx] = val.strip()

            if cells:
                max_col = max(cells)
                values = [cells.get(i, "") for i in range(max_col + 1)]
                if any(values):
                    row_num = int(row_elem.attrib.get("r", row_idx))
                    raw_rows.append((row_num, values))

    if not raw_rows:
        raise ValueError(f"Input Excel file is empty or missing a header row: {xlsx_path}")

    headers = [h.strip() for h in raw_rows[0][1]]
    dict_rows: list[tuple[int, dict[str, str]]] = []
    for row_num, values in raw_rows[1:]:
        row_dict = {
            headers[i]: (values[i].strip() if i < len(values) else "")
            for i in range(len(headers))
            if headers[i]
        }
        dict_rows.append((row_num, row_dict))
    return headers, dict_rows


def _read_input_rows(input_path: Path) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Read header names and numbered row dicts from either a CSV or Excel (.xlsx) file."""
    if input_path.suffix.lower() == ".xlsx" or zipfile.is_zipfile(input_path):
        return _read_xlsx_rows(input_path)

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"Input CSV file is empty or missing a header row: {input_path}")
        headers = [h.strip() for h in reader.fieldnames]
        rows: list[tuple[int, dict[str, str]]] = []
        for row_num, raw_row in enumerate(reader, start=2):
            row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
            if any(row.values()):
                rows.append((row_num, row))
        return headers, rows


def load_candidates(csv_path: Path) -> LoadedCandidates:
    """Read and validate candidate records from a CSV or Excel (.xlsx) file.

    Validates required columns, missing candidate IDs/names/emails, email format,
    unauthorized contact statuses, and duplicate email addresses.
    """
    if not csv_path.exists():
        raise FileNotFoundError(f"Input CSV file not found: {csv_path}")

    all_candidates: list[Candidate] = []
    valid_candidates: list[Candidate] = []
    invalid_candidates: list[Candidate] = []
    seen_emails: dict[str, str] = {}

    normalized_headers, rows = _read_input_rows(csv_path)
    missing_columns = [col for col in REQUIRED_COLUMNS if col not in normalized_headers]
    if missing_columns:
        raise ValueError(
            f"Input file is missing required columns: {', '.join(missing_columns)}"
        )

    for row_num, row in rows:
        candidate_id = row.get("candidate_id", "")
        name = row.get("name", "")
        email = row.get("email", "")
        company_or_event = row.get("company_or_event", "")
        email_status = row.get("email_status", STATUS_PENDING).upper() or STATUS_PENDING

        error_reason = ""
        if not candidate_id:
            error_reason = "Missing candidate_id"
        elif not name:
            error_reason = "Missing candidate name"
        elif not email:
            error_reason = "Missing email address"
        elif not is_valid_email(email):
            error_reason = f"Invalid email format: {email}"
        elif email_status in UNAUTHORIZED_INPUT_STATUSES:
            error_reason = f"Unauthorized or opted-out email_status: {email_status}"
        else:
            norm_email = email.lower()
            if norm_email in seen_emails:
                first_id = seen_emails[norm_email]
                error_reason = f"Duplicate email address (first seen on {first_id})"
            else:
                seen_emails[norm_email] = candidate_id

        is_valid = error_reason == ""
        candidate = Candidate(
            row_number=row_num,
            candidate_id=candidate_id or f"ROW-{row_num}",
            name=name,
            email=email,
            company_or_event=company_or_event,
            email_status=email_status,
            is_valid=is_valid,
            validation_error=error_reason,
        )
        all_candidates.append(candidate)
        if is_valid:
            valid_candidates.append(candidate)
        else:
            invalid_candidates.append(candidate)

    return LoadedCandidates(
        all_candidates=all_candidates,
        valid_candidates=valid_candidates,
        invalid_candidates=invalid_candidates,
    )


class CampaignLogStore:
    """Manages persistent CSV tracking logs with atomic writes after every attempt."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self._entries: dict[str, CampaignLogEntry] = {}
        self._sent_emails: set[str] = set()
        self._sent_candidate_ids: set[str] = set()

    def load_existing(self) -> None:
        """Load any existing campaign log entries to support safe resume."""
        self._entries.clear()
        self._sent_emails.clear()
        self._sent_candidate_ids.clear()

        if not self.log_path.exists():
            return

        with self.log_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                return
            for raw_row in reader:
                row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
                if not any(row.values()):
                    continue
                candidate_id = row.get("candidate_id", "")
                email = row.get("email", "")
                status = row.get("status", STATUS_PENDING).upper()
                entry = CampaignLogEntry(
                    candidate_id=candidate_id,
                    name=row.get("name", ""),
                    email=email,
                    status=status,
                    sent_timestamp=row.get("sent_timestamp", ""),
                    error_message=row.get("error_message", ""),
                )
                key = self._make_key(candidate_id, email)
                self._entries[key] = entry
                if status == STATUS_SENT:
                    if email:
                        self._sent_emails.add(email.lower())
                    if candidate_id:
                        self._sent_candidate_ids.add(candidate_id)

    def initialize_candidates(self, candidates: Iterable[Candidate]) -> None:
        """Ensure all candidates from the current input CSV are represented in the log.

        Existing SENT records are preserved intact so restarts never re-send emails.
        """
        for candidate in candidates:
            key = self._make_key(candidate.candidate_id, candidate.email)
            existing = self._entries.get(key)

            if existing and existing.status == STATUS_SENT:
                continue

            if self.is_already_sent(candidate):
                # Preserve SENT state even if key differs slightly (e.g., candidate_id changed for same email)
                if key not in self._entries:
                    self._entries[key] = CampaignLogEntry(
                        candidate_id=candidate.candidate_id,
                        name=candidate.name,
                        email=candidate.email,
                        status=STATUS_SENT,
                        sent_timestamp=existing.sent_timestamp if existing else "",
                        error_message="",
                    )
                continue

            if not candidate.is_valid:
                self._entries[key] = CampaignLogEntry(
                    candidate_id=candidate.candidate_id,
                    name=candidate.name,
                    email=candidate.email,
                    status=STATUS_SKIPPED,
                    sent_timestamp="",
                    error_message=candidate.validation_error,
                )
            elif candidate.email_status == STATUS_SENT:
                self._entries[key] = CampaignLogEntry(
                    candidate_id=candidate.candidate_id,
                    name=candidate.name,
                    email=candidate.email,
                    status=STATUS_SENT,
                    sent_timestamp="",
                    error_message="",
                )
                if candidate.email:
                    self._sent_emails.add(candidate.normalized_email)
                self._sent_candidate_ids.add(candidate.candidate_id)
            else:
                self._entries[key] = CampaignLogEntry(
                    candidate_id=candidate.candidate_id,
                    name=candidate.name,
                    email=candidate.email,
                    status=STATUS_PENDING,
                    sent_timestamp="",
                    error_message="",
                )

        self.flush()

    def is_already_sent(self, candidate: Candidate) -> bool:
        """Check whether a candidate was already successfully emailed in this or a prior run."""
        if candidate.email_status == STATUS_SENT:
            return True
        if candidate.candidate_id in self._sent_candidate_ids:
            return True
        if candidate.normalized_email and candidate.normalized_email in self._sent_emails:
            return True
        return False

    def record_attempt(
        self,
        candidate: Candidate,
        status: str,
        error_message: str = "",
        sent_timestamp: str = "",
    ) -> None:
        """Update a candidate's status and immediately flush the CSV log to disk."""
        key = self._make_key(candidate.candidate_id, candidate.email)
        timestamp = sent_timestamp or (utc_timestamp_iso() if status == STATUS_SENT else "")
        self._entries[key] = CampaignLogEntry(
            candidate_id=candidate.candidate_id,
            name=candidate.name,
            email=candidate.email,
            status=status,
            sent_timestamp=timestamp,
            error_message=error_message,
        )
        if status == STATUS_SENT:
            if candidate.normalized_email:
                self._sent_emails.add(candidate.normalized_email)
            self._sent_candidate_ids.add(candidate.candidate_id)
        self.flush()

    def get_entry(self, candidate: Candidate) -> CampaignLogEntry | None:
        """Return the tracked log entry for a candidate if present."""
        return self._entries.get(self._make_key(candidate.candidate_id, candidate.email))

    def flush(self) -> None:
        """Atomically persist all log entries to the CSV file."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".tmp_campaign_log_",
            suffix=".csv",
            dir=str(self.log_path.parent),
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(LOG_COLUMNS))
                writer.writeheader()
                for entry in self._entries.values():
                    writer.writerow(
                        {
                            "candidate_id": entry.candidate_id,
                            "name": entry.name,
                            "email": entry.email,
                            "status": entry.status,
                            "sent_timestamp": entry.sent_timestamp,
                            "error_message": entry.error_message,
                        }
                    )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.log_path)
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _make_key(candidate_id: str, email: str) -> str:
        """Create a stable key for deduplicating log entries across restarts."""
        norm_id = candidate_id.strip()
        norm_email = email.strip().lower()
        return f"{norm_id}::{norm_email}"
