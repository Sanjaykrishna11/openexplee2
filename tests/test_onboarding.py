"""Onboarding a second company: its own inbox and reply mailbox, and discovery that repeats."""
import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import BackgroundTasks, HTTPException

import app.database as database

database.DB_FILE = Path(tempfile.mkdtemp()) / "t.db"

from app.api import campaigns  # noqa: E402
from app.config import settings  # noqa: E402
from app.engine import replies, scheduler, sequencer  # noqa: E402


async def one(sql, args=()):
    conn = await database.get_db_connection()
    try:
        cur = await conn.execute(sql, args)
        row = await cur.fetchone()
        await conn.commit()
        return dict(row) if row else {"lastrowid": cur.lastrowid}
    finally:
        await conn.close()


async def run_checks():
    await database.init_db()
    settings.postal_address, settings.imap_host, settings.imap_user, settings.imap_password = "", "", "", ""
    inbox = (await one(
        "INSERT INTO inboxes (email, display_name, provider, smtp_host, smtp_port, smtp_user, smtp_password) "
        "VALUES ('ana@tryacme.test', 'Ana Ruiz', 'google', 'smtp.gmail.com', 587, 'ana@tryacme.test', 'pw')"))["lastrowid"]

    analysis = {"value_proposition": "v", "product_name": "Acme",
                "target_icps": [{"campaign_name": "A", "icp_query": "a"}, {"campaign_name": "B", "icp_query": "b"}]}
    with patch.object(campaigns, "analyze_my_product", new=AsyncMock(return_value=analysis)):
        # Automatic sending needs the company's own inbox.
        for bad in ({}, {"inbox_id": 999}):
            try:
                await campaigns.launch_autopilot(
                    campaigns.AutopilotRequest(url="https://acme.test", auto_send=True, **bad), BackgroundTasks())
                raise AssertionError(f"accepted {bad}")
            except HTTPException as exc:
                assert exc.status_code == 400
        made = await campaigns.launch_autopilot(campaigns.AutopilotRequest(
            url="https://acme.test", auto_send=True, inbox_id=inbox), BackgroundTasks())
        manual = await campaigns.launch_autopilot(
            campaigns.AutopilotRequest(url="https://acme.test"), BackgroundTasks())

    first = made["campaigns_created"][0]["id"]
    row = await one("SELECT * FROM campaigns WHERE id = ?", (first,))
    assert (row["auto_send"], row["inbox_id"], row["sender_name"], row["booking_url"]) \
        == (1, inbox, "Ana", ""), row
    off = await one("SELECT auto_send FROM campaigns WHERE id = ?", (manual["campaigns_created"][0]["id"],))
    assert off["auto_send"] == 0, "an unchecked box must not auto-send"

    # With no address set, the footer is the opt-out line alone.
    lead = (await one("INSERT INTO leads (campaign_id, email) VALUES (?, 'p@x.test')", (first,)))["lastrowid"]
    with patch.object(sequencer, "_send_via_smtp", new=AsyncMock(return_value="<m@x>")) as smtp:
        box = await sequencer.get_next_available_inbox(first)
        await sequencer.send_single_email(box, "p@x.test", "s", "b", lead_id=lead)
    body = smtp.await_args.args[3]
    assert body.rstrip().endswith(settings.opt_out_line.strip()), body

    # The connected inbox is the reply path, so first emails go out without a server-wide mailbox.
    await one("UPDATE campaigns SET status = 'ready' WHERE id = ?", (first,))
    with patch.object(scheduler, "dispatch_campaign_batch", new=AsyncMock(return_value={"dispatched": 1})) as batch:
        await scheduler.send_first_emails()
    assert [c.args[0] for c in batch.await_args_list] == [first]

    # Its replies and bounce notices are read. A mailbox that stops opening stops sending.
    await one("UPDATE leads SET sent_at = CURRENT_TIMESTAMP, status = 'sent' WHERE id = ?", (lead,))
    with patch.object(replies, "_fetch_imap", return_value=([], ["p@x.test", "stranger@y.test"])) as fetch:
        await replies.poll_replies()
    assert fetch.call_args.args[1:] == ("imap.gmail.com", "ana@tryacme.test", "pw")
    assert (await one("SELECT status FROM leads WHERE id = ?", (lead,)))["status"] == "bounced"
    assert not await sequencer._is_suppressed("stranger@y.test")
    with patch.object(replies, "_fetch_imap", side_effect=OSError("bad password")):
        await replies.poll_replies()
    assert (await one("SELECT status FROM inboxes WHERE id = ?", (inbox,)))["status"] == "error"
    with patch.object(replies, "_fetch_imap", return_value=([], [])):
        await replies.poll_replies()
    assert (await one("SELECT status FROM inboxes WHERE id = ?", (inbox,)))["status"] == "active"

    # An auto-send campaign that is short of leads gets one discovery run a day.
    with patch.object(campaigns, "run_discovery_task", new=AsyncMock()) as discover:
        assert await scheduler.top_up_discovery() is None, "autopilot searched it today"
        await one("UPDATE campaigns SET last_discovered_at = datetime('now', '-2 days') WHERE id = ?", (first,))
        assert await scheduler.top_up_discovery() == first
        await scheduler._discovery
        assert await scheduler.top_up_discovery() is None
    assert discover.await_count == 1

    # A saved postal address can be removed.
    from app.api.settings import SettingsUpdate, update_settings
    await update_settings(SettingsUpdate(postal_address="1 Old St"))
    await update_settings(SettingsUpdate(postal_address=""))
    assert settings.postal_address == ""
    assert (await one("SELECT value FROM app_settings WHERE key = 'postal_address'"))["value"] == ""
    print("ALL CHECKS PASSED!")


asyncio.run(run_checks())
