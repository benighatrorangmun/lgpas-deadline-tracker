"""LGPAS deadline reminder mailer.

Reads indicators.json, converts each Nepali (BS) deadline such as "04/32"
into a full date for the current Nepali year, and e-mails the receiver(s)
19 days before, 10 days before, 3 days before and on the deadline day.

If a record lists several addresses ("a@x.com, b@y.com"), ONE e-mail is
sent to all of them together (all in the To: line) instead of one e-mail
per address.

Run it once a day (cron / GitHub Actions). Dates that are not 19, 10, 3
or 0 days away are skipped automatically.

    pip install nepali-datetime
    python send_bulk.py               # send for real
    python send_bulk.py --dry-run     # only show what would be sent
    python send_bulk.py --today 2026-08-10 --dry-run   # test another day
    python send_bulk.py --test        # send ONE sample mail to TEST_RECIPIENTS
    python send_bulk.py --test --test-days 0   # preview the red look (0/3/10/19)
"""

import argparse
import html
import json
import logging
import os
import smtplib
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

import nepali_datetime

# ---------------------------------------------------------------- config
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SENDER_NAME = os.getenv("SENDER_NAME", "Admin")
SENDER_EMAIL = os.getenv("SENDER_EMAIL") or SMTP_USERNAME

DATA_FILE = Path(
    os.getenv("DATA_FILE")
    or Path(__file__).resolve().parent / "indicators.json"
)
DELAY_SECONDS = 2.0

# Addresses that receive the sample mail when run with --test.
TEST_RECIPIENTS = [
    "ito.benighatrorangmun@gmail.com",
    "kadelsanjay24@gmail.com",
]

# Send a reminder when this many days remain (0 = deadline day).
REMINDER_DAYS = (19, 10, 3, 0)

# Nepal Time (UTC+05:45), so GitHub Actions (UTC) still gets the right day.
NPT = timezone(timedelta(hours=5, minutes=45))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
NE_DIGITS = str.maketrans("0123456789", "०१२३४५६७८९")

# Colour theme per reminder type: (main, soft background, border)
THEMES = {
    0: ("#b91c1c", "#fef2f2", "#fecaca"),   # deadline day  - red
    3: ("#b45309", "#fffbeb", "#fde68a"),   # 3 days left   - amber
    10: ("#0f766e", "#f0fdfa", "#99f6e4"),  # 10 days left  - teal
    19: ("#1d4ed8", "#eff6ff", "#bfdbfe"),  # 19 days left  - blue
}
DEFAULT_THEME = THEMES[19]


# ------------------------------------------------------------- date logic
def today_in_nepal(override=None):
    if override:
        return datetime.strptime(override, "%Y-%m-%d").date()
    return datetime.now(NPT).date()


def make_bs_date(year, month, day):
    """Build a BS date; if the day doesn't exist (e.g. 32 in a 31-day
    month) fall back to the month's last day ("मसान्त")."""
    while day > 0:
        try:
            return nepali_datetime.date(year, month, day)
        except ValueError:
            day -= 1
    raise ValueError(f"Invalid BS date {year}/{month}")


def deadline_candidates(spec, today_ad):
    """Yield (bs_date, ad_date) for a spec like "04/32" or "2083/04/32".

    "MM/DD" gets the current Nepali year automatically (and next year too,
    so reminders still work across the Baisakh 1 year change).
    """
    parts = str(spec).translate(DEVANAGARI_DIGITS).strip().replace("-", "/")
    parts = [p for p in parts.split("/") if p.strip()]

    if len(parts) == 3:
        years = [int(parts[0])]
        month, day = int(parts[1]), int(parts[2])
    elif len(parts) == 2:
        current_year = nepali_datetime.date.from_datetime_date(today_ad).year
        years = [current_year, current_year + 1]
        month, day = int(parts[0]), int(parts[1])
    else:
        raise ValueError(f"Bad specified_date: {spec!r}")

    for year in years:
        bs = make_bs_date(year, month, day)
        yield bs, bs.to_datetime_date()


def reminder_for(spec, today_ad):
    """Return (days_left, bs_date, ad_date) if today needs a reminder."""
    for bs, ad in deadline_candidates(spec, today_ad):
        days_left = (ad - today_ad).days
        if days_left in REMINDER_DAYS:
            return days_left, bs, ad
    return None


# ------------------------------------------------------------ data loading
def load_records(path):
    if not path.is_file():
        raise FileNotFoundError(f"Data file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("JSON root must be an array.")
    return data


def split_emails(value):
    """Split "a@x.com, b@y.com" (comma/semicolon/newline) into a clean,
    de-duplicated list. A single address works the same way."""
    if not isinstance(value, str):
        return []
    raw = value.replace(";", ",").replace("\n", ",").split(",")
    emails, seen = [], set()
    for item in raw:
        email = item.strip()
        if "@" not in email or " " in email:
            continue
        if email.lower() not in seen:
            seen.add(email.lower())
            emails.append(email)
    return emails


def collect_due(records, today_ad):
    """Group due items by recipient list and days left.

    Returns {(recipient_key, days_left): {"emails": [...], "items": [...]}}.
    Records with the same set of addresses and the same days_left end up in
    ONE e-mail addressed to all of those addresses.
    """
    groups = OrderedDict()
    skipped = 0

    for index, rec in enumerate(records, start=1):
        if not isinstance(rec, dict):
            logging.warning("Record %s is not an object; skipped.", index)
            skipped += 1
            continue

        emails = split_emails(
            rec.get("reciver_email") or rec.get("receiver_email")
        )
        if not emails:
            skipped += 1
            continue

        try:
            result = reminder_for(rec.get("specified_date", ""), today_ad)
        except (ValueError, TypeError) as exc:
            logging.warning("Record %s skipped: %s", index, exc)
            skipped += 1
            continue

        if not result:
            continue  # not a reminder day

        days_left, bs, ad = result
        # Same addresses in any order/case -> same group.
        recipient_key = tuple(sorted(e.lower() for e in emails))
        group = groups.setdefault(
            (recipient_key, days_left), {"emails": emails, "items": []}
        )
        group["items"].append((rec, bs, ad))

    if skipped:
        logging.info("%s record(s) skipped (no email / bad date).", skipped)
    return groups


# ---------------------------------------------------------- message build
def bs_text(bs):
    return f"{bs.year}/{bs.month:02d}/{bs.day:02d}"


def ne(value):
    return str(value).translate(NE_DIGITS)


def when_label(days_left):
    if days_left == 0:
        return "आज अन्तिम दिन"
    return f"{ne(days_left)} दिन बाँकी"


def group_by_sub_indicator(items):
    """Merge rows of the same sub-indicator so one card lists its documents."""
    merged = OrderedDict()
    for rec, bs, ad in items:
        key = (rec.get("indicator_no"), rec.get("sub_indicator_no"), bs_text(bs))
        merged.setdefault(key, {"rec": rec, "bs": bs, "ad": ad, "docs": []})
        merged[key]["docs"].append(rec)
    return list(merged.values())


def _present(value):
    return value not in (None, "")


def _esc(value):
    return html.escape(str(value)).replace("\n", "<br>")


def _render_card_html(card, theme):
    main, soft, border = theme
    rec, bs, ad = card["rec"], card["bs"], card["ad"]

    # --- tags row (indicator / sub-indicator numbers)
    tags = []
    if _present(rec.get("indicator_no")):
        tags.append(f"सूचक नं. {_esc(rec['indicator_no'])}")
    if _present(rec.get("sub_indicator_no")):
        tags.append(f"उपसूचक नं. {_esc(rec['sub_indicator_no'])}")
    tags_html = "".join(
        f'<span style="display:inline-block;background:{soft};color:{main};'
        f'border:1px solid {border};border-radius:12px;padding:2px 10px;'
        f'font-size:12px;font-weight:bold;margin:0 6px 6px 0;">{t}</span>'
        for t in tags
    )

    # --- titles
    title_html = ""
    if _present(rec.get("indicator")):
        title_html += (
            '<div style="font-size:16px;font-weight:bold;color:#111827;'
            f'line-height:1.4;margin:0 0 4px 0;">{_esc(rec["indicator"])}</div>'
        )
    if _present(rec.get("sub_indicator")):
        title_html += (
            '<div style="font-size:14px;color:#4b5563;line-height:1.5;'
            f'margin:0 0 4px 0;">{_esc(rec["sub_indicator"])}</div>'
        )

    # --- department + deadline
    meta_rows = ""
    if _present(rec.get("department")):
        meta_rows += (
            '<tr><td style="padding:3px 0;font-size:13px;color:#6b7280;'
            'width:90px;">विभाग</td>'
            '<td style="padding:3px 0;font-size:13px;color:#111827;'
            f'font-weight:bold;">{_esc(rec["department"])}</td></tr>'
        )
    meta_rows += (
        '<tr><td style="padding:3px 0;font-size:13px;color:#6b7280;'
        'width:90px;">अन्तिम मिति</td>'
        f'<td style="padding:3px 0;font-size:13px;color:{main};'
        f'font-weight:bold;">{_esc(bs_text(bs))} '
        f'<span style="color:#6b7280;font-weight:normal;">'
        f'({ad.isoformat()})</span></td></tr>'
    )

    # --- documents
    doc_rows = ""
    number = 0
    for doc in card["docs"]:
        text = str(doc.get("document", "")).strip()
        if not text:
            continue
        number += 1
        score = doc.get("score")
        score_html = ""
        if _present(score):
            score_html = (
                f'<span style="display:inline-block;background:{soft};'
                f'color:{main};border-radius:10px;padding:1px 8px;'
                'font-size:12px;font-weight:bold;white-space:nowrap;">'
                f'अंक: {_esc(score)}</span>'
            )
        doc_rows += (
            '<tr>'
            '<td width="28" valign="top" style="padding:8px 0 8px 0;'
            'border-top:1px solid #f3f4f6;">'
            f'<div style="width:22px;height:22px;line-height:22px;'
            f'text-align:center;border-radius:11px;background:{main};'
            f'color:#ffffff;font-size:12px;font-weight:bold;">{number}</div>'
            '</td>'
            '<td valign="top" style="padding:8px 8px;font-size:14px;'
            'color:#1f2937;line-height:1.5;border-top:1px solid #f3f4f6;">'
            f'{_esc(text)}</td>'
            f'<td valign="top" align="right" style="padding:8px 0;'
            f'border-top:1px solid #f3f4f6;">{score_html}</td>'
            '</tr>'
        )

    docs_html = ""
    if doc_rows:
        docs_html = (
            '<div style="font-size:12px;font-weight:bold;color:#6b7280;'
            'letter-spacing:0.5px;margin:14px 0 4px 0;">आवश्यक दस्तावेज</div>'
            f'<table role="presentation" width="100%" cellpadding="0" '
            f'cellspacing="0" border="0">{doc_rows}</table>'
        )

    return (
        '<table role="presentation" width="100%" cellpadding="0" '
        'cellspacing="0" border="0" style="margin:0 0 16px 0;'
        'border:1px solid #e5e7eb;border-radius:10px;background:#ffffff;">'
        f'<tr><td style="padding:0;border-top:4px solid {main};'
        'border-radius:10px 10px 0 0;font-size:0;line-height:0;">&nbsp;</td></tr>'
        '<tr><td style="padding:16px 18px 18px 18px;">'
        f'<div>{tags_html}</div>'
        f'{title_html}'
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        'border="0" style="margin:10px 0 0 0;">'
        f'{meta_rows}</table>'
        f'{docs_html}'
        '</td></tr></table>'
    )


def build_message(emails, days_left, items, subject_prefix=""):
    """Build ONE message addressed to every address in `emails`."""
    cards = group_by_sub_indicator(items)
    label = when_label(days_left)
    theme = THEMES.get(days_left, DEFAULT_THEME)
    main, soft, border = theme
    count = len(cards)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"{subject_prefix}LGPAS सूचक रिमाइन्डर — {label}"
    msg["From"] = formataddr((SENDER_NAME, SENDER_EMAIL))
    msg["To"] = ", ".join(emails)

    if days_left == 0:
        intro = "तलका सूचकहरूको अन्तिम म्याद आज सकिँदैछ।"
    else:
        intro = f"तलका सूचकहरूको अन्तिम म्यादमा {ne(days_left)} दिन बाँकी छ।"

    # ---------------- plain-text version
    plain = [f"LGPAS सूचक रिमाइन्डर — {label}", "", intro, ""]
    for card in cards:
        rec, bs, ad = card["rec"], card["bs"], card["ad"]
        plain.append("-" * 40)
        for name, value in (
            ("सूचक नं.", rec.get("indicator_no")),
            ("सूचक", rec.get("indicator")),
            ("उपसूचक नं.", rec.get("sub_indicator_no")),
            ("उपसूचक", rec.get("sub_indicator")),
            ("विभाग", rec.get("department")),
            ("अन्तिम मिति", f"{bs_text(bs)} ({ad.isoformat()})"),
        ):
            if _present(value):
                plain.append(f"{name}: {value}")
        plain.append("आवश्यक दस्तावेज:")
        for doc in card["docs"]:
            text = str(doc.get("document", "")).strip()
            if not text:
                continue
            score = doc.get("score")
            suffix = f" (अंक: {score})" if _present(score) else ""
            plain.append(f"  - {text}{suffix}")
        plain.append("")
    plain.extend(["Best regards,", SENDER_NAME])

    # ---------------- HTML version
    cards_html = "".join(_render_card_html(c, theme) for c in cards)
    preheader = f"{label} — {ne(count)} सूचक"

    html_body = f"""\
<!DOCTYPE html>
<html lang="ne">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LGPAS सूचक रिमाइन्डर</title>
</head>
<body style="margin:0;padding:0;background:#f3f4f6;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;">{_esc(preheader)}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f3f4f6;">
    <tr><td align="center" style="padding:24px 12px;">
      <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;font-family:'Segoe UI',Roboto,Arial,'Noto Sans Devanagari',sans-serif;">

        <!-- header -->
        <tr><td style="background:{main};border-radius:12px 12px 0 0;padding:26px 24px;">
          <div style="font-size:12px;letter-spacing:1.5px;color:#ffffff;opacity:0.85;font-weight:bold;">LGPAS</div>
          <div style="font-size:22px;font-weight:bold;color:#ffffff;line-height:1.3;margin-top:4px;">सूचक रिमाइन्डर</div>
          <div style="margin-top:14px;">
            <span style="display:inline-block;background:#ffffff;color:{main};border-radius:16px;padding:5px 14px;font-size:13px;font-weight:bold;">{_esc(label)}</span>
            <span style="display:inline-block;background:rgba(255,255,255,0.18);color:#ffffff;border-radius:16px;padding:5px 14px;font-size:13px;margin-left:6px;">{_esc(ne(count))} सूचक</span>
          </div>
        </td></tr>

        <!-- body -->
        <tr><td style="background:#ffffff;padding:22px 22px 8px 22px;border-left:1px solid #e5e7eb;border-right:1px solid #e5e7eb;">
          <div style="font-size:15px;color:#111827;margin:0 0 4px 0;">नमस्कार,</div>
          <div style="font-size:14px;color:#4b5563;line-height:1.6;margin:0 0 18px 0;">{_esc(intro)} कृपया आवश्यक दस्तावेजहरू समयमै तयार गर्नुहोस्।</div>
          {cards_html}
        </td></tr>

        <!-- footer -->
        <tr><td style="background:{soft};border:1px solid {border};border-top:none;border-radius:0 0 12px 12px;padding:18px 22px;">
          <div style="font-size:13px;color:#374151;line-height:1.6;">Best regards,<br><strong>{_esc(SENDER_NAME)}</strong></div>
          <div style="font-size:11px;color:#9ca3af;margin-top:10px;">यो स्वचालित रिमाइन्डर हो। कृपया यस इमेलमा सिधै जवाफ नदिनुहोस्।</div>
        </td></tr>

      </table>
    </td></tr>
  </table>
</body>
</html>
"""

    msg.attach(MIMEText("\n".join(plain), "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    return msg


# ---------------------------------------------------------------- sending
def sample_groups(days_left):
    """One fake group for --test: two documents of one sub-indicator, so
    the card, document list and score badges are all visible."""
    ad = today_in_nepal() + timedelta(days=days_left)
    bs = nepali_datetime.date.from_datetime_date(ad)
    base = {
        "indicator_no": "१",
        "indicator": "नमुना सूचक (परीक्षण)",
        "sub_indicator_no": "१.१",
        "sub_indicator": "नमुना उपसूचक — यो परीक्षण इमेल हो",
        "department": "प्रशासन शाखा",
    }
    docs = [
        dict(base, document="कार्यपालिकाको निर्णयको प्रतिलिपि", score=2),
        dict(base, document="सार्वजनिक सुनुवाइको प्रतिवेदन", score=3),
    ]
    key = (tuple(sorted(e.lower() for e in TEST_RECIPIENTS)), days_left)
    return OrderedDict(
        {key: {"emails": list(TEST_RECIPIENTS),
               "items": [(d, bs, ad) for d in docs]}}
    )


def send_all(groups, dry_run=False, delay_seconds=DELAY_SECONDS,
             subject_prefix=""):
    if dry_run:
        for (_, days_left), group in groups.items():
            logging.info(
                "[dry-run] would send %s (%s item(s)) in ONE mail to %s",
                when_label(days_left), len(group["items"]),
                ", ".join(group["emails"]),
            )
        return

    if not SMTP_USERNAME or not SMTP_PASSWORD or not SENDER_EMAIL:
        raise RuntimeError(
            "Missing SMTP_USERNAME, SMTP_PASSWORD, or SENDER_EMAIL."
        )

    messages = [
        build_message(
            group["emails"], days_left, group["items"], subject_prefix
        )
        for (_, days_left), group in groups.items()
    ]

    failures = []
    sent = 0
    total = len(messages)

    logging.info("Connecting to %s:%s", SMTP_SERVER, SMTP_PORT)
    with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        logging.info("SMTP authentication successful.")

        for index, message in enumerate(messages, start=1):
            try:
                refused = server.send_message(message)
                if refused:
                    # Some recipients refused; others may have received it.
                    failures.append(
                        f"Message {index}: refused {', '.join(refused)}"
                    )
                    logging.error(
                        "Message %s/%s: refused for %s.",
                        index, total, ", ".join(refused),
                    )
                else:
                    sent += 1
                    logging.info("Sent message %s/%s.", index, total)
            except Exception as exc:
                failures.append(f"Message {index}: {type(exc).__name__}")
                logging.error(
                    "Message %s/%s failed (%s).",
                    index, total, type(exc).__name__,
                )

            if index < total:
                time.sleep(delay_seconds)

    logging.info("Finished: %s sent, %s failed.", sent, len(failures))
    if failures:
        raise RuntimeError(f"{len(failures)} message(s) failed.")


def main():
    parser = argparse.ArgumentParser(description="LGPAS deadline reminders")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would be sent without sending")
    parser.add_argument("--today", help="pretend today is YYYY-MM-DD (AD)")
    parser.add_argument("--test", action="store_true",
                        help="send ONE sample mail to TEST_RECIPIENTS "
                             "(ignores indicators.json and dates)")
    parser.add_argument("--test-days", type=int, default=19,
                        choices=[0, 3, 10, 19],
                        help="which look to test with --test (default 19)")
    args = parser.parse_args()

    if args.test:
        send_all(sample_groups(args.test_days), dry_run=args.dry_run,
                 subject_prefix="[TEST] ")
        return

    today_ad = today_in_nepal(args.today)
    today_bs = nepali_datetime.date.from_datetime_date(today_ad)
    logging.info("Today: %s BS (%s AD)", bs_text(today_bs), today_ad)

    records = load_records(DATA_FILE)
    logging.info("Loaded %s record(s).", len(records))

    groups = collect_due(records, today_ad)
    if not groups:
        logging.info("No reminders due today. Nothing sent.")
        return

    send_all(groups, dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.exception("Reminder job failed.")
        raise