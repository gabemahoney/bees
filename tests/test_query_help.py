"""Tests that the query help on every surface is enough to write a working query (b.37f, GH#28).

PURPOSE:
  A caller learns the query language from `bees execute-freeform-query -h`,
  `bees add-named-query -h`, `bees sting` or the MCP execute_freeform_query and
  add_named_query tool descriptions. Each must document the "report" key and its
  fields, and its examples must work as written, typed into a shell.

SCOPE - Tests that belong here:
  - Each surface documents "report", lists exactly VALID_REPORT_FIELDS as
    reportable and NON_REPORTABLE_FIELDS as not reportable (read with show-ticket),
    shows both example queries from query_parser, and has no literal backslash-n
  - Each surface contains the PRIORITY_TERMS_HELP reference and lists priority as reportable
  - Every query example in the rendered CLI help and sting output, tokenized as a
    shell would, is one --query-yaml argument and runs against a test hive
  - The double-quoted regex term with doubled backslashes in the CLI and MCP
    execute_freeform_query help matches literal brackets when used as written
  - Multi-ID examples on CLI, sting, MCP tool descriptions and private MCP help references
    select two tickets and exclude a third
  - Single-ticket field reports and caller-chosen body-excerpt examples across help and docs run on real fixtures
  - The undertaker query examples (MCP tool description, module docstring) parse

SCOPE - Tests that DON'T belong here:
  - Query parsing and report validation -> test_query_parser.py
  - Query execution and report projection -> test_query_tools.py
  - Sting scope and MCP detection -> test_cli_sting.py
"""

import asyncio
import json
import re
import shlex
from pathlib import Path

import pytest
import yaml

from src import mcp_undertaker
from src.mcp_help import _help
from src.mcp_server import mcp
from src.query_parser import (
    NON_REPORTABLE_FIELDS,
    PRIORITY_TERMS_HELP,
    QUERY_YAML_EXAMPLE,
    REPORT_QUERY_YAML_EXAMPLE,
    VALID_REPORT_FIELDS,
    QueryParser,
)
from tests.helpers import write_ticket_file

CLI_SURFACES = ["execute-freeform-query", "add-named-query", "sting"]
MCP_SURFACES = ["mcp:execute_freeform_query", "mcp:add_named_query"]


@pytest.fixture
def query_env(isolated_bees_env, tmp_path, monkeypatch):
    """Scoped test hive with t1 children and an empty home, so `bees sting` prints its reference."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    hive = isolated_bees_env.create_hive("test")
    isolated_bees_env.write_config(child_tiers={"t1": ["Task", "Tasks"]})
    return hive


@pytest.fixture
def pupa_tickets(cli_runner, query_env):
    """Pupa bee with one child, plus an open bee the help examples filter out; returns all three IDs."""
    create = ["create-ticket", "--hive", "test", "--ticket-type"]
    bee_id = _run(cli_runner, create + ["bee", "--title", "Pupa Bee", "--status", "pupa"])["ticket_id"]
    child_id = _run(cli_runner, create + ["t1", "--title", "Child Task", "--parent", bee_id])["ticket_id"]
    other_id = _run(cli_runner, create + ["bee", "--title", "Open Bee"])["ticket_id"]
    return bee_id, child_id, other_id


def _run(cli_runner, argv):
    """Run a bees command; assert it succeeded and return its JSON result."""
    stdout, exit_code = cli_runner(argv)
    assert exit_code == 0, f"{argv} failed: {stdout}"
    return json.loads(stdout)


def _surface_text(cli_runner, surface):
    """Return public help text or a private mcp_help module reference."""
    if surface.startswith("doc:"):
        return (Path(__file__).resolve().parents[1] / surface.removeprefix("doc:")).read_text()
    if surface == "module:show-ticket":
        command = next(command for command in _help()["commands"] if command["name"] == "show_ticket")
        return command["description"] + " " + " ".join(p["description"] for p in command["parameters"])
    if surface == "module:help-concepts":
        return _help()["concepts"]
    if surface == "module:help-description":
        return _help.__doc__
    if surface.startswith("mcp:"):
        return asyncio.run(mcp.get_tool(surface.removeprefix("mcp:"))).description
    stdout, exit_code = cli_runner(["sting"] if surface == "sting" else [surface, "--help"])
    assert exit_code == 0
    return stdout


def _listed_fields(text, label):
    """Return the set of comma-separated field names that follow `label` in text."""
    match = re.search(re.escape(label) + r"\s*([a-z_]+(?:,\s*[a-z_]+)*)", text)
    assert match, f"{label!r} not found in:\n{text}"
    return set(re.split(r",\s*", match.group(1)))


def _example_commands(text, surface):
    """Argv lists (without "bees") for every query example in the help, tokenized as a shell would."""
    lines = text.splitlines()
    commands = [shlex.split(line)[1:] for line in lines if line.strip().startswith("bees ") and "--query-yaml" in line]
    # Examples in the --query-yaml option help: from that option's line to the next option's line
    start = next((i for i, line in enumerate(lines) if line.startswith("  --query-yaml")), len(lines))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("  -")), len(lines))
    option_help = " ".join(" ".join(lines[start:end]).split())
    quoted_queries = [q for q in re.findall(r"'[^']*'|\"[^\"]*\"", option_help) if "stages:" in q]
    for n, quoted in enumerate(quoted_queries):
        (query_yaml,) = shlex.split(quoted)
        name_args = ["--query-name", f"option-example-{n}"] if surface == "add-named-query" else []
        commands.append([surface, "--query-yaml", query_yaml] + name_args)
    return commands


@pytest.mark.parametrize("surface", CLI_SURFACES + MCP_SURFACES)
def test_help_documents_report_fields_and_examples(cli_runner, query_env, surface):
    """Each surface documents report, its accepted and rejected fields, and both one-line examples."""
    raw = _surface_text(cli_runner, surface)
    text = " ".join(raw.split())

    assert re.search(r"\breport\b", text)
    assert _listed_fields(text, "Reportable fields:") == VALID_REPORT_FIELDS
    assert _listed_fields(text, "Not reportable:") == NON_REPORTABLE_FIELDS
    assert re.search(r"Not reportable:.{0,100}?show[-_]ticket", text), "not-reportable fields must point to show-ticket"
    assert QUERY_YAML_EXAMPLE in text
    assert REPORT_QUERY_YAML_EXAMPLE in text
    assert "\\n" not in raw, "a literal backslash-n is not a newline when typed into a shell"


@pytest.mark.parametrize("surface", CLI_SURFACES + MCP_SURFACES)
def test_help_documents_priority_terms_and_reportable_priority(cli_runner, query_env, surface):
    """Each surface carries the single-source priority term reference and lists priority as reportable."""
    text = " ".join(_surface_text(cli_runner, surface).split())

    assert " ".join(PRIORITY_TERMS_HELP.split()) in text
    assert "priority" in _listed_fields(text, "Reportable fields:")


@pytest.mark.parametrize("surface", CLI_SURFACES + MCP_SURFACES)
def test_help_explains_multi_id_selection(cli_runner, query_env, surface):
    """Every query help surface explains conjunction and ID regex alternation."""
    text = " ".join(_surface_text(cli_runner, surface).split())
    assert "Terms in one stage AND together" in text
    assert "two different id= terms never match" in text
    assert "id~ alternation to select several known tickets" in text


@pytest.mark.parametrize("surface", CLI_SURFACES + MCP_SURFACES + ["module:help-concepts", "module:help-description"])
def test_multi_id_example_selects_exactly_two_tickets(cli_runner, query_env, monkeypatch, surface):
    """Execute the displayed multi-ID example, replacing only its two placeholder IDs (b.k7n)."""
    # Legal IDs deliberately overlap a placeholder, exposing sequential-substitution errors.
    generated_ids = iter(("b.bbb", "b.ccc", "b.ddd"))
    monkeypatch.setattr("src.id_utils.generate_ticket_id", lambda **kwargs: next(generated_ids))
    create = ["create-ticket", "--hive", "test", "--ticket-type", "bee", "--status", "open", "--title"]
    selected = [_run(cli_runner, create + [title])["ticket_id"] for title in ("First Bee", "Second Bee")]
    _run(cli_runner, create + ["Excluded Bee"])
    lines = _surface_text(cli_runner, surface).splitlines()
    example_line = next(i + 1 for i, line in enumerate(lines) if "select several known tickets, e.g." in line)
    example = lines[example_line].strip()
    if surface in CLI_SURFACES:
        argv = shlex.split(example)
        assert argv[:3] == ["bees", "execute-freeform-query", "--query-yaml"]
        assert len(argv) == 4, "example must be one complete command with no trailing punctuation"
        query_yaml = argv[3]
    else:
        # MCP query_yaml is YAML, not a shell argument: preserve quotes and punctuation verbatim.
        query_yaml = example
    replacements = dict(zip(("b[.]aaa", "b[.]bbb"), selected, strict=True))
    query_yaml = re.sub(
        r"b\[\.\](?:aaa|bbb)", lambda match: replacements[match.group()].replace(".", "[.]"), query_yaml
    )
    result = _run(cli_runner, ["execute-freeform-query", "--query-yaml", query_yaml])
    assert result["result_count"] == 2
    assert result["tickets"] == sorted(
        [
            {"ticket_id": ticket_id, "title": title, "ticket_status": "open"}
            for ticket_id, title in zip(selected, ("First Bee", "Second Bee"), strict=True)
        ],
        key=lambda ticket: ticket["ticket_id"],
    )


@pytest.mark.parametrize("surface", CLI_SURFACES)
def test_help_examples_run_as_written(cli_runner, pupa_tickets, surface):
    """Every query example in the rendered help is one shell argument and runs as written."""
    bee_id, child_id, other_id = pupa_tickets
    commands = _example_commands(_surface_text(cli_runner, surface), surface)
    assert commands, f"no query example found in the {surface} help"

    queries = []
    for argv in commands:
        query = yaml.safe_load(argv[argv.index("--query-yaml") + 1])
        assert isinstance(query, dict) and "stages" in query, f"{argv} passes no query dict: {query!r}"
        queries.append(query)

        result = _run(cli_runner, argv)
        if argv[0] == "add-named-query":
            result = _run(cli_runner, ["execute-named-query", "--query-name", argv[argv.index("--query-name") + 1]])

        if any(term.startswith("id~") for stage in query["stages"] for term in stage):
            # Generated IDs may equal the example's placeholders; derive matches from the actual fixtures.
            fixtures = [(bee_id, "Pupa Bee", "pupa"), (other_id, "Open Bee", "")]
            assert result["tickets"] == sorted(
                [
                    {"ticket_id": ticket_id, "title": title, "ticket_status": status}
                    for ticket_id, title, status in fixtures if ticket_id in {"b.aaa", "b.bbb"}
                ],
                key=lambda ticket: ticket["ticket_id"],
            )
        elif any(term.startswith("id=") for stage in query["stages"] for term in stage):
            expected = [{"ticket_id": bee_id, "ticket_status": "pupa", "tags": []}] if bee_id == "b.amx" else []
            assert result["tickets"] == expected
        elif "report" in query:
            assert [(t["ticket_id"], t["title"], t["ticket_status"]) for t in result["tickets"]] == [
                (bee_id, "Pupa Bee", "pupa")
            ]
        else:
            assert result["ticket_ids"] == [child_id]

    assert any("report" in query for query in queries), f"no report example in the {surface} help"


@pytest.mark.parametrize("surface", ["execute-freeform-query", "mcp:execute_freeform_query"])
def test_escaped_regex_example_matches_literal_brackets(cli_runner, query_env, surface):
    """The help's double-quoted term with doubled regex backslashes, used as written, matches literal brackets."""
    (stage,) = [s for s in re.findall(r'\["[^"]*"\]', _surface_text(cli_runner, surface)) if "\\" in s]
    create = ["create-ticket", "--hive", "test", "--ticket-type", "bee", "--title"]
    bug_id = _run(cli_runner, create + ["[bug] Crash on start"])["ticket_id"]
    _run(cli_runner, create + ["Plain bug"])  # matches too if the escapes are lost and [bug] is a character class

    result = _run(cli_runner, ["execute-freeform-query", "--query-yaml", f"{{stages: [{stage}]}}"])
    assert result["ticket_ids"] == [bug_id]


@pytest.mark.parametrize(
    "doc",
    [
        pytest.param(lambda: asyncio.run(mcp.get_tool("undertaker")).description, id="mcp_tool_description"),
        pytest.param(lambda: mcp_undertaker.__doc__, id="module_docstring"),
    ],
)
def test_undertaker_query_examples_parse(doc):
    """Every query_yaml example in the undertaker docs is a valid query."""
    examples = re.findall(r'query_yaml"?\s*[:=]\s*"([^"]*)"', doc())
    assert examples
    for example in examples:
        assert QueryParser().parse_and_validate(yaml.safe_load(example)).stages


SMALL_READ_SURFACES = [
    "show-ticket", "sting", "mcp:show_ticket", "module:show-ticket",
    "doc:README.md", "doc:docs/PYPI_README.md", "doc:docs/advanced-usage.md", "doc:docs/PRD.md",
]


@pytest.mark.parametrize("surface", SMALL_READ_SURFACES + ["execute-freeform-query", "mcp:execute_freeform_query"])
def test_field_only_example_reads_real_ticket(cli_runner, query_env, surface):
    """Use the documented single-ID report as written, without loading the body into the response."""
    hive = query_env
    write_ticket_file(hive, "b.amx", status="pupa", tags=["chosen"], body="unwanted body")
    write_ticket_file(hive, "b.xyz", status="pupa", tags=["other"])
    text = " ".join(_surface_text(cli_runner, surface).split())
    example = re.search(r"\{stages: \[\[id=b\.amx\]\], report: \[ticket_status, tags\]\}", text)
    assert example, f"no field-only example in {surface}"
    result = _run(cli_runner, ["execute-freeform-query", "--query-yaml", example.group()])
    assert result["tickets"] == [{"ticket_id": "b.amx", "ticket_status": "pupa", "tags": ["chosen"]}]


@pytest.mark.parametrize("surface", SMALL_READ_SURFACES)
@pytest.mark.parametrize("suffix", [pytest.param("## Next\nexcluded", id="next-line"), pytest.param("", id="body-end")])
def test_body_excerpt_example_reads_real_ticket(cli_runner, query_env, surface, suffix):
    """The displayed lazy pattern stops before the next chosen line or at body end."""
    text = " ".join(_surface_text(cli_runner, surface).split())
    assert "(?-s:^#+ .*$)" in text
    example = re.search(r"\^## Progress\.\*\?\(\?=\^## \|\\Z\)", text)
    assert example, f"no lazy-match example in {surface}"
    excerpt = "## Progress\nfirst\n### Detail\nsecond\n"
    write_ticket_file(query_env, "b.amx", body="intro\n" + excerpt + suffix)
    command = next((line.strip() for line in _surface_text(cli_runner, surface).splitlines()
                    if line.strip().startswith("bees show-ticket") and example.group() in line), None)
    argv = shlex.split(command)[1:] if command else ["show-ticket", "--ids", "b.amx", "--match", example.group()]
    result = _run(cli_runner, argv)
    assert result["tickets"][0]["matches"] == [excerpt if suffix else excerpt.rstrip("\n")]
    assert "body" not in result["tickets"][0]


def test_show_ticket_prd_help_excerpt_matches_cli(cli_runner):
    """The PRD show-ticket help excerpt stays aligned with the rendered parser help."""
    text = (Path(__file__).resolve().parents[1] / "docs/PRD.md").read_text()
    excerpt = re.search(r"### `bees show-ticket`\s+```\n(.*?)```", text, re.S)
    assert excerpt
    help_text, code = cli_runner(["show-ticket", "--help"])
    assert code == 0
    assert " ".join(excerpt.group(1).split()) == " ".join(help_text.split())
