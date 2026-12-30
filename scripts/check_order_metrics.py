"""Read-only numerical replay against the local AdventureWorks TSV exports.

Run from the repository root: uv run --with duckdb python -m scripts.check_order_metrics
"""

import json
import math
from pathlib import Path

import duckdb

from packages.agent_core.business_metrics import check_order_grain, standard_metric_sql
from packages.mcp_servers.sql_safety import validate_readonly_sql

SOURCES = {
    "sales.SalesOrderHeader": {
        0: "salesorderid",
        2: "orderdate",
        10: "customerid",
        19: "subtotal",
        21: "freight",
    },
    "sales.SalesOrderDetail": {
        0: "salesorderid",
        3: "orderqty",
        4: "productid",
        6: "unitprice",
        7: "unitpricediscount",
    },
    "production.Product": {0: "productid", 8: "standardcost"},
    "production.ProductCostHistory": {
        0: "productid",
        1: "startdate",
        2: "enddate",
        3: "standardcost",
    },
}


def main() -> None:
    with duckdb.connect(":memory:") as db:
        db.execute("CREATE SCHEMA sales; CREATE SCHEMA production")
        for table, fields in SOURCES.items():
            path = Path("data/adventureworks/work") / (table.split(".")[1] + ".csv")
            frame = db.read_csv(
                str(path), delimiter="\t", header=False, quotechar="", all_varchar=True
            )
            columns = []
            for index, field in fields.items():
                kind = "DATE" if field.endswith("date") else "DECIMAL(18, 6)"
                columns.append(f"{frame.columns[index]}::{kind} AS {field}")
            db.execute(f"CREATE TABLE {table} AS SELECT {','.join(columns)} FROM frame")
        cases = Path("eval/dataset/golden_100.jsonl").read_text(encoding="utf8").splitlines()
        tested = 0
        for case in map(json.loads, cases):
            metrics = case["ground_truth_metrics"]
            if case["category"] != "hybrid_analysis" and not {
                "adjusted_margin",
                "finance_margin",
                "freight_rate",
            }.intersection(metrics):
                continue
            if case["category"] == "doc_only":
                continue
            query = case["query"]
            sql = standard_metric_sql(query, query)
            if not sql or not validate_readonly_sql(sql).safe:
                raise ValueError(f"No valid SQL for {case['case_id']}")
            check_order_grain(sql)
            cursor = db.execute(sql)
            actual = float(cursor.fetchone()[0])
            expected = metrics[cursor.description[0][0]]
            print(f"{case['case_id']} actual={actual:.10f} expected={expected:.10f}")
            tol = 0.005 if "freight" in metrics else 1e-7
            if not math.isclose(actual, expected, rel_tol=0, abs_tol=tol):
                raise ValueError(f"Metric mismatch in {case['case_id']}")
            tested += 1
        if not tested:
            raise ValueError("No metric cases found")
        print(f"{tested} metric queries matched the reference values.")


if __name__ == "__main__":
    main()
