"""Entry point and campaign orchestrator for the Personalized Email Campaign."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys
import time
from typing import Sequence

from config import CampaignConfig, load_config
from csv_handler import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_SKIPPED,
    CampaignLogStore,
    Candidate,
    load_candidates,
)
from email_sender import (
    AuthenticationError,
    EmailSender,
    EmailSendError,
    ProviderThrottledError,
    RecipientDeliveryError,
)
from email_template import EmailTemplate


def setup_logging(app_log_path: Path) -> logging.Logger:
    """Configure file-based structured application logging."""
    app_log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("email_campaign")
    logger.setLevel(logging.INFO)
    for existing_handler in list(logger.handlers):
        existing_handler.close()
        logger.removeHandler(existing_handler)

    file_handler = logging.FileHandler(app_log_path, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    return logger


def teardown_logging(logger: logging.Logger) -> None:
    """Close and detach all handlers from the campaign logger."""
    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
        logger.removeHandler(handler)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Personalized Email Campaign Automation (VBIT Tech Coding Round)"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Run a live email campaign (overrides DRY_RUN=true default).",
    )
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Run in safe dry-run simulation mode (default).",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip interactive confirmation prompt in --live mode.",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Optional path to input candidate CSV file.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="Optional delay in seconds between consecutive emails.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max emails to send in this run (overrides BATCH_SIZE; 0 = all candidates in CSV).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Start a fresh live campaign, ignoring previous SENT records in email_campaign_log.csv.",
    )
    return parser.parse_args(argv)


def confirm_live_campaign(config: CampaignConfig, eligible_count: int) -> bool:
    """Prompt the user for explicit confirmation before sending live emails."""
    print("\n" + "=" * 60)
    print("LIVE CAMPAIGN CONFIRMATION REQUIRED")
    print("=" * 60)
    print(f"SMTP Server      : {config.smtp_server}:{config.smtp_port} (STARTTLS={config.use_tls})")
    print(f"Sender Email     : {config.sender_email}")
    print(f"Input CSV        : {config.input_csv_path}")
    print(f"Tracking Log     : {config.log_csv_path}")
    print(f"Eligible Emails  : {eligible_count}")
    print(f"Delay Per Email  : {config.send_delay_seconds:.1f}s")
    print("=" * 60)
    answer = input("Type 'YES' to start sending live emails (anything else cancels): ").strip()
    return answer == "YES"


def run_campaign(
    config: CampaignConfig,
    auto_confirm: bool = False,
    limit: int | None = None,
    fresh: bool = False,
) -> int:
    """Execute the personalized email campaign and return process exit code."""
    logger = setup_logging(config.app_log_path)
    try:
        return _execute_campaign(
            config,
            logger,
            auto_confirm=auto_confirm,
            limit=limit,
            fresh=fresh,
        )
    finally:
        teardown_logging(logger)


def _execute_campaign(
    config: CampaignConfig,
    logger: logging.Logger,
    auto_confirm: bool = False,
    limit: int | None = None,
    fresh: bool = False,
) -> int:
    """Internal campaign execution wrapped by logger lifecycle management."""
    logger.info(
        "Starting campaign (dry_run=%s, fresh=%s, input=%s)",
        config.dry_run,
        fresh,
        config.input_csv_path,
    )

    if limit is not None and limit < 0:
        print("Error: --limit cannot be negative.", file=sys.stderr)
        return 1

    if not config.dry_run:
        try:
            config.validate_for_live_send()
        except ValueError as exc:
            print(f"Configuration Error:\n{exc}", file=sys.stderr)
            logger.error("Configuration validation failed: %s", exc)
            return 1

    try:
        loaded = load_candidates(config.input_csv_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"CSV Error: {exc}", file=sys.stderr)
        logger.error("Failed to load CSV: %s", exc)
        return 1

    active_log_path = config.dry_run_log_csv_path if config.dry_run else config.log_csv_path
    log_store = CampaignLogStore(active_log_path)
    if not config.dry_run and not fresh:
        log_store.load_existing()

    already_sent_candidates: list[Candidate] = []
    eligible_candidates: list[Candidate] = []
    for candidate in loaded.valid_candidates:
        if not config.dry_run and not fresh and log_store.is_already_sent(candidate):
            already_sent_candidates.append(candidate)
        else:
            eligible_candidates.append(candidate)

    effective_limit = limit if limit is not None else config.batch_size
    if effective_limit > 0:
        eligible_to_process = eligible_candidates[:effective_limit]
    else:
        eligible_to_process = eligible_candidates

    print("Personalized Email Campaign Started\n")
    if config.dry_run:
        print("[MODE: DRY-RUN] Simulation only — no real emails will be sent.")
        print(f"[DRY-RUN LOG] Writing simulation log to: {active_log_path}\n")
    else:
        mode_note = " (FRESH RUN — ignoring prior SENT log)" if fresh else ""
        print(f"[MODE: LIVE] Real emails will be sent via SMTP.{mode_note}\n")

    print(f"Total Candidates: {loaded.total_count}")
    print(f"Valid Candidates: {loaded.valid_count}")
    print(f"Invalid Candidates: {loaded.invalid_count}")
    if already_sent_candidates:
        print(f"Already Sent (Resumed/Skipped): {len(already_sent_candidates)}")
    if effective_limit > 0 and len(eligible_candidates) > len(eligible_to_process):
        print(
            f"Batch Limit: {effective_limit} emails per run "
            f"({len(eligible_to_process)} in this batch, "
            f"{len(eligible_candidates) - len(eligible_to_process)} queued for next run)"
        )
    print()

    for invalid in loaded.invalid_candidates:
        logger.warning(
            "Skipped invalid candidate row=%d id=%s email=%s reason=%s",
            invalid.row_number,
            invalid.candidate_id,
            invalid.email,
            invalid.validation_error,
        )

    if not eligible_to_process:
        log_store.initialize_candidates(loaded.all_candidates)
        print("No pending eligible candidates to process.")
        _print_final_report(
            loaded.all_candidates,
            log_store,
            halted=False,
        )
        return 0

    if not config.dry_run and not auto_confirm:
        if not confirm_live_campaign(config, len(eligible_to_process)):
            print("\nCampaign cancelled by user before sending any emails.")
            logger.info("Live campaign cancelled by user at confirmation prompt.")
            return 0

    log_store.initialize_candidates(loaded.all_candidates)

    template = EmailTemplate()
    effective_sender_email = config.sender_email or "dry-run@example.com"
    total_to_send = len(eligible_to_process)
    halted_reason = ""
    exit_code = 0

    try:
        with EmailSender(config) as sender:
            if not config.dry_run:
                print("SMTP connection and authentication verified.\n")

            for index, candidate in enumerate(eligible_to_process, start=1):
                prefix = f"[{index}/{total_to_send}] Sending email to {candidate.name}..."
                try:
                    message = template.build_message(
                        sender_email=effective_sender_email,
                        sender_name=config.sender_name,
                        recipient_email=candidate.email,
                        recipient_name=candidate.name,
                    )
                    sender.send_email(message, candidate.email)

                    if config.dry_run:
                        log_store.record_attempt(
                            candidate,
                            status=STATUS_SENT,
                            error_message="DRY-RUN simulation (no email sent)",
                        )
                        print(f"{prefix} SENT (DRY-RUN)")
                    else:
                        log_store.record_attempt(candidate, status=STATUS_SENT)
                        print(f"{prefix} SENT")

                except AuthenticationError as exc:
                    log_store.record_attempt(candidate, status=STATUS_FAILED, error_message=str(exc))
                    print(f"{prefix} FAILED ({exc})")
                    logger.error("Authentication error: %s", exc)
                    halted_reason = str(exc)
                    exit_code = 1
                    break

                except ProviderThrottledError as exc:
                    # Leave as FAILED or PENDING? Record failure reason and halt immediately
                    # so remaining candidates stay PENDING and campaign respects provider limits.
                    log_store.record_attempt(candidate, status=STATUS_FAILED, error_message=str(exc))
                    print(f"{prefix} FAILED - CAMPAIGN HALTED ({exc})")
                    logger.error("Provider throttling/rejection detected: %s", exc)
                    halted_reason = str(exc)
                    exit_code = 1
                    break

                except (RecipientDeliveryError, EmailSendError, ValueError) as exc:
                    log_store.record_attempt(candidate, status=STATUS_FAILED, error_message=str(exc))
                    print(f"{prefix} FAILED ({exc})")
                    logger.error(
                        "Failed sending to candidate_id=%s email=%s: %s",
                        candidate.candidate_id,
                        candidate.email,
                        exc,
                    )

                if index < total_to_send and config.send_delay_seconds > 0:
                    delay = min(config.send_delay_seconds, 0.05) if config.dry_run else config.send_delay_seconds
                    time.sleep(delay)

    except AuthenticationError as exc:
        print(f"\nSMTP Authentication Error: {exc}", file=sys.stderr)
        logger.error("SMTP authentication failed during startup: %s", exc)
        return 1
    except EmailSendError as exc:
        print(f"\nSMTP Connection Error: {exc}", file=sys.stderr)
        logger.error("SMTP connection failed during startup: %s", exc)
        return 1
    except KeyboardInterrupt:
        print("\nCampaign interrupted by user (Ctrl+C). Progress has been saved.")
        logger.warning("Campaign interrupted by user (KeyboardInterrupt).")
        halted_reason = "Interrupted by user (Ctrl+C)"
        exit_code = 130

    if halted_reason:
        print(f"\nNotice: Campaign stopped early — {halted_reason}")
        if not config.dry_run:
            print("You can safely re-run the script later to resume remaining candidates.")

    _print_final_report(
        loaded.all_candidates,
        log_store,
        halted=(halted_reason != ""),
    )
    return exit_code


def _print_final_report(
    all_candidates: list[Candidate],
    log_store: CampaignLogStore,
    halted: bool,
) -> None:
    """Compute and print final campaign statistics."""
    sent_count = 0
    failed_count = 0
    skipped_count = 0
    remaining_count = 0

    for candidate in all_candidates:
        entry = log_store.get_entry(candidate)
        status = entry.status if entry else STATUS_PENDING
        if status == STATUS_SENT:
            sent_count += 1
        elif status == STATUS_FAILED:
            failed_count += 1
        elif status == STATUS_SKIPPED:
            skipped_count += 1
        else:
            remaining_count += 1

    print("\nFinal Report:\n")
    print(f"Total Candidates: {len(all_candidates)}")
    print(f"Successfully Sent: {sent_count}")
    print(f"Failed: {failed_count}")
    print(f"Skipped: {skipped_count}")
    print(f"Remaining: {remaining_count}")
    print()
    if halted:
        print("Campaign Stopped (Resume Supported)!")
    elif remaining_count > 0:
        print(f"Batch Completed! Re-run to send the remaining {remaining_count} candidate(s).")
    else:
        print("Campaign Completed!")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)

    dry_run_override: bool | None = None
    if args.live:
        dry_run_override = False
    elif args.dry_run:
        dry_run_override = True

    try:
        config = load_config(
            dry_run_override=dry_run_override,
            input_csv_override=args.csv,
            send_delay_override=args.delay,
        )
    except ValueError as exc:
        print(f"Configuration Error: {exc}", file=sys.stderr)
        return 1

    return run_campaign(
        config,
        auto_confirm=args.yes,
        limit=args.limit,
        fresh=args.fresh,
    )


if __name__ == "__main__":
    raise SystemExit(main())
