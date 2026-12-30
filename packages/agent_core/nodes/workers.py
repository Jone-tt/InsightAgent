from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from langgraph.errors import GraphInterrupt

from packages.agent_core.business_metrics import check_order_grain, standard_metric_sql
from packages.agent_core.nodes.hitl_gates import high_cost_sql_gate, manual_recovery_gate
from packages.agent_core.nodes.planner import infer_corpus_scope, infer_fiscal_period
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
    result = {"ok": False, "skipped": True, "reason": reason}
    result.update(extra.pop("task_result", {}))
    return {
        "task_status": {task_id: "skipped"},
        "task_results": {task_id: result},
        **extra,
    }


def _failed(task_id: str, error: str, **extra: Any) -> dict[str, Any]:
    result = {"ok": False, "error": error}
    result.update(extra.pop("task_result", {}))
    return {
        "task_status": {task_id: "failed"},
        "task_results": {task_id: result},
        **extra,
    }


async def _crag_scores(
    services: NodeServices, query: str, results: list[dict[str, Any]]
) -> list[float]:
    if not services.ablation.enable_crag or not results:
        return [1.0] * len(results)
    documents = []
    for index, item in enumerate(results):
        text = re.sub(r"[ \t]+", " ", item.get("content_raw", ""))
        documents.append(f"{index}: {text[:1500]}")
    prompt = f"""Rate each document's relevance to the query from 0 to 1.
Return JSON only: {{"scores":[...]}} with exactly {len(results)} numbers in document order.
Query: {query}
Documents:
{chr(10).join(documents)}
"""
    try:
        payload = parse_json_object(
            await services.llm.chat_small(prompt, max_tokens=200, json_mode=True)
        )
        scores = [float(score) for score in payload.get("scores", [])]
        if len(scores) < len(results):
            scores.extend([0.0] * (len(results) - len(scores)))
        return scores[: len(results)]
    except Exception:
        return [0.0] * len(results)


async def _rewrite_query(services: NodeServices, query: str) -> str:
    prompt = f"""Rewrite this query to improve document retrieval.
Return JSON only: {{"query":"..."}}.
Original query: {query}
"""
    try:
        return str(
            parse_json_object(
                await services.llm.chat_small(prompt, max_tokens=160, json_mode=True)
            )["query"]
        )
    except Exception:
        return query + " 定义 口径 原文"


def _infer_definition_date_field(text: str, user_query: str = "") -> str | None:
    normalized = text.lower()
    if "shipdate" in normalized or "发货日期" in normalized or "发货日" in normalized:
        return "shipdate"
    if "orderdate" in normalized or "订单日期" in normalized or "订单日" in normalized:
        return "orderdate"
    if infer_fiscal_period(user_query):
        return "orderdate"
    return None


async def _extract_metric_definitions(
    services: NodeServices,
    task_id: str,
    results: list[dict[str, Any]],
    user_query: str = "",
) -> list[dict[str, Any]]:
    if not results:
        return []
    context = "\n\n".join(
        f"DOC {item.get('doc_id')} P{item.get('page_no')}: {item.get('content_raw', '')[:2500]}"
        for item in results[:4]
    )
    prompt = f"""Extract explicit business metric definitions from the evidence.
Return JSON only with definitions containing metric, definition, entity, period,
unit (raw|ratio|pct_point|currency), source_doc_id, source_page, and date_field.
date_field must be the exact database column used for time filtering, such as orderdate or
shipdate. Use null when the evidence does not state a date field. For AdventureWorks quarterly
metrics, use orderdate unless the evidence explicitly states shipdate.
Only extract definitions of the requested metrics. Keep each definition to one formula.
Do not invent definitions.
Question: {user_query}

Evidence:
{context}
"""
    try:
        payload = parse_json_object(
            await services.llm.chat_small(prompt, max_tokens=900, json_mode=True)
        )
        definitions = []
        for index, item in enumerate(payload.get("definitions", [])):
            if not isinstance(item, dict) or not item.get("metric") or not item.get("definition"):
                continue
            definition_text = f"{item.get('metric', '')} {item.get('definition', '')} {context}"
            date_field = item.get("date_field") or _infer_definition_date_field(
                definition_text, user_query
            )
            definitions.append(
                {
                    "id": f"{task_id}_D{index + 1}",
                    **item,
                    "date_field": date_field,
                }
            )
        return definitions
    except Exception:
        return []


async def perform_doc_task(services: NodeServices, params: WorkerInput) -> dict[str, Any]:
    task = params["task"]
    task_id = task["id"]
    query = task["description"]
    scope = task.get("corpus_scope") or infer_corpus_scope(
        f"{params.get('user_query', '')} {query}"
    )
    doc_type = task.get("doc_type")
    fiscal_period = task.get("fiscal_period")
    threshold = max(0.5, services.ablation.crag_threshold)
    scoring_query = f"{params.get('user_query', '')} {query}".strip()
    retries = int((params.get("retry_counts") or {}).get(task_id, 0))
    await _hook_start(services, task)
    try:
        qualified: list[dict[str, Any]] = []
        qualified_scores: list[float] = []
        for attempt in range(retries, 3):
            search_args: dict[str, Any] = {
                "query": query,
                "top_k": 5,
                "corpus_scope": scope,
            }
            if doc_type:
                search_args["doc_type"] = doc_type
            if fiscal_period:
                search_args["fiscal_period"] = fiscal_period
            results = await services.mcp.call_tool("search_docs", search_args)
            hits = list(results.get("results") or [])
            if not hits and doc_type:
                fallback_args = {
                    key: value for key, value in search_args.items() if key != "doc_type"
                }
                results = await services.mcp.call_tool("search_docs", fallback_args)
                hits = list(results.get("results") or [])
            scores = await _crag_scores(services, scoring_query, hits)
            qualified = [hit for hit, score in zip(hits, scores, strict=True) if score >= threshold]
            qualified_scores = [
                score for hit, score in zip(hits, scores, strict=True) if score >= threshold
            ]
            if qualified or attempt >= 2:
                break
            retries += 1
            query = await _rewrite_query(services, query)
        if not qualified:
            decision = await manual_recovery_gate(
                {
                    "task_id": task_id,
                    "tool_type": "doc",
                    "error": "未检索到相关口径文档",
                    "corpus_scope": scope,
                    "crag_threshold": threshold,
                }
            )
            if decision.get("action") == "skip":
                return _skipped(
                    task_id,
                    "未检索到相关口径文档",
                    doc_grounding_status="UNFOUND",
                    retry_counts={task_id: retries},
                )
            return _failed(
                task_id,
                "未检索到相关口径文档",
                doc_grounding_status="UNFOUND",
                retry_counts={task_id: retries},
            )
        evidences = [
            {
                "task_id": task_id,
                "chunk_id": int(hit.get("chunk_id", 0)),
                "doc_id": hit["doc_id"],
                "doc_title": hit.get("doc_title", ""),
                "page_no": int(hit["page_no"]),
                "content_raw": hit.get("content_raw", ""),
                "has_table": bool(hit.get("has_table")),
                "corpus_scope": hit.get("corpus_scope", scope),
                "score": float(hit.get("score", 0.0)),
                "score_source": hit.get("score_source", "rerank"),
                "crag_score": float(crag_score),
            }
            for hit, crag_score in zip(qualified, qualified_scores, strict=True)
        ]
        definitions = []
        if task_id not in {"direct_doc","DOC_PRODUCT"} and doc_type != "quarterly_review":
            definitions = await _extract_metric_definitions(
                services, task_id, qualified, params.get("user_query", "")
            )
        result = {
            "ok": True,
            "query": query,
            "documents": len(evidences),
            "corpus_scope": scope,
            "doc_type": doc_type,
            "fiscal_period": fiscal_period,
            "crag_score": sum(qualified_scores) / len(qualified_scores),
            "doc_grounding_status": "FOUND",
        }
        return _completed(
            task_id,
            result,
            doc_evidences=evidences,
            doc_grounding_status="FOUND",
            metric_definitions=definitions,
            retry_counts={task_id: retries},
        )
    except GraphInterrupt:
        raise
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
Before writing SQL, internally list every dimension and metric explicitly required by the task.
The final SELECT must contain every required output column exactly once.
Aggregation pushdown is mandatory for totals, averages, shares, rankings, and grouped analysis:
use GROUP BY with SUM/AVG/COUNT in SQL. Do not return unaggregated raw detail rows unless the
task explicitly requires Python-only analysis such as quantiles or regression.
For strict Top N results, use ROW_NUMBER() or ORDER BY ... LIMIT N. Use RANK() only when the
task explicitly requires tied ranks to be retained.
For promotion or discount analysis, include both net sales and discount amount when the schema
provides them and the task refers to promotions or discounts.
When comparing an entity with its group average, first aggregate to entity-level rows, then
compute AVG() OVER (PARTITION BY group) on those entity-level rows. Never compare an entity
with a group total or with an average computed over raw fact rows.
AdventureWorks defaults unless expressly overridden:
- Order amount (订单金额) and net order sales use header.subtotal, excluding freight and tax.
  Use totaldue only for gross payment including tax and shipping. For product and promotion
  analysis, calculate line net sales from UnitPrice, UnitPriceDiscount and OrderQty.
- Use Chinese channel labels 线上/线下 or 有销售代表/无销售代表. When asked for the higher
  channel return only its label and value.
- Customer frequency segmentation defaults to '1', '2', '3+' orders. Return segment,
  customer count and average order count.
- 产品编号 means product.productnumber. 产品 ID means product.productid.
- For best/worst period lookups, filter by rank internally and project only the requested
  period and metric. Include rank only if explicitly requested.
- For product rankings, use product_name, net_sales and the requested rank. Keep join keys
  internal unless the user asks for IDs or the category benchmarking rule below applies.
- For a comparison against category average, include productid, product name, category,
  net sales, category average, in that order. Join category on subcategory.productcategoryid.
- Identify each promotion by specialofferid, description only, then the requested amounts.
- For periods return date_trunc(..., orderdate)::date as ONE period column. Always compute
  LAG over ALL periods before limiting recent months. Sort recent periods newest first.
  For a single growth request return only period and fractional growth unless other values
  are explicitly asked for. Do not expose intermediate columns or unrequested rankings.
- Use stable English snake_case aliases, e.g. net_sales, sales_share, mom_growth, rn.
Never sum order header subtotal, freight or tax across raw order detail rows.
For historical margins, use line net sales and the latest cost effective at orderdate,
falling back to product.standardcost. Aggregate lines by order before subtracting freight.
Never substitute SalesYTD or CostYTD for a period. Return rates as fractions, not times 100.
Date-field rule: when metric definitions specify date_field, use that exact column for every
date filter. Never substitute shipdate for orderdate. If no date_field is present and the task
is an internal AdventureWorks quarterly metric, use sales.salesorderheader.orderdate.
Grouping rule: add GROUP BY only when the user question explicitly asks for a breakdown by
region, quarter, category, or another dimension. Otherwise return one aggregated total row.
User-confirmed definitions (take precedence over inferred defaults):
{json.dumps(params.get("selected_terms") or {}, ensure_ascii=False)}
Metric definitions:
{json.dumps(params.get("metric_definitions") or [], ensure_ascii=False)}
Task: {params["task"]["description"]}
User question: {params.get("user_query", "")}
Schema:
{json.dumps(schema, ensure_ascii=False)}
Correction instruction: {instruction}
"""
    payload = parse_json_object(
        await services.llm.chat_large(prompt, max_tokens=1200, json_mode=True)
    )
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
        if not params.get("selected_terms") and not any(
            definition.get("date_field") == "shipdate"
            for definition in params.get("metric_definitions", [])
        ):
            sql = standard_metric_sql(params.get("user_query", ""), task["description"]) or ""
        if not sql:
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
        manual_retry_used = False
        for attempt in range(retries, 5):
            try:
                validation = await services.mcp.call_tool("validate_and_explain_sql", {"sql": sql})
                if (
                    not validation.get("safe")
                    or validation.get("valid") is False
                    or validation.get("error")
                ):
                    raise ValueError(validation.get("error") or "SQL safety validation failed")
                check_order_grain(sql, params.get("user_query", ""))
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
                            task_id,
                            "user cancelled high-cost SQL",
                            linked_schema=schema_tables,
                            task_result={"sql": sql},
                        )
                    if decision.get("action") == "rewrite":
                        sql = str(decision.get("sql") or sql)
                        continue
                executed = await services.mcp.call_tool(
                    "execute_readonly_sql",
                    {
                        "sql": sql,
                        "thread_id": params["thread_id"],
                        "step_id": task_id,
                        "compact": services.ablation.enable_parquet_compaction,
                    },
                )
                if (
                    executed.get("ok")
                    and int((executed.get("artifact") or {}).get("row_count", 0)) > 0
                ):
                    artifact = executed["artifact"]
                    start_index = (
                        max(
                            _used_metric_indexes(list(params.get("calc_results_json") or [])),
                            default=0,
                        )
                        + 1
                    )
                    return _completed(
                        task_id,
                        {"ok": True, "artifact": artifact, "sql": sql, "attempts": attempt + 1},
                        linked_schema=schema_tables,
                        artifact_refs=[{"task_id": task_id, **artifact}],
                        calc_results_json=[
                            {"id": task_id, "task_id": task_id, "type": "artifact", **artifact},
                            *_artifact_metric_records(task_id, artifact, start_index=start_index),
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
                if "no rows" in last_error.lower():
                    fingerprint = (
                        f"{fingerprint}:{hashlib.sha256(sql.encode('utf-8')).hexdigest()[:12]}"
                    )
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
                            task_result={"sql": sql},
                        )
                    if decision.get("action") == "modify_sql" and decision.get("sql"):
                        sql = str(decision["sql"])
                        if attempt < 4:
                            history.clear()
                            continue
                    if (
                        decision.get("action") == "retry_with_prompt"
                        and not manual_retry_used
                        and str(decision.get("prompt") or "").strip()
                    ):
                        manual_retry_used = True
                        history.clear()
                        sql = await _generate_sql(
                            services,
                            params,
                            schema_tables,
                            "User recovery instruction: "
                            + str(decision["prompt"]).strip()
                            + f". Previous error: {last_error}",
                        )
                        continue
                    return _failed(
                        task_id,
                        last_error,
                        linked_schema=schema_tables,
                        error_fingerprints={task_id: history},
                        retry_counts={task_id: retries},
                        task_result={"sql": sql},
                    )
                retries += 1
                correction = f"Previous SQL failed with {fingerprint}: {last_error}. Correct it."
                if "no rows" in last_error.lower():
                    correction += (
                        " The query returned zero rows. Re-check join predicates, date filters,"
                        " and aggregation grain. For group-average comparisons, compute the"
                        " average over entity-level aggregated rows, not group totals."
                    )
                sql = await _generate_sql(
                    services,
                    params,
                    schema_tables,
                    correction,
                )
        return _failed(
            task_id,
            last_error or "SQL reflection exhausted",
            linked_schema=schema_tables,
            error_fingerprints={task_id: history},
            retry_counts={task_id: retries},
            task_result={"sql": sql} if sql else {},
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
            task_result={"sql": sql} if sql else {},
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
record_metric signature:
record_metric(metric_id, entity, metric, period, value, unit, source_artifact).
Use only input artifact basenames. Do not use network or write outside /work/output.
You MUST call record_metric(...) for every key numeric result used in the report.
Use metric_id values M1, M2, M3, ... and numeric units raw, ratio, pct_point, or currency.
Numeric Parquet columns are numeric; use df[column].mean()/min()/max() directly.
Task: {params["task"]["description"]}
Artifacts:
{json.dumps(artifacts, ensure_ascii=False)}
Correction: {correction}
"""
    payload = parse_json_object(
        await services.llm.chat_large(prompt, max_tokens=1600, json_mode=True)
    )
    code = str(payload.get("code", "")).strip()
    if not code:
        raise ValueError("model returned empty Python code")
    return code


def _nonempty_parquet_artifacts(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    valid: list[dict[str, Any]] = []
    for artifact in artifacts:
        path = Path(str(artifact.get("path", "")))
        if path.suffix != ".parquet" or not path.is_file() or path.stat().st_size == 0:
            continue
        try:
            if pq.ParquetFile(path).metadata.num_rows > 0:
                valid.append(artifact)
        except Exception:
            continue
    return valid


async def perform_sandbox_task(services: NodeServices, params: WorkerInput) -> dict[str, Any]:
    task = params["task"]
    task_id = task["id"]
    retries = int((params.get("retry_counts") or {}).get(task_id, 0))
    history = list((params.get("error_fingerprints") or {}).get(task_id, []))
    artifacts = _nonempty_parquet_artifacts(list(params.get("artifact_refs") or []))
    await _hook_start(services, task)
    try:
        if not artifacts:
            return _failed(task_id, "sandbox requires at least one non-empty Parquet input")
        effective_params = {**params, "artifact_refs": artifacts}
        code = await _generate_code(services, effective_params)
        errors: list[dict[str, Any]] = []
        manual_retry_used = False
        for attempt in range(retries, 5):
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
                metrics = _normalize_sandbox_metrics(
                    metrics, list(params.get("calc_results_json") or [])
                )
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
                    history.clear()
                    continue
                if (
                    decision.get("action") == "retry_with_prompt"
                    and not manual_retry_used
                    and str(decision.get("prompt") or "").strip()
                ):
                    manual_retry_used = True
                    history.clear()
                    code = await _generate_code(
                        services,
                        effective_params,
                        "User recovery instruction: "
                        + str(decision["prompt"]).strip()
                        + f". Previous error: {result.get('stderr_tail', '')[-1200:]}",
                    )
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
                effective_params,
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
            "corpus_scope": state.get("corpus_scope", "internal"),
        }
        if (
            task["corpus_scope"] == "internal"
            and re.search("手册|口径", state["user_query"])
            and not re.search("复盘|报告", state["user_query"])
        ):
            task["doc_type"] = "metric_manual"
        period = infer_fiscal_period(state["user_query"])
        if (
            task["corpus_scope"] == "internal"
            and period
            and re.search(r"报告|复盘", state["user_query"])
        ):
            task.update(doc_type="quarterly_review", fiscal_period=period)
        return await perform_doc_task(services, worker_input_from_state(state, task))

    return doc_direct_node


def _metric_unit(column: str) -> str:
    name = column.lower()
    if any(
        token in name
        for token in (
            "rate",
            "ratio",
            "margin",
            "pct",
            "percent",
            "share",
            "growth",
            "占比",
            "增长率",
            "毛利率",
            "折扣率",
        )
    ):
        return "ratio"
    if any(
        token in name
        for token in (
            "amount",
            "promo_discount",
            "sales",
            "revenue",
            "freight",
            "cost",
            "price",
            "利润",
            "销售额",
            "运费",
            "成本",
        )
    ):
        return "currency"
    return "raw"


def _used_metric_indexes(items: list[dict[str, Any]]) -> list[int]:
    return [
        int(match.group(1))
        for item in items
        if (match := re.fullmatch(r"M(\d+)", str(item.get("id", ""))))
    ]


def _normalize_sandbox_metrics(
    metrics: list[dict[str, Any]], existing: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    start_index = max(_used_metric_indexes(existing), default=0) + 1
    normalized: list[dict[str, Any]] = []
    for offset, raw in enumerate(metrics):
        item = dict(raw)
        metric_name = str(item.get("metric") or item.pop("metric_id", "metric"))
        item.pop("metric_id", None)
        item["id"] = f"M{start_index + offset}"
        item["metric"] = metric_name
        if str(item.get("unit", "")).lower() == "pct_point" and any(
            token in metric_name.lower()
            for token in ("rate", "growth", "pct", "percent", "ratio", "占比", "增长率", "比率")
        ):
            value = float(item["value"])
            item["value"] = value / 100 if abs(value) > 1 else value
            item["unit"] = "ratio"
        normalized.append(item)
    return normalized


def _artifact_metric_records(
    task_id: str, artifact: dict[str, Any], *, start_index: int = 1
) -> list[dict[str, Any]]:
    numeric_types = {
        "bigint",
        "smallint",
        "integer",
        "real",
        "double precision",
        "numeric",
    }
    records: list[dict[str, Any]] = []
    for row in artifact.get("preview") or []:
        labels = {key.lower(): str(value) for key, value in row.items() if value is not None}
        entity = next(
            (
                labels[k]
                for k in (
                    "territory",
                    "territory_name",
                    "region",
                    "region_name",
                    "product_name",
                    "description",
                    "产品名称",
                    "product",
                    "category",
                    "productline",
                    "customer_name",
                    "name",
                    "区域",
                    "品类",
                )
                if labels.get(k)
            ),
            task_id,
        )
        period = next(
            (
                labels[k]
                for k in ("period", "fiscal_period", "quarter", "month", "year", "季度")
                if labels.get(k)
            ),
            "unknown",
        )
        for column, value in row.items():
            if len(records) >= 20 or value is None:
                continue
            if artifact.get("column_types", {}).get(column) not in numeric_types:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            records.append(
                {
                    "id": f"M{start_index + len(records)}",
                    "entity": entity,
                    "metric": column,
                    "period": period,
                    "value": numeric,
                    "unit": _metric_unit(column),
                    "source_artifact": str(artifact.get("path", "unknown")),
                }
            )
    return records


def make_sql_direct_node(services: NodeServices):
    async def sql_direct_node(state: dict[str, Any]) -> dict[str, Any]:
        from packages.agent_core.runtime import worker_input_from_state

        task = {
            "id": "direct_sql",
            "description": state["user_query"],
            "tool_type": "sql",
            "deps": [],
        }
        result = await perform_sql_task(services, worker_input_from_state(state, task))
        task_result = result.get("task_results", {}).get("direct_sql") or {}
        artifact = task_result.get("artifact")
        if task_result.get("ok") and artifact:
            start_index = (
                max(_used_metric_indexes(list(state.get("calc_results_json") or [])), default=0) + 1
            )
            result["calc_results_json"] = [
                {"id": "direct_sql", "task_id": "direct_sql", "type": "artifact", **artifact},
                *_artifact_metric_records("direct_sql", artifact, start_index=start_index),
            ]
        return result

    return sql_direct_node
