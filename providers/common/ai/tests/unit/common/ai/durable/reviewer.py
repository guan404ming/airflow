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
"""A reviewer for tests of tasks that pause with ``request_input()``."""

from __future__ import annotations

import datetime
from typing import Any

import structlog

from airflow.sdk.execution_time.comms import AwaitInputTask, CreateHITLDetailPayload, SetXCom
from airflow.sdk.execution_time.task_runner import run
from airflow.sdk.serde import deserialize, serialize


def _sent(mock_supervisor_comms, msg_type: type) -> list[Any]:
    messages = (
        call.kwargs.get("msg", call.args[0] if call.args else None)
        for call in mock_supervisor_comms.send.call_args_list
    )
    return [msg for msg in messages if isinstance(msg, msg_type)]


class Reviewer:
    """
    Runs a task through the task runner and answers each Required Actions request it parks on.

    A resumed run is handed the parked kwargs plus the answer, as the Core API response
    handler hands them back, so ``PythonOperator.resume_with_input`` runs for real.
    """

    def __init__(self, create_runtime_ti, mock_supervisor_comms, decide: Any) -> None:
        self.create_runtime_ti = create_runtime_ti
        self.comms = mock_supervisor_comms
        self.decide = decide
        self.keys: list[str] = []
        self.timeouts: list[datetime.timedelta | None] = []

    @property
    def requests(self) -> list[CreateHITLDetailPayload]:
        return _sent(self.comms, CreateHITLDetailPayload)

    def run(self, op) -> tuple[Any, BaseException | None]:
        ti = self.create_runtime_ti(task=op)
        state, msg, error = _run_ti(ti)
        while isinstance(msg, AwaitInputTask):
            parked = deserialize(msg.next_kwargs)
            assert isinstance(parked, dict)
            self.keys.append(parked["key"])
            self.timeouts.append(msg.timeout)
            resumed = self.create_runtime_ti(task=op, ti_id=ti.id)
            resumed._ti_context_from_server.next_method = msg.next_method
            resumed._ti_context_from_server.next_kwargs = serialize(
                {**parked, "event": self.decide(self.requests[-1])}
            )
            state, msg, error = _run_ti(resumed)
        return state, error

    def returned(self) -> list[Any]:
        return [msg.value for msg in _sent(self.comms, SetXCom) if msg.key == "return_value"]


def _run_ti(ti) -> tuple[Any, Any, BaseException | None]:
    return run(ti, context=ti.get_template_context(), log=structlog.get_logger())
