"""Malformed siblings must not block bulk queries or undertaker (b.3ki).

Uses real ticket files and caller entry points to cover load and result sorting.
"""

import pytest

from src.mcp_query_ops import _add_named_query, _execute_freeform_query, _execute_named_query
from src.mcp_undertaker import _undertaker
from src.pipeline import PipelineEvaluator
from tests.helpers import write_ticket_file


@pytest.fixture(params=[
    pytest.param({"id": "[b.bad]"}, id="list-id"),
    pytest.param({"id": "{x: b.bad}"}, id="dict-id"),
    pytest.param({"id": "123"}, id="int-id"),
    pytest.param({"parent": "[b.abc]"}, id="list-parent"),
    pytest.param({"type": "null"}, id="null-type"),
    pytest.param({}, id="missing-type"),
])
def malformed_sibling(isolated_bees_env, request):
    """Two healthy bees beside a YAML-valid, structurally invalid ticket."""
    env = isolated_bees_env
    hive = env.create_hive("test_hive")
    env.write_config(child_tiers={})
    write_ticket_file(hive, "b.abc", title="ok1")
    write_ticket_file(hive, "b.def", title="ok2")
    bad = write_ticket_file(hive, "b.bad", title="bad", raw_fields=request.param)
    if not request.param:
        bad.write_text(bad.read_text().replace("type: bee\n", ""))
    return env, hive, bad


def test_bulk_load_skips_malformed_sibling(malformed_sibling):
    """Invalid files are excluded before dictionary keys or relationships are built."""
    _, _, bad = malformed_sibling
    before = bad.read_bytes()
    evaluator = PipelineEvaluator()
    assert set(evaluator.tickets) == {"b.abc", "b.def"}
    assert evaluator.execute_query([["type=bee"]]) == {"b.abc", "b.def"}
    assert bad.read_bytes() == before


@pytest.mark.parametrize("named", [False, True], ids=["freeform", "named"])
@pytest.mark.parametrize("query,expected", [
    pytest.param("{stages: [[id=b.abc]]}", ["b.abc"], id="healthy-only"),
    pytest.param("{stages: [[type=bee]]}", ["b.abc", "b.def"], id="all-ids"),
    pytest.param("{stages: [[type=bee]], report: [title]}", ["b.abc", "b.def"], id="report"),
])
async def test_query_skips_malformed_sibling(malformed_sibling, named, query, expected):
    """Named/freeform ID and report sorts return only healthy tickets in order."""
    env, _, _ = malformed_sibling
    if named:
        added = _add_named_query("healthy", query, "repo", env.base_path)
        assert added["status"] == "success"
        result = await _execute_named_query("healthy", resolved_root=env.base_path)
    else:
        result = await _execute_freeform_query(query, resolved_root=env.base_path)
    assert result["status"] == "success", result
    assert result["result_count"] == len(expected)
    if "report:" in query:
        assert result["tickets"] == [
            {"ticket_id": tid, "title": title}
            for tid, title in zip(expected, ["ok1", "ok2"], strict=True)
        ]
    else:
        assert result["ticket_ids"] == expected


async def test_undertaker_skips_malformed_sibling(malformed_sibling):
    """Undertaker archives healthy query results and leaves the invalid file alone."""
    _, hive, bad = malformed_sibling
    before = bad.read_bytes()
    result = await _undertaker(hive_name="test_hive", query_yaml="{stages: [[type=bee]]}")
    assert result["status"] == "success", result
    assert result["archived_count"] == 2
    assert not (hive / "b.abc").exists()
    assert not (hive / "b.def").exists()
    assert bad.read_bytes() == before


@pytest.mark.parametrize("field", ["children", "up_dependencies", "down_dependencies"])
@pytest.mark.parametrize("raw_value", ["null", "123", "b.abc", "{x: b.abc}", "[[b.abc]]", "[{x: b.abc}]", "[123]"])
def test_bulk_load_skips_invalid_relationship_shapes(isolated_bees_env, field, raw_value):
    """Bad containers/elements cannot poison reverse building or graph traversal."""
    env = isolated_bees_env
    hive = env.create_hive("test_hive")
    env.write_config(child_tiers={})
    write_ticket_file(hive, "b.bad", raw_fields={field: raw_value})
    write_ticket_file(hive, "b.abc", parent="b.bad", up_dependencies=["b.bad"])
    evaluator = PipelineEvaluator()
    assert set(evaluator.tickets) == {"b.abc"}
    for relationship in ("children", "up_dependencies", "down_dependencies"):
        expected = {"b.bad"} if relationship == "up_dependencies" else set()
        assert evaluator.execute_query([["type=bee"], [relationship]]) == expected
