"""
Unit tests for the undertaker MCP tool — archives bee tickets to cemetery/.

PURPOSE:
Tests the _undertaker function which executes queries to find bees, then
moves their directory trees into the hive's cemetery/ directory with
GUID-based renaming.

SCOPE - Tests that belong here:
- Happy path: bee + children archived, guids collected, originals removed
- Non-bee filtering: t1/t2 tickets in results are skipped
- Parameter validation: both params error, neither params error
- Cemetery directory auto-creation and pre-existence
- Skipped archive renames leave no cemetery ticket in the live read cache
- Phase 1 refusal, before anything moves, of a move that would carry or enter another hive
- Phase 1 refusal of a move onto an existing cemetery target, at the check or at the move (no nesting)

SCOPE - Tests that DON'T belong here:
- Query parsing -> test_query_parser.py
- Pipeline execution -> test_pipeline.py
- Selective traversal exclusion -> test_paths.py

RELATED FILES:
- test_pipeline.py: Query pipeline used by undertaker
- test_paths.py: strict ticket discovery used in Phase 1
"""

import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import cache
from src import paths as ticket_paths
from src.config import BeesConfig, HiveConfig
from src.constants import ID_CHARSET
from src.mcp_undertaker import UndertakerScheduler, _undertaker
from src.reader import get_ticket_type, read_ticket
from tests.helpers import break_config_with_trailing_comma, tree_snapshot
from tests.test_constants import INVALID_PRIORITY_TERMS


def _set_invalid_delete_with_dependencies(config_path: Path) -> bytes:
    (
        'Make a global config.json parse but fail validation: a non-boolean '
        'delete_with_dependencies. Returns the new bytes.'
    )
    data = json.loads(config_path.read_text())
    data["delete_with_dependencies"] = "yes"
    config_path.write_text(json.dumps(data))
    return config_path.read_bytes()


def _make_guid(short_id: str) -> str:
    """Build a deterministic 32-char GUID for testing."""
    filler = ID_CHARSET[0]  # "1"
    return (short_id + filler * 32)[:32]


class TestUndertaker:
    """Tests for _undertaker async function."""

    async def test_mixed_matches_use_bounded_hive_walks(self, isolated_bees_env, monkeypatch):
        """b.7mt: locating mixed matches costs one walk, with unchanged archive results."""
        helper = isolated_bees_env
        hive = helper.create_hive("test_hive")
        helper.write_config(child_tiers={"t1": ["Task", "Tasks"]})
        helper.create_ticket(hive, "b.abc", "bee", "Archive", guid=_make_guid("abc"), status="done")
        helper.create_ticket(hive / "b.abc", "t1.abc.aa", "t1", "Cascade", parent="b.abc",
                             guid=_make_guid("abcaa"), status="done")
        helper.create_ticket(hive, "b.def", "bee", "Keep", guid=_make_guid("def"), status="open")
        for suffix in ("aa", "bb", "cc"):
            helper.create_ticket(hive / "b.def", f"t1.def.{suffix}", "t1", "Skip", parent="b.def",
                                 guid=_make_guid("def" + suffix), status="done")
        walks = []
        original = ticket_paths.walk_hive

        def counted_walk(root, *args, **kwargs):
            if Path(root) == hive:
                walks.append(root)
            return original(root, *args, **kwargs)

        monkeypatch.setattr(ticket_paths, "walk_hive", counted_walk)
        result = await _undertaker("test_hive", query_yaml="{stages: [[status=done]]}")

        assert result == {
            "status": "success", "archived_count": 2,
            "archived_guids": [_make_guid("abc"), _make_guid("abcaa")],
            "cascaded": ["t1.abc.aa"], "skipped": ["t1.def.aa", "t1.def.bb", "t1.def.cc"],
        }
        # One query scan and one location scan, independent of the five matched IDs.
        assert len(walks) <= 2

    @pytest.mark.parametrize("missing_bee", [False, True])
    async def test_absent_and_duplicate_match_paths(self, isolated_bees_env, missing_bee):
        """First bee path wins; a surviving duplicate child stays skipped; absent children cascade."""
        helper = isolated_bees_env
        hive = helper.create_hive("test_hive")
        helper.write_config(child_tiers={"t1": ["Task", "Tasks"]})
        for bee in ("b.abc", "b.def"):
            helper.create_ticket(hive, bee, "bee", "Bee", guid=_make_guid(bee[2:]))
        # A second bee and child path survive inside the unselected bee.
        helper.create_ticket(hive / "b.def", "b.abc", "bee", "Duplicate Bee", guid=_make_guid("xyz"))
        for directory in (hive / "b.abc", hive / "b.def"):
            helper.create_ticket(directory, "t1.abc.aa", "t1", "Duplicate child", parent="b.abc",
                                 guid=_make_guid("abcaa"))
        bee_id = "b.zzz" if missing_bee else "b.abc"
        matches = {bee_id, "t1.abc.aa", "t1.zzz.aa"}
        with patch("src.mcp_undertaker.PipelineEvaluator") as evaluator:
            evaluator.return_value.execute_query.return_value = matches
            evaluator.return_value.tickets = {tid: {"hive": "test_hive"} for tid in matches}
            result = await _undertaker("test_hive", query_yaml="{stages: [[type=bee]]}")

        if missing_bee:
            assert result == {
                "status": "error", "error_type": "ticket_not_found",
                "message": "Phase 1 failed: directory for bee 'b.zzz' not found in hive.",
            }
            assert not (hive / "cemetery").exists()
            assert (hive / "b.abc").exists()
        else:
            assert result["archived_count"] == 2
            assert result["cascaded"] == ["t1.zzz.aa"]
            assert result["skipped"] == ["t1.abc.aa"]
            assert not (hive / "b.abc").exists()
        assert (hive / "b.def" / "b.abc" / "b.abc.md").exists()

    async def test_happy_path_archives_bee_and_children(self, isolated_bees_env):
        """Bee with 2 child tasks: all 3 archived, guids collected, originals removed."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config(child_tiers={"t1": ["Task", "Tasks"]})

        bee_guid = _make_guid("abc")
        t1a_guid = _make_guid("defga")
        t1b_guid = _make_guid("hijka")

        helper.create_ticket(hive_dir, "b.abc", "bee", "Parent Bee", guid=bee_guid)
        helper.create_ticket(hive_dir / "b.abc", "t1.def.ga", "t1", "Child A", parent="b.abc", guid=t1a_guid)
        helper.create_ticket(hive_dir / "b.abc", "t1.hij.ka", "t1", "Child B", parent="b.abc", guid=t1b_guid)

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
        )

        assert result["status"] == "success"
        assert result["archived_count"] >= 3
        assert sorted(result["archived_guids"]) == sorted([bee_guid, t1a_guid, t1b_guid])
        assert result["skipped"] == []

        # Original bee directory should be gone
        assert not (hive_dir / "b.abc").exists()

        # Cemetery should exist with renamed content
        cemetery = hive_dir / "cemetery"
        assert cemetery.exists()

        # Verify at least one GUID-renamed .md file exists in cemetery
        all_md = list(cemetery.rglob("*.md"))
        assert len(all_md) >= 3

    async def test_non_bee_in_query_results_skipped(self, isolated_bees_env):
        """Non-bee tickets in query results should be skipped, not archived."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config(child_tiers={"t1": ["Task", "Tasks"]})

        t1_guid = _make_guid("wxyza")
        helper.create_ticket(hive_dir, "t1.wxy.za", "t1", "Orphan Task", guid=t1_guid)

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=t1']",
        )

        assert result["status"] == "success"
        assert result["archived_count"] == 0
        assert result["archived_guids"] == []
        assert "t1.wxy.za" in result["skipped"]

        # Ticket should still exist (not moved)
        assert (hive_dir / "t1.wxy.za" / "t1.wxy.za.md").exists()

    async def test_both_params_error(self, isolated_bees_env):
        """Providing both query_yaml and query_name returns error, nothing archived."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        helper.create_ticket(hive_dir, "b.nop", "bee", "Should Not Move", guid=_make_guid("nop"))

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
            query_name="some_query",
        )

        assert result["status"] == "error"
        assert result["error_type"] == "conflicting_params"
        assert "not both" in result["message"]

        # Ticket should still exist
        assert (hive_dir / "b.nop" / "b.nop.md").exists()

    async def test_neither_param_error(self, isolated_bees_env):
        """Providing neither query_yaml nor query_name returns error."""
        helper = isolated_bees_env
        helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        result = await _undertaker(hive_name="test_hive")

        assert result["status"] == "error"
        assert result["error_type"] == "invalid_query"
        assert "Provide either" in result["message"]

    @pytest.mark.parametrize("hive_state", ["unknown", "empty", "out_of_scope"])
    async def test_missing_hive_error_type(self, isolated_bees_env, hive_state):
        """Regression b.b8w: missing and invisible hives have a typed MCP error."""
        helper = isolated_bees_env
        if hive_state != "empty":
            helper.create_hive("test_hive")
        helper.write_config()
        root = helper.base_path / "outside" if hive_state == "out_of_scope" else helper.base_path
        root.mkdir(exist_ok=True)

        result = await _undertaker(
            hive_name="nosuchhive", query_yaml="{stages: [[type=bee]]}", resolved_root=root,
        )

        assert result["status"] == "error"
        assert result["error_type"] == "hive_not_found"
        if hive_state == "out_of_scope":
            assert str(root) in result["message"]
            assert result["message"].count(f"No scope in {helper.global_bees_dir / 'config.json'} matches") == 1
        elif hive_state == "empty":
            assert result["message"] == "No hives configured"

    @pytest.mark.parametrize("query_yaml", ["[", "{stages: []}"])
    async def test_invalid_query_error_type(self, isolated_bees_env, query_yaml):
        """Malformed YAML and invalid pipeline structures return parse_error."""
        helper = isolated_bees_env
        helper.create_hive("test_hive")
        helper.write_config()

        result = await _undertaker(hive_name="test_hive", query_yaml=query_yaml)

        assert result["status"] == "error"
        assert result["error_type"] == "parse_error"

    @pytest.mark.parametrize(
        "target,kwargs,error_type",
        [
            pytest.param("PipelineEvaluator.execute_query", {"side_effect": RuntimeError("failed")},
                         "execution_error", id="query_execution"),
            pytest.param("iter_ticket_files", {"return_value": iter(())}, "ticket_not_found", id="missing_bee"),
            pytest.param("shutil.move", {"side_effect": OSError("failed")}, "execution_error", id="move"),
        ],
    )
    async def test_operational_error_type(self, isolated_bees_env, target, kwargs, error_type):
        """Failures executing a query or archiving its result remain typed."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive")
        helper.write_config()
        helper.create_ticket(hive_dir, "b.abc", "bee", "Stay Here")

        with patch(f"src.mcp_undertaker.{target}", **kwargs):
            result = await _undertaker(hive_name="test_hive", query_yaml="{stages: [[type=bee]]}")

        assert result["status"] == "error"
        assert result["error_type"] == error_type
        assert (hive_dir / "b.abc" / "b.abc.md").exists()

    async def test_named_query_not_found_returns_distinct_error(self, isolated_bees_env):
        """query_name that resolves to not_found returns query_not_found error_type."""
        helper = isolated_bees_env
        helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        with patch(
            "src.mcp_undertaker.resolve_named_query",
            return_value={"status": "not_found"},
        ):
            result = await _undertaker(
                hive_name="test_hive",
                query_name="missing_query",
            )

        assert result["status"] == "error"
        assert result["error_type"] == "query_not_found"
        assert "missing_query" in result["message"]

    async def test_named_query_out_of_scope_returns_distinct_error(self, isolated_bees_env):
        """query_name that resolves to out_of_scope returns query_out_of_scope error_type."""
        helper = isolated_bees_env
        helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        with patch(
            "src.mcp_undertaker.resolve_named_query",
            return_value={"status": "out_of_scope"},
        ):
            result = await _undertaker(
                hive_name="test_hive",
                query_name="scoped_query",
            )

        assert result["status"] == "error"
        assert result["error_type"] == "query_out_of_scope"
        assert "scoped_query" in result["message"]

    async def test_cemetery_auto_creation(self, isolated_bees_env):
        """Cemetery directory should be created automatically when missing."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        bee_guid = _make_guid("xyz")
        helper.create_ticket(hive_dir, "b.xyz", "bee", "Auto Cemetery", guid=bee_guid)

        assert not (hive_dir / "cemetery").exists()

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
        )

        assert result["status"] == "success"
        assert result["archived_count"] >= 1
        assert (hive_dir / "cemetery").exists()

    async def test_cemetery_already_exists(self, isolated_bees_env):
        """Pre-existing cemetery/ should not cause errors."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        # Pre-create cemetery
        (hive_dir / "cemetery").mkdir()

        bee_guid = _make_guid("rst")
        helper.create_ticket(hive_dir, "b.rst", "bee", "Existing Cemetery", guid=bee_guid)

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
        )

        assert result["status"] == "success"
        assert result["archived_count"] >= 1
        assert bee_guid in result["archived_guids"]


    async def test_cascaded_children_not_in_skipped(self, isolated_bees_env):
        """Bug b.pv5: children cascade-moved with parent should appear in 'cascaded', not 'skipped'."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config(
            child_tiers={"t1": ["Task", "Tasks"]},
            status_values=["pupa", "larva", "finished"],
        )

        bee_guid = _make_guid("par")
        t1a_guid = _make_guid("ch1aa")
        t1b_guid = _make_guid("ch2aa")

        helper.create_ticket(
            hive_dir, "b.par", "bee", "Parent Bee",
            guid=bee_guid, status="finished",
        )
        helper.create_ticket(
            hive_dir / "b.par", "t1.ch1.aa", "t1", "Child A",
            parent="b.par", guid=t1a_guid, status="finished",
        )
        helper.create_ticket(
            hive_dir / "b.par", "t1.ch2.aa", "t1", "Child B",
            parent="b.par", guid=t1b_guid, status="pupa",
        )

        # Query matches parent and child A (both finished), but NOT child B (pupa).
        # However child B lives inside b.par/ and will be cascade-moved.
        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['status=finished']",
        )

        assert result["status"] == "success"
        # Parent bee was directly archived
        assert bee_guid in result["archived_guids"]
        # Child A (t1.ch1.aa) was in query results as non-bee, but was cascade-moved
        assert "t1.ch1.aa" not in result["skipped"], (
            "Cascade-moved children must not appear in 'skipped'"
        )
        assert "t1.ch1.aa" in result["cascaded"]
        # Child B was NOT in query results at all — it was cascade-moved silently
        # (it doesn't appear in skipped, cascaded, or anywhere — that's expected)
        assert "t1.ch2.aa" not in result["skipped"]
        # The children no longer exist in the live hive
        assert not (hive_dir / "b.par" / "t1.ch1.aa").exists()
        assert not (hive_dir / "b.par" / "t1.ch2.aa").exists()
        assert not (hive_dir / "b.par").exists()

    async def test_cascaded_key_always_present(self, isolated_bees_env):
        """The 'cascaded' key should be present in all success responses."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        bee_guid = _make_guid("solo")
        helper.create_ticket(hive_dir, "b.sol", "bee", "Solo Bee", guid=bee_guid)

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
        )

        assert result["status"] == "success"
        assert "cascaded" in result
        assert result["cascaded"] == []

    async def test_orphan_non_bee_still_skipped(self, isolated_bees_env):
        """Non-bee tickets NOT inside a moved bee dir remain in 'skipped' (not cascaded)."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config(
            child_tiers={"t1": ["Task", "Tasks"]},
            status_values=["finished"],
        )

        bee_guid = _make_guid("abc")
        t1_guid = _make_guid("orpha")

        helper.create_ticket(hive_dir, "b.abc", "bee", "Some Bee", guid=bee_guid, status="finished")
        # Orphan t1 at hive root — not inside b.abc/
        helper.create_ticket(hive_dir, "t1.orp.ha", "t1", "Orphan Task", guid=t1_guid, status="finished")

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['status=finished']",
        )

        assert result["status"] == "success"
        # Orphan t1 should be in skipped (it still exists, wasn't cascade-moved)
        assert "t1.orp.ha" in result["skipped"]
        assert "t1.orp.ha" not in result["cascaded"]
        # Orphan ticket should still exist
        assert (hive_dir / "t1.orp.ha" / "t1.orp.ha.md").exists()

    @pytest.mark.parametrize("rename_skip", ["blocked_destination", "no_guid"])
    async def test_skipped_archive_rename_does_not_cache_ticket(self, isolated_bees_env, rename_skip):
        """Bug b.eir: a skipped rename must not expose an archived bee to ID-only reads."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config(status_values=["finished"])

        bee_guid = _make_guid("abc") if rename_skip == "blocked_destination" else ""
        helper.create_ticket(hive_dir, "b.abc", "bee", "Finished Bee", guid=bee_guid, status="finished")
        if rename_skip == "blocked_destination":
            (hive_dir / "b.abc" / f"b.{bee_guid}.md").mkdir()

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['status=finished']",
        )

        assert result["status"] == "success"
        assert result["archived_count"] == 1
        assert result["archived_guids"] == ([bee_guid] if bee_guid else [])
        assert not (hive_dir / "b.abc").exists()
        assert (hive_dir / "cemetery" / "b.abc" / "b.abc.md").is_file()

        # Keep the same process and cache state left by the undertaker.
        with pytest.raises(FileNotFoundError):
            read_ticket("b.abc")
        assert get_ticket_type("b.abc") is None
        assert cache.get("b.abc") is None

    async def test_phase2_uses_read_ticket_not_direct_parse(self, isolated_bees_env):
        """Phase 2 calls read_ticket() with file_path into cemetery; _read_guid is gone."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        bee_guid = _make_guid("abc")
        helper.create_ticket(hive_dir, "b.abc", "bee", "Test Bee", guid=bee_guid)

        mock_ticket = MagicMock()
        mock_ticket.guid = bee_guid

        with patch("src.mcp_undertaker.read_ticket", return_value=mock_ticket) as mock_read:
            result = await _undertaker(
                hive_name="test_hive",
                query_yaml="stages:\n- ['type=bee']",
            )

        assert result["status"] == "success"
        assert mock_read.called
        call_kwargs = mock_read.call_args.kwargs
        assert "file_path" in call_kwargs
        assert "cemetery" in str(call_kwargs["file_path"])

    async def test_phase2_skips_ticket_when_read_ticket_raises(self, isolated_bees_env):
        """When read_ticket raises in Phase 2, the bee is still archived but guid rename is skipped."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        bee_guid = _make_guid("abc")
        helper.create_ticket(hive_dir, "b.abc", "bee", "Test Bee", guid=bee_guid)

        with patch("src.mcp_undertaker.read_ticket", side_effect=Exception("parse error")):
            result = await _undertaker(
                hive_name="test_hive",
                query_yaml="stages:\n- ['type=bee']",
            )

        assert result["status"] == "success"
        assert result["archived_guids"] == []

    @pytest.mark.parametrize(
        "nested_root",
        [
            pytest.param("b.nst/Inner", id="bee_dir_holds_hive"),
            pytest.param("cemetery", id="cemetery_is_hive"),
            pytest.param("cemetery/b.nst", id="target_is_hive"),
            pytest.param("cemetery/b.nst/Inner", id="target_holds_hive"),
        ],
    )
    async def test_phase1_refuses_move_carrying_or_entering_nested_hive(self, isolated_bees_env, nested_root):
        """When a bee's dir holds another hive, or its cemetery target is, lies in or holds one, the run fails
        naming that hive and nothing is created or moved, not even the bee checked first (b.xvo)."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        helper.create_ticket(hive_dir, "b.aaa", "bee", "Checked First", guid=_make_guid("aaa"))
        helper.create_ticket(hive_dir, "b.nst", "bee", "Blocked Bee", guid=_make_guid("nst"))
        (hive_dir / nested_root / ".hive").mkdir(parents=True)
        helper.create_ticket(hive_dir / nested_root, "b.inn", "bee", "Nested Hive Bee", guid=_make_guid("inn"))
        tree_before = tree_snapshot(hive_dir)

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
        )

        assert result["status"] == "error"
        assert result["error_type"] == "execution_error"
        assert f"rooted at {hive_dir / nested_root}" in result["message"]
        assert tree_snapshot(hive_dir) == tree_before

    @pytest.mark.parametrize("target_kind", ["archived_bee", "file", "dangling_symlink"])
    async def test_phase1_refuses_existing_cemetery_target(self, isolated_bees_env, target_kind):
        """When a bee's cemetery target already exists (an earlier archived bee that kept the same plain ID name, a
        file, or a dangling symlink), the run fails naming it and nothing is created or moved, not even the bee
        checked first (b.nfj)."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        helper.create_ticket(hive_dir, "b.aaa", "bee", "Checked First", guid=_make_guid("aaa"))
        helper.create_ticket(hive_dir, "b.abc", "bee", "Reused ID", guid=_make_guid("abc"))
        target = hive_dir / "cemetery" / "b.abc"
        target.parent.mkdir()
        if target_kind == "archived_bee":
            helper.create_ticket(target.parent, "b.abc", "bee", "Earlier Archived Bee", guid=_make_guid("abc9"))
        elif target_kind == "file":
            target.write_text("not a bee")
        else:
            target.symlink_to(hive_dir / "missing")
        tree_before = tree_snapshot(hive_dir)

        result = await _undertaker(
            hive_name="test_hive",
            query_yaml="stages:\n- ['type=bee']",
        )

        assert result["status"] == "error"
        assert result["error_type"] == "execution_error"
        assert f"{target} already exists" in result["message"]
        assert tree_snapshot(hive_dir) == tree_before

    async def test_phase1_refuses_move_onto_target_created_after_check(self, isolated_bees_env):
        """A cemetery target that appears after the phase 1 check (another run) is refused at that bee's move: the
        bee stays in the hive and is not nested inside the target (b.nfj)."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        helper.create_ticket(hive_dir, "b.aaa", "bee", "Moved First", guid=_make_guid("aaa"))
        helper.create_ticket(hive_dir, "b.abc", "bee", "Reused ID", guid=_make_guid("abc"))
        target = hive_dir / "cemetery" / "b.abc"
        real_move = shutil.move

        def move_then_create_target(src, dst):
            real_move(src, dst)
            if Path(dst).name == "b.aaa":
                helper.create_ticket(target.parent, "b.abc", "bee", "Other Run's Bee", guid=_make_guid("abc9"))

        with patch("src.mcp_undertaker.shutil.move", side_effect=move_then_create_target):
            result = await _undertaker(
                hive_name="test_hive",
                query_yaml="stages:\n- ['type=bee']",
            )

        assert result["status"] == "error"
        assert result["error_type"] == "execution_error"
        assert f"{target} already exists" in result["message"]
        assert (hive_dir / "b.abc" / "b.abc.md").exists()
        assert not (target / "b.abc").exists()

    async def test_reused_id_archives_beside_earlier_bee_renamed_to_guid(self, isolated_bees_env):
        """A bee reusing the ID of an earlier bee that was archived and renamed to its guid is archived under its
        own guid name, and the earlier bee is left as it was (b.nfj)."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()
        query_yaml = "stages:\n- ['type=bee']"
        new_guid = _make_guid("abc9")

        helper.create_ticket(hive_dir, "b.abc", "bee", "Earlier Bee", guid=_make_guid("abc"))
        assert (await _undertaker(hive_name="test_hive", query_yaml=query_yaml))["status"] == "success"
        cemetery_before = tree_snapshot(hive_dir / "cemetery")
        helper.create_ticket(hive_dir, "b.abc", "bee", "Reused ID", guid=new_guid)

        result = await _undertaker(hive_name="test_hive", query_yaml=query_yaml)

        assert result["status"] == "success"
        assert result["archived_guids"] == [new_guid]
        assert (hive_dir / "cemetery" / f"b.{new_guid}" / f"b.{new_guid}.md").exists()
        assert cemetery_before.items() <= tree_snapshot(hive_dir / "cemetery").items()

    async def test_phase2_leaves_nested_hive_tickets_unrenamed(self, isolated_bees_env):
        """Tickets of a hive that appears in a bee's dir after the phase 1 check keep their names and are not
        counted (b.x6n)."""
        helper = isolated_bees_env
        hive_dir = helper.create_hive("test_hive", "Test Hive")
        helper.write_config()

        bee_guid = _make_guid("abc")
        helper.create_ticket(hive_dir, "b.abc", "bee", "Test Bee", guid=bee_guid)
        real_move = shutil.move

        def move_then_nest_hive(src, dst):
            real_move(src, dst)
            nested_root = Path(dst) / "Inner"
            (nested_root / ".hive").mkdir(parents=True)
            helper.create_ticket(nested_root, "b.nnn", "bee", "Nested Hive Bee", guid=_make_guid("nnn"))

        with patch("src.mcp_undertaker.shutil.move", side_effect=move_then_nest_hive):
            result = await _undertaker(
                hive_name="test_hive",
                query_yaml="stages:\n- ['type=bee']",
            )

        assert result["archived_count"] == 1
        assert result["archived_guids"] == [bee_guid]
        assert (hive_dir / "cemetery" / f"b.{bee_guid}" / "Inner" / "b.nnn" / "b.nnn.md").exists()


class TestUndertakerScheduler:
    """Tests for UndertakerScheduler._fire()."""

    def test_fire_skips_hive_no_longer_in_config(self, tmp_path):
        """_fire() skips archiving when the hive is absent from fresh config (bug b.Qo6)."""
        hive_dir = tmp_path / "test_hive"
        hive_dir.mkdir()

        hive_cfg = HiveConfig(
            path=str(hive_dir),
            display_name="Test Hive",
            created_at="2024-01-01T00:00:00Z",
            undertaker_schedule_seconds=3600,
            undertaker_schedule_query_yaml="- ['status=finished']",
        )
        bees_config = BeesConfig(hives={"test_hive": hive_cfg})
        scheduler = UndertakerScheduler(bees_config, tmp_path)

        # Simulate hive removed from config (e.g. hive deregistered after scheduler started)
        empty_config = BeesConfig(hives={})
        sched = scheduler._schedules[0]

        with patch("src.mcp_undertaker.load_bees_config", return_value=empty_config), \
             patch("src.mcp_undertaker._undertaker_core") as mock_core:
            scheduler._fire(sched)  # must not raise

        mock_core.assert_not_called()

    def test_fire_regenerates_index_after_successful_archival(self, tmp_path):
        """_fire() calls generate_index for the hive after a successful undertaker run."""
        hive_dir = tmp_path / "test_hive"
        hive_dir.mkdir()

        hive_cfg = HiveConfig(
            path=str(hive_dir),
            display_name="Test Hive",
            created_at="2024-01-01T00:00:00Z",
            undertaker_schedule_seconds=3600,
            undertaker_schedule_query_yaml="- ['status=finished']",
        )
        bees_config = BeesConfig(hives={"test_hive": hive_cfg})
        scheduler = UndertakerScheduler(bees_config, tmp_path)
        sched = scheduler._schedules[0]

        success_result = {"status": "success", "archived_count": 2, "archived_guids": ["g1", "g2"], "skipped": []}

        with patch("src.mcp_undertaker.load_bees_config", return_value=bees_config), \
             patch("src.mcp_undertaker._undertaker_core", return_value=success_result), \
             patch("src.mcp_undertaker.generate_index") as mock_idx:
            scheduler._fire(sched)

        mock_idx.assert_called_once_with(hive_name="test_hive")

    def test_fire_skips_index_on_failed_archival(self, tmp_path):
        """_fire() does not call generate_index when the undertaker run fails."""
        hive_dir = tmp_path / "test_hive"
        hive_dir.mkdir()

        hive_cfg = HiveConfig(
            path=str(hive_dir),
            display_name="Test Hive",
            created_at="2024-01-01T00:00:00Z",
            undertaker_schedule_seconds=3600,
            undertaker_schedule_query_yaml="- ['status=finished']",
        )
        bees_config = BeesConfig(hives={"test_hive": hive_cfg})
        scheduler = UndertakerScheduler(bees_config, tmp_path)
        sched = scheduler._schedules[0]

        error_result = {"status": "error", "message": "query failed"}

        with patch("src.mcp_undertaker.load_bees_config", return_value=bees_config), \
             patch("src.mcp_undertaker._undertaker_core", return_value=error_result), \
             patch("src.mcp_undertaker.generate_index") as mock_idx:
            scheduler._fire(sched)

        mock_idx.assert_not_called()

    def test_fire_continues_if_index_regeneration_fails(self, tmp_path):
        """_fire() logs a warning but doesn't raise if generate_index throws."""
        hive_dir = tmp_path / "test_hive"
        hive_dir.mkdir()

        hive_cfg = HiveConfig(
            path=str(hive_dir),
            display_name="Test Hive",
            created_at="2024-01-01T00:00:00Z",
            undertaker_schedule_seconds=3600,
            undertaker_schedule_query_yaml="- ['status=finished']",
            undertaker_schedule_log_path=str(tmp_path / "ut.log"),
        )
        bees_config = BeesConfig(hives={"test_hive": hive_cfg})
        scheduler = UndertakerScheduler(bees_config, tmp_path)
        sched = scheduler._schedules[0]

        success_result = {"status": "success", "archived_count": 1, "archived_guids": ["g1"], "skipped": []}

        with patch("src.mcp_undertaker.load_bees_config", return_value=bees_config), \
             patch("src.mcp_undertaker._undertaker_core", return_value=success_result), \
             patch("src.mcp_undertaker.generate_index", side_effect=RuntimeError("disk full")):
            scheduler._fire(sched)  # must not raise

        # Log file should still have been written (index failure doesn't block logging)
        log_content = (tmp_path / "ut.log").read_text()
        assert "archived=1" in log_content


    @pytest.mark.parametrize(
        "damage,logged",
        [
            pytest.param(break_config_with_trailing_comma, "Malformed JSON", id="malformed_json"),
            pytest.param(
                _set_invalid_delete_with_dependencies,
                "delete_with_dependencies must be a boolean",
                id="invalid_setting_value_error",
            ),
        ],
    )
    def test_fire_skips_run_on_unloadable_config_and_resumes_when_fixed(
        self, isolated_bees_env, mock_global_bees_dir, caplog, damage, logged
    ):
        """b.cyd: a config that cannot be loaded (ConfigLoadError, or any other ValueError such as an invalid setting)
        is logged and skips the run (the scheduler thread must survive); fixing it resumes."""
        from src.config import load_bees_config
        from src.repo_context import repo_root_context

        env = isolated_bees_env
        env.create_hive("test_hive", "Test Hive")
        env.hives["test_hive"]["undertaker_schedule"] = {
            "interval_seconds": 3600,
            "query_yaml": "stages:\n- [type=bee]",
            "log_path": str(env.base_path / "undertaker.log"),
        }
        env.write_config()
        with repo_root_context(env.base_path):
            scheduler = UndertakerScheduler(load_bees_config(), env.base_path)
        config_path = mock_global_bees_dir / "config.json"
        good = config_path.read_bytes()
        damaged = damage(config_path)
        before = tree_snapshot(env.base_path)

        scheduler._fire(scheduler._schedules[0])  # must not raise

        assert tree_snapshot(env.base_path) == before
        assert config_path.read_bytes() == damaged
        assert not (env.base_path / "undertaker.log").exists()
        assert logged in caplog.text

        config_path.write_bytes(good)
        scheduler._fire(scheduler._schedules[0])

        assert "status=success" in (env.base_path / "undertaker.log").read_text()


class TestUndertakerPriorityTerms:
    """Priority terms in manual and scheduled undertaker runs (fixture: priority_tickets)."""

    @staticmethod
    def _live_bees(hive_dir, priority_tickets):
        return {tid for tid in priority_tickets if tid.startswith("b.") and (hive_dir / tid).exists()}

    @pytest.mark.parametrize(
        "term,predicate",
        [
            pytest.param("priority<=0", lambda p: p <= 0, id="le"),
            pytest.param("priority=2", lambda p: p == 2, id="eq"),
            pytest.param("priority!=0", lambda p: p != 0, id="ne_keeps_unset"),
        ],
    )
    async def test_manual_run_archives_only_matching_bees(self, priority_tickets, isolated_bees_env, term, predicate):
        """type=bee plus a priority term archives exactly the matching bees; unset bees are never matched."""
        hive_dir = isolated_bees_env.base_path / "test_hive"
        expected = {
            tid for tid, p in priority_tickets.items() if tid.startswith("b.") and p is not None and predicate(p)
        }
        assert expected  # the case is not vacuous

        result = await _undertaker(hive_name="test_hive", query_yaml=f"stages:\n- [type=bee, '{term}']")

        assert result["status"] == "success"
        bees = {tid for tid in priority_tickets if tid.startswith("b.")}
        assert self._live_bees(hive_dir, priority_tickets) == bees - expected
        assert len(result["archived_guids"]) == 2 * len(expected)  # each bee plus its t1 child

    async def test_manual_run_priority_none_archives_unset_bees(self, priority_tickets, isolated_bees_env):
        """priority=none archives the unset bees (including the tagged one) and leaves prioritised bees."""
        hive_dir = isolated_bees_env.base_path / "test_hive"

        result = await _undertaker(hive_name="test_hive", query_yaml="stages:\n- [type=bee, 'priority=none']")

        assert result["status"] == "success"
        unset_bees = {tid for tid, p in priority_tickets.items() if tid.startswith("b.") and p is None}
        assert self._live_bees(hive_dir, priority_tickets) == {
            tid for tid in priority_tickets if tid.startswith("b.")
        } - unset_bees

    async def test_manual_run_t1_priority_match_is_skipped_not_archived(self, priority_tickets, isolated_bees_env):
        """A priority term matching only a t1 archives no bee and reports the t1 as skipped."""
        hive_dir = isolated_bees_env.base_path / "test_hive"
        before = tree_snapshot(hive_dir)

        result = await _undertaker(hive_name="test_hive", query_yaml="stages:\n- [type=t1, 'priority=-1']")

        assert result["status"] == "success"
        assert result["archived_count"] == 0
        assert result["skipped"] == [tid for tid, p in priority_tickets.items() if tid.startswith("t1.") and p == -1]
        assert tree_snapshot(hive_dir) == before

    async def test_named_query_with_priority_term(self, priority_tickets, isolated_bees_env):
        """A saved named query with a priority term drives the archive."""
        from src.mcp_query_ops import _add_named_query

        env = isolated_bees_env
        _add_named_query("old_low", "stages:\n- [type=bee, 'priority<0']", scope="global", resolved_root=env.base_path)

        result = await _undertaker(hive_name="test_hive", query_name="old_low")

        assert result["status"] == "success"
        low = {tid for tid, p in priority_tickets.items() if tid.startswith("b.") and p is not None and p < 0}
        bees = {tid for tid in priority_tickets if tid.startswith("b.")}
        assert self._live_bees(env.base_path / "test_hive", priority_tickets) == bees - low

    @pytest.mark.parametrize(
        "term",
        [INVALID_PRIORITY_TERMS["float_value"], INVALID_PRIORITY_TERMS["ne_none"]],
        ids=["float_value", "ne_none"],
    )
    async def test_invalid_term_errors_and_archives_nothing(self, priority_tickets, isolated_bees_env, term):
        """A malformed priority term returns an error and moves nothing."""
        hive_dir = isolated_bees_env.base_path / "test_hive"
        before = tree_snapshot(hive_dir)

        result = await _undertaker(hive_name="test_hive", query_yaml=f"stages:\n- [type=bee, '{term}']")

        assert result["status"] == "error"
        assert result["message"].startswith("Query error:")
        assert tree_snapshot(hive_dir) == before
        assert not (hive_dir / "cemetery").exists()

    def test_scheduled_run_archives_only_matching_bees(self, priority_tickets, isolated_bees_env):
        """A scheduled run with a priority term archives exactly the matching bees."""
        from src.config import load_bees_config
        from src.repo_context import repo_root_context

        env = isolated_bees_env
        hive_dir = env.base_path / "test_hive"
        env.hives["test_hive"]["undertaker_schedule"] = {
            "interval_seconds": 3600,
            "query_yaml": "stages:\n- [type=bee, 'priority>=1']",
            "log_path": str(env.base_path / "undertaker.log"),
        }
        env.write_config(child_tiers={"t1": ["Task", "Tasks"]})
        with repo_root_context(env.base_path):
            scheduler = UndertakerScheduler(load_bees_config(), env.base_path)

        scheduler._fire(scheduler._schedules[0])

        high = {tid for tid, p in priority_tickets.items() if tid.startswith("b.") and p is not None and p >= 1}
        bees = {tid for tid in priority_tickets if tid.startswith("b.")}
        assert self._live_bees(hive_dir, priority_tickets) == bees - high
        assert "status=success" in (env.base_path / "undertaker.log").read_text()

    def test_scheduled_run_invalid_term_logs_error_and_archives_nothing(self, priority_tickets, isolated_bees_env):
        """A scheduled run with a malformed priority term logs an error and moves nothing."""
        from src.config import load_bees_config
        from src.repo_context import repo_root_context

        env = isolated_bees_env
        hive_dir = env.base_path / "test_hive"
        env.hives["test_hive"]["undertaker_schedule"] = {
            "interval_seconds": 3600,
            "query_yaml": "stages:\n- [type=bee, 'priority=1.5']",
            "log_path": str(env.base_path / "undertaker.log"),
        }
        env.write_config(child_tiers={"t1": ["Task", "Tasks"]})
        with repo_root_context(env.base_path):
            scheduler = UndertakerScheduler(load_bees_config(), env.base_path)
        before = tree_snapshot(hive_dir)

        scheduler._fire(scheduler._schedules[0])

        assert tree_snapshot(hive_dir) == before
        assert "status=error" in (env.base_path / "undertaker.log").read_text()
