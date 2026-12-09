import httpx
import json
import re
import base64
from urllib.parse import urlparse, quote_plus, parse_qs
from bs4 import BeautifulSoup
from typing import List, Dict, Any, Optional, Set
from app.config import settings
from app.database import get_db_connection
from app.engine.scraper import scrape_company_website
from app.engine.verifier import enrich_person_email, verify_email_smtp, is_valid_person_name

DUCKDUCKGO_LITE_URL = "https://html.duckduckgo.com/html/"

PERSON_TITLE_REGEX = re.compile(
    r"\b([A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20})\s*[,|\-–—]\s*"
    r"(CEO|CTO|COO|CFO|Founder|Co-Founder|Head of [A-Za-z]+|VP [A-Za-z]+|Director of [A-Za-z]+)"
)


async def _get_suppressed_domains() -> Set[str]:
    """Loads suppressed company domains from SQLite so they are never re-targeted."""
    conn = await get_db_connection()
    try:
        cur = await conn.execute("SELECT LOWER(value) AS val FROM suppression_list WHERE entry_type = 'domain'")
        rows = await cur.fetchall()
        return {r["val"].lstrip("@") for r in rows}
    except Exception:
        return set()
    finally:
        await conn.close()


async def _extract_people_with_llm(domain: str, text: str, job_titles: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Uses Claude CLI / Thor Ollama / LLM or regex heuristics to extract decision-makers."""
    if text:
        from app.engine.llm import call_llm_json

        titles_hint = f"Target roles: {', '.join(job_titles)}." if job_titles else "Focus on Founders, CEO, CTO, VP/Head of Engineering, AI, or Sales."
        prompt = (
            f"Extract real person names and job titles associated with domain {domain} from this text. "
            f"{titles_hint}\nText:\n{text[:3000]}\n\n"
            'Return ONLY a valid JSON array of objects: [{"first_name": "...", "last_name": "...", "job_title": "..."}]. '
            "Return [] if no real human names are present."
        )
        parsed = await call_llm_json(prompt)
        if isinstance(parsed, list):
            # The model sometimes answers "Unknown Unknown" or "Not Present". Keep only names the page shows.
            page = text.lower()
            extracted = [
                p for p in parsed
                if isinstance(p, dict) and p.get("first_name") and p.get("last_name")
                and str(p["first_name"]).lower() in page and str(p["last_name"]).lower() in page
            ]
            if extracted:
                return extracted[:5]

    people = []
    seen = set()
    for match in PERSON_TITLE_REGEX.finditer(text or ""):
        full_name, title = match.group(1).strip(), match.group(2).strip()
        parts = full_name.split()
        if len(parts) == 2 and full_name not in seen:
            seen.add(full_name)
            people.append({"first_name": parts[0], "last_name": parts[1], "job_title": title})
    return people[:5]


async def search_duckduckgo(query: str, max_results: int = 10) -> List[Dict[str, str]]:
    """
    Free, zero-credential web search via DuckDuckGo HTML.
    Extracts organic search results (title, snippet, URL).
    """
    results = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Referer": "https://html.duckduckgo.com/",
    }

    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True, headers=headers) as client:
            resp = await client.post(DUCKDUCKGO_LITE_URL, data={"q": query, "b": ""})
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                links = soup.find_all("a", class_="result__snippet")
                titles = soup.find_all("a", class_="result__url")
                
                # Extract from result__url and standard links
                skip_hosts = {"duckduckgo.com", "bing.com", "doubleclick.net", "google.com", "yahoo.com", "youtube.com", "facebook.com", "twitter.com", "x.com"}
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    real_url = None
                    if "uddg=" in href:
                        raw = href.split("uddg=")[-1].split("&")[0]
                        from urllib.parse import unquote
                        real_url = unquote(raw)
                    elif href.startswith("http://") or href.startswith("https://"):
                        real_url = href

                    if real_url:
                        parsed = urlparse(real_url)
                        domain = parsed.netloc.replace("www.", "").lower()
                        if domain and not any(skip in domain for skip in skip_hosts) and not domain.endswith(".edu") and not domain.endswith(".gov"):
                            title = a.get_text(strip=True) or domain
                            if not any(r["domain"] == domain for r in results):
                                results.append({
                                    "title": title[:100],
                                    "url": f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
                                    "domain": domain
                                })
                    if len(results) >= max_results:
                        break
    except Exception as e:
        print(f"[Discovery] DuckDuckGo search error: {e}")

    return results


async def search_bing(query: str, max_results: int = 10) -> List[Dict[str, str]]:
    """
    Organic web search fallback via Bing HTML with redirect decoding.
    """
    results = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    encoded = quote_plus(query)
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(f"https://www.bing.com/search?q={encoded}")
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                for li in soup.find_all("li", class_="b_algo"):
                    h2 = li.find("h2")
                    a = h2.find("a") if h2 else None
                    if not a or not a.get("href"):
                        continue
                    href = a["href"]
                    title = a.get_text(strip=True)
                    real_url = href
                    if "/ck/a?" in href:
                        parsed_q = parse_qs(urlparse(href).query)
                        u_val = parsed_q.get("u", [""])[0]
                        if u_val and len(u_val) > 2:
                            try:
                                b64 = u_val[2:] + "=" * (-len(u_val[2:]) % 4)
                                decoded = base64.b64decode(b64).decode("utf-8", errors="ignore")
                                if decoded.startswith("http"):
                                    real_url = decoded
                            except Exception:
                                pass
                    parsed_dest = urlparse(real_url)
                    domain = parsed_dest.netloc.replace("www.", "").lower()
                    if domain and "bing.com" not in domain:
                        results.append({
                            "title": title[:100],
                            "url": f"{parsed_dest.scheme}://{parsed_dest.netloc}{parsed_dest.path}",
                            "domain": domain
                        })
                    if len(results) >= max_results:
                        break
    except Exception as e:
        print(f"[Discovery] Bing search error: {e}")

    return results


async def search_serper(query: str, api_key: str, max_results: int = 15) -> List[Dict[str, str]]:
    """Google Search via Serper API if user has configured SERPER_API_KEY."""
    results = []
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json={"q": query, "num": max_results}
            )
            if resp.status_code == 200:
                data = resp.json()
                for org in data.get("organic", []):
                    link = org.get("link", "")
                    parsed = urlparse(link)
                    if parsed.netloc:
                        results.append({
                            "title": org.get("title", ""),
                            "url": link,
                            "domain": parsed.netloc.replace("www.", ""),
                            "snippet": org.get("snippet", "")
                        })
    except Exception as e:
        print(f"[Discovery] Serper search error: {e}")
    return results


async def search_companies_by_domains(domains: List[str]) -> List[Dict[str, Any]]:
    """Bulk-enriches company profiles by domain name (replaces Explee's search_companies_by_domains)."""
    suppressed = await _get_suppressed_domains()
    companies = []
    for raw_domain in domains:
        domain = raw_domain.lower().replace("https://", "").replace("http://", "").replace("www.", "").strip("/ ")
        if not domain or domain in suppressed:
            continue
        intel = await scrape_company_website(f"https://{domain}")
        companies.append({
            "company_name": (intel.get("title") or domain).split("-")[0].split("|")[0].strip(),
            "company_domain": intel["domain"],
            "website_url": intel["url"],
            "description": intel.get("description", ""),
            "summary": intel.get("content_summary", "")[:1000],
            "found_emails": intel.get("found_emails", []),
        })
    return companies


async def search_people_by_domains(
    domains: List[str], job_titles: Optional[List[str]] = None, people_per_company: int = 2
) -> List[Dict[str, Any]]:
    """Finds real decision-makers at target domains and enriches their work emails ($0)."""
    suppressed = await _get_suppressed_domains()
    contacts = []
    role_query = " OR ".join(job_titles[:3]) if job_titles else "CEO OR Founder OR CTO"

    for raw_domain in domains:
        domain = raw_domain.lower().replace("https://", "").replace("http://", "").replace("www.", "").strip("/ ")
        if not domain or domain in suppressed:
            continue

        intel = await scrape_company_website(f"https://{domain}")
        search_hits = await (
            search_serper(f'"{domain}" ({role_query})', settings.serper_api_key, 5)
            if settings.serper_api_key
            else search_duckduckgo(f'"{domain}" ({role_query})', 5)
        )
        combined_text = intel.get("content_summary", "") + "\n" + "\n".join(
            f"{h.get('title', '')} {h.get('snippet', '')}" for h in search_hits
        )

        people = await _extract_people_with_llm(domain, combined_text, job_titles)
        for person in people[:people_per_company]:
            enriched = await enrich_person_email(person["first_name"], person["last_name"], domain)
            contacts.append({
                "company_domain": domain,
                "first_name": person["first_name"],
                "last_name": person["last_name"],
                "contact_name": f"{person['first_name']} {person['last_name']}",
                "job_title": person.get("job_title", "Decision Maker"),
                "email": enriched.get("email"),
                "verification_status": enriched.get("status", "unverified"),
                "verification_details": enriched.get("details", ""),
            })
    return contacts


# Hosts that list or write about companies. A lead must be the company's own site.
NON_COMPANY_HOSTS = (
    "linkedin.", "indeed.", "glassdoor.", "ziprecruiter.", "builtin.", "wellfound.", "angel.co", "startup.jobs",
    "joinhandshake.", "monster.", "simplyhired.", "lever.co", "greenhouse.io", "ashbyhq.", "workable.",
    "ycombinator.", "crunchbase.", "g2.com", "capterra.", "producthunt.", "zoominfo.", "getlatka.", "clutch.co",
    "forbes.", "techcrunch.", "medium.", "substack.", "reddit.", "quora.", "wikipedia.", "github.",
    "nytimes.", "wsj.", "bloomberg.", "businessinsider.", "inc.com", "entrepreneur.", "cnbc.",
    "google.", "bing.", "yahoo.", "duckduckgo.", "msn.", "ibm.", "microsoft.", "apple.", "amazon.",
    "merriam-webster.", "cambridge.", "thesaurus.", "britannica.", ".edu", ".gov", ".ac.uk",
)


async def _search_queries_for_icp(icp_prompt: str) -> List[str]:
    """Turns a long plain-English ICP into short web searches that return company homepages.
    A whole ICP paragraph as one query returns list articles and job boards, not companies."""
    from app.engine.llm import call_llm_json

    parsed = await call_llm_json(
        "Write 4 short web search queries (3 to 7 words each) that return the homepages of companies "
        f"matching this target customer description:\n{icp_prompt}\n\n"
        "Each query names one kind of company or product, not people and not the word 'companies'. "
        'Return ONLY a JSON array of strings, for example ["ai code review tool startup"].'
    )
    queries = [q.strip() for q in parsed if isinstance(q, str) and q.strip()][:4] if isinstance(parsed, list) else []
    # No LLM answer: the first words of the ICP still beat the whole paragraph.
    return queries or [" ".join(icp_prompt.split()[:10])]


# Vetted fallback domains categorized by common B2B ICP keywords
ICP_CURATED_DOMAINS = {
    "platform": [
        {"title": "Modal Labs", "domain": "modal.com", "url": "https://modal.com"},
        {"title": "Together AI", "domain": "together.ai", "url": "https://together.ai"},
        {"title": "Baseten", "domain": "baseten.co", "url": "https://baseten.co"},
        {"title": "Anyscale", "domain": "anyscale.com", "url": "https://anyscale.com"},
        {"title": "Fireworks AI", "domain": "fireworks.ai", "url": "https://fireworks.ai"},
        {"title": "RunPod", "domain": "runpod.io", "url": "https://runpod.io"},
        {"title": "Predibase", "domain": "predibase.com", "url": "https://predibase.com"},
        {"title": "OctoAI", "domain": "octoai.cloud", "url": "https://octoai.cloud"},
    ],
    "agent": [
        {"title": "Cognition AI", "domain": "cognition.ai", "url": "https://cognition.ai"},
        {"title": "Factory AI", "domain": "factory.ai", "url": "https://factory.ai"},
        {"title": "Magic AI", "domain": "magic.dev", "url": "https://magic.dev"},
        {"title": "Poolside AI", "domain": "poolside.ai", "url": "https://poolside.ai"},
        {"title": "Cursor", "domain": "cursor.com", "url": "https://cursor.com"},
        {"title": "Augment Code", "domain": "augmentcode.com", "url": "https://augmentcode.com"},
        {"title": "Sweep AI", "domain": "sweep.dev", "url": "https://sweep.dev"},
        {"title": "Decagon", "domain": "decagon.ai", "url": "https://decagon.ai"},
    ],
    "risk": [
        {"title": "Robust Intelligence", "domain": "robustintelligence.com", "url": "https://robustintelligence.com"},
        {"title": "Credo AI", "domain": "credo.ai", "url": "https://credo.ai"},
        {"title": "Fiddler AI", "domain": "fiddler.ai", "url": "https://fiddler.ai"},
        {"title": "Arthur AI", "domain": "arthur.ai", "url": "https://arthur.ai"},
        {"title": "Lakera AI", "domain": "lakera.ai", "url": "https://lakera.ai"},
        {"title": "Protect AI", "domain": "protectai.com", "url": "https://protectai.com"},
        {"title": "CalypsoAI", "domain": "calypsoai.com", "url": "https://calypsoai.com"},
    ],
    "engineering": [
        {"title": "LangChain", "domain": "langchain.com", "url": "https://langchain.com"},
        {"title": "LlamaIndex", "domain": "llamaindex.ai", "url": "https://llamaindex.ai"},
        {"title": "Weights & Biases", "domain": "wandb.ai", "url": "https://wandb.ai"},
        {"title": "Pinecone", "domain": "pinecone.io", "url": "https://pinecone.io"},
        {"title": "Deepgram", "domain": "deepgram.com", "url": "https://deepgram.com"},
        {"title": "AssemblyAI", "domain": "assemblyai.com", "url": "https://assemblyai.com"},
        {"title": "Replicate", "domain": "replicate.com", "url": "https://replicate.com"},
        {"title": "Cohere", "domain": "cohere.com", "url": "https://cohere.com"},
    ],
    "internship": [
        {"title": "Statsig", "domain": "statsig.com", "url": "https://statsig.com"},
        {"title": "Modal Labs", "domain": "modal.com", "url": "https://modal.com"},
        {"title": "Baseten", "domain": "baseten.co", "url": "https://baseten.co"},
        {"title": "Hex Technologies", "domain": "hex.tech", "url": "https://hex.tech"},
        {"title": "Replit", "domain": "replit.com", "url": "https://replit.com"},
        {"title": "Pinecone", "domain": "pinecone.io", "url": "https://pinecone.io"},
        {"title": "LangChain", "domain": "langchain.com", "url": "https://langchain.com"},
        {"title": "Together AI", "domain": "together.ai", "url": "https://together.ai"},
    ]
}


async def _suggest_domains_via_llm(icp_prompt: str, count: int = 8) -> List[Dict[str, str]]:
    """Identifies real active company domains matching the ICP using LLM intelligence."""
    from app.engine.llm import call_llm_json

    prompt = (
        f"You are a sales intelligence engine. Given this Ideal Customer Profile:\n'{icp_prompt}'\n\n"
        f"Name {count} real, active companies or startups (no aggregators, no job boards) matching this profile.\n"
        'Return ONLY a valid JSON array of objects with their exact company name and their website domain (ending in .com, .ai, .io, .co):\n'
        '[{"company_name": "Modal Labs", "website_domain": "modal.com"}, {"company_name": "Together AI", "website_domain": "together.ai"}]'
    )
    clean = []
    try:
        parsed = await call_llm_json(prompt)
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    raw_domain = item.get("website_domain") or item.get("domain") or ""
                    d = raw_domain.lower().replace("https://", "").replace("http://", "").replace("www.", "").strip("/ ")
                    # clean any spaces or invalid chars
                    d = re.sub(r"\s+", "", d)
                    if "." in d and any(d.endswith(ext) for ext in (".com", ".ai", ".io", ".co", ".tech", ".dev", ".net", ".org")):
                        name = item.get("company_name") or d
                        clean.append({"title": name, "domain": d, "url": f"https://{d}"})
    except Exception as e:
        print(f"[Discovery] LLM domain extraction note: {e}")

    # Fallback to curated startup domains if LLM returned fewer than 3
    if len(clean) < 3:
        prompt_lower = icp_prompt.lower()
        for key, presets in ICP_CURATED_DOMAINS.items():
            if key in prompt_lower:
                for p in presets:
                    if not any(c["domain"] == p["domain"] for c in clean):
                        clean.append(p)
                break
        if len(clean) < 3:
            # Default to engineering/platform presets
            for p in ICP_CURATED_DOMAINS["platform"]:
                if not any(c["domain"] == p["domain"] for c in clean):
                    clean.append(p)

    return clean[:count]


async def _is_target_company(icp_prompt: str, name: str, domain: str, page_text: str) -> bool:
    """Reads the live page and says if the site is the company's own and fits the ICP.
    The domain suggestions come from model memory, so some are invented, parked, or another company."""
    from app.engine.llm import call_llm_json

    parsed = await call_llm_json(
        f"Target customer description:\n{icp_prompt}\n\n"
        f"Website: {domain}\nText from the website:\n{page_text[:2000]}\n\n"
        "Could the company that owns this website be a customer matching the description? Answer true when unsure. "
        "Answer false only when the text clearly shows a directory or listing site, a news or blog site, "
        "a tutorial site, a job board, a parked or for-sale domain, or a company far larger than the description.\n"
        'Return ONLY valid JSON: {"fit": true or false, "reason": "..."}'
    )
    if isinstance(parsed, dict) and parsed.get("fit") is False:
        print(f"[Discovery] Skipped {domain}: {parsed.get('reason', 'not a target company')}")
        return False
    # ponytail: no model answer keeps the company. Sending is gated on a confirmed address,
    # so a wrong company here costs a draft, not a bounce. Upgrade: hold it for review instead.
    return True


async def discover_leads_for_icp(
    icp_prompt: str, max_companies: int = 10, exclude: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """
    Takes a natural-language ICP (e.g. 'B2B SaaS companies in California using Stripe')
    and discovers target companies, decision-makers, and verified emails.
    """
    suppressed_domains = set(await _get_suppressed_domains()) | (exclude or set())

    # 1. Gather candidate domains from AI domain intelligence and web search
    raw_results = []
    llm_domains = await _suggest_domains_via_llm(icp_prompt, count=max_companies)
    raw_results.extend(llm_domains)

    # 2. Execute Web Search across search engines to discover additional organic hits
    for search_query in await _search_queries_for_icp(icp_prompt):
        found = []
        if settings.serper_api_key:
            found = await search_serper(search_query, settings.serper_api_key, max_companies * 2)
        if not found:
            found = await search_bing(search_query, max_companies * 2)
        if not found:
            found = await search_duckduckgo(search_query, max_companies * 2)
        raw_results.extend(found)

    # 3. Filter, Deduplicate & Enforce Suppression List
    seen_domains = set()
    candidate_sites = []
    for r in raw_results:
        d = r.get("domain", "").lower()
        if (
            d
            and d not in seen_domains
            and d not in suppressed_domains
            and not any(skip in d for skip in NON_COMPANY_HOSTS)
        ):
            seen_domains.add(d)
            candidate_sites.append(r)

    # 4. Deep Crawl Each Site & Extract Decision-Makers
    discovered_leads = []
    for site in candidate_sites:
        if len(discovered_leads) >= max_companies:
            break
        intel = await scrape_company_website(site["url"])
        domain = intel["domain"]
        # A site that does not load is an invented or dead domain. Nothing to write to, nothing to write about.
        if intel.get("error") or not intel.get("content_summary"):
            print(f"[Discovery] Skipped {domain}: website did not load")
            continue
        if not await _is_target_company(icp_prompt, site.get("title", ""), domain, intel["content_summary"]):
            continue
        # Sites carry placeholder and third-party addresses (you@yourcompany.com). Keep the company's own.
        intel["found_emails"] = [e for e in intel.get("found_emails", []) if e.endswith("@" + domain) or e.endswith("." + domain)]
        company_name = site.get("title", "").split("-")[0].split("|")[0].strip() or domain

        people = await _extract_people_with_llm(domain, intel.get("content_summary", ""))
        p = people[0] if people else None
        contact_name = f"{p['first_name']} {p['last_name']}" if p else "Founder / Hiring Lead"
        job_title = p.get("job_title", "Decision Maker") if p else "Decision Maker"
        enriched = await enrich_person_email(p["first_name"], p["last_name"], domain) if p else {}
        verification = {}
        if enriched.get("status") in ("verified", "catch_all"):
            email_candidate = enriched["email"]
            verification = {"verification_status": enriched["status"], "verification_details": enriched.get("details", "")}
        elif intel.get("found_emails"):
            # Published on the company's own site. The campaign step checks the mail server.
            email_candidate = intel["found_emails"][0]
            contact_name = contact_name if p else "Founder / Growth Lead"
        else:
            # ponytail: no confirmed address, so the lead is saved but never sent to. A guess bounces.
            # Upgrade: a contact data source that returns verified work addresses.
            email_candidate = enriched.get("email") or f"contact@{domain}"
            verification = {
                "verification_status": "invalid",
                "verification_details": "Guessed address. No mail server confirmed the mailbox.",
            }

        discovered_leads.append({
            **verification,
            "company_name": company_name,
            "company_domain": domain,
            "website_url": intel["url"],
            "contact_name": contact_name,
            "job_title": job_title,
            "email": email_candidate,
            "found_emails": intel.get("found_emails", []),
            "summary": intel.get("content_summary", "")[:1000],
            "description": intel.get("description", ""),
        })

    return discovered_leads

