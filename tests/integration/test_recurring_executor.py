from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from marvin_pilot.errors import LivePreconditionError, PlanSemanticError
from marvin_pilot.executor import execute_apply
from marvin_pilot.history import HistoryStore
from marvin_pilot.plan_io import canonical_plan_bytes, parse_plan_bytes
from marvin_pilot.preflight import preflight_plan, recheck_operation
from marvin_pilot.prepare import SnapshotReader, parse_draft_bytes, prepare_draft
from marvin_pilot.reverter import execute_revert, preflight_revert, recheck_revert_operation

NOW_MS = 1_786_233_600_123
SERIES_UPDATE = "series-update"
SERIES_TRASH = "series-trash"


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        current = self.value
        self.value += timedelta(milliseconds=10)
        return current


class InMemoryMarvin:
    api_base_host = "https://marvin.test"

    def __init__(self, documents: dict[str, dict[str, Any]]) -> None:
        self.documents = copy.deepcopy(documents)

    def get_doc(self, item_id: str) -> dict[str, Any] | None:
        value = self.documents.get(item_id)
        return copy.deepcopy(value) if value is not None else None

    def get_labels(self) -> list[dict[str, Any]]:
        return []

    def check_connection(self) -> SimpleNamespace:
        return SimpleNamespace(account_user_id="123456", account_email="pilot@example.test")

    def update_doc(self, item_id: str, setters: list[dict[str, Any]]) -> dict[str, bool]:
        document = self.documents[item_id]
        for setter in setters:
            key = setter["key"]
            if key.startswith("fieldUpdates."):
                document.setdefault("fieldUpdates", {})[key.split(".", 1)[1]] = setter["val"]
            else:
                document[key] = setter["val"]
        document["_rev"] = "next-update"
        return {"ok": True}

    def create_doc(self, document: dict[str, Any]) -> dict[str, bool]:
        created = copy.deepcopy(document)
        created["_rev"] = "1-created"
        self.documents[document["_id"]] = created
        return {"ok": True}

    def delete_doc(self, item_id: str) -> dict[str, bool]:
        self.documents.pop(item_id)
        return {"ok": True}


PROJECT = "generated-preview-project"
PROJECT_SERIES = "project-series"


def project_documents(*, echo: bool = True) -> dict[str, dict[str, Any]]:
    source = occurrence(PROJECT, "2026-08-15") | {
        "db": "Categories",
        "type": "project",
        "title": "Daily review — draft",
        "echo": echo,
        "parentId": "root",
        "recurringTaskId": PROJECT_SERIES,
        "fieldUpdates": {"day": 100},
        "note": "Preserve me",
    }
    return {
        PROJECT: source,
        PROJECT_SERIES: {
            "_id": PROJECT_SERIES,
            "_rev": "1-project-series",
            "db": "RecurringTasks",
            "recurringType": "project",
            "type": "echo" if echo else "daily",
            "title": "Daily review",
        },
        "child": {
            "_id": "child",
            "db": "Tasks",
            "title": "Read the checklist",
            "parentId": PROJECT,
            "_rev": "1-child",
        },
        "other-instance": copy.deepcopy(source) | {"_id": "other-instance", "day": "2026-08-16"},
    }


def project_rename_draft():
    return {
        "draftVersion": 1,
        "expectedAccount": {"userId": "123456", "email": "pilot@example.test"},
        "summary": "Rename one generated project.",
        "operations": [
            {
                "operationId": "rename-project-occurrence",
                "action": "update",
                "target": {
                    "type": "project",
                    "id": PROJECT,
                    "recurrence": recurrence_ref(PROJECT_SERIES, "Daily review", "2026-08-15"),
                },
                "after": {"title": "Daily review — August 15"},
                "reason": "Preserve the series and rename only this copy.",
            }
        ],
    }


def prepare_project(documents, draft=None):
    draft = project_rename_draft() if draft is None else draft
    return prepare_draft(
        parse_draft_bytes(json.dumps(draft).encode()),
        SnapshotReader(list(documents.values())),
        now_ms=NOW_MS,
    )


@pytest.mark.parametrize("echo", [False, True])
def test_project_occurrence_rename_apply_and_revert_only_touch_title(tmp_path, echo):
    original = project_documents(echo=echo)
    plan = prepare_project(original)
    operation = plan.operations[0]
    assert operation.expectedUpdatedAt == 100
    assert operation.before.title == original[PROJECT]["title"]
    client = InMemoryMarvin(original)
    history = HistoryStore(tmp_path)
    applied = execute_apply(
        plan,
        canonical_plan_bytes(plan),
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW_MS,
    )
    recorded = applied.receipt.operations[0]
    assert recorded.recurrence.seriesId == PROJECT_SERIES
    assert recorded.beforeFields == {"title": {"present": True, "value": operation.before.title}}
    assert recorded.afterFields == {"title": {"present": True, "value": operation.after.title}}
    assert [setter["key"] for setter in recorded.request.payload["setters"]] == [
        "title",
        "fieldUpdates.title",
        "updatedAt",
    ]
    for identifier, document in original.items():
        if identifier == PROJECT:
            assert client.documents[identifier] == document | {
                "title": operation.after.title,
                "_rev": "next-update",
                "updatedAt": NOW_MS,
                "fieldUpdates": {"day": 100, "title": NOW_MS},
            }
        else:
            assert client.documents[identifier] == document

    reverted = execute_revert(
        applied.receipt,
        Path(applied.receipt_path),
        [],
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW_MS + 1,
    )
    assert reverted.receipt.status == "reverted"
    assert client.documents == original | {
        PROJECT: original[PROJECT]
        | {
            "_rev": "next-update",
            "updatedAt": NOW_MS + 1,
            "fieldUpdates": {"day": 100, "title": NOW_MS + 1},
        }
    }


@pytest.mark.parametrize(
    ("target", "field", "value", "message"),
    [
        (PROJECT, "day", "2026-08-16", "occurrence day is stale"),
        (PROJECT, "recurringTaskId", "other-series", "occurrence recurringTaskId is stale"),
        (PROJECT, "updatedAt", 101, "updatedAt is stale"),
        (PROJECT, "title", "Different title", "title is stale"),
        (PROJECT, "done", True, "not an open recurring project"),
        (PROJECT, "type", "category", "not an open recurring project"),
        (PROJECT, "recurring", False, "not an open recurring project"),
        (PROJECT, "echo", False, "incompatible project series"),
        (PROJECT, "calId", "linked-calendar", "calendar synchronization"),
        (PROJECT_SERIES, "title", "Different series title", "recurrence series title is stale"),
        (PROJECT_SERIES, "recurringType", "task", "incompatible project series"),
        (PROJECT_SERIES, "deletedAt", 100, "incompatible project series"),
        (PROJECT_SERIES, "_conflicts", ["2-other"], "incompatible project series"),
    ],
)
def test_project_occurrence_preflight_refuses_drift(target, field, value, message):
    original = project_documents()
    plan = prepare_project(original)
    client = InMemoryMarvin(original)
    client.documents[target][field] = value
    with pytest.raises(LivePreconditionError, match=message):
        preflight_plan(plan, client, now_ms=NOW_MS)


@pytest.mark.parametrize(
    ("target", "field", "value", "error"),
    [
        (PROJECT, "done", 1, "not an open recurring project"),
        (PROJECT, "_id", "other", "not an open recurring project"),
        (PROJECT, "_id", None, "not an open recurring project"),
        (PROJECT, "updatedAt", True, "not an open recurring project"),
        (PROJECT, "archived", True, "not an open recurring project"),
        (PROJECT_SERIES, "_id", "other", "incompatible project series"),
        (PROJECT_SERIES, "_id", None, "incompatible project series"),
        (PROJECT_SERIES, "archived", True, "incompatible project series"),
        (PROJECT, "echo", "false", "invalid echo flag"),
        (PROJECT_SERIES, "type", None, "incompatible project series"),
        (PROJECT_SERIES, "type", "unknown", "incompatible project series"),
        (PROJECT_SERIES, "type", ["daily"], "incompatible project series"),
    ],
)
def test_project_occurrence_rename_and_revert_refuse_malformed_identity(
    tmp_path, target, field, value, error
):
    original = project_documents(echo=target == PROJECT)
    plan = prepare_project(original)
    client = InMemoryMarvin(original)
    client.documents[target][field] = value
    with pytest.raises(LivePreconditionError, match=error):
        preflight_plan(plan, client, now_ms=NOW_MS)

    client = InMemoryMarvin(original)
    history = HistoryStore(tmp_path)
    applied = execute_apply(
        plan, canonical_plan_bytes(plan), client=client, history=history, approve=lambda _: True
    )
    client.documents[target][field] = value
    with pytest.raises(LivePreconditionError, match=error):
        preflight_revert(
            applied.receipt,
            Path(applied.receipt_path),
            [],
            client=client,
            history=history,
            now_ms=NOW_MS,
            strict_concurrency=True,
        )
    assert client.documents[PROJECT]["title"] == plan.operations[0].after.title


@pytest.mark.parametrize("undo", [False, True])
def test_project_changes_during_last_series_read(tmp_path, undo):
    docs = project_documents()
    plan = prepare_project(docs)
    client = InMemoryMarvin(docs)
    history = HistoryStore(tmp_path)
    if undo:
        result = execute_apply(
            plan, canonical_plan_bytes(plan), client=client, history=history, approve=lambda _: True
        )
        op = preflight_revert(
            result.receipt,
            Path(result.receipt_path),
            [],
            client=client,
            history=history,
            now_ms=NOW_MS,
            strict_concurrency=True,
        ).operations[0]
    else:
        op = preflight_plan(plan, client, now_ms=NOW_MS).operations[0]
    get = client.get_doc

    def racing_get(identifier):
        if identifier == PROJECT_SERIES:
            client.documents[PROJECT].update(done=True, updatedAt=101)
        return get(identifier)

    client.get_doc = racing_get
    with pytest.raises(LivePreconditionError, match="not an open recurring project"):
        (recheck_revert_operation if undo else recheck_operation)(
            op, client, strict_concurrency=True
        )


@pytest.mark.parametrize("write", ["note", "scheduledDate", "siblingOrder", "complete", "trash"])
def test_explicit_project_occurrence_disallows_other_writes(write):
    original = project_documents()
    draft = project_rename_draft()
    operation = draft["operations"][0]
    if write in {"complete", "trash"}:
        operation["action"] = write
        del operation["after"]
        if write == "complete":
            operation["completedAt"] = "2026-08-15T09:30:00-07:00"
    elif write == "siblingOrder":
        operation[write] = {"position": "last"}
    else:
        operation["after"][write] = "2026-08-16" if write == "scheduledDate" else "New note"
    with pytest.raises(PlanSemanticError, match="title-only update"):
        prepare_project(original, draft)


def test_project_occurrence_requires_declared_scope_and_timestamp_lock():
    original = project_documents()
    draft = project_rename_draft()
    del draft["operations"][0]["target"]["recurrence"]
    implicit_plan = prepare_project(original, draft)
    with pytest.raises(LivePreconditionError, match="generated recurring project"):
        preflight_plan(implicit_plan, InMemoryMarvin(original), now_ms=NOW_MS)

    del original[PROJECT]["updatedAt"]
    with pytest.raises(PlanSemanticError, match="expectedUpdatedAt"):
        prepare_project(original)


def test_project_occurrence_rechecks_identity_after_apply_and_revert_preflight(tmp_path):
    original = project_documents()
    plan = prepare_project(original)
    client = InMemoryMarvin(original)
    checked = preflight_plan(plan, client, now_ms=NOW_MS)
    client.documents[PROJECT_SERIES]["title"] = "Series changed during approval"
    with pytest.raises(LivePreconditionError, match="recurrence series title is stale"):
        recheck_operation(checked.operations[0], client, strict_concurrency=False)

    client = InMemoryMarvin(original)
    history = HistoryStore(tmp_path)
    applied = execute_apply(
        plan, canonical_plan_bytes(plan), client=client, history=history, approve=lambda _: True
    )
    revert = preflight_revert(
        applied.receipt,
        Path(applied.receipt_path),
        [],
        client=client,
        history=history,
        now_ms=NOW_MS,
        strict_concurrency=True,
    )
    client.documents[PROJECT]["day"] = "2026-08-16"
    with pytest.raises(LivePreconditionError, match="occurrence day is stale"):
        recheck_revert_operation(revert.operations[0], client, strict_concurrency=False)


def recurrence_ref(series_id: str, title: str, date: str) -> dict[str, str]:
    return {
        "scope": "occurrence",
        "seriesId": series_id,
        "seriesTitle": title,
        "scheduledDate": date,
    }


def occurrence(identifier: str, date: str) -> dict[str, Any]:
    return {
        "_id": identifier,
        "_rev": "1-occurrence",
        "db": "Tasks",
        "title": "Existing recurring fixture",
        "day": date,
        "done": False,
        "recurring": True,
        "recurringTaskId": SERIES_UPDATE,
        "updatedAt": 100,
    }


def documents() -> dict[str, dict[str, Any]]:
    return {
        SERIES_UPDATE: {
            "_id": SERIES_UPDATE,
            "_rev": "1-series",
            "db": "RecurringTasks",
            "recurringType": "task",
            "title": "Existing recurring fixture",
            "type": "daily",
            "repeatStart": "2026-08-15",
            "endDate": None,
            "deletedDates": ["2026-08-01"],
            "subtaskList": [],
            "updatedAt": 100,
        },
        SERIES_TRASH: {
            "_id": SERIES_TRASH,
            "_rev": "1-series-trash",
            "db": "RecurringTasks",
            "recurringType": "task",
            "title": "Redundant recurring fixture",
            "type": "weekly",
            "day": 1,
            "repeatStart": "2026-08-15",
            "endDate": None,
            "deletedDates": ["2026-08-08"],
            "updatedAt": 100,
        },
        "occurrence-update": occurrence("occurrence-update", "2026-08-15"),
        "occurrence-complete": occurrence("occurrence-complete", "2026-08-16"),
        "occurrence-trash": occurrence("occurrence-trash", "2026-08-17"),
    }


def plan_value() -> dict[str, Any]:
    new_id = "22222222-2222-4222-8222-222222222222"
    return {
        "schemaVersion": 1,
        "planId": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "createdAt": "2026-08-15T20:00:00-07:00",
        "summary": "Exercise recurring series and generated occurrence execution.",
        "operations": [
            {
                "operationId": "create-series",
                "action": "create",
                "target": {"type": "recurringTask", "id": new_id},
                "reason": "Create a disposable recurrence series.",
                "after": {
                    "title": "New recurring fixture",
                    "subtasks": [{"id": "step-a", "title": "First step"}],
                    "cadence": {
                        "type": "weekly",
                        "startDate": "2026-08-15",
                        "weekday": 6,
                        "endDate": "2026-08-29",
                    },
                },
            },
            {
                "operationId": "update-series",
                "action": "update",
                "target": {
                    "type": "recurringTask",
                    "id": SERIES_UPDATE,
                    "title": "Existing recurring fixture",
                },
                "reason": "Rename and add future subtask steps.",
                "before": {"title": "Existing recurring fixture", "subtasks": []},
                "after": {
                    "title": "Updated recurring fixture",
                    "subtasks": [
                        {"id": "step-1", "title": "Order"},
                        {"id": "step-2", "title": "Pick up"},
                    ],
                },
            },
            {
                "operationId": "update-occurrence",
                "action": "update",
                "target": {
                    "type": "task",
                    "id": "occurrence-update",
                    "title": "Existing recurring fixture",
                    "recurrence": recurrence_ref(
                        SERIES_UPDATE, "Updated recurring fixture", "2026-08-15"
                    ),
                },
                "reason": "Edit this occurrence only.",
                "dependsOnOperations": ["update-series"],
                "before": {"note": None},
                "after": {"note": "Occurrence-only note"},
            },
            {
                "operationId": "complete-occurrence",
                "action": "complete",
                "target": {
                    "type": "task",
                    "id": "occurrence-complete",
                    "title": "Existing recurring fixture",
                    "recurrence": recurrence_ref(
                        SERIES_UPDATE, "Updated recurring fixture", "2026-08-16"
                    ),
                },
                "reason": "Complete this historical occurrence only.",
                "dependsOnOperations": ["update-series"],
                "completedAt": "2026-08-15T09:00:00-07:00",
            },
            {
                "operationId": "trash-occurrence",
                "action": "trash",
                "target": {
                    "type": "task",
                    "id": "occurrence-trash",
                    "title": "Existing recurring fixture",
                    "recurrence": recurrence_ref(
                        SERIES_UPDATE, "Updated recurring fixture", "2026-08-17"
                    ),
                },
                "reason": "Trash one generated occurrence only.",
                "dependsOnOperations": ["update-series"],
            },
            {
                "operationId": "trash-series",
                "action": "trash",
                "target": {
                    "type": "recurringTask",
                    "id": SERIES_TRASH,
                    "title": "Redundant recurring fixture",
                },
                "reason": "Trash the entire redundant series.",
            },
        ],
    }


def test_recurring_crud_apply_receipts_and_reverse_revert(tmp_path: Path) -> None:
    raw = json.dumps(plan_value(), indent=2).encode()
    plan = parse_plan_bytes(raw)
    client = InMemoryMarvin(documents())
    clock = Clock()
    history = HistoryStore(tmp_path, now=clock)

    applied = execute_apply(
        plan,
        raw,
        client=client,
        history=history,
        approve=lambda _checked: True,
        now_ms=lambda: NOW_MS,
        wall_clock=clock,
    )

    new_id = plan.operations[0].target.id
    assert client.documents[new_id]["db"] == "RecurringTasks"
    assert client.documents[new_id]["type"] == "weekly"
    assert client.documents[SERIES_UPDATE]["title"] == "Updated recurring fixture"
    assert client.documents[SERIES_UPDATE]["subtaskList"] == [
        {"_id": "step-1", "title": "Order"},
        {"_id": "step-2", "title": "Pick up"},
    ]
    assert client.documents["occurrence-update"]["note"] == "Occurrence-only note"
    assert client.documents["occurrence-complete"]["done"] is True
    assert client.documents["occurrence-complete"]["day"] == "2026-08-15"
    assert "occurrence-trash" not in client.documents
    assert SERIES_TRASH not in client.documents
    assert client.documents[SERIES_UPDATE]["deletedDates"] == ["2026-08-01"]
    assert applied.receipt.operations[0].targetType == "recurringTask"
    assert applied.receipt.operations[2].recurrence is not None
    assert applied.receipt.operations[2].recurrence.scope == "occurrence"
    assert applied.receipt.operations[3].completionHistory.documentDayVerified is True

    reverted = execute_revert(
        applied.receipt,
        Path(applied.receipt_path),
        [],
        client=client,
        history=history,
        approve=lambda _checked: True,
        now_ms=lambda: NOW_MS + 60_000,
        wall_clock=clock,
    )

    assert reverted.receipt.status == "reverted"
    assert new_id not in client.documents
    assert client.documents[SERIES_UPDATE]["title"] == "Existing recurring fixture"
    assert client.documents[SERIES_UPDATE]["subtaskList"] == []
    assert client.documents["occurrence-update"]["note"] is None
    assert client.documents["occurrence-complete"]["done"] is False
    assert client.documents["occurrence-complete"]["day"] == "2026-08-16"
    assert client.documents["occurrence-trash"]["title"] == "Existing recurring fixture"
    assert "deletedAt" not in client.documents["occurrence-trash"]
    assert client.documents[SERIES_TRASH]["title"] == "Redundant recurring fixture"
    assert client.documents[SERIES_TRASH]["deletedDates"] == ["2026-08-08"]
    assert "deletedAt" not in client.documents[SERIES_TRASH]
