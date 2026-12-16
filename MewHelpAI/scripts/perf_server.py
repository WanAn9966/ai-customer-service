"""Single-worker loopback service used only by the local benchmark."""
import argparse
import asyncio
from contextlib import asynccontextmanager, ExitStack
import os
from pathlib import Path
import socket
import time
from unittest.mock import patch

import uvicorn


def serve(directory, model, ollama_port):
    from scripts.eval_quality import write
    from scripts.quality_replay import setup_environment
    setup_environment(directory, smoke=True)
    if model:
        os.environ.update(CHAT_MODEL=model, CHAT_BASE_URL=f"http://127.0.0.1:{ollama_port}/v1",
                          MAX_OUTPUT_TOKENS="64", CHAT_THINKING="", CHAT_REASONING_EFFORT="")
    from sqlalchemy import BigInteger
    from sqlalchemy.ext.compiler import compiles
    from app.db.base import Base, engine
    from app.core.llm import get_chat_model
    from app.graph import nodes
    from app.main import app
    from scripts.quality_smoke import install, seed_policy

    @compiles(BigInteger, "sqlite")
    def bigint(element, compiler, **kw):
        return "INTEGER"

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await seed_policy()
        with ExitStack() as stack:
            install(stack)
            if model:
                stack.enter_context(patch.object(nodes, "get_chat_model", get_chat_model))
            try:
                async with original_lifespan(application):
                    yield
            finally:
                await engine.dispose()

    app.router.lifespan_context = lifespan

    @app.get("/__perf/stats")
    async def stats():
        return {"process_cpu_s": time.process_time(), "pid": os.getpid()}

    stop = asyncio.Event()

    @app.post("/__perf/stop")
    async def finish():
        stop.set()
        return {}

    async def main():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("benchmark service failed to start")
                await asyncio.sleep(0.05)
            write(directory / "port.json", sock.getsockname()[1])
            try:
                await stop.wait()
            finally:
                server.should_exit = True
                await task
    asyncio.run(main())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--ollama-port", type=int, required=True)
    args = parser.parse_args()
    serve(args.directory, args.model, args.ollama_port)
