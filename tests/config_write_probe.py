"""Child-process callback driver for test_test_config_writes (never run on user config)."""

import asyncio
import faulthandler
import json
import sys
from pathlib import Path

from src import config


def main():
    data = json.load(sys.stdin)
    config.set_test_config_override(data)
    # If a callback deadlocks, the parent kills this process after 10 seconds.
    faulthandler.dump_traceback_later(8)
    if "--guard" in sys.argv:
        original_load = config.load_global_config

        def checked_load():
            # This driver starts no other threads that access config, so a held
            # override lock here belongs to the same thread as the loader.
            assert not config._TEST_CONFIG_LOCK.locked(), "callback reloaded config while holding override lock"
            return original_load()

        # Install before importing callers, including their directly bound aliases.
        config.load_global_config = checked_load

    from src import mcp_hive_ops
    from src.migrations.runner import run_pending_migrations

    root = Path.cwd()
    operation = sys.argv[1]
    if operation == "abandon":
        result = asyncio.run(mcp_hive_ops._abandon_hive("nosuch", resolved_root=root))
    elif operation == "migrate":
        result = run_pending_migrations()
    elif operation == "rename-vanished":
        original_update = mcp_hive_ops.update_global_config
        entered = []

        def vanish_then_update(mutate):
            # All real pre-checks have passed. Simulate a concurrent abandon
            # before taking the write lock; the callback sees no matching scope.
            entered.append(True)
            config.set_test_config_override({"schema_version": "4.0", "scopes": {}})
            return original_update(mutate)

        mcp_hive_ops.update_global_config = vanish_then_update
        result = asyncio.run(mcp_hive_ops._rename_hive(
            "real", "renamed", resolved_root=root, rename_folder=False,
        ))
        assert entered == [True], "rename did not reach the transaction after its pre-check"
    else:
        raise AssertionError(f"Unknown operation: {operation}")

    print(json.dumps({"result": result, "config": config.load_global_config()}))
    faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    main()
