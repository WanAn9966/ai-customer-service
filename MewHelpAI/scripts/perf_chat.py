"""Run a closed-model loopback benchmark against an isolated MewHelpAI service."""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

import httpx
from httpx_sse import EventSource, SSEError

from scripts.eval_quality import DATASET, ROOT, lines, write

CASES = {"S1": "chat", "K2": "knowledge", "B8": "cancel"}
OUTPUT = ROOT / "data/perf_runs"


class StreamFailure(ValueError):
    pass


async def observe(response, row, start, expected, known_id):
    response.raise_for_status()
    terminal = None
    ended = False
    async for event in EventSource(response).aiter_sse():
        elapsed = (time.perf_counter() - start) * 1000
        if event.event == "error":
            raise StreamFailure("sse_error")
        if ended:
            raise StreamFailure("after_done")
        if event.data == "[DONE]":
            ended = True
            continue
        if terminal or not event.data:
            raise StreamFailure("unexpected_frame")
        payload = event.json()
        if not isinstance(payload, dict):
            raise StreamFailure("invalid_payload")
        if isinstance(payload.get("delta"), str) and payload["delta"].strip():
            if row["first_text_ms"] is None:
                row["first_text_ms"] = elapsed
            row["text_frames"] += 1
            row["characters"] += len(payload["delta"])
        if payload.get("event") in ("done", "interrupt"):
            terminal = payload
            row["terminal_ms"] = elapsed
    if not ended or not terminal:
        raise StreamFailure("incomplete_stream")
    if terminal["event"] != expected or (expected == "interrupt" and terminal.get("kind") != "confirm_ticket"):
        raise StreamFailure("wrong_terminal")
    cid = terminal.get("conversation_id")
    if type(cid) is not int or cid <= 0 or (known_id is not None and cid != known_id):
        raise StreamFailure("wrong_conversation")
    if expected == "interrupt":
        if not isinstance(terminal.get("operation_id"), str) or not terminal["operation_id"]:
            raise StreamFailure("missing_operation_id")
        row["operation_id"] = terminal["operation_id"]
    if expected == "done" and not row["text_frames"]:
        raise StreamFailure("empty_answer")
    return cid


async def request(client, path, body, expected, timeout):
    start = time.perf_counter()
    row = {"path": path, "first_text_ms": None, "terminal_ms": None, "text_frames": 0,
           "characters": 0, "cid": None, "error": None}
    try:
        async with asyncio.timeout(timeout):
            async with client.stream("POST", path, json=body) as response:
                row["http_status"] = response.status_code
                row["cid"] = await observe(response, row, start, expected, body.get("conversation_id"))
    except StreamFailure as exc:
        row["error"] = str(exc)
    except (httpx.HTTPError, TimeoutError, json.JSONDecodeError, SSEError) as exc:
        row["error"] = type(exc).__name__
    row["duration_ms"] = (time.perf_counter() - start) * 1000
    return row


async def session(client, user, case, timeout):
    start = time.perf_counter()
    cancel = case["id"] == "B8"
    first = await request(client, "/api/chat", {"user_id": user, "message": case["steps"][0]["text"]},
                          "interrupt" if cancel else "done", timeout)
    turns = [first]
    if cancel and not first["error"]:
        turns.append(await request(client, "/api/actions/resume", {"conversation_id": first["cid"],
                                   "user_id": user, "operation_id": first["operation_id"],
                                   "confirmed": False}, "done", timeout))
    return {"user": user, "scenario": CASES[case["id"]], "turns": turns,
            "session_ms": (time.perf_counter() - start) * 1000}


def verify_sessions(db, rows):
    """Verify the returned conversation belongs to this virtual user, outside the timed window."""
    for row in rows:
        row["error"] = next((t["error"] for t in row["turns"] if t["error"]), None)
        if row["error"]:
            continue
        cid = row["turns"][0]["cid"]
        owner = db.execute("SELECT user_id FROM conversations WHERE id=?", (cid,)).fetchone()
        if owner != (row["user"],):
            row["error"] = "conversation_owner"
        if row["scenario"] == "cancel":
            tickets = db.execute("SELECT count(*) FROM tickets WHERE conversation_id=?", (cid,)).fetchone()[0]
            audits = db.execute("SELECT status FROM tool_audit_logs WHERE conversation_id=? AND tool_name=?",
                                (cid, "create_ticket")).fetchall()
            if tickets or audits != [("权限拒绝",)]:
                row["error"] = "cancel_side_effect"


def percentiles(samples):
    if not samples:
        return None
    ordered = sorted(samples)
    return {**{f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 2)
               for p in (50, 95, 99)}, "n": len(samples)}


def metrics(rows, seconds):
    good = [r for r in rows if r["error"] is None]
    turns = [t for r in rows for t in r["turns"]]
    valid = [t for t in turns if not t["error"]]
    return {"attempted": len(rows), "passed": len(good), "errors": dict(Counter(
                r["error"] for r in rows if r["error"])), "requests": len(turns), "requests_ok": len(valid),
            "success_sessions_s": round(len(good) / seconds, 3),
            "success_requests_s": round(len(valid) / seconds, 3),
            "session_ms": percentiles([r["session_ms"] for r in good]),
            "request_ms": percentiles([t["duration_ms"] for t in valid]),
            "first_text_ms": percentiles([t["first_text_ms"] for t in valid if t["first_text_ms"] is not None]),
            "interrupt_ms": percentiles([t["terminal_ms"] for t in valid
                            if t["path"] == "/api/chat" and t["first_text_ms"] is None]),
            "visible_characters": sum(t["characters"] for t in valid)}


async def stage(client, db, label, vus, count, cases, timeout, dest):
    indices = iter(range(count))
    rows = []
    active = peak = 0

    async def worker():
        nonlocal active, peak
        for i in indices:
            active += 1
            peak = max(peak, active)
            try:
                row = await session(client, f"perf-{label}-{i}", cases[i % len(cases)], timeout)
                rows.append(row)
            finally:
                active -= 1

    before = (await client.get("/__perf/stats")).raise_for_status().json()
    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(vus)))
    seconds = time.perf_counter() - started
    after = (await client.get("/__perf/stats")).raise_for_status().json()
    verify_sessions(db, rows)
    with (dest / "sessions.jsonl").open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps({"stage": label, **row}, ensure_ascii=False) + "\n")
    scenarios = {CASES[c["id"]]: [r for r in rows if r["scenario"] == CASES[c["id"]]] for c in cases}
    result = {"stage": label, "users": vus, "peak": peak, "seconds": round(seconds, 4),
              "app_cpu_core_pct": round(100 * (after["process_cpu_s"] - before["process_cpu_s"]) / seconds, 1),
              **metrics(rows, seconds), "by_scenario": {k: metrics(v, seconds) for k, v in scenarios.items()}}
    print(f"{label}: {result['passed']}/{count} sessions, {result['success_sessions_s']}/s, "
          f"session latency ms {result['session_ms']}, errors {result['errors']}", flush=True)
    return result


async def run(args, dest):
    mode = "ollama" if args.model else "fixture"
    cases = [c for c in lines(DATASET) if c["id"] in ({"K2"} if args.model else CASES)]
    manifest = {"mode": mode, "model": args.model, "levels": args.levels, "sessions_per_level": args.sessions,
                "repeats": args.repeats, "timeout_s": args.timeout, "case_ids": [c["id"] for c in cases],
                "logical_cpus": os.cpu_count(), "platform": platform.platform(), "python": platform.python_version(),
                "versions": {k: version(k) for k in ("langgraph", "sqlalchemy", "uvicorn", "httpx", "httpx-sse")},
                "git_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
                "source_sha256": {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
                                  ("app/graph/runtime.py", "scripts/perf_chat.py", "scripts/perf_server.py",
                                   "scripts/quality_smoke.py", "tests/data/agent_quality_v1.jsonl")},
                "started_utc": datetime.now(timezone.utc).isoformat()}
    cmd = [sys.executable, "-m", "scripts.perf_server", str(dest), "--ollama-port", str(args.ollama_port)]
    if args.model:
        async with httpx.AsyncClient(trust_env=False, base_url=f"http://127.0.0.1:{args.ollama_port}") as local:
            model_list = (await local.get("/api/tags")).raise_for_status().json()["models"]
            model = next((m for m in model_list if m["name"] == args.model), None)
            if not model or args.model.endswith("-cloud") or args.model.endswith(":cloud"):
                raise ValueError("select an installed local Ollama model")
            manifest["model_digest"] = model["digest"]
        cmd += ["--model", args.model]
    write(dest / "manifest.json", manifest)
    results = []
    with (dest / "service.log").open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                env={**os.environ, "PYTHONUTF8": "1", "LANGSMITH_TRACING": "false",
                                     "LANGCHAIN_TRACING_V2": "false"})
        try:
            async with asyncio.timeout(120):
                while not (dest / "port.json").exists():
                    if proc.poll() is not None:
                        raise RuntimeError(f"service startup failed; see {dest / 'service.log'}")
                    await asyncio.sleep(0.1)
            port = json.loads((dest / "port.json").read_text(encoding="utf-8"))
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                    timeout=args.timeout, limits=httpx.Limits(max_connections=max(args.levels),
                    max_keepalive_connections=max(args.levels))) as client:
                db = sqlite3.connect(dest / "business.sqlite")
                try:
                    warm = await stage(client, db, "warmup", 1, len(cases), cases, args.timeout, dest)
                    if warm["errors"]:
                        raise RuntimeError(f"warmup failed: {warm['errors']}")
                    for rep in range(1, args.repeats + 1):
                        for idx, vus in enumerate(args.levels, 1):
                            result = await stage(client, db, f"r{rep}-s{idx}-vu{vus}", vus, args.sessions,
                                                 cases, args.timeout, dest)
                            results.append(result)
                            write(dest / "summary.json", results)
                finally:
                    db.close()
                    await client.post("/__perf/stop")
        finally:
            try:
                await asyncio.to_thread(proc.wait, timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)
    return int(any(r["errors"] for r in results))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--levels", nargs="+", type=int, default=[1, 4, 8, 16, 4])
    p.add_argument("--sessions", type=int, default=60)
    p.add_argument("--repeats", type=int, default=2)
    p.add_argument("--model", help="installed local Ollama model for the answer-generation node")
    p.add_argument("--ollama-port", type=int, default=11434)
    p.add_argument("--timeout", type=float, default=60)
    a = p.parse_args()
    if not (a.repeats >= 1 and all(1 <= n <= a.sessions for n in a.levels)
            and math.isfinite(a.timeout) and a.timeout > 0 and 1 <= a.ollama_port <= 65535):
        p.error("levels must be within 1..sessions, repeats/timeout positive and port valid")
    dest = OUTPUT / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8])
    dest.mkdir(parents=True)
    print(dest, flush=True)
    return asyncio.run(run(a, dest))


if __name__ == "__main__":
    raise SystemExit(main())
