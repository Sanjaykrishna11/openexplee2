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
    assert replies.reply_is_safe(res["reply"], ["cal.viktron.ai", "cal.com"]), res["reply"]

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

    print("ALL CHECKS PASSED!")


if __name__ == "__main__":
    assert settings.booking_url == LINK
    asyncio.run(run())
