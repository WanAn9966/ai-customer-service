import asyncio
import sqlite3
import time

import httpx
import pytest

from scripts.perf_chat import metrics, observe, percentiles, StreamFailure, verify_sessions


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
