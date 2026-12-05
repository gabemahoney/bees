"""
Centralized test constants for the Bees ticket management system.

This module provides standardized test data used across all test files to ensure
consistency and eliminate duplication. Constants are organized by category for
easy reference and maintenance.

Usage:
    from tests.test_constants import HIVE_TEST, TITLE_TEST_BEE, STATUS_OPEN

Organization:
    - GUID Examples: Pre-built GUID constants for tier-specific tests
    - Hive Names: Standard hive identifiers for tests
    - Title Constants: Descriptive titles for test tickets
    - Status Constants: Ticket status values
    - Ticket Type Constants: Valid ticket type identifiers
    - Owner Constants: User email addresses for ownership tests
    - Result Status Constants: API/function result status values
    - Per-Call Body Size Cap: BODY_MAX_LENGTH re-exported from src.constants
"""

# Re-export the production character cap so tests reference the single source
# of truth (SR-9.3 / SR-10.4). Tests must never hardcode the literal number.
from src.constants import BODY_MAX_LENGTH  # noqa: E402, F401

# ============================================================================
# GUID Examples — exactly 32 chars, all from ID_CHARSET, prefix = valid short_id
# ============================================================================
GUID_EXAMPLE_BEE = "abc123456789abcdefghjk1234567891"  # bee short_id "abc" (3 chars) + 29 filler
GUID_EXAMPLE_T1 = (
    "abcde23456789abcdefghj1234567891"  # t1 short_id "abc.de" → stripped seed "abcde" (5 chars) + 27 filler
)
GUID_EXAMPLE_T2 = (
    "abcdefg3456789abcdefgh1234567891"  # t2 short_id "abc.de.fg" → stripped seed "abcdefg" (7 chars) + 25 filler
)

# ============================================================================
# Hive Names
# ============================================================================
HIVE_TEST = "test_hive"  # Primary standard hive for most tests
HIVE_BACKEND = "backend"  # For multi-hive tests
HIVE_FRONTEND = "frontend"  # For multi-hive tests
HIVE_DEFAULT = "default"  # For default hive tests

# ============================================================================
# Title Constants
# ============================================================================
TITLE_TEST_BEE = "Test Bee"
TITLE_TEST_EPIC = "Test Epic"  # Used in index generator tests
TITLE_TEST_TASK = "Test Task"
TITLE_TEST_SUBTASK = "Test Subtask"
TITLE_PARENT_BEE = "Parent Bee"  # For relationship debugging
TITLE_CHILD_TASK = "Child Task"  # For relationship debugging

# ============================================================================
# Status Constants
# ============================================================================
# Note: Simple status strings like "open", "in_progress", "completed" should be inlined in tests
# per test_review_guide.md. Only keep constants for complex patterns or values used 5+ places

# ============================================================================
# Ticket Type Constants
# ============================================================================
# Note: Simple type strings like "bee", "t1", "t2" should be inlined in tests per test_review_guide.md
# Only keep constants for complex patterns or values used 5+ places

# ============================================================================
# Owner Constants
# ============================================================================
OWNER_USER = "user@example.com"
OWNER_ALICE = "alice@example.com"
OWNER_BOB = "bob@example.com"
OWNER_TESTER = "tester"

# ============================================================================
# Result Status Constants
# ============================================================================
RESULT_STATUS_SUCCESS = "success"
RESULT_STATUS_ERROR = "error"

# ============================================================================
# Ticket ID Constants
# ============================================================================
TICKET_ID_TEST_BEE = "b.abc"  # Standard test bee ID
TICKET_ID_T1 = "t1.abc.de"  # Standard test t1 (task) ID (period-separated: 3+2 chars)
TICKET_ID_T2 = "t2.abc.de.fg"  # Standard test t2 (subtask) ID (period-separated: 3+2+2 chars)
TICKET_ID_PARENT_BEE = "b.xyz"  # For parent/child relationship tests
TICKET_ID_TEST_TASK = "t1.tk1.1a"  # Standard test task ID (period-separated: 3+2 chars)
TICKET_ID_MALFORMED = "no-dot-format"  # Missing dot separator for error tests
TICKET_ID_UNKNOWN_HIVE = "x.xyz"  # Unknown type prefix for error tests
TICKET_FILE_TEST_BEE = "b.abc.md"  # Standard ticket filename
TICKET_ID_NONEXISTENT = "b.zzz"  # For testing nonexistent ticket references

# Index generator test IDs
TICKET_ID_SUBTASK_1 = "t2.s12.34.ab"
TICKET_FILE_EPIC_1 = "b.ep1.md"
TICKET_FILE_EPIC_2 = "b.ep2.md"
TICKET_FILE_TASK_1 = "t1.xyz.1a.md"
TICKET_FILE_SUBTASK_1 = "t2.s12.34.ab.md"

# Graph executor test IDs (add to existing constants section)
TICKET_ID_EP1 = "b.ep1"
TICKET_ID_EP2 = "b.ep2"
TICKET_ID_TK1 = "t1.tk1.1a"
TICKET_ID_TK2 = "t1.tk2.2a"
TICKET_ID_TK3 = "t1.tk3.3a"
TICKET_ID_ST1 = "t2.st1.11.ab"
TICKET_ID_ST2 = "t2.st2.22.ab"
TICKET_ID_ST3 = "t2.st3.33.ab"
TICKET_ID_XXX = "b.xxx"  # For nonexistent ticket tests
TICKET_ID_YYY = "b.yyy"  # For nonexistent ticket tests
TICKET_ID_ORPHAN = "b.orp"
TICKET_ID_LONELY = "b.mon"
TICKET_ID_INDEPENDENT = "b.ind"
TICKET_ID_ISOLATED = "b.iso"
TICKET_ID_LEAF = "b.fea"
TICKET_ID_ROOT = "b.roo"
TICKET_ID_TERMINAL = "b.ter"

# CLI test IDs
TICKET_ID_ABC = "b.abc"
TICKET_ID_XYZ = "b.xyz"

# ============================================================================
# ID Validation and Format Test IDs
# ============================================================================
# Valid format examples for testing
TICKET_ID_VALID_BEE_MIXED = "b.anx"  # Bee ID (all lowercase)
TICKET_ID_VALID_T3_CAPS = "t3.x4f.2a.bc.de"  # T3 ID (9-char short_id, period-separated: 3+2+2+2)
TICKET_ID_VALID_BEE_R8P = "b.r8p"  # Bee ID variant
TICKET_ID_VALID_BEE_X4F = "b.x4f"  # Bee ID variant
TICKET_ID_VALID_T1_R8P2 = "t1.r8p.2a"  # Task ID variant (period-separated: 3+2 chars)

# Canonical bee ID for reuse across tests
TICKET_ID_CASE_AMX_LOWER = "b.amx"

# Invalid format examples for error testing
TICKET_ID_INVALID_TOO_SHORT = "b.am"  # Too short (2 chars, bee needs 3)
TICKET_ID_INVALID_TOO_LONG = "b.amx9"  # Too long (4 chars, bee needs 3)
TICKET_ID_INVALID_T1_SHORT = "t1.x4f"  # Task too short (3 chars, t1 needs 5 non-period chars)
TICKET_ID_INVALID_T1_LONG = "t1.abcdef"  # Task malformed (6 chars, no period-separation)
TICKET_ID_INVALID_T2_SHORT = "t2.r8p2"  # Subtask too short (4 chars, t2 needs 7 non-period chars)
TICKET_ID_INVALID_OLD_T1 = "t1.abcde"  # Old concatenated format (no period-separation) - rejected by new validator
TICKET_ID_INVALID_OLD_T2 = "t2.abcdefg"  # Old concatenated format (no period-separation) - rejected by new validator

# Disallowed characters for validation testing
TICKET_ID_INVALID_ZERO = "b.a0x"  # Contains zero
TICKET_ID_INVALID_O_UPPER = "b.aOx"  # Contains uppercase O
TICKET_ID_INVALID_O_LOWER = "b.aox"  # Contains lowercase o (now valid in ID_CHARSET — update tests if needed)
TICKET_ID_INVALID_I_UPPER = "b.aIx"  # Contains uppercase I
TICKET_ID_INVALID_I_LOWER = "b.aix"  # Contains lowercase i (now valid in ID_CHARSET — update tests if needed)
TICKET_ID_INVALID_L_UPPER = "b.aLx"  # Contains uppercase L
TICKET_ID_INVALID_L_LOWER = "b.alx"  # Contains lowercase l (excluded from ID_CHARSET)

# Malformed IDs for error handling tests
TICKET_ID_INVALID_SHORT_ID = "b.1"  # Too short
TICKET_ID_INVALID_SINGLE_CHAR = "b.a"  # Single character
TICKET_ID_INVALID_UPPER_PREFIX = "b.up"  # Too short (2 chars)
TICKET_ID_INVALID_TOOLONG = "b.tooaong"  # Way too long (7 chars, bee needs 3)
TICKET_ID_INVALID_NOPE = "b.nope"  # Invalid length (4 chars)

# ============================================================================
# Reader and Legacy Format Test IDs
# ============================================================================
TICKET_ID_LEGACY_BEE = "b.25a"  # Legacy bee ID format
TICKET_ID_LEGACY_TASK = "t1.jty.ab"  # Legacy task ID format (period-separated: 3+2 chars)
TICKET_ID_LEGACY_SUBTASK = "t2.xyz.ab.cd"  # Legacy subtask ID format (period-separated: 3+2+2 chars)
TICKET_ID_LEGACY_BEE_ALT = "b.9pw"  # Alternative legacy bee ID

# ============================================================================
# Linter Relationship Test IDs
# ============================================================================
TICKET_ID_LINTER_DUP = "b.dup"  # For duplicate ID testing
TICKET_ID_LINTER_VALID = "b.van"  # For validation testing
TICKET_ID_LINTER_TASK_MAIN = "t1.xyz.ab"  # Main task for linter tests (period-separated: 3+2 chars)
TICKET_ID_LINTER_SUBTASK_MAIN = "t2.1a2.b3.cd"  # Main subtask for linter tests (period-separated: 3+2+2 chars)

# Parent-child relationship testing
TICKET_ID_LINTER_CHILD1 = "t1.1a2.bc"  # Child task 1 (period-separated: 3+2 chars)
TICKET_ID_LINTER_CHILD2 = "t1.2c3.de"  # Child task 2 (period-separated: 3+2 chars)
TICKET_ID_LINTER_CHILD3 = "t1.3e4.fg"  # Child task 3 (period-separated: 3+2 chars)
TICKET_ID_LINTER_PARENT_TASK = "t1.tsk.ab"  # Parent task (period-separated: 3+2 chars)
TICKET_ID_LINTER_CHILD_SUBTASK = "t2.sub.ab.cd"  # Child subtask (period-separated: 3+2+2 chars)

# Dependency relationship testing
TICKET_ID_LINTER_DEP_A = "t1.aaa.bc"  # Dependency A (period-separated: 3+2 chars)
TICKET_ID_LINTER_DEP_B = "t1.bbb.cd"  # Dependency B (period-separated: 3+2 chars)

# Hierarchy validation testing
TICKET_ID_LINTER_TIER1 = "t1.t1a.bc"  # Tier 1 task (period-separated: 3+2 chars)
TICKET_ID_LINTER_TIER2 = "t1.t2a.bc"  # Tier 2 task (invalid hierarchy) (period-separated: 3+2 chars)
TICKET_ID_LINTER_TIER3 = "t1.t3a.bc"  # Tier 3 task (invalid hierarchy) (period-separated: 3+2 chars)

# ID-consistent hierarchies for linter relationship and directory fixtures under b.abc.
LINTER_TASK_ID = "t1.abc.ab"
LINTER_SUBTASK_ID = "t2.abc.ab.cd"
LINTER_CHILD1_ID = "t1.abc.bc"
LINTER_CHILD2_ID = "t1.abc.de"
LINTER_CHILD3_ID = "t1.abc.fg"
LINTER_GRANDCHILD_ID = "t2.abc.bc.cd"
LINTER_TIER1_ID = "t1.abc.ta"
LINTER_TIER2_ID = "t2.abc.ta.tb"
LINTER_TIER3_ID = "t3.abc.ta.tb.tc"

# Dangling reference detection testing (IDs that must never exist in any test hive)
DANGLING_BEE_ID = "b.zzz"   # Non-existent bee ID for dangling detection tests

# ============================================================================
# Index Generator Test IDs
# ============================================================================
TICKET_ID_INDEX_BEE_BACKEND1 = "b.be1"  # Backend bee 1
TICKET_ID_INDEX_BEE_BACKEND2 = "b.be2"  # Backend bee 2
TICKET_ID_INDEX_BEE_FRONTEND = "b.fe2"  # Frontend bee
TICKET_ID_INDEX_BEE_DEFAULT1 = "b.de3"  # Default hive bee 1
TICKET_ID_INDEX_BEE_DEFAULT2 = "b.de9"  # Default hive bee 2
TICKET_ID_INDEX_BEE_MULTI = "b.bac"  # Multi-hive test bee
TICKET_ID_INDEX_TASK_FRONTEND = "t1.fxy.za"  # Frontend task (period-separated: 3+2 chars)
TICKET_ID_INDEX_TASK_TEST = "t1.ts9.ab"  # Test task (period-separated: 3+2 chars)
TICKET_ID_INDEX_SUBTASK_TEST = "t2.sb9.ab.cd"  # Test subtask (period-separated: 3+2+2 chars)

# Index generator specific test cases
TICKET_ID_INDEX_BABC1 = "b.ba1"  # Backend ABC bee variant
TICKET_ID_INDEX_TASK_TS1 = "t1.ts1.ab"  # Index test task TS1 (period-separated: 3+2 chars)
TICKET_ID_INDEX_SUBTASK_SB1 = "t2.sb1.ab.cd"  # Index test subtask SB1 (period-separated: 3+2+2 chars)
TICKET_ID_INDEX_TASK_FXYZ9 = "t1.fxy.z9"  # Index test task FXYZ9 (period-separated: 3+2 chars)
TICKET_ID_INDEX_SUBTASK_B123A = "t2.b12.3a.bc"  # Index test subtask B123A (period-separated: 3+2+2 chars)

# Hierarchy rendering test IDs (4-tier chain)
TICKET_ID_INDEX_HIER_BEE = "b.hc1"  # Bee root for hierarchy chain test
TICKET_ID_INDEX_HIER_T1 = "t1.hc1.ab"  # t1 (Epic) child of HIER_BEE (period-separated: 3+2 chars)
TICKET_ID_INDEX_HIER_T2 = "t2.hc1.ab.cd"  # t2 (Task) child of HIER_T1 (period-separated: 3+2+2 chars)
TICKET_ID_INDEX_HIER_T3 = "t3.hc1.ab.cd.ef"  # t3 (Subtask) child of HIER_T2 (period-separated: 3+2+2+2 chars)

# Bees-only scenario test IDs
TICKET_ID_INDEX_BEES_ONLY_1 = "b.bn1"  # Bees-only hive bee 1
TICKET_ID_INDEX_BEES_ONLY_2 = "b.bn2"  # Bees-only hive bee 2

# Unparented ticket test IDs
TICKET_ID_INDEX_UNPARENTED = "b.up1"  # Bee with phantom parent reference
TICKET_ID_INDEX_PHANTOM_PARENT = "b.phn"  # Non-existent parent ID for unparented test

# ============================================================================
# Mermaid Graph Test IDs
# ============================================================================
TICKET_ID_MERMAID_BEE_A = "b.ma1"  # Bee A for dep graph tests
TICKET_ID_MERMAID_BEE_B = "b.mb1"  # Bee B (depends on Bee A)
TICKET_ID_MERMAID_EPIC_A = "t1.mea.1a"  # Epic A for dep graph tests (period-separated: 3+2 chars)
TICKET_ID_MERMAID_EPIC_B = "t1.meb.1a"  # Epic B (depends on Epic A) (period-separated: 3+2 chars)
TICKET_ID_MERMAID_ORPHAN_DEP = "b.mzz"  # Non-existent ticket for orphan dep tests
TICKET_ID_MERMAID_CIRC_A = "b.ca1"  # First bee in circular dep pair
TICKET_ID_MERMAID_CIRC_B = "b.cb1"  # Second bee in circular dep pair
MERMAID_TEST_TITLE = "Mermaid Test"  # Shared title for mermaid test tickets

# ============================================================================
# MCP Server Test IDs
# ============================================================================
TICKET_ID_MCP_TASK_A = "t1.tk1.ab"  # MCP task A (period-separated: 3+2 chars)
TICKET_ID_MCP_TASK_B = "t1.tk2.ab"  # MCP task B (period-separated: 3+2 chars)
TICKET_ID_MCP_SUBTASK = "t2.st1.ab.cd"  # MCP subtask (period-separated: 3+2+2 chars)
TICKET_ID_MCP_BEE_VARIANT = "b.ab1"  # MCP bee variant
TICKET_ID_MCP_TASK_VARIANT = "t1.xyz.9a"  # MCP task variant (period-separated: 3+2 chars)
TICKET_ID_MCP_SUBTASK_VARIANT = "t2.amx.ab.cd"  # MCP subtask variant (period-separated: 3+2+2 chars)

# MCP rename hive test IDs
TICKET_ID_MCP_RENAME_TASK1 = "t1.abc.1a"  # Rename test task 1 (period-separated: 3+2 chars)
TICKET_ID_MCP_RENAME_TASK2 = "t1.xyz.2a"  # Rename test task 2 (period-separated: 3+2 chars)
TICKET_ID_MCP_RENAME_TASK3 = "t1.def.3a"  # Rename test task 3 (frontend) (period-separated: 3+2 chars)

# ============================================================================
# Path Resolution Test IDs
# ============================================================================
TICKET_ID_PATH_BAD_YAML = "b.bad"  # Invalid YAML
TICKET_ID_PATH_NO_TYPE = "b.nty"  # Missing type field
TICKET_ID_PATH_NO_VERSION = "b.nvr"  # Missing schema_version

# ============================================================================
# Test Main Linter Test Data
# ============================================================================
TICKET_ID_MAIN_LINTER_A = "b.dab"  # Main test linter ID A
TICKET_ID_MAIN_LINTER_B = "b.dxy"  # Main test linter ID B

# ============================================================================
# ============================================================================
# Helper Function Example IDs
# ============================================================================
TICKET_ID_HELPER_TASK_DEP = "t1.def.1a"  # Helper task dependency example (period-separated: 3+2 chars)
TICKET_ID_HELPER_TASK_JKL = "t1.jkm.1a"  # Helper task JKL example (period-separated: 3+2 chars)
TICKET_ID_HELPER_TASK_XYZ1 = (
    "t1.xyz.1a"  # Helper task XYZ1 example (period-separated; corresponds to TICKET_FILE_TASK_1)
)
TICKET_ID_HELPER_BEE_GHI = "b.ghi"  # Helper bee GHI example (from doc examples)

# ============================================================================
# Reference Materials Field Test Constants
# ============================================================================
REFERENCE_MATERIALS_NULL = None
REFERENCE_MATERIALS_SINGLE = [{"value": "docs/spec.md"}]
REFERENCE_MATERIALS_WITH_RESOLVER = [{"value": "https://github.com/cli/cli/issues/1", "resolver": "github"}]
REFERENCE_MATERIALS_MULTI = [{"value": "docs/spec.md"}, {"value": "docs/arch.md"}]

# ============================================================================
# Frontmatter values holding three dashes (b.5yy): none may close the frontmatter
# ============================================================================
# {pytest id: value}. Parametrize with list(DASH_VALUES.values()), ids=list(DASH_VALUES)
DASH_VALUES = {
    "dashes_inside": "a---b",
    "only_dashes": "---",
    "dashes_then_space": "--- x",
    "dashes_then_text": "---x",
    "line_of_dashes": "a\n---\nb",  # a multi-line value with a line of three dashes
    "single_quoted": "Fix: '---' b",  # ": " makes the writer single-quote it, doubling the inner quotes
    "cr_then_dashes": "a\r---b",  # "\r" reads back as "\n" (universal newlines)
    "nel_then_dashes": "a\x85---b",  # NEL, LS and PS are YAML line breaks too
    "ls_then_dashes": "a\N{LINE SEPARATOR}---b",
    "ps_then_dashes": "a\N{PARAGRAPH SEPARATOR}---b",
}

# ============================================================================
# Frontmatter values YAML treats specially (b.gg4): each must read back exactly
# ============================================================================
# {pytest id: value}. Parametrize with list(QUOTING_VALUES.values()), ids=list(QUOTING_VALUES)
QUOTING_VALUES = {
    # Written plain or as a bad block scalar before b.gg4: unreadable or read back changed
    "lone_dash": "-",
    "dash_space": "- x",
    "dash_tab": "-\tx",
    "space_first_line": " a\nb",
    "blank_then_space_line": "\n a",
    "trailing_newlines": "a\n\n\n",
    "only_a_newline": "\n",
    "only_newlines": "\n\n",
    "spaces_only_line": "a\n  \n",  # as the last key, the parser stripped its trailing spaces
    "bell": "a\x07b",
    "colon_tab": "a:\tb",
    "tab_hash": "a\t#b",
    "equals": "=",
    "merge_key": "<<",
    "hex": "0x1F",
    "sexagesimal": "1:20",
    "c1_control": "a\x9fb",
    "noncharacter": "a\uffffb",
    "lone_surrogate": "a\ud800b",
    # Readable before b.gg4 too: must stay so
    "dash_text": "-x",
    "tab_first_line": "\ta\nb",
    "question_space": "? x",
    "byte_order_mark": "\ufeffa",
    "nel": "a\x85b",
    "document_end": "...",
    "directive": "%x",
    "date_then_text": "2024-01-15 sync",
    "tilde": "~",
}

# GitHub resolver test constants
GITHUB_ISSUE_URL = "https://github.com/cli/cli/issues/1"           # Standard github.com issue URL
GITHUB_ENTERPRISE_URL = "https://github.example.com/org/repo/issues/42"  # GitHub Enterprise issue URL
GITHUB_PR_URL = "https://github.com/cli/cli/pull/1"                # GitHub PR URL
GITHUB_API_ISSUE = {                                                # Sample GitHub API issue response
    "id": 1,
    "number": 1,
    "title": "Test Issue",
    "state": "open",
    "html_url": "https://github.com/cli/cli/issues/1",
    "body": "This is a test issue body.",
}
GITHUB_API_COMMENTS = [                                             # Sample GitHub API comments response
    {
        "id": 100,
        "body": "This is a test comment.",
        "user": {"login": "testuser"},
    },
]
GITHUB_API_RESPONSE = {                                             # Combined resolver output
    "issue": GITHUB_API_ISSUE,
    "comments": GITHUB_API_COMMENTS,
}

# ============================================================================
# Per-Hive Child Tier Config Constants
# ============================================================================
# Tier configs for per-hive child_tiers testing (three-level resolution)

# Hive-level overrides (stored inside hive entries)
HIVE_TIER_EPICS = {"t1": ["Epic", "Epics"], "t2": ["Task", "Tasks"]}
HIVE_TIER_BEES_ONLY = {}  # Explicit empty = bees-only, stops fallthrough
HIVE_TIER_SINGLE = {"t1": ["Story", "Stories"]}
HIVE_TIER_DEEP = {"t1": ["Phase", "Phases"], "t2": ["Step", "Steps"], "t3": ["Action", "Actions"]}

# Global-level child_tiers (distinct three-tier config for global vs scope tests)
GLOBAL_TIER_DEFAULT = {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"], "t3": ["Work Item", "Work Items"]}

# Scope-level defaults (the fallback when hive has no child_tiers key)
SCOPE_TIER_DEFAULT = {"t1": ["Task", "Tasks"], "t2": ["Subtask", "Subtasks"]}
SCOPE_TIER_SINGLE = {"t1": ["Task", "Tasks"]}

# Hive names for per-hive tier tests
HIVE_FEATURES = "features"
HIVE_BUGS = "bugs"
HIVE_DOCS = "docs"

# --- Move Bee Tests ---
HIVE_DESTINATION = "hive_dest"  # Destination hive for move-bee tests
HIVE_OTHER_SCOPE = "hive_other_scope"  # Hive registered under a different scope key
TICKET_ID_MOVE_BEE_1 = "b.mv1"  # Primary move-bee test ticket
TICKET_ID_MOVE_BEE_2 = "b.mv2"  # Child-ticket move-bee test ticket

# ============================================================================
# Corruption Handling Test IDs
# ============================================================================
TICKET_ID_CORRUPT_BEE = "b.zx9"    # Valid bee ID for corruption handling tests
TICKET_ID_CORRUPT_TASK = "t1.zx9.ca"  # Child of TICKET_ID_CORRUPT_BEE for missing-backlink corruption tests

# ============================================================================
# Batch Update Tag Constants
# ============================================================================
TAG_BATCH_FOO = "batch-foo"
TAG_BATCH_BAR = "batch-bar"
TAG_BATCH_BAZ = "batch-baz"

# ============================================================================
# Tag Constants
# ============================================================================
TAG_ALPHA = "label-alpha"
TAG_BETA = "label-beta"
TAG_GAMMA = "label-gamma"
TAG_DELTA = "label-delta"

# ============================================================================
# STATUS VALUES
# ============================================================================
STATUS_VALUES_GLOBAL = ["alpha", "beta", "gamma"]
STATUS_VALUES_SCOPE = ["pending", "active", "done"]
STATUS_VALUES_HIVE = ["todo", "doing", "review", "merged"]
STATUS_VALUES_DUPES_INPUT = ["open", "closed", "open", "closed", "pending"]
STATUS_VALUES_DUPES_EXPECTED = ["open", "closed", "pending"]

# ============================================================================
# GET-TYPES TEST CONSTANTS (raw child_tiers for multi-level config tests)
# ============================================================================
CHILD_TIERS_GLOBAL = {"t1": ["Story", "Stories"], "t2": ["Chapter", "Chapters"]}
CHILD_TIERS_SCOPE = {"t1": ["Module", "Modules"], "t2": ["Unit", "Units"]}
CHILD_TIERS_HIVE = {"t1": ["Feature", "Features"]}

# ============================================================================
# Scope Pattern Form Constants
# ============================================================================
# Representative canonical patterns for each wildcard form.
# Used in TestCanonicalizeScopePattern, TestComputeScopeSpecificity,
# TestScopesOverlap, TestMatchScopePattern, and TestFindMatchingScope.
SCOPE_PATTERN_DEEP = "/repos/project/**"    # deep recursive form (/** suffix)
SCOPE_PATTERN_SHALLOW = "/repos/project/*"  # shallow single-segment form (/* suffix)
SCOPE_PATTERN_EXACT = "/repos/project/"     # trailing-slash exact form (/ suffix)
SCOPE_PATTERN_BARE = "/repos/project"       # bare path form (no suffix)

# Multi-scope test patterns: wildcard parent + exact child
SCOPE_PATTERN_WILDCARD_PARENT = "/Users/dev/projects/**"  # broad wildcard scope
SCOPE_PATTERN_EXACT_CHILD = "/Users/dev/projects/bees/"   # exact child scope under wildcard

# Cross-scope conflict test patterns
SCOPE_PATTERN_PROJECTS_DEEP = "/projects/**"             # deep recursive over /projects/
SCOPE_PATTERN_PROJECTS_EXACT = "/projects/project_a/"    # exact scope under /projects/

# ============================================================================
# Clone Bee Tests
# ============================================================================
TICKET_ID_CLONE_BEE_ROOT = "b.cn1"  # Root bee for clone tests
TICKET_ID_CLONE_T1_1 = "t1.cn1.ab"  # First t1 child sharing cn1 prefix (period-separated: 3+2 chars)
TICKET_ID_CLONE_T1_2 = "t1.cn1.cd"  # Second t1 child sharing cn1 prefix (period-separated: 3+2 chars)
HIVE_CLONE_DEST = "clone_dest"  # Destination hive for clone tests

# ============================================================================
# Priority field frontmatter values that are not integers
# ============================================================================
# {pytest id: (raw YAML text after "priority:", value as the reader returns it, type name in the linter error)}.
# Parametrize with the items; write the raw text with write_ticket_file(raw_fields={"priority": raw}).
INVALID_PRIORITY_FRONTMATTER = {
    "boolean": ("true", True, "bool"),  # a bool is an int in Python but not an integer priority
    "float": ("1.5", 1.5, "float"),
    "whole_float": ("1.0", 1.0, "float"),  # reads as a float, not as the integer 1
    "quoted_string": ("'2'", "2", "str"),  # the quotes keep YAML from reading it as an integer
    "null": ("null", None, "NoneType"),  # a present key with no value: the reader reads it as unset
    "empty": ("", None, "NoneType"),
    "list": ("[1, 2]", [1, 2], "list"),
}

# Every priority frontmatter form, same shape as INVALID_PRIORITY_FRONTMATTER ("int" for the valid forms)
PRIORITY_FRONTMATTER = {
    "zero": ("0", 0, "int"),
    "positive": ("3", 3, "int"),
    "negative": ("-4", -4, "int"),
    "beyond_64_bit": (str(2**70), 2**70, "int"),
    **INVALID_PRIORITY_FRONTMATTER,
}

# ============================================================================
# Priority values that create/update must reject (Python values, as MCP and the ticket operations receive them)
# ============================================================================
# {pytest id: value}. True and False are ints in Python but not integer priorities (SRD SR-9.3).
INVALID_PRIORITY_INPUTS = {
    "true": True,
    "false": False,
    "whole_float": 1.0,
    "float": 1.5,
    "numeric_string": "2",
    "word": "abc",
    "list": [1],
}

# Priority values as an LLM tool-call layer delivers them over MCP (b.3zy): a value it cannot fit to the
# integer-or-null schema arrives as raw text (1.5 as '1.5', true as 'true', "2" as '"2"'). Only the exact
# text "null" means null; every other text, case variants included, is invalid_priority (SRD SR-2.1, SR-9.3, SR-9.5).
# {pytest id: value}
LLM_TEXT_INVALID_PRIORITY_INPUTS = {
    "float_text": "1.5",
    "true_text": "true",
    "quoted_int_text": '"2"',
    "quoted_null_text": '"null"',
    "capitalized_null": "Null",
    "upper_null": "NULL",
    "padded_null": " null",
    "unset_sentinel_text": "__UNSET__",
}

# --priority arguments the CLI must reject (SRD SR-2.5, SR-9.3); int() would accept 1_000, +3 and " 2"
# {pytest id: value}
INVALID_PRIORITY_CLI_ARGS = {
    "float": "1.5",
    "whole_float": "1.0",
    "true": "true",
    "word": "abc",
    "exponent": "1e3",
    "underscore": "1_000",
    "plus_sign": "+3",
    "space_2": " 2",
    "empty": "",
    "null_word": "NULL",
}

# Unset bee tagged priority:1 in the priority_tickets fixture (tests/conftest.py)
PRIORITY_TAGGED_BEE_ID = "b.pt1"

# Priority query terms the parser must reject (SRD SR-5.1): bad operator, bad value or `none` misuse
# {pytest id: term}
INVALID_PRIORITY_TERMS = {
    "lt_missing_value": "priority<",
    "gte_word_value": "priority>=x",
    "float_value": "priority=1.5",
    "ne_none": "priority!=none",
    "capitalised_none": "priority=None",
    "double_equals": "priority==1",
    "equals_lt": "priority=<1",
    "lt_gt": "priority<>1",
    "tilde_operator": "priority~1",
    "empty_value": "priority=",
    "plus_sign": "priority=+1",
    "space_in_value": "priority= 1",
    "gte_none": "priority>=none",
    "lt_none": "priority<none",
    "upper_none": "priority=NONE",
}
