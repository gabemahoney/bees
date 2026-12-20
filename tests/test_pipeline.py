"""
Unit tests for query pipeline evaluation and orchestration.

PURPOSE:
Tests the PipelineEvaluator that orchestrates multi-stage query execution,
coordinating search and graph executors to process query pipelines.

SCOPE - Tests that belong here:
- PipelineEvaluator: Multi-stage query orchestration
- Stage-by-stage execution (piping results between stages)
- Integration between SearchExecutor and GraphExecutor
- Result set propagation through stages
- Empty result handling
- Multi-hive query context
- Error handling during execution

SCOPE - Tests that DON'T belong here:
- Query parsing -> test_query_parser.py
- Search execution details -> test_search_executor.py
- Graph execution details -> test_graph_executor.py
- Query storage -> test_query_tools.py
- Hive filtering logic -> test_multi_hive_query.py

RELATED FILES:
- test_search_executor.py: Search term execution (used by pipeline)
- test_graph_executor.py: Graph traversal (used by pipeline)
- test_query_parser.py: Parsing queries into pipeline stages
- test_multi_hive_query.py: Multi-hive filtering in pipelines
"""

import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from src.pipeline import PipelineEvaluator
from src.repo_context import get_repo_root, repo_root_context
from tests.test_constants import (
    TICKET_ID_EP1,
    TICKET_ID_EP2,
    TICKET_ID_ST1,
    TICKET_ID_TK1,
    TICKET_ID_TK2,
)


@pytest.fixture
def pipeline(isolated_bees_env):
    """Create PipelineEvaluator with test data using isolated_bees_env."""
    helper = isolated_bees_env

    hive_dir = helper.create_hive("test_hive", "Test Hive")
    helper.write_config()

    test_tickets = {
        TICKET_ID_EP1: {
            "id": TICKET_ID_EP1,
            "title": "Build Auth System",
            "type": "bee",
            "status": "open",
            "tags": ["backend", "security", "beta"],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        },
        TICKET_ID_EP2: {
            "id": TICKET_ID_EP2,
            "title": "Frontend Dashboard",
            "type": "bee",
            "status": "closed",
            "tags": ["frontend", "ui"],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [TICKET_ID_EP1],
            "schema_version": "0.1",
        },
        TICKET_ID_TK1: {
            "id": TICKET_ID_TK1,
            "title": "Implement OAuth Login",
            "type": "t1",
            "status": "open",
            "tags": ["backend", "api"],
            "parent": TICKET_ID_EP1,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        },
        TICKET_ID_TK2: {
            "id": TICKET_ID_TK2,
            "title": "Build User Profile API",
            "type": "t1",
            "status": "open",
            "tags": ["backend", "api", "beta"],
            "parent": TICKET_ID_EP1,
            "children": [],
            "up_dependencies": [TICKET_ID_TK1],
            "down_dependencies": [],
            "schema_version": "0.1",
        },
        TICKET_ID_ST1: {
            "id": TICKET_ID_ST1,
            "title": "Write OAuth tests",
            "type": "t2",
            "status": "open",
            "tags": ["testing", "preview"],
            "parent": TICKET_ID_TK1,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        },
    }

    # Create hierarchical directory structure: {ticket_id}/{ticket_id}.md
    for ticket_id, frontmatter in test_tickets.items():
        ticket_dir = hive_dir / ticket_id
        ticket_dir.mkdir(parents=True, exist_ok=True)
        filepath = ticket_dir / f"{ticket_id}.md"
        content = f"---\n{yaml.dump(frontmatter)}---\n\n# {frontmatter['title']}\n\nTest ticket content.\n"
        with open(filepath, "w") as f:
            f.write(content)

    return PipelineEvaluator(tickets_dir=str(helper.base_path))


class TestPipelineEvaluatorInit:
    """Test PipelineEvaluator initialization and ticket loading."""

    def test_loads_and_normalizes_tickets(self, pipeline):
        """Test that all tickets are loaded and normalized for executor consumption."""
        assert len(pipeline.tickets) == 5
        assert TICKET_ID_EP1 in pipeline.tickets

        ticket = pipeline.tickets[TICKET_ID_TK1]
        # Check normalized fields exist
        for field in [
            "id",
            "title",
            "issue_type",
            "tags",
            "parent",
            "children",
            "up_dependencies",
            "down_dependencies",
        ]:
            assert field in ticket

        # Verify relationships parsed correctly
        assert ticket["parent"] == TICKET_ID_EP1
        assert ticket["issue_type"] == "t1"

        tk2 = pipeline.tickets[TICKET_ID_TK2]
        assert TICKET_ID_TK1 in tk2["up_dependencies"]

        ep2 = pipeline.tickets[TICKET_ID_EP2]
        assert TICKET_ID_EP1 in ep2["down_dependencies"]


@pytest.mark.no_repo_context
@pytest.mark.parametrize("with_context,bad_config", [(False, False), (False, True), (True, True)])
@pytest.mark.parametrize("logging_disabled", [False, True])
def test_explicit_empty_collection_needs_no_config_or_context(
    tmp_path, mock_global_bees_dir, monkeypatch, caplog, with_context, bad_config, logging_disabled,
):
    if bad_config:
        (mock_global_bees_dir / "config.json").write_text("{malformed")
    with pytest.raises(RuntimeError, match="repo_root not set"):
        get_repo_root()
    monkeypatch.setattr("src.pipeline.logger.disabled", logging_disabled)
    with repo_root_context(tmp_path) if with_context else nullcontext():
        evaluator = PipelineEvaluator(hive_collection=[])
        assert evaluator.execute_query([["type=bee"]]) == set()
    assert evaluator.hive_names == set() and evaluator.tickets == {}
    if not logging_disabled:
        assert "No hives configured, no tickets will be loaded" in caplog.messages


def test_implicit_empty_collection_diagnostic_survives_config_change(
    tmp_path, mock_global_bees_dir, monkeypatch, caplog,
):
    from src import config

    load = config.get_scoped_config

    def load_then_damage(*args, **kwargs):
        result = load(*args, **kwargs)
        (mock_global_bees_dir / "config.json").write_text("{malformed")
        return result

    monkeypatch.setattr(config, "get_scoped_config", load_then_damage)
    with repo_root_context(tmp_path):
        evaluator = PipelineEvaluator()
        assert evaluator.execute_query([["type=bee"]]) == set()
    assert "No hives configured" in caplog.messages


@pytest.mark.no_repo_context
@pytest.mark.parametrize("message", [None, "Supplied empty-collection diagnostic"])
def test_explicit_empty_collection_never_looks_up_context_or_config(monkeypatch, caplog, message):
    unexpected_lookup = Mock(side_effect=AssertionError("Explicit collections must not look up config or context"))
    monkeypatch.setattr("src.config.load_global_config", unexpected_lookup)
    monkeypatch.setattr("src.config.get_repo_root", unexpected_lookup)
    monkeypatch.setattr("src.repo_context.get_repo_root", unexpected_lookup)
    evaluator = PipelineEvaluator(hive_collection=[], empty_hives_message=message)
    assert evaluator.execute_query([["type=bee"]]) == set()
    unexpected_lookup.assert_not_called()
    assert (message or "No hives configured, no tickets will be loaded") in caplog.messages


@pytest.mark.no_repo_context
def test_explicit_empty_collection_in_config_callback_does_not_block(tmp_path):
    script = """
import sys
from pathlib import Path
from src.config import set_test_config_override, update_global_config
from src.pipeline import PipelineEvaluator
from src.repo_context import repo_root_context

set_test_config_override({"scopes": {}})
with repo_root_context(Path(sys.argv[1])):
    result = update_global_config(
        lambda cfg: PipelineEvaluator(hive_collection=[]).execute_query([["type=bee"]])
    )
assert result.value == set()
print("callback completed")
"""
    # subprocess.run kills and reaps the child on timeout, bounding the lock regression.
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "callback completed" in result.stdout


def test_implicit_collection_still_rejects_malformed_config(mock_global_bees_dir):
    from src.config import ConfigLoadError

    (mock_global_bees_dir / "config.json").write_text("{malformed")
    with pytest.raises(ConfigLoadError, match="Malformed JSON"):
        PipelineEvaluator()


class TestQueryExecution:
    """Test sequential query execution with result passing."""

    def test_single_search_stage(self, pipeline):
        """Test execution of single search stage."""
        results = pipeline.execute_query([["type=bee"]])
        assert results == {TICKET_ID_EP1, TICKET_ID_EP2}

    def test_multiple_search_terms_anded(self, pipeline):
        """Test that multiple search terms in stage are ANDed."""
        results = pipeline.execute_query([["type=bee", "tag~beta"]])
        assert results == {TICKET_ID_EP1}

    def test_sequential_stage_execution(self, pipeline):
        """Test that stages execute sequentially with result passing."""
        results = pipeline.execute_query([["type=bee"], ["children"]])
        assert TICKET_ID_TK1 in results
        assert TICKET_ID_TK2 in results

    def test_deduplication_between_stages(self, pipeline):
        """Test that results are deduplicated between stages."""
        results = pipeline.execute_query([["type=t1"], ["parent"]])
        assert results == {TICKET_ID_EP1}

    def test_short_circuit_on_empty_results(self, pipeline):
        """Test that pipeline short-circuits when stage returns empty set."""
        results = pipeline.execute_query([
            ["type=bee", "tag~frontend"],
            ["children"],
            ["parent"],
        ])
        assert len(results) == 0

    def test_graph_stage_chaining(self, pipeline):
        """Test graph stage with multiple traversals chained."""
        results = pipeline.execute_query([["type=t1"], ["parent"], ["children"]])
        assert TICKET_ID_TK1 in results
        assert TICKET_ID_TK2 in results

    @pytest.mark.parametrize(
        "stages,expected_ids",
        [
            pytest.param([[f"parent={TICKET_ID_EP1}"]], {TICKET_ID_TK1, TICKET_ID_TK2}, id="parent_filter_alone"),
            pytest.param(
                [[f"parent={TICKET_ID_EP1}", "type=t1"]], {TICKET_ID_TK1, TICKET_ID_TK2}, id="parent_with_type"
            ),
            pytest.param(
                [[f"parent={TICKET_ID_EP1}", "tag~api"]], {TICKET_ID_TK1, TICKET_ID_TK2}, id="parent_with_tag"
            ),
            pytest.param([[f"parent={TICKET_ID_EP1}"], ["parent"]], {TICKET_ID_EP1}, id="parent_filter_multistage"),
        ],
    )
    def test_parent_filter(self, pipeline, stages, expected_ids):
        """Test parent= filter in various combinations."""
        results = pipeline.execute_query(stages)
        assert results == expected_ids


class TestStatusFilter:
    """Test status= filter in pipeline queries."""

    def test_status_filter_returns_matching(self, pipeline):
        """Test that status= filter returns only tickets with matching status."""
        results = pipeline.execute_query([["status=open"]])
        assert TICKET_ID_EP1 in results
        assert TICKET_ID_TK1 in results
        assert TICKET_ID_TK2 in results
        assert TICKET_ID_ST1 in results
        # bees-ep2 has status=closed, should not be in results
        assert TICKET_ID_EP2 not in results

    def test_status_combined_with_type(self, pipeline):
        """Test status= combined with type= (AND logic)."""
        results = pipeline.execute_query([["type=bee", "status=open"]])
        assert results == {TICKET_ID_EP1}

    def test_status_filter_then_graph(self, pipeline):
        """Test status= filter followed by graph traversal."""
        results = pipeline.execute_query([["status=open", "type=bee"], ["children"]])
        assert TICKET_ID_TK1 in results
        assert TICKET_ID_TK2 in results


class TestBatchExecution:
    """Test batch query execution with cached ticket data."""

    def test_executes_multiple_queries(self, pipeline):
        """Test that batch execution runs multiple queries and reuses cached data."""
        initial_count = len(pipeline.tickets)
        queries = [
            [["type=bee"]],
            [["type=t1"]],
            [["tag~beta"]],
        ]

        results = pipeline.execute_batch(queries)

        assert len(results) == 3
        assert len(results[0]) == 2
        assert len(results[1]) == 2
        assert len(results[2]) == 2
        assert len(pipeline.tickets) == initial_count

    def test_batch_with_complex_queries(self, pipeline):
        """Test batch execution with multi-stage queries."""
        queries = [
            [["type=bee", "tag~beta"], ["children"]],
            [["type=t1"], ["parent"]],
        ]

        results = pipeline.execute_batch(queries)

        assert TICKET_ID_TK1 in results[0]
        assert TICKET_ID_TK2 in results[0]
        assert TICKET_ID_EP1 in results[1]


class TestEdgeCases:
    """Test edge cases and error handling."""

    def test_empty_query_stages(self, pipeline):
        """Test execution with empty stages list returns all tickets."""
        results = pipeline.execute_query([])
        assert len(results) == len(pipeline.tickets)

    def test_query_with_no_matching_tickets(self, pipeline):
        """Test query that matches no tickets."""
        results = pipeline.execute_query([["type=bee", "tag~nonexistent"]])
        assert len(results) == 0

    def test_graph_traversal_with_missing_relationships(self, pipeline):
        """Test graph traversal on tickets with no relationships."""
        results = pipeline.execute_query([[f"id={TICKET_ID_ST1}"], ["children"]])
        assert len(results) == 0


class TestHierarchicalStorage:
    """Test hierarchical directory storage and recursive glob patterns."""

    def test_loads_tickets_from_hierarchical_structure(self, isolated_bees_env):
        """Test that pipeline loads tickets from {ticket_id}/{ticket_id}.md structure."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Create ticket in hierarchical structure
        ticket_id = "b.tst"
        ticket_dir = hive_dir / ticket_id
        ticket_dir.mkdir(parents=True, exist_ok=True)

        ticket_data = {
            "id": ticket_id,
            "title": "Hierarchical Test",
            "type": "bee",
            "status": "open",
            "tags": [],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        }

        filepath = ticket_dir / f"{ticket_id}.md"
        content = f"---\n{yaml.dump(ticket_data)}---\n\nContent\n"
        with open(filepath, "w") as f:
            f.write(content)

        pipeline = PipelineEvaluator()
        assert ticket_id in pipeline.tickets
        assert pipeline.tickets[ticket_id]["title"] == "Hierarchical Test"

    def test_excludes_special_directories(self, isolated_bees_env):
        """Test that pipeline excludes eggs/, evicted/, .hive/ directories."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Create tickets in excluded directories
        excluded_dirs = ["eggs", "evicted", ".hive", "cemetery"]

        for excluded_dir in excluded_dirs:
            excluded_path = hive_dir / excluded_dir
            excluded_path.mkdir(parents=True, exist_ok=True)

            ticket_id = f"b.exc{excluded_dir[0]}"  # b.exce, b.excev, b.exc.
            ticket_dir = excluded_path / ticket_id
            ticket_dir.mkdir(parents=True, exist_ok=True)

            ticket_data = {
                "id": ticket_id,
                "title": f"Excluded from {excluded_dir}",
                "type": "bee",
                "status": "open",
                "tags": [],
                "parent": None,
                "children": [],
                "up_dependencies": [],
                "down_dependencies": [],
                "schema_version": "0.1",
            }

            filepath = ticket_dir / f"{ticket_id}.md"
            content = f"---\n{yaml.dump(ticket_data)}---\n\nContent\n"
            with open(filepath, "w") as f:
                f.write(content)

        # Create valid ticket at root level
        valid_id = "b.vam"
        valid_dir = hive_dir / valid_id
        valid_dir.mkdir(parents=True, exist_ok=True)

        valid_data = {
            "id": valid_id,
            "title": "Valid Ticket",
            "type": "bee",
            "status": "open",
            "tags": [],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        }

        filepath = valid_dir / f"{valid_id}.md"
        content = f"---\n{yaml.dump(valid_data)}---\n\nContent\n"
        with open(filepath, "w") as f:
            f.write(content)

        pipeline = PipelineEvaluator()

        # Valid ticket should be loaded
        assert valid_id in pipeline.tickets

        # Excluded tickets should NOT be loaded
        for excluded_dir in excluded_dirs:
            excluded_id = f"b.exc{excluded_dir[0]}"
            assert excluded_id not in pipeline.tickets

    def test_excludes_index_md_files(self, isolated_bees_env):
        """Test that pipeline excludes index.md files."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Create index.md file in hive root
        index_path = hive_dir / "index.md"
        index_content = "---\nid: should-not-load\ntitle: Index\ntype: bee\nschema_version: '0.1'\n---\nIndex content\n"
        with open(index_path, "w") as f:
            f.write(index_content)

        # Create valid ticket
        ticket_id = "b.vnd"
        ticket_dir = hive_dir / ticket_id
        ticket_dir.mkdir(parents=True, exist_ok=True)

        ticket_data = {
            "id": ticket_id,
            "title": "Valid Ticket",
            "type": "bee",
            "status": "open",
            "tags": [],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        }

        filepath = ticket_dir / f"{ticket_id}.md"
        content = f"---\n{yaml.dump(ticket_data)}---\n\nContent\n"
        with open(filepath, "w") as f:
            f.write(content)

        pipeline = PipelineEvaluator()

        # Valid ticket should be loaded
        assert ticket_id in pipeline.tickets

        # index.md ID should NOT be loaded
        assert "should-not-load" not in pipeline.tickets

    def test_only_loads_matching_hierarchical_pattern(self, isolated_bees_env):
        """Test that pipeline only loads files where directory name matches file stem."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Create mismatched pattern: directory name != file stem
        mismatched_dir = hive_dir / "wrong-dir-name"
        mismatched_dir.mkdir(parents=True, exist_ok=True)

        mismatched_file = mismatched_dir / "b.mis.md"
        mismatched_data = {
            "id": "b.mis",
            "title": "Mismatched Pattern",
            "type": "bee",
            "status": "open",
            "tags": [],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        }
        content = f"---\n{yaml.dump(mismatched_data)}---\n\nContent\n"
        with open(mismatched_file, "w") as f:
            f.write(content)

        # Create correctly matched pattern: directory name == file stem
        matched_id = "b.mat"
        matched_dir = hive_dir / matched_id
        matched_dir.mkdir(parents=True, exist_ok=True)

        matched_file = matched_dir / f"{matched_id}.md"
        matched_data = {
            "id": matched_id,
            "title": "Matched Pattern",
            "type": "bee",
            "status": "open",
            "tags": [],
            "parent": None,
            "children": [],
            "up_dependencies": [],
            "down_dependencies": [],
            "schema_version": "0.1",
        }
        content = f"---\n{yaml.dump(matched_data)}---\n\nContent\n"
        with open(matched_file, "w") as f:
            f.write(content)

        pipeline = PipelineEvaluator()

        # Matched pattern should be loaded
        assert matched_id in pipeline.tickets

        # Mismatched pattern should NOT be loaded
        assert "b.mis" not in pipeline.tickets


class TestPipelineCacheIntegration:
    """Parser behavior across multiple PipelineEvaluator instances."""

    def test_each_instance_independently_parses_all_files(self, isolated_bees_env):
        """Each PipelineEvaluator instance independently loads all ticket files."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()
        helper.create_ticket(hive_dir, "b.ci1", "bee", "Cache Integration 1")
        helper.create_ticket(hive_dir, "b.ci2", "bee", "Cache Integration 2")

        pipeline1 = PipelineEvaluator()
        pipeline2 = PipelineEvaluator()

        assert len(pipeline1.tickets) == 2
        assert len(pipeline2.tickets) == 2

    def test_modified_file_reflected_in_new_instance(self, isolated_bees_env):
        """A new PipelineEvaluator always reads fresh — file changes are picked up immediately."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()
        helper.create_ticket(hive_dir, "b.ci3", "bee", "Original Title")

        pipeline1 = PipelineEvaluator()

        helper.create_ticket(hive_dir, "b.ci3", "bee", "Updated Title")

        pipeline2 = PipelineEvaluator()

        assert pipeline1.tickets["b.ci3"]["title"] == "Original Title"
        assert pipeline2.tickets["b.ci3"]["title"] == "Updated Title"


class TestParserIntegration:
    """Verify parse_frontmatter integration inside _load_tickets()."""

    def test_parse_frontmatter_loads_all_tickets(self, isolated_bees_env):
        """_load_tickets() loads all ticket files via parse_frontmatter."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()
        helper.create_ticket(hive_dir, "b.fp1", "bee", "Fast Parse One")
        helper.create_ticket(hive_dir, "b.fp2", "bee", "Fast Parse Two")

        pipeline = PipelineEvaluator()

        assert "b.fp1" in pipeline.tickets
        assert "b.fp2" in pipeline.tickets

    def test_normalized_fields_from_parsed_data(self, isolated_bees_env):
        """All normalized pipeline fields are correctly mapped from parse_frontmatter output."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("bugs", "Bugs")
        helper.write_config()
        helper.create_ticket(hive_dir, "b.nfp", "bee", "Normalized Fields", status="pupa")

        pipeline = PipelineEvaluator()
        assert "b.nfp" in pipeline.tickets
        ticket = pipeline.tickets["b.nfp"]

        assert ticket["id"] == "b.nfp"
        assert ticket["title"] == "Normalized Fields"
        assert ticket["issue_type"] == "bee"   # 'type' field maps to 'issue_type'
        assert ticket["status"] == "pupa"
        assert ticket["hive"] == "bugs"
        assert isinstance(ticket["tags"], list)
        assert isinstance(ticket["children"], list)
        assert isinstance(ticket["up_dependencies"], list)
        assert isinstance(ticket["down_dependencies"], list)

    def test_schema_version_absent_excludes_ticket(self, isolated_bees_env):
        """Files without schema_version are not loaded."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Write a file without schema_version
        ticket_id = "b.nsv"
        ticket_dir = hive_dir / ticket_id
        ticket_dir.mkdir(parents=True, exist_ok=True)
        (ticket_dir / f"{ticket_id}.md").write_text(
            "---\nid: b.nsv\ntype: bee\ntitle: No Schema Version\nstatus: open\n---\nBody.\n"
        )

        # Write a valid ticket for comparison
        helper.create_ticket(hive_dir, "b.hsv", "bee", "Has Schema Version")

        pipeline = PipelineEvaluator()
        assert "b.nsv" not in pipeline.tickets
        assert "b.hsv" in pipeline.tickets

    def test_reverse_relationship_parent_to_children(self, isolated_bees_env):
        """_build_reverse_relationships() adds child ticket ID to parent's children list."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        helper.create_ticket(hive_dir, "b.par", "bee", "Parent Bee")
        helper.create_ticket(hive_dir, "t1.par.c1", "t1", "Child Task", parent="b.par")

        pipeline = PipelineEvaluator()
        assert "t1.par.c1" in pipeline.tickets
        assert "t1.par.c1" in pipeline.tickets["b.par"]["children"]

    def test_reverse_relationship_up_to_down_dependencies(self, isolated_bees_env):
        """_build_reverse_relationships() adds blocked ticket to blocker's down_dependencies."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        helper.create_ticket(hive_dir, "b.bkr", "bee", "Blocker")

        # Write blocked ticket manually with proper YAML multi-line list
        blocked_id = "b.bkd"
        ticket_dir = hive_dir / blocked_id
        ticket_dir.mkdir(parents=True, exist_ok=True)
        (ticket_dir / f"{blocked_id}.md").write_text(
            "---\n"
            "id: b.bkd\n"
            "type: bee\n"
            "title: Blocked\n"
            "status: open\n"
            "up_dependencies:\n"
            "  - b.bkr\n"
            "schema_version: '0.1'\n"
            "guid: bkddef1234567890abcdef1234567890bk\n"
            "---\nBody.\n"
        )

        pipeline = PipelineEvaluator()
        assert "b.bkd" in pipeline.tickets
        assert "b.bkd" in pipeline.tickets["b.bkr"]["down_dependencies"]

    def test_ticket_body_with_html_loads_correctly(self, isolated_bees_env):
        """Tickets with HTML in the body are parsed correctly via parse_frontmatter.

        This is a regression test for the fast_parser removal: the old fast_parser
        (regex/line-scanner) could not handle HTML tags in the body, because HTML
        angle-bracket content confused its scanning logic. parse_frontmatter uses
        yaml.safe_load on the delimited frontmatter section and returns the body as
        a plain string, so HTML in the body is completely transparent to it.
        """
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        ticket_id = "b.htm"
        ticket_dir = hive_dir / ticket_id
        ticket_dir.mkdir(parents=True, exist_ok=True)
        (ticket_dir / f"{ticket_id}.md").write_text(
            "---\n"
            "id: b.htm\n"
            "type: bee\n"
            "title: HTML Body Ticket\n"
            "status: open\n"
            "tags: []\n"
            "schema_version: '0.1'\n"
            "guid: htmldef1234567890abcdef1234567890ht\n"
            "---\n"
            "<h1>Implementation Notes</h1>\n"
            "<p>See <a href='https://example.com'>docs</a> for details.</p>\n"
            "<ul><li>Step 1</li><li>Step 2</li></ul>\n"
        )

        pipeline = PipelineEvaluator()
        assert "b.htm" in pipeline.tickets
        assert pipeline.tickets["b.htm"]["title"] == "HTML Body Ticket"
        assert pipeline.tickets["b.htm"]["issue_type"] == "bee"


class TestPipelineFieldLoading:
    """Tests that created_at and schema_version are loaded from frontmatter."""

    def test_created_at_loaded_from_frontmatter(self, isolated_bees_env):
        """created_at value written to frontmatter is present in the loaded ticket dict."""
        from tests.helpers import write_ticket_file

        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        write_ticket_file(hive_dir, "b.cat", title="Has Created At",
                          created_at="2025-06-01T08:30:00+00:00")

        pipeline = PipelineEvaluator()
        assert "b.cat" in pipeline.tickets
        assert pipeline.tickets["b.cat"]["created_at"] == "2025-06-01T08:30:00+00:00"

    def test_schema_version_loaded_from_frontmatter(self, isolated_bees_env):
        """schema_version value from frontmatter is present in the loaded ticket dict."""
        from tests.helpers import write_ticket_file

        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        write_ticket_file(hive_dir, "b.svt", title="Schema Version Ticket")

        pipeline = PipelineEvaluator()
        assert "b.svt" in pipeline.tickets
        assert pipeline.tickets["b.svt"]["schema_version"] == "0.1"

    def test_created_at_is_none_when_absent(self, isolated_bees_env):
        """created_at is None when the field is not present in frontmatter."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Write ticket manually without created_at field
        ticket_id = "b.nca"
        ticket_dir = hive_dir / ticket_id
        ticket_dir.mkdir(parents=True, exist_ok=True)
        (ticket_dir / f"{ticket_id}.md").write_text(
            "---\n"
            "id: b.nca\n"
            "schema_version: '0.1'\n"
            "title: No Created At\n"
            "type: bee\n"
            "status: open\n"
            "tags: []\n"
            "children: []\n"
            "up_dependencies: []\n"
            "down_dependencies: []\n"
            "---\n\nContent.\n"
        )

        pipeline = PipelineEvaluator()
        assert "b.nca" in pipeline.tickets
        assert pipeline.tickets["b.nca"]["created_at"] is None

    def test_fixture_tickets_without_created_at_load_as_none(self, pipeline):
        """Tickets written without created_at in the existing fixture load with None."""
        for ticket_id, ticket_data in pipeline.tickets.items():
            assert "created_at" in ticket_data, f"{ticket_id} missing created_at key"
            assert ticket_data["created_at"] is None, (
                f"{ticket_id} expected created_at=None, got {ticket_data['created_at']!r}"
            )


class TestPriorityLoading:
    """_load_tickets carries the stored priority as read."""

    @pytest.mark.parametrize(
        "kwargs,expected",
        [
            pytest.param({"priority": 2}, 2, id="positive"),
            pytest.param({"priority": 0}, 0, id="zero"),
            pytest.param({"priority": -3}, -3, id="negative"),
            pytest.param({}, None, id="absent"),
            pytest.param({"priority": None}, None, id="null"),
            pytest.param({"raw_fields": {"priority": ""}}, None, id="empty_value_is_none_not_empty_string"),
            pytest.param({"raw_fields": {"priority": "'2'"}}, "2", id="invalid_string_passes_through"),
            pytest.param({"raw_fields": {"priority": "1.5"}}, 1.5, id="invalid_float_passes_through"),
            pytest.param({"raw_fields": {"priority": "true"}}, True, id="invalid_bool_passes_through"),
        ],
    )
    def test_priority_loaded(self, isolated_bees_env, kwargs, expected):
        """Priority is carried into the ticket dict; absent, null and empty load as None."""
        from tests.helpers import write_ticket_file

        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()
        write_ticket_file(hive_dir, "b.pri", title="Priority Ticket", **kwargs)

        pipeline = PipelineEvaluator()
        assert "priority" in pipeline.tickets["b.pri"]
        loaded = pipeline.tickets["b.pri"]["priority"]
        assert loaded == expected
        assert type(loaded) is type(expected)


class TestGetStageType:
    """get_stage_type classifies priority terms as search terms."""

    @pytest.mark.parametrize(
        "term",
        ["priority=1", "priority!=1", "priority<1", "priority<=1", "priority>1", "priority>=1", "priority=none"],
    )
    def test_priority_term_is_search_stage(self, pipeline, term):
        assert pipeline.get_stage_type([term]) == "search"

    def test_priority_with_other_search_terms_is_search_stage(self, pipeline):
        assert pipeline.get_stage_type(["type=bee", "priority>=0"]) == "search"

    @pytest.mark.parametrize("graph_term", ["children", "parent", "up_dependencies", "down_dependencies"])
    def test_priority_mixed_with_graph_term_raises(self, pipeline, graph_term):
        with pytest.raises(ValueError, match="mixed search and graph terms"):
            pipeline.get_stage_type(["priority=1", graph_term])

    @pytest.mark.parametrize("term", ["priority", "priority~1", "priority:2"])
    def test_non_priority_shapes_are_not_search_terms(self, pipeline, term):
        with pytest.raises(ValueError, match="no recognized search or graph terms"):
            pipeline.get_stage_type([term])
