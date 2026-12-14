"""原子追加政策版本并切换唯一的生效指针。"""
import hashlib
import json
from copy import deepcopy

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import PolicySnapshot, validate_document
from app.db import base
from app.db.models import PolicyHead, PolicyRelease
from app.kb.sources import KB_DIR


class PolicyUnavailable(RuntimeError):
    pass


class PolicyConflict(RuntimeError):
    pass


def _digest(document: dict) -> str:
    raw = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def current(session: AsyncSession) -> PolicySnapshot:
    stmt = (select(PolicyRelease.version, PolicyRelease.digest, PolicyRelease.document)
            .join(PolicyHead).where(PolicyHead.id == 1))
    row = (await session.execute(stmt)).one_or_none()
    if row is None or row.digest != _digest(row.document):
        raise PolicyUnavailable("无可验证的已发布政策")
    return PolicySnapshot(row.version, row.document["clauses"])


async def publish(document: dict, expected: int | None) -> int:
    document = deepcopy(document)
    validate_document(document, KB_DIR)
    digest = _digest(document)
    async with base.async_session.begin() as session:
        head = (await session.execute(
            select(PolicyHead.version, PolicyRelease.digest).join(PolicyRelease).where(PolicyHead.id == 1)
        )).one_or_none()
        if (head.version if head else None) != expected:
            raise PolicyConflict("政策版本已变化，请重读后发布")
        if head and head.digest == digest:
            return head.version

        # 同一旧版本的竞争者必须先争取同一个新主键，首次发布也适用。
        version = 1 if expected is None else expected + 1
        session.add(PolicyRelease(version=version, digest=digest, document=document))
        try:
            await session.flush()
        except IntegrityError as exc:
            if exc.orig.args[0] == 1062 or "UNIQUE constraint failed: policy_releases.version" in str(exc.orig):
                raise PolicyConflict("已有其他发布，请重读后重试") from exc
            raise
        if expected is None:
            session.add(PolicyHead(id=1, version=version))
        else:
            result = await session.execute(
                update(PolicyHead).where(PolicyHead.id == 1, PolicyHead.version == expected)
                .values(version=version)
            )
            if result.rowcount != 1:
                raise PolicyConflict("更新政策指针失败，请重读后重试")
        return version
