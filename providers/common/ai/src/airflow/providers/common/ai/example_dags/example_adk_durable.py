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
Run a Google ADK agent whose completed model and tool calls a task retry replays.

The agent is the one in ``example_adk_agent``: a model whose API key comes from an
Airflow connection, and a ``SQLToolset``'s tools through
:class:`~airflow.providers.common.ai.tools.adk.AirflowTools`.
:func:`~airflow.providers.common.ai.durable.adk.run_durably` runs it, so when the task
fails and Airflow retries it, the calls the failed try completed return what they
returned then instead of running again.

Before running:

1. Install ADK and this provider's ``anthropic`` and ``sql`` extras, without Airflow's
   constraints file:
   ``pip install "google-adk>=2.9.1" "apache-airflow-providers-common-ai[anthropic,sql]"``.
   ADK requires ``websockets`` below 16, and the constraints files of Airflow 3.1.8
   and later pin a newer one. The Anthropic model below needs ``anthropic`` and ``SQLToolset`` needs
   ``sqlglot``.
2. Create a connection (``LLM_CONN_ID``, default ``anthropic_default``) whose
   password is an Anthropic API key. Set its host only to route through a gateway.
3. Create a database connection (``DB_CONN_ID``, default ``sql_default``) whose
   hook is a ``DbApiHook`` (e.g. SQLite, Postgres, MySQL).
4. On Airflow before 3.3, set ``[common.ai] durable_cache_path`` to where the journal
   is kept; from 3.3 on it is kept in the task state store.
"""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta

from airflow.providers.common.compat.sdk import BaseHook, dag, task

LLM_CONN_ID = os.environ.get("LLM_CONN_ID", "anthropic_default")
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-sonnet-5")
DB_CONN_ID = os.environ.get("DB_CONN_ID", "sql_default")

DEFAULT_QUESTION = "Which tables exist, and how many rows does each contain?"


# [START example_adk_durable]
@dag(tags=["example"])
def example_adk_durable():
    """Answer a question about a database with a Google ADK agent that survives task retries."""

    @task(retries=2, retry_delay=timedelta(minutes=1))
    def run_durable_adk_agent(question: str = DEFAULT_QUESTION) -> str:
        # ADK is an optional dependency, so it is imported when the task runs, not at parse time.
        from anthropic import AsyncAnthropic
        from google.adk.agents import LlmAgent
        from google.adk.models.anthropic_llm import AnthropicLlm
        from google.adk.runners import InMemoryRunner
        from google.genai import types

        from airflow.providers.common.ai.durable.adk import run_durably
        from airflow.providers.common.ai.tools.adk import AirflowTools
        from airflow.providers.common.ai.tools.tracing import agent_framework_tracing
        from airflow.providers.common.ai.toolsets.sql import SQLToolset

        llm = BaseHook.get_connection(LLM_CONN_ID)
        agent = LlmAgent(
            name="analyst",
            model=AnthropicLlm(
                model=LLM_MODEL,
                client=AsyncAnthropic(api_key=llm.password, base_url=llm.host or None),
            ),
            instruction=(
                "You are a SQL analyst. Use list_tables and get_schema to explore "
                "the database, then run read-only queries to answer the question."
            ),
            tools=[AirflowTools(SQLToolset(db_conn_id=DB_CONN_ID))],
        )

        async def ask() -> str:
            # A new session on every try: the journal replays the calls, not the session.
            runner = InMemoryRunner(agent=agent, app_name="airflow")
            session = await runner.session_service.create_session(app_name="airflow", user_id="airflow")
            message = types.Content(role="user", parts=[types.Part(text=question)])
            events = await run_durably(runner, user_id="airflow", session_id=session.id, new_message=message)
            answer = ""
            for event in events:
                if event.is_final_response() and event.content and event.content.parts:
                    answer = "".join(part.text or "" for part in event.content.parts)
            return answer

        # Spans carry the task's identity and no prompt text; see the tracing section of the guide.
        with agent_framework_tracing():
            return asyncio.run(ask())

    run_durable_adk_agent()


# [END example_adk_durable]


example_adk_durable()
