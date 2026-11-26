from __future__ import annotations

import os
from dataclasses import dataclass

from packages.agent_core.state import AblationConfig


@dataclass(frozen=True)
class ModeConfig:
    name: str
    executor: str
    ablation: AblationConfig
    description: str
    max_react_steps: int = 3


MODES: dict[str, ModeConfig] = {
    "M1_baseline": ModeConfig(
        name="M1_baseline",
        executor="baseline",
        ablation=AblationConfig(
            enable_crag=False,
            enable_two_stage_schema=False,
            enable_sandbox_reflection=False,
            enable_verifier=False,
            enable_model_routing=False,
            enable_dag_parallel=False,
            enable_parquet_compaction=False,
        ),
        description="裸 ReAct、简单文本切片、全表 Schema、无沙箱自愈、无核验器、全程大模型",
    ),
    "M2_rag_opt": ModeConfig(
        name="M2_rag_opt",
        executor="graph",
        ablation=AblationConfig(
            enable_crag=True,
            enable_two_stage_schema=False,
            enable_sandbox_reflection=False,
            enable_verifier=False,
            enable_model_routing=False,
            enable_dag_parallel=False,
            enable_parquet_compaction=False,
        ),
        description="Docling 版面、Contextual Retrieval、混合检索/Rerank 与 CRAG",
    ),
    "M3_sql_sandbox_opt": ModeConfig(
        name="M3_sql_sandbox_opt",
        executor="graph",
        ablation=AblationConfig(
            enable_crag=True,
            enable_two_stage_schema=True,
            enable_sandbox_reflection=True,
            enable_verifier=False,
            enable_model_routing=False,
            enable_dag_parallel=False,
            enable_parquet_compaction=False,
        ),
        description="M2 + 两阶段 Schema Linking + Docker 沙箱 Reflection 与同错熔断",
    ),
    "M4_full_system": ModeConfig(
        name="M4_full_system",
        executor="graph",
        ablation=AblationConfig(
            enable_crag=True,
            enable_two_stage_schema=True,
            enable_sandbox_reflection=True,
            enable_verifier=True,
            enable_model_routing=True,
            enable_dag_parallel=True,
            enable_parquet_compaction=True,
        ),
        description="M3 + 确定性核验/局部修订 + Parquet 外置 + 大小模型路由 + 无依赖 DAG 并发",
    ),
}


@dataclass(frozen=True)
class EvaluationPricing:
    input_usd_per_million: float
    output_usd_per_million: float

    @classmethod
    def from_env(cls) -> EvaluationPricing:
        return cls(
            input_usd_per_million=float(os.getenv("EVAL_INPUT_USD_PER_MILLION", "0.20")),
            output_usd_per_million=float(os.getenv("EVAL_OUTPUT_USD_PER_MILLION", "0.60")),
        )
