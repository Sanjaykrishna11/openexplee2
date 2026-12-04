import asyncio
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException

from app.config import settings
from app.database import get_db_connection
from app.engine.sellbird_link import IMPORT_MARKER, run_sync

router = APIRouter(prefix="/api/sellbird", tags=["sellbird"])


def _read_sellbird(path: Path) -> dict:
    """Counts from Sellbird's database, opened read-only so the dashboard can never change it."""
    sb = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        one = lambda sql: sb.execute(sql).fetchone()[0]
        return {
            "companies": one("SELECT COUNT(*) FROM companies"),
            "prospects": one("SELECT COUNT(*) FROM prospects"),
            "added_24h": one("SELECT COUNT(*) FROM prospects WHERE datetime(created_at) >= datetime('now', '-1 day')"),
            "last_added_at": one("SELECT MAX(created_at) FROM prospects"),
            # Only named people are imported. A general inbox (info@, support@) stays in Sellbird.
            "named_people": one("SELECT COUNT(*) FROM prospects WHERE source != 'company_inbox'"),
        }
    finally:
        sb.close()


@router.get("")
async def sellbird_status():
    path = Path(settings.sellbird_db_path).expanduser()
    out = {"installed": path.exists(), "campaign_id": settings.sellbird_campaign_id or 0}
    if out["installed"]:
        try:
            out.update(await asyncio.to_thread(_read_sellbird, path))
        except sqlite3.Error as exc:
            out["error"] = f"Sellbird's database could not be read: {exc}"

    conn = await get_db_connection()
    try:
        cur = await conn.execute("""
            SELECT
              SUM(status = 'sent') AS sent,
              SUM(status = 'bounced') AS bounced,
              SUM(status NOT IN ('sent', 'bounced') AND verification_status IN ('verified', 'catch_all')) AS ready,
              SUM(status NOT IN ('sent', 'bounced') AND verification_status = 'unverified') AS unchecked,
              SUM(status NOT IN ('sent', 'bounced') AND verification_status IN ('risky', 'invalid')) AS rejected,
              COUNT(*) AS total
            FROM leads WHERE verification_reason LIKE ?
        """, (f"%{IMPORT_MARKER}%",))
        out["imported"] = {k: v or 0 for k, v in dict(await cur.fetchone()).items()}
    finally:
        await conn.close()
    return out


@router.post("/sync")
async def sellbird_sync_now():
    """Runs the same sync the scheduler runs every tick. It sends nothing."""
    done = await asyncio.to_thread(run_sync, settings.sellbird_campaign_id or None, True)
    if done is None:
        raise HTTPException(status_code=404, detail="Sellbird's database was not found on this machine.")
    return done
