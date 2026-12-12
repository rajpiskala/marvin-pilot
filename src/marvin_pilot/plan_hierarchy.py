"""Derive review paths from ordered operations without changing what they write."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal, TypeVar

from marvin_pilot.errors import PlanSemanticError
from marvin_pilot.models.plan_v1 import (
    ChangePlanV1,
    CreateOperation,
    HierarchyPathNode,
    Operation,
    OperationDisplay,
    TrashOperation,
)

Side = Literal["before", "after"]
_ROOTS = {None, "", "root", "unassigned"}
_T = TypeVar("_T")


@dataclass
class _Boundary:
    hints: dict[str, list[tuple[HierarchyPathNode, str | None]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    titles: dict[str, str] = field(default_factory=dict)
    types: dict[str, str] = field(default_factory=dict)
    parents: dict[str, str | None] = field(default_factory=dict)
    resolved: dict[str, tuple[HierarchyPathNode, str | None] | None] = field(default_factory=dict)


def _path_hint(operation: Operation, side: Side) -> list[HierarchyPathNode] | None:
    return getattr(operation.display, f"{side}Path", None)


def _parent_hint(operation: Operation, side: Side) -> tuple[bool, str | None]:
    fields = getattr(operation, side, None)
    path = _path_hint(operation, side)
    if fields is not None and "parent" in fields.model_fields_set:
        parent = None if fields.parent is None else fields.parent.id
        if path is not None:
            supplied = path[-1].id if path else None
            if supplied != parent and not (supplied is None and parent in _ROOTS):
                raise PlanSemanticError(
                    f"operation {operation.operationId!r} display.{side}Path "
                    f"does not end at its {side} parent"
                )
            if supplied is not None:
                return True, supplied  # Keep an explicitly typed Inbox rather than dropping it.
        return True, None if parent in _ROOTS else parent
    if path is not None:
        return True, path[-1].id if path else None
    return False, None


def _boundaries(operations: list[Operation]) -> tuple[_Boundary, _Boundary]:
    before, after = _Boundary(), _Boundary()
    moves: set[str] = set()
    renames: set[str] = set()
    for operation in operations:
        for side, state in (("before", before), ("after", after)):
            parent = None
            for node in _path_hint(operation, side) or ():
                state.hints[node.id].append((node, parent))
                parent = node.id

        target = operation.target
        target_id = target.id
        after.types[target_id] = target.type
        if isinstance(operation, CreateOperation):
            after.titles[target_id] = operation.after.title
            after.parents[target_id] = _parent_hint(operation, "after")[1]
            continue

        before.types.setdefault(target_id, target.type)
        before.titles.setdefault(target_id, target.title)
        parent_known, parent = _parent_hint(operation, "before")
        if parent_known:
            before.parents.setdefault(target_id, parent)
            after.parents.setdefault(target_id, parent)
        after.titles.setdefault(target_id, target.title)
        fields = getattr(operation, "after", None)
        if fields is not None and fields.title is not None:
            after.titles[target_id] = fields.title
            if fields.title != target.title:
                renames.add(target_id)
        if fields is not None and "parent" in fields.model_fields_set:
            after.parents[target_id] = _parent_hint(operation, "after")[1]
            if not parent_known or after.parents[target_id] != parent:
                moves.add(target_id)
    # An intermediate path can differ only where the plan actually moves or renames a node.
    for identifier in before.hints.keys() | after.hints.keys():
        hints = before.hints.get(identifier, []) + after.hints.get(identifier, [])
        if identifier not in moves:
            parents = [p for _, p in hints]
            parents.extend(
                s.parents[identifier] for s in (before, after) if identifier in s.parents
            )
            _unique(
                [None if p in _ROOTS else p for p in parents],
                identifier=identifier,
                side="before",
                field_name="parents",
            )
        if identifier not in renames:
            titles = [node.title for node, _ in hints]
            titles.extend(s.titles[identifier] for s in (before, after) if identifier in s.titles)
            _unique(titles, identifier=identifier, side="before", field_name="titles")
    return before, after


def _unique(values: list[_T], *, identifier: str, side: Side, field_name: str) -> _T:
    if any(value != values[0] for value in values[1:]):
        raise PlanSemanticError(
            f"cannot derive {side} hierarchy: {identifier!r} has conflicting {field_name}"
        )
    return values[0]


def _node(
    identifier: str, side: Side, state: _Boundary, other: _Boundary
) -> tuple[HierarchyPathNode, str | None] | None:
    hints = state.hints.get(identifier) or other.hints.get(identifier) or []
    # A changed container's operation fields outrank a path recorded at an
    # intermediate point. Where there is no operation, contradictions still fail.
    expected_type = state.types.get(identifier)
    if hints:
        node_type = _unique(
            [node.type for node, _ in hints], identifier=identifier, side=side, field_name="types"
        )
        if expected_type is not None and node_type != expected_type:
            raise PlanSemanticError(f"{identifier!r} conflicts with its {side} display path type")
    else:
        node_type = expected_type
    title = state.titles.get(identifier)
    if title is None and hints:
        title = _unique(
            [node.title for node, _ in hints], identifier=identifier, side=side, field_name="titles"
        )
    if node_type is None or title is None:
        return None
    if identifier in state.parents:
        parent = state.parents[identifier]
    elif hints:
        parent = _unique(
            [parent for _, parent in hints],
            identifier=identifier,
            side=side,
            field_name="parents",
        )
    else:
        return None
    data = hints[0][0].model_dump(exclude_unset=True) if hints else {"id": identifier}
    if hints:
        _unique(
            [node.order for node, _ in hints],
            identifier=identifier,
            side=side,
            field_name="order",
        )
    return HierarchyPathNode.model_validate({**data, "title": title, "type": node_type}), parent


def _resolve_path(
    target_id: str, parent: str | None, side: Side, state: _Boundary, other: _Boundary
) -> list[HierarchyPathNode] | None:
    path: list[HierarchyPathNode] = []
    seen = {target_id}
    while parent is not None:
        if parent in seen:
            raise PlanSemanticError(f"cannot derive {side} hierarchy: cycle at {parent!r}")
        seen.add(parent)
        if parent not in state.resolved:
            state.resolved[parent] = _node(parent, side, state, other)
        entry = state.resolved[parent]
        if entry is None:
            return None
        node, parent = entry
        path.append(node)
    return list(reversed(path))


def derive_plan_paths(plan: ChangePlanV1) -> ChangePlanV1:
    """Canonicalize before/after ancestor paths for authoring, not for loading."""
    before, after = _boundaries(plan.operations)
    operations = []
    for operation in plan.operations:
        display = operation.display
        changes = {}
        for side, state, other in (("before", before, after), ("after", after, before)):
            if (side == "before" and isinstance(operation, CreateOperation)) or (
                side == "after" and isinstance(operation, TrashOperation)
            ):
                continue
            key = f"{side}Path"
            hint = _path_hint(operation, side)
            if display is not None and key in display.model_fields_set and hint is None:
                continue  # An explicit unknown remains unknown.
            known, parent = _parent_hint(operation, side)
            if not known:
                if operation.target.id not in state.parents:
                    continue
                parent = state.parents[operation.target.id]
            path = _resolve_path(operation.target.id, parent, side, state, other)
            if path is None:
                if hint is not None:
                    raise PlanSemanticError(
                        f"operation {operation.operationId!r} cannot derive {side} hierarchy "
                        "from the supplied ancestor metadata"
                    )
                continue
            changes[key] = path
        if changes:
            display = (display or OperationDisplay()).model_copy(update=changes)
            operation = operation.model_copy(update={"display": display})
        operations.append(operation)
    return plan.model_copy(update={"operations": operations})
