from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from marvin_pilot.cli import app
from marvin_pilot.errors import HistoryError, PlanSemanticError, PlanSyntaxError
from marvin_pilot.plan_hierarchy import derive_plan_paths
from marvin_pilot.plan_io import canonical_plan_bytes, parse_plan_bytes, plan_digest
from marvin_pilot.plan_set import (
    combine_plan_set,
    combined_preview_plan,
    load_plan_set,
    load_plan_set_receipt,
    new_plan_set_receipt,
    new_plan_set_revert_receipt,
    persist_plan_set_receipt,
)
from marvin_pilot.visualizer import build_plan_view

ACCOUNT = {"userId": "123456", "email": "pilot@example.com"}


def _plan(plan_id: str, operation_id: str) -> dict:
    return {
        "schemaVersion": 1,
        "planId": plan_id,
        "createdAt": "2026-09-04T12:00:00-07:00",
        "summary": operation_id,
        "expectedAccount": ACCOUNT,
        "operations": [
            {
                "operationId": operation_id,
                "action": "trash",
                "target": {"type": "task", "id": operation_id, "title": operation_id},
                "reason": "Test the manifest.",
            }
        ],
    }


def _write_set(tmp_path: Path, *, dependency: str = "one.json") -> Path:
    (tmp_path / "one.json").write_text(
        json.dumps(_plan("11111111-1111-4111-8111-111111111111", "one")), encoding="utf-8"
    )
    (tmp_path / "two.json").write_text(
        json.dumps(_plan("22222222-2222-4222-8222-222222222222", "two")), encoding="utf-8"
    )
    manifest = tmp_path / "cleanup.plan-set.json"
    manifest.write_text(
        json.dumps(
            {
                "planSetVersion": 1,
                "planSetId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "summary": "Two phases.",
                "expectedAccount": ACCOUNT,
                "plans": [
                    {"path": "one.json"},
                    {"path": "two.json", "dependsOn": [dependency]},
                ],
            }
        ),
        encoding="utf-8",
    )
    return manifest


def test_load_plan_set_resolves_order_and_builds_combined_preview(tmp_path: Path) -> None:
    loaded = load_plan_set(_write_set(tmp_path))
    assert [item.entry.path for item in loaded.plans] == ["one.json", "two.json"]
    assert [operation.operationId for operation in combined_preview_plan(loaded).operations] == [
        "one",
        "two",
    ]


def _write_hierarchy_set(tmp_path: Path) -> Path:
    path = _write_set(tmp_path)
    before = [{"id": "old-home", "type": "category", "title": "Old home"}]
    after = [{"id": "new-home", "type": "category", "title": "New home"}]
    old_project = [*before, {"id": "project", "type": "project", "title": "Old title"}]
    first = _plan("11111111-1111-4111-8111-111111111111", "Edit a child")
    first["operations"] = [
        {
            "operationId": "edit-child",
            "action": "update",
            "target": {"type": "task", "id": "child", "title": "Child"},
            "reason": "Clarify the task.",
            "before": {"title": "Child"},
            "after": {"title": "Updated child"},
            "expectedUpdatedAt": 42,
            "display": {"beforePath": old_project, "afterPath": old_project, "afterOrder": 2},
        }
    ]
    second = _plan("22222222-2222-4222-8222-222222222222", "Move the project")
    second["operations"] = [
        {
            "operationId": "move-project",
            "action": "update",
            "target": {"type": "project", "id": "project", "title": "Old title"},
            "reason": "Archive the project.",
            "before": {"title": "Old title", "parent": {"id": "old-home"}},
            "after": {"title": "Final title", "parent": {"id": "new-home"}},
            "expectedUpdatedAt": 17,
            "display": {"beforePath": before, "afterPath": after},
        }
    ]
    for filename, source in (("one.json", first), ("two.json", second)):
        (tmp_path / filename).write_text(json.dumps(source), encoding="utf-8")
    return path


def test_combine_creates_new_plan_preserving_operations_and_projects_ancestors(tmp_path) -> None:
    loaded = load_plan_set(_write_hierarchy_set(tmp_path))
    digests = [plan_digest(child.plan) for child in loaded.plans]
    combined = combine_plan_set(loaded)
    assert combined.planId not in {
        loaded.manifest.planSetId,
        *(p.plan.planId for p in loaded.plans),
    }
    assert canonical_plan_bytes(combined) == canonical_plan_bytes(combine_plan_set(loaded))
    assert combined.expectedAccount == loaded.manifest.expectedAccount
    assert combined.operations[1].dependsOnOperations == ["edit-child"]
    assert combined.operations[0].display.afterOrder == 2
    for operation, child in zip(combined.operations, loaded.plans, strict=True):
        excluded = {"display", "dependsOnOperations"}
        assert operation.model_dump(exclude=excluded, exclude_unset=True) == child.plan.operations[
            0
        ].model_dump(exclude=excluded, exclude_unset=True)
        assert child.path.read_bytes() == child.raw
    assert [plan_digest(child.plan) for child in loaded.plans] == digests
    task_view = build_plan_view(combined).operations[0]
    assert [n.title for n in task_view.before_path] == ["Old home", "Old title"]
    assert [n.title for n in task_view.after_path] == ["New home", "Final title"]


def test_combine_refuses_conflicting_unmodified_ancestors(tmp_path: Path) -> None:
    path = _write_hierarchy_set(tmp_path)
    second_path = tmp_path / "two.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    second["operations"][0]["display"]["beforePath"][0]["title"] = "Conflicting old home"
    second_path.write_text(json.dumps(second), encoding="utf-8")
    with pytest.raises(PlanSemanticError, match="conflicting titles"):
        combine_plan_set(load_plan_set(path))


@pytest.mark.parametrize("unchanged", ["parents", "titles"])
def test_combine_preserves_evidence_on_unchanged_fields(tmp_path, unchanged):
    path = _write_hierarchy_set(tmp_path)
    second_path = tmp_path / "two.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    op = second["operations"][0]
    if unchanged == "parents":
        del op["before"]["parent"], op["after"]["parent"]
        op["display"]["beforePath"] = op["display"]["afterPath"]
    else:
        del op["before"]["title"], op["after"]["title"]
        op["target"]["title"] = "Unrelated title"
    second_path.write_text(json.dumps(second), encoding="utf-8")
    with pytest.raises(PlanSemanticError, match=f"conflicting {unchanged}"):
        combine_plan_set(load_plan_set(path))


def test_derivation_preserves_an_explicitly_unknown_path_and_typed_inbox() -> None:
    plan = _plan("11111111-1111-4111-8111-111111111111", "move-to-inbox")
    plan["operations"][0].update(
        action="update",
        before={"parent": {"id": "unknown-project"}},
        after={"parent": {"id": "unassigned"}},
        display={
            "beforePath": None,
            "afterPath": [{"id": "unassigned", "type": "inbox", "title": "Inbox"}],
        },
    )
    original = parse_plan_bytes(json.dumps(plan).encode())
    derived = parse_plan_bytes(canonical_plan_bytes(derive_plan_paths(original)))
    assert derived.operations[0].display == original.operations[0].display


def test_combine_cli_writes_new_validated_plan_without_overwriting(tmp_path: Path) -> None:
    manifest = _write_hierarchy_set(tmp_path)
    output = tmp_path / "combined.json"
    runner = CliRunner()
    args = ["combine", str(manifest), "--output", str(output)]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert runner.invoke(app, ["validate", str(output)]).exit_code == 0
    initial = output.read_bytes()
    repeated = runner.invoke(app, args)
    assert repeated.exit_code != 0
    assert "refusing to overwrite" in repeated.output
    assert output.read_bytes() == initial


def test_combine_keeps_create_then_complete_lifecycle_guard(tmp_path: Path) -> None:
    path = _write_set(tmp_path)
    target = {"type": "project", "id": "11111111-1111-4111-8111-111111111111"}
    first = json.loads((tmp_path / "one.json").read_text(encoding="utf-8"))
    first["operations"][0].update(action="create", target=target, after={"title": "Project"})
    second = json.loads((tmp_path / "two.json").read_text(encoding="utf-8"))
    second["operations"][0].update(
        action="complete",
        target={**target, "title": "Project"},
        completedAt="2026-09-03T12:00:00-07:00",
    )
    (tmp_path / "one.json").write_text(json.dumps(first), encoding="utf-8")
    (tmp_path / "two.json").write_text(json.dumps(second), encoding="utf-8")
    with pytest.raises(PlanSemanticError, match="repeats newly created target"):
        combine_plan_set(load_plan_set(path))


def test_plan_set_rejects_later_dependency_and_path_escape(tmp_path: Path) -> None:
    with pytest.raises(PlanSyntaxError, match="missing or later"):
        load_plan_set(_write_set(tmp_path, dependency="later.json"))

    manifest = json.loads(_write_set(tmp_path).read_text(encoding="utf-8"))
    manifest["plans"][0]["path"] = "../outside.json"
    path = tmp_path / "unsafe.plan-set.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PlanSyntaxError, match="safe relative path"):
        load_plan_set(path)


def test_plan_set_requires_exact_account_match(tmp_path: Path) -> None:
    path = _write_set(tmp_path)
    plan = json.loads((tmp_path / "two.json").read_text(encoding="utf-8"))
    plan["expectedAccount"]["userId"] = "999999"
    (tmp_path / "two.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(PlanSemanticError, match="expectedAccount"):
        load_plan_set(path)


def test_plan_set_receipts_are_hashed_and_link_reverts(tmp_path: Path) -> None:
    loaded = load_plan_set(_write_set(tmp_path))
    applied = new_plan_set_receipt(loaded)
    applied.status = "applied"
    applied_path = persist_plan_set_receipt(tmp_path / "history", applied)
    restored = load_plan_set_receipt(applied_path)
    assert restored.receiptHash.startswith("sha256:")

    reverted = new_plan_set_revert_receipt(restored, applied_path)
    assert reverted.kind == "revert"
    assert reverted.sourcePlanSetReceiptId == restored.receiptId
    assert reverted.sourcePlanSetReceiptPath == str(applied_path.resolve())

    value = json.loads(applied_path.read_text(encoding="utf-8"))
    value["sourceManifest"]["summary"] = "tampered"
    applied_path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(HistoryError, match="integrity"):
        load_plan_set_receipt(applied_path)
