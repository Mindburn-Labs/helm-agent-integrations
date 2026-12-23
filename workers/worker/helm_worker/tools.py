"""The HELM tool server, spoken to directly, so that a lost answer is never mistaken for a failure.

The gateway answers a repeated call of the same episode with the original attempt. A call whose
answer was lost is therefore sent again as it was. If that fails too, its outcome is unknown, and
no later refusal makes it known: only an answer to the call itself does.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx
from helm_worker_contract import ToolResult
from helm_worker_runtime import EpisodeFailed

PROTOCOL = "2025-06-18"
# The gateway lets one call run for five minutes. A client that leaves earlier loses its answer.
CALL_SECONDS, CONNECT_SECONDS = 330.0, 30.0
PAUSES = (1.0, 5.0)
LONGEST_ANSWER = 8 * 1024 * 1024

LOST = (
    "The answer to this call was lost, so its outcome is unknown. HELM checks what happened. "
    "Do not repeat the call."
)
LOST_READ = "The answer to this call was lost. It changes nothing, so you can send it again."
TOO_LONG = "The answer to this call is too long to read. Ask for less."
_INTERNAL_ERROR = -32603
# The first of these in any part counts: a person can decide about an act only when its state is known.
_OPEN = ("unknown", "reconciling", "escalated")
_NAMES_OPEN = re.compile(rf'"status"\s*:\s*"(?:{"|".join(_OPEN)})"', re.IGNORECASE)
# What a result must contain. A reply without it does not say what happened.
_RESULT = {"initialize": "protocolVersion", "tools/list": "tools", "tools/call": "content"}


class _NoAnswer(Exception):
    """The gateway may or may not have acted on the request."""


class _NotSent(_NoAnswer):
    """No connection was made, so the gateway never saw the request."""


class _TooLong(_NoAnswer):
    """The gateway answered with more than the worker takes in. Asking again brings the same."""


def _said(texts: list[str]) -> dict[str, Any]:
    """What a text-only answer to an act says. An act that is open in one part is open."""
    found: list[dict[str, Any]] = []
    for text in texts:
        try:
            part = json.loads(text)
        except (ValueError, RecursionError):
            part = None
        if not isinstance(part, dict):
            part = {"status": "unknown"} if _NAMES_OPEN.search(text) else {}
        found.append(part)
    stated = [part for part in found if "status" in part]
    for state in _OPEN:
        same = [part for part in stated if str(part["status"]).lower() == state]
        if same:  # the part that names the attempt says the most
            return max(same, key=lambda part: bool(part.get("attempt_id")))
    return stated[0] if stated else {}


class HelmTools:
    def __init__(self, http: httpx.AsyncClient, url: str) -> None:
        self._http, self._url, self._ids = http, url, 0
        accept = "application/json, text/event-stream"
        self._headers = {"Accept": accept, "Accept-Encoding": "identity"}
        # The tools that change nothing and give the same answer to the same question. A tool that only
        # reads can still take the next thing from a queue, so one hint alone is not enough.
        self.reads: set[str] = set()

    async def _exchange(self, message: dict[str, Any]) -> tuple[httpx.Response, bytes]:
        limits, body = httpx.Timeout(CALL_SECONDS, connect=CONNECT_SECONDS), bytearray()
        async with self._http.stream(
            "POST", self._url, json=message, headers=self._headers, timeout=limits
        ) as response:
            if response.status_code >= 500 or response.status_code == 408:
                raise _NoAnswer
            if response.status_code >= 400:
                # Refused before the gateway looked at the call, for example an ended token.
                raise EpisodeFailed(
                    "TOOL_ERROR",
                    f"The tool server refused the worker: HTTP {response.status_code}.",
                )
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > LONGEST_ANSWER:
                    raise _TooLong
        return response, bytes(body)

    async def _post(self, message: dict[str, Any]) -> tuple[httpx.Response, bytes]:
        try:
            return await asyncio.wait_for(self._exchange(message), CALL_SECONDS)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise _NotSent from exc
        except (httpx.RequestError, asyncio.TimeoutError) as exc:
            raise _NoAnswer from exc

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """The result of a request, or its JSON-RPC error under the key `error`."""
        self._ids += 1
        message = {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params}
        seen = False  # an earlier try may have reached the gateway
        for pause in (*PAUSES, None):
            try:
                response, body = await self._post(message)
                answer = json.loads(body)
                result, error = answer.get("result"), answer.get("error")
                if isinstance(result, dict) and _RESULT[method] in result:
                    if method == "initialize" and (ident := response.headers.get("mcp-session-id")):
                        self._headers["Mcp-Session-Id"] = ident
                    return result
                if isinstance(error, dict) and error.get("code") != _INTERNAL_ERROR and not seen:
                    return {"error": error}
                seen = True
            except EpisodeFailed as exc:
                if seen:
                    raise _NoAnswer from exc
                raise
            except _TooLong:
                raise
            except _NotSent:
                pass
            except (_NoAnswer, ValueError, AttributeError, RecursionError):
                seen = True
            if pause is not None:
                await asyncio.sleep(pause)
        raise _NoAnswer if seen else _NotSent

    async def open(self) -> list[dict[str, Any]]:
        """Start the session and return the tools of this seat."""
        client = {"name": "helm-worker", "version": "0.1.0"}
        try:
            started = await self._request(
                "initialize",
                {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": client},
            )
            self._headers["MCP-Protocol-Version"] = str(started["protocolVersion"])
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools: list[dict[str, Any]] = (await self._request("tools/list", {}))["tools"]
        except (_NoAnswer, KeyError) as exc:
            raise EpisodeFailed("TOOL_ERROR", "The tool server did not answer.") from exc
        for tool in tools:
            hints = tool.get("annotations") or {}
            if hints.get("readOnlyHint") is True and hints.get("idempotentHint") is True:
                self.reads.add(tool["name"])
        return tools

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        try:
            result = await self._request("tools/call", {"name": name, "arguments": arguments})
        except _NotSent as exc:
            raise EpisodeFailed("TOOL_ERROR", "The tool server could not be reached.") from exc
        except _NoAnswer as exc:
            if name in self.reads:
                return ToolResult(True, {}, TOO_LONG if isinstance(exc, _TooLong) else LOST_READ)
            lost = {"status": "unknown", "message": LOST}
            return ToolResult(True, lost, json.dumps(lost))
        if "error" in result:
            return ToolResult(True, {}, str(result["error"].get("message") or "refused"))
        parts = result["content"] if isinstance(result["content"], list) else []
        texts = [
            str(p.get("text")) for p in parts if isinstance(p, dict) and p.get("type") == "text"
        ]
        structured = result.get("structuredContent")
        text = "\n".join(texts) or (
            "" if structured is None else json.dumps(structured, ensure_ascii=False)
        )
        if not isinstance(structured, dict):
            # The text of a read is what somebody wrote, and no word in it is the state of an act.
            structured = {} if name in self.reads else _said(texts)
        return ToolResult(bool(result.get("isError")), structured, text)
