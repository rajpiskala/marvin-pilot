from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from marvin_pilot.compiler import compile_operation
from marvin_pilot.errors import LivePreconditionError, PlanSemanticError, PlanSyntaxError
from marvin_pilot.field_registry import (
    compile_fields_for_target,
    live_field_matches,
    recurring_task_field_matches,
)
from marvin_pilot.plan_io import canonical_plan_bytes, parse_plan_bytes
from marvin_pilot.prepare import SnapshotReader, parse_draft_bytes, prepare_draft, rebase_plan_live
from marvin_pilot.visualizer import build_plan_view

NOW_MS = 1_788_550_400_000


@pytest.mark.parametrize("sentinel", ["root", "unassigned"])
def test_prepare_root_sentinel_matches_an_empty_display_path(sentinel):
    value = {
        "draftVersion": 1,
        "expectedAccount": {"userId": "123456", "email": "pilot@example.com"},
        "summary": "Create a root category.",
        "operations": [
            {
                "operationId": "create-root-category",
                "action": "create",
                "target": {"type": "category", "id": "1ac13fba-592e-40c7-9d78-d7188b907aaf"},
                "after": {"title": "Synthetic root", "parent": {"id": sentinel}},
                "reason": "Root containers have no ancestor path.",
            }
        ],
    }
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader([]), now_ms=NOW_MS
    )
    assert plan.operations[0].display.afterPath == []


class AccountReader:
    def check_connection(self):
        return SimpleNamespace(account_user_id="123456", account_email="pilot@example.com")


def occurrence_draft_and_documents():
    value = {
        "draftVersion": 1,
        "summary": "Complete one generated occurrence.",
        "expectedAccount": {"userId": "123456", "email": "pilot@example.com"},
        "operations": [
            {
                "operationId": "complete-one",
                "action": "complete",
                "target": {"type": "task", "id": "2026-08-01_series"},
                "completedAt": "2026-09-04T12:00:00-07:00",
                "reason": "Backfill this exact selected instance.",
            }
        ],
    }
    docs = [
        {
            "_id": "2026-08-01_series",
            "db": "Tasks",
            "title": "Synthetic occurrence",
            "recurring": True,
            "recurringTaskId": "series",
            "day": "2026-09-04",
            "updatedAt": 42,
        },
        {
            "_id": "series",
            "db": "RecurringTasks",
            "recurringType": "task",
            "title": "Synthetic series",
            "type": "daily",
        },
    ]
    return value, docs


def test_prepare_occurrence_uses_live_day_not_id_prefix():
    from marvin_pilot.preflight import preflight_plan

    value, docs = occurrence_draft_and_documents()
    reader = SnapshotReader(docs)
    plan = prepare_draft(parse_draft_bytes(json.dumps(value).encode()), reader, now_ms=NOW_MS)
    recurrence = plan.operations[0].target.recurrence
    assert recurrence.seriesId == "series" and recurrence.seriesTitle == "Synthetic series"
    assert recurrence.scheduledDate == "2026-09-04"
    assert (
        json.loads(canonical_plan_bytes(plan))["operations"][0]["target"]["recurrence"]["scope"]
        == "occurrence"
    )

    class VerifiedReader(AccountReader):
        def get_doc(self, identifier):
            return next((deepcopy(d) for d in docs if d["_id"] == identifier), None)

    assert len(preflight_plan(plan, VerifiedReader(), now_ms=NOW_MS).operations) == 1


@pytest.mark.parametrize("missing", ["day", "series", "recurring", "series-title"])
def test_prepare_never_invents_incomplete_occurrence_identity(missing):
    value, docs = occurrence_draft_and_documents()
    if missing == "day":
        docs[0]["day"] = "unassigned"
    elif missing == "recurring":
        docs[0]["recurring"] = False
    elif missing == "series-title":
        docs[1]["title"] = ""
    else:
        docs = docs[:1]
    with pytest.raises(LivePreconditionError, match="cannot prepare recurring occurrence"):
        prepare_draft(
            parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(docs), now_ms=NOW_MS
        )


def test_prepare_preserves_explicit_identity_so_stale_values_are_not_silently_repaired():
    value, docs = occurrence_draft_and_documents()
    value["operations"][0]["target"]["recurrence"] = {
        "seriesId": "series",
        "seriesTitle": "Old series title",
        "scheduledDate": "2026-08-01",
    }
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(docs), now_ms=NOW_MS
    )
    assert plan.operations[0].target.recurrence.seriesTitle == "Old series title"
    assert plan.operations[0].target.recurrence.scheduledDate == "2026-08-01"


def test_auto_identity_does_not_bypass_echo_guard():
    from marvin_pilot.preflight import preflight_plan

    value, docs = occurrence_draft_and_documents()
    docs[0]["echo"] = True
    docs[1]["type"] = "echo"
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(docs), now_ms=NOW_MS
    )

    class VerifiedReader(AccountReader):
        def get_doc(self, identifier):
            return next((deepcopy(d) for d in docs if d["_id"] == identifier), None)

    with pytest.raises(LivePreconditionError, match="recurrence/echo"):
        preflight_plan(plan, VerifiedReader(), now_ms=NOW_MS)


def draft_value() -> dict:
    return {
        "draftVersion": 1,
        "expectedAccount": {"userId": "123456", "email": "pilot@example.com"},
        "summary": "Move one task and create its follow-up.",
        "operations": [
            {
                "operationId": "move-task",
                "action": "update",
                "target": {"type": "task", "id": "task-1"},
                "after": {"parent": {"id": "project-2"}},
                "reason": "Put the task with its actual outcome.",
            },
            {
                "operationId": "create-follow-up",
                "action": "create",
                "target": {"type": "task"},
                "after": {"title": "Confirm the result", "parent": {"id": "project-2"}},
                "reason": "Make the verification explicit.",
            },
        ],
    }


def documents() -> list[dict]:
    return [
        {
            "_id": "work",
            "db": "Categories",
            "type": "category",
            "title": "Work",
            "parentId": "root",
        },
        {
            "_id": "project-1",
            "db": "Categories",
            "type": "project",
            "title": "Old project",
            "parentId": "work",
        },
        {
            "_id": "project-2",
            "db": "Categories",
            "type": "project",
            "title": "New project",
            "parentId": "work",
        },
        {
            "_id": "task-1",
            "db": "Tasks",
            "title": "Do the work",
            "parentId": "project-1",
            "updatedAt": 42,
        },
    ]


@pytest.mark.parametrize("action", ["complete", "update"])
def test_existing_checklist_is_ordered_preview_context_and_not_a_write(action: str) -> None:
    source = documents()
    task = source[-1]
    task["subtasks"] = {
        "check": {"_id": "check", "title": "Verify the change", "rank": 20, "done": False},
        "save": {"_id": "save", "title": "Save the baseline", "rank": 10, "done": True},
    }
    draft = draft_value()
    edited = draft["operations"][0]
    draft["operations"] = [edited]
    edited["action"] = action
    if action == "complete":
        del edited["after"]
        edited["completedAt"] = "2026-09-03T09:00:00-07:00"
    else:
        edited["after"] = {"title": "Verify the deployment"}
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(draft).encode()), SnapshotReader(source), now_ms=NOW_MS
    )
    operation = plan.operations[0]
    assert [(item.id, item.done) for item in operation.display.existingSubtasks] == [
        ("save", True),
        ("check", False),
    ]
    rendered = build_plan_view(plan).operations[0]
    for card in (rendered.before, rendered.after):
        assert card.subtasks_read_only
        assert [(row.title, row.done) for row in card.subtasks] == [
            ("Save the baseline", True),
            ("Verify the change", False),
        ]
    assert "subtasks" not in {entry.field for entry in rendered.diffs}
    compiled = compile_operation(operation, task, NOW_MS)
    assert "subtasks" not in compiled.desired_fields
    assert compiled == compile_operation(
        operation.model_copy(update={"display": None}), task, NOW_MS
    )

    task["subtasks"]["check"]["done"] = True
    rebased = rebase_plan_live(
        plan, SnapshotReader(source), account_reader=AccountReader(), now_ms=NOW_MS + 1
    )
    assert all(item.done for item in rebased.operations[0].display.existingSubtasks)


def test_subtask_edit_keeps_real_diff_instead_of_read_only_checklist() -> None:
    source = documents()
    source[-1]["subtasks"] = {
        "save": {"_id": "save", "title": "Save the baseline", "rank": 10, "done": False},
    }
    draft = draft_value()
    draft["operations"] = [draft["operations"][0]]
    draft["operations"][0]["after"] = {
        "subtasks": [{"id": "save", "title": "Save the baseline", "done": True}],
    }
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(draft).encode()), SnapshotReader(source), now_ms=NOW_MS
    )
    operation = plan.operations[0]
    assert operation.display.existingSubtasks is None
    rendered = build_plan_view(plan).operations[0]
    assert not rendered.after.subtasks_read_only
    assert rendered.after.subtasks[0].done
    assert "subtasks" in {entry.field for entry in rendered.diffs}
    assert "subtasks" in compile_operation(operation, source[-1], NOW_MS).desired_fields


def test_prepare_fills_identity_before_lock_uuid_and_paths() -> None:
    draft = parse_draft_bytes(json.dumps(draft_value()).encode())
    plan = prepare_draft(draft, SnapshotReader(documents()), now_ms=NOW_MS)

    move, create = plan.operations
    assert plan.expectedAccount.userId == "123456"
    assert move.target.title == "Do the work"
    assert move.expectedUpdatedAt == 42
    assert move.before.parent.id == "project-1"
    assert [node.title for node in move.display.beforePath] == ["Work", "Old project"]
    assert [node.title for node in move.display.afterPath] == ["Work", "New project"]
    assert create.target.id
    assert [node.title for node in create.display.afterPath] == ["Work", "New project"]


def test_prepare_and_rebase_use_plan_boundaries_when_ancestor_moves_and_renames() -> None:
    source = documents()
    source.extend(
        [
            {"_id": "archive", "db": "Categories", "type": "category", "title": "Archive"},
            {
                "_id": "nested",
                "db": "Categories",
                "type": "project",
                "title": "Notes",
                "parentId": "project-1",
            },
            {
                "_id": "task-2",
                "db": "Tasks",
                "title": "Review notes",
                "parentId": "project-1",
                "updatedAt": 43,
            },
        ]
    )
    source[3]["parentId"] = "nested"
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "edit-early",
            "action": "update",
            "target": {"type": "task", "id": "task-1"},
            "reason": "Clarify the next action.",
            "after": {"title": "Finish the work"},
        },
        {
            "operationId": "relocate-project",
            "action": "update",
            "target": {"type": "project", "id": "project-1"},
            "reason": "File the archived work in its new home.",
            "after": {"title": "Archived project", "parent": {"id": "archive"}},
        },
        {
            "operationId": "edit-late",
            "action": "update",
            "target": {"type": "task", "id": "task-2"},
            "reason": "Clarify the verification.",
            "after": {"title": "Verify the results"},
        },
    ]
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(source), now_ms=NOW_MS
    )
    refreshed = rebase_plan_live(
        plan, SnapshotReader(source), account_reader=AccountReader(), now_ms=NOW_MS + 1000
    )
    for candidate in (plan, refreshed):
        early, project, late = candidate.operations
        assert [n.title for n in early.display.beforePath] == ["Work", "Old project", "Notes"]
        assert [n.title for n in early.display.afterPath] == [
            "Archive",
            "Archived project",
            "Notes",
        ]
        assert [n.title for n in project.display.beforePath] == ["Work"]
        assert [n.title for n in project.display.afterPath] == ["Archive"]
        assert [n.title for n in late.display.beforePath] == ["Work", "Old project"]
        assert [n.title for n in late.display.afterPath] == ["Archive", "Archived project"]
        assert early.expectedUpdatedAt == 42 and late.expectedUpdatedAt == 43
        assert "parent" not in early.after.model_fields_set | late.after.model_fields_set


@pytest.mark.parametrize("target_type", ["task", "project"])
@pytest.mark.parametrize("live", [False, True])
def test_prepare_and_refresh_chain_lock_only_initial_state(target_type: str, live: bool) -> None:
    source = documents()
    identifier = "task-1" if target_type == "task" else "project-1"
    original = next(item for item in source if item["_id"] == identifier)
    original.update(updatedAt=42, done=False, day="2026-09-01")

    class Reader(AccountReader):
        def get_doc(self, item_id):
            return deepcopy(next((item for item in source if item["_id"] == item_id), None))

    def snapshot():
        return SnapshotReader(source, live=Reader() if live else None)

    value = draft_value()
    value["operations"] = [
        {
            "operationId": "rename-item",
            "action": "update",
            "target": {"type": target_type, "id": identifier},
            "after": {"title": "Final outcome"},
            "reason": "Use the final title.",
        },
        {
            "operationId": "complete-item",
            "action": "complete",
            "target": {"type": target_type, "id": identifier, "title": "Final outcome"},
            "dependsOnOperations": ["rename-item"],
            "completedAt": "2026-09-04T10:55:00-07:00",
            "reason": "Record completion.",
        },
    ]
    prepared = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), snapshot(), now_ms=NOW_MS
    )
    assert prepared.operations[0].expectedUpdatedAt == 42
    assert "expectedUpdatedAt" not in prepared.operations[1].model_fields_set
    original["updatedAt"] = 99
    refreshed = rebase_plan_live(
        prepared, snapshot(), account_reader=Reader(), now_ms=NOW_MS + 1000
    )
    assert refreshed.operations[0].expectedUpdatedAt == 99
    assert "expectedUpdatedAt" not in refreshed.operations[1].model_fields_set
    assert refreshed.operations[1].target.title == "Final outcome"
    assert refreshed.operations[1].completionDay.before == "2026-09-01"
    assert parse_plan_bytes(canonical_plan_bytes(refreshed)) == refreshed
    original["title"] = "External rename"
    with pytest.raises(LivePreconditionError, match="semantic review"):
        rebase_plan_live(prepared, snapshot(), account_reader=Reader(), now_ms=NOW_MS + 2000)


def test_refresh_projects_created_parent_for_later_child_metadata() -> None:
    value = draft_value()
    parent_id = "11111111-1111-4111-8111-111111111111"
    value["operations"] = [
        {
            "operationId": "create-parent",
            "action": "create",
            "target": {"type": "project", "id": parent_id},
            "after": {"title": "Created parent", "parent": {"id": "work"}},
            "reason": "Create the destination.",
        },
        {
            "operationId": "move-child",
            "action": "update",
            "target": {"type": "task", "id": "task-1"},
            "after": {"parent": {"id": parent_id}},
            "dependsOnOperations": ["create-parent"],
            "reason": "Move into the destination.",
        },
    ]
    prepared = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(documents()), now_ms=NOW_MS
    )
    refreshed = rebase_plan_live(
        prepared, SnapshotReader(documents()), account_reader=AccountReader(), now_ms=NOW_MS + 1000
    )
    assert refreshed.operations[1].display.afterPath[-1].title == "Created parent"


def test_prepare_is_closed_and_never_infers_missing_desired_fields() -> None:
    value = draft_value()
    value["operations"][0]["maybeDate"] = "tomorrow"
    with pytest.raises(PlanSyntaxError, match="Extra inputs are not permitted"):
        parse_draft_bytes(json.dumps(value).encode())


def test_order_only_draft_expands_to_explicit_empty_before_and_after() -> None:
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "order-project",
            "action": "update",
            "target": {"type": "project", "id": "project-1"},
            "siblingOrder": {"position": "first"},
            "reason": "Put this project first.",
        }
    ]
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(documents()), now_ms=NOW_MS
    )
    operation = json.loads(canonical_plan_bytes(plan))["operations"][0]
    assert operation["before"] == operation["after"] == {}
    assert operation["siblingOrder"] == {"position": "first"}
    value["operations"][0].pop("siblingOrder")
    with pytest.raises(PlanSyntaxError, match="requires after fields"):
        parse_draft_bytes(json.dumps(value).encode())


@pytest.mark.parametrize("field", ["rank", "siblingOrder"])
def test_misplaced_draft_ordering_points_to_operation_clause(field: str) -> None:
    value = draft_value()
    value["operations"][0]["after"] = {field: 3 if field == "rank" else {"position": "first"}}
    with pytest.raises(PlanSyntaxError, match="operation-level siblingOrder"):
        parse_draft_bytes(json.dumps(value).encode())


def test_rebase_refreshes_only_lock_metadata_when_before_still_matches() -> None:
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(draft_value()).encode()),
        SnapshotReader(documents()),
        now_ms=NOW_MS,
    )
    updated = documents()
    updated[-1]["updatedAt"] = 99
    rebased = rebase_plan_live(
        plan, SnapshotReader(updated), account_reader=AccountReader(), now_ms=NOW_MS + 1_000
    )
    assert rebased.planId != plan.planId
    assert rebased.operations[0].expectedUpdatedAt == 99
    assert rebased.operations[0].before == plan.operations[0].before
    assert rebased.operations[0].after == plan.operations[0].after


@pytest.mark.parametrize(
    ("field", "native", "value"),
    [
        ("dueDate", "dueDate", "2026-09-04"),
        ("scheduledDate", "day", "2026-09-04"),
        ("note", "note", "A reviewed note"),
    ],
)
@pytest.mark.parametrize("clear", [False, True])
def test_rebase_preserves_explicit_null_before_and_after_values(
    field: str, native: str, value: str, clear: bool
) -> None:
    source = documents()
    source[-1][native] = value if clear else None
    intent = draft_value()
    intent["operations"] = [
        {
            "operationId": "change-field",
            "action": "update",
            "target": {"type": "task", "id": "task-1"},
            "after": {field: None if clear else value},
            "reason": "Retain an explicit clear.",
        }
    ]
    original = prepare_draft(
        parse_draft_bytes(json.dumps(intent).encode()), SnapshotReader(source), now_ms=NOW_MS
    )
    original_bytes = canonical_plan_bytes(original)
    refreshed = rebase_plan_live(
        original, SnapshotReader(source), account_reader=AccountReader(), now_ms=NOW_MS + 1000
    )
    assert canonical_plan_bytes(original) == original_bytes
    assert refreshed.operations[0].before.model_dump(exclude_unset=True) == {
        field: value if clear else None
    }
    assert refreshed.operations[0].after.model_dump(exclude_unset=True) == {
        field: None if clear else value
    }
    assert refreshed.planId != original.planId


def test_rebase_stops_when_reviewed_before_state_drifted() -> None:
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(draft_value()).encode()),
        SnapshotReader(documents()),
        now_ms=NOW_MS,
    )
    updated = documents()
    updated[-1]["parentId"] = "work"
    with pytest.raises(LivePreconditionError, match="semantic review is required"):
        rebase_plan_live(
            plan, SnapshotReader(updated), account_reader=AccountReader(), now_ms=NOW_MS + 1_000
        )


def test_prepare_preserves_relative_order_and_reconstructs_duration_and_orbit() -> None:
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "update-task",
            "action": "update",
            "target": {"type": "task", "id": "task-1"},
            "after": {"estimatedTimeDuration": "30m", "orbit": True},
            "siblingOrder": {"afterId": "task-2"},
            "reason": "Update exact supported values and its relative order.",
        }
    ]
    source = documents()
    source[-1]["timeEstimate"] = 15 * 60_000
    source[-1]["orbit"] = False
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(source), now_ms=NOW_MS
    )
    operation = plan.operations[0]
    assert operation.before.estimatedTimeDuration == "15m"
    assert operation.before.orbit is False
    assert operation.siblingOrder.afterId == "task-2"


@pytest.mark.parametrize("target_type", ["task", "recurringTask"])
@pytest.mark.parametrize(("native_before", "expected"), [(0, "0m"), (None, None)])
def test_prepare_preserves_zero_estimate_and_rebase_still_rejects_drift(
    target_type: str, native_before: int | None, expected: str | None
) -> None:
    source = documents()
    source[-1]["timeEstimate"] = native_before
    if target_type == "recurringTask":
        source[-1].update(db="RecurringTasks", recurringType="task", type="weekly")
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "set-estimate",
            "action": "update",
            "target": {"type": target_type, "id": "task-1"},
            "after": {"estimatedTimeDuration": "10m"},
            "reason": "Supply an estimate without losing the exact stored before-value.",
        }
    ]
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()), SnapshotReader(source), now_ms=NOW_MS
    )
    operation = plan.operations[0]
    assert operation.before.estimatedTimeDuration == expected
    assert compile_fields_for_target(target_type, {"estimatedTimeDuration": expected}) == {
        "timeEstimate": native_before
    }
    matcher = recurring_task_field_matches if target_type == "recurringTask" else live_field_matches
    assert matcher("estimatedTimeDuration", expected, source[-1])
    assert not matcher("estimatedTimeDuration", "0m" if expected is None else None, source[-1])
    if native_before == 0:
        rebase_plan_live(
            plan, SnapshotReader(source), account_reader=AccountReader(), now_ms=NOW_MS + 1_000
        )
    source[-1]["timeEstimate"] = 60_000
    assert not matcher("estimatedTimeDuration", expected, source[-1])
    with pytest.raises(LivePreconditionError, match="semantic review is required"):
        rebase_plan_live(
            plan, SnapshotReader(source), account_reader=AccountReader(), now_ms=NOW_MS + 2_000
        )


def test_prepare_resolves_one_normalized_backup_title_but_rejects_ambiguity() -> None:
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "rename-task",
            "action": "update",
            "target": {"type": "task", "title": "do the work"},
            "after": {"title": "Do the focused work"},
            "reason": "Exercise conservative title resolution.",
        }
    ]
    draft = parse_draft_bytes(json.dumps(value).encode())
    plan = prepare_draft(draft, SnapshotReader(documents()), now_ms=NOW_MS)
    assert plan.operations[0].target.id == "task-1"

    duplicated = [
        *documents(),
        {"_id": "task-2", "db": "Tasks", "title": "Do the work", "parentId": "project-2"},
    ]
    with pytest.raises(PlanSemanticError, match="ambiguous"):
        prepare_draft(draft, SnapshotReader(duplicated), now_ms=NOW_MS)


@pytest.mark.parametrize(
    ("before_day", "behavior"),
    [
        ("unassigned", "assigned"),
        ("2026-09-04", "preserved"),
        ("2026-09-01", "replaced"),
        ("2026-09-07", "replaced"),
    ],
)
def test_prepare_locks_native_completion_day_transition(before_day: str, behavior: str) -> None:
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "complete-task",
            "action": "complete",
            "target": {"type": "task", "id": "task-1"},
            "completedAt": "2026-09-04T10:55:00-07:00",
            "reason": "Record completion in the correct Marvin history bucket.",
        }
    ]
    source = documents()
    source[-1]["day"] = before_day

    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()),
        SnapshotReader(source),
        now_ms=NOW_MS,
    )

    transition = plan.operations[0].completionDay
    assert transition is not None
    assert transition.before == (None if before_day == "unassigned" else before_day)
    assert transition.after == "2026-09-04"
    assert transition.behavior == behavior


def test_prepare_locks_project_completion_day_and_history_repair() -> None:
    value = draft_value()
    value["operations"] = [
        {
            "operationId": "repair-project-history",
            "action": "complete",
            "target": {"type": "project", "id": "project-1"},
            "completedAt": "2026-09-04T10:55:00-07:00",
            "repairHistory": True,
            "reason": "Restore the missing native project completion timestamp.",
        }
    ]
    source = documents()
    source.append(
        {
            "_id": "project-1",
            "db": "Categories",
            "type": "project",
            "title": "Finished project",
            "done": True,
            "doneDate": "2026-09-04",
            "day": "unassigned",
            "updatedAt": 123,
        }
    )

    plan = prepare_draft(
        parse_draft_bytes(json.dumps(value).encode()),
        SnapshotReader(source),
        now_ms=NOW_MS,
    )

    operation = plan.operations[0]
    assert operation.repairHistory is True
    assert operation.completionDay is not None
    assert operation.completionDay.before is None
    assert operation.completionDay.after == "2026-09-04"
    assert operation.completionDay.behavior == "assigned"
