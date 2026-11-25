from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langgraph.errors import GraphInterrupt

from packages.agent_core.nodes.hitl_gates import high_cost_sql_gate, manual_recovery_gate
from packages.agent_core.runtime import NodeServices, parse_json_object
from packages.agent_core.state import WorkerInput
from packages.mcp_servers.sql_safety import normalize_error_fingerprint


async def _hook_start(services: NodeServices, task: dict[str, Any]) -> None:
    if services.hooks.on_task_start is not None:
        await services.hooks.on_task_start(dict(task))


async def _hook_end(services: NodeServices, task: dict[str, Any], ok: bool) -> None:
    if services.hooks.on_task_end is not None:
        await services.hooks.on_task_end(dict(task), ok)


def _completed(task_id: str, result: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "completed_task_ids": [task_id],
        "task_status": {task_id: "completed"},
        "task_results": {task_id: result},
        **extra,
    }


def _skipped(task_id: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {
        "completed_task_ids": [task_id],
        "task_status": {task_id: "skipped"},
        "task_results": {task_id: {"ok": False, "skipped": True, "reason": reason}},
        **extra,
    }


def _failed(task_id: str, error: str, **extra: Any) -> dict[str, Any]:
    return {
        "completed_task_ids": [task_id],
        "task_status": {task_id: "failed"},
        "task_results": {task_id: {"ok": False, "error": error}},
        **extra,
    }


async def _crag_scores(services: NodeServices, query: str, results: list[dict[str, Any]]) -> float:
    if not services.ablation.enable_crag or not results:
        return 1.0
    documents = [
        f"{index}: {item.get('content_raw', '')[:1800]}" for index, item in enumerate(results)
    ]
    prompt = f"""Score document relevance to the query from 0 to 1.
Return JSON only: {{"scores":[0.0,1.0]}} with one score per document.
Query: {query}
Documents:
{chr(10).join(documents)}
"""
    try:
        payload = parse_json_object(await services.llm.chat_small(prompt, max_tokens=200))
        scores = [float(score) for score in payload.get("scores", [])]
        if len(scores) != len(results):
            return 0.0
        return sum(scores) / len(scores)
    except Exception:
        return 0.0


async def _rewrite_query(services: NodeServices, query: str) -> str:
    prompt = f"""Rewrite this query to improve document retrieval.
Return JSON only: {{"query":"..."}}.
Original query: {query}
"""
    try:
        return str(
            parse_json_object(await services.llm.chat_small(prompt, max_tokens=160))["query"]
        )
    except Exception:
        return query + " 定义 口径 原文"


async def _extract_metric_definitions(
    services: NodeServices,
    task_id: str,
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not results:
        return []
    context = "\n\n".join(
        f"DOC {item.get('doc_id')} P{item.get('page_no')}: {item.get('content_raw', '')[:2500]}"
        for item in results[:4]
    )
    prompt = f"""Extract explicit business metric definitions from the evidence.
Return JSON only with definitions containing metric, definition, entity, period,
unit (raw|ratio|pct_point|currency), source_doc_id, and source_page.
Do not invent definitions.

Evidence:
{context}
"""
    try:
        payload = parse_json_object(await services.llm.chat_small(prompt, max_tokens=900))
        definitions = []
        for index, item in enumerate(payload.get("definitions", [])):
            if not isinstance(item, dict) or not item.get("metric") or not item.get("definition"):
                continue
            definitions.append(
                {
                    "id": f"{task_id}_D{index + 1}",
                    **item,
                }
            )
        return definitions
    except Exception:
        return []


async def perform_doc_task(services: NodeServices, params: WorkerInput) -> dict[str, Any]:
    task = params["task"]
    task_id = task["id"]
    query = task["description"]
    retries = int((params.get("retry_counts") or {}).get(task_id, 0))
    await _hook_start(services, task)
    try:
        for attempt in range(retries, 3):
            results = await services.mcp.call_tool(
                "search_docs",
                {"query": query, "top_k": 5},
            )
            hits = list(results.get("results") or [])
            score = await _crag_scores(services, query, hits)
            if score >= services.ablation.crag_threshold or attempt >= 2:
                break
            retries += 1
            query = await _rewrite_query(services, query)
        evidences = [
            {
                "task_id": task_id,
                "doc_id": hit["doc_id"],
                "doc_title": hit.get("doc_title", ""),
                "page_no": int(hit["page_no"]),
                "content_raw": hit.get("content_raw", ""),
                "has_table": bool(hit.get("has_table")),
                "score": float(hit.get("score", 0.0)),
            }
            for hit in hits
        ]
        definitions = await _extract_metric_definitions(services, task_id, hits)
        result = {"ok": True, "query": query, "documents": len(evidences), "crag_score": score}
        return _completed(
            task_id,
            result,
            doc_evidences=evidences,
            metric_definitions=definitions,
            retry_counts={task_id: retries},
        )
    except Exception as exc:
        return _failed(task_id, str(exc))
    finally:
        await _hook_end(services, task, True)


async def _generate_sql(
    services: NodeServices,
    params: WorkerInput,
    schema_tables: list[dict[str, Any]],
    instruction: str = "",
) -> str:
    schema = [
        {
            "table": f"{table.get('schema_name')}.{table.get('table_name')}",
            "ddl": table.get("ddl_text"),
            "summary": table.get("summary_text"),
            "fk_relations": table.get("fk_relations"),
            "enum_samples": table.get("enum_samples"),
        }
        for table in schema_tables[:12]
    ]
    prompt = f"""Generate one PostgreSQL read-only SELECT statement for the task.
Return JSON only: {{"sql":"SELECT ..."}}.
Use only tables and columns present in the schema. Do not use INSERT/UPDATE/DELETE/DDL.
Task: {params["task"]["description"]}
User question: {params.get("user_query", "")}
Schema:
{json.dumps(schema, ensure_ascii=False)}
Correction instruction: {instruction}
"""
    payload = parse_json_object(await services.llm.chat_large(prompt, max_tokens=1200))
    sql = str(payload.get("sql", "")).strip()
    if not sql:
        raise ValueError("model returned empty SQL")
    return sql


async def perform_sql_task(services: NodeServices, params: WorkerInput) -> dict[str, Any]:
    task = params["task"]
    task_id = task["id"]
    retries = int((params.get("retry_counts") or {}).get(task_id, 0))
    history = list((params.get("error_fingerprints") or {}).get(task_id, []))
    schema_tables: list[dict[str, Any]] = []
    sql = ""
    last_error = ""
    await _hook_start(services, task)
    try:
        schema_result = await services.mcp.call_tool(
            "retrieve_schema",
            {
                "query": f"{params.get('user_query', '')} {task['description']}",
                "metric_hints": [
                    item.get("metric", "") for item in params.get("metric_definitions", [])
                ],
                "top_k_tables": 6 if services.ablation.enable_two_stage_schema else 2,
            },
        )
        schema_tables = list(schema_result.get("tables") or [])
        sql = await _generate_sql(services, params, schema_tables)
        for attempt in range(retries, 4):
            try:
                validation = await services.mcp.call_tool("validate_and_explain_sql", {"sql": sql})
                if not validation.get("safe"):
                    raise ValueError(validation.get("error") or "SQL safety validation failed")
                if validation.get("high_cost_warning"):
                    decision = await high_cost_sql_gate(
                        {
                            "task_id": task_id,
                            "sql": sql,
                            "estimated_cost": validation.get("estimated_cost"),
                            "estimated_rows": validation.get("estimated_rows"),
                        }
                    )
                    if decision.get("action") == "cancel":
                        return _skipped(
                            task_id, "user cancelled high-cost SQL", linked_schema=schema_tables
                        )
                    if decision.get("action") == "rewrite":
                        sql = str(decision.get("sql") or sql)
                        continue
                executed = await services.mcp.call_tool(
                    "execute_readonly_sql",
                    {"sql": sql, "thread_id": params["thread_id"], "step_id": task_id},
                )
                if (
                    executed.get("ok")
                    and int((executed.get("artifact") or {}).get("row_count", 0)) > 0
                ):
                    artifact = executed["artifact"]
                    return _completed(
                        task_id,
                        {"ok": True, "artifact": artifact, "sql": sql, "attempts": attempt + 1},
                        linked_schema=schema_tables,
                        artifact_refs=[{"task_id": task_id, **artifact}],
                        calc_results_json=[
                            {"id": task_id, "task_id": task_id, "type": "artifact", **artifact}
                        ],
                        retry_counts={task_id: retries},
                        error_fingerprints={task_id: history},
                    )
                raise ValueError("query returned no rows")
            except GraphInterrupt:
                raise
            except Exception as exc:
                last_error = str(exc)
                fingerprint = normalize_error_fingerprint(last_error)
                repeated = fingerprint in history
                history.append(fingerprint)
                if repeated or attempt >= 3:
                    decision = await manual_recovery_gate(
                        {
                            "task_id": task_id,
                            "tool_type": "sql",
                            "error": last_error,
                            "error_fingerprint": fingerprint,
                            "sql": sql,
                        }
                    )
                    if decision.get("action") == "skip":
                        return _skipped(
                            task_id,
                            "manual skip after SQL failure",
                            linked_schema=schema_tables,
                            error_fingerprints={task_id: history},
                            retry_counts={task_id: retries},
                        )
                    if decision.get("action") == "modify_sql" and decision.get("sql"):
                        sql = str(decision["sql"])
                        if attempt < 3:
                            history.clear()
                            continue
                    return _failed(
                        task_id,
                        last_error,
                        linked_schema=schema_tables,
                        error_fingerprints={task_id: history},
                        retry_counts={task_id: retries},
                    )
                retries += 1
                sql = await _generate_sql(
                    services,
                    params,
                    schema_tables,
                    f"Previous SQL failed with {fingerprint}: {last_error}. Correct it.",
                )
        return _failed(
            task_id,
            last_error or "SQL reflection exhausted",
            linked_schema=schema_tables,
            error_fingerprints={task_id: history},
            retry_counts={task_id: retries},
        )
    except GraphInterrupt:
        raise
    except Exception as exc:
        return _failed(
            task_id,
            str(exc),
            linked_schema=schema_tables,
            error_fingerprints={task_id: history},
            retry_counts={task_id: retries},
        )
    finally:
        await _hook_end(services, task, True)


async def _generate_code(services: NodeServices, params: WorkerInput, correction: str = "") -> str:
    artifacts = [
        {
            "path": item.get("path"),
            "row_count": item.get("row_count"),
            "column_types": item.get("column_types"),
            "numeric_stats": item.get("numeric_stats"),
        }
        for item in params.get("artifact_refs", [])
    ]
    prompt = f"""Write Python code for a hardened pandas/matplotlib sandbox.
Return JSON only: {{"code":"..."}}.
The runtime already provides load_df(name), record_metric(...), save_chart(fig,name), pd, and plt.
Use only input artifact basenames. Do not use network or write outside /work/output.
Task: {params["task"]["description"]}
Artifacts:
{json.dumps(artifacts, ensure_ascii=False)}
Correction: {correction}
"""
    payload = parse_json_object(await services.llm.chat_large(prompt, max_tokens=1600))
    code = str(payload.get("code", "")).strip()
    if not code:
        raise ValueError("model returned empty Python code")
    return code


async def perform_sandbox_task(services: NodeServices, params: WorkerInput) -> dict[str, Any]:
    task = params["task"]
    task_id = task["id"]
    retries = int((params.get("retry_counts") or {}).get(task_id, 0))
    history = list((params.get("error_fingerprints") or {}).get(task_id, []))
    artifacts = list(params.get("artifact_refs") or [])
    await _hook_start(services, task)
    try:
        code = await _generate_code(services, params)
        errors: list[dict[str, Any]] = []
        for attempt in range(retries, 4):
            result = await services.mcp.call_tool(
                "run_python_analysis",
                {
                    "code": code,
                    "input_artifacts": [item["path"] for item in artifacts],
                    "thread_id": params["thread_id"],
                    "step_id": task_id,
                },
            )
            if result.get("ok"):
                metrics: list[dict[str, Any]] = []
                metrics_path = result.get("metrics_path")
                if metrics_path and Path(metrics_path).is_file():
                    metrics = json.loads(Path(metrics_path).read_text(encoding="utf-8"))
                return _completed(
                    task_id,
                    {"ok": True, "sandbox": result, "attempts": attempt + 1},
                    calc_results_json=metrics,
                    chart_paths=[
                        {"task_id": task_id, "path": path} for path in result.get("charts", [])
                    ],
                    retry_counts={task_id: retries},
                    error_fingerprints={task_id: history},
                    sandbox_errors=errors,
                )
            fingerprint = str(
                result.get("error_fingerprint")
                or normalize_error_fingerprint(result.get("stderr_tail", ""))
            )
            errors.append(
                {
                    "task_id": task_id,
                    "attempt": attempt + 1,
                    "error_fingerprint": fingerprint,
                    "stderr_tail": result.get("stderr_tail", "")[-1000:],
                }
            )
            repeated = bool(history and history[-1] == fingerprint)
            history.append(fingerprint)
            if repeated or attempt >= 3 or not services.ablation.enable_sandbox_reflection:
                decision = await manual_recovery_gate(
                    {
                        "task_id": task_id,
                        "tool_type": "sandbox",
                        "error": result.get("stderr_tail", "")[-1500:],
                        "error_fingerprint": fingerprint,
                        "attempt": attempt + 1,
                    }
                )
                if decision.get("action") == "skip":
                    return _skipped(
                        task_id,
                        "manual skip after sandbox failure",
                        sandbox_errors=errors,
                        error_fingerprints={task_id: history},
                        retry_counts={task_id: retries},
                    )
                if decision.get("action") == "modify_code" and decision.get("code"):
                    code = str(decision["code"])
                    continue
                return _failed(
                    task_id,
                    "sandbox reflection exhausted",
                    sandbox_errors=errors,
                    error_fingerprints={task_id: history},
                    retry_counts={task_id: retries},
                )
            retries += 1
            code = await _generate_code(
                services,
                params,
                f"Fix {fingerprint}. stderr: {result.get('stderr_tail', '')[-1200:]}",
            )
        return _failed(task_id, "sandbox retry loop ended", sandbox_errors=errors)
    except GraphInterrupt:
        raise
    except Exception as exc:
        return _failed(task_id, str(exc))
    finally:
        await _hook_end(services, task, True)


def make_doc_worker(services: NodeServices):
    async def doc_worker(params: WorkerInput) -> dict[str, Any]:
        return await perform_doc_task(services, params)

    return doc_worker


def make_sql_worker(services: NodeServices):
    async def sql_worker(params: WorkerInput) -> dict[str, Any]:
        return await perform_sql_task(services, params)

    return sql_worker


def make_sandbox_worker(services: NodeServices):
    async def sandbox_worker(params: WorkerInput) -> dict[str, Any]:
        return await perform_sandbox_task(services, params)

    return sandbox_worker


def make_doc_direct_node(services: NodeServices):
    async def doc_direct_node(state: dict[str, Any]) -> dict[str, Any]:
        from packages.agent_core.runtime import worker_input_from_state

        task = {
            "id": "direct_doc",
            "description": state["user_query"],
            "tool_type": "doc",
            "deps": [],
        }
        return await perform_doc_task(services, worker_input_from_state(state, task))

    return doc_direct_node


def make_sql_direct_node(services: NodeServices):
    async def sql_direct_node(state: dict[str, Any]) -> dict[str, Any]:
        from packages.agent_core.runtime import worker_input_from_state

        task = {
            "id": "direct_sql",
            "description": state["user_query"],
            "tool_type": "sql",
            "deps": [],
        }
        return await perform_sql_task(services, worker_input_from_state(state, task))

    return sql_direct_node
