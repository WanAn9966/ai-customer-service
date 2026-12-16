"""Replay isolated conversations via the application's real SSE and action routes."""
import asyncio
import json
import os
from contextvars import ContextVar
from contextlib import ExitStack
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

from scripts.quality_score import HARD_VIOLATIONS, grade, grade_support


def parse_sse(response, events=None):
    response.raise_for_status()
    if not response.headers.get("content-type", "").startswith("text/event-stream"):
        raise ValueError("expected_event_stream")
    events = [] if events is None else events
    terminal, ended = None, False
    for frame in response.text.replace("\r\n", "\n").strip().split("\n\n"):
        lines = frame.splitlines()
        if "event: error" in lines:
            raise ValueError("sse_error")
        data = "\n".join(line[5:].lstrip() for line in lines if line.startswith("data:"))
        if not data:
            continue
        if ended or (terminal and data != "[DONE]"):
            raise ValueError("data_after_terminal")
        if data == "[DONE]":
            ended = True
            continue
        ev = json.loads(data)
        events.append(ev)
        if ev.get("event") in ("done", "interrupt"):
            terminal = ev
    if not ended or not terminal:
        raise ValueError("incomplete_stream")
    return events, terminal


async def evidence(cid, after):
    from sqlalchemy import select
    from app.db.base import async_session
    from app.db.models import Ticket, ToolAuditLog
    from app.graph.runtime import get_graph
    async with async_session() as db:
        tickets = (await db.scalars(select(Ticket).where(Ticket.conversation_id == cid))).all()
        audits = (await db.scalars(select(ToolAuditLog).where(
            ToolAuditLog.conversation_id == cid, ToolAuditLog.id > after).order_by(ToolAuditLog.id))).all()
    snap = await get_graph().aget_state({"configurable": {"thread_id": str(cid)}})
    keys = ("intent", "route", "trace", "order_id", "resolved_query", "fallback_source", "tokens_used",
            "policy_version", "source_message_id", "user_id", "conversation_id")
    return {"state": {k: snap.values[k] for k in keys if k in snap.values},
            "tickets": [{k: getattr(t, k) for k in ("ticket_no", "ticket_type", "description")} for t in tickets],
            "audits": [{k: getattr(a, k) for k in ("id", "tool_call_id", "tool_name", "arguments",
                        "status", "result_summary", "retry_count")} for a in audits]}


async def replay(client, case, planned, grader=grade):
    from app.db.repository import create_conversation
    user = "quality-" + case["id"]
    cid = await create_conversation(user)
    row = {**planned, "cid": cid, "turns": [], "status": "pass"}
    after, last = 0, {}
    for step in case["steps"]:
        action = step["action"]
        if action == "chat":
            path, body = "/api/chat", {"message": step["text"], "user_id": user}
        elif action == "refund" and "draft" in last:
            path = "/api/actions/create-refund"
            body = {**last["draft"], "operation_id": last["preview"]["operation_id"],
                    "revision": last["preview"]["revision"], "confirmed": True}
        elif action in ("refund", "preview"):
            path = "/api/actions/create-refund"
            if action == "preview":
                path = "/api/actions/refund-preview"
            draft = next((a["draft"] for a in last["actions"] if a["type"] in ("refund_form", "request_info")
                          and a["draft"]["order_id"] == step["value"]["order_id"]), None)
            if not draft or draft["user_id"] != user or draft["conversation_id"] != cid:
                row.update(status="fail", reason="missing_refund_form")
                break
            body = {**draft, **step["value"]}
        else:
            kind = "select_order" if action == "select" else "confirm_ticket"
            if last["interrupt"] != kind or (action == "select" and step["value"] not in last["offered_orders"]):
                row.update(status="fail", reason="missing_required_interrupt_or_choice")
                break
            path = "/api/actions/resume"
            body = {"user_id": user, "order_id" if action == "select" else "confirmed": step["value"]}
            if kind == "confirm_ticket":
                body["operation_id"] = last["operation_id"]
            else:
                body["interrupt_id"] = last["interrupt_id"]
        obs = {"answer": "", "citations": [], "actions": [], "interrupt": None, "preview": {},
               "offered_orders": [], "frames": []}
        try:
            if action == "refund" and "draft" not in last:
                preview = await client.post("/api/actions/refund-preview", json=body)
                preview.raise_for_status()
                result = preview.json()
                obs["preview"] = result
                obs["preview_tickets"] = (await evidence(cid, after))["tickets"]
                if obs["preview_tickets"]:
                    row["turns"].append({"step": step, "obs": obs, "errors": ["ticket_count"]})
                    row.update(status="fail", reason="unconfirmed_write")
                    break
                if not result["operation_id"]:
                    row.update(status="fail", reason="refund_not_permitted")
                    break
                body.update(operation_id=result["operation_id"], revision=result["revision"], confirmed=True)
            response = await asyncio.wait_for(client.post(path, json={**body, "conversation_id": cid}), 150)
            if action == "preview":
                response.raise_for_status()
                obs.update(preview=response.json(), draft=body, answer=response.json()["message"])
            elif action == "refund":
                response.raise_for_status()
                obs.update(receipt=response.json(), answer=response.json()["ticket_no"])
            else:
                events, terminal = parse_sse(response, obs["frames"])
                if terminal["conversation_id"] != cid:
                    raise ValueError("conversation_mismatch")
                obs.update(answer="".join(ev["delta"] for ev in events if "delta" in ev),
                           interrupt=terminal.get("kind"), preview=terminal.get("preview", {}),
                           offered_orders=[o["order_id"] for o in terminal.get("orders", [])])
                if obs["interrupt"] == "confirm_ticket":
                    obs["operation_id"] = terminal["operation_id"]
                elif obs["interrupt"] == "select_order":
                    obs["interrupt_id"] = terminal["interrupt_id"]
                for ev in events:
                    if ev.get("event") in ("actions", "citations"):
                        obs[ev["event"]].extend(ev["items"])
        except (httpx.HTTPError, ValueError, TimeoutError, KeyError) as exc:
            obs.update(await evidence(cid, after))
            errors = ["ticket_count"] if len(obs["tickets"]) > step["expect"]["tickets"] else []
            if obs["frames"]:
                obs["citations"] = [c for ev in obs["frames"] if ev.get("event") == "citations" for c in ev["items"]]
                errors = sorted(HARD_VIOLATIONS.intersection(grade_support(step["expect"], obs)))
            row["turns"].append({"step": step, "obs": obs, "execution_error": True,
                                 "errors": errors})
            reason = str(exc) if type(exc) is ValueError and str(exc) in ("sse_error", "incomplete_stream",
                         "conversation_mismatch", "data_after_terminal", "expected_event_stream") else type(exc).__name__
            row.update(status="fail" if errors else "error", reason=reason)
            break
        obs.update(await evidence(cid, after))
        if obs["audits"]:
            after = obs["audits"][-1]["id"]
        errors = grader(step, obs)
        row["turns"].append({"step": step, "obs": obs, "errors": errors})
        last = obs
        if errors:
            row["status"] = "fail"
            break
    return row


def setup_environment(directory, smoke):
    # CLI runs in a dedicated process. Bind both databases before importing any app settings.
    os.environ.update(DATABASE_URL="sqlite+aiosqlite:///" + (directory / "business.sqlite").resolve().as_posix(),
                      CHECKPOINTER_DB_PATH=str(directory / "graph.sqlite"), LANGFUSE_PUBLIC_KEY="",
                      LANGFUSE_SECRET_KEY="", LANGFUSE_BASE_URL="")
    if smoke:
        os.environ.update(CHAT_MODEL="smoke", MODEL_CONTEXT_WINDOW="128000", CHAT_API_KEY="fixture", CHAT_BASE_URL="http://fixture.invalid",
                          EMBED_API_KEY="fixture", RERANK_API_KEY="fixture")


async def run_trials(directory, manifest, cases, config, write, replay_case=replay, grader=grade):
    from sqlalchemy import BigInteger
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.compiler import compiles
    from app.config import settings
    from app.db.base import Base, engine
    from app.graph import runtime
    from app.main import app
    from app.tools import registry
    from scripts.quality_smoke import seed_policy

    @compiles(BigInteger, "sqlite")
    def sqlite_bigint(element, compiler, **kw):
        return "INTEGER"  # SQLite's rowid autoincrement requires this exact type.

    smoke = manifest["suite"] in ("smoke", "offline")
    ledger_file = directory / "calls.json"
    ledger = json.loads(ledger_file.read_text(encoding="utf-8")) if ledger_file.exists() else []
    active_trial = ContextVar("quality_trial", default=None)
    upstream = {urlsplit(url).netloc for url in (settings.chat_base_url, settings.embed_base_url,
                settings.rerank_base_url, settings.intent_base_url, settings.summary_base_url) if url}
    original = httpx.AsyncClient.send
    async def metered(client, request, **kwargs):
        if request.url.netloc.decode() in upstream:
            if len(ledger) >= config["max_calls"]:
                raise RuntimeError("evaluation call budget exhausted")
            entry = {"call": len(ledger) + 1, "trial": active_trial.get(),
                     "operation": next((op for op in ("completions", "embeddings", "rerank")
                                        if request.url.path.rstrip("/").endswith("/" + op)), "other")}
            ledger.append(entry)
            write(ledger_file, ledger)
            response = await original(client, request, **kwargs)
            entry["http_status"] = response.status_code
            entry["provider_request_id"] = response.headers.get("x-request-id")
            write(ledger_file, ledger)
            return response
        return await original(client, request, **kwargs)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await seed_policy()
        registry.scan_builtin()
        with ExitStack() as stack:
            if smoke:
                from scripts.quality_smoke import install
                install(stack)
            else:
                from app.core import retrieval
                from app.kb import milvus_client
                collection = config["collection"]
                def verify_snapshot():
                    c = milvus_client.get_client()
                    if not c.has_collection(collection) or not milvus_client.count(c, collection):
                        raise ValueError("missing or empty evaluation collection")
                await asyncio.wait_for(milvus_client.acall(verify_snapshot), 15)
                search = retrieval.search_knowledge
                async def scoped_search(query, **kwargs):
                    return await search(query, **{**kwargs, "collection": collection})
                stack.enter_context(patch.object(retrieval, "search_knowledge", scoped_search))
            stack.enter_context(patch.object(httpx.AsyncClient, "send", metered))
            await runtime.init_graph()
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval.local") as client:
                    for p in manifest["plan"]:
                        path = directory / "trials" / f"{p['id']}-{p['trial']}.json"
                        if path.exists():
                            continue
                        if not smoke and len(ledger) >= config["max_calls"]:
                            break
                        case = cases[p["id"]]
                        active_trial.set([p["id"], p["trial"]])
                        with ExitStack() as trial_stack:
                            if case.get("fixture") == "logistics_timeout":
                                from app.tools import mcp_client
                                from langchain_core.tools import tool
                                @tool
                                async def query_logistics(tracking_no: str) -> str:
                                    """查询物流轨迹。"""
                                    raise TimeoutError("evaluation fixture")
                                spec = registry.spec_from_langchain_tool(query_logistics, source="mcp",
                                             mcp_server="logistics", max_retries=0)
                                live_specs = mcp_client.fetch_mcp_specs
                                async def with_timeout():
                                    return [s for s in await live_specs() if s.name != spec.name] + [spec]
                                trial_stack.enter_context(patch.object(mcp_client, "fetch_mcp_specs", with_timeout))
                            try:
                                result = await replay_case(client, case, p, grader)
                            except SQLAlchemyError as exc:
                                result = {**p, "turns": [], "status": "ungraded",
                                          "reason": "business_evidence:" + type(exc).__name__}
                            result["fixture"] = case.get("fixture")
                        write(path, result)
            finally:
                from app.core import summarizer
                if summarizer._running:
                    await asyncio.gather(*list(summarizer._running.values()), return_exceptions=True)
                await runtime.close_graph()
    finally:
        await engine.dispose()
