# Autonomous outreach: Sellbird finds, openExplee sends and books, agentes supervises

Spec: none on disk. The chairman's decisions on 2026-12-02 are the binding authority:

1. Sending is fully autonomous, within openExplee's existing guards.
2. Emails keep the Cal.com link. When a prospect replies with a time, the system books that time.
3. The chairman adds the Tailscale rule for the bounce check (thor-agx to projectnexus-vps, tcp:22).

## Global Constraints

- openExplee is the only sender. Sellbird never sends email (its sending kill switch stays paused).
- Keep every existing guard: verified-only first emails, daily inbox quota, the 5% bounce hold
  (`bounce_rate_too_high`), the suppression list, opt-out handling, `reply_is_safe`.
- Tests are plain scripts. Run each one as `PYTHONPATH=. ../openExplee/venv/bin/python tests/<file>.py`
  from the worktree root. A script that exits 0 passes.
- Use `httpx` (already a dependency) for HTTP. Add no new dependency.
- Never print a secret value. Never create a plaintext `.env`.
- Tests never call the network. Mock every HTTP call.

## Task 1: Commit the Sellbird catch-all guard

The worktree already holds an uncommitted change (from an earlier session) in
`app/engine/scheduler.py` and `tests/test_cloudflare_and_settings.py`. In `prepare_pending_leads`, a lead whose
`verification_reason` contains `imported from Sellbird` and whose check returns `catch_all` becomes `risky` with the
reason `Sellbird guessed this address and the domain accepts every address, so it is not confirmed.` A
`catch_all` address that was published (not imported from Sellbird) stays sendable.

Steps:

1. Read the diff (`git diff`). Confirm the test exercises both branches: a Sellbird-imported catch-all lead
   becomes `risky`, and a non-Sellbird catch-all lead stays `catch_all` and gets a draft.
2. If the test misses either branch, add the missing assertion to `tests/test_cloudflare_and_settings.py`.
3. Run all six test scripts in `tests/`. All must exit 0.
4. Commit with message `fix(leads): a Sellbird-guessed address at a catch-all domain is risky, not sendable`.

## Task 2: Book the time a prospect proposes, on Cal.com

### Facts measured against the live instance on 2026-12-02 (use these values verbatim)

- Booking page: `https://cal.viktron.ai/vikash/15min`. Event type id `1`, slug `15min`, username `vikash`,
  length 15 minutes.
- Open slots (public, no key): `GET https://cal.viktron.ai/api/trpc/slots/getSchedule?input=<url-encoded JSON>`
  where the JSON is
  `{"json": {"usernameList": ["vikash"], "eventTypeSlug": "15min", "eventTypeId": 1, "startTime": "<ISO UTC>",
  "endTime": "<ISO UTC>", "timeZone": "America/New_York", "isTeamEvent": false}}`.
  The response is `{"result": {"data": {"json": {"slots": {"2026-12-03": [{"time": "2026-12-03T15:00:00.000Z"}, ...]}}}}}`.
- Book (public, no key): `POST https://cal.viktron.ai/api/book/event` with JSON
  `{"eventTypeId": 1, "eventTypeSlug": "15min", "user": "vikash", "start": "<ISO UTC>", "end": "<start + 15 min ISO UTC>",
  "timeZone": "<IANA>", "language": "en", "metadata": {}, "hasHashedBookingLink": false,
  "responses": {"name": "<name>", "email": "<email>", "guests": []}}`.
  This payload passed schema validation (a 2020 start returned 400 "Attempting to book a meeting in the past.").
  A success returns 200 with a JSON body that has a `uid`.
- Cancelling needs a CSRF token. Never create a real booking from a test or a manual check.

### Behaviour

1. `app/config.py`: add `booking_event_type_id: int = 1`, `booking_length_minutes: int = 15`,
   `booking_timezone: str = "America/New_York"`.
2. New `app/engine/booking.py`, two async functions, each catching its own errors and returning an empty or `None`
   result (the caller falls back to the link reply):
   - `open_slots(link: str, start: datetime, end: datetime) -> List[datetime]`: UTC datetimes from the slots
     endpoint. The host, username and slug come from `link` (`https://<host>/<username>/<slug>`).
   - `book(link: str, start: datetime, name: str, email: str, tz: str) -> Optional[str]`: posts the booking and
     returns its `uid`, or `None` on any non-200 status, missing `uid`, or exception.
3. `app/engine/replies.py`, `_draft_reply`:
   - The classifier prompt also asks for `"proposed_time": "YYYY-MM-DDTHH:MM" or null` (the wall-clock time the
     prospect names, resolved against a `TODAY: <YYYY-MM-DD (Weekday)>` line added to the prompt) and
     `"timezone": "<IANA name>" or null`.
   - Booking is tried only when all hold: intent is `interested`; `proposed_time` parses; `booking_link(lead)`
     equals `settings.booking_url` (the only instance whose event type id is known); the time, read in
     `timezone` or else `settings.booking_timezone`, is at least 2 hours ahead and at most 14 days ahead; the
     UTC start is in `open_slots` for that day.
   - Name: `lead["contact_name"]`, else `first_name`, else the part of the email before `@`.
   - On a returned uid the reply is:
     `Hi {first_name or 'there'},\n\nBooked: {e.g. Thursday, Dec 3 at 2:00 PM ET}. A calendar invite from Cal.com is on its way. If that time stops working, pick another here: {link}`
     The time is shown in the timezone it was read in, with its abbreviation.
   - Every other case keeps today's fixed link reply, unchanged.
   - Return `{"intent": ..., "reply": ..., "booked": <uid or None>}`. `handle_inbound` stores
     `reply_intent = 'meeting_booked'` when a uid came back. Lead `status` values stay as they are today.
4. New `tests/test_booking.py` covering, with `httpx` mocked:
   - link parsing, and the exact POST payload (`eventTypeId` 1, `end` = start + 15 minutes, responses);
   - an interested reply with an open proposed slot books once and the reply starts with the `Booked:` line;
   - a proposed time not in the open slots: no booking call, the link reply;
   - a Cal.com error response: the link reply;
   - a lead whose campaign `booking_url` differs from `settings.booking_url`: no booking call.
5. Run all test scripts. All must exit 0. Commit with message
   `feat(replies): book the time a prospect proposes on Cal.com`.

## Task 3: A read-only pipeline report for the daily agent

The agentes sales agent runs this once a day on Thor and posts the output. It only reads the database.

1. Create `scripts/pipeline_report.py` with exactly this content:

```python
"""Plain-text summary of outreach for the daily agent report. Opens the database read-only.

Usage: venv/bin/python scripts/pipeline_report.py [path/to/openexplee.db]
"""
import sqlite3
import sys

MAX_BOUNCE_RATE = 0.05  # same as settings.max_bounce_rate
DAY = "datetime('now', '-1 day')"


def report(conn: sqlite3.Connection) -> str:
    def one(sql: str) -> int:
        return conn.execute(sql).fetchone()[0] or 0

    sent, bounced = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(status = 'bounced'), 0) FROM leads "
        "WHERE sent_at >= datetime('now', '-14 days')").fetchone()
    rate = bounced / sent if sent else 0.0
    held = sent >= 20 and rate > MAX_BOUNCE_RATE
    replies = conn.execute(
        f"SELECT COALESCE(intent, 'unknown'), COUNT(*) FROM messages "
        f"WHERE direction = 'inbound' AND created_at >= {DAY} GROUP BY 1 ORDER BY 2 DESC").fetchall()
    inboxes = conn.execute("SELECT email, status, sent_today, daily_quota FROM inboxes ORDER BY id").fetchall()
    lines = [
        f"Emails sent (24h): {one(f'SELECT COUNT(*) FROM messages WHERE direction = {chr(39)}outbound{chr(39)} AND created_at >= {DAY}')}",
        "Replies (24h): " + (", ".join(f"{intent} {n}" for intent, n in replies) or "none"),
        f"Meetings booked (all time): {one(\"SELECT COUNT(*) FROM leads WHERE reply_intent = 'meeting_booked'\")}",
        f"Replies waiting for a person: {one(\"SELECT COUNT(*) FROM leads WHERE status = 'replied'\")}",
        f"New bounces (24h): {one(f'SELECT COUNT(*) FROM suppression_list WHERE reason LIKE {chr(39)}hard_bounce%{chr(39)} AND created_at >= {DAY}')}",
        f"Bounce rate (14 days): {bounced} of {sent} ({rate:.0%})" + (" - FIRST EMAILS ON HOLD" if held else ""),
        f"Sellbird imports (24h): {one(f'SELECT COUNT(*) FROM leads WHERE verification_reason LIKE {chr(39)}%imported from Sellbird%{chr(39)} AND created_at >= {DAY}')}",
        f"Ready to send: {one(\"SELECT COUNT(*) FROM leads WHERE status IN ('enriched', 'queued', 'discovered') AND verification_status IN ('verified', 'catch_all') AND TRIM(COALESCE(personalized_body, '')) != ''\")}",
    ]
    lines += [f"Inbox {email}: {status}, {today}/{quota} sent today" for email, status, today, quota in inboxes]
    return "\n".join(lines)


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "data/openexplee.db"
    print(report(sqlite3.connect(f"file:{path}?mode=ro", uri=True)))
```

2. Create `tests/test_pipeline_report.py`: build the schema with `app.database.init_db()` (as the other test
   scripts do), insert rows that exercise each line (an outbound and an inbound message inside 24 hours, one
   older than 24 hours, a `meeting_booked` lead, a `replied` lead, a `hard_bounce: relay log` suppression row,
   20 sends in 14 days of which 2 bounced so the rate is 10% and the hold line shows, a Sellbird-imported lead,
   a ready lead, an inbox), call `report()` on a connection to that database, and assert the exact expected
   text of every line. Delete the rows it inserted in a `finally` block.
3. If the code above fails on the real schema, fix the smallest thing and say so in the report.
4. Run all test scripts. All must exit 0. Commit with message
   `feat(report): a read-only pipeline summary for the daily agent report`.

## Controller operations (not code; done by the controller after the code tasks)

1. Deploy the branch to Thor by rsync, excluding `data/`, `venv/`, `.sops.env`, `server.log`, `.git`. Restart
   `openexplee` (user unit). Make sure one tick runs without a traceback.
2. Sellbird on Thor: keep sending paused; give it a working brain; schedule a daily `discover` run.
3. agentes: one sales agent with a daily routine that reports pipeline, bounces, bookings and errors.
4. After the chairman adds the Tailscale rule: add Thor's key on the VPS and make sure `sync_relay_bounces` reads
   the relay log.
