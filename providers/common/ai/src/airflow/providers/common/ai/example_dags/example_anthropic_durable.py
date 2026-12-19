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
Run the Anthropic SDK's tool runner so that a task retry replays its completed model and tool calls.

The loop is the one in ``example_anthropic_tool_runner``: a client whose API key comes
from an Airflow connection, and a ``SQLToolset``'s tools through
:class:`~airflow.providers.common.ai.tools.anthropic.AirflowTools`.
:func:`~airflow.providers.common.ai.durable.anthropic.run_durably` builds the runner and
drives it, so when the task fails and Airflow retries it, the calls the failed try
completed return what they returned then instead of running again.

Before running:

1. Install this provider's ``anthropic`` and ``sql`` extras:
   ``pip install "apache-airflow-providers-common-ai[anthropic,sql]"``.
2. Create a connection (``LLM_CONN_ID``, default ``anthropic_default``) whose password is
   an Anthropic API key. Set its host only to route through a gateway.
3. Create a database connection (``DB_CONN_ID``, default ``sql_default``) whose hook is a
   ``DbApiHook`` (e.g. SQLite, Postgres, MySQL).
4. On Airflow before 3.3, set ``[common.ai] durable_cache_path`` to where the journal
   is kept; from 3.3 on it is kept in the task state store.
"""

from __future__ import annotations

import os
from datetime import timedelta

from airflow.providers.common.compat.sdk import BaseHook, dag, task

LLM_CONN_ID = os.environ.get("LLM_CONN_ID", "anthropic_default")
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-opus-5-5")
DB_CONN_ID = os.environ.get("DB_CONN_ID", "sql_default")

DEFAULT_QUESTION = "Which tables exist, and how many rows does each contain?"


# [START example_anthropic_durable]
@dag(tags=["example"])
def example_anthropic_durable():
    """Answer a question about a database with an Anthropic SDK tool runner that survives task retries."""

    @task(retries=2, retry_delay=timedelta(minutes=1))
    def run_durable_tool_runner(question: str = DEFAULT_QUESTION) -> str:
        from anthropic import Anthropic

        from airflow.providers.common.ai.durable.anthropic import run_durably
        from airflow.providers.common.ai.tools.anthropic import AirflowTools
        from airflow.providers.common.ai.toolsets.sql import SQLToolset

        llm = BaseHook.get_connection(LLM_CONN_ID)
        client = Anthropic(api_key=llm.password, base_url=llm.host or None)
        message = run_durably(
            client,
            model=LLM_MODEL,
            max_tokens=16000,
            system="You are a SQL analyst. Explore the schema before you query, and only read.",
            tools=AirflowTools(SQLToolset(db_conn_id=DB_CONN_ID)).tools,
            messages=[{"role": "user", "content": question}],
            # The runner has no limit of its own on model requests.
            max_iterations=10,
        )
        # A refusal ends the run with no answer, so fail the task rather than return "".
        if message.stop_reason == "refusal":
            raise RuntimeError(f"The model refused to answer: {question!r}")
        return "".join(block.text for block in message.content if block.type == "text")

    run_durable_tool_runner()


# [END example_anthropic_durable]


example_anthropic_durable()
