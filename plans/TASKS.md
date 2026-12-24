# Tasks

## In progress

- Real reply test with a session in a WSL guest (0.14.12 is released; needs a plugin update on both machines). Done when a Rex host's message reaches a session in the guest, the reply reaches the sender with a matching message id, and it renders as a peer card. Record the versions on both machines.

## Planned

- Check on a real install whether `wsl_editors.py` marks plain VS Code as `vscode-wsl` when its script has `NAME=` and the exe and `cli.js` exist; `docs/design.md` says VS Code keeps its own script. Done when the behavior is confirmed and, if wrong, a test fails before the fix.
- Find out why the message store stays locked for more than 5 s on GitHub's Windows runners. Two tests fail at times with "the message store is busy; try again": `test_shared_stress` (run 50440639581, 2026-12-19 UTC: 58 failed calls, 0 messages lost; the re-run on the same commit passed) and `test_stress_processes` (run 50027658315, 2026-12-17; again on Windows 3.9 on 2026-12-23 in PR #79, 2 failed sends, and the re-run on the same commit passed). Both failed together on Windows 3.13 in run 51455594146 (2026-12-23, `47d9d37`). The cause is unknown; a slow disk that holds the write lock is one possibility. Done when a run records which process holds the lock and for how long, and the cause is fixed without a looser test.
- A Rex host's message to a session in a WSL guest is refused for good when the guest's own `rexHosts` doesn't list that host: the guest has no grant for the peer (`unknown-peer`). Done when a test with a linked guest that has no `rexHosts` delivers the message, or the design says the guest needs the entry.
- A Rex host's message to a WSL guest session is refused for good when it is pulled before the guest has linked again after a server start (found by reading the code; no run). Done when a test with a late guest delivers the message.
- A `rex/seen/<host>.json` that can't be read stops all mail from that host. Done when a test with a directory at that path delivers the mail once and logs the cause.
- Automatic retry of a refused Rex message (a full mailbox, a WSL guest that is briefly away). Needs its own design: one scheduler for retries, a back-off for each recipient and a budget for each pull, so that retries can't hold up the pull thread, use up a host's message rate or keep an idle host polled. The local branch `fix/rex-delivery` (0735a5a, not pushed) failed review and is reference only. Done when a test shows a message refused for a full mailbox delivered after the mailbox is read, with another host's delay, the pull count and the sender's rate budget unchanged.
- The Rex inbox drops the `retry` flag and the refusal reason: `wire.parse_reply` rejects extra keys, so a calling machine can't tell a full mailbox from a closed session. Done when a refused reply carries the difference through the inbox and an older caller still reads it.


## Done

- 2026-12-24 01:01, branch `fix/rex-notice`: the sender of a refused Rex message gets one `Not delivered:` notice. Evidence: the tests for the four review defects failed before their fixes; `node scripts/check.mjs` exit 0 on 81b22bd (3476 tests on Python 3.13 and 3.9, 125 mod, 180 IDE); Opus review verdict: merge. Ships with the next version.
- 2026-12-24 01:01, release 0.14.12 (4a950d7). Evidence: CI run 51538798655 passed all 14 jobs on attempt 4; GitHub assigned no runner to `python (macos-latest, 3.13)` in attempts 1 to 3. Release run 51550931019 succeeded; tag `ide-agent-tabs--v0.14.12` points at 4a950d7 and `release` holds 0.14.12.
- 2026-12-23 13:52, branch `fix/reply-card`: a message that answers another renders as a peer card. Evidence: the new mod test failed before the pattern change and 125 mod tests pass after it.
- 2026-12-23 13:47, PR #80: code graph refreshed. Evidence: 94 stale files to 0, 29 unmapped to 0, `kg_validate` clean; source read only, no tests run.
- 2026-12-23 12:53, PR #79: hand-off waits for the stopped session, resume confirmation for expensive sessions, Rex message ids, read order, audit rotation. Evidence: `node scripts/check.mjs` exit 0 on macOS (3453 tests on Python 3.13 and 3.9, 124 mod, 180 IDE); the hosted macOS jobs never got a runner.
- 2026-12-22 22:05, `97dbfef` (fix/known-bugs): `test_ide_launch.FallbackTest` budget raised from 0.2 s to 2.0 s, with the sync window at 60 ms. Cause: a sleep of 10 ms woke after about 200 ms on this machine, so the launch budget ended before the window was checked and the open returned the fallback, not pending (`KeyError: 'pending'`). Evidence: the unchanged test failed 15 to 27 of 20 to 40 runs at 0.2 s and 0 of 15 at 2.0 s; FallbackTest 10 of 10 passes; full `scripts/check.mjs` exits 0 (3.13: 3460 OK; 3.9: 3460 OK; mod 124; ide 180 pass).
- 2026-12-18 20:30, release 0.14.11 (1f532fc): the macOS fixes are published and tagged. Evidence: all 14 CI jobs passed on that commit, two of them on a re-run (a failed Android Studio download, and the Windows lock failure in Planned), and the release run 50443477088 succeeded. On a Mac, `net status` shows the listener and the shared server on 0.14.11, and both hub members online.

- 2026-12-18 19:58, release 0.14.11: isolate `test_sync` from installed editors. Two of its tests failed on a Mac that has Antigravity IDE installed. Evidence: `node scripts/check.mjs --skip-ide` passes on that Mac.
- 2026-12-18 17:15, branch `fix/macos-interface`: isolate `test_register_bridge` from installed editors. Evidence: `mcp/tests/run.py` passes on a Mac that has VS Code installed.
- 2026-12-18 16:51, branch `fix/macos-interface`: read network interfaces with `ifconfig` on macOS, so Tailscale mode can start there. Evidence: ruff, pyright and 3,434 of 3,435 Python tests pass on a Mac (the other is the Planned item, which also fails on `main`); CI runs the suite on macOS; a Mac joined a hub in Tailscale mode with this code. Ships with the next version.
