import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.engine import booking, replies

LINK = "https://cal.viktron.ai/vikash/15min"
NY = ZoneInfo("America/New_York")
REAL_CLIENT = httpx.AsyncClient


def proposed_start():
    """Wall-clock 14:00 New York, three days ahead, and the same moment in UTC."""
    local = (datetime.now(NY) + timedelta(days=3)).replace(hour=14, minute=0, second=0, microsecond=0)
    return local, local.astimezone(timezone.utc)


def slots_json(starts):
    return {"result": {"data": {"json": {"slots": {
        "d": [{"time": s.strftime("%Y-%m-%dT%H:%M:%S.000Z")} for s in starts]}}}}}


class FakeCal:
    """Stands in for cal.viktron.ai. Records every request; never reaches the network."""

    def __init__(self, open_starts, book_status=200):
        self.open_starts, self.book_status, self.requests = open_starts, book_status, []

    def handler(self, request):
        self.requests.append(request)
        if request.url.path == "/api/trpc/slots/getSchedule":
            return httpx.Response(200, json=slots_json(self.open_starts))
        if request.url.path == "/api/book/event":
            if self.book_status != 200:
                return httpx.Response(self.book_status, json={"message": "no"})
            return httpx.Response(200, json={"uid": "abc123"})
        return httpx.Response(404)

    def posts(self):
        return [r for r in self.requests if r.method == "POST"]

    def patch(self):
        transport = httpx.MockTransport(self.handler)
        return patch.object(booking.httpx, "AsyncClient",
                            lambda **kw: REAL_CLIENT(transport=transport, **kw))


def lead(**over):
    row = {"first_name": "Jane", "email": "jane@acme.test", "contact_name": "Jane Doe",
           "personalized_body": "hi", "booking_url": LINK}
    row.update(over)
    return row


async def draft(cal, llm_result, row=None):
    with cal.patch(), patch.object(replies, "call_llm_json", AsyncMock(return_value=llm_result)):
        return await replies._draft_reply(row or lead(), "Thursday 2pm works")


async def run():
    # link parsing
    assert booking.parse_link(LINK) == ("https://cal.viktron.ai", "vikash", "15min")

    local, start = proposed_start()
    iso_local = local.strftime("%Y-%m-%dT%H:%M")
    interested = {"intent": "interested", "proposed_time": iso_local, "timezone": None}

    # exact POST payload
    cal = FakeCal([start])
    with cal.patch():
        uid = await booking.book(LINK, start, "Jane Doe", "jane@acme.test", "America/New_York")
    assert uid == "abc123", uid
    body = json.loads(cal.posts()[0].content)
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert body == {
        "eventTypeId": 1, "eventTypeSlug": "15min", "user": "vikash",
        "start": iso(start), "end": iso(start + timedelta(minutes=15)),
        "timeZone": "America/New_York", "language": "en", "metadata": {},
        "hasHashedBookingLink": False,
        "responses": {"name": "Jane Doe", "email": "jane@acme.test", "guests": []},
    }, body

    # open_slots reads the UTC times
    cal = FakeCal([start])
    with cal.patch():
        got = await booking.open_slots(LINK, start - timedelta(minutes=1), start + timedelta(minutes=15))
    assert got == [start], got

    # open slot: books once, reply starts with the Booked line
    cal = FakeCal([start])
    res = await draft(cal, interested)
    assert len(cal.posts()) == 1, len(cal.posts())
    assert res["booked"] == "abc123" and res["intent"] == "interested", res
    want = f"{local:%A, %b} {local.day} at 2:00 PM {local:%Z}"
    assert res["reply"].startswith(f"Hi Jane,\n\nBooked: {want}."), res["reply"]
    assert LINK in res["reply"]
    assert replies.reply_is_safe(res["reply"], ["cal.viktron.ai"]), res["reply"]

    # time not open: no booking call, link reply
    cal = FakeCal([start + timedelta(hours=1)])
    res = await draft(cal, interested)
    assert not cal.posts() and not res.get("booked"), res
    assert "Pick any slot here" in res["reply"], res["reply"]

    # Cal.com error: link reply
    cal = FakeCal([start], book_status=500)
    res = await draft(cal, interested)
    assert len(cal.posts()) == 1 and not res.get("booked"), res
    assert "Pick any slot here" in res["reply"], res["reply"]

    # campaign booking_url differs from settings.booking_url: no calls at all
    cal = FakeCal([start])
    res = await draft(cal, interested, lead(booking_url="https://cal.other.test/x/30min"))
    assert not cal.requests and not res.get("booked"), res

    # too soon (under 2 hours): no calls
    soon = (datetime.now(NY) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    cal = FakeCal([start])
    res = await draft(cal, {**interested, "proposed_time": soon})
    assert not cal.requests and not res.get("booked"), res

    # not interested in booking (question intent): no calls
    cal = FakeCal([start])
    res = await draft(cal, {**interested, "intent": "question"})
    assert not cal.requests and not res.get("booked"), res

    # placeholder contact name: attendee name is the email local part
    cal = FakeCal([start])
    await draft(cal, interested, lead(first_name=None, contact_name="Founder / Hiring Lead"))
    assert json.loads(cal.posts()[0].content)["responses"]["name"] == "jane", cal.posts()
    cal = FakeCal([start])
    await draft(cal, interested, lead(last_name="Doe"))
    assert json.loads(cal.posts()[0].content)["responses"]["name"] == "Jane Doe"

    # C1: an abbreviation or unknown zone never books; the link reply goes out
    for bad_tz in ("PST", "EST", "IST", "Mars/Olympus"):
        cal = FakeCal([start])
        res = await draft(cal, {**interested, "timezone": bad_tz})
        assert not cal.posts() and not res.get("booked") and "Pick any slot here" in res["reply"], (bad_tz, res)
    # C1: a real IANA zone books at the right UTC moment
    la = ZoneInfo("America/Los_Angeles")
    la_local = (datetime.now(la) + timedelta(days=3)).replace(hour=14, minute=0, second=0, microsecond=0)
    la_start = la_local.astimezone(timezone.utc)
    cal = FakeCal([la_start])
    res = await draft(cal, {**interested, "proposed_time": la_local.strftime("%Y-%m-%dT%H:%M"),
                            "timezone": "America/Los_Angeles"})
    assert res.get("booked") == "abc123", res
    assert json.loads(cal.posts()[0].content)["start"] == la_start.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # I3: an out-of-range year does not raise
    cal = FakeCal([start])
    res = await draft(cal, {**interested, "proposed_time": "9999-12-31T23:00"})
    assert not cal.posts() and "Pick any slot here" in res["reply"], res

    # M3: seconds are accepted
    cal = FakeCal([start])
    res = await draft(cal, {**interested, "proposed_time": iso_local + ":00"})
    assert res.get("booked") == "abc123", res

    await check_handle_inbound(start, iso_local)
    print("ALL CHECKS PASSED!")


async def check_handle_inbound(start, iso_local):
    """handle_inbound end to end: real DB rows, mocked Cal.com, LLM and mail send."""
    from app.database import get_db_connection, init_db
    await init_db()
    conn = await get_db_connection()
    cur = await conn.execute(
        "INSERT INTO inboxes (email, provider, smtp_host, smtp_user, smtp_password) "
        "VALUES ('bk@booking-check.test', 'smtp', 'localhost', 'u', 'x')")
    inbox_id = cur.lastrowid
    cur = await conn.execute("INSERT INTO campaigns (name, icp_prompt) VALUES ('bk-check', 'x')")
    campaign_id = cur.lastrowid
    await conn.commit()
    await conn.close()
    old = (settings.auto_reply_enabled, settings.max_auto_replies_per_lead)

    async def case(n, sent=0, prior=None, suppress=None):
        conn = await get_db_connection()
        await conn.execute(
            "INSERT INTO leads (campaign_id, email, first_name, status, sent_from_inbox, auto_replies_sent, "
            "personalized_body, reply_intent) VALUES (?, ?, 'Jane', 'sent', 'bk@booking-check.test', ?, 'hi', ?)",
            (campaign_id, f"jane{n}@booking-check.test", sent, prior))
        if suppress:
            await conn.execute("INSERT OR IGNORE INTO suppression_list (entry_type, value, reason) "
                               "VALUES ('email', ?, 'bk-check')", (suppress.format(n=n),))
        await conn.commit()
        await conn.close()
        cal = FakeCal([start])
        send = AsyncMock(return_value={"success": True})
        llm = AsyncMock(return_value={"intent": "interested", "proposed_time": iso_local, "timezone": None})
        with cal.patch(), patch.object(replies, "call_llm_json", llm), patch.object(replies, "send_single_email", send):
            await replies.handle_inbound(f"jane{n}@booking-check.test", "Re: hi", "Thursday 2pm works")
        conn = await get_db_connection()
        cur = await conn.execute("SELECT reply_intent FROM leads WHERE email = ?", (f"jane{n}@booking-check.test",))
        intent = (await cur.fetchone())["reply_intent"]
        await conn.close()
        return cal, send, intent

    try:
        cal, send, intent = await case(1)
        assert len(cal.posts()) == 1 and intent == "meeting_booked", (len(cal.posts()), intent)
        sent_body = send.await_args.args[3]  # the same real host list vetted this text
        assert sent_body.startswith("Hi Jane,\n\nBooked:") and "Cal.com" not in sent_body, sent_body

        settings.auto_reply_enabled = False
        cal, send, intent = await case(2)
        assert not cal.posts() and intent == "interested", (len(cal.posts()), intent)
        settings.auto_reply_enabled = True

        cal, send, intent = await case(3, sent=settings.max_auto_replies_per_lead)
        assert not cal.posts() and intent == "interested", (len(cal.posts()), intent)

        # I1: a second time request after a booking books nothing, sends nothing, keeps the state
        cal, send, intent = await case(4, prior="meeting_booked")
        assert not cal.posts() and not send.await_count and intent == "meeting_booked", (
            len(cal.posts()), send.await_count, intent)

        # I2: a suppressed sender (or sender domain) gets no booking
        cal, send, intent = await case(5, suppress="jane{n}@booking-check.test")
        assert not cal.posts(), len(cal.posts())
        cal, send, intent = await case(6, suppress="booking-check.test")
        assert not cal.posts(), len(cal.posts())
    finally:
        settings.auto_reply_enabled, settings.max_auto_replies_per_lead = old
        conn = await get_db_connection()
        await conn.execute("DELETE FROM messages WHERE lead_id IN (SELECT id FROM leads WHERE campaign_id = ?)", (campaign_id,))
        await conn.execute("DELETE FROM leads WHERE campaign_id = ?", (campaign_id,))
        await conn.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
        await conn.execute("DELETE FROM suppression_list WHERE reason = 'bk-check'")
        await conn.execute("DELETE FROM inboxes WHERE id = ?", (inbox_id,))
        await conn.execute("UPDATE campaigns SET hot_leads_count = (SELECT COUNT(*) FROM leads WHERE campaign_id = campaigns.id AND is_hot_lead = 1)")
        await conn.commit()
        await conn.close()


if __name__ == "__main__":
    assert settings.booking_url == LINK
    asyncio.run(run())
