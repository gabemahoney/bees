"""Cemetery file discovery: rename layouts, pruning, directory links and failures.

Lookup matching/messages belong in test_archive_hints.py; ordinary hive walkers
and the optional onerror contract belong in test_paths.py.
"""

import os
from pathlib import Path

import pytest

from src.constants import GUID_LENGTH
from src.paths import iter_archive_ticket_files
from tests.conftest import write_multi_scope_config, write_scoped_config
from tests.helpers import write_ticket_file


def archive_file(root, ticket_id, layout="short"):
    """Write a real ticket, then apply a complete, partial or skipped archive rename."""
    tier, short = ticket_id.split(".", 1)
    guid = short.replace(".", "").ljust(GUID_LENGTH, "x")
    path = write_ticket_file(root, ticket_id, type="bee" if tier == "b" else tier, guid=guid)
    long_name = f"{tier}.{guid}"
    if layout != "short":
        path = path.rename(path.with_name(f"{long_name}.md"))
    if layout == "long":
        directory = path.parent.rename(path.parent.with_name(long_name))
        path = directory / path.name
    return path


@pytest.mark.parametrize("ticket_id", ["b.abc", "t1.abc.de"], ids=["bee", "child"])
@pytest.mark.parametrize("layout", ["short", "partial", "long"], ids=["skipped", "file_only", "fully_renamed"])
@pytest.mark.parametrize("parent_renamed", [False, True], ids=["short_parent", "long_parent"])
def test_archive_rename_layouts(tmp_path, ticket_id, layout, parent_renamed):
    cemetery = tmp_path / "cemetery"
    parent = archive_file(cemetery, "b.pqr", "long" if parent_renamed else "short")
    path = archive_file(parent.parent, ticket_id, layout)
    # Discovery uses listed names, even if the file cannot be parsed as a ticket.
    path.write_text("not frontmatter")

    assert set(iter_archive_ticket_files(cemetery)) == {parent, path}


@pytest.mark.parametrize("ticket_id", ["b.abc", "t1.abc.de"], ids=["bee", "child"])
def test_partial_rename_rejects_unrelated_files(tmp_path, ticket_id):
    cemetery = tmp_path / "cemetery"
    valid = archive_file(cemetery, ticket_id, "partial")
    tier, guid = valid.stem.split(".", 1)
    other_tier = "t2" if tier == "t1" else "t1"
    for name in (
        f"{other_tier}.{guid}.md",             # right GUID, wrong tier
        f"{tier}.{'z' * GUID_LENGTH}.md",      # wrong short-ID prefix
        f"{tier}.{guid}.txt",                 # wrong extension
        "b.xyz.md", "index.md",              # unrelated short name / ordinary file
    ):
        valid.with_name(name).write_text("ignored")
    renamed = archive_file(cemetery, "b.xyz", "long")
    renamed.with_name("b.xyz.md").write_text("short file in a renamed directory")
    renamed.with_name(f"b.{'xyz'.ljust(GUID_LENGTH, 'y')}.md").write_text("different long name")

    assert set(iter_archive_ticket_files(cemetery)) == {valid, renamed}


def test_non_ticket_subtrees_pruned_and_md_directories_entered(tmp_path):
    cemetery = tmp_path / "cemetery"
    parent = archive_file(cemetery, "b.abc")
    child = archive_file(parent.parent, "t1.abc.md")
    for excluded in (".hidden", "artifacts", "foreign", "cemetery", "eggs"):
        archive_file(cemetery / excluded, "b.xyz")
        archive_file(parent.parent / excluded, "b.xyz", "long")
    (cemetery / "b.xyz.md").write_text("loose file outside a ticket directory")

    found = set(iter_archive_ticket_files(cemetery))
    assert found == {parent, child}
    assert all(path.is_file() for path in found)
    assert child.parent.name == "t1.abc.md"


@pytest.mark.parametrize("boundary", ["marker", "registered", "registered_other_scope"])
def test_nested_hives_are_pruned(tmp_path, mock_global_bees_dir, boundary):
    hive = tmp_path / "outer"
    cemetery = hive / "cemetery"
    own = archive_file(cemetery, "b.abc")
    nested = own.parent / "t1.abc.de"
    hidden = archive_file(nested, "b.xyz", "long")
    hives = {"outer": {"path": str(hive), "display_name": "Outer"}}
    registration = {"nested": {"path": str(nested), "display_name": "Nested"}}
    if boundary == "marker":
        (nested / ".hive").mkdir()
        write_scoped_config(mock_global_bees_dir, tmp_path, {"hives": hives})
    elif boundary == "registered":
        write_scoped_config(mock_global_bees_dir, tmp_path, {"hives": {**hives, **registration}})
    else:
        write_multi_scope_config(
            mock_global_bees_dir,
            {str(tmp_path): {"hives": hives}, "/elsewhere/**": {"hives": registration}},
        )

    assert list(iter_archive_ticket_files(cemetery)) == [own]
    assert hidden.is_file()


def test_descendant_directory_symlink_is_not_followed(tmp_path):
    cemetery = tmp_path / "cemetery"
    own = archive_file(cemetery, "b.abc")
    foreign = archive_file(tmp_path / "foreign", "b.xyz")
    (cemetery / foreign.parent.name).symlink_to(foreign.parent, target_is_directory=True)

    assert list(iter_archive_ticket_files(cemetery)) == [own]
    assert foreign.is_file()


def test_enumeration_failure_propagates_after_a_file_was_yielded(tmp_path, monkeypatch):
    cemetery = tmp_path / "cemetery"
    first = archive_file(cemetery, "b.abc")
    unreadable = archive_file(cemetery, "b.xyz").parent
    real_scandir = os.scandir
    error = PermissionError("injected cemetery enumeration failure")

    def scandir(path):
        if Path(path) == unreadable:
            raise error
        return real_scandir(path)

    monkeypatch.setattr("src.paths.os.scandir", scandir)
    files = iter_archive_ticket_files(cemetery)
    assert next(files) == first
    with pytest.raises(PermissionError) as caught:
        list(files)
    assert caught.value is error
