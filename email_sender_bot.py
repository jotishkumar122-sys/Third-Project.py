#!/usr/bin/env python3
"""
email_sender_bot.py — Send personalized automated emails (with optional
attachments) to a list of recipients read from a CSV file.

Security note on passwords
---------------------------
This script NEVER accepts your email password as a plain command-line
argument (that would leak it into shell history and process listings).
Instead it reads the password from:
  1. An environment variable (--password-env, default: EMAIL_APP_PASSWORD), or
  2. An interactive, hidden prompt (getpass) if the env var isn't set.

For Gmail specifically, you cannot use your normal account password — you
must create an "App Password":
  1. Enable 2-Step Verification on your Google account.
  2. Go to https://myaccount.google.com/apppasswords
  3. Generate an app password for "Mail" and copy the 16-character code.
  4. Use that code as the password (not your real Gmail password).

Recipient CSV format
---------------------
Must have at least an "email" column. Any other columns can be used as
placeholders in your subject/body templates, e.g. a "name" column lets you
write "Hi {name}," in the body.

    email,name,report_month
    alice@example.com,Alice,July
    bob@example.com,Bob,July

Usage
-----
    python email_sender_bot.py --recipients recipients.csv \\
        --subject "Hi {name}, your {report_month} report" \\
        --body-file body_template.txt \\
        --attachment report.pdf \\
        --sender you@gmail.com --smtp-host smtp.gmail.com --smtp-port 587

    # Dry run first (no emails actually sent, just shows what would happen):
    python email_sender_bot.py --recipients recipients.csv --subject "Test" \\
        --body "Hello {name}" --sender you@gmail.com --dry-run

Exit codes: 0 if all emails sent (or dry-run completed), 1 on a fatal setup
error, 2 if some emails failed to send after retries (see log/status file).
"""

from __future__ import annotations

import argparse
import csv
import getpass
import logging
import os
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

logger = logging.getLogger("email_sender_bot")

DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 587
DEFAULT_RETRIES = 3
DEFAULT_RETRY_DELAY = 5.0  # seconds
DEFAULT_SEND_DELAY = 1.0   # seconds between successful sends (politeness / rate limits)


# ----------------------------------------------------------------------------
# Logging / CLI
# ----------------------------------------------------------------------------

def setup_logging(verbose: bool, log_file: Optional[str]) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    handlers = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, mode="a", encoding="utf-8"))
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send personalized automated emails (with attachments) from a CSV recipient list.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--recipients", required=True, help="Path to the recipients CSV file (needs an 'email' column).")
    parser.add_argument("--subject", required=True, help='Subject line. Supports {column} placeholders from the CSV, e.g. "Hi {name}".')
    body_group = parser.add_mutually_exclusive_group(required=True)
    body_group.add_argument("--body", help="Inline email body text. Supports {column} placeholders.")
    body_group.add_argument("--body-file", help="Path to a text file containing the email body template.")
    parser.add_argument(
        "--attachment", action="append", dest="attachments", default=[],
        help="Path to a file to attach. Repeat --attachment for multiple files.",
    )
    parser.add_argument("--sender", required=True, help="Sender email address (also used as the SMTP login username).")
    parser.add_argument(
        "--password-env", default="EMAIL_APP_PASSWORD",
        help="Name of the environment variable holding the SMTP app password (default: EMAIL_APP_PASSWORD). "
             "If not set, you'll be prompted to enter it securely.",
    )
    parser.add_argument("--smtp-host", default=DEFAULT_SMTP_HOST, help=f"SMTP server host (default: {DEFAULT_SMTP_HOST}).")
    parser.add_argument("--smtp-port", type=int, default=DEFAULT_SMTP_PORT, help=f"SMTP server port (default: {DEFAULT_SMTP_PORT}).")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help=f"Retry attempts per email on failure (default: {DEFAULT_RETRIES}).")
    parser.add_argument("--retry-delay", type=float, default=DEFAULT_RETRY_DELAY, help=f"Seconds to wait between retries (default: {DEFAULT_RETRY_DELAY}).")
    parser.add_argument("--send-delay", type=float, default=DEFAULT_SEND_DELAY, help=f"Seconds to wait between emails (default: {DEFAULT_SEND_DELAY}).")
    parser.add_argument("--status-csv", default=None, help="Optional path to write a per-recipient send-status CSV report.")
    parser.add_argument("--dry-run", action="store_true", help="Build and preview emails without actually sending or connecting to SMTP.")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug-level logging.")
    parser.add_argument("--log-file", default=None, help="Optional path to also write logs to a file.")
    return parser.parse_args(argv)


# ----------------------------------------------------------------------------
# Recipients & templating
# ----------------------------------------------------------------------------

@dataclass
class SendResult:
    email: str
    status: str  # "sent", "failed", "dry-run"
    attempts: int
    error: Optional[str] = None


def load_recipients(csv_path: Path) -> list[dict]:
    if not csv_path.exists():
        raise FileNotFoundError(f"Recipients file not found: {csv_path}")
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or "email" not in [c.strip().lower() for c in reader.fieldnames]:
            raise ValueError("Recipients CSV must have an 'email' column.")
        # Normalize header casing/whitespace so {placeholders} match reliably
        rows = []
        for raw_row in reader:
            row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items()}
            rows.append(row)
    if not rows:
        raise ValueError("Recipients CSV has no data rows.")
    return rows


def render_template(template: str, row: dict) -> str:
    """Fill in {column} placeholders from the CSV row. Missing keys don't crash —
    they're left as-is so a typo is visible rather than silently swallowed."""
    class SafeDict(dict):
        def __missing__(self, key):
            return "{" + key + "}"
    return template.format_map(SafeDict(row))


def find_email_key(row: dict) -> str:
    for k in row:
        if k.lower() == "email":
            return k
    raise KeyError("email")


# ----------------------------------------------------------------------------
# Building & sending the email
# ----------------------------------------------------------------------------

def build_message(
    sender: str, recipient_email: str, subject: str, body: str, attachments: list[Path]
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient_email
    msg["Subject"] = subject
    msg.set_content(body)

    for path in attachments:
        if not path.exists():
            raise FileNotFoundError(f"Attachment not found: {path}")
        data = path.read_bytes()
        msg.add_attachment(
            data,
            maintype="application",
            subtype="octet-stream",
            filename=path.name,
        )
    return msg


def send_with_retry(
    smtp: smtplib.SMTP, msg: EmailMessage, retries: int, retry_delay: float
) -> tuple[bool, Optional[str], int]:
    """Returns (success, error_message, attempts_made)."""
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            smtp.send_message(msg)
            return True, None, attempt
        except smtplib.SMTPException as e:
            last_error = str(e)
            logger.warning("Attempt %d/%d failed for %s: %s", attempt, retries, msg["To"], e)
            if attempt < retries:
                time.sleep(retry_delay)
        except Exception as e:
            # Non-SMTP errors (e.g. network hiccup) — still worth retrying
            last_error = str(e)
            logger.warning("Attempt %d/%d failed for %s (unexpected error): %s", attempt, retries, msg["To"], e)
            if attempt < retries:
                time.sleep(retry_delay)
    return False, last_error, retries


def save_status_report(results: list[SendResult], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["email", "status", "attempts", "error"])
        writer.writeheader()
        for r in results:
            writer.writerow({"email": r.email, "status": r.status, "attempts": r.attempts, "error": r.error or ""})


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------

def main(argv=None) -> int:
    args = parse_args(argv)
    setup_logging(args.verbose, args.log_file)

    recipients_path = Path(args.recipients)
    try:
        rows = load_recipients(recipients_path)
    except (FileNotFoundError, ValueError) as e:
        logger.error("%s", e)
        return 1

    if args.body_file:
        body_path = Path(args.body_file)
        if not body_path.exists():
            logger.error("Body template file not found: %s", body_path)
            return 1
        body_template = body_path.read_text(encoding="utf-8")
    else:
        body_template = args.body

    attachment_paths = [Path(a) for a in args.attachments]
    for a in attachment_paths:
        if not a.exists():
            logger.error("Attachment not found: %s", a)
            return 1

    # Resolve password (only needed for a real send, but validate early either way)
    password = None
    if not args.dry_run:
        password = os.environ.get(args.password_env)
        if not password:
            logger.info("Env var '%s' not set — prompting for password.", args.password_env)
            password = getpass.getpass(f"SMTP app password for {args.sender}: ")
        if not password:
            logger.error("No password provided. Aborting.")
            return 1

    logger.info("Loaded %d recipient(s) from %s", len(rows), recipients_path)

    results: list[SendResult] = []
    smtp: Optional[smtplib.SMTP] = None

    if not args.dry_run:
        try:
            context = ssl.create_default_context()
            smtp = smtplib.SMTP(args.smtp_host, args.smtp_port, timeout=30)
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(args.sender, password)
        except smtplib.SMTPAuthenticationError as e:
            logger.error(
                "SMTP authentication failed: %s. If using Gmail, make sure you're using an "
                "App Password (not your normal password) and that 2-Step Verification is enabled.", e
            )
            return 1
        except Exception as e:
            logger.error("Could not connect to SMTP server %s:%s — %s", args.smtp_host, args.smtp_port, e)
            return 1

    try:
        for i, row in enumerate(rows):
            try:
                email_key = find_email_key(row)
                recipient_email = row[email_key]
            except KeyError:
                logger.error("Row %d has no email value; skipping: %s", i + 1, row)
                results.append(SendResult(email="(missing)", status="failed", attempts=0, error="No email in row"))
                continue

            if not recipient_email or "@" not in recipient_email:
                logger.error("Row %d has an invalid email %r; skipping", i + 1, recipient_email)
                results.append(SendResult(email=recipient_email or "(blank)", status="failed", attempts=0, error="Invalid email address"))
                continue

            subject = render_template(args.subject, row)
            body = render_template(body_template, row)

            try:
                msg = build_message(args.sender, recipient_email, subject, body, attachment_paths)
            except FileNotFoundError as e:
                logger.error("%s", e)
                results.append(SendResult(email=recipient_email, status="failed", attempts=0, error=str(e)))
                continue

            if args.dry_run:
                logger.info("[DRY RUN] Would send to %s | Subject: %s", recipient_email, subject)
                results.append(SendResult(email=recipient_email, status="dry-run", attempts=0))
                continue

            success, error, attempts = send_with_retry(smtp, msg, args.retries, args.retry_delay)
            if success:
                logger.info("Sent to %s (attempt %d)", recipient_email, attempts)
                results.append(SendResult(email=recipient_email, status="sent", attempts=attempts))
            else:
                logger.error("Failed to send to %s after %d attempt(s): %s", recipient_email, attempts, error)
                results.append(SendResult(email=recipient_email, status="failed", attempts=attempts, error=error))

            if i < len(rows) - 1:
                time.sleep(args.send_delay)
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except Exception:
                pass

    sent = sum(1 for r in results if r.status == "sent")
    dry = sum(1 for r in results if r.status == "dry-run")
    failed = sum(1 for r in results if r.status == "failed")
    logger.info("Done. sent=%d dry-run=%d failed=%d (total=%d)", sent, dry, failed, len(results))

    if args.status_csv:
        try:
            save_status_report(results, Path(args.status_csv))
            logger.info("Status report written to %s", args.status_csv)
        except Exception as e:
            logger.error("Could not write status report: %s", e)

    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())