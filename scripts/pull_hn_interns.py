"""Adds intern hiring inboxes from the Hacker News "Who is hiring?" threads as draft leads.

A poster who writes an email address in a hiring post published it on purpose, so this is
the one lead source that does not guess. The script reads the two newest threads, keeps the
top-level posts that mention interns and contain an email address, and skips every address
that is already a lead or on the suppression list.

Run: venv/bin/python scripts/pull_hn_interns.py           (dry run, prints what it would add)
     venv/bin/python scripts/pull_hn_interns.py --apply   (adds the leads to campaign 11)

Campaign 11 has "(drafts)" in its name, so the scheduler never sends to it. The app checks
each mailbox and writes the email, and a person starts the send from the dashboard.
"""
import html
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://hn.algolia.com/api/v1"
CAMPAIGN_ID = 11
FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "proton.me", "protonmail.com"}
DB = os.environ.get("DATABASE_PATH") or str(Path(__file__).resolve().parent.parent / "data" / "openexplee.db")


def get(path, **params):
    url = f"{API}/{path}?" + urllib.parse.urlencode(params)
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "openexplee-hn-pull"}), timeout=30))


def parse_post(comment_html):
    """Returns (company, emails) for a post that mentions interns and has an email, else None."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", (comment_html or "").replace("<p>", "\n")))
    if not re.search(r"\bintern(s|ship|ships)?\b", text, re.I):
        return None
    emails = sorted({e.lower().rstrip(".") for e in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text)})
    emails = [e for e in emails if e.split("@")[1] not in FREE_MAIL]
    if not emails:
        return None
    company = re.split(r"\s*[|\n]\s*", text.strip(), maxsplit=1)[0].strip()[:60]
    return company, emails


def new_leads(conn):
    known = {r[0].lower() for r in conn.execute("SELECT email FROM leads WHERE email IS NOT NULL")}
    blocked = {r[0].lower() for r in conn.execute("SELECT value FROM suppression_list")}
    threads = get("search_by_date", query="Ask HN: Who is hiring?", tags="story,author_whoishiring", hitsPerPage=6)["hits"]
    threads = [t for t in threads if "who is hiring" in t["title"].lower() and "freelancer" not in t["title"].lower()][:2]
    found = {}
    for thread in threads:
        page = 0
        while True:
            res = get("search", query="intern", tags=f"comment,story_{thread['objectID']}", hitsPerPage=100, page=page)
            for hit in res["hits"]:
                parsed = parse_post(hit.get("comment_text")) if hit.get("parent_id") == int(thread["objectID"]) else None
                if not parsed:
                    continue
                company, emails = parsed
                for email in emails:
                    if email in known or email in blocked or email.split("@")[1] in blocked or email in found:
                        continue
                    found[email] = {"company": company, "item": hit["objectID"], "title": thread["title"]}
            page += 1
            if page >= res["nbPages"]:
                break
    return found


def main(apply):
    conn = sqlite3.connect(DB)
    found = new_leads(conn)
    for email, lead in found.items():
        print(f"{'ADD ' if apply else 'would add '}{email}  ({lead['company']})  https://news.ycombinator.com/item?id={lead['item']}")
        if apply:
            month = re.search(r"\((.+)\)", lead["title"])
            conn.execute(
                "INSERT INTO leads (campaign_id, company_name, company_domain, website_url, contact_name, job_title, email, "
                "verification_status, verification_reason, status) VALUES (?, ?, ?, ?, ?, 'Recruiting inbox', ?, 'unverified', ?, 'enriched')",
                (CAMPAIGN_ID, lead["company"], email.split("@")[1], f"https://news.ycombinator.com/item?id={lead['item']}",
                 f"{lead['company']} hiring team", email,
                 f"Hiring inbox published in the {month.group(1) if month else 'HN'} HN hiring post (item {lead['item']}) "
                 "for an intern role. Mailbox not SMTP-checked."))
    if apply and found:
        conn.execute("UPDATE campaigns SET total_leads = (SELECT COUNT(*) FROM leads WHERE campaign_id = ?) WHERE id = ?",
                     (CAMPAIGN_ID, CAMPAIGN_ID))
        conn.commit()
    print(f"{len(found)} new intern inbox(es) {'added' if apply else 'found (dry run, nothing written)'}")


if __name__ == "__main__":
    main("--apply" in sys.argv)
