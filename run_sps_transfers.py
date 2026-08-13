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
     listing every failed link (name + URL + a clean, short error summary)
     to the configured recipient(s). Never one email per link.
"""

import html
import json
import logging
import os
import re
import smtplib
import sys
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

# ---------------------------------------------------------------------------
# EMAIL SETTINGS - all read from environment variables (set as GitHub Secrets)
# ---------------------------------------------------------------------------
SMTP_SERVER = os.environ.get("SPS_SMTP_SERVER", "smtp.gmail.com")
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
REQUEST_TIMEOUT_SECONDS = 180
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


# ---------------------------------------------------------------------------
# ERROR MESSAGE CLEANUP
# ---------------------------------------------------------------------------
def summarize_error(status_code, body_text: str) -> str:
    """
    Turn a raw HTTP error (often a full ASP.NET HTML error page, or a
    request-library exception message) into one short, readable line
    instead of dumping raw HTML/stack traces into the email.
    """
    if body_text is None:
        body_text = ""

    # --- ASP.NET "Compilation Error" / "Server Error" pages ---
    if "<html" in body_text.lower():
        title_match = re.search(r"<title>(.*?)</title>", body_text, re.IGNORECASE | re.DOTALL)
        title = html.unescape(title_match.group(1)).strip() if title_match else "Server Error"

        # Try to grab the specific compiler error line, if present
        compiler_match = re.search(
            r"Compiler Error Message:\s*</b>\s*(.*?)(?:<br|</font)", body_text, re.IGNORECASE | re.DOTALL
        )
        # Try to grab a .NET exception line (e.g. System.NullReferenceException: ...)
        exception_match = re.search(
            r"([A-Za-z.]+Exception:[^<\n]+)", body_text
        )
        # Try to grab the "Description:" line ASP.NET error pages show
        description_match = re.search(
            r"Description:\s*</b>\s*(.*?)(?:<br|</font|<p>)", body_text, re.IGNORECASE | re.DOTALL
        )

        detail = None
        for m in (compiler_match, exception_match, description_match):
            if m:
                detail = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
                break

        summary = f"HTTP {status_code} - {title}"
        if detail:
            detail = re.sub(r"\s+", " ", detail)[:220]
            summary += f": {detail}"
        return summary

    # --- Plain text / non-HTML error body ---
    if body_text.strip():
        cleaned = re.sub(r"\s+", " ", body_text).strip()[:220]
        return f"HTTP {status_code} - {cleaned}"

    return f"HTTP {status_code}"


def call_link(url: str) -> tuple[bool, str]:
    """Returns (success, message). message is already a clean summary on failure."""
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
        if response.status_code == 200:
            return True, f"HTTP {response.status_code}"
        return False, summarize_error(response.status_code, response.text)
    except requests.exceptions.Timeout:
        return False, f"Timed out after {REQUEST_TIMEOUT_SECONDS}s waiting for a response"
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


# ---------------------------------------------------------------------------
# EMAIL - one summary email for ALL failures, never one per link
# ---------------------------------------------------------------------------
def build_plain_text(failed_links: list[dict]) -> str:
    lines = [f"{len(failed_links)} link(s) failed twice today and were skipped:", ""]
    for item in failed_links:
        lines.append(f"• {item['name']}")
        lines.append(f"    URL:   {item['url']}")
        lines.append(f"    Error: {item['error']}")
        lines.append("")
    lines.append("Please re-run these manually, or investigate on the SPS side.")
    return "\n".join(lines)


def build_html_body(failed_links: list[dict]) -> str:
    rows = ""
    for item in failed_links:
        rows += f"""
        <tr>
          <td style="padding:14px 16px;border-bottom:1px solid #E5E5E5;">
            <div style="font-weight:600;color:#1C1B18;font-size:14px;margin-bottom:4px;">{html.escape(item['name'])}</div>
            <div style="font-size:12.5px;margin-bottom:6px;">
              <a href="{html.escape(item['url'])}" style="color:#1F6F5C;text-decoration:none;">{html.escape(item['url'])}</a>
            </div>
            <div style="font-size:12.5px;color:#B54A34;background:#FBEAE4;border-radius:6px;padding:8px 10px;font-family:monospace;">
              {html.escape(item['error'])}
            </div>
          </td>
        </tr>"""

    return f"""\
<html><body style="font-family:Arial,sans-serif;background:#F7F5F0;padding:24px;margin:0;">
  <div style="max-width:600px;margin:0 auto;background:#FFFFFF;border:1px solid #E5E5E5;border-radius:10px;overflow:hidden;">
    <div style="background:#1C1B18;color:#FFFFFF;padding:20px 24px;">
      <div style="font-size:16px;font-weight:600;">SPS Link Runner</div>
      <div style="font-size:13px;color:#C9C5B8;margin-top:2px;">{len(failed_links)} link(s) failed twice and were skipped — {time.strftime('%Y-%m-%d')}</div>
    </div>
    <table style="width:100%;border-collapse:collapse;">
      {rows}
    </table>
    <div style="padding:16px 24px;font-size:12.5px;color:#5B564C;">
      Please re-run these manually, or investigate on the SPS side.
    </div>
  </div>
</body></html>"""


def send_failure_email(failed_links: list[dict]) -> None:
    if not SMTP_USER or not MAIL_TO:
        log.error("SMTP_USER / MAIL_TO not configured - skipping email. Failures were:")
        for item in failed_links:
            log.error("  %s -> %s (%s)", item["name"], item["url"], item["error"])
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[SPS Link Runner] {len(failed_links)} link(s) failed - {time.strftime('%Y-%m-%d')}"
    msg["From"] = MAIL_FROM
    msg["To"] = MAIL_TO

    msg.attach(MIMEText(build_plain_text(failed_links), "plain"))
    msg.attach(MIMEText(build_html_body(failed_links), "html"))

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(MAIL_FROM, [addr.strip() for addr in MAIL_TO.split(",")], msg.as_string())
        log.info("Failure notification email sent to %s (ONE email, %d failure(s))", MAIL_TO, len(failed_links))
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

    # One email for everything that failed - never per-link
    if failed_links:
        send_failure_email(failed_links)
    else:
        log.info("All links succeeded - no email sent.")

    if failed_links:
        sys.exit(1)


if __name__ == "__main__":
    main()
