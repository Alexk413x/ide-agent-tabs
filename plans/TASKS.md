# Tasks

## In progress

## Planned

- Find out why the message store stays locked for more than 5 s on GitHub's Windows runners. Two tests fail at times with "the message store is busy; try again": `test_shared_stress` (run 50440639581, 2026-12-19 UTC: 58 failed calls, 0 messages lost; the re-run on the same commit passed) and `test_stress_processes` (run 50027658315, 2026-12-17). The cause is unknown; a slow disk that holds the write lock is one possibility. Done when a run records which process holds the lock and for how long, and the cause is fixed without a looser test.


## Done

- 2026-12-18 20:30, release 0.14.11 (1f532fc): the macOS fixes are published and tagged. Evidence: all 14 CI jobs passed on that commit, two of them on a re-run (a failed Android Studio download, and the Windows lock failure in Planned), and the release run 50443477088 succeeded. On a Mac, `net status` shows the listener and the shared server on 0.14.11, and both hub members online.

- 2026-12-18 19:58, release 0.14.11: isolate `test_sync` from installed editors. Two of its tests failed on a Mac that has Antigravity IDE installed. Evidence: `node scripts/check.mjs --skip-ide` passes on that Mac.
- 2026-12-18 17:15, branch `fix/macos-interface`: isolate `test_register_bridge` from installed editors. Evidence: `mcp/tests/run.py` passes on a Mac that has VS Code installed.
- 2026-12-18 16:51, branch `fix/macos-interface`: read network interfaces with `ifconfig` on macOS, so Tailscale mode can start there. Evidence: ruff, pyright and 3,434 of 3,435 Python tests pass on a Mac (the other is the Planned item, which also fails on `main`); CI runs the suite on macOS; a Mac joined a hub in Tailscale mode with this code. Ships with the next version.
