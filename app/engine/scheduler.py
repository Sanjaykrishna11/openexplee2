import asyncio
import traceback
from typing import Optional
from app.config import settings
from app.database import get_db_connection
from app.engine.sequencer import dispatch_campaign_batch, get_next_available_inbox, send_single_email
from app.engine.replies import booking_link, imap_host_for, poll_replies, sync_relay_bounces
from app.engine.copywriter import generate_cold_email, greeting_name
from app.engine.sellbird_link import IMPORT_MARKER, run_sync
from app.engine.verifier import verify_email_smtp


async def reset_daily_inbox_quotas() -> int:
    """Resets sent_today to 0 for inboxes whose last send was prior to today (UTC)."""
    conn = await get_db_connection()
    try:
        cur = await conn.execute("""
            UPDATE inboxes
            SET sent_today = 0
            WHERE sent_today > 0
              AND (last_sent_at IS NULL OR DATE(last_sent_at) < DATE('now'))
        """)
        await conn.commit()
        return cur.rowcount
    finally:
        await conn.close()


async def process_due_followups(limit: int = 10) -> int:
    """Sends scheduled Day-3 / Day-7 follow-ups for leads that have not replied yet."""
    conn = await get_db_connection()
    try:
        cur = await conn.execute("""
            SELECT l.*, c.booking_url FROM leads l
            LEFT JOIN campaigns c ON c.id = l.campaign_id
            LEFT JOIN inboxes i ON i.id = c.inbox_id
            WHERE l.status = 'sent'
              -- A campaign pinned to an inbox that is full today waits. Without this, its leads
              -- fill the batch on every tick and no other campaign sends.
              AND (c.inbox_id IS NULL OR (i.status = 'active' AND i.sent_today < i.daily_quota))
              AND l.is_hot_lead = 0
              AND l.followup_step IN (1, 2)
              AND l.next_followup_at IS NOT NULL
              AND l.next_followup_at <= CURRENT_TIMESTAMP
              AND l.verification_status IN ('verified', 'catch_all')
              AND l.email IS NOT NULL AND l.email != ''
            LIMIT ?
        """, (limit,))
        leads = [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()

    sent_count = 0
    for lead in leads:
        inbox = await get_next_available_inbox(lead.get("campaign_id"))
        if not inbox:
            continue  # this lead's inbox filled up during the batch; the next lead can use another

        orig_subj = lead.get("personalized_subject") or f"quick question for {lead.get('company_name', 'you')}"
        subj = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
        first_name = greeting_name(lead.get("contact_name"))

        if lead.get("followup_step") == 1:
            link = booking_link(lead)
            cal_line = f"\n\nHappy to jump on a quick 15-min call — pick any slot here: {link}" if link else "\n\nOpen to a quick 5-minute chat this week?"
            body = (
                f"Hi {first_name},\n\n"
                f"I am sending this once more in case my first note went to the wrong person. "
                f"If someone else handles this, tell me and I will write to them.{cal_line}"
            )
        else:
            body = (
                f"Hi {first_name},\n\n"
                f"Haven't heard back, so I'll assume now isn't the right time and won't follow up again.\n\n"
                f"Feel free to reply anytime if this becomes a priority."
            )

        # A "Re:" subject with no thread headers reads as a faked reply. Point at the first email.
        conn = await get_db_connection()
        try:
            cur = await conn.execute(
                "SELECT message_id FROM messages WHERE lead_id = ? AND direction = 'outbound' "
                "AND message_id IS NOT NULL ORDER BY id LIMIT 1", (lead["id"],))
            first = await cur.fetchone()
        finally:
            await conn.close()
        res = await send_single_email(
            inbox, lead["email"], subj, body, lead_id=lead["id"],
            in_reply_to=first["message_id"] if first else None,
        )
        if res["success"]:
            sent_count += 1

    return sent_count


async def send_first_emails() -> int:
    """Sends one first email for each ready campaign that has a verified lead with no email yet."""
    # Hold first emails until the app can read opt-outs and the footer has a postal address.
    shared_mailbox = bool(settings.imap_host and settings.imap_user and settings.imap_password)
    conn = await get_db_connection()
    try:
        # auto_send is the Auto-send switch on the campaign card in the dashboard.
        cur = await conn.execute(
            "SELECT c.id, c.postal_address, i.provider, i.smtp_host, i.imap_host FROM campaigns c "
            "LEFT JOIN inboxes i ON i.id = c.inbox_id WHERE c.status = 'ready' AND c.auto_send = 1")
        campaign_ids = [
            r["id"] for r in map(dict, await cur.fetchall())
            if (r["postal_address"] or settings.postal_address).strip() and (shared_mailbox or imap_host_for(r))
        ]
    finally:
        await conn.close()

    sent = 0
    for campaign_id in campaign_ids:
        # limit=1: the batch function waits min_delay_seconds or more after each send,
        # so one lead for each campaign keeps the gap between emails.
        sent += (await dispatch_campaign_batch(campaign_id, limit=1))["dispatched"]
    return sent


async def prepare_pending_leads(limit: int = 3) -> int:
    """Asks the mail server about leads whose mailbox nobody checked, and writes the email
    for confirmed leads that have none. Without this, such leads wait for ever."""
    conn = await get_db_connection()
    try:
        cur = await conn.execute("""
            SELECT l.*, c.value_proposition, c.booking_url AS campaign_booking_url, c.sender_name FROM leads l
            JOIN campaigns c ON c.id = l.campaign_id
            WHERE l.status IN ('enriched', 'queued', 'discovered')
              AND l.email IS NOT NULL AND l.email != ''
              AND (l.verification_status = 'unverified'
                   OR (l.verification_status = 'risky' AND l.verification_reason LIKE '%not checked%')
                   OR (l.verification_status IN ('verified', 'catch_all')
                       AND TRIM(COALESCE(l.personalized_body, '')) = ''))
            LIMIT ?
        """, (limit,))
        leads = [dict(r) for r in await cur.fetchall()]
    finally:
        await conn.close()

    for lead in leads:
        status, reason = lead["verification_status"], lead["verification_reason"]
        if status not in ("verified", "catch_all"):
            checked = await verify_email_smtp(lead["email"])
            status, reason = checked["status"], checked["details"]
            # Sellbird guesses name patterns. A catch-all domain accepts every guess, so its
            # answer proves nothing. A published address at a catch-all domain stays sendable.
            from_sellbird = IMPORT_MARKER in (lead["verification_reason"] or "")
            if status == "catch_all" and from_sellbird:
                status, reason = "risky", "Sellbird guessed this address and the domain accepts every address, so it is not confirmed."
            if from_sellbird and IMPORT_MARKER not in reason:
                reason = f"{IMPORT_MARKER}; {reason}"  # a later check must still see where the address came from
        subject, body = lead.get("personalized_subject"), lead.get("personalized_body")
        if status in ("verified", "catch_all") and not (body or "").strip():
            draft = await generate_cold_email(
                company_name=lead.get("company_name") or lead.get("company_domain") or "",
                company_domain=lead.get("company_domain") or "",
                contact_name=lead.get("contact_name") or "",
                job_title=lead.get("job_title") or "",
                company_summary="",
                value_proposition=lead.get("value_proposition") or "",
                booking_url=lead.get("campaign_booking_url"),
                **({"sender_name": lead["sender_name"]} if lead.get("sender_name") else {}),
            )
            subject, body = draft["subject"], draft["body"]
        conn = await get_db_connection()
        try:
            await conn.execute(
                "UPDATE leads SET verification_status = ?, verification_reason = ?, "
                "personalized_subject = ?, personalized_body = ? WHERE id = ?",
                (status, reason, subject, body, lead["id"]))
            await conn.commit()
        finally:
            await conn.close()
    return len(leads)


_discovery: Optional[asyncio.Task] = None


async def top_up_discovery() -> Optional[int]:
    """Starts one lead search for an auto-send campaign that is running out of sendable leads.
    At most one search at a time, and one a day for each campaign. Returns the campaign id."""
    global _discovery
    if _discovery and not _discovery.done():
        return None
    conn = await get_db_connection()
    try:
        cur = await conn.execute("""
            SELECT c.id, c.icp_prompt, c.value_proposition FROM campaigns c
            WHERE c.auto_send = 1 AND c.status IN ('ready', 'error')
              AND (c.last_discovered_at IS NULL OR c.last_discovered_at <= datetime('now', '-1 day'))
              AND (SELECT COUNT(*) FROM leads l WHERE l.campaign_id = c.id
                   AND l.status IN ('enriched', 'queued', 'discovered')
                   AND l.verification_status IN ('verified', 'catch_all')) < 5
            ORDER BY c.last_discovered_at ASC NULLS FIRST, c.id LIMIT 1
        """)
        row = await cur.fetchone()
        if not row:
            return None
        await conn.execute("UPDATE campaigns SET last_discovered_at = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],))
        await conn.commit()
    finally:
        await conn.close()
    from app.api.campaigns import run_discovery_task  # imported here: the API layer imports the engine
    # A search takes minutes, so it runs beside the tick and replies are still read on time.
    _discovery = asyncio.create_task(
        run_discovery_task(row["id"], row["icp_prompt"], row["value_proposition"] or ""))
    return row["id"]


async def run_scheduler_loop(interval_seconds: int = 300) -> None:
    """Background loop for daily quota resets and automated follow-up sequences."""
    while True:
        try:
            await reset_daily_inbox_quotas()
            # Bounces first, and before the reply check, which can end the tick early.
            # A follow-up to a refused address costs sender reputation.
            try:
                await sync_relay_bounces()
            except Exception as exc:
                print(f"[Scheduler] Relay bounce check failed: {exc}")
            # Sellbird link and lead preparation send nothing, so a failure here only waits a tick.
            try:
                await asyncio.to_thread(run_sync, settings.sellbird_campaign_id or None, True)
                await prepare_pending_leads()
                await top_up_discovery()
            except Exception as exc:
                print(f"[Scheduler] Sellbird sync or lead preparation failed: {exc!r}")
            # Replies next: someone who answered or opted out must not get a follow-up.
            try:
                await poll_replies()
            except Exception as exc:
                # ponytail: if the mailbox can't be read we can't know who replied, so
                # hold follow-ups this tick. Upgrade: alert the owner after N failed ticks.
                print(f"[Scheduler] Reply check failed, follow-ups held this tick: {exc}")
                await asyncio.sleep(interval_seconds)
                continue
            await process_due_followups(limit=5)
            await send_first_emails()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"[Scheduler] Background tick error: {exc!r}")
            traceback.print_exc()
        await asyncio.sleep(interval_seconds)

