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
Resume a `Strands Agents <https://strandsagents.com/>`__ agent where it stopped when Airflow retries its task.

.. note:: Experimental, as Strands' checkpointing is; see :mod:`strands.experimental.checkpoint`.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Protocol

from airflow.providers.common.compat.sdk import AirflowOptionalProviderFeatureException, get_current_context

try:
    from strands.session import SnapshotSessionManager
    from strands.types.session import encode_bytes_values
except ImportError as e:
    raise AirflowOptionalProviderFeatureException(e)

from airflow.providers.common.ai.batch.state import compute_identity_key_for_context
from airflow.providers.common.ai.exceptions import UnsupportedToolDeferralError
from airflow.providers.common.ai.mixins.approval import LLMApprovalMixin, _get_request_input
from airflow.providers.common.ai.utils.coroutines import run_coroutine_sync
from airflow.providers.common.ai.utils.masking import dumps_masked, mask_secrets
from airflow.providers.common.ai.utils.task_logger import get_task_logger
from airflow.providers.common.compat.sdk import Param
from airflow.providers.common.compat.version_compat import AIRFLOW_V_3_3_PLUS
from airflow.providers.standard.operators.python import PythonOperator

if AIRFLOW_V_3_3_PLUS:
    from airflow.providers.common.ai.durable.strands_storage import TaskStateStoreStorage

if TYPE_CHECKING:
    from collections.abc import Callable

    from strands import Agent
    from strands.agent import AgentResult
    from strands.session import SessionManager
    from strands.storage import Storage
    from strands.types.agent import AgentInput
    from strands.types.interrupt import InterruptResponseContent

    from airflow.providers.standard.utils.hitl import InputResponse

__all__ = ["AgentFactory", "invoke_durably"]

log = get_task_logger()

# The key in ``agent.state`` that holds where the agent paused and for which prompt.
_CHECKPOINT_STATE_KEY = "airflow_checkpoint"

# The one option of an interrupt's Required Actions request; the response is typed into its form.
_RESPOND = "Respond"


class AgentFactory(Protocol):
    """
    Builds the agent :func:`invoke_durably` runs, wiring in the two arguments it is called with.

    ``functools.partial(Agent, model=model, tools=[...])`` is one.
    """

    def __call__(self, *, session_manager: SessionManager, checkpointing: bool) -> Agent: ...


def invoke_durably(
    agent_factory: AgentFactory,
    prompt: AgentInput,
    *,
    session_id: str | None = None,
    storage: Storage | None = None,
) -> AgentResult:
    """
    Run a Strands agent so that a retry of the task resumes it from its last checkpoint.

    Call it inside a task. The agent is built with Strands' ``checkpointing=True`` and a
    ``SnapshotSessionManager``, so it pauses at every boundary of a cycle that calls tools:
    once the model has asked for tools, and once they have run. At each pause the
    conversation is saved, together with where the agent paused, before the agent carries
    on. When the task fails and Airflow retries it, the agent is rebuilt from the last
    pause, so the model calls and tool calls of the cycles before it do not run again.
    Once the agent stops for any other reason, such as its final answer or a cancellation,
    what was saved is deleted, so clearing the task later starts the agent over.
    :ref:`howto/frameworks:strands-durable` describes what a retry runs again.

    An agent that stops at an interrupt, which a tool or hook raises with ``interrupt()``, is
    saved there and each interrupt is asked with the standard provider's ``request_input()``:
    its name is the subject and its reason the body. The task waits in Required Actions; once
    a person responds it resumes, the agent is rebuilt at the interrupt and ``interrupt()``
    returns the response as text. That needs Airflow 3.4 or later and a ``@task`` or
    ``PythonOperator``; elsewhere the interrupt fails the task, keeping what was saved at the
    last pause.

    Pass a function that builds the agent, such as ``functools.partial(Agent, ...)``:

    .. code-block:: python

        from functools import partial

        from strands import Agent

        from airflow.providers.common.ai.durable.strands import invoke_durably
        from airflow.providers.common.ai.tools.strands import AirflowTools
        from airflow.sdk import task


        @task(retries=3)
        def research(question: str) -> str:
            agent = partial(Agent, model=model, plugins=[AirflowTools(warehouse)])
            return str(invoke_durably(agent, question))

    :param agent_factory: Builds the agent, given the ``session_manager`` and
        ``checkpointing`` arguments to pass to ``Agent``. It is called once per try, or
        twice when the saved state is from a different prompt.
    :param prompt: The prompt for the agent; ignored when resuming.
    :param session_id: Names the agent's saved state. Defaults to an id derived from the
        task instance (Dag id, run id, task id and map index, plus the loop trajectory and
        iteration inside a task loop), the same on every try. Pass a distinct one for each
        agent when a task runs more than one; it must stay the same across tries, and when
        ``storage`` is shared across Dag runs or loop iterations it must differ between
        them, for example by including ``context["loop"].region_id`` and
        ``context["loop"].index`` inside a task loop.
    :param storage: Where the agent's state is saved. Defaults to the task instance's task
        state store, on Airflow 3.3 and later; on older versions pass a Strands storage such
        as ``S3Storage``.
    :return: The result of the agent's last invocation. Its metrics cover every invocation
        of this try, one per resume in ``metrics.agent_invocations``, and none of the
        earlier tries.
    :raises ValueError: If the agent's model keeps the conversation server-side
        (``model.stateful``), since Strands drops a restored conversation for it.
    :raises UnsupportedToolDeferralError: When the agent stops at an interrupt and the task
        cannot pause for it: before Airflow 3.4, without a standard provider that has
        ``request_input()``, or outside a ``@task`` or ``PythonOperator``. The task fails
        without retrying.
    """
    context = get_current_context()
    if storage is None:
        if not AIRFLOW_V_3_3_PLUS:
            raise AirflowOptionalProviderFeatureException(
                "invoke_durably() saves to the task state store, which needs Airflow 3.3 or later. "
                "On older versions pass a Strands storage, such as strands.storage.S3Storage, as storage=."
            )
        storage = TaskStateStoreStorage(context["task_state_store"])
    if session_id is None:
        # A hash: short (task state store keys are at most 512 characters) and free of the
        # characters Strands refuses in a session id, whatever the Dag, run and task ids hold.
        session_id = compute_identity_key_for_context(context)
    prompt_fingerprint = _build_fingerprint(prompt)

    session_manager, agent = _build_agent(agent_factory, session_id, storage)
    saved = agent.state.get(_CHECKPOINT_STATE_KEY)
    request: AgentInput | dict[str, Any]
    if isinstance(saved, dict) and saved.get("prompt") == prompt_fingerprint:
        if "interrupts" in saved:
            log.info("Resuming the Strands agent at its interrupts", session_id=session_id)
            interrupts = saved["interrupts"]
            request = _answer_interrupts(_get_pause(context.get("task"), interrupts), session_id, interrupts)
        else:
            checkpoint = saved["checkpoint"]
            log.info(
                "Resuming the Strands agent from its last checkpoint",
                session_id=session_id,
                position=checkpoint["position"],
                cycle=checkpoint["cycle_index"],
            )
            request = _build_checkpoint_resume(checkpoint)
    else:
        if saved is not None:
            # The agent was restored from an earlier try with a different prompt, so its
            # conversation cannot be resumed. Start over from an empty one.
            log.warning("The saved Strands agent state is for a different prompt; starting over")
            run_coroutine_sync(session_manager.delete_session())
            session_manager, agent = _build_agent(agent_factory, session_id, storage)
        request = prompt

    # Strands types the prompt as AgentInput, which leaves out its checkpointResume block.
    result = agent(request)
    while result.checkpoint is not None or result.stop_reason == "interrupt":
        if result.checkpoint is not None:
            checkpoint = result.checkpoint.to_dict()
            _save_pause(session_manager, agent, {"checkpoint": checkpoint, "prompt": prompt_fingerprint})
            log.debug("Saved a Strands checkpoint", session_id=session_id, **checkpoint)
            result = agent(_build_checkpoint_resume(checkpoint))
        else:
            interrupts = [interrupt.to_dict() for interrupt in result.interrupts or ()]
            # Before the save, so that a task that cannot pause keeps what the last pause saved.
            request_input = _get_pause(context.get("task"), interrupts)
            _save_pause(session_manager, agent, {"interrupts": interrupts, "prompt": prompt_fingerprint})
            # Asking pauses the task, which then runs again from the top and resumes above.
            result = agent(_answer_interrupts(request_input, session_id, interrupts))

    try:
        run_coroutine_sync(session_manager.delete_session())
    except Exception:
        # The agent has finished; a failed delete must not fail the task. What is left is
        # removed with the Dag run, and a retry resumes from the last pause.
        log.warning("Could not delete the Strands agent's saved state", session_id=session_id, exc_info=True)
    return result


def _build_agent(
    agent_factory: AgentFactory, session_id: str, storage: Storage
) -> tuple[SnapshotSessionManager, Agent]:
    # "trigger" with no trigger: Strands saves on its own only to redact or trim the
    # conversation it holds, not when an invocation ends or fails, so the snapshot stays
    # at the last pause.
    session_manager = SnapshotSessionManager(session_id, storage=storage, save_latest_on="trigger")
    agent = agent_factory(session_manager=session_manager, checkpointing=True)
    if agent.model.stateful:
        raise ValueError(
            "invoke_durably() cannot resume an agent whose model keeps the conversation "
            "server-side (model.stateful): Strands drops a restored conversation for it."
        )
    return session_manager, agent


def _save_pause(session_manager: SnapshotSessionManager, agent: Agent, paused: dict[str, Any]) -> None:
    # In the snapshot itself, so the conversation and the pause it belongs to are saved
    # in one write and can never disagree.
    agent.state.set(_CHECKPOINT_STATE_KEY, paused)
    run_coroutine_sync(session_manager.save_snapshot(agent, is_latest=True))


def _get_pause(task: Any, interrupts: list[dict[str, Any]]) -> Callable[..., InputResponse]:
    """
    Return the ``request_input()`` that pauses the task for ``interrupts``.

    :raises UnsupportedToolDeferralError: When the task cannot pause for them.
    """
    request_input = _get_request_input()
    if request_input is None:
        reason = (
            "pausing a task for input needs Airflow 3.4+ and a standard provider that has request_input()"
        )
    elif not isinstance(task, PythonOperator):
        reason = f"request_input() can pause a @task or PythonOperator, and this is a {type(task).__name__}"
    else:
        return request_input
    # Names only: a reason comes from the tool or hook and may carry sensitive data, and this message
    # ends up in the task log.
    names = ", ".join(sorted({interrupt["name"] for interrupt in interrupts}))
    raise UnsupportedToolDeferralError(
        f"The agent stopped at an interrupt ({names}) to wait for a response, and invoke_durably() "
        f"cannot pause the task for it: {reason}. Remove the interrupt from the tool or hook, or "
        "call the agent yourself and answer result.interrupts."
    )


def _answer_interrupts(
    request_input: Callable[..., InputResponse], session_id: str, interrupts: list[dict[str, Any]]
) -> list[InterruptResponseContent]:
    """
    Return the response of a person to each interrupt the agent stopped at, as Strands resumes from them.

    An interrupt is asked through ``request_input()``, which pauses the task the first time and
    returns the answer once the task resumes.
    """
    responses: list[InterruptResponseContent] = []
    for interrupt in interrupts:
        answer = request_input(
            subject=interrupt["name"],
            body=_describe_reason(interrupt["reason"]),
            options=[_RESPOND],
            # An empty default, not None: some UI versions show a null one as "[object Object]".
            params={
                "response": Param(
                    "",
                    type=["string", "null"],
                    description="Returned to the agent as the interrupt's response.",
                )
            },
            # The id comes back the same on every resume, as the interrupt is rebuilt from the snapshot.
            key=f"{session_id}:{interrupt['id']}",
        )
        log.info(
            "Strands interrupt answered",
            interrupt=interrupt["name"],
            responder=LLMApprovalMixin._describe_responder(dict(answer)),
        )
        # A field left empty comes back as None or "", and some UI versions send the param's spec.
        response = answer["params_input"].get("response")
        responses.append(
            {
                "interruptResponse": {
                    "interruptId": interrupt["id"],
                    "response": response if isinstance(response, str) else "",
                }
            }
        )
    return responses


def _describe_reason(reason: Any) -> str | None:
    """Describe an interrupt's reason for the reviewer in Markdown, with secrets masked."""
    if reason is None:
        return None
    if isinstance(reason, str):
        return mask_secrets(reason)
    return f"```json\n{dumps_masked(reason, indent=2)}\n```"


def _build_fingerprint(prompt: AgentInput) -> str:
    # Bytes, such as an image in a content block, encoded the way Strands saves them.
    return hashlib.sha256(json.dumps(encode_bytes_values(prompt), sort_keys=True).encode()).hexdigest()


def _build_checkpoint_resume(checkpoint: dict[str, Any]) -> dict[str, Any]:
    return {"checkpointResume": {"checkpoint": checkpoint}}
