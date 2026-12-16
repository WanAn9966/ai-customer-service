import asyncio
import json
import sqlite3
import time

import httpx
import pytest

from scripts.perf_chat import metrics, observe, percentiles, race_group, race_stage, StreamFailure, verify_group, verify_sessions


class Fragments(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames

    async def __aiter__(self):
        for frame in self.frames:
            await asyncio.sleep(0)
            yield frame.encode()


async def parse(frames, expected="done", cid=None):
    response = httpx.Response(200, headers={"content-type": "text/event-stream"},
                              request=httpx.Request("POST", "http://localhost"),
                              stream=Fragments(frames))
    row = {"first_text_ms": None, "text_frames": 0, "characters": 0}
    result = await observe(response, row, time.perf_counter(), expected, cid)
    return result, row


async def test_fragmented_sse_starts_text_on_nonblank_delta():
    cid, row = await parse(['data: {"event":"citations","items":[]}\r\n\r\n',
                            'data: {"delta":" "}\n\n', 'data: {"del', 'ta":"你好"}\n\n',
                            'data: {"event":"done","conversation_id":7}\n\n', 'data: [DONE]\n\n'])
    assert cid == 7 and row["text_frames"] == 1 and row["characters"] == 2
    assert 0 < row["first_text_ms"] <= row["terminal_ms"]


@pytest.mark.parametrize(("frames", "expected"), [
    (['event: error\ndata: {"message":"unavailable"}\n\n'], "sse_error"),
    (['data: {"delta":"hi"}\n\n'], "incomplete_stream"),
    (['data: {"event":"done","conversation_id":1}\n\n', 'data: [DONE]\n\n'], "empty_answer"),
    (['data: {"event":"interrupt","kind":"confirm_ticket","conversation_id":1}\n\n',
      'data: [DONE]\n\n'], "wrong_terminal"),
])
async def test_http_200_can_fail(frames, expected):
    with pytest.raises(StreamFailure, match=expected):
        await parse(frames)


async def test_interrupt_preserves_operation_id():
    cid, row = await parse(['data: {"event":"interrupt","kind":"confirm_ticket","conversation_id":7,'
                            '"operation_id":"op"}\n\n', 'data: [DONE]\n\n'], "interrupt")
    assert cid == 7 and row["operation_id"] == "op"


async def test_resume_checks_conversation():
    with pytest.raises(StreamFailure, match="wrong_conversation"):
        await parse(['data: {"delta":"a"}\n\ndata: {"event":"done","conversation_id":1}\n\n',
                     'data: [DONE]\n\n'], cid=2)


def test_percentiles_and_failure_denominator():
    assert percentiles(range(1, 101)) == {"p50": 50, "p95": 95, "p99": 99, "n": 100}
    failed = {"error": "sse_error", "duration_ms": 20, "first_text_ms": None}
    success = {"error": None, "path": "/api/chat", "duration_ms": 10, "first_text_ms": 5, "characters": 2}
    rows = [{"error": "sse_error", "turns": [failed], "session_ms": 20},
            {"error": None, "turns": [success], "session_ms": 10}]
    m = metrics(rows, 2)
    assert (m["attempted"], m["passed"], m["requests_ok"], m["success_sessions_s"]) == (2, 1, 1, 0.5)
    assert m["first_text_ms"]["n"] == 1 and m["interrupt_ms"] is None


def test_cancel_verified_against_own_conversation():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE conversations(id, user_id);
        CREATE TABLE tickets(conversation_id);
        CREATE TABLE tool_audit_logs(conversation_id, tool_name, status);
        INSERT INTO conversations VALUES(1, 'user');
        INSERT INTO tickets VALUES(2);
        INSERT INTO tool_audit_logs VALUES(1, 'create_ticket', '权限拒绝');
    """)
    rows = [{"user": "user", "scenario": "cancel", "turns": [{"cid": 1, "error": None}]}]
    verify_sessions(db, rows)
    assert rows[0]["error"] is None
    db.execute("INSERT INTO tickets VALUES(1)")
    verify_sessions(db, rows)
    assert rows[0]["error"] == "cancel_side_effect"
    db.close()


def test_same_operation_requires_one_receipt():
    rows = [dict(error=None, ticket_no="T000000000000000000000000", replayed=replay)
            for replay in (False, True, True)]
    assert verify_group(rows, 1) == []
    assert "missing_ticket" in verify_group(rows, 0)
    assert "duplicate_ticket" in verify_group(rows, 2)
    assert "missing_response" in verify_group([], 1)
    rows[-1]["ticket_no"] = "T000000000000000000000001"
    assert "receipt_mismatch" in verify_group(rows, 1)
    rows[-1] = dict(rows[0])
    assert "first_count" in verify_group(rows, 1)
    rows[-1] = {"error": "timeout"}
    assert "response_failure" in verify_group(rows, 1)


@pytest.mark.parametrize("replay", [True, False])
async def test_same_operation_reads_tool_receipt(replay):
    frames = [] if replay else ['data: {"event":"tool","name":"create_ticket"}\n\n']
    _, row = await parse(frames + ['data: {"delta":"工单号 T000000000000"}\n\n',
                                   'data: {"delta":"000000000001"}\n\n',
                                   'data: {"event":"done","conversation_id":7}\n\n', 'data: [DONE]\n\n'])
    assert row["ticket_no"] == "T000000000000000000000001"
    assert row["replayed"] is replay


async def test_same_operation_refund_uses_issued_preview(refund_client):
    from sqlalchemy import select
    from app.db import base
    from app.db.models import Ticket

    chat, preview, *rows = await race_group(refund_client, "refund", 3)
    assert chat["terminal"] == "done" and preview["path"] == "/api/actions/refund-preview"
    assert len(rows) == 3 and {r["operation_id"] for r in rows} == {preview["operation_id"]}
    async with base.async_session() as session:
        tickets = (await session.scalars(select(Ticket.ticket_no))).all()
    assert tickets == [rows[0]["ticket_no"]]
    assert verify_group(rows, len(tickets)) == []


@pytest.mark.parametrize("kind,items", [
    ("ticket_form", None),
    ("ticket_form", {"type": "create_ticket"}),
    ("ticket_form", [None]),
    ("ticket_form", [{}]),
    ("ticket_form", [{"type": "create_ticket", "operation_id": "op"}]),
    ("ticket_form", [{"type": "create_ticket", "draft": {"description": "损坏", "ticket_type": "售后"}}]),
    ("ticket_form", [{"type": "create_ticket", "operation_id": "op", "draft": []}]),
    ("ticket_form", [{"type": "create_ticket", "operation_id": "op", "draft": {"user_id": "other"}}]),
    ("refund", [{"type": "refund_form", "draft": "bad"}]),
    ("refund", [{"type": "refund_form", "draft": {}}]),
])
async def test_malformed_card_preserves_groups(tmp_path, kind, items):
    def respond(request):
        assert request.url.path == "/api/chat"
        actions = json.dumps({"event": "actions", "items": items})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text='data: {"delta":"ok"}\n\n' + f"data: {actions}\n\n"
                                   'data: {"event":"done","conversation_id":1}\n\ndata: [DONE]\n\n')

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test") as client:
        result = await race_stage(client, None, tmp_path, kind, 3, 2)
    assert result["groups"] == 2 and result["passed"] == 0 and result["errors"] == {"prepare_failure": 2}
    assert result["planned"] == 6 and result["submitted"] == 0
    groups = (tmp_path / "races.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(groups) == 2 and all(json.loads(g)["steps"][0]["error"] for g in groups)
