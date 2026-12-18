"""Persistence for built-in memories, always inside one partition.

Invariants this module upholds (and the tests check):

* Every read and write filters on ``user_email`` AND ``classification`` by exact
  equality. A memory outside the partition reads as "does not exist", with the
  same message as a missing id, so ids cannot be probed across partitions.
* The partition keys are written once, on insert, from the caller's partition,
  and no update path writes them.
* Cross-partition references are impossible: topics resolve inside the
  partition, and ``superseded_by`` must name a memory of the same partition.
* A disabled memory (the user's reversible switch) is invisible to every
  model-facing read (``for_model=True``).
* Concurrent edits do not silently overwrite each other: an update applies only
  if the revision it read is still current.
"""

from __future__ import annotations

import json
from typing import Iterator, List, Optional

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.orm import defer, undefer

from atlas.modules.chat_history.memory_models import (
    MemoryRecord,
    MemoryRevisionRecord,
    MemoryTopicMemberRecord,
    MemoryTopicRecord,
)

from .memory_partition import MemoryPartition
from .memory_policy import MemoryPolicyError, as_utc, iso, normalize_topic_list, utcnow
from .memory_search import candidate_terms, score_memory
from .memory_topics import resolve_topics, topic_names_by_memory

DEFAULT_MAX_PER_PARTITION = 5000
# Most candidates a relevance-ranked search scores (newest first).
RANKED_CANDIDATE_CAP = 500
# Memories an export holds in memory at once (bodies are up to 64 KB each).
EXPORT_BATCH_SIZE = 200
# Ids per IN list when deleting a whole partition.
DELETE_CHUNK_SIZE = 1000


def _in_partition(model, partition: MemoryPartition):
    return (
        model.user_email == partition.user_email,
        model.classification == partition.classification,
    )


def _like_term(column, term: str):
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return func.lower(column).like(f"%{escaped}%", escape="\\")


def _any_term_matches(partition: MemoryPartition, terms: List[str], full_scope: bool):
    """SQL filter: the memory's summary, a topic name or (full) body contains a term."""
    topic_hit = select(MemoryTopicMemberRecord.memory_id).join(
        MemoryTopicRecord, MemoryTopicRecord.id == MemoryTopicMemberRecord.topic_id
    ).where(
        *_in_partition(MemoryTopicMemberRecord, partition),
        *_in_partition(MemoryTopicRecord, partition),
        or_(*[_like_term(MemoryTopicRecord.name, t) for t in terms]),
    )
    clauses = [_like_term(MemoryRecord.summary, t) for t in terms]
    if full_scope:
        clauses += [_like_term(MemoryRecord.body, t) for t in terms]
    clauses.append(MemoryRecord.id.in_(topic_hit))
    return or_(*clauses)


def status_of(record: MemoryRecord, now) -> str:
    if record.invalidated_at is not None:
        return "superseded" if record.superseded_by_id else "invalidated"
    expires = as_utc(record.expires_at)
    if expires is not None and expires <= now:
        return "expired"
    return "active"


class MemoryNotFound(MemoryPolicyError):
    """No such memory in this partition (also what another partition's id reads as)."""


def not_found(memory_id: str) -> MemoryPolicyError:
    return MemoryNotFound(
        f"memory {memory_id} does not exist; use atlas_memory_search to find ids"
    )


class MemoryConflict(MemoryPolicyError):
    """The memory changed after it was read; re-read and retry."""


class MemoryRepository:
    """Memory rows and their revisions for one partition at a time."""

    def __init__(self, session_factory, max_per_partition: int = DEFAULT_MAX_PER_PARTITION):
        self._session_factory = session_factory
        self.max_per_partition = max_per_partition

    # -- helpers -------------------------------------------------------------

    def _get(self, session, partition: MemoryPartition, memory_id: str, for_model: bool):
        if not isinstance(memory_id, str) or not memory_id:
            raise not_found(str(memory_id))
        query = session.query(MemoryRecord).filter(
            *_in_partition(MemoryRecord, partition), MemoryRecord.id == memory_id
        )
        if for_model:
            query = query.filter(MemoryRecord.disabled_at.is_(None))
        record = query.first()
        if record is None:
            raise not_found(memory_id)
        return record

    @staticmethod
    def _record_revision(session, record: MemoryRecord, kind: str, actor: str, note, topics, now):
        session.add(MemoryRevisionRecord(
            memory_id=record.id,
            user_email=record.user_email,
            classification=record.classification,
            revision=record.revision,
            change_kind=kind,
            actor=actor,
            note=note,
            summary=record.summary,
            body=record.body,
            expires_at=record.expires_at,
            topics_json=json.dumps(sorted(topics)),
            changed_at=now,
        ))

    @staticmethod
    def _set_topics(session, record: MemoryRecord, topic_rows) -> None:
        session.query(MemoryTopicMemberRecord).filter(
            MemoryTopicMemberRecord.memory_id == record.id,
            MemoryTopicMemberRecord.user_email == record.user_email,
            MemoryTopicMemberRecord.classification == record.classification,
        ).delete(synchronize_session=False)
        for topic in topic_rows:
            session.add(MemoryTopicMemberRecord(
                memory_id=record.id,
                topic_id=topic.id,
                user_email=record.user_email,
                classification=record.classification,
            ))

    @staticmethod
    def _bump(
        session, record: MemoryRecord, expected_revision: int, values: dict, for_model: bool
    ) -> None:
        """Apply ``values`` only if the row is still at ``expected_revision``.

        For the model the row must also still be enabled: disabling does not
        bump the revision (the content is unchanged), so without this a memory
        the user disabled between the model's read and its write would still
        take the write.
        """
        values = dict(values, revision=expected_revision + 1)
        conditions = [
            MemoryRecord.id == record.id,
            MemoryRecord.user_email == record.user_email,
            MemoryRecord.classification == record.classification,
            MemoryRecord.revision == expected_revision,
        ]
        if for_model:
            conditions.append(MemoryRecord.disabled_at.is_(None))
        # RETURNING rather than rowcount: DuckDB reports -1 for UPDATE.
        updated = session.execute(
            update(MemoryRecord)
            .where(*conditions)
            .values(**values)
            .returning(MemoryRecord.id)
        ).fetchall()
        if len(updated) != 1:
            if for_model:
                # Disabled meanwhile, or changed: either way the model sees
                # what a fresh read would show it, never that it was disabled.
                raise MemoryConflict(
                    f"memory {record.id} changed or is no longer available; "
                    "search or read again before retrying"
                )
            raise MemoryConflict(
                f"memory {record.id} changed since it was read; read it again and retry"
            )
        session.flush()
        session.refresh(record)

    @staticmethod
    def _lock_partition_quota(session, partition: MemoryPartition) -> None:
        """Serialize quota checks and inserts for one partition until commit.

        Without this, two writers (tool calls or requests, on any replica) can
        both count below ``max_per_partition`` and both insert. On PostgreSQL a
        transaction-scoped advisory lock keyed by the partition makes the count
        and the insert one step; it is released at commit or rollback. A hash
        collision between partitions only serializes them, never mixes data.
        DuckDB is single-process development storage and needs no lock.
        """
        if session.get_bind().dialect.name != "postgresql":
            return
        key = f"atlas-memory-quota\x1f{partition.user_email}\x1f{partition.classification}"
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})

    @staticmethod
    def _lock_successor(
        session, partition: MemoryPartition, successor_id: str, for_model: bool
    ) -> None:
        """Row-lock the successor until commit, refusing if it is gone or retired.

        A concurrent hard delete removes the memory row before clearing inbound
        ``superseded_by_id`` references, so either it waits for this commit and
        then clears the new reference, or it wins and this lock finds no row.
        """
        locked = session.execute(
            update(MemoryRecord)
            .where(
                *_in_partition(MemoryRecord, partition),
                MemoryRecord.id == successor_id,
                MemoryRecord.invalidated_at.is_(None),
                *((MemoryRecord.disabled_at.is_(None),) if for_model else ()),
            )
            .values(revision=MemoryRecord.revision)
            .returning(MemoryRecord.id)
        ).fetchall()
        if len(locked) != 1:
            raise MemoryNotFound(
                f"superseded_by memory {successor_id} was deleted, retired or disabled meanwhile"
            )

    def _to_dict(self, record: MemoryRecord, topics: List[str], now, full: bool) -> dict:
        out = {
            "id": record.id,
            "status": status_of(record, now),
            "summary": record.summary,
            "topics": topics,
            "confidence": record.confidence,
            "created_at": iso(record.created_at),
            "updated_at": iso(record.updated_at),
            "expires_at": iso(record.expires_at),
            "revision": record.revision,
            "disabled": record.disabled_at is not None,
        }
        if record.invalidated_at is not None:
            out["invalidated_at"] = iso(record.invalidated_at)
            out["invalidation_reason"] = record.invalidation_reason
            out["superseded_by"] = record.superseded_by_id
        if full:
            out["body"] = record.body
        return out

    def _read(self, session, partition, record, now, include_history: bool) -> dict:
        topics = topic_names_by_memory(session, partition, [record.id])[record.id]
        out = self._to_dict(record, topics, now, full=True)
        if include_history:
            # The history log never returns revision bodies (each up to
            # 64 KB, kept for every edit), so they are not loaded.
            revisions = (
                session.query(MemoryRevisionRecord)
                .options(defer(MemoryRevisionRecord.body))
                .filter(
                    *_in_partition(MemoryRevisionRecord, partition),
                    MemoryRevisionRecord.memory_id == record.id,
                )
                .order_by(MemoryRevisionRecord.revision)
                .all()
            )
            out["history"] = [
                {
                    "revision": r.revision,
                    "change_kind": r.change_kind,
                    "actor": r.actor,
                    "note": r.note,
                    "summary": r.summary,
                    "expires_at": iso(r.expires_at),
                    "topics": json.loads(r.topics_json or "[]"),
                    "changed_at": iso(r.changed_at),
                }
                for r in revisions
            ]
        return out

    # -- reads ---------------------------------------------------------------

    def count(self, partition: MemoryPartition) -> int:
        with self._session_factory() as session:
            return int(
                session.query(func.count(MemoryRecord.id))
                .filter(*_in_partition(MemoryRecord, partition))
                .scalar()
                or 0
            )

    def read(self, partition, memory_id, *, for_model=True, include_history=False) -> dict:
        now = utcnow()
        with self._session_factory() as session:
            record = self._get(session, partition, memory_id, for_model)
            return self._read(session, partition, record, now, include_history)

    def search(
        self,
        partition: MemoryPartition,
        query: Optional[str] = None,
        topics: Optional[List[str]] = None,
        *,
        include_expired: bool = False,
        include_invalidated: bool = False,
        include_disabled: bool = False,
        scope: str = "summary",
        limit: int = 20,
    ) -> dict:
        if scope not in ("summary", "full"):
            raise MemoryPolicyError("scope must be 'summary' or 'full'")
        limit = max(1, min(int(limit or 20), 200))
        now = utcnow()
        wanted_topics = normalize_topic_list(topics)
        with self._session_factory() as session:
            rows = session.query(MemoryRecord).filter(*_in_partition(MemoryRecord, partition))
            if not include_disabled:
                rows = rows.filter(MemoryRecord.disabled_at.is_(None))
            if not include_invalidated:
                rows = rows.filter(MemoryRecord.invalidated_at.is_(None))
            if not include_expired:
                rows = rows.filter(
                    (MemoryRecord.expires_at.is_(None)) | (MemoryRecord.expires_at > now)
                )
            if wanted_topics:
                rows = rows.filter(MemoryRecord.id.in_(
                    select(MemoryTopicMemberRecord.memory_id)
                    .join(MemoryTopicRecord, MemoryTopicRecord.id == MemoryTopicMemberRecord.topic_id)
                    .where(
                        *_in_partition(MemoryTopicMemberRecord, partition),
                        *_in_partition(MemoryTopicRecord, partition),
                        MemoryTopicRecord.name.in_(wanted_topics),
                    )
                ))
            full_scope = scope == "full"
            ranked = bool(query and query.strip())
            if not (full_scope and ranked):
                # Results never carry the body; only a full-scope ranked search
                # reads it (to score). Otherwise -- including the Memory tab's
                # unfiltered listing -- leave the (up to 64 KB) bodies in the
                # database.
                rows = rows.options(defer(MemoryRecord.body))
            terms = candidate_terms(query) if ranked else None
            if terms:
                # Only rows that could score above zero are candidates: every
                # term that scores is a substring of the summary, of a topic
                # name or (full scope only) of the body, so this filter never
                # drops a match. The cap below bounds what is left.
                rows = rows.filter(_any_term_matches(partition, terms, full_scope))
            rows = rows.order_by(MemoryRecord.updated_at.desc(), MemoryRecord.id)
            # Recency needs only one row past the limit (to report truncation);
            # relevance ranks at most RANKED_CANDIDATE_CAP of the newest
            # candidates, and says so through `truncated` when there were more.
            cap = RANKED_CANDIDATE_CAP if ranked else limit
            # A query of only stopwords cannot match anything.
            records = [] if terms == [] else rows.limit(cap + 1).all()
            capped = ranked and len(records) > cap
            records = records[:cap] if ranked else records
            names = topic_names_by_memory(session, partition, [r.id for r in records])
            ranking = "recency"
            if ranked:
                ranking = "relevance"
                scored = []
                for index, record in enumerate(records):
                    score = score_memory(
                        query,
                        record.summary,
                        names.get(record.id, []),
                        # Never touch the deferred column in summary scope:
                        # reading it would load each body one query at a time.
                        record.body if full_scope else "",
                        scope,
                    )
                    if score > 0:
                        scored.append((-score, index, record))
                scored.sort(key=lambda item: (item[0], item[1]))
                records = [item[2] for item in scored]
            truncated = len(records) > limit or capped
            results = [
                self._to_dict(r, names.get(r.id, []), now, full=False) for r in records[:limit]
            ]
        return {"query": query or None, "results": results, "truncated": truncated, "ranking": ranking}

    def export(self, partition: MemoryPartition) -> List[dict]:
        return list(self.iter_export(partition))

    def iter_export(
        self, partition: MemoryPartition, batch_size: int = EXPORT_BATCH_SIZE
    ) -> Iterator[dict]:
        """One partition's memories, oldest first, with bodies, in bounded batches.

        Each batch is a short session reading at most ``batch_size`` rows
        (bodies loaded in the same query), paged by ``(created_at, id)``, so
        memory use is bounded by the batch rather than the partition. Rows
        written while an export runs may or may not appear in it.
        """
        after = None
        while True:
            now = utcnow()
            with self._session_factory() as session:
                rows = (
                    session.query(MemoryRecord)
                    .options(undefer(MemoryRecord.body))
                    .filter(*_in_partition(MemoryRecord, partition))
                )
                if after is not None:
                    created, last_id = after
                    rows = rows.filter(or_(
                        MemoryRecord.created_at > created,
                        and_(MemoryRecord.created_at == created, MemoryRecord.id > last_id),
                    ))
                records = (
                    rows.order_by(MemoryRecord.created_at, MemoryRecord.id).limit(batch_size).all()
                )
                if not records:
                    return
                names = topic_names_by_memory(session, partition, [r.id for r in records])
                batch = [self._to_dict(r, names.get(r.id, []), now, full=True) for r in records]
                after = (records[-1].created_at, records[-1].id)
            yield from batch
            if len(records) < batch_size:
                return

    # -- writes --------------------------------------------------------------

    def write(
        self,
        partition: MemoryPartition,
        *,
        summary: str,
        body: str,
        topics: List[str],
        expires_at,
        confidence: str,
        actor: str,
        source_conversation_id: Optional[str] = None,
    ) -> dict:
        """Insert a validated memory. Callers validate fields first."""
        now = utcnow()
        with self._session_factory() as session:
            self._lock_partition_quota(session, partition)
            existing = (
                session.query(func.count(MemoryRecord.id))
                .filter(*_in_partition(MemoryRecord, partition))
                .scalar()
                or 0
            )
            if existing >= self.max_per_partition:
                raise MemoryPolicyError(
                    f"memory is full ({self.max_per_partition} memories at this level, retired "
                    "ones included); ask the user to delete memories they no longer need "
                    "in the Memory tab"
                )
            topic_rows = resolve_topics(session, partition, topics)
            record = MemoryRecord(
                user_email=partition.user_email,
                classification=partition.classification,
                summary=summary,
                body=body,
                confidence=confidence,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
                revision=1,
                source_conversation_id=source_conversation_id,
            )
            session.add(record)
            session.flush()
            self._set_topics(session, record, topic_rows)
            self._record_revision(session, record, "create", actor, None, topics, now)
            session.commit()
            return self._read(session, partition, record, now, include_history=False)

    def update(
        self,
        partition: MemoryPartition,
        memory_id: str,
        *,
        change_kind: str,
        actor: str,
        for_model: bool,
        summary: Optional[str] = None,
        body: Optional[str] = None,
        topics: Optional[List[str]] = None,
        expires_at=None,
        set_expiry: bool = False,
        confidence: Optional[str] = None,
        note: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> dict:
        """Apply already-validated field changes to a writable memory."""
        now = utcnow()
        with self._session_factory() as session:
            record = self._get(session, partition, memory_id, for_model)
            if record.invalidated_at is not None:
                raise MemoryPolicyError(
                    f"memory {memory_id} was invalidated ({record.invalidation_reason}); "
                    "invalidated memories are frozen. Write a new memory instead."
                )
            if expected_revision is not None and expected_revision != record.revision:
                raise MemoryConflict(
                    f"memory {memory_id} changed since it was read; read it again and retry"
                )
            values = {"updated_at": now}
            if summary is not None:
                values["summary"] = summary
            if body is not None:
                values["body"] = body
            if set_expiry:
                values["expires_at"] = expires_at
            if confidence is not None:
                values["confidence"] = confidence
            topic_rows = resolve_topics(session, partition, topics) if topics is not None else None
            self._bump(session, record, record.revision, values, for_model)
            if topic_rows is not None:
                self._set_topics(session, record, topic_rows)
            current = topics if topics is not None else (
                topic_names_by_memory(session, partition, [record.id])[record.id]
            )
            self._record_revision(session, record, change_kind, actor, note, current, now)
            session.commit()
            return self._read(session, partition, record, now, include_history=False)

    def invalidate(
        self, partition, memory_id, *, reason: str, superseded_by: Optional[str], actor: str,
        for_model: bool,
    ) -> dict:
        now = utcnow()
        with self._session_factory() as session:
            record = self._get(session, partition, memory_id, for_model)
            if record.invalidated_at is not None:
                raise MemoryPolicyError(
                    f"memory {memory_id} is already invalidated ({record.invalidation_reason})"
                )
            if superseded_by is not None:
                if superseded_by == memory_id:
                    raise MemoryPolicyError("a memory cannot supersede itself")
                successor = self._get(session, partition, superseded_by, for_model)
                if successor.invalidated_at is not None:
                    raise MemoryPolicyError(
                        f"superseded_by memory {superseded_by} is itself invalidated"
                    )
                self._lock_successor(session, partition, successor.id, for_model)
            self._bump(session, record, record.revision, {
                "invalidated_at": now,
                "invalidation_reason": reason,
                "superseded_by_id": superseded_by,
                "updated_at": now,
            }, for_model)
            topics = topic_names_by_memory(session, partition, [record.id])[record.id]
            self._record_revision(session, record, "invalidate", actor, reason, topics, now)
            session.commit()
            return self._read(session, partition, record, now, include_history=False)

    def set_disabled(self, partition, memory_id, disabled: bool) -> dict:
        """The user's reversible switch; no revision bump (content is unchanged)."""
        now = utcnow()
        with self._session_factory() as session:
            record = self._get(session, partition, memory_id, for_model=False)
            record.disabled_at = now if disabled else None
            session.commit()
            return self._read(session, partition, record, now, include_history=False)

    def delete(self, partition: MemoryPartition, memory_id: str) -> bool:
        """Hard delete (user only): the memory, its memberships and its revisions.

        Another memory that named this one as its successor keeps its
        invalidation but loses the dangling pointer.
        """
        with self._session_factory() as session:
            try:
                record = self._get(session, partition, memory_id, for_model=False)
            except MemoryPolicyError:
                return False
            self._delete_rows(session, partition, [record.id])
            session.commit()
        return True

    def delete_partition(self, partition: MemoryPartition) -> int:
        with self._session_factory() as session:
            ids = [
                row[0]
                for row in session.query(MemoryRecord.id)
                .filter(*_in_partition(MemoryRecord, partition))
                .all()
            ]
            # In chunks: one IN list over a whole partition could pass the
            # driver's bind-parameter limit (65535 on PostgreSQL). Still one
            # transaction, so the partition is emptied all or nothing.
            for start in range(0, len(ids), DELETE_CHUNK_SIZE):
                self._delete_rows(session, partition, ids[start:start + DELETE_CHUNK_SIZE])
            session.commit()
        return len(ids)

    @staticmethod
    def _delete_rows(session, partition: MemoryPartition, ids: List[str]) -> None:
        if not ids:
            return
        # The memory rows go first: deleting them takes the row locks an
        # edit's ``UPDATE ... WHERE revision = :expected`` needs, so a
        # concurrent edit either commits before (and its new revision row is
        # removed below) or finds the row gone and conflicts. Deleting
        # children first would let an edit add a revision that outlives it.
        for model, column in (
            (MemoryRecord, MemoryRecord.id),
            (MemoryTopicMemberRecord, MemoryTopicMemberRecord.memory_id),
            (MemoryRevisionRecord, MemoryRevisionRecord.memory_id),
        ):
            session.query(model).filter(
                *_in_partition(model, partition), column.in_(ids)
            ).delete(synchronize_session=False)
        session.query(MemoryRecord).filter(
            *_in_partition(MemoryRecord, partition), MemoryRecord.superseded_by_id.in_(ids)
        ).update({"superseded_by_id": None}, synchronize_session=False)
