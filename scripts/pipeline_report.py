"""Plain-text summary of outreach for the daily agent report. Opens the database read-only.

Usage: venv/bin/python scripts/pipeline_report.py [path/to/openexplee.db]
"""
import sqlite3
import sys

MAX_BOUNCE_RATE = 0.05  # same as settings.max_bounce_rate

# datetime() wraps each time column, so both 'YYYY-MM-DD HH:MM:SS' and 'YYYY-MM-DDTHH:MM:SS' compare correctly.
SENT_24H = (
    "SELECT COUNT(*) FROM messages WHERE direction = 'outbound' "
    "AND datetime(created_at) >= datetime('now', '-1 day')"
)
REPLIES_24H = (
    "SELECT COALESCE(intent, 'unknown'), COUNT(*) FROM messages "
    "WHERE direction = 'inbound' AND datetime(created_at) >= datetime('now', '-1 day') "
    "GROUP BY 1 ORDER BY 2 DESC"
)
MEETINGS = "SELECT COUNT(*) FROM leads WHERE reply_intent = 'meeting_booked'"
WAITING = "SELECT COUNT(*) FROM leads WHERE status = 'replied'"
SENDS_14D = (
    "SELECT COUNT(*), COALESCE(SUM(status = 'bounced'), 0) FROM leads "
    "WHERE datetime(sent_at) >= datetime('now', '-14 days')"
)
NEW_BOUNCES_24H = (
    "SELECT COUNT(*) FROM suppression_list WHERE reason LIKE 'hard_bounce%' "
    "AND datetime(created_at) >= datetime('now', '-1 day')"
)
SELLBIRD_24H = (
    "SELECT COUNT(*) FROM leads WHERE verification_reason LIKE '%imported from Sellbird%' "
    "AND datetime(created_at) >= datetime('now', '-1 day')"
)
READY = (
    "SELECT COUNT(*) FROM leads WHERE status IN ('enriched', 'queued', 'discovered') "
    "AND verification_status IN ('verified', 'catch_all') "
    "AND TRIM(COALESCE(personalized_body, '')) != ''"
)
INBOXES = "SELECT email, status, sent_today, daily_quota FROM inboxes ORDER BY id"


def report(conn: sqlite3.Connection) -> str:
    def one(sql: str) -> int:
        return conn.execute(sql).fetchone()[0] or 0

    sent, bounced = conn.execute(SENDS_14D).fetchone()
    rate = bounced / sent if sent else 0.0
    held = sent >= 20 and rate > MAX_BOUNCE_RATE
    replies = conn.execute(REPLIES_24H).fetchall()
    inboxes = conn.execute(INBOXES).fetchall()
    lines = [
        f"Emails sent (24h): {one(SENT_24H)}",
        "Replies (24h): " + (", ".join(f"{intent} {n}" for intent, n in replies) or "none"),
        f"Meetings booked (all time): {one(MEETINGS)}",
        f"Replies waiting for a person: {one(WAITING)}",
        f"New bounces (24h): {one(NEW_BOUNCES_24H)}",
        f"Bounce rate (14 days): {bounced} of {sent} ({rate:.0%})" + (" - FIRST EMAILS ON HOLD" if held else ""),
        f"Sellbird imports (24h): {one(SELLBIRD_24H)}",
        f"Ready to send: {one(READY)}",
    ]
    lines += [f"Inbox {email}: {status}, {today}/{quota} sent today" for email, status, today, quota in inboxes]
    return "\n".join(lines)


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "data/openexplee.db"
    print(report(sqlite3.connect(f"file:{path}?mode=ro", uri=True)))
