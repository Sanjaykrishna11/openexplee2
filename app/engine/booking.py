"""Reads open slots and books one on a self-hosted Cal.com. Both calls swallow errors, so the
caller falls back to the plain booking-link reply."""
import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.config import settings

_ISO = "%Y-%m-%dT%H:%M:%S.000Z"


def parse_link(link: str) -> Tuple[str, str, str]:
    """https://<host>/<username>/<slug> -> (origin, username, slug)."""
    u = urlparse(link)
    username, slug = u.path.strip("/").split("/")[:2]
    return f"{u.scheme}://{u.netloc}", username, slug


async def open_slots(link: str, start: datetime, end: datetime) -> List[datetime]:
    try:
        origin, username, slug = parse_link(link)
        query = {"json": {
            "usernameList": [username], "eventTypeSlug": slug, "eventTypeId": settings.booking_event_type_id,
            "startTime": start.astimezone(timezone.utc).strftime(_ISO),
            "endTime": end.astimezone(timezone.utc).strftime(_ISO),
            "timeZone": settings.booking_timezone, "isTeamEvent": False,
        }}
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{origin}/api/trpc/slots/getSchedule", params={"input": json.dumps(query)})
        r.raise_for_status()
        days = r.json()["result"]["data"]["json"]["slots"]
        return [
            datetime.strptime(s["time"], _ISO).replace(tzinfo=timezone.utc)
            for slots in days.values() for s in slots
        ]
    except Exception as exc:
        print(f"[Booking] open_slots failed: {exc}")
        return []


async def book(link: str, start: datetime, name: str, email: str, tz: str) -> Optional[str]:
    """Returns the Cal.com booking uid, or None on any failure."""
    try:
        origin, username, slug = parse_link(link)
        start = start.astimezone(timezone.utc)
        payload = {
            "eventTypeId": settings.booking_event_type_id, "eventTypeSlug": slug, "user": username,
            "start": start.strftime(_ISO),
            "end": (start + timedelta(minutes=settings.booking_length_minutes)).strftime(_ISO),
            "timeZone": tz, "language": "en", "metadata": {}, "hasHashedBookingLink": False,
            "responses": {"name": name, "email": email, "guests": []},
        }
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(f"{origin}/api/book/event", json=payload)
        if r.status_code != 200:
            print(f"[Booking] Cal.com answered {r.status_code}")
            return None
        return r.json().get("uid") or None
    except Exception as exc:
        print(f"[Booking] book failed: {exc}")
        return None
