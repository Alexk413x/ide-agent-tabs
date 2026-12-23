# Tasks

## In progress

- `fix/known-bugs`: eight known bugs. Rex refused messages stay queued, and the sender gets a notice after one hour; a kept Rex id is stored as sent; the hand-off stopped check and record order; resume confirm; audit listings file; drift-audit skill text.

## Planned

- Keep the Rex message id on a Windows guest. A message that a WSL guest receives gets a new id, so the sender's reply never matches. Decide whether a link peer may keep the id its sender gave. Done when a test sends a Rex message through the guest path and the stored id equals the request id.

- Find out why the message store stays locked for more than 5 s on GitHub's Windows runners. Two tests fail at times with "the message store is busy; try again": `test_shared_stress` (run 50440639581, 2026-12-19 UTC: 58 failed calls, 0 messages lost; the re-run on the same commit passed) and `test_stress_processes` (run 50027658315, 2026-12-17). The cause is unknown; a slow disk that holds the write lock is one possibility. Done when a run records which process holds the lock and for how long, and the cause is fixed without a looser test.


## Done

- 2026-12-22 22:05, `97dbfef` (fix/known-bugs): `test_ide_launch.FallbackTest` budget raised from 0.2 s to 2.0 s, with the sync window at 60 ms. Cause: a sleep of 10 ms woke after about 200 ms on this machine, so the launch budget ended before the window was checked and the open returned the fallback, not pending (`KeyError: 'pending'`). Evidence: the unchanged test failed 15 to 27 of 20 to 40 runs at 0.2 s and 0 of 15 at 2.0 s; FallbackTest 10 of 10 passes; full `scripts/check.mjs` exits 0 (3.13: 3460 OK; 3.9: 3460 OK; mod 124; ide 180 pass).
- 2026-12-18 20:30, release 0.14.11 (1f532fc): the macOS fixes are published and tagged. Evidence: all 14 CI jobs passed on that commit, two of them on a re-run (a failed Android Studio download, and the Windows lock failure in Planned), and the release run 50443477088 succeeded. On a Mac, `net status` shows the listener and the shared server on 0.14.11, and both hub members online.

- 2026-12-18 19:58, release 0.14.11: isolate `test_sync` from installed editors. Two of its tests failed on a Mac that has Antigravity IDE installed. Evidence: `node scripts/check.mjs --skip-ide` passes on that Mac.
- 2026-12-18 17:15, branch `fix/macos-interface`: isolate `test_register_bridge` from installed editors. Evidence: `mcp/tests/run.py` passes on a Mac that has VS Code installed.
- 2026-12-18 16:51, branch `fix/macos-interface`: read network interfaces with `ifconfig` on macOS, so Tailscale mode can start there. Evidence: ruff, pyright and 3,434 of 3,435 Python tests pass on a Mac (the other is the Planned item, which also fails on `main`); CI runs the suite on macOS; a Mac joined a hub in Tailscale mode with this code. Ships with the next version.
