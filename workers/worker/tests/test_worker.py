"""What the conformance kit does not reach: refusals, cut-off calls, busy providers, lost answers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import runpy
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from helm_worker_contract import EPISODE_MEDIA_TYPE, parse_episode
from helm_worker_runtime import EpisodeFailed, Session, Worker
from helm_worker_runtime.server import Task

from helm_worker import engine
from helm_worker import tools as tools_module
from helm_worker.models import (
    CUT_OFF,
    DIALECTS,
    NOT_JSON,
    Answer,
    StreamError,
    effort_setting,
    unanswered_setting,
)
from helm_worker.tools import HelmTools

REPORT = {"status": "done", "summary": "Done."}
# `work` takes the waiting out of the worker by patching asyncio.sleep.
SLEEP = asyncio.sleep
READS = {
    "helm_record_list": {"readOnlyHint": True, "idempotentHint": True},
    # It changes nothing outside, but each call takes the next event from the queue.
    "helm_event_next": {"readOnlyHint": True},
}


def sse(*events: dict[str, Any]) -> bytes:
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


def message(*blocks: dict[str, Any], stop: str = "tool_use") -> bytes:
    events: list[dict[str, Any]] = [{"type": "message_start", "message": {}}]
    for index, block in enumerate(blocks):
        shown = {**block, "input": {}} if block["type"] == "tool_use" else block
        events.append({"type": "content_block_start", "index": index, "content_block": shown})
        if block["type"] == "tool_use":
            raw = block["input"] if isinstance(block["input"], str) else json.dumps(block["input"])
            delta = {"type": "input_json_delta", "partial_json": raw}
            events.append({"type": "content_block_delta", "index": index, "delta": delta})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop}})
    return sse(*events, {"type": "message_stop"})


def use(name: str, arguments: Any, ident: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": ident, "name": name, "input": arguments}


DONE = message(use("helm_work_report", {"arguments": REPORT, **REPORT}))
MAIL = message(use("helm_mail_send", {"to": "a@b.test"}))


class Tools:
    """The HELM tool server over HTTP: records each request and answers calls from a list."""

    def __init__(self, *results: Any) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.ids: list[int] = []
        self.results = list(results)

    def answer(self, message: dict[str, Any]) -> httpx.Response:
        if message["method"] == "initialize":
            result: Any = {"protocolVersion": "2025-06-18"}
        elif message["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif message["method"] == "tools/list":
            schema = {"type": "object", "properties": {}}
            names = ("helm_work_report", "helm_mail_send", "helm_not_allowed", *READS)
            result = {
                "tools": [
                    {"name": n, "inputSchema": schema, "annotations": READS.get(n, {})}
                    for n in names
                ]
            }
        else:
            self.sent.append((message["params"]["name"], message["params"]["arguments"]))
            self.ids.append(message["id"])
            value = self.results.pop(0) if self.results else {"status": "succeeded"}
            if callable(value):
                value = value()
            if isinstance(value, Exception):
                raise value
            if isinstance(value, httpx.Response):
                return value
            part = {"type": "text", "text": json.dumps(value)}
            result = {"structuredContent": value, "content": [part]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


def document(seconds: float = 900, **more: Any) -> dict[str, Any]:
    deadline = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return {
        "schema": "helm.episode.v1",
        "episode_id": "e",
        "work_item_id": "w",
        "seat": {"id": "s", "key": "worker", "principal_id": "p", "instructions": "Bake."},
        "goal": "Answer the mail.",
        "tools": {
            "mcp_url": "http://helm/mcp",
            "allowed": ["helm_work_report", "helm_mail_send", *READS],
        },
        "model": {
            "base_url": "http://helm",
            "api": "anthropic-messages",
            "model": "m",
            "max_output_tokens": 100,
        },
        "credentials": {"env": "HELM_EPISODE_TOKEN"},
        "deadline": deadline.isoformat().replace("+00:00", "Z"),
        **more,
    }


def text_only(*texts: str) -> httpx.Response:
    content = [{"type": "text", "text": text} for text in texts]
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 3, "result": {"content": content}})


class WorkerTest(unittest.IsolatedAsyncioTestCase):
    async def work(
        self,
        replies: list[Any],
        tools: Tools,
        seconds: int = 900,
        effort: str | None = None,
        unanswered_left: int | None = None,
        **more: Any,
    ) -> Session:
        episode = parse_episode(document(seconds, **more))
        events: list[Any] = []
        self.events = events
        task = SimpleNamespace(cancel=SimpleNamespace(is_set=lambda: False))
        sink = SimpleNamespace(
            artifact=lambda *a: events.append(a), status=lambda *a: events.append(a)
        )
        session = Session(sink, task, episode, "token")  # type: ignore[arg-type]
        self.requests: list[dict[str, Any]] = []
        self.slept: list[float] = []
        queue = list(replies)

        def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if request.url.path == "/mcp":
                return tools.answer(body)
            self.requests.append(body)
            reply = queue.pop(0)
            if callable(reply):
                reply = reply(body)
            if isinstance(reply, Exception):
                raise reply
            return (
                reply if isinstance(reply, httpx.Response) else httpx.Response(200, content=reply)
            )

        async def sleep(seconds: float) -> None:
            self.slept.append(seconds)

        transport = httpx.MockTransport(answer)
        with patch.object(engine.asyncio, "sleep", sleep):
            async with httpx.AsyncClient(transport=transport) as http:
                await engine._work(
                    session, http, HelmTools(http, "http://helm/mcp"), effort, unanswered_left
                )
        self.assertEqual(queue, [])
        return session

    async def test_a_page_that_is_reported_fits_a_phone(self) -> None:
        line = '<meta name="viewport" content="width=device-width, initial-scale=1">'
        head = "<!doctype html><html><head><style>:root{--h-ink:#111}</style><title>A</title>"
        other = "<meta content='width=600' name=viewport>"
        for page, want in (
            (f"Here.\n{head}</head><body>x</body></html>", f"Here.\n{head}{line}</head>"),
            (f"{head}{other}</head><body>x</body></html>", f"{head}{other}</head>"),
            ("A letter about the </head> tag.", "A letter about the </head> tag."),
        ):
            tools = Tools()
            await self.work([message(use("helm_work_report", {**REPORT, "summary": page}))], tools)
            sent = tools.sent[0][1]["summary"]
            self.assertTrue(sent.startswith(want), sent)
            self.assertEqual(sent.count("viewport"), int("<title>" in page))

    async def test_refused_answer_sends_nothing(self) -> None:
        tools = Tools()
        refused = message(use("helm_mail_send", {"to": "a@b.c"}), stop="refusal")
        with self.assertRaises(EpisodeFailed) as failed:
            await self.work([refused], tools)
        self.assertEqual(failed.exception.code, "MODEL_REFUSED")
        self.assertEqual(tools.sent, [])

    async def test_cut_off_and_malformed_calls_are_not_sent(self) -> None:
        for raw, stop in (('{"to": "a@b.c", "text": "Hel', "max_tokens"), ("[1]", "tool_use")):
            tools = Tools()
            await self.work([message(use("helm_mail_send", raw), stop=stop), DONE], tools)
            self.assertEqual([name for name, _ in tools.sent], ["helm_work_report"])
            told = self.requests[1]["messages"][-1]["content"][0]
            self.assertTrue(told["is_error"])
            self.assertEqual(told["content"] == CUT_OFF, stop == "max_tokens")

    async def test_a_session_over_chat_completions(self) -> None:
        cut = chat(part('{"to": "a"}', "helm_mail_send", index=0, id="c1"), stop="length")
        done = chat(part(json.dumps(REPORT), "helm_work_report", index=0, id="c2"), stop="stop")
        model = {**document()["model"], "api": "openai-chat-completions"}
        tools = Tools()
        replies = [sse(*events) + b"data: [DONE]\n\n" for events in (cut, done)]
        session = await self.work(replies, tools, model=model)
        self.assertEqual(session.tracker.report, REPORT)
        self.assertEqual([name for name, _ in tools.sent], ["helm_work_report"])
        first, second = self.requests
        # The gateway refuses a member outside its closed list.
        self.assertEqual(
            set(first), {"model", "max_tokens", "messages", "tools", "stream", "stream_options"}
        )
        self.assertEqual([m["role"] for m in first["messages"]], ["system", "user"])
        self.assertEqual(second["messages"][:2], first["messages"])
        self.assertEqual(
            second["messages"][3], {"role": "tool", "tool_call_id": "c1", "content": CUT_OFF}
        )

    async def test_a_cut_that_a_server_calls_whole_is_not_sent(self) -> None:
        # Some servers say `tool_calls` for an answer that used up its tokens, and close its JSON.
        api = "openai-chat-completions"
        model = {**document()["model"], "api": api}
        full = {"choices": [], "usage": {"completion_tokens": model["max_output_tokens"]}}
        cut = chat(part('{"to": "a"}', "helm_mail_send", index=0, id="c1"), usage=False)
        done = chat(part(json.dumps(REPORT), "helm_work_report", index=0, id="c2"))
        tools = Tools()
        await self.work([sse(*cut, full), sse(*done)], tools, model=model)
        self.assertEqual([name for name, _ in tools.sent], ["helm_work_report"])

    async def test_whole_json_of_a_cut_off_answer_is_not_sent(self) -> None:
        # The arguments can parse although the model wanted to write more calls or more text.
        tools = Tools()
        await self.work(
            [message(use("helm_mail_send", {"to": "a"}), stop="max_tokens"), DONE], tools
        )
        self.assertEqual([name for name, _ in tools.sent], ["helm_work_report"])

    async def test_an_outage_of_a_minute_does_not_end_the_session(self) -> None:
        hurried = httpx.Response(503, headers={"retry-after": "0"})
        away = (httpx.ConnectError("down"), httpx.ConnectTimeout("dropped"))
        down = (httpx.Response(502), httpx.Response(503), httpx.Response(529))
        for failure in (*down, hurried, *away):
            tools = Tools()
            session = await self.work([failure] * 5 + [DONE], tools)
            self.assertEqual(session.tracker.report, REPORT)
            self.assertGreaterEqual(sum(self.slept), 60)
            self.assertEqual(self.slept, sorted(self.slept))
            with self.assertRaises(EpisodeFailed) as failed:
                await self.work([failure] * 6, Tools())
            self.assertEqual(failed.exception.code, "MODEL_ERROR")

    async def test_an_answer_that_may_be_paid_for_is_asked_for_only_once_more(self) -> None:
        cut = message(use("helm_mail_send", {"to": "a"}))[:-40]
        lost = (httpx.ReadTimeout("slow"), httpx.ReadError("gone"), httpx.Response(504), cut)
        for failure in lost:
            tools = Tools()
            session = await self.work([failure, DONE], tools)
            self.assertEqual(session.tracker.report, REPORT)
            self.assertEqual(len(tools.sent), 1)
            with self.assertRaises(EpisodeFailed) as failed:
                await self.work([failure, failure], Tools())
            self.assertEqual(failed.exception.code, "MODEL_ERROR")

    async def test_a_call_too_many_without_an_answer_ends_the_session(self) -> None:
        mail = message(use("helm_mail_send", {"to": "a"}))
        # The gateway says 504 when it sent the call on and no answer came.
        for gone in (httpx.ReadError("gone"), httpx.Response(504)):
            session = await self.work([gone, mail, gone, DONE], Tools(), unanswered_left=2)
            self.assertEqual(session.tracker.report, REPORT)
            for left, replies in ((2, [gone, mail, gone, mail, gone]), (0, [gone] * 6)):
                with self.assertRaises(EpisodeFailed) as failed:
                    await self.work(list(replies), Tools(), unanswered_left=left)
                self.assertEqual(failed.exception.code, "MODEL_ERROR")
                self.assertIn("brought no answer", str(failed.exception))
                self.assertEqual(len(self.requests), 5 if left else 1)
        # A provider that is down took no call, so nothing is lost.
        await self.work([httpx.Response(503), DONE], Tools(), unanswered_left=0)

    async def test_busy_provider_is_waited_for_as_it_asks(self) -> None:
        busy = httpx.Response(429, headers={"retry-after": "7"})
        await self.work([busy, busy, DONE], Tools())
        self.assertEqual(self.slept, [7.0, 7.0])
        with self.assertRaises(EpisodeFailed):
            await self.work([httpx.Response(429, headers={"retry-after": "60"})], Tools())

    async def test_gateway_refusal_is_not_repeated_or_quoted(self) -> None:
        with self.assertRaises(EpisodeFailed) as failed:
            await self.work([httpx.Response(403, text="secret detail")], Tools())
        self.assertNotIn("secret", failed.exception.message)

    async def test_money_that_ended_has_its_own_code(self) -> None:
        for status, reason, code in (
            (403, "BUDGET_EXCEEDED", "BUDGET_EXCEEDED"),
            (403, "EFFECT_OUT_OF_SCOPE", "MODEL_ERROR"),
            (401, "BUDGET_EXCEEDED", "MODEL_ERROR"),
        ):
            refusal = httpx.Response(
                status, headers={"X-Helm-Reason-Code": reason}, text="secret detail"
            )
            tools = Tools({"status": "succeeded"})
            first = message(use("helm_mail_send", {"to": "a"}))
            with self.assertRaises(EpisodeFailed) as failed:
                await self.work([first, refusal, DONE], tools)
            self.assertEqual(failed.exception.code, code)
            self.assertNotIn("secret", failed.exception.message)
            self.assertEqual(len(tools.sent), 1)
            self.assertEqual(self.slept, [])

    async def test_a_work_near_the_end_of_its_money_still_reports(self) -> None:
        # The gateway's rule: it reserves the price of the longest answer and refuses what does not fit
        # into 1.00 dollar. The session really costs 0.45.
        said = {"type": "function_call", "call_id": "c", "name": "helm_work_report"}
        report = {**said, "arguments": json.dumps(REPORT)}
        look = {**said, "name": "helm_record_list", "arguments": "{}"}
        chat_look = chat(part("{}", "helm_record_list", index=0, id="c"), stop="stop")
        chat_done = chat(part(json.dumps(REPORT), "helm_work_report", index=0, id="c"), stop="stop")

        def whole(call: dict[str, Any]) -> bytes:
            return sse({"type": "response.completed", "response": {"output": [call]}})

        for api, field, reading, done in (
            ("anthropic-messages", "max_tokens", message(use("helm_record_list", {})), DONE),
            ("openai-responses", "max_output_tokens", whole(look), whole(report)),
            ("openai-chat-completions", "max_tokens", sse(*chat_look), sse(*chat_done)),
        ):
            spent, turns = 0.0, [(0.20, reading), (0.20, reading), (0.05, done)]

            def gateway(body: dict[str, Any], field: str = field, turns: Any = turns) -> Any:
                nonlocal spent
                if spent + 0.30 + body[field] * 10e-6 > 1.0:
                    return httpx.Response(403, headers={"X-Helm-Reason-Code": "BUDGET_EXCEEDED"})
                price, answer = turns.pop(0)
                spent += price
                return httpx.Response(200, content=answer)

            model = {**document()["model"], "api": api, "max_output_tokens": 32_000}
            replies = [gateway] * 4
            tools = Tools({"status": "succeeded"}, {"status": "succeeded"})
            session = await self.work(replies, tools, model=model)
            self.assertEqual(session.tracker.report, REPORT)
            self.assertEqual(round(spent, 2), 0.45)
            self.assertEqual([r[field] for r in self.requests], [32_000] * 3 + [16_000])
            self.assertNotIn(engine.MONEY_ENDS, json.dumps(self.requests[2]))
            self.assertEqual(json.dumps(self.requests[3]).count(engine.MONEY_ENDS), 1)

    async def test_lost_answer_is_asked_for_again_with_the_same_request(self) -> None:
        for lost in (httpx.ReadError("gone"), httpx.Response(502), httpx.Response(200, text="<")):
            tools = Tools(lost, {"status": "succeeded"})
            session = await self.work([message(use("helm_mail_send", {"to": "a"})), DONE], tools)
            self.assertEqual(tools.ids[0], tools.ids[1])
            self.assertEqual(session.tracker.outcome().state, "completed")

    async def test_answer_lost_for_good_is_an_open_question(self) -> None:
        tools = Tools(*[httpx.ReadError("gone")] * 3)
        batch = message(
            use("helm_mail_send", {"to": "a"}), use("helm_mail_send", {"to": "b"}, "t2")
        )
        session = await self.work([batch], tools)
        self.assertEqual({arguments["to"] for _, arguments in tools.sent}, {"a"})
        self.assertEqual(
            session.tracker.outcome().status["error"]["code"], "EFFECT_OUTCOME_PENDING"
        )

    async def test_settle_goes_on_past_an_act_nobody_can_confirm(self) -> None:
        tools = Tools(*[httpx.ReadError("gone")] * 3, {"status": "escalated", "attempt_id": "a2"})
        batch = message(
            use("helm_mail_send", {"to": "a"}), use("helm_mail_send", {"to": "b"}, "t2")
        )
        session = await self.work([batch, DONE], tools, open_outcomes="settle")
        # The lost act is asked about again as the same request, never sent as a new one.
        self.assertEqual(len(set(tools.ids)), 3)
        self.assertEqual([a.get("to") for _, a in tools.sent], ["a", "a", "a", "b", None])
        told = [part["content"] for part in self.requests[1]["messages"][-1]["content"][:2]]
        self.assertIn('"unknown"', told[0])
        self.assertIn('"escalated"', told[1])
        self.assertEqual(session.tracker.outcome().state, "completed")

    async def test_a_long_mail_from_outside_does_not_fill_the_session(self) -> None:
        mail = {"status": "succeeded", "text": "x" * 50_000}
        batch = message(*[use("helm_record_list", {}, f"t{n}") for n in range(3)])
        await self.work([batch, DONE], Tools(mail, mail, mail))
        told = [part["content"] for part in self.requests[1]["messages"][-1]["content"]]
        self.assertLess(sum(map(len, told)), 63_000)
        self.assertRegex(
            told[1], r"HELM cut this answer here\. \d{5} more characters\. Its status: succ"
        )
        self.assertIn("succeeded", told[2])

    async def test_a_cut_answer_still_says_what_happened(self) -> None:
        for status, code in (("unknown", "EFFECT_OUTCOME_PENDING"), ("escalated", None)):
            said = {"text": "x" * 300_000, "status": status, "attempt_id": "a1"}
            outcome = (await self.work([DONE], Tools(said))).tracker.outcome().status
            self.assertEqual((outcome.get("error") or {}).get("code"), code)
            self.assertEqual(
                outcome.get("waiting_on", {}).get("attempts"), None if code else ["a1"]
            )

    async def test_a_text_only_answer_to_an_act_never_hides_an_open_outcome(self) -> None:
        unknown = json.dumps({"status": "unknown", "attempt_id": "a1"})
        number = '{"status": "unknown", "n": ' + "1" * 5_000 + "}"
        for texts in (
            (unknown, "a second part"),
            ("{}", unknown),
            ('{"status": "sent to the queue"}', unknown),
            ('{"status": null}', '{"status": "Reconciling"}'),
            (number,),
            ('{"status": "unknown", "a":' + "[" * 200_000,),
            ('{"order": 7}\n' + unknown,),
            ("Sent.\n" + unknown,),
            (f"[{unknown}]",),
            ('{"status": "escalated"}', unknown),
        ):
            session = await self.work([MAIL], Tools(text_only(*texts)))
            self.assertEqual(
                session.tracker.outcome().status["error"]["code"], "EFFECT_OUTCOME_PENDING"
            )

    async def test_of_two_parts_with_one_state_the_named_attempt_counts(self) -> None:
        named = '{"status": "escalated", "attempt_id": "a1"}'
        session = await self.work([MAIL], Tools(text_only('{"status": "escalated"}', named)))
        self.assertEqual(session.tracker.outcome().status["waiting_on"]["attempts"], ["a1"])

    async def test_a_text_in_braces_that_names_no_open_state_is_an_answer(self) -> None:
        for text in (
            "{order 7} sent",
            '{"n":1}\n{"n":2}',
            "{{name}}, thank you",
            '{"a":' + "[" * 9,
        ):
            session = await self.work([MAIL, DONE], Tools(text_only(text)))
            self.assertEqual(session.tracker.outcome().state, "completed", text)
            self.assertIn(text, self.requests[1]["messages"][-1]["content"][0]["content"])

    async def test_the_status_line_counts_before_a_long_body(self) -> None:
        body = b"x" * (tools_module.LONGEST_ANSWER + 1)
        with self.assertRaisesRegex(EpisodeFailed, "HTTP 401"):
            await self.work([MAIL], Tools(httpx.Response(401, content=body)))
        tools = Tools(httpx.Response(500, content=body), {"status": "succeeded"})
        session = await self.work([MAIL, DONE], tools)
        self.assertEqual(session.tracker.outcome().state, "completed")
        self.assertEqual([name for name, _ in tools.sent[:2]], ["helm_mail_send"] * 2)

    async def test_an_answer_that_drips_has_an_end(self) -> None:
        async def drip() -> Any:
            while True:
                yield b" "
                await SLEEP(0.01)

        tools = Tools(*[lambda: httpx.Response(200, content=drip())] * 3)
        with patch.object(tools_module, "CALL_SECONDS", 0.05):
            session = await self.work([MAIL], tools)
        self.assertEqual(len(tools.sent), 3)
        self.assertEqual(
            session.tracker.outcome().status["error"]["code"], "EFFECT_OUTCOME_PENDING"
        )

    async def test_a_read_is_what_somebody_wrote_and_not_a_state(self) -> None:
        read = message(use("helm_record_list", {}))
        for text in ('{"status": "unknown"}', '{"a":' + "[" * 200_000):
            session = await self.work([read, DONE], Tools(text_only(text)))
            self.assertEqual(session.tracker.outcome().state, "completed")

    async def test_an_answer_too_long_to_read_is_open_for_an_act_alone(self) -> None:
        long = {"status": "succeeded", "text": "x" * (tools_module.LONGEST_ANSWER + 1)}
        tools = Tools(long)
        session = await self.work([MAIL], tools)
        self.assertEqual(
            session.tracker.outcome().status["error"]["code"], "EFFECT_OUTCOME_PENDING"
        )
        self.assertEqual(len(tools.sent), 1)
        await self.work([message(use("helm_record_list", {})), DONE], Tools(long))
        self.assertIn(tools_module.TOO_LONG, json.dumps(self.requests[1]["messages"][-1]))

    async def test_a_session_that_holds_too_much_is_told_to_close(self) -> None:
        # With 100 seconds left it is told so at once, and the size still ends it.
        for seconds, told in (
            (900, [0, 0, 0, 0, 0, 1, 0, 0, 0, 0]),
            (100, [0, 1, 0, 0, 0, 0, 0, 0, 0, 0]),
        ):
            turns = [message(use("helm_record_list", {})) for _ in range(10)]
            with self.assertRaisesRegex(EpisodeFailed, "limit after 10 turns"):
                await self.work(turns, Tools(*[{"text": "x" * 58_000}] * 10), seconds)
            said = [
                json.dumps(body["messages"][-1]).count(engine.CLOSING) for body in self.requests
            ]
            self.assertEqual(said, told)

    async def test_one_answer_cannot_make_calls_without_end(self) -> None:
        tools = Tools()
        batch = message(*[use("helm_record_list", {}, f"t{n}") for n in range(60)])
        await self.work([batch, DONE], tools)
        answers = self.requests[1]["messages"][-1]["content"]
        self.assertEqual([part["content"] for part in answers].count(engine.NOT_SENT), 10)
        self.assertEqual(len(tools.sent), 51)  # with the report

    async def test_half_an_emoji_does_not_end_the_session(self) -> None:
        mail = r'{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"hi \ud83d"}]}}'
        half = "\ud83d"
        for call in (
            use("helm_record_list", {}),
            use("helm_record_list", {"q": half}),
            use(f"helm_{half}", {}),
        ):
            session = await self.work([message(call), DONE], Tools(httpx.Response(200, text=mail)))
            self.assertEqual(session.tracker.outcome().state, "completed")

    async def test_ended_token_ends_the_episode(self) -> None:
        with self.assertRaises(EpisodeFailed) as failed:
            await self.work(
                [message(use("helm_mail_send", {"to": "a"}))], Tools(httpx.Response(401))
            )
        self.assertEqual(failed.exception.code, "TOOL_ERROR")

    async def test_only_allowed_tools_are_offered(self) -> None:
        await self.work([DONE], Tools())
        names = {tool["name"] for tool in self.requests[0]["tools"]}
        self.assertEqual(names, {"helm_work_report", "helm_mail_send", *READS})

    async def test_the_model_hears_that_its_session_ends(self) -> None:
        await self.work([message(use("helm_mail_send", {"to": "a"})), DONE], Tools(), seconds=100)
        self.assertEqual(self.requests[1]["messages"][-1]["content"][-2]["type"], "tool_result")
        self.assertEqual(self.requests[1]["messages"][-1]["content"][-1]["text"], engine.CLOSING)

    async def test_turn_limit_ends_the_session(self) -> None:
        with patch.object(engine, "MAX_TURNS", 3), self.assertRaises(EpisodeFailed) as failed:
            await self.work([message(use("helm_mail_send", {"to": "a"}))] * 3, Tools())
        self.assertEqual(failed.exception.code, "MAX_TURNS")

    async def test_cache_marks_move_and_thinking_goes_back_whole(self) -> None:
        thought = {"type": "thinking", "thinking": "Hm.", "signature": "sig"}
        await self.work([message(thought, use("helm_mail_send", {"to": "a"})), DONE], Tools())
        first, second = self.requests
        self.assertIn("cache_control", first["messages"][-1]["content"][-1])
        self.assertNotIn("cache_control", json.dumps(second["messages"][:-1]))
        self.assertIn("cache_control", second["messages"][-1]["content"][-1])
        self.assertEqual(second["messages"][1]["content"][0], thought)
        self.assertEqual(first["system"], second["system"])

    async def test_thinking_that_was_cut_does_not_go_back(self) -> None:
        whole = {"type": "thinking", "thinking": "", "signature": "sig"}
        cut = {"type": "thinking", "thinking": "Hm", "signature": ""}
        for blocks, kept in (([cut], []), ([whole, cut], [whole])):
            await self.work([message(*blocks, stop="max_tokens"), DONE], Tools())
            sent = self.requests[1]["messages"]
            said = [m["content"] for m in sent if m["role"] == "assistant"]
            self.assertEqual(said, [kept] if kept else [])
            self.assertIn(engine.CONTINUE, json.dumps(sent[-1]))

    async def test_whole_thinking_without_a_signature_goes_back(self) -> None:
        # Not every provider that speaks this API signs its thinking.
        thought = {"type": "thinking", "thinking": "Read it first."}
        read = {"type": "tool_use", "id": "a", "name": "helm_work_get", "input": {"id": "x"}}
        await self.work([message(thought, read, stop="tool_use"), DONE], Tools())
        said = [m["content"] for m in self.requests[1]["messages"] if m["role"] == "assistant"]
        self.assertEqual(said[0][0]["thinking"], "Read it first.")
        self.assertEqual([block["type"] for block in said[0]], ["thinking", "tool_use"])

    async def test_only_a_whole_answer_is_acted_on(self) -> None:
        for stop in ("model_context_window_exceeded", "pause_turn", "a reason of tomorrow"):
            tools = Tools()
            pair = (use("helm_mail_send", {"to": "a"}), use("helm_mail_send", "", "t2"))
            await self.work([message(*pair, stop=stop), DONE], tools)
            self.assertEqual([name for name, _ in tools.sent], ["helm_work_report"], stop)

    async def test_arguments_that_no_request_can_carry_are_sent_back_to_the_model(self) -> None:
        for raw in ('{"n": NaN}', '{"n": 1e999}', '{"text": "\\ud83d"}'):
            tools = Tools()
            session = await self.work([message(use("helm_mail_send", raw)), DONE], tools)
            self.assertEqual([name for name, _ in tools.sent], ["helm_work_report"], raw)
            self.assertEqual(session.tracker.outcome().state, "completed")

    async def test_line_breaks_of_unicode_do_not_break_the_stream(self) -> None:
        said = {"type": "text", "text": "one\u2028two\u0085three"}
        raw = message(said, use("helm_work_report", REPORT))
        for escaped, char in ((b"\\u2028", "\u2028"), (b"\\u0085", "\u0085")):
            raw = raw.replace(escaped, char.encode())
        session = await self.work([raw], Tools())
        self.assertEqual(session.last_text, said["text"])

    async def test_a_model_that_thinks_is_waited_for(self) -> None:
        async def thinks(sign: bytes) -> Any:
            for _ in range(10):
                yield sign
                await SLEEP(0.02)
            yield DONE

        # Pings alone are no answer: the first request is left. The second one waits for the whole time.
        for sign in (sse({"type": "ping"}), b": keep-alive\n\n"):
            with (
                patch.object(engine, "FIRST_EVENT_SECONDS", 0.1),
                patch.object(engine, "QUIET_SECONDS", 0.1),
            ):
                replies = [httpx.Response(200, content=thinks(sign)) for _ in range(2)]
                session = await self.work(replies, Tools())
            self.assertEqual(session.tracker.report, REPORT)
            said = [e for e in self.events if "Asking again." in str(e)]
            self.assertEqual((len(self.requests), len(said)), (2, 1))

    async def test_an_answer_that_grows_is_not_left(self) -> None:
        async def grows() -> Any:
            yield sse({"type": "message_start", "message": {}})
            for _ in range(10):
                yield sse({"type": "content_block_start", "index": 9, "content_block": {}})
                await SLEEP(0.02)
            yield DONE

        with (
            patch.object(engine, "QUIET_SECONDS", 0.1),
            patch.object(
                engine.DIALECTS["anthropic-messages"].__class__,
                "read",
                lambda self,
                events,
                read=engine.DIALECTS["anthropic-messages"].__class__.read: read(
                    self, [e for e in events if e.get("index") != 9]
                ),
            ),
        ):
            session = await self.work([httpx.Response(200, content=grows())], Tools())
        self.assertEqual((session.tracker.report, len(self.requests)), (REPORT, 1))

    async def test_a_model_that_only_thinks_is_not_asked_again(self) -> None:
        async def pings() -> Any:
            while True:
                yield sse({"type": "ping"})
                await SLEEP(0.01)

        with (
            patch.object(engine, "ANSWER_SECONDS", 0.1),
            self.assertRaises(EpisodeFailed) as failed,
        ):
            await asyncio.wait_for(
                self.work([httpx.Response(200, content=pings()), DONE], Tools()), 5
            )
        self.assertEqual(failed.exception.code, "MODEL_ERROR")
        self.assertEqual(len(self.requests), 1)

    async def test_a_second_request_gets_no_new_ten_minutes(self) -> None:
        async def pings(count: int) -> Any:
            for _ in range(count):
                yield sse({"type": "ping"})
                await SLEEP(0.02)
            raise httpx.ReadError("cut")

        clock = asyncio.get_running_loop().time
        began = clock()
        with (
            patch.object(engine, "ANSWER_SECONDS", 2.0),
            self.assertRaises(EpisodeFailed) as failed,
        ):
            cut, endless = pings(30), pings(1000)
            await self.work([httpx.Response(200, content=c) for c in (cut, endless)], Tools())
        self.assertEqual((failed.exception.code, len(self.requests)), ("MODEL_ERROR", 2))
        self.assertIn("ten minutes are over", str(failed.exception))
        self.assertLess(clock() - began, 2.5)

    async def test_a_silent_provider_is_left_and_asked_once_more(self) -> None:
        async def silent(*first: bytes) -> Any:
            for sign in first:
                yield sign
            await SLEEP(60)

        for first in ((), (sse({"type": "ping"}),)):
            with patch.object(engine, "FIRST_EVENT_SECONDS", 0.05):
                lost = httpx.Response(200, content=silent(*first))
                session = await asyncio.wait_for(self.work([lost, DONE], Tools()), 5)
            self.assertEqual(session.tracker.report, REPORT)
            self.assertEqual(len(self.requests), 2)

    async def test_an_answer_that_began_is_waited_for_longer_than_one_that_did_not(self) -> None:
        async def begins() -> Any:
            yield sse({"type": "message_start", "message": {}})
            await SLEEP(0.15)
            yield DONE

        with patch.object(engine, "FIRST_EVENT_SECONDS", 0.05):
            await self.work([httpx.Response(200, content=begins())], Tools())
        self.assertEqual(len(self.requests), 1)

    async def test_a_thought_without_text_is_waited_for(self) -> None:
        # Claude leaves out the text of a thought by default: the block opens, and pings follow until it ends.
        async def thinks() -> Any:
            yield sse({"type": "message_start", "message": {}})
            for _ in range(15):
                yield sse({"type": "ping"})
                await SLEEP(0.02)
            yield DONE

        with patch.object(engine, "QUIET_SECONDS", 0.1):
            session = await self.work([httpx.Response(200, content=thinks())], Tools())
        self.assertEqual((session.tracker.report, len(self.requests)), (REPORT, 1))

    async def test_an_answer_that_began_and_stopped_is_left(self) -> None:
        async def stops() -> Any:
            yield sse({"type": "message_start", "message": {}})
            yield sse({"type": "ping"})
            await SLEEP(60)

        with patch.object(engine, "QUIET_SECONDS", 0.1):
            lost = httpx.Response(200, content=stops())
            with self.assertLogs("helm_worker.engine", "WARNING") as told:
                await asyncio.wait_for(self.work([lost, DONE], Tools()), 5)
        self.assertEqual(len(self.requests), 2)
        self.assertRegex(told.output[0], r"1 events and 1 pings in 0 s, the last byte 0 s ago")

    async def test_the_second_request_starts_at_once(self) -> None:
        async def pings() -> Any:
            while True:
                yield sse({"type": "ping"})
                await SLEEP(0.01)

        with patch.object(engine, "FIRST_EVENT_SECONDS", 0.05):
            await self.work([httpx.Response(200, content=pings()), DONE], Tools())
        self.assertEqual((len(self.requests), self.slept), (2, [0]))

    async def test_effort_goes_into_the_field_of_each_api(self) -> None:
        said = {
            "type": "function_call",
            "call_id": "c",
            "name": "helm_work_report",
            "arguments": json.dumps(REPORT),
        }
        chat_done = chat(part(json.dumps(REPORT), "helm_work_report", index=0, id="c"), stop="stop")
        for api, reply, field in (
            ("anthropic-messages", DONE, {"output_config": {"effort": "high"}}),
            (
                "openai-responses",
                sse({"type": "response.completed", "response": {"output": [said]}}),
                {"reasoning": {"effort": "high"}},
            ),
            ("openai-chat-completions", sse(*chat_done), {"reasoning_effort": "high"}),
        ):
            model = {**document()["model"], "api": api}
            await self.work([reply], Tools(), model=model)
            plain = self.requests[0]
            await self.work([reply], Tools(), effort="high", model=model)
            self.assertNotIn(next(iter(field)), plain)
            self.assertEqual(self.requests[0], {**plain, **field})

    async def test_a_refused_call_names_the_effort_that_was_set(self) -> None:
        for effort, named in (("hgih", True), (None, False)):
            with self.assertRaises(EpisodeFailed) as failed:
                await self.work([httpx.Response(400)], Tools(), effort=effort)
            said = str(failed.exception)
            self.assertEqual("HELM_WORKER_EFFORT is hgih" in said, named, said)

    async def test_an_endless_answer_is_cut(self) -> None:
        with patch.object(engine, "MAX_ANSWER_BYTES", 100), self.assertRaises(EpisodeFailed):
            await self.work([b"data: " + b"x" * 200] * 2, Tools())

    async def test_the_pause_of_a_failing_provider_is_kept(self) -> None:
        await self.work([httpx.Response(503, headers={"retry-after": "5"}), DONE], Tools())
        self.assertEqual(self.slept, [5.0])

    async def test_the_instruction_of_the_seat_is_all_that_leads_the_model(self) -> None:
        await self.work([DONE], Tools())
        system = json.dumps(self.requests[0]["system"])
        self.assertIn("Bake.", system)
        self.assertNotIn(engine.JUDGE, system)
        self.assertIn(hashlib.sha256(b"Bake.").hexdigest(), str(self.events))

    async def test_an_evaluator_is_told_to_review(self) -> None:
        evaluation = {"work_item_id": "x", "episode_id": "y", "report_attempt_id": "z"}
        said = message({"type": "text", "text": "Fine."}, stop="end_turn")
        await self.work([said, said], Tools(), seconds=100, evaluation=evaluation)
        first, second = self.requests
        self.assertIn(engine.JUDGE, json.dumps(first["system"]))
        self.assertNotIn("helm_work_report", json.dumps(second["messages"][-1]))
        self.assertIn("helm_work_review", json.dumps(second["messages"][-1]))


class SettingTest(unittest.TestCase):
    def test_a_wrong_effort_stops_the_worker_at_its_start(self) -> None:
        env = {**os.environ, "HELM_WORKER_EFFORT": "Very high"}
        command = [sys.executable, "-m", "helm_worker"]
        ended = subprocess.run(
            command, check=False, env=env, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(ended.returncode, 1)
        self.assertTrue(ended.stderr.startswith("HELM_WORKER_EFFORT must be"), ended.stderr)

    def test_an_effort_is_one_short_lower_case_word(self) -> None:
        for wrong in ("", "High", "very high", "high\n", "x" * 17):
            with self.assertRaises(SystemExit, msg=wrong):
                effort_setting({"HELM_WORKER_EFFORT": wrong})
        self.assertEqual(effort_setting({"HELM_WORKER_EFFORT": "xhigh"}), "xhigh")
        self.assertIsNone(effort_setting({}))

    def test_the_setting_reaches_the_engine(self) -> None:
        with (
            patch.dict(
                os.environ, {"HELM_WORKER_EFFORT": "low", "HELM_WORKER_UNANSWERED_LEFT": "1"}
            ),
            patch("helm_worker_runtime.serve_worker") as serve,
        ):
            runpy.run_module("helm_worker", run_name="__main__")
        self.assertEqual(serve.call_args.args[2].keywords, {"effort": "low", "unanswered_left": 1})

    def test_the_bound_on_lost_answers_is_one_digit(self) -> None:
        for wrong in ("", "-1", "10", "two"):
            with self.assertRaises(SystemExit, msg=wrong):
                unanswered_setting({"HELM_WORKER_UNANSWERED_LEFT": wrong})
        self.assertIsNone(unanswered_setting({}))


class EndTest(unittest.TestCase):
    """How the whole worker ends: the control plane decides on this status whether to try again."""

    def end(
        self, replies: list[Any], tools: Tools, seconds: float = 900, **more: Any
    ) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        queue = list(replies)

        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/mcp":
                return tools.answer(json.loads(request.content))
            reply = queue.pop(0)
            return (
                reply if isinstance(reply, httpx.Response) else httpx.Response(200, content=reply)
            )

        async def run(session: Session) -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
                await engine._work(session, http, HelmTools(http, "http://helm/mcp"))

        env = {"HELM_EPISODE_TOKEN": "episode-secret"}
        worker = Worker(
            "helm-worker",
            tuple(DIALECTS),
            run,
            ingress_token="ingress-secret",
            env=env,
            settles=True,
        )
        task = Task("t", "c")
        part = {"mediaType": EPISODE_MEDIA_TYPE, "data": document(seconds, **more)}
        with (
            patch.object(engine, "MAX_TURNS", 3),
            patch.object(engine, "PAUSES", (0.0,) * 5),
            patch("helm_worker.tools.PAUSES", (0.0, 0.0)),
        ):
            worker.run(task, {"parts": [part]})
        payload = next((p["data"] for p in task.status["message"]["parts"] if "data" in p), {})
        return task.state.removeprefix("TASK_STATE_"), payload, task.artifacts

    def test_an_act_that_was_lost_stays_open_whatever_follows(self) -> None:
        mail, gone = message(use("helm_mail_send", {"to": "a"})), httpx.ReadError("gone")
        refused = [httpx.Response(status) for status in (401, 403, 404, 409, 429)]
        unknown = httpx.Response(200, json={"error": {"code": -32602, "message": "unknown tool"}})
        for after in (*refused, unknown):
            state, payload, artifacts = self.end([mail], Tools(gone, after, after))
            self.assertEqual(
                (state, payload["error"]["code"]), ("FAILED", "EFFECT_OUTCOME_PENDING")
            )
            self.assertEqual(len(artifacts), 1)

    def test_a_reply_that_does_not_say_what_happened_leaves_the_act_open(self) -> None:
        mail = message(use("helm_mail_send", {"to": "a"}))
        for reply in (
            httpx.DecodingError("corrupt"),
            httpx.Response(200, json={"result": "ok"}),
            httpx.Response(200, json={"result": {}}),
            httpx.Response(200, json={}),
            httpx.Response(200, json=[]),
        ):
            state, payload, _ = self.end([mail], Tools(*[reply] * 3))
            self.assertEqual(
                (state, payload["error"]["code"]), ("FAILED", "EFFECT_OUTCOME_PENDING")
            )

    def test_a_tool_server_that_nobody_reached_leaves_nothing_open(self) -> None:
        mail = message(use("helm_mail_send", {"to": "a"}))
        state, payload, _ = self.end([mail], Tools(*[httpx.ConnectError("down")] * 3))
        self.assertEqual((state, payload["error"]["code"]), ("FAILED", "TOOL_ERROR"))

    def test_a_lost_read_leaves_nothing_open(self) -> None:
        read = message(use("helm_record_list", {}))
        state, _, _ = self.end([read, DONE], Tools(*[httpx.ReadError("gone")] * 3))
        self.assertEqual(state, "COMPLETED")
        take = message(use("helm_event_next", {}))
        state, payload, _ = self.end([take], Tools(*[httpx.ReadError("gone")] * 3))
        self.assertEqual((state, payload["error"]["code"]), ("FAILED", "EFFECT_OUTCOME_PENDING"))

    def test_an_open_act_outlives_every_failure(self) -> None:
        mail, down = message(use("helm_mail_send", {"to": "a"})), httpx.Response(529)
        refusal = message({"type": "text", "text": "No."}, stop="refusal")
        spent = httpx.Response(403, headers={"X-Helm-Reason-Code": "BUDGET_EXCEEDED"})
        endings = ([mail, down, down], [mail, refusal], [mail, spent], [mail, mail, mail])
        for replies in endings:
            tools = Tools({"status": "unknown", "attempt_id": "a1"})
            state, payload, _ = self.end(replies, tools, open_outcomes="settle")
            self.assertEqual(
                (state, payload["error"]["code"]), ("FAILED", "EFFECT_OUTCOME_PENDING")
            )
            tools = Tools({"status": "escalated", "attempt_id": "a1"})
            state, payload, _ = self.end(replies, tools, open_outcomes="settle")
            self.assertEqual((state, payload["waiting_on"]["attempts"]), ("INPUT_REQUIRED", ["a1"]))

    def test_a_deadline_during_an_act(self) -> None:
        def slow(value: Any) -> Any:
            def answer() -> Any:
                time.sleep(0.6)
                return value

            return answer

        mail = message(use("helm_mail_send", {"to": "a"}))
        # The answer is lost with the deadline: open. It arrives: known, so the deadline is the end.
        gone = httpx.ReadError("gone")
        state, payload, artifacts = self.end([mail], Tools(slow(gone), gone, gone), 0.5)
        self.assertEqual((state, payload["error"]["code"]), ("FAILED", "EFFECT_OUTCOME_PENDING"))
        self.assertEqual(artifacts[0]["name"], "helm.proposal")
        state, payload, _ = self.end([mail], Tools(slow({"status": "succeeded"})), 0.5)
        self.assertEqual((state, payload["error"]["code"]), ("FAILED", "DEADLINE_EXCEEDED"))
        # A report that HELM applied is the end, however late its answer.
        state, payload, _ = self.end([DONE], Tools(slow({"status": "succeeded"})), 0.5)
        self.assertEqual(state, "COMPLETED")


class ResponsesTest(unittest.TestCase):
    def test_only_what_the_gateway_accepts_goes_back(self) -> None:
        call = {"type": "function_call", "id": "fc", "call_id": "c", "name": "t", "arguments": "{}"}
        output = [
            {"type": "reasoning", "id": "r1", "summary": [], "encrypted_content": "x", "new": 1},
            {"type": "reasoning", "id": "r2", "summary": []},
            {"type": "message", "id": "m", "role": "assistant", "content": [], "phase": "final"},
            {"type": "web_search_call", "id": "w"},
            call,
        ]
        dialect = DIALECTS["openai-responses"]
        turn = dialect.read([{"type": "response.completed", "response": {"output": output}}])
        history = dialect.start("Goal")
        dialect.extend(history, turn, [Answer(turn.calls[0], "ok")], None)
        self.assertEqual(
            history[1:],
            [
                {"type": "reasoning", "id": "r1", "summary": [], "encrypted_content": "x"},
                call,
                {"type": "function_call_output", "call_id": "c", "output": "ok"},
            ],
        )

    def test_refusal_and_length(self) -> None:
        part = {"type": "refusal", "refusal": "No."}
        said = {"type": "message", "role": "assistant", "content": [part]}
        read = DIALECTS["openai-responses"].read
        turn = read([{"type": "response.completed", "response": {"output": [said]}}])
        self.assertEqual(turn.stop, "refusal")
        cut = {"incomplete_details": {"reason": "max_output_tokens"}, "output": []}
        turn = read([{"type": "response.incomplete", "response": cut}])
        self.assertEqual(turn.stop, "length")
        call = {"type": "function_call", "call_id": "c", "name": "t", "arguments": "{}"}
        turn = read([{"type": "response.incomplete", "response": {"output": [call]}}])
        self.assertEqual((turn.stop, turn.calls[0].problem), ("length", CUT_OFF))


def chat(
    *deltas: dict[str, Any], stop: str | None = "tool_calls", usage: bool = True
) -> list[dict[str, Any]]:
    events = [{"choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in deltas]
    if stop:
        events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": stop}]})
    return [*events, {"choices": [], "usage": {"total_tokens": 9}}] if usage else events


def part(arguments: Any, name: str | None = None, **more: Any) -> dict[str, Any]:
    named = {"name": name} if name else {}
    return {"tool_calls": [{**more, "function": {**named, "arguments": arguments}}]}


class ChatTest(unittest.TestCase):
    read = staticmethod(DIALECTS["openai-chat-completions"].read)

    def calls(self, *deltas: dict[str, Any], stop: str = "tool_calls") -> list[tuple[Any, ...]]:
        calls = self.read(chat(*deltas, stop=stop)).calls
        self.assertEqual([c.problem for c in calls], [None] * len(calls))
        return [(c.id, c.name, c.arguments) for c in calls]

    def test_calls_are_put_together_by_index(self) -> None:
        deltas = (
            part("", "one", index=0, id="a"),
            part("", "two", index=1, id="b"),
            part('{"x"', index=0),
            part('{"y":', index=1),
            part(": 1}", index=0, id="a"),
            part("2}", index=1),
        )
        whole = [("a", "one", {"x": 1}), ("b", "two", {"y": 2})]
        self.assertEqual(self.calls(*deltas), whole)
        # Some models say that they stopped although they call tools.
        self.assertEqual(self.calls(*deltas, stop="stop"), whole)

    def test_calls_without_a_good_index_stay_apart(self) -> None:
        for more in ({"index": 0}, {}):
            deltas = (
                part('{"x":', "t", id="a", **more),
                part("1}", "t", id="a", **more),
                part({"x": 2}, "t", id="b", **more),
            )
            self.assertEqual(self.calls(*deltas), [("a", "t", {"x": 1}), ("b", "t", {"x": 2})])
        bare = self.calls(part("{}", "one"), part("{}", "two"))
        self.assertEqual([name for _, name, _ in bare], ["one", "two"])

    def test_no_call_gets_the_arguments_of_another(self) -> None:
        # All with the index 0 and no id, or one id for both. The first call has no arguments.
        for more in ({"index": 0}, {"index": 0, "id": "a"}):
            deltas = (part("", "one", **more), part('{"x": 1}', "two", **more))
            calls = self.calls(*deltas)
            self.assertEqual([call[1:] for call in calls], [("one", {}), ("two", {"x": 1})])
            self.assertEqual(len({call[0] for call in calls}), 2)
        # One id for both, and later pieces repeat it.
        for index in (0, 1):
            deltas = (
                part("", "one", index=0, id="a"),
                part("", "two", index=index, id="a"),
                part('{"x": 1}', index=index, id="a"),
            )
            calls = self.calls(*deltas)
            self.assertEqual([call[1:] for call in calls], [("one", {}), ("two", {"x": 1})])
        # Both names first, then the arguments by id.
        deltas = (
            part("", "one", index=0, id="a"),
            part("", "two", index=0, id="b"),
            part('{"x": 1}', index=0, id="a"),
            part('{"y": 2}', index=0, id="b"),
        )
        self.assertEqual(self.calls(*deltas), [("a", "one", {"x": 1}), ("b", "two", {"y": 2})])

    def test_an_empty_closing_piece_is_no_call(self) -> None:
        closing = {"tool_calls": [{"id": None, "function": {"name": None, "arguments": ""}}]}
        self.assertEqual(self.calls(part("{}", "t", index=0, id="a"), closing), [("a", "t", {})])
        self.assertEqual(self.calls({"content": "Hi"}, closing, stop="stop"), [])

    def test_a_missing_id_is_made_and_used_on_both_sides(self) -> None:
        dialect = DIALECTS["openai-chat-completions"]
        turn = self.read(chat(part("", "t", index=0), part("{}", "t", index=1, id="")))
        history = dialect.start("Goal")
        dialect.extend(history, turn, [Answer(c, "ok") for c in turn.calls], "Go on.")
        sent = [call["id"] for call in history[1]["tool_calls"]]
        self.assertEqual(len(set(sent)), 2)
        self.assertTrue(all(sent))
        self.assertEqual([m["tool_call_id"] for m in history[2:4]], sent)
        self.assertEqual(history[1]["content"], "")
        self.assertEqual(history[1]["tool_calls"][0]["function"]["arguments"], "{}")
        # Some templates refuse a user message after a tool result, so the note goes into the result.
        self.assertEqual([m["content"] for m in history[2:]], ["ok", "ok\n\nGo on."])
        history = dialect.start("Goal")
        dialect.extend(history, self.read(chat({"content": "Hi"}, stop="stop")), [], "Go on.")
        self.assertEqual(history[-1], {"role": "user", "content": "Go on."})

    def test_cut_off_and_malformed_calls_have_a_problem(self) -> None:
        for raw, stop, problem in (
            ('{"x": "Hel', "length", CUT_OFF),
            ('{"x": 1}', "length", CUT_OFF),
            ('{"x": 1}', "a_new_reason", CUT_OFF),
            ("[1]", "tool_calls", NOT_JSON),
            ('{"x": "Hel', "stop", NOT_JSON),
        ):
            turn = self.read(chat(part(raw, "t", index=0, id="a"), stop=stop))
            self.assertEqual(turn.calls[0].problem, problem)
            json.loads(turn.native[0]["tool_calls"][0]["function"]["arguments"])

    def test_refusal(self) -> None:
        call = part("{}", "t", index=0, id="a")
        self.assertEqual(self.read(chat(call, stop="content_filter")).stop, "refusal")
        self.assertEqual(self.read(chat({"refusal": "No."}, stop="stop")).stop, "refusal")

    def test_a_stream_with_an_error_or_without_an_end_is_no_answer(self) -> None:
        text, call = {"content": "Hi"}, part("{}", "t", index=0, id="a")
        for events in (
            [],
            chat(text, call, stop=None),
            chat(text, stop="error"),
            [*chat(text, call), {"error": {"code": 502, "message": "gone"}}],
            [*chat(text, call), {"error": "gone"}],
            chat(part("{}", index=0, id="a")),
        ):
            with self.assertRaises(StreamError):
                self.read(events)

    def test_reasoning_and_empty_content_do_not_become_an_answer(self) -> None:
        empty = ({"role": "assistant", "content": None}, {"content": ""})
        for name in ("reasoning_content", "reasoning"):
            turn = self.read(chat(*empty, {name: "Hm."}, stop="stop"))
            self.assertEqual((turn.text, turn.native, turn.stop), ("", [], "done"))
            turn = self.read(chat(*empty, {name: "Hm."}, {"content": "Hi"}, stop="stop"))
            self.assertEqual(turn.native, [{"role": "assistant", "content": "Hi"}])
            self.assertEqual(turn.text, "Hi")


if __name__ == "__main__":
    unittest.main()
