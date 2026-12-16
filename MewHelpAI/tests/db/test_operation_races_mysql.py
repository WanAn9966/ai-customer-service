"""Run only with the disposable MySQL test database (conftest rebuilds it)."""
import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from app.db import operations, repository
from app.db.models import SupportOperation, Ticket


TICKET = {"description": "猫架坍塌", "ticket_type": "售后"}


@pytest.fixture
async def source(db_session_factory):
    cid = await repository.create_conversation("race")
    mid = await repository.append_message(cid, "user", "猫架坍塌")
    return "race", cid, mid


@pytest.mark.parametrize("choices", [(True,) * 4, (True, False)])
async def test_independent_connections_one_winner(source, db_session_factory, monkeypatch, choices):
    uid, cid, _ = source
    op = await operations.issue(*source, "confirm_ticket", TICKET)
    gate = asyncio.Barrier(len(choices))
    connections = set()
    owner = operations._owner

    async def synchronize(session, *args):
        connections.add(await session.scalar(text("SELECT CONNECTION_ID()")))
        await gate.wait()
        await owner(session, *args)

    monkeypatch.setattr(operations, "_owner", synchronize)
    async with asyncio.timeout(20):
        results = await asyncio.gather(*(operations.finish(uid, cid, op, "confirm_ticket", TICKET, c)
                                         for c in choices), return_exceptions=True)
    assert len(connections) == len(choices)
    receipt = await operations.lookup(uid, cid, op)
    assert receipt.status in {"SUCCEEDED", "CANCELLED"}
    confirmed = receipt.status == "SUCCEEDED"
    for choice, result in zip(choices, results, strict=True):
        if choice == confirmed:
            assert (result.status, result.ticket_no) == (receipt.status, receipt.ticket_no)
        else:
            assert isinstance(result, operations.OperationConflict)
    assert sum(isinstance(r, operations.Receipt) and not r.replayed for r in results) == 1
    async with db_session_factory() as session:
        assert (await session.scalars(select(Ticket.ticket_no))).all() == ([receipt.ticket_no] if confirmed else [])


async def test_rollback_then_retry(source, db_session_factory, monkeypatch):
    uid, cid, _ = source
    op = await operations.issue(*source, "ticket_form", {})
    args = uid, cid, op, "ticket_form", TICKET, True
    insert = repository.insert_ticket

    async def fail(session, *values):
        await insert(session, *values)
        await session.flush()
        raise SQLAlchemyError("injected after flush")

    with monkeypatch.context() as patch:
        patch.setattr(repository, "insert_ticket", fail)
        with pytest.raises(SQLAlchemyError, match="injected"):
            await operations.finish(*args)
    async with db_session_factory() as session:
        pending = await session.get(SupportOperation, op)
        assert pending.status == "PENDING" and pending.receipt is None
        assert await session.scalar(select(Ticket)) is None
    assert (await repository.get_conversation(cid)).status == "进行中"
    first = await operations.finish(*args)
    assert (await operations.finish(*args)).ticket_no == first.ticket_no
    async with db_session_factory() as session:
        assert (await session.scalars(select(Ticket.ticket_no))).all() == [first.ticket_no]


async def test_upgrade_preserves_existing_ticket(source, db_session_factory):
    uid, cid, _ = source
    legacy = "T20260701008"
    async with db_session_factory.begin() as session:
        await session.execute(text("DROP TABLE support_operations"))
        session.add(Ticket(ticket_no=legacy, conversation_id=cid, **TICKET))
    async with db_session_factory.begin() as session:
        await session.execute(text(Path("sql/support-actions.sql").read_text(encoding="utf-8")))
    op = await operations.issue(*source, "ticket_form", {})
    first = await operations.finish(uid, cid, op, "ticket_form", TICKET, True)
    assert first.ticket_no != legacy
    async with db_session_factory() as session:
        assert sorted(await session.scalars(select(Ticket.ticket_no))) == sorted([legacy, first.ticket_no])
        assert (await session.get(SupportOperation, op)).status == "SUCCEEDED"
