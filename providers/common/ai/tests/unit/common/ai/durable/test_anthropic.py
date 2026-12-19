# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest

pytest.importorskip("anthropic")

import httpx2
from anthropic import (
    Anthropic,
    AsyncAnthropic,
    DefaultAsyncHttpxClient,
    DefaultHttpxClient,
    InternalServerError,
    Middleware,
)
from anthropic.lib.tools import ToolError, beta_async_tool, beta_tool
from anthropic.types.beta import BetaTextBlock
from pydantic import BaseModel

from airflow.providers.common.ai.durable.anthropic import run_durably, run_durably_async
from airflow.providers.common.ai.durable.base import build_step_key
from airflow.providers.common.ai.durable.journal import DurableJournal, journal_scope
from airflow.providers.common.ai.exceptions import ToolRunnerMaxIterationsError
from airflow.providers.common.ai.tools import AirflowTool, ToolCallError, ToolResult
from airflow.providers.common.ai.tools.anthropic import AirflowTools, AsyncAirflowTools

from unit.common.ai.durable.memory_storage import MemoryStorage

if TYPE_CHECKING:
    from anthropic.types.beta.parsed_beta_message import ParsedBetaMessage


class _ScriptedModel:
    """
    Stands in for the Messages API: asks for the tool calls of each turn, then answers with the results it got.

    ``requests`` keeps every request body that reached it. ``fail_on_answer`` makes the request
    that would answer return a 500 instead, as an outage would leave it, and ``outages`` is how
    many requests get a 500 before any is answered.
    """

    def __init__(
        self,
        turns: list[list[tuple[str, dict[str, Any]]]] | None = None,
        *,
        fail_on_answer: bool = False,
        answer: str | None = None,
        outages: int = 0,
    ) -> None:
        self.turns = [[("lookup", {"key": "k0"})]] if turns is None else turns
        self.fail_on_answer = fail_on_answer
        self.answer = answer
        self.outages = outages
        self.requests: list[dict[str, Any]] = []

    @staticmethod
    def results(body: dict[str, Any]) -> list[dict[str, Any]]:
        """Every ``tool_result`` block of a request, in order."""
        return [
            block
            for message in body["messages"]
            if message["role"] == "user" and isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_result"
        ]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if self.outages:
            self.outages -= 1
            return self._outage()
        body = json.loads(request.content)
        self.requests.append(body)
        results = self.results(body)
        asked = 0
        for index, turn in enumerate(self.turns):
            if len(results) == asked:
                content = [
                    {"type": "tool_use", "id": f"toolu_{asked + call}", "name": name, "input": tool_input}
                    for call, (name, tool_input) in enumerate(turn)
                ]
                return self._message(f"msg_{index}", content, "tool_use")
            asked += len(turn)
        if self.fail_on_answer:
            return self._outage()
        text = self.answer or json.dumps([result["content"] for result in results])
        return self._message("msg_answer", [{"type": "text", "text": text}], "end_turn")

    @staticmethod
    def _outage() -> httpx2.Response:
        return httpx2.Response(
            500,
            headers={"retry-after-ms": "1"},
            json={"type": "error", "error": {"type": "api_error", "message": "worker lost"}},
        )

    @staticmethod
    def _message(message_id: str, content: list[dict[str, Any]], stop_reason: str) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": content,
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": {"input_tokens": 7, "output_tokens": 3},
            },
        )


class _CountingTool:
    """
    A ``lookup`` tool that keeps the keys of the calls that reached it.

    It fails for the keys in ``failing``, and answers those in ``unknown`` with a failure the
    model can correct.
    """

    def __init__(self, *, failing: set[str] | None = None, unknown: set[str] | None = None) -> None:
        self.failing = failing or set()
        self.unknown = unknown or set()
        self.calls: list[str] = []

    def tool(self) -> AirflowTool:
        async def function(arguments: dict[str, Any]) -> ToolResult:
            key = arguments["key"]
            self.calls.append(key)
            if key in self.failing:
                raise RuntimeError(f"the warehouse dropped the connection looking up {key}")
            if key in self.unknown:
                return ToolResult(f"There is no {key}.", is_error=True)
            return ToolResult(f"{key}=42")

        return AirflowTool(
            name="lookup",
            description="Look a key up.",
            parameters={"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
            function=function,
        )


class _Report(BaseModel):
    rows: int


_REQUEST: dict[str, Any] = {
    "model": "claude-test",
    "max_tokens": 100,
    "messages": [{"role": "user", "content": "go"}],
}


def _run_sync(
    model: _ScriptedModel,
    tools: list[Any],
    max_retries: int = 0,
    middleware: list[Middleware] | None = None,
    **kwargs: Any,
) -> Any:
    client = Anthropic(
        api_key="test",
        max_retries=max_retries,
        middleware=middleware,
        http_client=DefaultHttpxClient(transport=httpx2.MockTransport(model)),
    )
    return run_durably(client, tools=tools, **{**_REQUEST, **kwargs})


def _run_async(
    model: _ScriptedModel,
    tools: list[Any],
    max_retries: int = 0,
    middleware: list[Middleware] | None = None,
    **kwargs: Any,
) -> Any:
    async def run() -> Any:
        client = AsyncAnthropic(
            api_key="test",
            max_retries=max_retries,
            middleware=middleware,
            http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(model)),
        )
        return await run_durably_async(client, tools=tools, **{**_REQUEST, **kwargs})

    return asyncio.run(run())


@pytest.fixture(
    params=[
        pytest.param((AirflowTools, beta_tool, _run_sync), id="sync"),
        pytest.param((AsyncAirflowTools, beta_async_tool, _run_async), id="async"),
    ]
)
def flavour(request):
    """The adapter class, the SDK's own tool decorator, and the function that runs a client durably."""
    return request.param


@pytest.fixture
def attempt(flavour):
    tools_class, _, run = flavour

    def attempt(
        storage: MemoryStorage,
        model: _ScriptedModel,
        *sources: Any,
        clean_up_after_run: bool = True,
        **kwargs: Any,
    ) -> tuple[ParsedBetaMessage[Any], DurableJournal]:
        """Run one task attempt: a fresh journal over the storage the attempts share."""
        tools = [
            tool
            for source in sources
            for tool in (tools_class(source).tools if isinstance(source, AirflowTool) else [source])
        ]
        journal = DurableJournal(storage, clean_up_after_run=clean_up_after_run)
        with journal_scope(journal):
            return run(model, tools, **kwargs), journal

    return attempt


@pytest.fixture
def own_tool(flavour):
    """Build a ``send`` tool with the SDK's own decorator, which keeps the keys of the calls that reached it."""
    _, decorate, _ = flavour

    def build(calls: list[str], result: Any = "sent", error: Exception | None = None) -> Any:
        def reached(key: str) -> Any:
            calls.append(key)
            if error is not None:
                raise error
            return result() if callable(result) else result

        if decorate is beta_tool:

            def send(key: str) -> Any:
                """Send a key."""
                return reached(key)

            return beta_tool(send)

        async def send_async(key: str) -> Any:
            """Send a key."""
            return reached(key)

        return beta_async_tool(send_async, name="send")

    return build


def _answer(message: ParsedBetaMessage[Any]) -> Any:
    """The tool results the scripted model echoed back as its answer."""
    return json.loads(message.content[0].text)


class TestRunDurably:
    def test_a_retry_replays_the_calls_the_failed_attempt_completed(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(InternalServerError, match="worker lost"):
            attempt(storage, _ScriptedModel(fail_on_answer=True), tool.tool())
        assert tool.calls == ["k0"]
        # The request that failed left nothing to replay.
        assert [step["name"] for step in storage.steps()] == ["model", "tool:lookup"]

        retry_model = _ScriptedModel()
        message, journal = attempt(storage, retry_model, tool.tool())

        assert _answer(message) == ["k0=42"]
        # The first request and the tool call replay; only the request that answers is new.
        assert len(retry_model.requests) == 1
        assert tool.calls == ["k0"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    def test_every_completed_call_replays_not_only_the_first(self, attempt):
        """A replayed answer must turn into the same next request as the live one did."""
        turns = [[("lookup", {"key": f"k{index}"})] for index in range(3)]
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(turns, fail_on_answer=True), tool.tool())

        retry_model = _ScriptedModel(turns)
        message, journal = attempt(storage, retry_model, tool.tool())

        assert _answer(message) == ["k0=42", "k1=42", "k2=42"]
        assert len(retry_model.requests) == 1
        assert tool.calls == ["k0", "k1", "k2"]
        assert journal.stats.replayed == {"model": 3, "tool": 3}

    def test_a_run_that_succeeds_leaves_nothing_recorded(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool()

        message, _ = attempt(storage, _ScriptedModel(), tool.tool())

        assert _answer(message) == ["k0=42"]
        assert storage.entries == {}

    def test_outside_a_task_the_runner_runs_as_it_is(self, flavour):
        tools_class, _, run = flavour
        tool, model = _CountingTool(), _ScriptedModel()

        message = run(model, tools_class(tool.tool()).tools)

        assert _answer(message) == ["k0=42"]
        assert len(model.requests) == 2

    def test_a_changed_prompt_runs_every_call_again(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(fail_on_answer=True), tool.tool())

        retry_model = _ScriptedModel()
        _, journal = attempt(
            storage, retry_model, tool.tool(), messages=[{"role": "user", "content": "go again"}]
        )

        assert len(retry_model.requests) == 2
        assert tool.calls == ["k0", "k0"]
        assert not journal.stats.replayed

    def test_a_tool_call_that_failed_the_run_runs_again(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool(failing={"k0"})
        with pytest.raises(ToolCallError, match="dropped the connection"):
            attempt(storage, _ScriptedModel(), tool.tool())

        tool.failing.clear()
        retry_model = _ScriptedModel()
        message, journal = attempt(storage, retry_model, tool.tool())

        assert _answer(message) == ["k0=42"]
        # The model is not asked again for the call that failed; the call itself is made again.
        assert len(retry_model.requests) == 1
        assert tool.calls == ["k0", "k0"]
        assert journal.stats.replayed == {"model": 1}

    def test_the_calls_of_a_turn_before_the_one_that_failed_replay(self, attempt):
        turns = [[("lookup", {"key": "a"}), ("lookup", {"key": "b"}), ("lookup", {"key": "c"})]]
        storage, tool = MemoryStorage(), _CountingTool(failing={"b"})
        with pytest.raises(ToolCallError):
            attempt(storage, _ScriptedModel(turns), tool.tool())
        # The call after the failure was not started.
        assert tool.calls == ["a", "b"]

        tool.failing.clear()
        message, journal = attempt(storage, _ScriptedModel(turns), tool.tool())

        assert _answer(message) == ["a=42", "b=42", "c=42"]
        assert tool.calls == ["a", "b", "b", "c"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    def test_a_failure_the_model_can_correct_replays_as_one(self, attempt):
        turns = [[("lookup", {"key": "missing"})], [("lookup", {"key": "k1"})]]
        storage, tool = MemoryStorage(), _CountingTool(unknown={"missing"})
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(turns, fail_on_answer=True), tool.tool())

        retry_model = _ScriptedModel(turns)
        message, _ = attempt(storage, retry_model, tool.tool())

        assert _answer(message) == ["There is no missing.", "k1=42"]
        assert tool.calls == ["missing", "k1"]
        (corrected, _) = _ScriptedModel.results(retry_model.requests[-1])
        assert corrected["is_error"] is True

    def test_a_function_tool_of_your_own_replays(self, attempt, own_tool):
        calls: list[str] = []
        storage, turns = MemoryStorage(), [[("send", {"key": "k0"})]]
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(turns, fail_on_answer=True), own_tool(calls))

        message, journal = attempt(storage, _ScriptedModel(turns), own_tool(calls))

        assert _answer(message) == ["sent"]
        assert calls == ["k0"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    def test_an_exception_the_runner_hands_to_the_model_is_not_recorded(self, attempt, own_tool):
        """The runner turns it into an error result, so only a retry can tell whether it was transient."""
        calls: list[str] = []
        storage, turns = MemoryStorage(), [[("send", {"key": "k0"})]]
        with pytest.raises(InternalServerError):
            attempt(
                storage,
                _ScriptedModel(turns, fail_on_answer=True),
                own_tool(calls, error=RuntimeError("mail server down")),
            )

        attempt(storage, _ScriptedModel(turns), own_tool(calls))

        assert calls == ["k0", "k0"]

    def test_a_tool_error_of_your_own_replays_as_one(self, attempt, own_tool):
        calls: list[str] = []
        storage, turns = MemoryStorage(), [[("send", {"key": "k0"})]]
        with pytest.raises(InternalServerError):
            attempt(
                storage,
                _ScriptedModel(turns, fail_on_answer=True),
                own_tool(calls, error=ToolError("no such key")),
            )

        retry_model = _ScriptedModel(turns)
        message, _ = attempt(storage, retry_model, own_tool(calls))

        assert _answer(message) == ["no such key"]
        assert calls == ["k0"]
        (result,) = _ScriptedModel.results(retry_model.requests[-1])
        assert result["is_error"] is True

    def test_a_call_that_fails_two_tries_in_a_row_is_put_to_the_model_again(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool(failing={"k0"})
        for _ in range(2):
            with pytest.raises(ToolCallError):
                attempt(storage, _ScriptedModel(), tool.tool())

        retry_model = _ScriptedModel(turns=[])
        attempt(storage, retry_model, tool.tool())

        assert len(retry_model.requests) == 1
        assert tool.calls == ["k0", "k0"]

    @pytest.mark.parametrize(
        ("result", "replays"),
        [
            pytest.param("3 rows", True, id="text"),
            pytest.param([{"type": "text", "text": "3 rows"}], True, id="content-blocks"),
            pytest.param(lambda: iter([{"type": "text", "text": "3 rows"}]), False, id="iterator"),
            pytest.param([BetaTextBlock(type="text", text="3 rows")], False, id="not-json"),
        ],
    )
    def test_only_text_and_json_content_blocks_are_recorded(self, attempt, own_tool, result, replays):
        storage, model = MemoryStorage(), _ScriptedModel([[("send", {"key": "k0"})]], fail_on_answer=True)
        with pytest.raises(InternalServerError):
            attempt(storage, model, own_tool([], result))

        assert bool([step for step in storage.steps() if step["name"] == "tool:send"]) is replays
        # Whatever is recorded, the model gets the result the tool left.
        (sent,) = _ScriptedModel.results(model.requests[-1])
        assert "3 rows" in json.dumps(sent["content"])

    @pytest.mark.enable_redact
    def test_a_secret_in_a_tool_result_is_not_recorded(self, attempt, own_tool, registered_secret):
        """Any function tool, not only the Airflow tools, whose results are masked already."""
        storage, turns = MemoryStorage(), [[("send", {"key": "k0"})]]

        with pytest.raises(InternalServerError):
            attempt(
                storage,
                _ScriptedModel(turns, fail_on_answer=True),
                own_tool([], f"token={registered_secret}"),
            )

        (recorded,) = [step for step in storage.steps() if step["name"] == "tool:send"]
        assert recorded["payload"]["content"] == "token=***"
        assert registered_secret not in json.dumps(storage.entries)

    def test_a_replayed_answer_is_parsed_and_reports_no_usage(self, attempt):
        """A task that fails after the run has to get the same parsed answer back."""
        storage, tool = MemoryStorage(), _CountingTool()
        model = _ScriptedModel(answer='{"rows": 3}')
        live, _ = attempt(storage, model, tool.tool(), output_format=_Report, clean_up_after_run=False)
        assert live.parsed_output == _Report(rows=3)
        assert live.usage.input_tokens == 7

        retry_model = _ScriptedModel(answer='{"rows": 3}')
        replayed, _ = attempt(storage, retry_model, tool.tool(), output_format=_Report)

        assert retry_model.requests == []
        assert replayed.parsed_output == _Report(rows=3)
        assert (replayed.usage.input_tokens, replayed.usage.output_tokens) == (0, 0)

    def test_a_request_the_sdk_retried_replays(self, attempt):
        """The SDK's retry of a request is the same call, so the calls after it keep their place."""
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(outages=1, fail_on_answer=True), tool.tool(), max_retries=1)

        retry_model = _ScriptedModel()
        attempt(storage, retry_model, tool.tool())

        assert len(retry_model.requests) == 1
        assert tool.calls == ["k0"]

    def test_a_run_out_of_iterations_asks_the_model_again(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(ToolRunnerMaxIterationsError):
            attempt(storage, _ScriptedModel(), tool.tool(), max_iterations=1)

        retry_model = _ScriptedModel(turns=[])
        message, _ = attempt(storage, retry_model, tool.tool(), max_iterations=1)

        # The recorded answer asked for a tool, and would run the iterations out again.
        assert len(retry_model.requests) == 1
        assert _answer(message) == []

    def test_the_clients_own_middleware_does_not_run_for_a_replayed_call(self, attempt):
        seen: list[str] = []

        class Seen(Middleware):
            def handle(self, request, call_next):
                seen.append(request.url)
                return call_next(request)

            async def handle_async(self, request, call_next):
                seen.append(request.url)
                return await call_next(request)

        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(fail_on_answer=True), tool.tool(), middleware=[Seen()])
        assert len(seen) == 2

        attempt(storage, _ScriptedModel(), tool.tool(), middleware=[Seen()])

        assert len(seen) == 3

    def test_a_recorded_answer_that_cannot_be_read_is_asked_for_again(self, attempt):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(InternalServerError):
            attempt(storage, _ScriptedModel(fail_on_answer=True), tool.tool())
        storage.entries[build_step_key(0, 0)]["payload"] = {"id": "msg_0"}

        retry_model = _ScriptedModel()
        message, _ = attempt(storage, retry_model, tool.tool())

        assert _answer(message) == ["k0=42"]
        assert len(retry_model.requests) == 2

    def test_a_streamed_run_is_refused(self, attempt):
        with pytest.raises(ValueError, match="cannot replay a streamed response"):
            attempt(MemoryStorage(), _ScriptedModel(), _CountingTool().tool(), stream=True)
