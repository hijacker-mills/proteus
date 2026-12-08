"""
A model call that dies must not show the student a raw exception.

On 2026-12-08 a student mid-quiz saw "Correct. Question 44" followed by
"litellm.MidStreamFallbackError: litellm.APIConnectionError: AnthropicException
- Connection closed." The detail belongs in the log, not the chat.
"""
from __future__ import annotations

import asyncio
import logging

from conftest import write_agent


def test_connection_drop_reads_plainly_and_is_logged(monkeypatch, tmp_agents, caplog):
    from app import agent, llm, profiles

    write_agent(tmp_agents, "tutor", "name: tutor")

    async def dispatch(name, user_id, args):
        return {"ok": True}

    async def astream(**_):
        yield {"type": "text", "text": "Correct. Question 44"}
        raise RuntimeError("litellm.APIConnectionError: AnthropicException - Connection closed.")

    monkeypatch.setattr(profiles, "resolve", lambda name, host_tools=False: ("sys", [], dispatch))
    monkeypatch.setattr(llm, "astream", astream)

    async def collect():
        return [ev async for ev in agent.run("u1", [{"role": "user", "content": "b"}], profile="tutor")]

    with caplog.at_level(logging.ERROR, logger="proteus.agent"):
        events = asyncio.run(collect())

    errors = [ev for ev in events if ev["type"] == "error"]
    assert errors == [{"type": "error", "message": agent.FAILED_REPLY}]
    assert "litellm" not in errors[0]["message"]
    assert "Connection closed" in caplog.text
