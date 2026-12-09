"""A security gateway (Mimecast and similar) says yes to any mailbox, so a yes from it proves nothing."""
import asyncio
from unittest.mock import AsyncMock, patch

from app.engine import verifier


async def run_checks():
    for mx in ("us-smtp-inbound-1.mimecast.com", "mx1.pphosted.com", "x.mail.protection.outlook.com.ppe-hosted.com",
               "cluster1.us.messagelabs.com", "d1.iphmx.com", "mx.barracudanetworks.com"):
        assert verifier.is_gateway(mx), mx
    for mx in ("aspmx.l.google.com", "mx.mail.protection.outlook.com", "mx1.privateemail.com"):
        assert not verifier.is_gateway(mx), mx

    ok = {"status": "verified", "score": 99, "details": "Mailbox confirmed"}
    assert verifier.apply_gateway_rule(dict(ok), "us-smtp-inbound-1.mimecast.com")["status"] == "risky"
    assert verifier.apply_gateway_rule(dict(ok), "aspmx.l.google.com")["status"] == "verified"
    bad = {"status": "invalid", "score": 0, "details": "rejected"}
    assert verifier.apply_gateway_rule(dict(bad), "us-smtp-inbound-1.mimecast.com")["status"] == "invalid"
    # The reason must not hold "not checked": the scheduler would retry it forever.
    assert "not checked" not in verifier.apply_gateway_rule(dict(ok), "x.mimecast.com")["details"]

    # End to end: the relay says 250 for a mailbox behind Mimecast. It still must not be sendable.
    with patch.object(verifier, "get_mx_records", new=AsyncMock(return_value=["us-smtp-inbound-1.mimecast.com"])), \
         patch.object(verifier.aiosmtplib, "SMTP", side_effect=OSError("port 25 blocked")), \
         patch.object(verifier, "_check_from_relay", new=AsyncMock(return_value=dict(ok))):
        got = await verifier.verify_email_smtp("josh.coyne@kleinerperkins.com")
    assert got["status"] == "risky", got
    print("ALL CHECKS PASSED!")


asyncio.run(run_checks())
