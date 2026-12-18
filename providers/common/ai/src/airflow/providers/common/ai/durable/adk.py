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
"""
Replay a Google ADK agent's completed model and tool calls when Airflow retries its task.

.. note:: Experimental; see :ref:`howto/stability`.
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from airflow.providers.common.compat.sdk import AirflowOptionalProviderFeatureException

try:
    from google.adk.events.event_actions import EventActions
    from google.adk.models.llm_response import LlmResponse
    from google.adk.plugins.base_plugin import BasePlugin
except ImportError as e:
    raise AirflowOptionalProviderFeatureException(e)

from airflow.providers.common.ai.durable.fingerprint import _digest, fingerprint_tool_call
from airflow.providers.common.ai.durable.journal import current_journal, get_executing_step
from airflow.providers.common.ai.utils.masking import mask_secrets
from airflow.providers.common.ai.utils.task_logger import get_task_logger

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from google.adk.agents.callback_context import CallbackContext
    from google.adk.agents.invocation_context import InvocationContext
    from google.adk.events.event import Event
    from google.adk.models.llm_request import LlmRequest
    from google.adk.runners import Runner
    from google.adk.tools.base_tool import BaseTool
    from google.adk.tools.tool_context import ToolContext

    from airflow.providers.common.ai.durable.journal import DurableRun, JournalStep

__all__ = ["run_durably"]

log = get_task_logger()

# What a model response event carries of the model's answer, without the usage it cost:
# a replayed call costs nothing.
_RESPONSE_FIELDS = set(LlmResponse.model_fields) - {"usage_metadata"}


async def run_durably(runner: Runner, **kwargs: Any) -> list[Event]:
    """
    Run an agent like ``runner.run_async``, so that a retry of the task replays what already completed.

    Each model call and each tool call the run makes is recorded in the task's durable
    journal as it completes. When the task fails and Airflow retries it, the agent runs
    again from the start, and every call that asks what the previous attempt asked, in the
    same order, returns the recorded result instead of calling the model or the tool again.
    From the first call that differs, such as a model answer that changed, that call and
    every call after it run live. Once the run succeeds what was recorded is deleted, so
    clearing the task later starts the agent over.

    .. code-block:: python

        from google.adk.agents import LlmAgent
        from google.adk.runners import InMemoryRunner
        from google.genai import types

        from airflow.providers.common.ai.durable.adk import run_durably
        from airflow.providers.common.ai.tools.adk import AirflowTools
        from airflow.sdk import task


        @task(retries=3)
        async def research(question: str) -> str:
            agent = LlmAgent(name="analyst", model=model, tools=[AirflowTools(warehouse)])
            runner = InMemoryRunner(agent=agent, app_name="airflow")
            session = await runner.session_service.create_session(app_name="airflow", user_id="airflow")
            message = types.Content(role="user", parts=[types.Part(text=question)])
            events = await run_durably(runner, user_id="airflow", session_id=session.id, new_message=message)
            return events[-1].content.parts[0].text

    Recorded are the model calls and the tool calls of every agent of the run, and an
    ``AgentTool`` as one call. A model call is recorded as the event the run yields for it,
    so what a ``before_model_callback`` or an ``after_model_callback`` made of it replays
    too, and those callbacks do not run for a replayed call. A tool call is recorded with
    its result and the actions it left on its ``ToolContext``, such as a state change or a
    transfer to another agent. A replayed tool does not run, and neither do the
    ``before_tool_callback`` functions; the ``after_tool_callback`` functions do. These run
    live on every attempt: a tool call that fails, one whose result is not JSON data, one
    that stops to ask for confirmation or credentials, and a long-running tool that has no
    result yet. A replayed model call reports no usage, since it costs nothing.

    A session that outlives the task's process makes every retry run live: it holds the
    failed try's events, so the first model call no longer asks what it asked then.

    Outside a task there is no journal, and this is ``runner.run_async``.

    :param runner: The runner to run.
    :param kwargs: Passed to ``runner.run_async``, such as ``user_id``, ``session_id`` and
        ``new_message``.
    :return: The events ``runner.run_async`` yielded.
    """
    if (journal := current_journal()) is None:
        return [event async for event in runner.run_async(**kwargs)]
    durable_run = journal.start_run()
    plugin = _DurabilityPlugin(durable_run)
    # First, so that it sees each call before another plugin answers or changes it.
    runner.plugin_manager.plugins.insert(0, plugin)
    try:
        events = [event async for event in runner.run_async(**kwargs)]
    except BaseException as error:
        durable_run.fail(error)
        raise
    finally:
        runner.plugin_manager.plugins.remove(plugin)
        plugin.release()
    if journal.clean_up_after_run:
        durable_run.cleanup()
    return events


class _DurabilityPlugin(BasePlugin):
    """Replay the model and tool calls the previous attempt recorded, and record the ones that run."""

    def __init__(self, durable_run: DurableRun) -> None:
        super().__init__(name="airflow_durability")
        self.durable_run = durable_run
        # The step of each model call whose response event has not passed yet, by invocation and agent.
        self.awaiting_event: dict[tuple[str, str], JournalStep] = {}
        # The step of each tool call that is running, with the scope that marks it as executing, by the
        # id() of its context: agents that run at the same time can give their calls the same id.
        self.running: dict[int, tuple[JournalStep, AbstractContextManager[None]]] = {}

    def release(self) -> None:
        """End the executing scope of each call that ended without a callback, such as a cancelled one."""
        for _, executing in self.running.values():
            # The scope was entered in the call's own context, which is gone.
            with suppress(ValueError):
                executing.__exit__(None, None, None)

    def _is_inside_a_call(self) -> bool:
        """
        Whether a recorded call of this run is running, such as an agent called through ``AgentTool``.

        That call is recorded as one step, and a retry replays it whole, so what it does inside
        runs live rather than taking positions of the run it belongs to.
        """
        step = get_executing_step()
        return step is not None and step.durable_run is self.durable_run

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        if self._is_inside_a_call():
            return None
        step = self.durable_run.claim("model", kind="model", fingerprint=_fingerprint_request(llm_request))
        self.awaiting_event[(callback_context.invocation_id, callback_context.agent_name)] = step
        if not step.replayed:
            return None
        try:
            return LlmResponse.model_validate(step.payload)
        except ValidationError as error:
            self.durable_run.reject(step, reason=f"the recorded model response cannot be read: {error}")
            return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        # The call has no answer to record, and the next event of its agent is not one.
        key = (callback_context.invocation_id, callback_context.agent_name)
        if (step := self.awaiting_event.pop(key, None)) is not None:
            step.fail(error)
        return None

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        if (
            event.partial
            or (step := self.awaiting_event.pop((event.invocation_id, event.author), None)) is None
        ):
            return None
        if not step.replayed:
            # Masked, as the journal's other steps are; a replay hands the model its own masked answer.
            step.record(
                mask_secrets(event.model_dump(mode="json", exclude_none=True, include=_RESPONSE_FIELDS))
            )
        # A position for each tool call, in the order the model made them: they start at the same time.
        self.durable_run.reserve(
            [
                (call.id, f"tool:{call.name}", _fingerprint_tool_call(call.name, call.args, call.id))
                for call in event.get_function_calls()
                if call.id is not None and call.name is not None
            ],
            kind="tool",
        )
        return None

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        call_id = tool_context.function_call_id
        if call_id is None or self._is_inside_a_call():
            return None
        step = self.durable_run.claim_reserved(
            call_id,
            f"tool:{tool.name}",
            kind="tool",
            fingerprint=_fingerprint_tool_call(tool.name, tool_args, call_id),
        )
        if step.replayed:
            _restore_actions(tool_context.actions, step.payload["actions"])
            return step.payload["response"]
        executing = step.executing()
        executing.__enter__()
        self.running[id(tool_context)] = (step, executing)
        return None

    async def after_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext, result: dict[str, Any]
    ) -> dict[str, Any] | None:
        actions = tool_context.actions
        if (step := self._finish(tool_context)) is None:
            return None
        # The call did not run, or its result is still to come, so a retry makes it again.
        if actions.requested_tool_confirmations or actions.requested_auth_configs:
            return None
        if tool.is_long_running and not result:
            return None
        live = {
            # As ADK sends it to the model, which a replay has to hand back in place of the tool.
            "response": result if isinstance(result, dict) else {"result": result},
            "actions": actions.model_dump(exclude_defaults=True),
        }
        try:
            payload = to_jsonable_python(live)
        except ValueError:
            return None
        # Only JSON data replays as the value the tool left; media, say, would replay as text.
        if payload == live:
            # Secrets must not reach the journal any more than the model.
            step.record(mask_secrets(payload))
        return None

    async def on_tool_error_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext, error: Exception
    ) -> dict[str, Any] | None:
        if (step := self._finish(tool_context)) is not None:
            step.fail(error)
        return None

    def _finish(self, tool_context: ToolContext) -> JournalStep | None:
        """Return the step of the tool call that just ended, if it ran live, and end its executing scope."""
        step, executing = self.running.pop(id(tool_context), (None, None))
        if executing is not None:
            executing.__exit__(None, None, None)
        return step


def _restore_actions(actions: EventActions, recorded: dict[str, Any]) -> None:
    """Put what a recorded tool call left on its context back, such as state changes or a transfer."""
    restored = EventActions.model_validate(recorded)
    for name in restored.model_fields_set:
        value = getattr(restored, name)
        if isinstance(current := getattr(actions, name), dict):
            # In place: the context's state writes to this dict.
            current.update(value)
        else:
            setattr(actions, name, value)


def _fingerprint_tool_call(name: str, arguments: dict[str, Any] | None, call_id: str) -> str | None:
    # As recorded model answers are masked, so a replayed call's arguments can be too.
    return fingerprint_tool_call(name, mask_secrets(arguments or {}), call_id)


def _fingerprint_request(llm_request: LlmRequest) -> str | None:
    """
    Fingerprint what a model call asks: the model, instructions, conversation, settings and tools.

    ``None`` when the request cannot be serialized; the call then replays on position alone,
    and only right after a call that replayed.
    """
    try:
        # Masked as the recorded steps are, so a replayed conversation matches a live one.
        return _digest(
            mask_secrets(to_jsonable_python(llm_request, exclude_none=True, fallback=_describe_type))
        )
    except (TypeError, ValueError):
        log.warning(
            "Durable: could not fingerprint the model request; its recorded response replays "
            "without verification"
        )
        return None


def _describe_type(value: Any) -> Any:
    """Return what a type in a request asks of the model, such as an output schema, as its JSON schema."""
    return TypeAdapter(value).json_schema()
