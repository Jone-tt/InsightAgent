from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph

from packages.agent_core.nodes import (
    dispatcher,
    hitl_gates,
    patcher,
    planner,
    router,
    synthesizer,
    verifier_node,
    workers,
)
from packages.agent_core.runtime import NodeServices
from packages.agent_core.state import AblationConfig, AgentState, initial_agent_state
from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.mcp_servers.client_manager import MCPClientManager


def _route_after_router(state: AgentState) -> str:
    return state["route_type"]


def build_agent_graph(
    services: NodeServices,
    *,
    checkpointer: Any | None = None,
    name: str = "insight-agent",
):
    builder = StateGraph(AgentState)
    builder.add_node("router", router.make_router_node(services))
    builder.add_node("planner", planner.make_planner_node(services))
    builder.add_node("hitl_plan", hitl_gates.make_hitl_plan_node(services))
    builder.add_node(
        "dispatcher",
        dispatcher.make_dispatcher_node(services),
        destinations=("doc_worker", "sql_worker", "sandbox_worker", "synthesize"),
    )
    builder.add_node("doc_direct", workers.make_doc_direct_node(services))
    builder.add_node("sql_direct", workers.make_sql_direct_node(services))
    builder.add_node("doc_worker", workers.make_doc_worker(services))
    builder.add_node("sql_worker", workers.make_sql_worker(services))
    builder.add_node("sandbox_worker", workers.make_sandbox_worker(services))
    builder.add_node("synthesize", synthesizer.make_synthesize_node(services))
    builder.add_node("verifier", verifier_node.make_verifier_node(services))
    builder.add_node("patcher", patcher.make_patcher_node(services))
    builder.add_node("degrade", patcher.degrade_node)

    builder.add_edge(START, "router")
    builder.add_conditional_edges(
        "router",
        _route_after_router,
        {
            "rag_only": "doc_direct",
            "sql_only": "sql_direct",
            "hybrid_analysis": "planner",
            "refusal": END,
        },
    )
    builder.add_edge("planner", "hitl_plan")
    builder.add_edge("hitl_plan", "dispatcher")
    builder.add_edge("doc_direct", "synthesize")
    builder.add_edge("sql_direct", "synthesize")
    builder.add_edge("doc_worker", "dispatcher")
    builder.add_edge("sql_worker", "dispatcher")
    builder.add_edge("sandbox_worker", "dispatcher")
    builder.add_edge("synthesize", "verifier")
    builder.add_conditional_edges(
        "verifier",
        verifier_node.verifier_route,
        {"finish": END, "patch": "patcher", "degrade": "degrade"},
    )
    builder.add_edge("patcher", "verifier")
    builder.add_edge("degrade", END)
    return builder.compile(checkpointer=checkpointer, name=name)


_checkpoint_setup_lock = asyncio.Lock()
_checkpoint_initialized = False


@asynccontextmanager
async def postgres_checkpointer() -> AsyncIterator[AsyncPostgresSaver]:
    global _checkpoint_initialized
    settings = Settings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
        async with _checkpoint_setup_lock:
            if not _checkpoint_initialized:
                await saver.setup()
                _checkpoint_initialized = True
        yield saver


def langfuse_callbacks() -> list[Any]:
    settings = Settings()
    if not settings.langfuse_tracing_enabled:
        return []
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        return []
    if settings.langfuse_public_key.get_secret_value().startswith("replace-with-"):
        return []
    from langfuse.langchain import CallbackHandler

    return [CallbackHandler()]


def graph_config(thread_id: str) -> dict[str, Any]:
    return {
        "configurable": {"thread_id": thread_id},
        "callbacks": langfuse_callbacks(),
        "tags": ["insight-agent", "stage5"],
    }


async def run_agent(
    user_query: str,
    thread_id: str,
    *,
    ablation: AblationConfig | None = None,
    checkpointer: Any | None = None,
) -> dict[str, Any]:
    config = ablation or AblationConfig()
    llm = LLMClient()
    try:
        async with MCPClientManager() as mcp:
            services = NodeServices(llm=llm, mcp=mcp, ablation=config)
            graph = build_agent_graph(services, checkpointer=checkpointer)
            return await graph.ainvoke(
                initial_agent_state(thread_id, user_query, config),
                config=graph_config(thread_id),
            )
    finally:
        await llm.aclose()
