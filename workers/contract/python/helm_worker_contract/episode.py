"""The helm.episode.v1 payload: parsing, validation and the prompts derived from it."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .constants import (
    EPISODE_MEDIA_TYPE,
    GET_TOOL,
    REPORT_TOOL,
    REQUEST_CAPABILITY_TOOL,
    REQUEST_INPUT_TOOL,
    REVIEW_TOOL,
)
from .schemas import schema_issues


class EpisodeError(Exception):
    """The episode cannot be run. `code` is a helm.episode.status.v1 error code."""

    def __init__(self, code: str, message: str, issues: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.issues = tuple(issues)


@dataclass(frozen=True, slots=True)
class Seat:
    id: str
    key: str
    principal_id: str
    instructions: str
    role: str = ""
    team: str = ""


@dataclass(frozen=True, slots=True)
class Tools:
    mcp_url: str
    allowed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Model:
    base_url: str
    api: str
    model: str
    max_output_tokens: int


@dataclass(frozen=True, slots=True)
class Episode:
    episode_id: str
    work_item_id: str
    seat: Seat
    goal: str
    tools: Tools
    model: Model
    credentials_env: str
    deadline: datetime
    continuation: int = 0
    organization_id: str = ""
    organization_version_id: str = ""
    context: Mapping[str, Any] = field(default_factory=dict)
    acceptance: Mapping[str, Any] = field(default_factory=dict)
    budget: Mapping[str, Any] = field(default_factory=dict)
    evaluation: Mapping[str, str] | None = None
    settle: bool = False

    def seconds_left(self, now: datetime | None = None) -> float:
        return (self.deadline - (now or datetime.now(timezone.utc))).total_seconds()


_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$")
_FRACTION = re.compile(r"\.(\d+)")


def parse_rfc3339(value: str) -> datetime:
    """Parse an RFC 3339 instant into an aware UTC datetime (ValueError when malformed)."""
    text = value.strip()
    if not _RFC3339.match(text):
        raise ValueError(f"not an RFC 3339 date-time with a UTC offset: {value!r}")
    text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    # datetime.fromisoformat before 3.11 accepts only 3 or 6 fractional digits.
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except OverflowError as exc:  # the first or the last hours that a datetime can hold
        raise ValueError(f"not a time that can be used: {value!r}") from exc


def parse_episode(value: object) -> Episode:
    """Validate `value` against helm.episode.v1 and return the typed episode.

    Raises EpisodeError(INVALID_EPISODE) when it does not conform.
    """
    issues = schema_issues("episode.v1", value)
    if issues:
        raise EpisodeError("INVALID_EPISODE", "episode does not match helm.episode.v1", issues)
    assert isinstance(value, dict)
    try:
        deadline = parse_rfc3339(value["deadline"])
        if clock := value.get("context", {}).get("helm_clock"):
            parse_rfc3339(clock["now"])
    except ValueError as exc:
        raise EpisodeError(
            "INVALID_EPISODE", "an episode time is not an RFC 3339 instant", [str(exc)]
        ) from exc
    seat = value["seat"]
    tools = value["tools"]
    model = value["model"]
    organization = value.get("organization", {})
    return Episode(
        episode_id=value["episode_id"],
        work_item_id=value["work_item_id"],
        continuation=value.get("continuation", 0),
        evaluation=value.get("evaluation"),
        # An evaluator judges one report. It has no other work to go on with.
        settle=value.get("open_outcomes") == "settle" and "evaluation" not in value,
        organization_id=organization.get("id", ""),
        organization_version_id=organization.get("version_id", ""),
        seat=Seat(
            id=seat["id"],
            key=seat["key"],
            principal_id=seat["principal_id"],
            instructions=seat["instructions"],
            role=seat.get("role", ""),
            team=seat.get("team", ""),
        ),
        goal=value["goal"],
        context=value.get("context", {}),
        acceptance=value.get("acceptance", {}),
        tools=Tools(mcp_url=tools["mcp_url"], allowed=tuple(tools["allowed"])),
        model=Model(
            base_url=model["base_url"].rstrip("/"),
            api=model["api"],
            model=model["model"],
            max_output_tokens=model["max_output_tokens"],
        ),
        budget=value.get("budget", {}),
        deadline=deadline,
        credentials_env=value["credentials"]["env"],
    )


def find_episode_part(parts: Sequence[Mapping[str, Any]]) -> Any:
    """Return the JSON of the episode data part of an A2A message, or None when absent."""
    for part in parts:
        if part.get("mediaType") == EPISODE_MEDIA_TYPE and "data" in part:
            return part["data"]
    return None


def episode_from_message(message: Mapping[str, Any]) -> Episode:
    """Extract and parse the episode from a wire-format A2A message (a dict with `parts`)."""
    raw = find_episode_part(message.get("parts", []))
    if raw is None:
        raise EpisodeError(
            "INVALID_EPISODE",
            f"message has no {EPISODE_MEDIA_TYPE} data part",
        )
    return parse_episode(raw)


def require_supported_api(episode: Episode, supported: Sequence[str]) -> None:
    """Raise EpisodeError(UNSUPPORTED_MODEL_API) unless the adapter can speak episode.model.api."""
    if episode.model.api not in supported:
        raise EpisodeError(
            "UNSUPPORTED_MODEL_API",
            f"this worker supports {', '.join(supported)}; the episode asks for {episode.model.api}",
        )


def bound_targets(episode: Episode) -> dict[str, str]:
    """The target of each tool whose target the episode fixes, so the model never chooses it.

    The episode's own work for helm_work_get, helm_work_report and helm_work_request_input,
    its organization for helm_org_request_capability, and, in an evaluation episode, the
    original work it judges for helm_work_review. Every other target (a delegation, a team,
    a manager's review of a delegated child) stays the model's choice.
    """
    own = "work:" + episode.work_item_id
    targets = {GET_TOOL: own, REPORT_TOOL: own, REQUEST_INPUT_TOOL: own}
    if episode.organization_id:
        targets[REQUEST_CAPABILITY_TOOL] = "org:" + episode.organization_id
    if episode.evaluation is not None:
        targets[REVIEW_TOOL] = "work:" + episode.evaluation["work_item_id"]
    return targets


STOP = (
    'When a tool returns status "escalated", '
    "a human must decide first: stop, and do not retry, work around it, or call other tools."
)
SETTLE = (
    'Status "escalated" means that a person must decide first. Status "reconciling" or "unknown" '
    "means that HELM does not know yet whether the act happened. In both cases do not repeat the "
    "act in any form, do not work around it, and tell nobody that it is done. Leave that one thing "
    "open, name it in your report, and go on with the rest of the work."
)


def _clock_rule(clock: dict[str, str]) -> str:
    zone, now = None, parse_rfc3339(clock["now"])
    try:
        # A name from outside is shown only when it is a real one, so no sentence comes in with it.
        zone = ZoneInfo(clock["time_zone"])
        now = now.astimezone(zone)
    except (KeyError, ValueError, OSError):
        pass
    return (
        f"- This session starts on {now.strftime('%A')}, {now.isoformat(timespec='seconds')}"
        + (f", in the time zone {zone}. " if zone else ". ")
        + "Take the day and the time from this line and from the times that HELM gives you, never from "
        "your own belief. "
        + (
            'A word such as "today" means the day in that time zone, unless the person names another place.'
            if zone
            else "The time zone of the organization is not known here. Look for it in what you know about "
            "the organization before you name a day or an hour."
        )
    )


def build_prompts(episode: Episode) -> tuple[str, str]:
    """The system prompt and first user message every adapter gives its model."""
    who = f'seat "{episode.seat.key}"'
    if episode.seat.role:
        who += f" ({episode.seat.role}"
        who += f", team {episode.seat.team})" if episode.seat.team else ")"
    system = "\n".join(
        [
            f"You are the agent for {who} in a HELM organization.",
            "",
            episode.seat.instructions.strip(),
            "",
            "Runtime bindings supplied by HELM:",
            f"- Work target: work:{episode.work_item_id}",
            f"- Episode ID: {episode.episode_id}",
            f"- Seat ID: {episode.seat.id}",
            f"- Organization ID: {episode.organization_id}",
            f"- Organization version ID: {episode.organization_version_id}",
            "",
            "Rules:",
            "- You act only through the tools provided. They are the only way to read or change anything.",
            "- Use the work target above for helm_work_get, helm_work_report and helm_work_request_input. "
            "Never substitute a seat key or display name for an ID. Use actual IDs returned by HELM for other targets; "
            "knowing an ID does not grant permission.",
            "- If helm_work_get is available, read your bound work before acting. Its context, outcome, children "
            "and attempt results describe the current work. "
            + (
                "The evaluation evidence contains the original work to judge."
                if episode.evaluation is not None
                else "Report your own contribution for review; a report does not itself accept the business outcome. If your bound work names an agent evaluator, submit your draft with helm_work_report first; HELM dispatches that evaluator after your report. Do not wait for the reviewer or ask to assign it before submitting your own contribution."
            ),
            "- Every tool call is a proposal to the HELM gateway. "
            + (SETTLE if episode.settle else STOP),
            (
                "- This is an independent evaluation. Read your bound work with helm_work_get; its evaluation "
                "contains the original work, child states, authenticated attempts and applied report. Judge that evidence against its criteria. "
                f"Call helm_work_review on work:{episode.evaluation['work_item_id']} with accept or reject and "
                "a specific reason. Stop after the applied review. Do not report your own work or execute the producer's task."
                if episode.evaluation is not None
                else "- When your work is finished, or you cannot continue, call helm_work_report exactly once "
                "with status done, blocked or failed and a short summary. The episode is not complete until you do."
            ),
            *([_clock_rule(clock)] if (clock := episode.context.get("helm_clock")) else []),
            f"- Finish before {episode.deadline.strftime('%Y-%m-%dT%H:%M:%SZ')}.",
        ]
    ).strip()
    user_lines = ["Goal:", episode.goal.strip()]
    brief = str(episode.context.get("brief", "")).strip()
    if brief:
        user_lines += ["", "Brief:", brief]
    criteria = str(episode.acceptance.get("criteria", "")).strip()
    if criteria:
        user_lines += ["", "Acceptance criteria:", criteria]
    required = episode.acceptance.get("required_effects") or []
    if required:
        user_lines += ["", "Required effects: " + ", ".join(required)]
    for key, title in (
        ("prior_episodes", "Earlier episodes"),
        ("attempt_results", "Results of earlier attempts"),
        ("children", "Delegated work"),
        ("helm_input_answers", "Authenticated human answers"),
        ("helm_review_children", "Children awaiting your review (work IDs)"),
    ):
        items = episode.context.get(key) or []
        if items:
            user_lines += [
                "",
                f"{title}:",
                json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            ]
    return system, "\n".join(user_lines)


__all__ = [
    "Episode",
    "EpisodeError",
    "Model",
    "Seat",
    "Tools",
    "bound_targets",
    "build_prompts",
    "episode_from_message",
    "find_episode_part",
    "parse_episode",
    "parse_rfc3339",
    "require_supported_api",
]
