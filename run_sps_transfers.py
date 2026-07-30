"""
SPS Link Runner
================
Runs every URL listed in links_config.json, one by one.

Logic per link:
  1. Call the link.
  2. If it fails -> wait, then try ONE more time.
  3. If it fails again -> log it, remember it as failed, move on to the
     next link (no third attempt).
  4. After all links are attempted, if anything failed, send ONE email
     listing every failed link (name + URL) to the configured recipient(s).

This script itself does not schedule anything - the GitHub Actions
workflow (.github/workflows/daily.yml) calls it once a day.
"""

import json
import logging
import os
import smtplib
import sys
import time
from email.mime.text import MIMEText

import requests

# ---------------------------------------------------------------------------
# EMAIL SETTINGS - all read from environment variables (set as GitHub Secrets)
# ---------------------------------------------------------------------------
SMTP_SERVER = os.environ.get("SPS_SMTP_SERVER", "smtp.office365.com")
SMTP_PORT = int(os.environ.get("SPS_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SPS_SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SPS_SMTP_PASSWORD", "")
MAIL_FROM = os.environ.get("SPS_MAIL_FROM", SMTP_USER)
MAIL_TO = os.environ.get("SPS_MAIL_TO", "")  # comma-separate for multiple recipients

# ---------------------------------------------------------------------------
# RUN SETTINGS
# ---------------------------------------------------------------------------
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "links_config.json")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sps_transfer_log.txt")
REQUEST_TIMEOUT_SECONDS = 120
RETRY_DELAY_SECONDS = 15
DELAY_BETWEEN_LINKS_SECONDS = 2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


def call_link(url: str) -> tuple[bool, str]:
    """Returns (success, message)."""
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
        if response.status_code == 200:
            return True, f"HTTP {response.status_code}"
        return False, f"HTTP {response.status_code}: {response.text[:300]}"
    except requests.exceptions.RequestException as exc:
        return False, f"Request error: {exc}"


def run_link_with_retry(name: str, url: str) -> tuple[bool, str]:
    """Try once; if it fails, wait then try exactly one more time."""
    log.info("Running: %s (%s)", name, url)
    ok, msg = call_link(url)
    if ok:
        log.info("  Success on first attempt (%s)", msg)
        return True, msg

    log.warning("  First attempt failed (%s). Retrying in %ss...", msg, RETRY_DELAY_SECONDS)
    time.sleep(RETRY_DELAY_SECONDS)

    ok, msg = call_link(url)
    if ok:
        log.info("  Success on retry (%s)", msg)
        return True, msg

    log.error("  Retry also failed (%s). Skipping this link and moving on.", msg)
    return False, msg


def send_failure_email(failed_links: list[dict]) -> None:
    if not SMTP_USER or not MAIL_TO:
        log.error("SMTP_USER / MAIL_TO not configured - skipping email, but here is what failed:")
        for item in failed_links:
            log.error("  %s -> %s (%s)", item["name"], item["url"], item["error"])
        return

    lines = ["The following link(s) failed twice today and were skipped:", ""]
    for item in failed_links:
        lines.append(f"- {item['name']}")
        lines.append(f"    URL: {item['url']}")
        lines.append(f"    Error: {item['error']}")
        lines.append("")
    lines.append("Please re-run these manually, or investigate on the SPS side.")
    body = "\n".join(lines)

    msg = MIMEText(body)
    msg["Subject"] = f"[SPS Link Runner] {len(failed_links)} link(s) failed - {time.strftime('%Y-%m-%d')}"
    msg["From"] = MAIL_FROM
    msg["To"] = MAIL_TO

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(MAIL_FROM, [addr.strip() for addr in MAIL_TO.split(",")], msg.as_string())
        log.info("Failure notification email sent to %s", MAIL_TO)
    except Exception as exc:
        log.error("Could not send failure email: %s", exc)


def main() -> None:
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        config = json.load(f)

    links = config["links"]
    log.info("=== Starting run: %d link(s) ===", len(links))

    failed_links = []
    succeeded_count = 0

    for link in links:
        ok, msg = run_link_with_retry(link["name"], link["url"])
        if ok:
            succeeded_count += 1
        else:
            failed_links.append({"name": link["name"], "url": link["url"], "error": msg})
        time.sleep(DELAY_BETWEEN_LINKS_SECONDS)

    log.info(
        "=== Run complete: %d succeeded, %d failed (out of %d) ===",
        succeeded_count, len(failed_links), len(links),
    )

    if failed_links:
        send_failure_email(failed_links)
    else:
        log.info("All links succeeded - no email sent.")

    # Fail the GitHub Actions job visibly if anything failed twice,
    # so you also see a red X on the Actions tab (in addition to the email).
    if failed_links:
        sys.exit(1)


if __name__ == "__main__":
    main()
