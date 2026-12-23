"""The two model APIs the worker speaks. Each dialect builds a request, reads its stream and
appends a turn and its tool results to the history in the API's own shape.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from helm_worker_contract import Model

CUT_OFF = (
    "This call was not sent, because your answer reached its length limit. "
    "Send the call again with less text."
)
NOT_JSON = "This call was not sent, because its arguments are not a JSON object. Send it again."

_CACHE = {"type": "ephemeral"}
# The members of a Responses output item that the gateway accepts back as input.
_BACK = {
    "message": ("type", "id", "role", "content", "status"),
    "function_call": ("type", "id", "call_id", "name", "arguments", "status"),
    "reasoning": ("type", "id", "summary", "content", "encrypted_content", "status"),
}


class StreamError(Exception):
    """The provider ended a stream with an error, or without an end."""


@dataclass(frozen=True, slots=True)
class Call:
    id: str
    name: str
    arguments: dict[str, Any]
    # Why the call must not be sent. The model gets this text as the call's error.
    problem: str | None = None


@dataclass(slots=True)
class Turn:
    """One whole answer. `native` is what the API wants back in the next request."""

    native: list[dict[str, Any]]
    text: str = ""
    calls: list[Call] = field(default_factory=list)
    stop: Literal["done", "length", "refusal"] = "done"


@dataclass(frozen=True, slots=True)
class Answer:
    """What the model gets back for one call."""

    call: Call
    text: str
    is_error: bool = False


def _arguments(raw: str) -> tuple[dict[str, Any], str | None]:
    try:
        value = json.loads(raw or "{}")
        # NaN and half of a surrogate pair parse here, but no request can carry them.
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    except ValueError:
        return {}, NOT_JSON
    return (value, None) if isinstance(value, dict) else ({}, NOT_JSON)


class Messages:
    """Anthropic Messages, with the prompt cache on the fixed prefix and on the last message."""

    path = "/v1/messages"

    def start(self, user: str) -> list[dict[str, Any]]:
        return [{"role": "user", "content": [{"type": "text", "text": user}]}]

    def body(
        self, model: Model, system: str, history: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        # The marker moves with the last message and is never stored in the history.
        last = history[-1]
        content = [*last["content"][:-1], {**last["content"][-1], "cache_control": _CACHE}]
        return {
            "model": model.model,
            "max_tokens": model.max_output_tokens,
            "system": [{"type": "text", "text": system, "cache_control": _CACHE}],
            "messages": [*history[:-1], {**last, "content": content}],
            "tools": [
                {"name": t["name"], "description": t["description"], "input_schema": t["schema"]}
                for t in tools
            ],
            "stream": True,
        }

    def read(self, events: Iterable[dict[str, Any]]) -> Turn:
        blocks: dict[int, dict[str, Any]] = {}
        partial: dict[int, str] = {}
        stop: str | None = None
        ended = False
        for event in events:
            kind = event.get("type")
            if kind == "error":
                raise StreamError(str((event.get("error") or {}).get("type") or "error"))
            if kind == "content_block_start":
                blocks[event["index"]] = dict(event["content_block"])
            elif kind == "content_block_delta":
                index, delta = event["index"], event["delta"]
                if delta["type"] == "input_json_delta":
                    partial[index] = partial.get(index, "") + delta["partial_json"]
                    continue
                for name in ("text", "thinking", "signature"):
                    if delta["type"] == f"{name}_delta":
                        blocks[index][name] = (blocks[index].get(name) or "") + delta[name]
            elif kind == "message_delta":
                stop = event["delta"].get("stop_reason") or stop
            elif kind == "message_stop":
                ended = True
        if not ended or stop is None:
            raise StreamError("the stream ended early")

        turn = Turn([])
        if stop not in ("tool_use", "end_turn", "stop_sequence"):
            # Every other reason, known or new, means that the answer is not whole.
            turn.stop = "refusal" if stop == "refusal" else "length"
        for index in sorted(blocks):
            block = blocks[index]
            if block["type"] == "text":
                if not block.get("text"):
                    continue  # the API refuses an empty text block in the next request
                block = {"type": "text", "text": block["text"]}
                turn.text += block["text"]
            elif block["type"] == "tool_use":
                raw = partial.get(index) or json.dumps(block.get("input") or {})
                arguments, problem = _arguments(raw)
                if turn.stop == "length":
                    problem = CUT_OFF
                block = {
                    "type": "tool_use",
                    "id": block["id"],
                    "name": block["name"],
                    "input": arguments,
                }
                turn.calls.append(Call(block["id"], block["name"], arguments, problem))
            turn.native.append(block)
        return turn

    def extend(
        self, history: list[dict[str, Any]], turn: Turn, answers: list[Answer], note: str | None
    ) -> None:
        if turn.native:
            history.append({"role": "assistant", "content": turn.native})
        content: list[dict[str, Any]] = [
            {
                "type": "tool_result",
                "tool_use_id": a.call.id,
                "content": a.text,
                **({"is_error": True} if a.is_error else {}),
            }
            for a in answers
        ]
        if note:
            content.append({"type": "text", "text": note})
        history.append({"role": "user", "content": content})


class Responses:
    """OpenAI Responses without stored state: reasoning travels back encrypted."""

    path = "/v1/responses"

    def start(self, user: str) -> list[dict[str, Any]]:
        return [{"role": "user", "content": user}]

    def body(
        self, model: Model, system: str, history: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "model": model.model,
            "max_output_tokens": model.max_output_tokens,
            "instructions": system,
            "input": history,
            "tools": [
                {
                    "type": "function",
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["schema"],
                    "strict": False,
                }
                for t in tools
            ],
            "include": ["reasoning.encrypted_content"],
            "store": False,
            "stream": True,
        }

    def read(self, events: Iterable[dict[str, Any]]) -> Turn:
        response: dict[str, Any] | None = None
        whole = False
        for event in events:
            kind = event.get("type")
            if kind in ("response.completed", "response.incomplete"):
                response, whole = event["response"], kind == "response.completed"
            elif kind in ("response.failed", "error"):
                detail = (event.get("response") or {}).get("error") or event
                raise StreamError(str(detail.get("code") or "error"))
        if response is None:
            raise StreamError("the stream ended early")

        turn = Turn([])
        reason = (response.get("incomplete_details") or {}).get("reason")
        if reason or not whole:
            turn.stop = "refusal" if reason == "content_filter" else "length"
        output = response.get("output") or []
        for item in output:
            if item["type"] not in _BACK:
                continue
            item = {k: item[k] for k in _BACK[item["type"]] if item.get(k) is not None}
            if item["type"] == "reasoning" and not item.get("encrypted_content"):
                continue
            if item["type"] == "message":
                if not item["content"]:
                    continue
                for part in item["content"]:
                    if part["type"] == "refusal":
                        turn.stop = "refusal"
                    turn.text += part.get("text") or ""
            elif item["type"] == "function_call":
                arguments, problem = _arguments(item["arguments"])
                if turn.stop == "length":
                    problem = CUT_OFF
                if problem:
                    item = {**item, "arguments": json.dumps(arguments)}
                turn.calls.append(Call(item["call_id"], item["name"], arguments, problem))
            turn.native.append(item)
        return turn

    def extend(
        self, history: list[dict[str, Any]], turn: Turn, answers: list[Answer], note: str | None
    ) -> None:
        history.extend(turn.native)
        history.extend(
            {"type": "function_call_output", "call_id": a.call.id, "output": a.text}
            for a in answers
        )
        if note:
            history.append({"role": "user", "content": note})


DIALECTS: dict[str, Messages | Responses] = {
    "anthropic-messages": Messages(),
    "openai-responses": Responses(),
}
