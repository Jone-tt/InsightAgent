# InsightAgent 消融实验报告

> 成本为按 Token 用量和 `EVAL_INPUT_USD_PER_MILLION` /
> `EVAL_OUTPUT_USD_PER_MILLION` 估算的美元值；延迟为单题端到端耗时。

## 对比总表

| 模式 | 题数 | 准确率 | SQL EX | 文档命中 | 幻觉率↓ | 自愈挽回 | 拒答拦截 | 平均 Token | 平均成本 | 平均步数 | P50/P95 ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| M1_baseline | 8 | 0.00% | 0.00% | — | 0.00% | — | — | 15865.4 | $0.003219 | 2.1 | 11288.7 / 18002.2 |
| M4_full_system | 8 | 75.00% | 75.00% | — | 25.00% | — | — | 10559.2 | $0.002243 | 4.0 | 18456.1 / 41565.6 |

## 按题型分类准确率

| 模式 | 题型 | 题数 | 准确率 |
| --- | --- | --- | --- |
| M1_baseline | sql_only | 8 | 0.00% |
| M4_full_system | sql_only | 8 | 75.00% |

## 典型 Bad Case 错因归类

| 错因归类 | 数量 |
| --- | --- |
| Schema Linking / SQL 生成 | 10 |
| 数值幻觉 / 局部修订 | 2 |

## Bad Case 明细（最多 20 条）

| 模式 | case_id | 题型 | 错因 | 错误摘要 |
| --- | --- | --- | --- | --- |
| M1_baseline | SQL002 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL004 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL003 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL001 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL005 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL008 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL006 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M1_baseline | SQL007 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M4_full_system | SQL004 | sql_only | 数值幻觉 / 局部修订 | 指标/引用未通过 |
| M4_full_system | SQL003 | sql_only | 数值幻觉 / 局部修订 | 指标/引用未通过 |
| M4_full_system | SQL005 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
| M4_full_system | SQL007 | sql_only | Schema Linking / SQL 生成 | 指标/引用未通过 |
