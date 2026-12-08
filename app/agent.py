"""
The agent core: a provider-neutral tool-use loop.

`run()` is an async generator of structured events:
    {"type": "text",  "text": "..."}      incremental assistant text
    {"type": "tool",  "event": {...}}      a completed tool call (for live UI / audit)
    {"type": "usage", "usage": {...}}      token counts, ACCUMULATED across the
                                            whole run — a turn with tools makes
                                            several model calls, and the cost of
                                            the turn is their sum, not the last
    {"type": "done"}                        run finished cleanly
    {"type": "error", "message": "..."}    fatal error

It talks only to `llm.astream()` in OpenAI-shaped messages, so it is agnostic to
which model/provider is configured. Fully stateless: the caller supplies the
full history every request, so any replica can serve any turn — that is what
makes horizontal scaling trivial.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

from . import config, events, llm, profiles

logger = logging.getLogger("proteus.agent")

# What a student sees when the model call dies (dropped connection, provider
# outage). The raw exception is a wall of litellm class names that means
# nothing to them, so it goes to the log and they get a plain retry hint.
FAILED_REPLY = "I lost my connection partway through that reply. Please send it again."

# Added as the last message once a run is out of tool rounds or tool time, for
# the one call that must answer with what it has.
_ANSWER_NOW = (
    "You have used all the tool calls this reply allows. Do not call any more "
    "tools. Answer the user now from what you already have, and say in one short "
    "line what you could not check."
)
# Only reached when even that call produced no text.
_GAVE_UP = ("_(That took more lookups than I can do in one reply. Ask again "
            "with a narrower question and I'll finish the job.)_")


def _round_break(tail: str, text: str) -> str:
    """What goes between the reply so far and a new model call's first words.

    Each tool round is its own model call, and its text arrives right after the
    last one's, so a line written before a tool call ran into the answer after
    it ("I'll use that one.You have 5 cards due", 2026-10-21). `tail` is the
    last character already sent. Whitespace on either side means the model
    already left a gap."""
    if not tail or tail.isspace() or text[:1].isspace():
        return ""
    return "\n\n"


def _prepare(messages: list[dict[str, Any]], extra_system: str, system_prompt: str) -> list[dict[str, Any]]:
    """Build the OpenAI-format message list: our system prompt first, then turns.
    Any system messages already in the history are folded into the system prompt.

    System messages sent AFTER the last turn are this turn's context (the
    evidence for this question, an attachment, the time). They go after the
    clock, in the volatile tail, so the stable part stays a cacheable prefix
    and llm._apply_cache_breakpoint can move the whole tail next to the
    question for providers that cache on a breakpoint."""
    last_turn = max((i for i, m in enumerate(messages) if m.get("role") in ("user", "assistant", "tool")), default=-1)
    folded: list[str] = []
    turn_context: list[str] = []
    convo: list[dict[str, Any]] = []
    for i, m in enumerate(messages):
        role = m.get("role")
        content = m.get("content", "")
        if role == "system":
            if isinstance(content, str) and content.strip():
                (turn_context if i > last_turn else folded).append(content.strip())
        elif role in ("user", "assistant", "tool"):
            convo.append(m)

    # ORDER MATTERS FOR PROMPT CACHING. Providers cache on a byte-identical
    # PREFIX, so everything stable has to come first and everything volatile
    # last. The clock used to sit directly after the persona, which changed the
    # prompt every minute and made all of it — persona, client system messages
    # and (for prefix-matching providers) the tool schemas — uncacheable on
    # every single turn, including each tool round-trip within a turn.
    system = system_prompt
    for part in folded:
        if part:
            system += "\n\n" + part
    if extra_system:
        system += "\n\n" + extra_system
    # Volatile tail: keep it last, and keep it small. llm.CLOCK_PREFIX is how
    # providers needing an explicit cache breakpoint find the stable/volatile
    # boundary again, so the two must stay in sync.
    system += llm.CLOCK_PREFIX + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") + "."
    for part in turn_context:
        system += "\n\n" + part
    return [{"role": "system", "content": system}, *convo]


async def run(
    user_id: str,
    messages: list[dict[str, Any]],
    extra_system: str = "",
    profile: str | None = None,
    host_tools: bool = False,
    reasoning_effort_override: str | None = None,
    tools_off: bool = False,
) -> AsyncGenerator[dict[str, Any], None]:
    """`host_tools` grants the caller shell/run_code/email/schedule. It defaults
    to False and must be an explicit decision by the entry point (see
    toolsets.HOST_TOOLS) — the profile alone never unlocks host access.
    `reasoning_effort_override` lets a caller that already knows a turn is
    trivial (a greeting, a thank-you) ask for less thinking than the agent's
    configured effort. It never raises the effort above the agent's own.
    `tools_off` sends this turn with no tools at all, for a caller that already
    put what the answer needs in the prompt."""
    system_prompt, tools, dispatch = profiles.resolve(profile, host_tools=host_tools)
    # Claude takes about 0.35 s longer to its first word when a request carries
    # any tools, even one, even with tool_choice none, so "none" alone does not
    # buy that back. A history that already holds tool calls keeps them: the
    # Messages API rejects tool blocks with no tools defined.
    if tools_off and not any(m.get("role") == "tool" or m.get("tool_calls") for m in messages):
        tools = None
    # Which model runs this profile. An agent file may name its own, and its own
    # fallbacks; both default to the gateway's MODEL / MAX_TOKENS.
    choice = profiles.model_for(profile)
    # A validated per-request override wins over the agent default. Effort and
    # max_tokens are mutually exclusive on OpenRouter, so an overridden effort
    # also drops the agent's reasoning_max_tokens (profiles.model_for already
    # does the same when the AGENT sets an effort).
    effort = reasoning_effort_override or choice.reasoning_effort
    reasoning_max_tokens = None if effort else choice.reasoning_max_tokens
    tool_rounds, tool_seconds = profiles.tool_budget_for(profile)
    started = time.monotonic()
    convo = _prepare(messages, extra_system, system_prompt)
    if not any(m["role"] == "user" for m in convo):
        yield {"type": "error", "message": "no user message provided"}
        return

    totals: dict[str, int] = {}
    # Last model that actually produced output for this run (tracks fallbacks).
    active_model = choice.model
    # Last character sent, across rounds, for _round_break.
    tail = ""

    def add_usage(u: dict[str, int] | None) -> None:
        for key, value in (u or {}).items():
            totals[key] = totals.get(key, 0) + int(value or 0)

    try:
        # One model call more than there are tool rounds. When the rounds or the
        # seconds run out, that call goes out with tools disallowed, so the
        # student gets an answer built from everything already looked up. Before
        # this, the run stopped after its last tool round and threw all of that
        # away (a student waited 153 s on 2026-10-06 for an apology).
        for turn in range(tool_rounds + 1):
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            finish_reason: str | None = None
            opened = False
            must_answer = turn == tool_rounds or (
                tool_seconds > 0 and turn > 0 and time.monotonic() - started > tool_seconds)
            if must_answer:
                convo.append({"role": "system", "content": _ANSWER_NOW})

            async for ev in llm.astream_chain(
                models=choice.chain,
                messages=convo,
                tools=tools,
                max_tokens=choice.max_tokens,
                temperature=config.TEMPERATURE,
                reasoning_effort=effort,
                reasoning_max_tokens=reasoning_max_tokens,
                tool_choice="none" if must_answer else "auto",
            ):
                if ev["type"] == "text":
                    text = ev["text"]
                    if not text:
                        continue
                    text_parts.append(text)
                    if not opened:
                        text = _round_break(tail, text) + text
                        opened = True
                    tail = text[-1]
                    yield {"type": "text", "text": text}
                elif ev["type"] == "final":
                    tool_calls = ev["tool_calls"]
                    finish_reason = ev.get("finish_reason")
                    add_usage(ev.get("usage"))
                    if ev.get("model"):
                        active_model = ev["model"]

            if must_answer:
                # A provider that ignored tool_choice still gets no more tools.
                tool_calls = []
                if not text_parts and finish_reason != "length":
                    yield {"type": "text", "text": _round_break(tail, _GAVE_UP) + _GAVE_UP}

            if not tool_calls:
                # A reasoning model can burn its whole token budget thinking and
                # stop (finish_reason=length) before emitting a word. Left
                # unflagged that reads downstream as a normal empty reply; make
                # it an explicit error so the client shows something.
                if finish_reason == "length" and not text_parts:
                    yield {"type": "error",
                           "message": "reply truncated: the model used its whole "
                                      "token budget reasoning before answering"}
                if totals:
                    yield {"type": "usage", "usage": totals}
                yield {"type": "done", "finish_reason": finish_reason,
                       "model": active_model, "tool_budget_spent": must_answer}
                return

            # Record the assistant's tool-call turn (OpenAI message shape).
            convo.append({
                "role": "assistant",
                "content": "".join(text_parts),
                "tool_calls": [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])},
                    }
                    for c in tool_calls
                ],
            })

            # Tool calls run CONCURRENTLY. Providers are asked for parallel tool
            # calls, so a turn routinely carries several; running them in
            # sequence made a turn cost the SUM of its tools instead of the
            # slowest one. Bounded so a pathological turn can't fan out freely.
            sem = asyncio.Semaphore(max(1, config.MAX_PARALLEL_TOOLS))

            async def _invoke(idx: int, call: dict[str, Any]):
                t0 = time.time()
                async with sem:
                    try:
                        out = await dispatch(call["name"], user_id, call["arguments"])
                        status = "error" if isinstance(out, dict) and "error" in out else "ok"
                    except Exception as exc:  # a tool must never crash the run
                        out = {"error": str(exc)}
                        status = "error"
                return idx, out, status, (time.time() - t0) * 1000

            tasks = [asyncio.create_task(_invoke(i, c)) for i, c in enumerate(tool_calls)]
            outputs: list[Any] = [None] * len(tool_calls)

            # The start of each call is its own event, ahead of the completion
            # events that land as each tool finishes. Streaming clients use it
            # to say what Qubi is doing *while* it happens; JSON consumers
            # (_collect) ignore the type, so non-streaming replies still carry
            # completions only.
            for call in tool_calls:
                yield {
                    "type": "tool_start",
                    "event": events.make_event(user_id, call["name"], "started", 0.0, call["arguments"]),
                }

            try:
                # Events are emitted as each tool lands, so the UI updates in
                # completion order rather than waiting for the slowest.
                for fut in asyncio.as_completed(tasks):
                    idx, out, status, ms = await fut
                    outputs[idx] = out
                    call = tool_calls[idx]
                    ev = events.make_event(user_id, call["name"], status, ms, call["arguments"], out)
                    yield {"type": "tool", "event": ev}
                    await events.push(ev)
            finally:
                # A client disconnect closes this generator mid-iteration; without
                # this, in-flight tools would keep running detached.
                for t in tasks:
                    if not t.done():
                        t.cancel()

            # Results go back in CALL order regardless of completion order —
            # providers match tool_call_id positionally and reject a shuffle.
            for call, out in zip(tool_calls, outputs):
                convo.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(out if out is not None else {"error": "tool did not complete"}),
                })

    except Exception as exc:
        logger.exception("run failed user=%s model=%s", user_id, active_model)
        yield {"type": "error", "message": FAILED_REPLY}


async def close() -> None:
    await llm.close()
