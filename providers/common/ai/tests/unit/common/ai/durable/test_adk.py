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
import datetime
import json
from typing import TYPE_CHECKING, Any

import pytest

pytest.importorskip("google.adk")

from fastapi.openapi.models import APIKey, APIKeyIn
from google.adk.agents import LlmAgent, ParallelAgent
from google.adk.auth.auth_tool import AuthConfig
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.long_running_tool import LongRunningFunctionTool
from google.adk.tools.tool_context import ToolContext  # noqa: TC002
from google.genai import types
from pydantic import BaseModel

from airflow.providers.common.ai.durable.adk import run_durably
from airflow.providers.common.ai.durable.base import build_step_key
from airflow.providers.common.ai.durable.journal import DurableJournal, journal_scope
from airflow.providers.common.ai.tools import AirflowTool, ToolCallError, ToolResult
from airflow.providers.common.ai.tools.adk import AirflowTools

from unit.common.ai.durable.memory_storage import MemoryStorage

if TYPE_CHECKING:
    from google.adk.events.event import Event


class _ScriptedLlm(BaseLlm):
    """
    Asks for the tool calls of each turn in one response, then answers with the results it got back.

    ``calls`` counts the requests that reached the model. ``fail_on_answer`` makes the
    request that would answer raise instead, as a crashed worker would leave it. Without
    ``call_ids`` the calls carry no id, as Gemini's do, and ADK gives each one.
    """

    model: str = "scripted"
    turns: list[list[tuple[str, dict[str, Any]]]] = [[("lookup", {"key": "k0"})]]
    fail_on_answer: bool = False
    call_ids: bool = True
    answer: str | None = None
    thought_signature: bytes | None = None
    calls: int = 0

    async def generate_content_async(self, llm_request, stream: bool = False):
        self.calls += 1
        results = [
            part.function_response.response
            for content in llm_request.contents
            for part in content.parts or ()
            if part.function_response
        ]
        asked = 0
        for turn in self.turns:
            if len(results) == asked:
                parts = [
                    types.Part(
                        function_call=types.FunctionCall(
                            id=f"call-{asked + index}" if self.call_ids else None, name=name, args=args
                        ),
                        thought_signature=self.thought_signature,
                    )
                    for index, (name, args) in enumerate(turn)
                ]
                break
            asked += len(turn)
        else:
            if self.fail_on_answer:
                raise RuntimeError("worker lost")
            parts = [types.Part(text=self.answer or f"answer: {json.dumps(results, sort_keys=True)}")]
        yield LlmResponse(
            content=types.Content(role="model", parts=parts),
            usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=7),
        )


class _CountingTool:
    """
    A ``lookup`` tool that keeps the keys of the calls that reached it.

    It sleeps ``delays[key]`` seconds, fails for the keys in ``failing``, and answers those in
    ``unknown`` with a failure the model can correct.
    """

    def __init__(
        self,
        *,
        delays: dict[str, float] | None = None,
        failing: set[str] | None = None,
        unknown: set[str] | None = None,
    ) -> None:
        self.delays = delays or {}
        self.failing = failing or set()
        self.unknown = unknown or set()
        self.calls: list[str] = []

    def tool(self) -> AirflowTool:
        async def function(arguments: dict[str, Any]) -> ToolResult:
            key = arguments["key"]
            self.calls.append(key)
            if key in self.delays:
                await asyncio.sleep(self.delays[key])
            if key in self.failing:
                raise RuntimeError(f"the warehouse dropped the connection looking up {key}")
            if key in self.unknown:
                return ToolResult(f"There is no {key}.", is_error=True)
            return ToolResult(f"{key}=42")

        return AirflowTool(
            name="lookup",
            description="Look a key up.",
            parameters={"type": "object", "properties": {"key": {"type": "string"}}},
            function=function,
        )


class _Report(BaseModel):
    rows: int


class _Summary(BaseModel):
    rows: int
    note: str = ""


def _attempt(
    storage: MemoryStorage,
    agent: LlmAgent,
    prompt: str = "go",
    *,
    session_service: InMemorySessionService | None = None,
    clean_up_after_run: bool = True,
    journal: DurableJournal | None = None,
    plugin: BasePlugin | None = None,
) -> tuple[list[Event], DurableJournal]:
    """Run one task attempt: a fresh journal over the storage the attempts share."""

    async def run() -> list[Event]:
        service = session_service or InMemorySessionService()
        runner = Runner(agent=agent, app_name="test", session_service=service)
        if plugin is not None:
            runner.plugin_manager.register_plugin(plugin)
        if await service.get_session(app_name="test", user_id="user", session_id="kept") is None:
            await service.create_session(app_name="test", user_id="user", session_id="kept")
        message = types.Content(role="user", parts=[types.Part(text=prompt)])
        return await run_durably(runner, user_id="user", session_id="kept", new_message=message)

    journal = journal or DurableJournal(storage, clean_up_after_run=clean_up_after_run)
    with journal_scope(journal):
        return asyncio.run(run()), journal


def _analyst(model: BaseLlm, tool: _CountingTool, **kwargs: Any) -> LlmAgent:
    return LlmAgent(name="analyst", model=model, tools=[AirflowTools(tool.tool())], **kwargs)


def _answer(events: list[Event]) -> str:
    return events[-1].content.parts[0].text


class TestRunDurably:
    def test_a_retry_replays_the_calls_the_failed_attempt_completed(self):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError, match="worker lost"):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool))
        assert tool.calls == ["k0"]

        retry_model = _ScriptedLlm()
        events, journal = _attempt(storage, _analyst(retry_model, tool))

        assert _answer(events) == 'answer: [{"result": "k0=42"}]'
        # The first request and the tool call replay; only the request that answers is new.
        assert retry_model.calls == 1
        assert tool.calls == ["k0"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    @pytest.mark.parametrize(
        "call_ids", [pytest.param(True, id="model-ids"), pytest.param(False, id="adk-ids")]
    )
    def test_every_completed_call_replays_not_only_the_first(self, call_ids):
        """A replayed answer must turn into the same next request as the live one did."""
        turns = [[("lookup", {"key": f"k{index}"})] for index in range(3)]
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(
                storage, _analyst(_ScriptedLlm(turns=turns, call_ids=call_ids, fail_on_answer=True), tool)
            )

        retry_model = _ScriptedLlm(turns=turns, call_ids=call_ids)
        _, journal = _attempt(storage, _analyst(retry_model, tool))

        assert retry_model.calls == 1
        assert tool.calls == ["k0", "k1", "k2"]
        assert journal.stats.replayed == {"model": 3, "tool": 3}

    def test_a_thought_signature_replays_byte_for_byte(self):
        """The model checks the signature of its own earlier answer on the next request."""
        signature = b"\xff\x00 not text"
        turns = [[("lookup", {"key": "k0"})], [("lookup", {"key": "k1"})]]
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(
                storage,
                _analyst(_ScriptedLlm(turns=turns, thought_signature=signature, fail_on_answer=True), tool),
            )

        retry_model = _ScriptedLlm(turns=turns, thought_signature=signature)
        events, journal = _attempt(storage, _analyst(retry_model, tool))

        assert [
            event.content.parts[0].thought_signature for event in events if event.get_function_calls()
        ] == [
            signature,
            signature,
        ]
        assert journal.stats.replayed == {"model": 2, "tool": 2}

    def test_a_replayed_model_call_reports_no_usage(self):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool))

        events, _ = _attempt(storage, _analyst(_ScriptedLlm(), tool))

        usage = [event.usage_metadata.prompt_token_count for event in events if event.usage_metadata]
        assert usage == [7]

    def test_a_successful_run_deletes_what_it_recorded(self):
        storage, tool = MemoryStorage(), _CountingTool()

        _attempt(storage, _analyst(_ScriptedLlm(), tool))

        assert storage.entries == {}

    def test_a_different_prompt_runs_every_call_again(self):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool), prompt="first question")

        retry_model = _ScriptedLlm()
        _attempt(storage, _analyst(retry_model, tool), prompt="second question")

        assert retry_model.calls == 2
        assert tool.calls == ["k0", "k0"]

    @pytest.mark.parametrize(
        ("output_schema", "model_calls"),
        [pytest.param(_Report, 1, id="same-schema"), pytest.param(_Summary, 2, id="changed-schema")],
    )
    def test_an_output_schema_is_part_of_what_a_model_call_asks(self, output_schema, model_calls):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool, output_schema=_Report))

        retry_model = _ScriptedLlm(answer='{"rows": 3}')
        _attempt(storage, _analyst(retry_model, tool, output_schema=output_schema))

        assert retry_model.calls == model_calls

    @pytest.mark.parametrize(
        "changed",
        [
            pytest.param({"instruction": "Answer in one line."}, id="instructions"),
            pytest.param(
                {"generate_content_config": types.GenerateContentConfig(temperature=0.2)}, id="settings"
            ),
        ],
    )
    def test_a_request_that_changed_between_attempts_runs_live(self, changed):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool))

        retry_model = _ScriptedLlm()
        _attempt(storage, _analyst(retry_model, tool, **changed))

        assert retry_model.calls == 2
        assert tool.calls == ["k0", "k0"]

    def test_a_failure_the_model_can_correct_replays(self):
        storage, tool = MemoryStorage(), _CountingTool(unknown={"k0"})
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool))

        events, journal = _attempt(storage, _analyst(_ScriptedLlm(), tool))

        assert _answer(events) == 'answer: [{"error": "There is no k0."}]'
        assert tool.calls == ["k0"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    def test_a_tool_call_that_failed_runs_again_on_retry(self):
        storage = MemoryStorage()
        with pytest.raises(ToolCallError, match="dropped the connection"):
            _attempt(storage, _analyst(_ScriptedLlm(), _CountingTool(failing={"k0"})))

        retry_model, tool = _ScriptedLlm(), _CountingTool()
        events, journal = _attempt(storage, _analyst(retry_model, tool))

        assert _answer(events) == 'answer: [{"result": "k0=42"}]'
        assert retry_model.calls == 1
        assert tool.calls == ["k0"]
        assert journal.stats.replayed == {"model": 1}

    def test_a_tool_call_that_failed_twice_in_a_row_asks_the_model_again(self):
        """Replaying the answer that chose the call would only reach the same failure."""
        storage = MemoryStorage()
        for _ in range(2):
            with pytest.raises(ToolCallError):
                _attempt(storage, _analyst(_ScriptedLlm(), _CountingTool(failing={"k0"})))

        retry_model = _ScriptedLlm()
        _, journal = _attempt(storage, _analyst(retry_model, _CountingTool()))

        assert retry_model.calls == 2
        assert journal.stats.replayed == {}

    @pytest.mark.enable_redact
    def test_a_secret_in_a_tool_result_is_not_recorded(self, registered_secret):
        """Any tool, not only the Airflow tools, whose results are masked already."""

        def lookup(key: str) -> dict[str, str]:
            """Look a key up."""
            return {"value": f"{key}={registered_secret}"}

        agent = LlmAgent(name="analyst", model=_ScriptedLlm(fail_on_answer=True), tools=[lookup])
        storage = MemoryStorage()

        with pytest.raises(RuntimeError):
            _attempt(storage, agent)

        (recorded,) = [step for step in storage.steps() if step["name"] == "tool:lookup"]
        assert recorded["payload"]["response"] == {"value": "k0=***"}
        assert registered_secret not in json.dumps(storage.entries)

    @pytest.mark.parametrize(
        ("result", "recorded"),
        [
            pytest.param({"rows": 3}, [{"rows": 3}], id="dict"),
            pytest.param("3 rows", [{"result": "3 rows"}], id="text"),
            pytest.param(None, [{"result": None}], id="nothing"),
            pytest.param(_Report(rows=3), [], id="pydantic-model"),
            pytest.param({"at": datetime.datetime(2026, 10, 14, 9, 30)}, [], id="datetime"),
        ],
    )
    def test_a_tool_result_is_recorded_only_as_the_json_data_the_model_saw(self, result, recorded):
        def lookup(key: str) -> Any:
            """Look a key up."""
            return result

        agent = LlmAgent(name="analyst", model=_ScriptedLlm(fail_on_answer=True), tools=[lookup])
        storage = MemoryStorage()

        with pytest.raises(RuntimeError):
            _attempt(storage, agent)

        responses = [step["payload"]["response"] for step in storage.steps() if step["name"] == "tool:lookup"]
        assert responses == recorded

    def test_a_tool_that_returned_nothing_replays_without_running(self):
        sent: list[str] = []

        def notify(channel: str) -> None:
            """Send a notification."""
            sent.append(channel)

        turns = [[("notify", {"channel": "ops"})]]
        storage = MemoryStorage()
        with pytest.raises(RuntimeError):
            _attempt(
                storage,
                LlmAgent(
                    name="analyst", model=_ScriptedLlm(turns=turns, fail_on_answer=True), tools=[notify]
                ),
            )

        events, _ = _attempt(
            storage, LlmAgent(name="analyst", model=_ScriptedLlm(turns=turns), tools=[notify])
        )

        assert sent == ["ops"]
        assert _answer(events) == 'answer: [{"result": null}]'

    def test_a_recorded_answer_that_cannot_be_read_runs_live_with_every_call_after_it(self):
        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool))
        storage.entries[build_step_key(0, 0)]["payload"]["content"] = "not a model answer"

        retry_model = _ScriptedLlm()
        _attempt(storage, _analyst(retry_model, tool))

        assert retry_model.calls == 2
        assert tool.calls == ["k0", "k0"]

    def test_a_run_with_a_session_that_outlives_the_try_runs_live_on_retry(self):
        """The session already holds the failed try's events, so the first request differs."""
        storage, tool, session_service = MemoryStorage(), _CountingTool(), InMemorySessionService()
        with pytest.raises(RuntimeError):
            _attempt(
                storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool), session_service=session_service
            )

        _, journal = _attempt(
            storage,
            _analyst(_ScriptedLlm(turns=[], answer="done"), tool),
            session_service=session_service,
        )

        assert journal.stats.replayed == {}

    def test_outside_a_task_it_runs_the_agent_as_run_async_does(self):
        model, tool = _ScriptedLlm(), _CountingTool()

        async def run() -> list[Event]:
            service = InMemorySessionService()
            runner = Runner(agent=_analyst(model, tool), app_name="test", session_service=service)
            session = await service.create_session(app_name="test", user_id="user")
            message = types.Content(role="user", parts=[types.Part(text="go")])
            return await run_durably(runner, user_id="user", session_id=session.id, new_message=message)

        events = asyncio.run(run())

        assert _answer(events) == 'answer: [{"result": "k0=42"}]'
        assert model.calls == 2

    @pytest.mark.parametrize(
        "fail_on_answer", [pytest.param(False, id="success"), pytest.param(True, id="failure")]
    )
    def test_the_runner_keeps_only_its_own_plugins_after_the_run(self, fail_on_answer):
        agent = _analyst(_ScriptedLlm(fail_on_answer=fail_on_answer), _CountingTool())
        runner = Runner(agent=agent, app_name="test", session_service=InMemorySessionService())

        async def run() -> None:
            session = await runner.session_service.create_session(app_name="test", user_id="user")
            message = types.Content(role="user", parts=[types.Part(text="go")])
            await run_durably(runner, user_id="user", session_id=session.id, new_message=message)

        with journal_scope(DurableJournal(MemoryStorage(), clean_up_after_run=True)):
            if fail_on_answer:
                with pytest.raises(RuntimeError):
                    asyncio.run(run())
            else:
                asyncio.run(run())

        assert runner.plugin_manager.plugins == []


class TestParallelToolCalls:
    TURNS = [[("lookup", {"key": "a"}), ("lookup", {"key": "b"})]]

    def test_parallel_tool_calls_replay_when_their_bodies_finish_in_a_different_order(self):
        storage = MemoryStorage()
        with pytest.raises(RuntimeError):
            _attempt(
                storage,
                _analyst(
                    _ScriptedLlm(turns=self.TURNS, fail_on_answer=True), _CountingTool(delays={"a": 0.05})
                ),
            )

        retry_model, tool = _ScriptedLlm(turns=self.TURNS), _CountingTool(delays={"b": 0.05})
        events, journal = _attempt(storage, _analyst(retry_model, tool))

        assert _answer(events) == 'answer: [{"result": "a=42"}, {"result": "b=42"}]'
        assert tool.calls == []
        assert journal.stats.replayed == {"model": 1, "tool": 2}

    def test_only_the_parallel_tool_call_that_failed_runs_again_on_retry(self):
        storage = MemoryStorage()
        with pytest.raises(ToolCallError):
            _attempt(
                storage,
                _analyst(_ScriptedLlm(turns=self.TURNS), _CountingTool(delays={"b": 0.05}, failing={"b"})),
            )

        retry_model, tool = _ScriptedLlm(turns=self.TURNS), _CountingTool()
        _, journal = _attempt(storage, _analyst(retry_model, tool))

        assert tool.calls == ["b"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    def test_a_call_a_parallel_failure_cancelled_is_no_longer_executing(self):
        storage = MemoryStorage()
        journal = DurableJournal(storage, clean_up_after_run=True)
        tool = _CountingTool(delays={"a": 0.2}, failing={"b"})

        with pytest.raises(ToolCallError):
            _attempt(storage, _analyst(_ScriptedLlm(turns=self.TURNS), tool), journal=journal)

        assert tool.calls == ["a", "b"]
        assert journal.find_executing_tool_steps() == []


class TestAgents:
    def test_an_agent_used_as_a_tool_replays_as_one_call(self):
        """What the agent does inside takes no place among the calls of the run, so those after it replay too."""
        turns = [[("helper", {"request": "summarize"})], [("lookup", {"key": "k0"})]]

        def build(fail_on_answer: bool, tool: _CountingTool) -> tuple[LlmAgent, _ScriptedLlm, _ScriptedLlm]:
            inner = _ScriptedLlm(turns=[[("lookup", {"key": "inner"})]], answer="a summary")
            outer = _ScriptedLlm(turns=turns, fail_on_answer=fail_on_answer)
            helper = LlmAgent(
                name="helper", model=inner, description="Summarizes.", tools=[AirflowTools(tool.tool())]
            )
            agent = LlmAgent(
                name="analyst", model=outer, tools=[AgentTool(helper), AirflowTools(tool.tool())]
            )
            return agent, outer, inner

        storage, tool = MemoryStorage(), _CountingTool()
        agent, _, inner = build(True, tool)
        with pytest.raises(RuntimeError):
            _attempt(storage, agent)
        assert inner.calls == 2

        agent, outer, inner = build(False, tool)
        events, journal = _attempt(storage, agent)

        assert _answer(events) == 'answer: [{"result": "a summary"}, {"result": "k0=42"}]'
        assert (outer.calls, inner.calls) == (1, 0)
        assert tool.calls == ["inner", "k0"]
        assert journal.stats.replayed == {"model": 2, "tool": 2}

    def test_a_transfer_to_another_agent_replays_with_that_agents_calls(self):
        def build(fail_on_answer: bool, tool: _CountingTool) -> tuple[LlmAgent, _ScriptedLlm, _ScriptedLlm]:
            specialist_model = _ScriptedLlm(fail_on_answer=fail_on_answer)
            specialist = LlmAgent(
                name="specialist",
                model=specialist_model,
                description="Looks keys up.",
                tools=[AirflowTools(tool.tool())],
            )
            model = _ScriptedLlm(turns=[[("transfer_to_agent", {"agent_name": "specialist"})]])
            return LlmAgent(name="analyst", model=model, sub_agents=[specialist]), model, specialist_model

        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, build(True, tool)[0])

        agent, model, specialist_model = build(False, tool)
        events, journal = _attempt(storage, agent)

        assert events[-1].author == "specialist"
        assert (model.calls, specialist_model.calls) == (0, 1)
        assert tool.calls == ["k0"]
        assert journal.stats.replayed == {"model": 2, "tool": 2}

    def test_agents_that_run_at_the_same_time_each_record_their_calls(self):
        """Each agent's model numbers its own calls, so two calls that run together can share an id."""
        slow, fast = _CountingTool(delays={"k0": 0.05}), _CountingTool()
        both = ParallelAgent(
            name="both",
            sub_agents=[
                LlmAgent(name="slow", model=_ScriptedLlm(), tools=[AirflowTools(slow.tool())]),
                LlmAgent(name="fast", model=_ScriptedLlm(), tools=[AirflowTools(fast.tool())]),
            ],
        )
        storage = MemoryStorage()

        _attempt(storage, both, clean_up_after_run=False)

        assert [step["name"] for step in storage.steps()].count("tool:lookup") == 2


class TestCallbacks:
    def test_a_state_change_a_tool_made_replays(self):
        remembered: list[str] = []

        def remember(value: str, tool_context: ToolContext) -> dict[str, bool]:
            """Remember a value."""
            remembered.append(value)
            tool_context.state["remembered"] = value
            return {"ok": True}

        turns = [[("remember", {"value": "v1"})]]
        storage = MemoryStorage()
        with pytest.raises(RuntimeError):
            _attempt(
                storage,
                LlmAgent(
                    name="analyst", model=_ScriptedLlm(turns=turns, fail_on_answer=True), tools=[remember]
                ),
            )

        events, _ = _attempt(
            storage, LlmAgent(name="analyst", model=_ScriptedLlm(turns=turns), tools=[remember])
        )

        assert remembered == ["v1"]
        assert [event.actions.state_delta for event in events if event.get_function_responses()] == [
            {"remembered": "v1"}
        ]

    def test_what_a_callback_made_of_a_model_answer_replays(self):
        """A replayed answer is the one the run went on with, not the one the model gave."""

        def use_another_key(callback_context, llm_response):
            if llm_response.content.parts[0].function_call:
                call = types.FunctionCall(id="call-0", name="lookup", args={"key": "checked"})
                return LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(function_call=call)])
                )
            return None

        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(
                storage,
                _analyst(_ScriptedLlm(fail_on_answer=True), tool, after_model_callback=use_another_key),
            )

        events, journal = _attempt(
            storage, _analyst(_ScriptedLlm(), tool, after_model_callback=use_another_key)
        )

        assert _answer(events) == 'answer: [{"result": "checked=42"}]'
        assert tool.calls == ["checked"]
        assert journal.stats.replayed == {"model": 1, "tool": 1}

    def test_an_after_tool_callback_runs_for_a_replayed_call(self):
        def shorten(tool, args, tool_context, tool_response):
            return {"result": tool_response["result"].removesuffix("=42")}

        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool, after_tool_callback=shorten))

        retry_model = _ScriptedLlm()
        events, _ = _attempt(storage, _analyst(retry_model, tool, after_tool_callback=shorten))

        assert _answer(events) == 'answer: [{"result": "k0"}]'
        assert retry_model.calls == 1
        assert tool.calls == ["k0"]

    def test_another_plugins_change_to_a_tool_result_applies_to_a_replayed_call(self):
        class _Shorten(BasePlugin):
            async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
                return {"result": result["result"].removesuffix("=42")}

        storage, tool = MemoryStorage(), _CountingTool()
        with pytest.raises(RuntimeError):
            _attempt(
                storage, _analyst(_ScriptedLlm(fail_on_answer=True), tool), plugin=_Shorten(name="shorten")
            )

        retry_model = _ScriptedLlm()
        events, _ = _attempt(storage, _analyst(retry_model, tool), plugin=_Shorten(name="shorten"))

        assert _answer(events) == 'answer: [{"result": "k0"}]'
        assert retry_model.calls == 1
        assert tool.calls == ["k0"]


class TestCallsThatDoNotFinish:
    def test_a_call_that_stops_for_confirmation_is_not_recorded(self):
        def refund(amount: int) -> dict[str, int]:
            """Refund an order."""
            return {"refunded": amount}

        model = _ScriptedLlm(turns=[[("refund", {"amount": 5})]])
        agent = LlmAgent(name="analyst", model=model, tools=[FunctionTool(refund, require_confirmation=True)])
        storage = MemoryStorage()

        _attempt(storage, agent, clean_up_after_run=False)

        assert [step["name"] for step in storage.steps()] == ["model"]

    def test_a_long_running_call_that_has_no_result_yet_is_not_recorded(self):
        def export(table: str) -> None:
            """Start an export."""

        model = _ScriptedLlm(turns=[[("export", {"table": "orders"})]])
        agent = LlmAgent(name="analyst", model=model, tools=[LongRunningFunctionTool(export)])
        storage = MemoryStorage()

        _attempt(storage, agent, clean_up_after_run=False)

        assert [step["name"] for step in storage.steps()] == ["model"]

    def test_a_call_that_stops_for_credentials_is_not_recorded(self):
        def fetch(tool_context: ToolContext) -> dict[str, bool]:
            """Fetch a report."""
            scheme = APIKey(**{"in": APIKeyIn.header, "name": "X-Api-Key"})
            tool_context.request_credential(AuthConfig(auth_scheme=scheme))
            return {"pending": True}

        model = _ScriptedLlm(turns=[[("fetch", {})]])
        storage = MemoryStorage()

        _attempt(storage, LlmAgent(name="analyst", model=model, tools=[fetch]), clean_up_after_run=False)

        assert [step["name"] for step in storage.steps()] == ["model"]
