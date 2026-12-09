from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel
from typing import Optional, List
from urllib.parse import urlparse
from app.database import get_db_connection
from app.engine.discovery import discover_leads_for_icp
from app.engine.verifier import verify_email_smtp
from app.engine.copywriter import generate_cold_email
from app.engine.sequencer import dispatch_campaign_batch, get_next_available_inbox
from app.engine.analyzer import analyze_my_product

router = APIRouter(prefix="/api/campaigns", tags=["campaigns"])


class ProductAnalyzeRequest(BaseModel):
    url: str


class AutopilotRequest(BaseModel):
    url: str
    auto_send: bool = False
    max_campaigns: int = 3
    leads_per_campaign: int = 5
    inbox_id: Optional[int] = None
    postal_address: str = ""
    booking_url: str = ""


@router.post("/analyze-product")
async def analyze_product_endpoint(req: ProductAnalyzeRequest):
    return await analyze_my_product(req.url)


@router.post("/autopilot")
async def launch_autopilot(req: AutopilotRequest, background_tasks: BackgroundTasks):
    """
    Explee-style 1-click autopilot:
    1. Crawls the submitted website & extracts product + ICP segments
    2. Creates campaigns for each ICP segment
    3. Discovers leads, verifies mailboxes, drafts AI copy, and optionally auto-sends
    """
    sender_name = None
    if req.inbox_id is not None:
        conn = await get_db_connection()
        try:
            cur = await conn.execute("SELECT display_name FROM inboxes WHERE id = ?", (req.inbox_id,))
            inbox = await cur.fetchone()
        finally:
            await conn.close()
        if not inbox:
            raise HTTPException(status_code=400, detail="That sending inbox does not exist.")
        sender_name = ((inbox["display_name"] or "").split() or [None])[0]
    if req.auto_send and (req.inbox_id is None or not req.postal_address.strip()):
        raise HTTPException(status_code=400, detail=(
            "Automatic sending needs this company's sending inbox and its postal address. "
            "US law requires the address in every commercial email."))

    analysis = await analyze_my_product(req.url)
    value_prop = analysis.get("value_proposition") or f"Solutions by {req.url}"
    product_name = analysis.get("product_name", req.url)
    host = (urlparse(req.url).netloc or "").replace("www.", "").strip()
    workspace = "FindMyFuture" if "findmyfuture" in host.lower() else ("Viktron.ai" if "viktron" in host.lower() else (host or product_name.split("|")[0].strip()[:40] or "Default"))
    icps = (analysis.get("target_icps") or [])[: max(1, min(req.max_campaigns, 6))]

    created = []
    conn = await get_db_connection()
    try:
        for icp in icps:
            camp_name = icp.get("campaign_name") or "Target ICP"
            icp_query = icp.get("icp_query") or value_prop
            cursor = await conn.execute(
                """
                INSERT INTO campaigns (name, icp_prompt, target_industry, value_proposition, workspace, status,
                    auto_send, inbox_id, postal_address, sender_name, booking_url, last_discovered_at)
                VALUES (?, ?, ?, ?, ?, 'discovering', ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (camp_name, icp_query, product_name[:80], value_prop, workspace, int(req.auto_send),
                 req.inbox_id, req.postal_address.strip() or None, sender_name, req.booking_url.strip()),
            )
            cid = cursor.lastrowid
            created.append({"id": cid, "name": camp_name, "icp_query": icp_query})
            background_tasks.add_task(
                run_discovery_task,
                cid,
                icp_query,
                value_prop,
                max(1, min(req.leads_per_campaign, 15)),
            )
        await conn.commit()
    finally:
        await conn.close()

    return {
        "product_name": product_name,
        "value_proposition": value_prop,
        "key_features": analysis.get("key_features", []),
        "crawled_subpages": analysis.get("crawled_subpages", []),
        "auto_send": req.auto_send,
        "campaigns_created": created,
    }


class CampaignCreate(BaseModel):
    name: str
    icp_prompt: str
    target_industry: Optional[str] = "B2B SaaS"
    value_proposition: str
    workspace: Optional[str] = "Viktron.ai"
    auto_send: bool = False


async def run_discovery_task(
    campaign_id: int,
    icp_prompt: str,
    value_prop: str,
    max_companies: int = 8,
):
    # Set status to discovering
    conn = await get_db_connection()
    try:
        await conn.execute("UPDATE campaigns SET status = 'discovering' WHERE id = ?", (campaign_id,))
        await conn.commit()
        cur = await conn.execute("SELECT booking_url, sender_name FROM campaigns WHERE id = ?", (campaign_id,))
        camp_row = await cur.fetchone()
        campaign_booking_url = camp_row["booking_url"] if camp_row else None
        sender = {"sender_name": camp_row["sender_name"]} if camp_row and camp_row["sender_name"] else {}
    finally:
        await conn.close()

    try:
        # A company already held by any campaign is skipped before the search fills its quota,
        # so a repeat run finds new companies and no company is approached twice.
        conn = await get_db_connection()
        try:
            cur = await conn.execute("SELECT DISTINCT company_domain FROM leads WHERE company_domain IS NOT NULL")
            known = {r["company_domain"].lower() for r in await cur.fetchall()}
        finally:
            await conn.close()
        leads = await discover_leads_for_icp(icp_prompt, max_companies=max_companies, exclude=known)

        enriched_leads = []
        for l in leads:
            # No status from discovery means nobody checked the mailbox: verify it, never assume.
            ver_status = l.get("verification_status") or "unverified"
            ver_reason = l.get("verification_details") or ""
            if ver_status == "unverified" and l.get("email"):
                try:
                    ver_res = await verify_email_smtp(l["email"], timeout=2.0)
                    ver_status = ver_res.get("status", "unverified")
                    ver_reason = ver_res.get("details", "")
                except Exception as ve:
                    ver_reason = str(ve)

            # Auto-draft AI personalized email
            subject = f"quick question for {l['company_name']}"
            body = f"Hi {l['contact_name'].split()[0] if l.get('contact_name') else 'there'},\n\nSaw what you are building at {l['company_name']} and wanted to connect."
            try:
                email_draft = await generate_cold_email(
                    company_name=l["company_name"],
                    company_domain=l["company_domain"],
                    contact_name=l["contact_name"],
                    job_title=l["job_title"],
                    company_summary=l.get("summary", ""),
                    value_proposition=value_prop,
                    booking_url=campaign_booking_url,
                    **sender,
                )
                if email_draft.get("subject"):
                    subject = email_draft["subject"]
                if email_draft.get("body"):
                    body = email_draft["body"]
            except Exception as ge:
                print(f"[Discovery] Copy generation note: {ge}")

            enriched_leads.append({
                **l,
                "verification_status": ver_status,
                "verification_reason": ver_reason,
                "personalized_subject": subject,
                "personalized_body": body,
            })

        # Save to DB in one clean transaction
        conn = await get_db_connection()
        try:
            for l in enriched_leads:
                await conn.execute("""
                    INSERT INTO leads (
                        campaign_id, company_name, company_domain, website_url,
                        contact_name, job_title, email, status,
                        verification_status, verification_reason,
                        personalized_subject, personalized_body
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'enriched', ?, ?, ?, ?)
                """, (
                    campaign_id, l["company_name"], l["company_domain"], l["website_url"],
                    l["contact_name"], l["job_title"], l["email"],
                    l["verification_status"], l["verification_reason"],
                    l["personalized_subject"], l["personalized_body"]
                ))

            await conn.execute("""
                UPDATE campaigns 
                SET total_leads = (SELECT COUNT(*) FROM leads WHERE campaign_id = ?),
                    status = 'ready'
                WHERE id = ?
            """, (campaign_id, campaign_id))
            await conn.commit()
        finally:
            await conn.close()

    except Exception as e:
        print(f"[Campaign Task Error]: {e}")
        conn = await get_db_connection()
        try:
            await conn.execute("UPDATE campaigns SET status = CASE WHEN EXISTS(SELECT 1 FROM leads WHERE campaign_id = campaigns.id) "
                "THEN 'ready' ELSE 'error' END WHERE id = ?", (campaign_id,))
            await conn.commit()
        finally:
            await conn.close()


@router.get("")
async def list_campaigns():
    conn = await get_db_connection()
    cursor = await conn.execute("""
        SELECT c.*,
            (SELECT i.email FROM inboxes i WHERE i.id = c.inbox_id) as inbox_email,
            (SELECT COUNT(*) FROM leads l WHERE l.campaign_id = c.id AND l.verification_status IN ('verified', 'catch_all')) as verified_count,
            (SELECT COUNT(*) FROM leads l WHERE l.campaign_id = c.id AND l.status = 'sent') as sent_leads_count,
            (SELECT COUNT(*) FROM leads l WHERE l.campaign_id = c.id AND l.status IN ('enriched', 'queued', 'discovered') AND l.verification_status IN ('verified', 'catch_all') AND l.email IS NOT NULL AND l.email != '') as ready_leads_count
        FROM campaigns c
        ORDER BY c.created_at DESC
    """)
    rows = await cursor.fetchall()
    await conn.close()

    result = []
    for r in rows:
        d = dict(r)
        total = d.get("total_leads") or 0
        sent = d.get("sent_count") or d.get("sent_leads_count") or 0
        raw_status = d.get("status", "draft")

        # Determine real-time display status
        if raw_status in ("discovering", "sending"):
            d["display_status"] = raw_status
        elif total == 0:
            d["display_status"] = "no_leads"
        elif total > 0 and sent >= total:
            d["display_status"] = "completed"
        elif total > 0 and sent < total:
            d["display_status"] = "ready"
        else:
            d["display_status"] = raw_status

        result.append(d)
    return result


@router.post("")
async def create_campaign(req: CampaignCreate, background_tasks: BackgroundTasks):
    conn = await get_db_connection()
    cursor = await conn.execute("""
        INSERT INTO campaigns (name, icp_prompt, target_industry, value_proposition, workspace, status, auto_send)
        VALUES (?, ?, ?, ?, ?, 'draft', ?)
    """, (req.name, req.icp_prompt, req.target_industry, req.value_proposition, req.workspace or "Viktron.ai",
          int(req.auto_send)))
    campaign_id = cursor.lastrowid
    await conn.commit()
    await conn.close()

    # Automatically trigger discovery in the background
    background_tasks.add_task(run_discovery_task, campaign_id, req.icp_prompt, req.value_proposition)

    return {"id": campaign_id, "name": req.name, "status": "discovering"}


@router.get("/{campaign_id}")
async def get_campaign(campaign_id: int):
    conn = await get_db_connection()
    cursor = await conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
    camp = await cursor.fetchone()
    if not camp:
        await conn.close()
        raise HTTPException(status_code=404, detail="Campaign not found")

    leads_cur = await conn.execute("SELECT * FROM leads WHERE campaign_id = ? ORDER BY id DESC", (campaign_id,))
    leads = [dict(r) for r in await leads_cur.fetchall()]
    await conn.close()

    result = dict(camp)
    result["leads"] = leads
    return result


@router.post("/{campaign_id}/discover")
async def trigger_campaign_discovery(campaign_id: int, background_tasks: BackgroundTasks):
    conn = await get_db_connection()
    try:
        cursor = await conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
        camp = await cursor.fetchone()
        if not camp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        camp_dict = dict(camp)
    finally:
        await conn.close()

    # ponytail: a hand-researched campaign says so in its description, and discovery would add
    # unresearched companies to it. Upgrade: a campaigns.discovery_locked column.
    if "do not run discovery" in (camp_dict["icp_prompt"] or "").lower():
        raise HTTPException(status_code=409, detail="This campaign is hand-researched. Its description says: do not run discovery.")

    background_tasks.add_task(
        run_discovery_task,
        campaign_id,
        camp_dict["icp_prompt"],
        camp_dict.get("value_proposition") or "",
    )
    return {"id": campaign_id, "status": "discovering"}


async def _run_campaign_dispatch_background(campaign_id: int, limit: int = 20):
    try:
        await dispatch_campaign_batch(campaign_id, limit=limit)
    except Exception as e:
        print(f"[Sequencer Background Error]: {e}")
    finally:
        conn = await get_db_connection()
        try:
            cur = await conn.execute("SELECT COUNT(*) as tot, (SELECT COUNT(*) FROM leads WHERE campaign_id = ? AND status = 'sent') as snt FROM leads WHERE campaign_id = ?", (campaign_id, campaign_id))
            r = await cur.fetchone()
            tot = r["tot"] if r else 0
            snt = r["snt"] if r else 0
            new_status = "completed" if (tot > 0 and snt >= tot) else "ready"
            await conn.execute("UPDATE campaigns SET status = ?, sent_count = ? WHERE id = ?", (new_status, snt, campaign_id))
            await conn.commit()
        finally:
            await conn.close()


@router.post("/{campaign_id}/launch")
async def launch_campaign(campaign_id: int, background_tasks: BackgroundTasks):
    conn = await get_db_connection()
    try:
        cur = await conn.execute("""
            SELECT 
                (SELECT COUNT(*) FROM leads WHERE campaign_id = ? AND status IN ('enriched', 'queued', 'discovered') AND verification_status != 'invalid' AND email IS NOT NULL AND email != '') as sendable,
                (SELECT COUNT(*) FROM leads WHERE campaign_id = ?) as total,
                (SELECT COUNT(*) FROM leads WHERE campaign_id = ? AND status = 'sent') as sent
        """, (campaign_id, campaign_id, campaign_id))
        row = await cur.fetchone()
        sendable = row["sendable"] if row else 0
        total = row["total"] if row else 0
        sent = row["sent"] if row else 0

        camp_cur = await conn.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,))
        camp_row = await camp_cur.fetchone()
        current_status = camp_row["status"] if camp_row else "draft"
    finally:
        await conn.close()

    if current_status == "sending":
        return {"status": "sending", "message": "Campaign is already dispatching emails in the background!"}
    if current_status == "discovering":
        return {"status": "discovering", "message": "Campaign is currently discovering leads. Please wait until discovery finishes."}

    if sendable == 0:
        if total > 0 and sent >= total:
            return {
                "dispatched": 0,
                "status": "completed",
                "message": f"All {total} leads in this campaign have already been dispatched!"
            }
        return {
            "dispatched": 0,
            "status": "no_leads",
            "message": "No leads in this campaign yet. Click 'Find Leads' first to discover prospects."
        }

    inbox = await get_next_available_inbox(campaign_id)
    if not inbox:
        conn = await get_db_connection()
        try:
            inbox_cur = await conn.execute("SELECT email, daily_quota, sent_today FROM inboxes WHERE status = 'active' LIMIT 1")
            ib_row = await inbox_cur.fetchone()
        finally:
            await conn.close()

        if ib_row:
            return {
                "status": "quota_exceeded",
                "dispatched": 0,
                "message": f"Daily sending quota reached ({ib_row['sent_today']}/{ib_row['daily_quota']} sent today for {ib_row['email']}). Increase daily quota in Inboxes & Domains or reset quota to send more."
            }
        return {
            "status": "no_inbox",
            "dispatched": 0,
            "message": "No active sending inboxes found. Please connect an inbox in Inboxes & Domains."
        }

    conn = await get_db_connection()
    try:
        await conn.execute("UPDATE campaigns SET status = 'sending' WHERE id = ?", (campaign_id,))
        await conn.commit()
    finally:
        await conn.close()

    background_tasks.add_task(_run_campaign_dispatch_background, campaign_id, 20)
    return {
        "status": "sending",
        "message": f"Started dispatching {sendable} emails in the background!",
        "queue_count": sendable
    }


class CampaignUpdate(BaseModel):
    auto_send: bool


@router.patch("/{campaign_id}")
async def update_campaign(campaign_id: int, req: CampaignUpdate):
    """The Auto-send switch. Off: the scheduler sends no first email; "Send Batch" still works."""
    conn = await get_db_connection()
    try:
        cur = await conn.execute(
            "UPDATE campaigns SET auto_send = ? WHERE id = ?", (int(req.auto_send), campaign_id))
        await conn.commit()
    finally:
        await conn.close()
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail=f"No campaign {campaign_id}")
    return {"id": campaign_id, "auto_send": req.auto_send}


@router.delete("/{campaign_id}")
async def delete_campaign(campaign_id: int):
    conn = await get_db_connection()
    await conn.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
    await conn.commit()
    await conn.close()
    return {"ok": True}

