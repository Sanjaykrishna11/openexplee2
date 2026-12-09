import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import HTTPException
from app.database import init_db, get_db_connection
from app.api.settings import update_settings, load_persisted_settings, SettingsUpdate
from app.api.cloudflare import handle_inbound_reply, InboundWebhookPayload
from app.api.accounts import create_inbox, InboxCreate
from app.api.mcp import MCP_TOOLS
from app.config import settings
from app.engine.sequencer import send_single_email
from app.engine.verifier import enrich_person_email
from app.engine.scheduler import reset_daily_inbox_quotas, process_due_followups, send_first_emails, prepare_pending_leads
from app.engine.llm import _extract_json_blob
from app.engine.copywriter import generate_cold_email


async def run_checks():
    await init_db()

    # 1. Settings persistence across restarts
    await update_settings(SettingsUpdate(default_llm_provider="anthropic", anthropic_api_key="sk-ant-test123456"))
    settings.default_llm_provider = "gemini"
    settings.anthropic_api_key = None
    await load_persisted_settings()
    assert settings.default_llm_provider == "anthropic"
    assert settings.anthropic_api_key == "sk-ant-test123456"

    conn = await get_db_connection()
    await conn.execute("DELETE FROM app_settings WHERE key IN ('default_llm_provider', 'anthropic_api_key')")
    await conn.commit()
    await conn.close()
    settings.default_llm_provider = "gemini"
    settings.anthropic_api_key = None

    # 2. Primary Domain Shield blocks sending from viktron.ai directly
    shield_blocked = False
    try:
        await create_inbox(
            InboxCreate(
                email="vikash@viktron.ai", display_name="Vikash",
                provider="google", smtp_user="vikash@viktron.ai", smtp_password="x",
            )
        )
    except HTTPException as exc:
        shield_blocked = exc.status_code == 400 and "protected" in exc.detail.lower()
    assert shield_blocked, "Expected primary domain viktron.ai to be protected!"

    # 3. Suppression list blocks sending even if queued
    conn = await get_db_connection()
    await conn.execute(
        "INSERT OR IGNORE INTO suppression_list (entry_type, value, reason) VALUES ('email', 'blocked@test.invalid', 'test')"
    )
    await conn.commit()
    await conn.close()

    sup_res = await send_single_email(
        {"id": 1, "email": "ck@aspendash.com", "provider": "cf_worker", "smtp_host": "https://x.workers.dev", "smtp_password": "t"},
        "blocked@test.invalid", "Hi", "Body",
    )
    assert sup_res["success"] is False and "Suppressed" in sup_res["error"]

    conn = await get_db_connection()
    await conn.execute("DELETE FROM suppression_list WHERE value = 'blocked@test.invalid'")
    await conn.commit()
    await conn.close()

    # 4. cf_worker & mailflare dispatch payloads
    mock_resp = MagicMock(status_code=200, text='{"ok":true}')
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post = AsyncMock(return_value=mock_resp)

    with patch("app.engine.sequencer.httpx.AsyncClient", return_value=mock_client), \
         patch("app.engine.sequencer._record_send_success", new=AsyncMock()) as rec_mock:
        cf_inbox = {
            "id": 99, "provider": "cf_worker", "email": "ck@aspendash.com",
            "display_name": "Cristy Krall", "smtp_host": "https://mailer.example.workers.dev",
            "smtp_user": "cf", "smtp_password": "secret-token",
            "cc_email": "vikash@viktron.ai", "reply_to": "vikash@viktron.ai",
        }
        res1 = await send_single_email(cf_inbox, "galen@demoya.com", "Re: Intro", "Hello!", lead_id=None)
        assert res1["success"] is True

        mf_inbox = {
            "id": 100, "provider": "mailflare", "email": "ck@aspendash.com",
            "display_name": "Cristy Krall", "smtp_host": "https://mailflare.example.workers.dev",
            "smtp_user": "mbx_123", "smtp_password": "mf-api-key",
            "cc_email": "vikash@viktron.ai", "reply_to": "vikash@viktron.ai",
        }
        res2 = await send_single_email(mf_inbox, "galen@demoya.com", "Re: Intro", "Hello!", lead_id=None)
        assert res2["success"] is True and rec_mock.await_count == 2

    # 5. enrich_person_email stops fast on nonexistent domain + MCP tools registered
    enrich_res = await enrich_person_email("John", "Doe", "nonexistent-domain-xyz-99999.invalid")
    assert enrich_res["status"] == "invalid"
    assert len(MCP_TOOLS) == 9

    # 6. Inbound webhook handler
    settings.inbound_webhook_token = "check-token"
    wb_res = await handle_inbound_reply(
        InboundWebhookPayload(from_email="Nobody <nobody_test_check@invalid.local>", to_email="ck@aspendash.com", subject="Re: Hi"),
        authorization="Bearer check-token",
    )
    assert wb_res["ok"] is True and wb_res["sender"] == "nobody_test_check@invalid.local"

    # 7. Scheduler quota reset & due follow-ups check
    reset_count = await reset_daily_inbox_quotas()
    assert isinstance(reset_count, int)
    due_count = await process_due_followups(limit=0)
    assert due_count == 0

    # 8. LLM JSON parser & Cal.com booking CTA injection
    parsed_blob = _extract_json_blob("Here is JSON:\n```json\n{\"ok\": true}\n```")
    assert parsed_blob == {"ok": True}
    with patch("app.engine.copywriter.call_llm_json", new=AsyncMock(return_value=None)):
        draft = await generate_cold_email("Acme", "acme.com", "Jane Doe", "CTO", "AI workflows", "Agent governance")
        assert "https://cal.viktron.ai/vikash/15min" in draft["body"]

    # 9. An automatic answer is a fixed text: nothing the model writes reaches the prospect.
    from app.engine import replies
    lead = {"first_name": "Jane", "booking_url": "https://cal.example.com/x", "personalized_body": "hi"}
    with patch.object(replies, "call_llm_json", new=AsyncMock(return_value={"intent": "question", "reply": "We support everything!"})):
        answer = await replies._draft_reply(lead, "Does it work with X?")
    assert "support everything" not in answer["reply"] and "https://cal.example.com/x" in answer["reply"]
    with patch.object(replies, "call_llm_json", new=AsyncMock(return_value={"intent": "not_now"})):
        assert (await replies._draft_reply(lead, "later"))["reply"] == ""

    # 10. A campaign whose inbox is full today does not block another campaign's follow-ups.
    conn = await get_db_connection()
    ids = {}
    for key, used in (("full", 5), ("free", 0)):
        cur = await conn.execute(
            "INSERT INTO inboxes (email, provider, smtp_host, smtp_user, smtp_password, daily_quota, sent_today) "
            "VALUES (?, 'smtp', 'localhost', 'u', 'x', 5, ?)", (f"{key}@stall-check.test", used))
        inbox_id = cur.lastrowid
        cur = await conn.execute("INSERT INTO campaigns (name, icp_prompt, inbox_id) VALUES (?, 'x', ?)", (key, inbox_id))
        ids[key] = (inbox_id, cur.lastrowid)
    for n, key in enumerate(["full"] * 5 + ["free"]):
        await conn.execute(
            "INSERT INTO leads (campaign_id, email, status, verification_status, followup_step, next_followup_at) "
            "VALUES (?, ?, 'sent', 'verified', 1, '2000-01-01 00:00:00')", (ids[key][1], f"lead{n}@{key}.test"))
    await conn.commit()
    await conn.close()
    try:
        with patch("app.engine.scheduler.send_single_email", new=AsyncMock(return_value={"success": True})) as send:
            await process_due_followups(limit=5)
        recipients = [call.args[1] for call in send.await_args_list]
        assert "lead5@free.test" in recipients and not any(r.endswith("@full.test") for r in recipients)
    finally:
        conn = await get_db_connection()
        for inbox_id, campaign_id in ids.values():
            await conn.execute("DELETE FROM leads WHERE campaign_id = ?", (campaign_id,))
            await conn.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
            await conn.execute("DELETE FROM inboxes WHERE id = ?", (inbox_id,))
        await conn.commit()
        await conn.close()

    # 11. First emails go out by themselves only when the IMAP login is set (no postal address needed),
    # and never for a campaign whose Auto-send switch is off.
    from app.api.campaigns import CampaignUpdate, update_campaign
    conn = await get_db_connection()
    check_ids = []
    for name in ("auto-check on", "auto-check off"):
        cur = await conn.execute("INSERT INTO campaigns (name, icp_prompt, status) VALUES (?, 'x', 'ready')", (name,))
        check_ids.append(cur.lastrowid)
    await conn.commit()
    await conn.close()
    await update_campaign(check_ids[1], CampaignUpdate(auto_send=False))  # a new campaign starts with the switch on
    saved = (settings.postal_address, settings.imap_host, settings.imap_user, settings.imap_password)
    try:
        with patch("app.engine.scheduler.dispatch_campaign_batch", new=AsyncMock(return_value={"dispatched": 1})) as batch:
            settings.postal_address, settings.imap_host = "", ""
            assert await send_first_emails() == 0 and not batch.await_count
            settings.postal_address, settings.imap_host, settings.imap_user, settings.imap_password = "", "h", "u", "p"
            assert await send_first_emails() >= 1
            called = [c.args[0] for c in batch.await_args_list]
            assert check_ids[0] in called and check_ids[1] not in called
            # Switch the second campaign on again: the scheduler now sends for it too.
            await update_campaign(check_ids[1], CampaignUpdate(auto_send=True))
            batch.reset_mock()
            await send_first_emails()
            assert check_ids[1] in [c.args[0] for c in batch.await_args_list]
    finally:
        settings.postal_address, settings.imap_host, settings.imap_user, settings.imap_password = saved
        conn = await get_db_connection()
        await conn.execute("DELETE FROM campaigns WHERE name LIKE 'auto-check%'")
        await conn.commit()
        await conn.close()

    # 12. A Sellbird guess at a catch-all domain is not sendable. A published address there is.
    conn = await get_db_connection()
    cur = await conn.execute("INSERT INTO campaigns (name, icp_prompt) VALUES ('guess-check', 'x')")
    guess_campaign = cur.lastrowid
    for email, reason in (("guess@catchall.test", "imported from Sellbird"), ("published@catchall.test", "Hiring inbox published on a page")):
        await conn.execute(
            "INSERT INTO leads (campaign_id, email, status, verification_status, verification_reason) "
            "VALUES (?, ?, 'discovered', 'unverified', ?)", (guess_campaign, email, reason))
    await conn.commit()
    await conn.close()
    try:
        catch_all = {"status": "catch_all", "details": "Domain accepts every address."}
        draft = {"subject": "s", "body": "b"}
        with patch("app.engine.scheduler.verify_email_smtp", new=AsyncMock(return_value=catch_all)), \
             patch("app.engine.scheduler.generate_cold_email", new=AsyncMock(return_value=draft)):
            await prepare_pending_leads(limit=10)
        conn = await get_db_connection()
        cur = await conn.execute("SELECT email, verification_status, personalized_body FROM leads WHERE campaign_id = ?", (guess_campaign,))
        rows = {r["email"]: dict(r) for r in await cur.fetchall()}
        await conn.close()
        got = {email: row["verification_status"] for email, row in rows.items()}
        assert got == {"guess@catchall.test": "risky", "published@catchall.test": "catch_all"}, got
        assert rows["published@catchall.test"]["personalized_body"] == "b", rows
        assert not (rows["guess@catchall.test"]["personalized_body"] or "").strip(), rows
    finally:
        conn = await get_db_connection()
        await conn.execute("DELETE FROM leads WHERE campaign_id = ?", (guess_campaign,))
        await conn.execute("DELETE FROM campaigns WHERE id = ?", (guess_campaign,))
        await conn.commit()
        await conn.close()

    # 13. C2: a Sellbird lead whose first check is inconclusive keeps the marker, so a later catch_all stays risky
    conn = await get_db_connection()
    cur = await conn.execute("INSERT INTO campaigns (name, icp_prompt) VALUES ('marker-check', 'x')")
    marker_campaign = cur.lastrowid
    await conn.execute(
        "INSERT INTO leads (campaign_id, email, status, verification_status, verification_reason) "
        "VALUES (?, 'm@catchall.test', 'discovered', 'unverified', 'imported from Sellbird')", (marker_campaign,))
    await conn.commit()
    await conn.close()
    try:
        unsure = {"status": "risky", "details": "Mailbox not checked: server did not answer."}
        catch_all = {"status": "catch_all", "details": "Domain accepts every address."}
        draft = {"subject": "s", "body": "b"}
        for answer in (unsure, catch_all):
            with patch("app.engine.scheduler.verify_email_smtp", new=AsyncMock(return_value=answer)), \
                 patch("app.engine.scheduler.generate_cold_email", new=AsyncMock(return_value=draft)):
                await prepare_pending_leads(limit=10)
        conn = await get_db_connection()
        cur = await conn.execute("SELECT verification_status, personalized_body FROM leads WHERE campaign_id = ?", (marker_campaign,))
        row = dict(await cur.fetchone())
        await conn.close()
        assert row["verification_status"] == "risky" and not (row["personalized_body"] or "").strip(), row
    finally:
        conn = await get_db_connection()
        await conn.execute("DELETE FROM leads WHERE campaign_id = ?", (marker_campaign,))
        await conn.execute("DELETE FROM campaigns WHERE id = ?", (marker_campaign,))
        await conn.commit()
        await conn.close()

    print("ALL CHECKS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_checks())
