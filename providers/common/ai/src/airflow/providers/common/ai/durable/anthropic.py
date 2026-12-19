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
Replay an Anthropic SDK tool runner's completed model and tool calls when Airflow retries its task.

.. note:: Experimental; see :ref:`howto/stability`.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from pydantic_core import to_jsonable_python

from airflow.providers.common.compat.sdk import AirflowOptionalProviderFeatureException

try:
    from anthropic import Middleware
    from anthropic.lib.tools import BetaAsyncFunctionTool, BetaFunctionTool, ToolError
    from anthropic.types.beta import BetaMessage
except ImportError as e:
    raise AirflowOptionalProviderFeatureException(e)

from airflow.providers.common.ai.durable.fingerprint import _digest, fingerprint_tool_call
from airflow.providers.common.ai.durable.journal import current_journal
from airflow.providers.common.ai.exceptions import ToolRunnerMaxIterationsError
from airflow.providers.common.ai.tools.anthropic import AirflowTools, AsyncAirflowTools, _failures
from airflow.providers.common.ai.utils.masking import mask_secrets
from airflow.providers.common.ai.utils.task_logger import get_task_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable

    from anthropic import (
        Anthropic,
        APIRequest,
        APIResponse,
        AsyncAnthropic,
        AsyncAPIResponse,
        AsyncCallNext,
        CallNext,
    )
    from anthropic.types.beta.parsed_beta_message import ParsedBetaMessage

    from airflow.providers.common.ai.durable.journal import DurableRun, JournalStep

__all__ = ["run_durably", "run_durably_async"]

log = get_task_logger()

# A replayed model call costs nothing.
_NO_USAGE = {"input_tokens": 0, "output_tokens": 0}


def run_durably(client: Anthropic, *, tools: Iterable[Any], **kwargs: Any) -> ParsedBetaMessage[Any]:
    """
    Run ``client.beta.messages.tool_runner`` to its final message, so that a retry of the task replays what already completed.

    Each model call and each function tool call the runner makes is recorded in the task's
    durable journal as it completes. When the task fails and Airflow retries it, the runner
    starts again from the first request, and every call that asks what the previous attempt
    asked, in the same order, returns the recorded result instead of calling the model or the
    tool again. From the first call that differs, such as a model answer that changed, that
    call and every call after it run live. Once the run succeeds what was recorded is
    deleted, so clearing the task later starts the loop over.

    .. code-block:: python

        from anthropic import Anthropic

        from airflow.providers.common.ai.durable.anthropic import run_durably
        from airflow.providers.common.ai.tools.anthropic import AirflowTools
        from airflow.providers.common.ai.toolsets.sql import SQLToolset
        from airflow.sdk import task


        @task(retries=3)
        def research(question: str) -> str:
            message = run_durably(
                Anthropic(),
                model="claude-opus-5-5",
                max_tokens=16000,
                tools=AirflowTools(SQLToolset(db_conn_id="warehouse")).tools,
                messages=[{"role": "user", "content": question}],
            )
            return message.content[0].text

    The runner is driven as :meth:`AirflowTools.run
    <airflow.providers.common.ai.tools.anthropic.AirflowTools.run>` drives it, so a tool
    failure the model cannot fix fails the task. Recorded are the model calls, and the calls
    of every ``@beta_tool`` function and
    :class:`~airflow.providers.common.ai.tools.anthropic.AirflowTools` tool. A failure a tool
    reports to the model, with ``ToolError`` or as a result the model can correct, is recorded
    and replays like any other result. These run live on every attempt: a tool call that
    raises anything else, one whose result is neither text nor a list of JSON content blocks,
    and the tools the runner runs itself, such as a toolset or the memory tool. A replayed
    model call reports no usage, since it costs nothing.

    Outside a task there is no journal, and this is ``AirflowTools.run`` on the runner.

    :param client: The client to build the runner on. Its own middleware still runs for a
        call that is not replayed.
    :param tools: The runner's tools, such as ``AirflowTools(...).tools``.
    :param kwargs: Passed to ``client.beta.messages.tool_runner``, such as ``model``,
        ``max_tokens``, ``messages`` and ``max_iterations``.
    :return: The runner's final message.
    :raises ValueError: With ``stream=True``: a streamed response is not recorded.
    """
    if (journal := current_journal()) is None:
        return AirflowTools().run(client.beta.messages.tool_runner(tools=tools, **kwargs))
    durable_run = journal.start_run()
    try:
        message = AirflowTools().run(_build_runner(client, durable_run, tools, kwargs))
    except BaseException as error:
        _fail(durable_run, error)
        raise
    if journal.clean_up_after_run:
        durable_run.cleanup()
    return message


async def run_durably_async(
    client: AsyncAnthropic, *, tools: Iterable[Any], **kwargs: Any
) -> ParsedBetaMessage[Any]:
    """
    Run the tool runner of an ``AsyncAnthropic`` client as :func:`run_durably` runs a synchronous one.

    :param client: The client to build the runner on.
    :param tools: The runner's tools, such as ``AsyncAirflowTools(...).tools``.
    :param kwargs: Passed to ``client.beta.messages.tool_runner``.
    :return: The runner's final message.
    :raises ValueError: With ``stream=True``: a streamed response is not recorded.
    """
    if (journal := current_journal()) is None:
        return await AsyncAirflowTools().run(client.beta.messages.tool_runner(tools=tools, **kwargs))
    durable_run = journal.start_run()
    try:
        message = await AsyncAirflowTools().run(_build_runner(client, durable_run, tools, kwargs))
    except BaseException as error:
        _fail(durable_run, error)
        raise
    if journal.clean_up_after_run:
        durable_run.cleanup()
    return message


def _build_runner(client: Any, durable_run: DurableRun, tools: Iterable[Any], kwargs: dict[str, Any]) -> Any:
    """Return a tool runner whose model calls and function tool calls go through the journal."""
    if kwargs.get("stream"):
        raise ValueError(
            "run_durably() cannot replay a streamed response, which reaches the caller event by "
            "event. Remove stream=True."
        )
    # First, so that one model call is one step whatever the client's own middleware makes of it.
    durable_client = client.with_options(middleware=[_DurabilityMiddleware(durable_run), *client.middleware])
    return durable_client.beta.messages.tool_runner(
        tools=[_get_durable_tool(tool, durable_run) for tool in tools], **kwargs
    )


def _fail(durable_run: DurableRun, error: BaseException) -> None:
    # The model's answers used the runner's iterations up, and were recorded, so a retry asks
    # the model again from its last request rather than replay them into the same error.
    durable_run.fail(error, model_at_fault=isinstance(error, ToolRunnerMaxIterationsError))


class _DurabilityMiddleware(Middleware):
    """Replay the model calls the previous attempt recorded, and record the ones that run."""

    def __init__(self, durable_run: DurableRun) -> None:
        self.durable_run = durable_run
        # The step of the last call, which the SDK's own retry makes again.
        self.step: JournalStep | None = None

    def handle(self, request: APIRequest, call_next: CallNext) -> APIResponse[Any]:
        step = self._claim(request)
        if (replayed := self._replay(step, request)) is not None:
            return replayed
        try:
            with step.executing():
                response = call_next(request)
        except Exception as error:
            step.fail(error)
            raise
        if response.http_response.is_success:
            step.record(_to_record(response.json()))
        return response

    async def handle_async(self, request: APIRequest, call_next: AsyncCallNext) -> AsyncAPIResponse[Any]:
        step = self._claim(request)
        if (replayed := self._replay(step, request)) is not None:
            return replayed
        try:
            with step.executing():
                response = await call_next(request)
        except Exception as error:
            step.fail(error)
            raise
        if response.http_response.is_success:
            step.record(_to_record(await response.json()))
        return response

    def _claim(self, request: APIRequest) -> JournalStep:
        # The SDK calls its middleware once per HTTP attempt, and its retry of a request that
        # failed is the same call, so it keeps the same position.
        if self.step is None or not request.retries_taken:
            self.step = self.durable_run.claim(
                "model", kind="model", fingerprint=_fingerprint_request(request)
            )
        return self.step

    def _replay(self, step: JournalStep, request: APIRequest) -> Any:
        """Return the message the previous attempt recorded for this call, or ``None`` to make the call."""
        if not step.replayed:
            return None
        try:
            message = BetaMessage.model_validate(step.payload)
        except ValidationError as error:
            self.durable_run.reject(step, reason=f"the recorded model response cannot be read: {error}")
            return None
        # The SDK hands a value that is not a response back to the caller as it is, so it is
        # parsed here the way the caller asked, such as into an ``output_format``.
        parse = request.options.post_parser
        return parse(message) if callable(parse) else message


def _to_record(body: Any) -> Any:
    # Masked, as the journal's other steps are; a replay hands the model its own masked answer.
    return mask_secrets({**body, "usage": _NO_USAGE})


def _fingerprint_request(request: APIRequest) -> str | None:
    """
    Fingerprint what a model call asks: the endpoint, and the model, conversation, settings and tools in its body.

    ``None`` when the body cannot be serialized; the call then replays on position alone,
    and only right after a call that replayed.
    """
    try:
        # Masked as the recorded steps are, so a replayed conversation matches a live one.
        return _digest(mask_secrets(to_jsonable_python([request.url, request.json])))
    except (TypeError, ValueError):
        log.warning(
            "Durable: could not fingerprint the model request; its recorded response replays "
            "without verification"
        )
        return None


def _get_durable_tool(tool: Any, durable_run: DurableRun) -> Any:
    """Return a copy of a function tool whose calls go through the journal, and any other tool as it is."""
    if isinstance(tool, BetaFunctionTool):
        call: Callable[[object], Any] = _get_durable_call(tool, durable_run)
    elif isinstance(tool, BetaAsyncFunctionTool):
        call = _get_durable_async_call(tool, durable_run)
    else:
        return tool
    durable_tool = copy.copy(tool)
    durable_tool.call = call  # type: ignore[method-assign]
    return durable_tool


def _get_durable_call(tool: BetaFunctionTool[Any], durable_run: DurableRun) -> Callable[[object], Any]:
    def call(tool_input: object) -> Any:
        step = _claim_tool_call(durable_run, tool.name, tool_input)
        if step.replayed:
            return _replay_tool_call(step.payload)
        try:
            with step.executing():
                content = tool.call(tool_input)
        except Exception as error:
            _record_tool_error(step, error)
            raise
        _record_tool_result(step, content)
        return content

    return call


def _get_durable_async_call(
    tool: BetaAsyncFunctionTool[Any], durable_run: DurableRun
) -> Callable[[object], Coroutine[Any, Any, Any]]:
    async def call(tool_input: object) -> Any:
        step = _claim_tool_call(durable_run, tool.name, tool_input)
        if step.replayed:
            return _replay_tool_call(step.payload)
        try:
            with step.executing():
                content = await tool.call(tool_input)
        except Exception as error:
            _record_tool_error(step, error)
            raise
        _record_tool_result(step, content)
        return content

    return call


def _claim_tool_call(durable_run: DurableRun, name: str, tool_input: object) -> JournalStep:
    # The runner runs a turn's calls one at a time, in the order the model made them, and gives a
    # tool no call id, so a call is told from another by its position, name and arguments.
    # Masked: as recorded model answers are masked, so a replayed call's arguments can be too.
    fingerprint = fingerprint_tool_call(name, mask_secrets({"input": tool_input}), None)
    return durable_run.claim(f"tool:{name}", kind="tool", fingerprint=fingerprint)


def _replay_tool_call(payload: dict[str, Any]) -> Any:
    if payload["is_error"]:
        raise ToolError(payload["content"])
    return payload["content"]


def _record_tool_result(step: JournalStep, content: Any, *, is_error: bool = False) -> None:
    # Any other iterable of content blocks can be read only once, and the runner has to read it.
    if not isinstance(content, str | list):
        return
    live = {"content": content, "is_error": is_error}
    try:
        payload = to_jsonable_python(live)
    except ValueError:
        return
    # Only JSON data replays as the value the tool left.
    if payload == live:
        # Secrets must not reach the journal any more than the model.
        step.record(mask_secrets(payload))


def _record_tool_error(step: JournalStep, error: Exception) -> None:
    """Record a failure the tool reported to the model, and note any other, which a retry runs again."""
    # What ``AirflowTools.run`` raises once the turn is done, when a tool failed the run.
    failures = _failures.get()
    if isinstance(error, ToolError) and not failures:
        _record_tool_result(step, error.content, is_error=True)
    else:
        step.fail(failures[-1] if failures else error)
