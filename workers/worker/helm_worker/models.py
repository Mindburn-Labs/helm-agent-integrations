"""The three model APIs the worker speaks. Each dialect builds a request, reads its stream and
appends a turn and its tool results to the history in the API's own shape.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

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
    used: int = 0  # output tokens, where the answer says it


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

    def effort(self, word: str) -> dict[str, Any]:
        return {"output_config": {"effort": word}}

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
            cut = turn.stop == "length" and not block.get("signature")
            if block["type"] == "thinking" and cut:
                continue  # the answer ended inside it, and the API takes back only a whole block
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

    def say(self, history: list[dict[str, Any]], note: str) -> None:
        """Add words to what the model reads next. Nothing before them changes, so its cache holds."""
        last = history[-1]
        content = [*last["content"], {"type": "text", "text": note}]
        history[-1] = {**last, "content": content}


class Responses:
    """OpenAI Responses without stored state: reasoning travels back encrypted."""

    path = "/v1/responses"

    def effort(self, word: str) -> dict[str, Any]:
        return {"reasoning": {"effort": word}}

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
            self.say(history, note)

    def say(self, history: list[dict[str, Any]], note: str) -> None:
        history.append({"role": "user", "content": note})


class Chat:
    """OpenAI Chat Completions, the form that servers of open models share. Reasoning text is dropped:
    it is not the answer, and the gateway refuses it as a member of a message."""

    path = "/v1/chat/completions"

    def effort(self, word: str) -> dict[str, Any]:
        return {"reasoning_effort": word}

    def start(self, user: str) -> list[dict[str, Any]]:
        return [{"role": "user", "content": user}]

    def body(
        self, model: Model, system: str, history: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "model": model.model,
            # Servers of open models know this older name. Some ignore `max_completion_tokens`.
            "max_tokens": model.max_output_tokens,
            "messages": [{"role": "system", "content": system}, *history],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["schema"],
                    },
                }
                for t in tools
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }

    def read(self, events: Iterable[dict[str, Any]]) -> Turn:
        turn = Turn([])
        pieces: list[dict[str, str]] = []
        at: dict[int | None, dict[str, str]] = {}
        stop: str | None = None
        refused = False
        for event in events:
            if error := event.get("error"):
                raise StreamError(str(error.get("code") if isinstance(error, dict) else "error"))
            # Some servers count in every piece and give the total last.
            turn.used = (event.get("usage") or {}).get("completion_tokens") or turn.used
            for choice in event.get("choices") or []:  # the piece with the usage has none
                stop = choice.get("finish_reason") or stop
                delta = choice.get("delta") or {}
                turn.text += delta.get("content") or ""
                refused = refused or bool(delta.get("refusal"))
                for piece in delta.get("tool_calls") or []:
                    index, ident = piece.get("index"), piece.get("id")
                    function = piece.get("function") or {}
                    name, raw = function.get("name"), function.get("arguments") or ""
                    # A piece without an index belongs to the last call, one with only an id to its call.
                    call = at.get(index) if index is not None else (pieces[-1] if pieces else None)
                    if ident and not name and (call is None or call["id"] != ident):
                        call = next((c for c in pieces if c["id"] == ident), call)
                    if call is None and not name and not raw:
                        continue  # a closing piece that carries nothing
                    # Some servers give each call the index 0 or no index. Another name, a name with a
                    # new id, or a name with neither id nor index, starts the next call.
                    other = call and (
                        (call["name"] and name != call["name"])
                        or (ident != call["id"] if ident else index is None)
                    )
                    if call is None or (name and other):
                        call = at[index] = {"id": ident or "", "name": "", "arguments": ""}
                        pieces.append(call)
                    call["name"] = call["name"] or name or ""
                    call["arguments"] += raw if isinstance(raw, str) else json.dumps(raw)
        if stop is None or stop == "error":
            raise StreamError("the stream ended early")

        if refused or stop == "content_filter":
            turn.stop = "refusal"
        elif stop not in ("stop", "tool_calls"):
            # Every other reason, known or new, means that the answer is not whole.
            turn.stop = "length"
        native: list[dict[str, Any]] = []
        for call in pieces:
            if not call["name"]:
                raise StreamError("a call has no name")
            arguments, problem = _arguments(call["arguments"])
            if turn.stop == "length":
                problem = CUT_OFF
            # Nine letters and digits: the one form of an id that every server takes.
            ident = call["id"]
            if not ident or any(ident == made["id"] for made in native):
                ident = uuid4().hex[:9]
            raw = json.dumps(arguments) if problem else call["arguments"] or "{}"
            function = {"name": call["name"], "arguments": raw}
            native.append({"id": ident, "type": "function", "function": function})
            turn.calls.append(Call(ident, call["name"], arguments, problem))
        if turn.text or native:
            # Some servers refuse null as the content, so a turn of calls alone has an empty text.
            said = {"role": "assistant", "content": turn.text}
            turn.native.append({**said, "tool_calls": native} if native else said)
        return turn

    def extend(
        self, history: list[dict[str, Any]], turn: Turn, answers: list[Answer], note: str | None
    ) -> None:
        history.extend(turn.native)
        history.extend(
            {"role": "tool", "tool_call_id": a.call.id, "content": a.text} for a in answers
        )
        if note:
            self.say(history, note)

    def say(self, history: list[dict[str, Any]], note: str) -> None:
        # The templates of some models refuse a user message after a tool result.
        if history[-1]["role"] != "assistant":
            history[-1] = {**history[-1], "content": f"{history[-1]['content']}\n\n{note}"}
        else:
            history.append({"role": "user", "content": note})


Dialect = Messages | Responses | Chat
DIALECTS: dict[str, Dialect] = {
    "anthropic-messages": Messages(),
    "openai-responses": Responses(),
    "openai-chat-completions": Chat(),
}


def effort_setting(env: Mapping[str, str]) -> str | None:
    """How hard the model shall think. The words differ between models, so only the form is checked."""
    word = env.get("HELM_WORKER_EFFORT")
    if word is not None and not re.fullmatch("[a-z]{1,16}", word):
        raise SystemExit(
            "HELM_WORKER_EFFORT must be one lower-case word of at most 16 letters, such as high. "
            "Leave it unset for the default of the model."
        )
    return word


def unanswered_setting(env: Mapping[str, str]) -> int | None:
    """How many more model calls may bring no answer before the session ends. Unset: no bound."""
    left = env.get("HELM_WORKER_UNANSWERED_LEFT")
    if left is None:
        return None
    if not re.fullmatch("[0-9]", left):
        raise SystemExit(
            "HELM_WORKER_UNANSWERED_LEFT must be one digit. Leave it unset for no bound."
        )
    return int(left)
