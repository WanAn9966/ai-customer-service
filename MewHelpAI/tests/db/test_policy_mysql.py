import json

import pytest

from app.kb.sources import KB_DIR


@pytest.mark.parametrize("expected", [None, 1])
async def test_mysql_release_race(db_session_factory, expected, check_policy_race):
    document = json.loads((KB_DIR.parent / "policies/support-v1.json").read_text(encoding="utf-8"))
    await check_policy_race(db_session_factory, document, expected)
