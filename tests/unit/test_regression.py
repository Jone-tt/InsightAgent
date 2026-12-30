import pytest

from eval.judges import EvaluationResult
from eval.regression import DATASET, MODE, failures, history, issues, record, select, status
from eval.runner import load_cases


def result(**kwargs):
    return EvaluationResult(
        mode=MODE.name,
        case_id="SQL007",
        category="sql_only",
        expected_route="sql_only",
        predicted_route="sql_only",
        valid_report=True,
        thread_id="one",
        accuracy=True,
        **kwargs,
    )


def test_verify_flags_are_independent_of_accuracy():
    assert issues(result(hallucination=True)) == ["verify"]
    assert issues(result(error="timeout")) == ["runtime"]
    assert issues(result(sql_ex=False, facts_matched=False)) == ["sql", "fact"]


def test_record_preserves_failed_attempt_and_deduplicates_resumes(tmp_path):
    path = tmp_path / "history.jsonl"
    source = tmp_path / f"{MODE.name}.jsonl"
    first = result(sql_ex=False).model_copy(update={"accuracy": False})
    source.write_text(first.model_dump_json() + "\n", encoding="utf-8")
    assert record(tmp_path, "first", path) == 1
    assert record(tmp_path, "resume", path) == 0
    newer = result().model_copy(update={"thread_id": "second"})
    source.write_text(newer.model_dump_json() + "\n", encoding="utf-8")
    assert record(tmp_path, "update", path) == 1
    items = failures(history(path))["SQL007"]
    assert status(items) == "已通过"
    assert status([*items, items[0]]) == "再次失败"


def test_selection_does_not_rerun_successes_or_unknown_ids():
    cases = load_cases(DATASET)
    failed = {"issues": ["sql"]}
    book = {"SQL001": [failed, {"issues": []}], "SQL002": [failed], "SQL003": [failed]}
    options = {"issue": "sql", "category": "sql_only", "include_fixed": False, "limit": 1}
    assert [c.case_id for c in select(cases, book, ids=set(), **options)] == ["SQL002"]
    assert [c.case_id for c in select(cases, book, ids={"SQL001"}, **options)] == ["SQL001"]
    with pytest.raises(ValueError):
        select(cases, book, ids={"SQL099"}, **options)
