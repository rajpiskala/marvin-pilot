"""Read-only forecast for the simplest completion-coupled recurrence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from marvin_pilot.completion import completion_fields, completion_local_date
from marvin_pilot.duration import milliseconds_to_duration
from marvin_pilot.errors import LivePreconditionError
from marvin_pilot.models.plan_v1 import CompleteOperation, CreateOperation, DailyEchoLink


@dataclass(frozen=True, slots=True)
class DailyEchoForecast:
    action: Literal["create", "reschedule", "keep"]
    day: date
    existing_id: str | None = None


def forecast_daily_echo(
    source: dict[str, Any],
    series: dict[str, Any],
    open_occurrences: list[dict[str, Any]],
    *,
    completed_day: date,
    today: date,
    paused: bool,
) -> DailyEchoForecast:
    """Forecast a supported fixed-day echo without making writes."""
    source_id = source.get("_id")
    series_id = series.get("_id")
    if (
        not isinstance(source_id, str)
        or not source_id
        or not isinstance(series_id, str)
        or not series_id
        or source.get("db") != "Tasks"
        or source.get("echo") is not True
        or source.get("recurring") is not True
        or source.get("recurringTaskId") != series_id
        or source.get("done") is not False
        or source.get("deletedAt") not in (None, "")
        or source.get("_conflicts")
        or series.get("db") != "RecurringTasks"
        or series.get("recurringType") != "task"
        or series.get("type") != "echo"
        or series.get("deletedAt") not in (None, "")
        or series.get("_conflicts")
    ):
        raise LivePreconditionError(
            "daily echo requires an exact open occurrence and active series"
        )
    # Marvin retains repeat and customRecurrence when changing cadence.
    # Only echoDays determines the interval for type=echo.
    interval = series.get("echoDays", 1)
    if (
        paused
        or type(interval) is not int
        or interval not in (1, 7)
        or series.get("limitToWeekdays")
        or series.get("endDate")
    ):
        raise LivePreconditionError(
            "only an unpaused one-day or seven-day echo without restrictions is supported"
        )
    try:
        scheduled = date.fromisoformat(source["day"])
    except (KeyError, TypeError, ValueError) as exc:
        raise LivePreconditionError("echo requires a scheduled occurrence") from exc
    if scheduled > completed_day or completed_day > today:
        raise LivePreconditionError("echo completion must fall between the scheduled day and today")
    if interval == 1 and scheduled != completed_day:
        raise LivePreconditionError(
            "daily echo requires a completion date matching the current scheduled day"
        )
    # Echo intervals count local calendar days from actual completion, not
    # from the occurrence's original day or a stored weekday preference.
    following_day = max(today, completed_day + timedelta(days=interval))
    candidates = []
    for occurrence in open_occurrences:
        if occurrence.get("_id") == source_id:
            continue
        if (
            occurrence.get("db") != "Tasks"
            or occurrence.get("recurringTaskId") != series_id
            or occurrence.get("done") is not False
            or occurrence.get("echo") is not True
            or occurrence.get("recurring") is not True
            or occurrence.get("deletedAt") not in (None, "")
            or occurrence.get("_conflicts")
            or not isinstance(occurrence.get("_id"), str)
            or not occurrence["_id"]
        ):
            raise LivePreconditionError(
                "daily echo successor candidate is not an exact open instance"
            )
        candidates.append(occurrence)
    if not candidates:
        return DailyEchoForecast("create", following_day)
    if len(candidates) > 1:
        raise LivePreconditionError("more than one open echo successor; cannot choose safely")
    candidate = candidates[0]
    return DailyEchoForecast(
        "keep" if candidate.get("day") == following_day.isoformat() else "reschedule",
        following_day,
        candidate["_id"],
    )


def echo_day(timezone: str, now_ms: int, completed_at: str) -> date:
    try:
        local = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise LivePreconditionError("echo continuation requires a valid IANA timezone") from exc
    instant = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
    if instant.astimezone(local).date().isoformat() != completion_local_date(completed_at):
        raise LivePreconditionError("echo completion timestamp and timezone disagree")
    return datetime.fromtimestamp(now_ms / 1000, local).date()


def _simple_successor_fields(source, series, next_day: date, reader) -> dict[str, Any]:
    """Reflect only template fields that the initial daily-echo scope can preserve."""
    title = series.get("title")
    if not isinstance(title, str) or not title or "$" in title:
        raise LivePreconditionError("echo continuation cannot resolve recurring magic words")
    unsupported_template = (
        "subtasks",
        "subtaskList",
        "dueDate",
        "startDate",
        "endDate",
        "isReward",
        "rewardPoints",
        "isStarred",
        "isFrogged",
        "taskSize",
        "sectionId",
        "dailySection",
        "bonusSection",
        "timeBlockSection",
        "reminder",
        "remindAt",
    )
    unsupported_source = (
        "subtasks",
        "reviewDate",
        "sectionId",
        "dailySection",
        "bonusSection",
        "timeBlockSection",
        "reminder",
        "remindAt",
        "calId",
        "calURL",
        "times",
        "duration",
        "dependsOn",
        "savedItemId",
        "pinId",
        "attachments",
        "workedOnAt",
    )
    unsupported = [f"series.{key}" for key in unsupported_template if series.get(key)] + [
        f"source.{key}" for key in unsupported_source if source.get(key)
    ]
    for key in ("dueIn", "startIn", "endIn"):
        offset = series.get(key)
        if type(offset) in (int, float) and (key == "startIn" or offset >= 0):
            unsupported.append(f"series.{key}")
    if unsupported:
        raise LivePreconditionError(
            "echo continuation cannot preserve these fields: " + ", ".join(unsupported),
            check="echo-unsupported-fields",
        )
    if "(copy this note)" in (source.get("note") or ""):
        raise LivePreconditionError("echo continuation cannot preserve special note-copy behavior")
    fields: dict[str, Any] = {"title": title, "scheduledDate": next_day.isoformat()}
    # Marvin applies the recurrence's placement after copying the old occurrence.
    # A per-occurrence override stays on that occurrence; it is not inherited.
    custom_section = series.get("customSection")
    if custom_section not in (None, ""):
        if (
            not isinstance(custom_section, str)
            or not custom_section.strip()
            or len(custom_section) > 500
        ):
            raise LivePreconditionError("echo recurrence has an invalid custom section")
        fields["customSectionId"] = custom_section
    parent = source.get("parentId")
    if parent not in (None, "", "root", "unassigned"):
        fields["parent"] = {"id": parent}
    elif parent == "root":
        raise LivePreconditionError("echo continuation requires a normalized task parent")
    if series.get("note"):
        fields["note"] = series["note"]
    labels = series.get("labelIds")
    if labels is not None and (
        not isinstance(labels, list)
        or any(not isinstance(identifier, str) or not identifier.strip() for identifier in labels)
        or len(set(labels)) != len(labels)
    ):
        raise LivePreconditionError("echo recurrence has invalid label references")
    if labels:
        # Native echo copies the template's ordered label IDs, including labels in
        # groups. Source-only labels stay on the completed occurrence.
        known = {
            label["_id"]
            for label in reader.get_labels()
            if "_id" in label and label.get("deletedAt") in (None, "")
        }
        if any(identifier not in known for identifier in labels):
            raise LivePreconditionError(
                "echo successor references a label no longer available in Marvin",
                check="echo-successor-labels",
            )
        fields["labels"] = [{"id": identifier} for identifier in labels]
    estimate = series.get("timeEstimate")
    if estimate is None:
        estimate = source.get("timeEstimate") or 0
    if estimate:
        try:
            fields["estimatedTimeDuration"] = milliseconds_to_duration(estimate)
        except ValueError as exc:
            raise LivePreconditionError("echo successor estimate is not representable") from exc
    return fields


def _echo_context(reader, source_id: str, series_id: str):
    get_context = getattr(reader, "get_echo_context", None)
    if not callable(get_context):
        raise LivePreconditionError("echo continuation requires the experimental DB engine")
    source, series, siblings, paused = get_context(source_id, series_id)
    if source is None or series is None or not series.get("_rev"):
        raise LivePreconditionError("echo occurrence or recurrence revision could not be verified")
    return source, series, siblings, paused


def prepare_echo_link(
    operation, reader, *, now_ms: int, timezone: str, successor_id: str, source_revision: Any
):
    recurrence = operation.target.recurrence
    if recurrence is None:
        raise LivePreconditionError("echo continuation requires an explicitly resolved occurrence")
    source, series, siblings, paused = _echo_context(
        reader, operation.target.id, recurrence.seriesId
    )
    if not isinstance(source_revision, str) or not source_revision:
        raise LivePreconditionError("echo completion requires an exact source database revision")
    if source.get("_rev") != source_revision:
        raise LivePreconditionError("echo source changed during preparation; prepare again")
    if source.get("day") != recurrence.scheduledDate:
        raise LivePreconditionError("echo occurrence scheduled date changed")
    if (
        series.get("title") != recurrence.seriesTitle
        or source.get("title") != operation.target.title
    ):
        raise LivePreconditionError("echo occurrence or recurrence title changed")
    today = echo_day(timezone, now_ms, operation.completedAt)
    completed = date.fromisoformat(completion_local_date(operation.completedAt))
    forecast = forecast_daily_echo(
        source, series, siblings, completed_day=completed, today=today, paused=paused
    )
    if forecast.action != "create":
        raise LivePreconditionError(
            "echo series already has a successor; moving it is not supported"
        )
    link = DailyEchoLink(
        sourceId=operation.target.id,
        sourceRevision=source_revision,
        seriesId=recurrence.seriesId,
        seriesRevision=series["_rev"],
        successorId=successor_id,
        reviewedOn=today.isoformat(),
        completedOn=completed.isoformat(),
        completedAt=operation.completedAt,
        successorDay=forecast.day.isoformat(),
        timezone=timezone,
        **({"intervalDays": 7} if series.get("echoDays") == 7 else {}),
    )
    return link, _simple_successor_fields(source, series, forecast.day, reader)


def verify_echo_operation(
    operation: CompleteOperation | CreateOperation,
    reader,
    *,
    now_ms: int,
    applying: bool = False,
    predecessor: dict[str, Any] | None = None,
) -> None:
    link = operation.echoContinuation
    if link is None:
        return
    source, series, siblings, paused = _echo_context(reader, link.sourceId, link.seriesId)
    applying_successor = isinstance(operation, CreateOperation) and applying
    if (
        not applying_successor
        and link.sourceRevision is not None
        and source.get("_rev") != link.sourceRevision
    ):
        raise LivePreconditionError(
            "echo source changed after review; prepare and review again",
            check="echo-source-revision",
        )
    if series["_rev"] != link.seriesRevision:
        raise LivePreconditionError("echo recurrence changed after review")
    if series.get("echoDays", 1) != link.intervalDays:
        raise LivePreconditionError("echo interval differs from reviewed continuation")
    today = echo_day(link.timezone, now_ms, link.completedAt)
    if today.isoformat() != link.reviewedOn:
        raise LivePreconditionError("echo plan crossed a local day boundary; prepare it again")
    completed = date.fromisoformat(link.completedOn)
    if applying_successor:
        if source != predecessor:
            raise LivePreconditionError("echo predecessor changed after completion")
        if (
            source.get("done") is not True
            or source.get("day") != link.completedOn
            or source.get("doneAt") != completion_fields(link.completedAt)["doneAt"]
        ):
            raise LivePreconditionError("echo predecessor has not been completed as reviewed")
        source = {**source, "done": False}
    forecast = forecast_daily_echo(
        source, series, siblings, completed_day=completed, today=today, paused=paused
    )
    if forecast.action != "create" or forecast.day.isoformat() != link.successorDay:
        raise LivePreconditionError("echo successor state changed; prepare and review again")
    expected = _simple_successor_fields(source, series, forecast.day, reader)
    if (
        isinstance(operation, CreateOperation)
        and operation.after.model_dump(mode="json", exclude_unset=True) != expected
    ):
        raise LivePreconditionError("echo successor fields differ from the verified recurrence")
