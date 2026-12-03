"""Checks the daily pipeline report against a fresh database, never data/openexplee.db."""
import asyncio
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import app.database as database  # noqa: E402
from pipeline_report import report  # noqa: E402

EXPECTED = """\
Emails sent (24h): 1
Replies (24h): interested 1
Meetings booked (all time): 1
Replies waiting for a person: 1
New bounces (24h): 1
Bounce rate (14 days): 2 of 20 (10%) - FIRST EMAILS ON HOLD
Sellbird imports (24h): 1
Ready to send: 1
Inbox outreach1@example.test: active, 7/35 sent today"""


def seed(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute("INSERT INTO inboxes (email, provider, smtp_host, smtp_user, smtp_password, "
                     "daily_quota, sent_today, status) VALUES "
                     "('outreach1@example.test', 'test', 'smtp.example.test', 'u', 'p', 35, 7, 'active')")
        # Two leads that are not sent to yet. Their reply state drives the counts.
        conn.execute("INSERT INTO leads (email, status, reply_intent) VALUES "
                     "('booked@example.test', 'booked', 'meeting_booked')")
        conn.execute("INSERT INTO leads (email, status, reply_intent) VALUES "
                     "('waiting@example.test', 'replied', 'interested')")
        # 20 sends in the last 14 days, 2 of them bounced: 10 percent, above the 5 percent limit.
        for i in range(20):
            status = "bounced" if i < 2 else "sent"
            conn.execute("INSERT INTO leads (email, status, sent_at) VALUES (?, ?, datetime('now', '-3 days'))",
                         (f"sent{i}@example.test", status))
        # One Sellbird lead from the last day, one from three days ago (must not count).
        conn.execute("INSERT INTO leads (email, status, verification_reason, created_at) VALUES "
                     "('new-sb@example.test', 'discovered', 'imported from Sellbird', datetime('now', '-2 hours'))")
        conn.execute("INSERT INTO leads (email, status, verification_reason, created_at) VALUES "
                     "('old-sb@example.test', 'discovered', 'imported from Sellbird', datetime('now', '-3 days'))")
        # Ready: a verified lead with a body. The blank-body lead must not count.
        conn.execute("INSERT INTO leads (email, status, verification_status, personalized_body) VALUES "
                     "('ready@example.test', 'enriched', 'verified', 'Hello')")
        conn.execute("INSERT INTO leads (email, status, verification_status, personalized_body) VALUES "
                     "('blank@example.test', 'enriched', 'verified', '   ')")
        # Bounces: one in the last day, one three days old (must not count).
        conn.execute("INSERT INTO suppression_list (value, reason, created_at) VALUES "
                     "('bounce-new@example.test', 'hard_bounce: relay log', datetime('now', '-1 hours'))")
        conn.execute("INSERT INTO suppression_list (value, reason, created_at) VALUES "
                     "('bounce-old@example.test', 'hard_bounce: relay log', datetime('now', '-3 days'))")
        # Messages, lead_id 1 (the booked lead). Created_at uses both SQLite and ISO 'T' formats.
        conn.execute("INSERT INTO messages (lead_id, direction, intent, created_at) VALUES "
                     "(1, 'outbound', NULL, datetime('now', '-2 hours'))")
        conn.execute("INSERT INTO messages (lead_id, direction, intent, created_at) VALUES "
                     "(2, 'inbound', 'interested', strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 hours'))")
        conn.execute("INSERT INTO messages (lead_id, direction, intent, created_at) VALUES "
                     "(2, 'inbound', 'not_interested', datetime('now', '-2 days'))")
        conn.execute("INSERT INTO messages (lead_id, direction, intent, created_at) VALUES "
                     "(1, 'outbound', NULL, datetime('now', '-2 days'))")
        # Rows in ISO 'T' format, one minute OUTSIDE each window. None may be counted.
        # Without datetime(), 'YYYY-MM-DDT...' sorts after 'YYYY-MM-DD ...' on the same date.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        day_edge = (now - timedelta(days=1, minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
        fortnight_edge = (now - timedelta(days=14, minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
        conn.execute("INSERT INTO messages (lead_id, direction, intent, created_at) VALUES "
                     "(1, 'outbound', NULL, ?)", (day_edge,))
        conn.execute("INSERT INTO messages (lead_id, direction, intent, created_at) VALUES "
                     "(2, 'inbound', 'interested', ?)", (day_edge,))
        conn.execute("INSERT INTO suppression_list (value, reason, created_at) VALUES "
                     "('bounce-edge@example.test', 'hard_bounce: relay log', ?)", (day_edge,))
        conn.execute("INSERT INTO leads (email, status, verification_reason, created_at) VALUES "
                     "('edge-sb@example.test', 'discovered', 'imported from Sellbird', ?)", (day_edge,))
        conn.execute("INSERT INTO leads (email, status, sent_at) VALUES "
                     "('edge-sent@example.test', 'bounced', ?)", (fortnight_edge,))
        conn.commit()
    finally:
        conn.close()


def test_report_lines_match_exactly():
    tmp = tempfile.mkdtemp()
    try:
        path = Path(tmp) / "openexplee.db"
        database.DB_FILE = path
        asyncio.run(database.init_db())
        seed(path)
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            assert report(conn) == EXPECTED
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_report_lines_match_exactly()
    print("ok: test_report_lines_match_exactly")
