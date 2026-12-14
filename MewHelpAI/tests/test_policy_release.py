import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from shutil import copytree

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.policy import PolicySnapshot, resolve, validate_document
from app.db import base, policies
from app.db.models import PolicyHead, PolicyRelease
from app.db.policies import PolicyConflict, PolicyUnavailable, current, publish
from app.kb.sources import KB_DIR

AT = datetime(2026, 12, 14, tzinfo=UTC)


@pytest.fixture
def document():
    return json.loads((KB_DIR.parent / "policies/support-v1.json").read_text(encoding="utf-8"))


@pytest.fixture
def snapshot(document):
    return PolicySnapshot(1, document["clauses"])


def test_fee_items_are_independent(snapshot):
    facts = {"remote": True}
    base_fee = resolve(snapshot, "shipping.base", facts, AT)
    assert (base_fee.status, base_fee.value, base_fee.refs) == ("CONFLICT", None, [])
    assert resolve(snapshot, "shipping.remote", facts, AT).value == 12
    for key in ("shipping.remote", "shipping.threshold", "shipping.member", "shipping.points"):
        ruling = resolve(snapshot, key, facts, AT)
        assert ruling.status == "ACTIVE" and ruling.refs
        for ref in ruling.refs:
            assert ref["key"] == key and ref["version"] == 1
            assert "6 元" not in ref["quote"] and "10 元" not in ref["quote"]


def test_remote_scope(snapshot):
    assert resolve(snapshot, "shipping.remote", {}, AT).status == "NEED_INFO"
    assert resolve(snapshot, "shipping.remote", {"remote": None}, AT).status == "NEED_INFO"
    assert resolve(snapshot, "shipping.remote", {"remote": False}, AT).status == "UNAVAILABLE"
    assert resolve(snapshot, "unknown", {}, AT).status == "UNAVAILABLE"


def test_only_overlapping_applicable_clauses_conflict(snapshot):
    key = "shipping.remote"
    remote = next(c for c in snapshot.clauses if c["key"] == key)
    other = dict(remote, value=20, scope={"remote": False})
    snapshot.clauses.append(other)
    facts = {"remote": True}
    assert resolve(snapshot, key, facts, AT).value == 12
    other.update(scope={"remote": True}, valid_from="2026-12-14T01:00:00Z")
    assert resolve(snapshot, key, facts, AT).value == 12
    assert resolve(snapshot, key, facts, AT + timedelta(hours=1)).status == "CONFLICT"


def test_discount_crosses_threshold(snapshot):
    facts = {"order_amount": 99, "paid_amount": 98}
    assert resolve(snapshot, "shipping.threshold", facts, AT).status == "CONFLICT"
    facts["paid_amount"] = 99
    assert resolve(snapshot, "shipping.threshold", facts, AT).value == 99


@pytest.mark.parametrize("fee", [6, 10])
def test_review_selects_one_source(document, snapshot, fee):
    for clause in snapshot.clauses:
        if clause["key"] == "shipping.base":
            clause["review"] = "approved" if clause["value"] == fee else "rejected"
            clause["rationale"] = "测试裁定"
    validate_document(document, KB_DIR)
    decision = resolve(snapshot, "shipping.base", {}, AT)
    assert decision.value == fee and len(decision.refs) == 1
    assert str(fee) in decision.refs[0]["quote"]


def test_time_zone_pause_and_half_open_interval(snapshot):
    key = "returns.window"
    clause = next(c for c in snapshot.clauses if c["key"] == key)
    clause.update(valid_from="2026-12-14T08:00:00+08:00", valid_until="2026-12-14T09:00:00+08:00")
    assert resolve(snapshot, key, {}, AT - timedelta(seconds=1)).status == "UNAVAILABLE"
    assert resolve(snapshot, key, {}, AT).value == 7
    assert resolve(snapshot, key, {}, AT + timedelta(hours=1)).status == "UNAVAILABLE"
    clause["review"] = "paused"
    assert resolve(snapshot, key, {}, AT).status == "UNAVAILABLE"
    with pytest.raises(ValueError):
        resolve(snapshot, key, {}, AT.replace(tzinfo=None))


@pytest.mark.parametrize("change", [
    {"quote": "无对应原句"}, {"section": "可开票类型"}, {"source": "../billing-shipping.md"},
    {"sha256": "0" * 64}, {"review": "invalid"}, {"rationale": " "}, {"value": -1},
    {"unit": "个月"}, {"valid_from": "2026-01-01"}, {"valid_until": "2000-01-01T00:00:00Z"},
])
def test_bad_release_rejected(document, change):
    document["clauses"][0].update(change)
    with pytest.raises(ValueError):
        validate_document(document, KB_DIR)


@pytest.mark.parametrize("key,value", [
    ("shipping.basis", "order_amount"), ("shipping.points", False),
])
def test_shipping_terms_must_agree_with_quote(document, key, value):
    clause = next(c for c in document["clauses"] if c["key"] == key)
    clause["value"] = value
    with pytest.raises(ValueError):
        validate_document(document, KB_DIR)


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'policy.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all, tables=[PolicyRelease.__table__, PolicyHead.__table__])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(base, "async_session", factory)
    yield factory
    await engine.dispose()


async def test_retry_and_rollback(sessions, document):
    async with sessions() as session:
        with pytest.raises(PolicyUnavailable):
            await current(session)
    assert await publish(document, None) == 1
    assert await publish(document, 1) == 1
    draft = deepcopy(document)
    draft["clauses"][0]["review"] = "paused"
    assert await publish(draft, 1) == 2
    async with sessions() as session:
        old = await session.get(PolicyRelease, 1)
        assert old.document == document
        assert await publish(old.document, 2) == 3
        assert (await current(session)).version == 3
    with pytest.raises(PolicyConflict):
        await publish(document, 1)


async def test_failed_pointer_switch_rolls_back_release(sessions, document):
    await publish(document, None)
    async with sessions.begin() as session:
        await session.execute(text("""
            CREATE TRIGGER fail_switch BEFORE UPDATE ON policy_head
            BEGIN SELECT RAISE(ABORT, 'failed switch'); END
        """))
    document["clauses"][0]["review"] = "paused"
    with pytest.raises(IntegrityError, match="failed switch"):
        await publish(document, 1)
    async with sessions() as session:
        assert (await current(session)).version == 1
        assert await session.get(PolicyRelease, 2) is None


async def test_snapshot_survives_source_edits(sessions, document, tmp_path, monkeypatch):
    kb = copytree(KB_DIR, tmp_path / "kb")
    monkeypatch.setattr(policies, "KB_DIR", kb)
    await publish(document, None)
    with (kb / "returns-policy.md").open("a", encoding="utf-8") as f:
        f.write("\n变更草稿")
    with pytest.raises(ValueError, match="sha256"):
        await publish(document, 1)
    async with sessions() as session:
        saved = await current(session)
        assert saved.version == 1
        assert resolve(saved, "returns.window", {}, AT).value == 7


@pytest.mark.parametrize("expected", [None, 1])
async def test_publish_race(sessions, document, expected):
    if expected:
        await publish(document, None)
    drafts = [deepcopy(document) for _ in range(2)]
    for index, draft in enumerate(drafts):
        draft["clauses"][index]["review"] = "paused"
    outcomes = await asyncio.gather(*(publish(d, expected) for d in drafts), return_exceptions=True)
    version = 1 if expected is None else 2
    assert outcomes.count(version) == 1
    assert sum(isinstance(x, PolicyConflict) for x in outcomes) == 1
    async with sessions() as session:
        assert (await current(session)).clauses == drafts[outcomes.index(version)]["clauses"]
        assert len((await session.scalars(select(PolicyRelease))).all()) == version
