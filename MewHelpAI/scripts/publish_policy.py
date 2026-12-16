"""校验或发布政策。首次发布省略 --expected，后续指定当前版本。"""
import argparse
import asyncio
import json
from pathlib import Path

from app.core.policy import validate_document
from app.kb.sources import KB_DIR


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--expected", type=int)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    document = json.loads(args.file.read_text(encoding="utf-8"))
    if args.check_only:
        validate_document(document, KB_DIR)
        print(f"校验通过，共 {len(document['clauses'])} 条，未写库")
        return

    from app.db import base
    from app.db.policies import publish

    try:
        version = await publish(document, args.expected)
        print(f"当前政策版本 {version}")
    finally:
        await base.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
