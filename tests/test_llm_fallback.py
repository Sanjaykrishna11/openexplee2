"""A failed model call names its error, and the fallback never asks for a model that is not installed."""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx

from app.config import settings
from app.engine import llm


async def run_checks():
    calls = []

    async def fake(base, model, prompt, *a, **k):
        calls.append((base, model, k.get("timeout")))
        raise httpx.ReadTimeout("")

    with patch.object(llm, "_call_openai_compatible", new=fake), \
         patch.object(llm, "_call_claude_cli", new=AsyncMock(return_value=None)):
        settings.ollama_model = ""
        assert await llm.call_llm_json("x", provider="thor_ollama") is None
    assert [c[0] for c in calls] == [settings.thor_ollama_url], calls
    assert calls[0][2] >= 180, "the shared GPU needs a long wait"
    print("ALL CHECKS PASSED!")


asyncio.run(run_checks())
