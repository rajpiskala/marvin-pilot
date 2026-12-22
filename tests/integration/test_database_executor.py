from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

import marvin_pilot.cli as cli
from marvin_pilot.config import AppConfig
from marvin_pilot.database import CouchDatabase, DatabaseCredentials, DatabaseMarvinClient
from marvin_pilot.database_executor import database_batch_schedule, independent_batches
from marvin_pilot.errors import LivePreconditionError, PartialMutationError, PlanSemanticError
from marvin_pilot.executor import execute_apply
from marvin_pilot.history import HistoryStore
from marvin_pilot.marvin_client import RequestPacer
from marvin_pilot.plan_io import canonical_plan_bytes, parse_plan_bytes, plan_digest
from marvin_pilot.preflight import validate_plan_live
from marvin_pilot.prepare import SnapshotReader, parse_draft_bytes, prepare_draft
from marvin_pilot.reverter import execute_revert

NOW = 1_788_550_400_000


def echo_draft(
    engine, *, timestamp="present", sections=(None, None), labels=(None, None), weekly=False
):
    server, _ = engine
    now = int(datetime(2026, 11, 21, 18, tzinfo=UTC).timestamp() * 1000)
    server.documents["source"] = {
        "_id": "source",
        "_rev": "1-source",
        "db": "Tasks",
        "updatedAt": 42,
        "title": "Fictional daily echo",
        "parentId": "unassigned",
        "day": "2026-11-20",
        "done": False,
        "echo": True,
        "recurring": True,
        "recurringTaskId": "series",
    }
    if timestamp == "missing":
        server.documents["source"].pop("updatedAt")
    elif timestamp == "null":
        server.documents["source"]["updatedAt"] = None
    server.documents["series"] = {
        "_id": "series",
        "_rev": "1-series",
        "db": "RecurringTasks",
        "type": "echo",
        "echoDays": 1,
        "recurringType": "task",
        "title": "Fictional daily echo",
        "timeEstimate": 600_000,
    }
    server.documents["series"].update(repeat=1, weekDays=[2], customRecurrence="", endDate=None)
    if weekly:
        server.documents["source"]["day"] = "2026-11-15"
        server.documents["series"].update(echoDays=7, weekDays=[4])
    for id_, section in zip(("source", "series"), sections, strict=True):
        if section is not None:
            server.documents[id_]["customSection"] = section
    for id_, label_ids in zip(("source", "series"), labels, strict=True):
        if label_ids is not None:
            server.documents[id_]["labelIds"] = label_ids
    draft = parse_draft_bytes(
        json.dumps(
            {
                "draftVersion": 1,
                "summary": "Fictional daily echo",
                "expectedAccount": {"userId": "123456", "email": "pilot@example.com"},
                "operations": [
                    {
                        "operationId": "finish-echo",
                        "action": "complete",
                        "target": {"type": "task", "id": "source"},
                        "reason": "Exercise reviewed continuation.",
                        "completedAt": "2026-11-20T22:00:00-08:00",
                        "echoTimezone": "America/Los_Angeles",
                    }
                ],
            }
        ).encode()
    )
    return draft, now


def echo_plan(engine, **kwargs):
    draft, now = echo_draft(engine, **kwargs)
    return prepare_draft(draft, SnapshotReader([], live=engine[1]), now_ms=now), now


@pytest.mark.parametrize("count", [1, 2])
def test_stage_daily_echo(engine, tmp_path, monkeypatch, count):
    server, client = engine
    draft, now = echo_draft(engine, timestamp="missing")
    raw = draft.model_dump(mode="json", exclude_unset=True)
    if count == 2:
        raw["operations"][0]["operationId"] = "a" * 80
        server.documents["second"] = {
            **server.documents["source"],
            "_id": "second",
            "recurringTaskId": "other",
        }
        server.documents["other"] = {**server.documents["series"], "_id": "other"}
        second = deepcopy(raw["operations"][0])
        second["operationId"] = "finish-second"
        second["target"]["id"] = "second"
        second["completedAt"] = "2026-11-20T21:20:00-08:00"
        raw["operations"].append(second)
    config = AppConfig(
        unattended_enabled=True,
        unattended_account_user_id="123456",
        history_dir=str(tmp_path / "history"),
        unattended_max_impact=count * 2,
    )
    monkeypatch.setattr(cli, "_load_config_or_fail", lambda: config)
    monkeypatch.setattr(client, "close", lambda: None)
    monkeypatch.setattr(cli, "_client_from_config", lambda *_: client)
    monkeypatch.setattr(cli, "unix_milliseconds", lambda: now)
    path = tmp_path / "locked.json"
    result = CliRunner().invoke(
        cli.app, ["--experimental-use-db", "stage", "-", "-o", str(path)], input=json.dumps(raw)
    )
    assert result.exit_code == 0, (result.output, result.exception)
    payload = json.loads(result.stdout)
    assert payload["ready"] and payload["phases"][0]["live"]["errors"] == 0
    assert payload["unattended"]["eligible"]
    assert len(payload["review"]["operations"]) == count * 2
    plan = parse_plan_bytes(path.read_bytes())
    assert plan.expectedAccount == draft.expectedAccount
    for entry, operation in zip(payload["review"]["operations"], plan.operations, strict=True):
        assert entry["echoContinuation"] == operation.echoContinuation.model_dump(
            mode="json", exclude_none=True
        )
    for source, successor in zip(plan.operations[::2], plan.operations[1::2], strict=True):
        assert source.action == "complete" and successor.action == "create"
        assert source.echoContinuation == successor.echoContinuation
        assert successor.echoContinuation.sourceId == source.target.id
        assert successor.after.scheduledDate == "2026-11-21"
    assert not server.batches

    runner = CliRunner()
    staged = runner.invoke(cli.app, ["stage", str(path)])
    review = json.loads(staged.stdout)
    assert review["unattended"]["eligible"]
    assert review["unattended"]["impact"] == count * 2
    args = ["apply", "--unattended", str(path)]

    def frozen_apply(*a, **kw):
        return execute_apply(
            *a, **kw, now_ms=lambda: now, wall_clock=lambda: datetime.fromtimestamp(now / 1000, UTC)
        )

    monkeypatch.setattr(cli, "execute_apply", frozen_apply)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)
    assert "--require-digest" in runner.invoke(cli.app, args).output
    assert (
        "differs"
        in runner.invoke(cli.app, [*args, "--require-digest", "sha256:" + "0" * 64]).output
    )
    args += ["--require-digest", review["digest"]]
    # The daily and seven-day forecasts both clamp to today for old
    # completions. The live cadence must independently block a forged pair.
    if count == 1:
        later = now + 9 * 86_400_000
        server.documents["series"]["echoDays"] = 7
        weekly = prepare_draft(draft, SnapshotReader([], live=client), now_ms=later)
        assert weekly.operations[1].after.scheduledDate == "2026-11-30"
        forged = json.loads(canonical_plan_bytes(weekly))
        for operation in forged["operations"]:
            del operation["echoContinuation"]["intervalDays"]
        forged_path = tmp_path / "forged.json"
        forged_path.write_bytes(canonical_plan_bytes(parse_plan_bytes(json.dumps(forged).encode())))
        import hashlib

        digest = "sha256:" + hashlib.sha256(forged_path.read_bytes()).hexdigest()
        with monkeypatch.context() as patch:
            patch.setattr(cli, "unix_milliseconds", lambda: later)
            patch.setattr("marvin_pilot.preflight.time.time_ns", lambda: later * 1_000_000)
            now, previous = later, now
            denied = runner.invoke(
                cli.app, ["apply", "--unattended", str(forged_path), "--require-digest", digest]
            )
            now = previous
        assert "echo interval differs" in denied.output
        assert not server.batches
        server.documents["series"]["echoDays"] = 1
    for limits in (
        {"strict_concurrency": False},
        {"unattended_max_impact": 1},
        {"unattended_enabled": False},
    ):
        with monkeypatch.context() as patch:
            limited = config.model_copy(update=limits)
            patch.setattr(cli, "_load_config_or_fail", lambda cfg=limited: cfg)
            limited_stage = json.loads(runner.invoke(cli.app, ["stage", str(path)]).stdout)
            assert limited_stage["ready"] and not limited_stage["unattended"]["eligible"]
            assert runner.invoke(cli.app, args).exit_code == PlanSemanticError.exit_code
    with monkeypatch.context() as patch:
        patch.setattr(cli, "_client_from_config", lambda *_: client.api)
        assert "requires the database engine" in runner.invoke(cli.app, args).output
    server.documents["source"]["_rev"] = "2-stale"
    assert runner.invoke(cli.app, args).exit_code == LivePreconditionError.exit_code
    server.documents["source"]["_rev"] = "1-source"
    assert not server.batches
    applied = runner.invoke(cli.app, args)
    assert applied.exit_code == 0, (applied.stderr, applied.exception)
    assert len(list((tmp_path / "history").glob("applied-*.json"))) == 1
    for source in plan.operations[::2]:
        assert server.documents[source.target.id]["done"]
        assert server.documents[source.echoContinuation.successorId]["echoId"] == source.target.id


@pytest.mark.parametrize("case", ["legacy", "over-limit", "subtask", "success", "conflict"])
def test_unattended_mixed_echo(engine, tmp_path, monkeypatch, case):
    server, client = engine
    draft, now = echo_draft(engine)
    raw = draft.model_dump(mode="json", exclude_unset=True)
    raw["operations"].append(
        {
            "operationId": "unrelated",
            "action": "create",
            "target": {"type": "task"},
            "after": {"title": "Ordinary task"},
            "reason": "Test mixed plan.",
        }
    )
    if case == "subtask":
        raw["operations"][-1]["after"]["subtasks"] = [{"id": "step", "title": "First step"}]
    plan = prepare_draft(
        parse_draft_bytes(json.dumps(raw).encode()), SnapshotReader([], live=client), now_ms=now
    )
    value = json.loads(canonical_plan_bytes(plan))
    if case == "legacy":
        for op in value["operations"][:2]:
            op["echoContinuation"].pop("sourceRevision")
    path = tmp_path / "locked.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    config = AppConfig(
        unattended_enabled=True,
        unattended_account_user_id="123456",
        history_dir=str(tmp_path / "history"),
        unattended_max_impact=2 if case == "over-limit" else 3,
    )
    monkeypatch.setattr(cli, "_load_config_or_fail", lambda: config)
    monkeypatch.setattr(cli, "_client_from_config", lambda *_: client)
    monkeypatch.setattr(cli, "unix_milliseconds", lambda: now)
    monkeypatch.setattr(client, "close", lambda: None)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)

    def frozen_apply(*a, **kw):
        return execute_apply(
            *a, **kw, now_ms=lambda: now, wall_clock=lambda: datetime.fromtimestamp(now / 1000, UTC)
        )

    monkeypatch.setattr(cli, "execute_apply", frozen_apply)
    runner = CliRunner()
    staged = runner.invoke(cli.app, ["stage", str(path)])
    assert staged.exit_code == 0, staged.output
    payload = json.loads(staged.stdout)
    assert payload["ready"] and payload["unattended"]["impact"] == (4 if case == "subtask" else 3)
    ordinary = plan.operations[-1].target.id
    if case == "conflict":
        server.conflict = ordinary
    args = ["apply", "--unattended", "--require-digest", payload["digest"], str(path)]
    result = runner.invoke(cli.app, args)
    if case in {"legacy", "over-limit", "subtask"}:
        assert not payload["unattended"]["eligible"]
        assert result.exit_code == PlanSemanticError.exit_code
        if case == "legacy":
            assert "exact source revision" in result.output
        assert not server.batches
        return
    assert payload["unattended"]["eligible"]
    assert server.documents["source"]["done"]
    assert server.documents[plan.operations[1].target.id]["echoId"] == "source"
    assert (ordinary in server.documents) == (case == "success")
    if case == "conflict":
        assert result.exit_code == PartialMutationError.exit_code
        assert list((tmp_path / "history").glob("partial-*.json"))
        writes = len(server.batches)
        replay = runner.invoke(cli.app, args)
        assert replay.exit_code == PlanSemanticError.exit_code
        assert "already recorded as 'partial'" in replay.output
        assert len(server.batches) == writes
    else:
        assert result.exit_code == 0


@pytest.mark.parametrize(
    "race",
    [
        "before-completion",
        "before-create",
        "source-edit",
        "during-insert",
        "late-edit",
        "parent-conflict",
    ],
)
def test_echo_rechecks_before_each_write(engine, tmp_path, monkeypatch, race):
    server, client = engine
    draft, now = echo_draft(engine)
    server.documents["source"]["parentId"] = "parent"
    server.documents["parent"] = {
        "db": "Categories",
        "type": "project",
        "title": "Parent",
        "_id": "parent",
        "_rev": "1-parent",
    }
    plan = prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)
    prefetch = client.prefetch_operations
    approved = False

    def approve(_):
        nonlocal approved
        approved = True
        return True

    def intervene(operations):
        prefetch(operations)
        if race in {"late-edit", "parent-conflict"}:
            return
        if approved and (operations[0].action == "complete") == (race == "before-completion"):
            if race == "source-edit":
                server.documents["source"].update(_rev="3-edit", title="Concurrent rename")
            elif race == "during-insert":
                server.after_write = lambda db: db.documents["parent"].update(
                    _rev="2-trash", deletedAt=now
                )
            else:
                server.documents["parent"].update(_rev="2-trash", deletedAt=now)

    monkeypatch.setattr(client, "prefetch_operations", intervene)
    get_context = client.get_echo_context

    def change_after_context(*args):
        context = get_context(*args)
        if approved and len(server.batches) == 1:
            if race == "late-edit":
                server.documents["source"].update(_rev="3-edit", title="Late rename")
            elif race == "parent-conflict":
                server.documents["parent"]["_conflicts"] = ["1-other"]
        return context

    monkeypatch.setattr(client, "get_echo_context", change_after_context)
    with pytest.raises(PartialMutationError):
        execute_apply(
            plan,
            canonical_plan_bytes(plan),
            client=client,
            history=HistoryStore(tmp_path / "history"),
            approve=approve,
            now_ms=lambda: now,
            wall_clock=lambda: datetime.fromtimestamp(now / 1000, UTC),
        )
    if race == "during-insert":
        assert plan.operations[1].target.id in server.documents
        partial = next((tmp_path / "history").glob("partial-*.json"))
        assert HistoryStore(partial.parent).load(partial).operations[1].status == "unknown"
        return
    assert len(server.batches) == (0 if race == "before-completion" else 1)
    assert plan.operations[1].target.id not in server.documents


@pytest.mark.parametrize("change", ["rtAllPaused", "rtPaused.series", "template", "post-insert"])
@pytest.mark.parametrize("phase", [0, 1])
def test_echo_boundary_reads(engine, tmp_path, monkeypatch, change, phase):
    server, client = engine
    draft, now = echo_draft(engine)
    server.documents["source"]["parentId"] = "parent"
    server.documents["parent"] = {
        "_id": "parent",
        "db": "Categories",
        "_rev": "1-parent",
        "type": "project",
        "title": "Parent",
    }
    plan = prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)
    read = client.get_echo_documents

    def change_at_boundary(source, series, extra_ids=()):
        if "parent" in extra_ids and len(server.batches) == phase:
            if change == "template":
                server.documents["series"]["_rev"] = "2-changed"
            elif change != "post-insert":
                server.documents[change] = {
                    "_id": change,
                    "_rev": "1-pause",
                    "db": "ProfileItems",
                    "val": True,
                }
        if change == "post-insert" and len(server.batches) == 2:
            if phase:
                server.documents["parent"]["deletedAt"] = now
            else:
                server.documents[plan.operations[1].target.id]["_rev"] = "3-edited"
        return read(source, series, extra_ids)

    monkeypatch.setattr(client, "get_echo_documents", change_at_boundary)
    with pytest.raises(PartialMutationError):
        execute_apply(
            plan,
            canonical_plan_bytes(plan),
            client=client,
            history=HistoryStore(tmp_path / "history"),
            approve=lambda _: True,
            now_ms=lambda: now,
            wall_clock=lambda: datetime.fromtimestamp(now / 1000, UTC),
        )
    assert len(server.batches) == (2 if change == "post-insert" else phase)
    assert not list((tmp_path / "history").glob("applied-*.json"))


def test_stage_locked_echo_preserves_review_digest(engine, tmp_path, monkeypatch):
    server, client = engine
    plan, now = echo_plan(engine)
    path = tmp_path / "locked.json"
    path.write_bytes(canonical_plan_bytes(plan))
    monkeypatch.setattr(cli, "_load_config_or_fail", AppConfig)
    monkeypatch.setattr(cli, "_client_from_config", lambda *_: client)
    monkeypatch.setattr(cli, "unix_milliseconds", lambda: now)
    result = CliRunner().invoke(cli.app, ["--engine", "database", "stage", str(path)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["digest"] == plan_digest(plan)
    assert path.read_bytes() == canonical_plan_bytes(plan)
    assert not server.batches


@pytest.mark.parametrize("locked", [False, True])
def test_stage_echo_rechecks_labels_for_successor(engine, tmp_path, monkeypatch, locked):
    server, client = engine
    client.api.get_labels = lambda: [{"_id": "known-label"}]
    draft, now = echo_draft(engine, labels=(None, ["known-label"]))
    monkeypatch.setattr(cli, "_load_config_or_fail", AppConfig)
    monkeypatch.setattr(cli, "_client_from_config", lambda *_: client)
    monkeypatch.setattr(cli, "unix_milliseconds", lambda: now)
    path = tmp_path / "review.json"
    if locked:
        plan = prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
        path.write_bytes(canonical_plan_bytes(plan))
    responses = iter([[{"_id": "known-label"}]] * (1 if locked else 2) + [[]])
    client.api.get_labels = lambda: next(responses)
    args = [str(path)] if locked else ["-", "-o", str(path)]
    result = CliRunner().invoke(
        cli.app,
        ["--engine", "database", "stage", *args],
        input=None if locked else draft.model_dump_json(exclude_unset=True),
    )
    assert result.exit_code == 5, (result.output, result.exception)
    assert not json.loads(result.stdout)["ready"] and "echo-successor-labels" in result.stdout
    assert path.exists() == locked and not server.batches


@pytest.mark.parametrize(
    "case",
    [
        "stale",
        "existing",
        "api",
        "deleted-label",
        "title-only",
        "invalid-zone",
        "last-label",
        "trashed-parent",
    ],
)
def test_stage_echo_refuses_unverifiable_continuation(engine, tmp_path, monkeypatch, case):
    server, client = engine
    labels = (None, ["known-label"]) if case in {"deleted-label", "last-label"} else (None, None)
    draft, now = echo_draft(engine, labels=labels)
    monkeypatch.setattr(cli, "_load_config_or_fail", AppConfig)
    monkeypatch.setattr(cli, "unix_milliseconds", lambda: now)
    if case == "title-only":
        draft.operations[0].target.id = None
        draft.operations[0].target.title = "Old backup title"
        monkeypatch.setattr(SnapshotReader, "resolve_unique", lambda *_: "source")
    elif case == "invalid-zone":
        draft.operations[0].echoTimezone = "America/Los_Angeles/"
    elif case == "api":
        client = SimpleNamespace(
            check_connection=client.check_connection, get_doc=client.get_doc, close=lambda: None
        )
    elif case == "trashed-parent":
        server.documents["source"]["parentId"] = "project"
        server.documents["project"] = {
            "_id": "project",
            "_rev": "2-old",
            "db": "Categories",
            "type": "project",
            "title": "Old project",
            "deletedAt": now,
        }
    elif case in {"deleted-label", "last-label"}:
        responses = iter([[{"_id": "known-label"}]] * (3 if case == "last-label" else 1))
        client.api.get_labels = lambda: next(responses, [{"_id": "known-label", "deletedAt": now}])
    else:
        context = client.get_echo_context

        def change_after_read(source_id, series_id):
            result = context(source_id, series_id)
            if case == "stale":
                server.documents["source"]["_rev"] = "2-changed"
            else:
                server.documents["next"] = {
                    **server.documents["source"],
                    "_id": "next",
                    "echoId": "source",
                    "day": "2026-11-21",
                }
            return result

        monkeypatch.setattr(client, "get_echo_context", change_after_read)
    monkeypatch.setattr(cli, "_client_from_config", lambda *_: client)
    path = tmp_path / "review.json"
    result = CliRunner().invoke(
        cli.app,
        ["--engine", "api" if case == "api" else "database", "stage", "-", "-o", str(path)],
        input=draft.model_dump_json(exclude_unset=True),
    )
    assert result.exit_code == 5, (result.output, result.exception)
    payload = json.loads(result.stdout)
    assert not payload["ready"] and not path.exists() and not server.batches
    if case in {"api", "title-only", "invalid-zone"}:
        message = {"api": "DB engine", "title-only": "target.id", "invalid-zone": "IANA timezone"}
        assert message[case] in payload["error"]
    else:
        assert payload["phases"][0]["live"]["errors"] > 0
        expected = {
            "stale": "echo-source-revision",
            "existing": "successor",
            "deleted-label": "echo-successor-labels",
            "last-label": "missing label ID",
            "trashed-parent": "deleted parent ID",
        }
        assert expected[case] in result.stdout


@pytest.mark.parametrize("weekly,delay", [(True, 0), (True, 9), (False, 0)])
@pytest.mark.parametrize("timestamp", ["present", "null", "missing"])
def test_echo_prepare_apply_and_revert_recover_both_documents(
    engine, tmp_path, monkeypatch, timestamp, weekly, delay
):
    server, client = engine
    sections = ("one-off-section", "template-section") if timestamp != "present" else (None, None)
    labels = (["one-off-label"], ["second-label", "first-label"])
    client.api.get_labels = lambda: [
        {"_id": "first-label", "groupId": "label-group"},
        {"_id": "second-label"},
    ]
    draft, now = echo_draft(
        engine, timestamp=timestamp, sections=sections, labels=labels, weekly=weekly
    )
    now += delay * 86_400_000
    plan = prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
    plan = parse_plan_bytes(canonical_plan_bytes(plan))
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)

    def clock():
        return datetime.fromtimestamp(now / 1000, UTC)

    source, successor = plan.operations
    assert source.echoContinuation == successor.echoContinuation
    assert source.echoContinuation.sourceRevision == "1-source"
    assert source.expectedUpdatedAt == (42 if timestamp == "present" else None)
    assert successor.after.customSectionId == sections[1]
    assert [label.id for label in successor.after.labels] == labels[1]
    expected_day = "2026-11-30" if delay else ("2026-11-27" if weekly else "2026-11-21")
    assert successor.after.scheduledDate == expected_day
    assert successor.after.estimatedTimeDuration == "10m"
    if weekly:
        from marvin_pilot.unattended import unattended_plan_blockers

        assert unattended_plan_blockers(plan, allow_daily_echo=True)
    assert validate_plan_live(plan, client, now_ms=now).valid
    archive = HistoryStore(tmp_path / "history")
    result = execute_apply(
        plan,
        canonical_plan_bytes(plan),
        client=client,
        history=archive,
        approve=lambda _: True,
        now_ms=lambda: now,
        wall_clock=clock,
    )
    assert result.receipt.status == "applied"
    assert [len(batch) for batch in server.batches] == [1, 1]
    next_id = successor.target.id
    assert server.documents["source"]["done"] is True
    assert server.documents["source"]["day"] == "2026-11-20"
    assert server.documents[next_id]["done"] is False
    assert server.documents[next_id]["day"] == expected_day
    assert server.documents[next_id]["dueDate"] is None
    assert server.documents[next_id]["echoId"] == "source"
    assert server.documents[next_id]["recurringTaskId"] == "series"
    assert server.documents[next_id].get("customSection") == sections[1]
    assert "customSectionId" not in server.documents[next_id]
    assert server.documents["source"].get("customSection") == sections[0]
    assert server.documents[next_id]["labelIds"] == labels[1]
    assert server.documents["source"]["labelIds"] == labels[0]
    assert server.documents["series"]["_rev"] == "1-series"
    with pytest.raises(PlanSemanticError, match="together"):
        execute_revert(
            result.receipt,
            Path(result.receipt_path),
            ["finish-echo"],
            client=client,
            history=archive,
            approve=lambda _: True,
            now_ms=lambda: now,
            wall_clock=clock,
        )
    reverted = execute_revert(
        result.receipt,
        Path(result.receipt_path),
        [],
        client=client,
        history=archive,
        approve=lambda _: True,
        now_ms=lambda: now,
        wall_clock=clock,
    )
    assert reverted.receipt.status == "reverted"
    assert next_id not in server.documents
    assert server.documents["source"]["day"] == ("2026-11-15" if weekly else "2026-11-20")
    assert server.documents["source"]["done"] is False
    assert server.documents["source"].get("customSection") == sections[0]
    assert server.documents["source"]["labelIds"] == labels[0]
    assert server.documents["series"]["_rev"] == "1-series"


@pytest.mark.parametrize("weekly", [True, False])
@pytest.mark.parametrize("change", ["paused", "new-successor", "stale-revision", "date"])
def test_echo_refuses_stale_context_without_writes(engine, change, weekly):
    server, client = engine
    plan, now = echo_plan(engine, weekly=weekly)
    if change == "paused":
        server.documents["rtPaused.series"] = {
            "_id": "rtPaused.series",
            "_rev": "1-paused",
            "db": "ProfileItems",
            "val": True,
        }
    elif change == "new-successor":
        server.documents["different"] = {
            **server.documents["source"],
            "_id": "different",
            "day": "2026-11-21",
        }
    elif change == "stale-revision":
        server.documents["series"]["_rev"] = "2-other"
    else:
        now += 86_400_000
    result = validate_plan_live(plan, client, now_ms=now)
    assert not result.valid
    assert not server.batches


@pytest.mark.parametrize("open_count", [0, 5])
@pytest.mark.parametrize("explicit", [True, False])
def test_echo_project_requires_native_successor_and_children(engine, open_count, explicit):
    server, client = engine
    draft, now = echo_draft(engine)
    draft.operations[0].target.type = "project"
    if explicit:
        raw = draft.model_dump(mode="json", exclude_unset=True)
        raw["operations"][0]["target"]["recurrence"] = {
            "scope": "occurrence",
            "seriesId": "series",
            "seriesTitle": server.documents["series"]["title"],
            "scheduledDate": server.documents["source"]["day"],
        }
        draft = parse_draft_bytes(json.dumps(raw).encode())
    server.documents["source"].update(db="Categories", type="project")
    server.documents["source"].pop("done")
    server.documents["series"].update(recurringType="project", echoDays=2)
    for i in range(5):
        key = f"child-{i}"
        server.documents[key] = dict(
            _id=key, _rev="1-child", db="Tasks", parentId="source", done=i >= open_count
        )
    reason = "open direct children: 5" if open_count else "successor project"
    with pytest.raises(LivePreconditionError, match=reason):
        prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
    assert not server.batches


@pytest.mark.parametrize("old", [{"repeat": 2}, {"customRecurrence": "month on the last friday"}])
def test_seven_day_echo_after_cadence_change(engine, old):
    from marvin_pilot.field_registry import _cadence_to_marvin

    server, client = engine
    draft, now = echo_draft(engine, weekly=True)
    series = server.documents["series"]
    series.update(old)
    series.update(
        _cadence_to_marvin({"type": "echo", "startDate": "2026-11-01", "daysAfterCompletion": 7})
    )
    plan = prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
    assert plan.operations[1].after.scheduledDate == "2026-11-27"
    assert validate_plan_live(plan, client, now_ms=now).valid


def test_seven_day_echo_rejects_extra_rules(engine):
    server, client = engine
    draft, now = echo_draft(engine, weekly=True)
    server.documents["series"]["limitToWeekdays"] = True
    with pytest.raises(LivePreconditionError, match="restrictions"):
        prepare_draft(draft, SnapshotReader([], live=client), now_ms=now)
    assert not server.batches


def test_echo_interval_rejects_boolean(engine):
    from marvin_pilot.errors import PlanSyntaxError

    plan, _ = echo_plan(engine)
    value = json.loads(canonical_plan_bytes(plan))
    for operation in value["operations"]:
        operation["echoContinuation"]["intervalDays"] = True
    with pytest.raises(PlanSyntaxError, match="intervalDays"):
        parse_plan_bytes(json.dumps(value).encode())


def test_weekly_echo_cannot_pose_as_daily(engine):
    plan, _ = echo_plan(engine, weekly=True)
    value = json.loads(canonical_plan_bytes(plan))
    for operation in value["operations"]:
        del operation["echoContinuation"]["intervalDays"]
    with pytest.raises(PlanSemanticError, match="exact source"):
        parse_plan_bytes(json.dumps(value).encode())


def test_echo_plan_cannot_drop_or_unlink_reviewed_successor(engine):
    plan, _ = echo_plan(engine)
    value = json.loads(canonical_plan_bytes(plan))
    value["operations"].pop()
    with pytest.raises(PlanSemanticError, match="followed by"):
        parse_plan_bytes(json.dumps(value).encode())


def test_echo_source_only_section_is_not_copied(engine):
    plan, _ = echo_plan(engine, sections=("one-off-section", None))
    assert "customSectionId" not in plan.operations[1].after.model_fields_set


def test_echo_rejects_a_label_removed_after_preparation(engine):
    server, client = engine
    client.api.get_labels = lambda: [{"_id": "known-label", "groupId": "label-group"}]
    plan, now = echo_plan(engine, labels=(None, ["known-label"]))
    client.api.get_labels = lambda: [{"_id": "known-label", "deletedAt": now}]
    result = validate_plan_live(plan, client, now_ms=now, fail_fast=True)
    assert result.diagnostics[0].check == "echo-successor-labels"
    assert not server.batches


def test_echo_rejects_a_successor_with_a_different_section(engine):
    plan, now = echo_plan(engine, sections=("one-off-section", "template-section"))
    server, client = engine
    value = json.loads(canonical_plan_bytes(plan))
    value["operations"][1]["after"]["customSectionId"] = "other-section"
    edited = parse_plan_bytes(json.dumps(value).encode())
    result = validate_plan_live(edited, client, now_ms=now)
    assert not result.valid
    assert any(
        "fields differ from the verified recurrence" in d.message for d in result.diagnostics
    )
    assert not server.batches


def test_echo_unsupported_section_reports_the_field_without_its_value(engine):
    plan, now = echo_plan(engine)
    server, client = engine
    server.documents["series"]["timeBlockSection"] = "synthetic-private-marker"
    result = validate_plan_live(plan, client, now_ms=now, fail_fast=True)
    assert not result.valid
    diagnostic = result.diagnostics[0]
    assert diagnostic.check == "echo-unsupported-fields"
    assert "series.timeBlockSection" in diagnostic.message
    assert "synthetic-private-marker" not in diagnostic.message
    assert not server.batches


@pytest.mark.parametrize("field", ["dueIn", "startIn", "endIn"])
def test_echo_refuses_to_drop_a_relative_date_even_when_its_offset_is_zero(engine, field):
    plan, now = echo_plan(engine)
    server, client = engine
    server.documents["series"][field] = 0
    result = validate_plan_live(plan, client, now_ms=now, fail_fast=True)
    assert not result.valid
    assert f"series.{field}" in result.diagnostics[0].message
    assert not server.batches


@pytest.mark.parametrize("timestamp", ["present", "null", "missing"])
def test_echo_source_revision_detects_edits_without_timestamp_changes(engine, timestamp):
    server, client = engine
    plan, now = echo_plan(engine, timestamp=timestamp)
    server.documents["source"].update({"_rev": "2-foreign", "note": "Edited elsewhere"})
    result = validate_plan_live(plan, client, now_ms=now, fail_fast=True)
    assert not result.valid
    assert [diagnostic.check for diagnostic in result.diagnostics] == ["echo-source-revision"]
    assert not server.batches


def test_echo_rechecks_source_revision_after_approval(engine, tmp_path, monkeypatch):
    server, client = engine
    plan, now = echo_plan(engine, timestamp="missing")
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)

    def approve(_):
        server.documents["source"]["_rev"] = "2-after-review"
        return True

    with pytest.raises(PartialMutationError):
        execute_apply(
            plan,
            canonical_plan_bytes(plan),
            client=client,
            history=HistoryStore(tmp_path / "history"),
            approve=approve,
            now_ms=lambda: now,
        )
    assert server.documents["source"]["done"] is False
    assert not server.batches


@pytest.mark.parametrize("timestamp", ["present", "missing"])
def test_legacy_echo_plan_still_requires_a_timestamp_when_revision_is_omitted(engine, timestamp):
    plan, _ = echo_plan(engine, timestamp=timestamp)
    value = json.loads(canonical_plan_bytes(plan))
    for operation in value["operations"]:
        operation["echoContinuation"].pop("sourceRevision")
    raw = json.dumps(value).encode()
    if timestamp == "missing":
        with pytest.raises(PlanSemanticError, match="pin the exact source"):
            parse_plan_bytes(raw)
    else:
        assert parse_plan_bytes(raw).operations[0].expectedUpdatedAt == 42


def test_partial_echo_refuses_foreign_successor_and_can_undo_source_only(
    engine,
    tmp_path,
    monkeypatch,
):
    server, client = engine
    plan, now = echo_plan(engine)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)
    archive = HistoryStore(tmp_path / "history")

    def clock():
        return datetime.fromtimestamp(now / 1000, UTC)

    def external_echo(server):
        server.documents["foreign"] = {
            **server.documents["source"],
            "_id": "foreign",
            "_rev": "1-foreign",
            "day": "2026-11-21",
            "echoId": "another-client",
            "done": False,
        }
        server.after_write = None

    server.after_write = external_echo
    with pytest.raises(PartialMutationError):
        execute_apply(
            plan,
            canonical_plan_bytes(plan),
            client=client,
            history=archive,
            approve=lambda _: True,
            now_ms=lambda: now,
            wall_clock=clock,
        )
    assert len(server.batches) == 1
    path, receipt = next((path, archive.load(path)) for path in archive.list_paths())
    assert receipt.status == "partial"
    with pytest.raises(LivePreconditionError, match="successor has changed"):
        execute_revert(
            receipt,
            path,
            [],
            client=client,
            history=archive,
            approve=lambda _: True,
            now_ms=lambda: now,
            wall_clock=clock,
        )
    assert server.documents["source"]["done"] is True
    assert plan.operations[1].target.id not in server.documents
    del server.documents["foreign"]
    reverted = execute_revert(
        receipt,
        path,
        [],
        client=client,
        history=archive,
        approve=lambda _: True,
        now_ms=lambda: now,
        wall_clock=clock,
    )
    assert reverted.receipt.status == "reverted"
    assert server.documents["source"]["done"] is False


def test_echo_source_drift_during_successor_insert_is_not_success(engine, tmp_path, monkeypatch):
    server, client = engine
    plan, now = echo_plan(engine)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)

    def concurrent_edit(server):
        if len(server.batches) == 2:
            server.documents["source"].update(_rev="3-changed", doneAt=1)

    server.after_write = concurrent_edit
    with pytest.raises(PartialMutationError):
        execute_apply(
            plan,
            canonical_plan_bytes(plan),
            client=client,
            history=HistoryStore(tmp_path / "history"),
            approve=lambda _: True,
            now_ms=lambda: now,
            wall_clock=lambda: datetime.fromtimestamp(now / 1000, UTC),
        )
    assert len(server.batches) == 2


def test_completed_linked_successor_blocks_echo(engine):
    server, client = engine
    plan, now = echo_plan(engine)
    server.documents["foreign"] = {
        **server.documents["source"],
        "_id": "foreign",
        "echoId": "source",
        "done": True,
    }
    assert not validate_plan_live(plan, client, now_ms=now).valid
    assert not server.batches


@pytest.mark.parametrize("drift", [True, False])
def test_echo_undo_checks_source_and_can_resume_verified_delete(
    engine, tmp_path, monkeypatch, drift
):
    server, client = engine
    plan, now = echo_plan(engine)
    monkeypatch.setattr("marvin_pilot.preflight.time.time_ns", lambda: now * 1_000_000)
    archive = HistoryStore(tmp_path / "history")
    kwargs = dict(
        client=client,
        history=archive,
        now_ms=lambda: now,
        wall_clock=lambda: datetime.fromtimestamp(now / 1000, UTC),
    )
    result = execute_apply(plan, canonical_plan_bytes(plan), approve=lambda _: True, **kwargs)
    args = (result.receipt, Path(result.receipt_path))
    original = client.send_reviewed_echo_inverse

    def approve(_):
        if drift:
            server.documents["source"].update(_rev="3-new", doneAt=1)
        return True

    def interrupt(compiled):
        if compiled.target_id == "source":
            raise LivePreconditionError("interrupted")
        return original(compiled)

    monkeypatch.setattr(client, "send_reviewed_echo_inverse", interrupt)
    with pytest.raises((PartialMutationError, LivePreconditionError)):
        execute_revert(*args, [], approve=approve, **kwargs)
    assert (plan.operations[1].target.id in server.documents) is drift
    assert server.documents["source"]["done"]
    if not drift:
        monkeypatch.setattr(client, "send_reviewed_echo_inverse", None)
        with pytest.raises(LivePreconditionError, match="requires the DB engine"):
            execute_revert(*args, ["finish-echo"], approve=approve, **kwargs)
        monkeypatch.setattr(client, "send_reviewed_echo_inverse", original)
        execute_revert(*args, ["finish-echo"], approve=approve, **kwargs)
        assert not server.documents["source"]["done"]


class CouchServer:
    def __init__(self, count=2):
        self.documents = {
            f"task-{i}": {
                "_id": f"task-{i}",
                "_rev": "1-" + "a" * 32,
                "db": "Tasks",
                "title": f"Synthetic task {i}",
                "parentId": "unassigned",
                "updatedAt": 42,
                "unknownNativeField": {"preserve": True},
            }
            for i in range(count)
        }
        self.deleted = {}
        self.calls = []
        self.batches = []
        self.conflict = None
        self.after_write = None
        self.ambiguous = False

    def handle(self, request):
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        self.calls.append(path)
        if path == "_all_docs":
            rows = []
            for identifier in body["keys"]:
                if identifier in self.documents:
                    rows.append({"key": identifier, "doc": deepcopy(self.documents[identifier])})
                elif identifier in self.deleted:
                    rows.append(
                        {
                            "key": identifier,
                            "value": {"deleted": True, "rev": self.deleted[identifier]},
                        }
                    )
                else:
                    rows.append({"key": identifier, "error": "not_found"})
            return httpx.Response(200, json={"rows": rows})
        if path == "_find":

            def matches(doc):
                for key, expected in body["selector"].items():
                    value = doc.get(key)
                    if isinstance(expected, dict):
                        if "$in" in expected and value not in expected["$in"]:
                            return False
                        if "$ne" in expected and value == expected["$ne"]:
                            return False
                    elif value != expected:
                        return False
                return True

            return httpx.Response(
                200, json={"docs": [deepcopy(d) for d in self.documents.values() if matches(d)]}
            )
        assert path == "_bulk_docs"
        self.batches.append(deepcopy(body["docs"]))
        rows = []
        for doc in body["docs"]:
            identifier = doc["_id"]
            current = self.documents.get(identifier)
            revision = current["_rev"] if current else self.deleted.get(identifier)
            restoring_deleted = current is None and identifier in self.deleted
            if (
                identifier == self.conflict
                or (restoring_deleted and "_rev" in doc)
                or (not restoring_deleted and doc.get("_rev") != revision)
            ):
                rows.append({"id": identifier, "error": "conflict"})
                continue
            next_rev = f"{int(revision.split('-')[0]) + 1 if revision else 1}-" + "b" * 32
            if doc.get("_deleted"):
                self.documents.pop(identifier, None)
                self.deleted[identifier] = next_rev
            else:
                self.documents[identifier] = deepcopy(doc) | {"_rev": next_rev}
                self.deleted.pop(identifier, None)
            rows.append({"id": identifier, "ok": True, "rev": next_rev})
        if self.after_write:
            self.after_write(self)
        if self.ambiguous:
            return httpx.Response(503)
        return httpx.Response(201, json=rows)


@pytest.fixture
def engine():
    server = CouchServer()
    api = SimpleNamespace(
        api_base_host="https://serv.amazingmarvin.com",
        api_base_url="https://serv.amazingmarvin.com/api",
        check_connection=lambda: SimpleNamespace(
            account_user_id="123456", account_email="pilot@example.com"
        ),
        close=lambda: None,
        update_doc=lambda *_: pytest.fail("ordinary updates must not use API"),
    )
    credentials = DatabaseCredentials(
        "123456", "pilot@example.com", "https://db.test", "test-db", "user", "synthetic-secret"
    )
    database = CouchDatabase(
        credentials, transport=httpx.MockTransport(server.handle), pacer=RequestPacer(0)
    )
    client = DatabaseMarvinClient(api, database)
    yield server, client
    client.close()


def make_plan(server, operations=None):
    operations = operations or [
        {
            "operationId": f"edit-{i}",
            "action": "update",
            "target": {"type": "task", "id": identifier},
            "after": {"title": f"Updated task {i}"},
            "reason": "Exercise the experimental engine.",
        }
        for i, identifier in enumerate(server.documents)
    ]
    draft = parse_draft_bytes(
        json.dumps(
            {
                "draftVersion": 1,
                "summary": "Synthetic DB test",
                "expectedAccount": {"userId": "123456", "email": "pilot@example.com"},
                "operations": operations,
            }
        ).encode()
    )
    return prepare_draft(draft, SnapshotReader(list(server.documents.values())), now_ms=NOW)


def apply(plan, client, history, approve=lambda _: True):
    return execute_apply(
        plan,
        canonical_plan_bytes(plan),
        client=client,
        history=history,
        approve=approve,
        now_ms=lambda: NOW,
    )


@pytest.mark.parametrize(
    ("field", "action"),
    [
        ("parent", "repair"),
        ("parent", "assign"),
        ("parent", "create"),
        ("parent", "category"),
        ("labels", "repair"),
        ("labels", "assign"),
        ("labels", "create"),
        ("labels", "retain"),
    ],
)
def test_stage_deleted_references(engine, tmp_path, monkeypatch, field, action):
    server, client = engine
    task = server.documents["task-0"]
    if field == "parent":
        add_project(server, "removed")
        server.documents["removed"]["deletedAt"] = NOW
        if action == "repair":
            task["parentId"] = "removed"
        after = {"parent": {"id": "unassigned" if action == "repair" else "removed"}}
        if action == "category":
            server.documents["removed"]["type"] = "category"
    else:
        if action in {"repair", "retain"}:
            task["labelIds"] = ["removed"]
        client.api.get_labels = lambda: [{"_id": "removed", "deletedAt": NOW}, {"_id": "good"}]
        after = {"labels": [] if action == "repair" else [{"id": "removed"}, {"id": "good"}]}
    if action == "create":
        after["title"] = "Synthetic item"
    plan = make_plan(
        server,
        [
            {
                "operationId": "check-reference",
                "action": "create" if action == "create" else "update",
                "target": {"type": "task"}
                if action == "create"
                else {"type": "task", "id": "task-0"},
                "reason": "Check reference safety.",
                "after": after,
            }
        ],
    )
    path = tmp_path / "locked.json"
    path.write_bytes(canonical_plan_bytes(plan))
    monkeypatch.setattr(cli, "_client_from_config", lambda *_: client)
    monkeypatch.setattr(cli, "_load_config_or_fail", AppConfig)
    monkeypatch.setattr(cli, "unix_milliseconds", lambda: NOW)
    result = CliRunner().invoke(cli.app, ["--engine", "database", "stage", str(path)])
    assert not server.batches
    assert result.exit_code == (0 if action == "repair" else 5), result.output
    assert json.loads(result.stdout)["ready"] == (action == "repair")
    if action != "repair":
        expected = "deleted parent ID" if field == "parent" else "missing label ID"
        assert expected in result.stdout


def test_one_hundred_updates_use_four_database_requests_and_keep_unknown_fields(engine, tmp_path):
    server, client = engine
    server.documents = CouchServer(100).documents
    result = apply(make_plan(server), client, HistoryStore(tmp_path))
    assert result.receipt.status == "applied"
    assert len(server.batches) == 1 and len(server.batches[0]) == 100
    assert server.calls == ["_all_docs", "_all_docs", "_bulk_docs", "_all_docs"]
    assert all(d["unknownNativeField"] == {"preserve": True} for d in server.documents.values())
    assert all(
        r.beforeDocument is not None and r.status == "applied" for r in result.receipt.operations
    )


def add_project(server, project_id, parent="root"):
    server.documents[project_id] = {
        "_id": project_id,
        "_rev": "1-" + "a" * 32,
        "db": "Categories",
        "type": "project",
        "title": "Before " + project_id,
        "parentId": parent,
        "updatedAt": 42,
    }


def edit(id_, *, kind="task", depends=(), suffix=""):
    return {
        "operationId": id_ + suffix,
        "action": "update",
        "target": {"type": kind, "id": id_},
        "after": {"title": "Renamed " + id_ + suffix},
        "dependsOnOperations": list(depends),
        "reason": "Exercise batching with independent and ordered edits.",
    }


def test_plain_project_edit_bridges_task_batches_and_is_receipt_reversible(engine, tmp_path):
    server, client = engine
    add_project(server, "project-a")
    originals = {key: doc["title"] for key, doc in server.documents.items()}
    plan = make_plan(server, [edit("task-0"), edit("project-a", kind="project"), edit("task-1")])
    validation = validate_plan_live(plan, client, now_ms=NOW)
    assert validation.valid
    assert [
        len(b.operations) for b in database_batch_schedule(validation.operations, optimize=False)
    ] == [1, 1, 1]
    journal = HistoryStore(tmp_path)
    applied = apply(plan, client, journal)
    assert [len(b) for b in server.batches] == [3]
    assert all(r.status == "applied" for r in applied.receipt.operations)
    reverted = execute_revert(
        applied.receipt,
        Path(applied.receipt_path),
        [],
        client=client,
        history=journal,
        approve=lambda _: True,
        now_ms=lambda: NOW,
    )
    assert reverted.receipt.status == "reverted"
    assert {key: doc["title"] for key, doc in server.documents.items()} == originals


def test_independent_edit_moves_up_but_parent_reference_stays_separate(engine, tmp_path):
    server, client = engine
    add_project(server, "project-a")
    server.documents["task-0"]["parentId"] = "project-a"
    project_edit = edit("project-a", kind="project") | {"after": {"scheduledDate": "2026-09-07"}}
    plan = make_plan(server, [project_edit, edit("task-0"), edit("task-1")])
    checked = validate_plan_live(plan, client, now_ms=NOW)
    assert checked.valid
    batches = list(database_batch_schedule(checked.operations))
    assert [[item.operation.operationId for item in b.operations] for b in batches] == [
        ["project-a", "task-1"],
        ["task-0"],
    ]
    assert batches[1].boundary == "parent-reference"
    result = apply(plan, client, HistoryStore(tmp_path))
    assert [len(b) for b in server.batches] == [2, 1]
    assert {item.operationId: item.applyIndex for item in result.receipt.operations} == {
        "project-a": 1,
        "task-0": 3,
        "task-1": 2,
    }


def test_reordered_batch_conflict_stops_dependency_without_replaying_success(engine, tmp_path):
    server, client = engine
    add_project(server, "project-a")
    plan = make_plan(
        server,
        [edit("project-a", kind="project"), edit("task-0", depends=["project-a"]), edit("task-1")],
    )
    server.conflict = "project-a"
    journal = HistoryStore(tmp_path)
    with pytest.raises(PartialMutationError):
        apply(plan, client, journal)
    assert [[d["_id"] for d in batch] for batch in server.batches] == [["project-a", "task-1"]]
    path, receipt = journal.find_duplicate(plan_id=plan.planId, digest="not-used")
    assert path.exists() and receipt.status == "partial"
    assert {op.operationId: op.status for op in receipt.operations} == {
        "project-a": "failed",
        "task-0": "not-started",
        "task-1": "applied",
    }
    assert server.documents["task-0"]["title"] == "Synthetic task 0"


def test_one_hundred_forty_mixed_mutations_share_one_write_after_fresh_hierarchy(engine, tmp_path):
    server, client = engine
    server.documents = CouchServer(140).documents
    for document in server.documents.values():
        document["parentId"] = "project"
    server.documents["project"] = {
        "_id": "project",
        "_rev": "1-a",
        "db": "Categories",
        "type": "project",
        "title": "Synthetic project",
        "parentId": "unassigned",
    }
    operations = [
        {
            "operationId": f"{'edit' if i < 40 else 'trash'}-{i}",
            "action": "update" if i < 40 else "trash",
            "target": {"type": "task", "id": f"task-{i}"},
            **({"after": {"title": f"Updated task {i}"}} if i < 40 else {}),
            "reason": "Exercise one mixed batch.",
        }
        for i in range(140)
    ]
    result = apply(make_plan(server, operations), client, HistoryStore(tmp_path))
    assert server.calls == ["_all_docs", "_all_docs", "_all_docs", "_bulk_docs", "_all_docs"]
    assert [len(batch) for batch in server.batches] == [140]
    assert len(server.deleted) == 100
    assert all(operation.beforeDocument for operation in result.receipt.operations)


def test_known_hierarchy_keys_are_hints_not_stale_documents(engine):
    server, client = engine
    plan = make_plan(server)
    client.prefetch_operations(plan.operations)
    server.documents["task-0"]["parentId"] = "moved"
    server.documents["moved"] = {
        "_id": "moved",
        "_rev": "1-z",
        "db": "Categories",
        "title": "Fresh parent",
    }
    server.calls.clear()
    client.prefetch_operations(plan.operations)
    assert server.calls == ["_all_docs", "_all_docs"]
    assert client.get_doc("task-0")["parentId"] == "moved"
    assert client.get_doc("moved")["title"] == "Fresh parent"


def test_projected_body_limit_splits_independent_batches(engine):
    server, client = engine
    result = validate_plan_live(make_plan(server), client, now_ms=NOW)
    assert result.valid
    assert [len(batch) for batch in independent_batches(result.operations, maximum_bytes=400)] == [
        1,
        1,
    ]


def test_bulk_preflight_returns_every_target_error_without_writes(engine):
    server, client = engine
    plan = make_plan(server)
    for doc in server.documents.values():
        doc["title"] = "Concurrent edit"
    result = validate_plan_live(plan, client, now_ms=NOW)
    assert len(result.diagnostics) == 2
    assert server.calls == ["_all_docs"] and not server.batches


def test_account_pin_is_mandatory_for_experimental_writes(engine, tmp_path):
    server, client = engine
    plan = make_plan(server).model_copy(update={"expectedAccount": None})
    with pytest.raises(PlanSemanticError, match="expectedAccount"):
        apply(plan, client, HistoryStore(tmp_path))
    assert not server.calls


def test_partial_bulk_conflict_records_success_and_stops_dependents(engine, tmp_path):
    server, client = engine
    plan = make_plan(server)
    server.conflict = "task-1"
    with pytest.raises(PartialMutationError):
        apply(plan, client, HistoryStore(tmp_path))
    paths = HistoryStore(tmp_path).list_paths()
    assert len(paths) == 1
    receipt = json.loads(paths[0].read_text())
    assert receipt["status"] == "partial"
    assert [op["status"] for op in receipt["operations"]] == ["applied", "failed"]
    assert server.documents["task-0"]["title"] == "Updated task 0"
    assert server.documents["task-1"]["title"] == "Synthetic task 1"


def test_ambiguous_batch_reconciles_without_resending(engine, tmp_path):
    server, client = engine
    server.ambiguous = True
    result = apply(make_plan(server), client, HistoryStore(tmp_path))
    assert result.receipt.status == "applied" and len(server.batches) == 1
    assert all(op.outcome == "applied-database-reconciled" for op in result.receipt.operations)


def test_concurrent_edit_after_send_is_not_adopted_as_our_revision(engine, tmp_path):
    server, client = engine

    def edit(server):
        server.documents["task-0"]["_rev"] = "3-" + "c" * 32
        server.documents["task-0"]["unrelated"] = "Human change"

    server.after_write = edit
    with pytest.raises(PartialMutationError):
        apply(make_plan(server), client, HistoryStore(tmp_path))
    assert server.documents["task-0"]["unrelated"] == "Human change"


def test_approval_delay_rechecks_every_revision(engine, tmp_path):
    server, client = engine

    def approve(_):
        server.documents["task-0"]["_rev"] = "2-" + "c" * 32
        return True

    with pytest.raises(PartialMutationError):
        apply(make_plan(server), client, HistoryStore(tmp_path), approve)
    assert not server.batches


def test_unresolved_conflict_is_a_preflight_error(engine):
    server, client = engine
    plan = make_plan(server)
    server.documents["task-0"]["_conflicts"] = ["2-other"]
    result = validate_plan_live(plan, client, now_ms=NOW)
    assert result.diagnostics[0].check == "database-conflicts"
    assert not server.batches


def test_update_receipt_reverts_without_losing_native_fields(engine, tmp_path):
    server, client = engine
    history = HistoryStore(tmp_path)
    result = apply(make_plan(server), client, history)
    reverted = execute_revert(
        result.receipt,
        Path(result.receipt_path),
        [],
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW + 1000,
    )
    assert reverted.receipt.status == "reverted"
    assert server.documents["task-0"]["title"] == "Synthetic task 0"
    assert server.documents["task-0"]["unknownNativeField"] == {"preserve": True}


def test_delete_and_restore_same_id_use_guarded_insert_not_tombstone_update(engine, tmp_path):
    server, client = engine
    original = deepcopy(server.documents["task-0"])
    plan = make_plan(
        server,
        [
            {
                "operationId": "trash",
                "action": "trash",
                "target": {"type": "task", "id": "task-0"},
                "reason": "Test recovery.",
            }
        ],
    )
    history = HistoryStore(tmp_path)
    result = apply(plan, client, history)
    assert "task-0" not in server.documents
    assert server.batches[0][0]["D"] == 1
    execute_revert(
        result.receipt,
        Path(result.receipt_path),
        [],
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW + 1000,
    )
    assert "_rev" not in server.batches[-1][0]
    assert server.documents["task-0"]["_rev"] == "3-" + "b" * 32
    assert {k: v for k, v in server.documents["task-0"].items() if k != "_rev"} == {
        k: v for k, v in original.items() if k != "_rev"
    }


def test_single_write_does_not_adopt_a_revision_changed_after_recheck(engine):
    server, client = engine
    client.get_doc("task-0")
    server.documents["task-0"]["_rev"] = "2-" + "c" * 32
    with pytest.raises(LivePreconditionError, match="refused"):
        client.update_doc("task-0", [{"key": "title", "val": "Overwrite"}])
    assert server.documents["task-0"]["title"] == "Synthetic task 0"


def create_ops(count):
    return [
        {
            "operationId": f"insert-{i}",
            "action": "create",
            "target": {"type": "task", "id": f"b25703d6-307a-4502-8264-{i:012d}"},
            "after": {"title": f"Synthetic {i}"},
            "reason": "Exercise paced creates.",
        }
        for i in range(count)
    ]


def test_create_windows_bound_reads_and_preserve_paced_writes(engine, tmp_path):
    server, client = engine
    ops = create_ops(12)
    result = apply(make_plan(server, ops), client, HistoryStore(tmp_path))
    assert result.receipt.status == "applied"
    assert server.calls.count("_all_docs") == 15
    assert [len(b) for b in server.batches] == [1] * 12
    assert all("_rev" not in b[0] for b in server.batches)


def test_create_conflict_does_not_claim_competitor_or_send_tail(engine, tmp_path):
    server, client = engine
    ops = create_ops(3)
    second = ops[1]["target"]["id"]
    other = {"_id": second, "_rev": "1-other", "title": "Other writer"}
    server.after_write = lambda s: s.documents.setdefault(second, other)
    history = HistoryStore(tmp_path)
    with pytest.raises(PartialMutationError):
        apply(make_plan(server, ops), client, history)
    receipt = history.load(history.list_paths()[0])
    assert [op.status for op in receipt.operations] == ["applied", "failed", "not-started"]
    assert server.documents[second] == other
    assert len(server.batches) == 2
    assert ops[2]["target"]["id"] not in server.documents


def test_uncertain_create_stops_window_without_resending(engine, tmp_path):
    server, client = engine
    server.ambiguous = True
    history = HistoryStore(tmp_path)
    apply(make_plan(server, create_ops(3)), client, history)
    receipt = history.load(history.list_paths()[0])
    assert len(server.batches) == 3
    assert [op.status for op in receipt.operations] == ["applied"] * 3


@pytest.mark.parametrize("with_parent", [True, False])
def test_single_unattended_create_http_budget(engine, tmp_path, with_parent):
    from marvin_pilot.marvin_client import MarvinClient

    server, _ = engine
    ops = create_ops(1)
    if with_parent:
        server.documents["parent"] = {
            "_id": "parent",
            "db": "Categories",
            "type": "project",
            "title": "Example",
        }
        ops[0]["after"]["parent"] = {"id": "parent"}
    plan = make_plan(server, ops)
    calls = []

    def respond(request):
        route = request.url.path.split("/")[-1]
        calls.append(route)
        if route == "me":
            return httpx.Response(200, json={"userId": "123456", "email": "pilot@example.com"})
        if route == "doc":
            doc = server.documents.get(request.url.params["id"])
            return httpx.Response(200, json=doc) if doc else httpx.Response(404)
        assert route == "create"
        return httpx.Response(200, json=json.loads(request.content))

    client = MarvinClient(
        "synthetic", transport=httpx.MockTransport(respond), pacer=RequestPacer(0)
    )
    client.bind_unattended_apply()
    client.check_connection()
    apply(plan, client, HistoryStore(tmp_path))
    assert calls == ["me"] + ["doc"] * (1 + int(with_parent)) + ["create"]


def test_schedule_failure_does_not_create_parent_or_journal(engine, tmp_path, monkeypatch):
    from marvin_pilot import database_executor

    server, client = engine
    history = HistoryStore(tmp_path)

    def broken_schedule(operations):
        yield operations[:1]
        raise ValueError("invalid schedule")

    monkeypatch.setattr(database_executor, "independent_batches", broken_schedule)
    with pytest.raises(ValueError, match="invalid schedule"):
        apply(make_plan(server, create_ops(2)), client, history)
    assert not history.list_paths() and not server.batches


def test_project_and_seven_creates_keep_parent_boundary(engine, tmp_path):
    server, client = engine
    ops = create_ops(8)
    ops[0]["target"]["type"] = "project"
    for op in ops[1:]:
        op["after"]["parent"] = {"id": ops[0]["target"]["id"]}
        op["dependsOnOperations"] = ["insert-0"]
    history = HistoryStore(tmp_path)
    result = apply(make_plan(server, ops), client, history)
    assert (
        server.calls
        == ["_all_docs", "_all_docs", "_bulk_docs", "_all_docs", "_all_docs"]
        + ["_bulk_docs", "_all_docs"] * 7
    )
    execute_revert(
        result.receipt,
        Path(result.receipt_path),
        [],
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW + 1000,
    )
    assert not any(op["target"]["id"] in server.documents for op in ops)


def test_create_rate_limit_never_resends_or_claims_unsent(engine, tmp_path, monkeypatch):
    from marvin_pilot.errors import RemoteError

    server, client = engine
    write = client.database.write_documents

    def limited(docs):
        if server.batches:
            raise RemoteError("rate limited", http_status_code=429)
        return write(docs)

    monkeypatch.setattr(client.database, "write_documents", limited)
    history = HistoryStore(tmp_path)
    with pytest.raises(PartialMutationError, match="rate limited"):
        apply(make_plan(server, create_ops(3)), client, history)
    receipt = history.load(history.list_paths()[0])
    assert [o.status for o in receipt.operations] == ["applied", "unknown", "not-started"]
    assert len(server.batches) == 1
    monkeypatch.setattr(client.database, "write_documents", write)
    execute_revert(
        receipt,
        history.list_paths()[0],
        [],
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW + 1000,
    )
    assert receipt.operations[0].targetId not in server.documents


def test_create_parent_before_children_and_revert_in_reverse_order(engine, tmp_path):
    server, client = engine
    category = "b25703d6-307a-4502-8264-c5351265e86c"
    project = "b25703d6-307a-4502-8264-c5351265e86d"
    task = "b25703d6-307a-4502-8264-c5351265e86e"
    ops = [
        {
            "operationId": "category",
            "action": "create",
            "target": {"type": "category", "id": category},
            "after": {"title": "Synthetic category", "parent": {"id": "root"}},
            "reason": "Test root categories.",
        },
        {
            "operationId": "project",
            "action": "create",
            "target": {"type": "project", "id": project},
            "after": {"title": "Synthetic project", "parent": {"id": category}},
            "reason": "Test child project.",
            "dependsOnOperations": ["category"],
        },
        {
            "operationId": "task",
            "action": "create",
            "target": {"type": "task", "id": task},
            "after": {
                "title": "Synthetic child",
                "parent": {"id": project},
                "subtasks": [{"id": "subtask", "title": "Verify recovery"}],
            },
            "reason": "Test embedded subtasks.",
            "dependsOnOperations": ["project"],
        },
    ]
    history = HistoryStore(tmp_path)
    result = apply(make_plan(server, ops), client, history)
    assert [[doc["_id"] for doc in batch] for batch in server.batches] == [
        [category],
        [project],
        [task],
    ]
    assert len(server.documents[task]["subtasks"]) == 1
    execute_revert(
        result.receipt,
        Path(result.receipt_path),
        [],
        client=client,
        history=history,
        approve=lambda _: True,
        now_ms=lambda: NOW + 1000,
    )
    assert all(identifier not in server.documents for identifier in [task, project, category])


def test_container_with_completed_children_cannot_be_deleted(engine):
    server, client = engine
    server.documents["project"] = {
        "_id": "project",
        "_rev": "1-a",
        "db": "Categories",
        "type": "project",
        "title": "Synthetic project",
    }
    server.documents["task-0"].update(parentId="project", done=True)
    plan = make_plan(
        server,
        [
            {
                "operationId": "trash-project",
                "action": "trash",
                "target": {"type": "project", "id": "project"},
                "reason": "Ensure child safety.",
            }
        ],
    )
    result = validate_plan_live(plan, client, now_ms=NOW)
    assert any("non-empty" in d.message for d in result.diagnostics)
    assert not server.batches


def test_ambiguous_batch_with_a_later_human_edit_remains_unknown(engine, tmp_path):
    server, client = engine
    server.ambiguous = True

    def edit(server):
        server.documents["task-0"].update(_rev="3-" + "c" * 32, extra="Human edit")

    server.after_write = edit
    with pytest.raises(PartialMutationError):
        apply(make_plan(server), client, HistoryStore(tmp_path))
    receipt = HistoryStore(tmp_path).load(HistoryStore(tmp_path).list_paths()[0])
    assert receipt.operations[0].status == "unknown"
    assert len(server.batches) == 1


@pytest.mark.parametrize("kind", ["task", "project"])
def test_explicit_occurrence_write_uses_api_compatibility_with_database_readback(
    engine, tmp_path, kind
):
    server, client = engine
    server.documents["series"] = {
        "_id": "series",
        "_rev": "1-a",
        "db": "RecurringTasks",
        "recurringType": kind,
        "title": "Synthetic series",
        "type": "echo" if kind == "project" else "daily",
        "repeatStart": "2026-09-04",
    }
    server.documents["task-0"].update(recurring=True, recurringTaskId="series", day="2026-09-04")
    if kind == "project":
        server.documents["task-0"].update(db="Categories", type="project", echo=True)
    original = deepcopy(server.documents)
    calls = []

    def api_update(identifier, setters):
        calls.append(identifier)
        document = server.documents[identifier]
        for setter in setters:
            if setter["key"].startswith("fieldUpdates."):
                document.setdefault("fieldUpdates", {})[setter["key"].split(".", 1)[1]] = setter[
                    "val"
                ]
            else:
                document[setter["key"]] = setter["val"]
        document["_rev"] = "2-" + "b" * 32

    client.api.update_doc = api_update
    op = {
        "operationId": "complete-occurrence",
        "action": "complete",
        "target": {
            "type": kind,
            "id": "task-0",
            "recurrence": {
                "scope": "occurrence",
                "seriesId": "series",
                "seriesTitle": "Synthetic series",
                "scheduledDate": "2026-09-04",
            },
        },
        "completedAt": "2026-09-04T12:00:00-07:00",
        "reason": "Test compatibility routing.",
    }
    if kind == "project":
        op["operationId"] = "rename-project-occurrence"
        op["action"] = "update"
        del op["completedAt"]
        op["after"] = {"title": "Renamed project occurrence"}
    result = apply(make_plan(server, [op]), client, HistoryStore(tmp_path))
    assert calls == ["task-0"] and not server.batches
    assert result.receipt.operations[0].outcome == "applied-api-compatibility"
    assert server.documents["series"] == original["series"]
    assert server.documents["task-1"] == original["task-1"]
    if kind == "project":
        assert server.documents["task-0"]["title"] == "Renamed project occurrence"
        assert server.documents["task-0"]["day"] == original["task-0"]["day"]
        assert result.receipt.operations[0].desiredFields == {"title": "Renamed project occurrence"}
    assert (
        server.documents["task-1"]["done"] is not True
        if "done" in server.documents["task-1"]
        else True
    )
