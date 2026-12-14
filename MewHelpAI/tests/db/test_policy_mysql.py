import asyncio
import json
from copy import deepcopy

import pytest
from sqlalchemy import select

from app.db.models import PolicyRelease
from app.db.policies import PolicyConflict, current, publish
from app.kb.sources import KB_DIR


@pytest.mark.parametrize("expected", [None, 1])
async def test_mysql_release_race(db_session_factory, expected):
    document = json.loads((KB_DIR.parent / "policies/support-v1.json").read_text(encoding="utf-8"))
    if expected:
        assert await publish(document, None) == 1
        assert await publish(document, 1) == 1
    drafts = [deepcopy(document) for _ in range(2)]
    for index, draft in enumerate(drafts):
        draft["clauses"][index]["review"] = "paused"
    outcomes = await asyncio.gather(*(publish(d, expected) for d in drafts), return_exceptions=True)
    version = 1 if expected is None else 2
    assert outcomes.count(version) == 1
    assert sum(isinstance(x, PolicyConflict) for x in outcomes) == 1
    async with db_session_factory() as session:
        assert (await current(session)).clauses == drafts[outcomes.index(version)]["clauses"]
        assert len((await session.scalars(select(PolicyRelease))).all()) == version
