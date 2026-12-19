# Tasks

## In progress

## Planned

- Isolate `test_register_bridge` from installed editors. `BridgeMigration.test_the_sync_hook_rewrites_entries_when_the_transport_changes_and_then_stays_quiet` finds the real VS Code in `/Applications` and fails with `env: bash: No such file or directory`. Check: `mcp/tests/run.py` passes on a Mac that has VS Code installed.

## Done

- 2026-12-18 16:51, branch `fix/macos-interface`: read network interfaces with `ifconfig` on macOS, so Tailscale mode can start there. Evidence: ruff, pyright and 3,434 of 3,435 Python tests pass on a Mac (the other is the Planned item, which also fails on `main`); CI runs the suite on macOS; a Mac joined a hub in Tailscale mode with this code. Ships with the next version.
