# Tasks

## In progress

- Release 0.14.12 (`main`, not released). CI run 51455594146 on `47d9d37` failed: on Windows 3.13, `test_32_http_and_8_stdio_sessions_lose_nothing_and_read_nothing_twice` failed and `test_12_processes_messaging_each_other_lose_nothing_and_read_nothing_twice` errored ("the message store is busy"), and two macOS jobs got no runner. The release workflow needs a green `ci.yml` push run on the head of `main`. Done when the tag `ide-agent-tabs--v0.14.12` and the `release` branch are verified.
- Real reply test with a session in a WSL guest (after the release and a plugin update). Done when a Rex host's message reaches a session in the guest, the reply reaches the sender with a matching message id, and it renders as a peer card. Record the versions on both machines.
- `fix/rex-notice` (1037db7): the sender of a refused Rex message gets one `Not delivered:` notice. It failed review twice and gets one more round. Fix the four defects below, with a test for each that fails first, add the delay limit to `docs/design.md`, then review and merge. Its local check passed on 1037db7 (3469 tests on Python 3.13 and 3.9, 124 mod).
  1. Notices use the peer's 60-per-minute allowance, so up to 15% of normal sends are refused with 5 or more busy sessions (`net/rex_transport.py`, around lines 353 and 508; limit in `net/dispatch.py`). Proposed fix: at least 15 s between notices to one host.
  2. An unreadable file, or a directory, at `rex/owed/<host>.json` makes the tick raise, which stops mail from that host and every later host. Proposed fix: handle errors per host and still set the next run time.
  3. A crash between the send and the removal of the owed entry produces a false `Not delivered:` notice. Proposed fix: remove the entry as soon as the send succeeds.
  4. A retried notice reads the reply file of the earlier refusal. Proposed fix: clear the old reply before the retry.

  The delay limit is larger than the branch documents: notices queued behind closed senders wait 31 minutes behind 5, 106 minutes behind 10 and 9.3 hours behind 40.

## Planned

- Check on a real install whether `wsl_editors.py` marks plain VS Code as `vscode-wsl` when its script has `NAME=` and the exe and `cli.js` exist; `docs/design.md` says VS Code keeps its own script. Done when the behavior is confirmed and, if wrong, a test fails before the fix.
- Find out why the message store stays locked for more than 5 s on GitHub's Windows runners. Two tests fail at times with "the message store is busy; try again": `test_shared_stress` (run 50440639581, 2026-12-19 UTC: 58 failed calls, 0 messages lost; the re-run on the same commit passed) and `test_stress_processes` (run 50027658315, 2026-12-17; again on Windows 3.9 on 2026-12-23 in PR #79, 2 failed sends, and the re-run on the same commit passed). Both failed together on Windows 3.13 in run 51455594146 (2026-12-23, `47d9d37`). The cause is unknown; a slow disk that holds the write lock is one possibility. Done when a run records which process holds the lock and for how long, and the cause is fixed without a looser test.
- A Rex host's message to a session in a WSL guest is refused for good when the guest's own `rexHosts` doesn't list that host: the guest has no grant for the peer (`unknown-peer`). Done when a test with a linked guest that has no `rexHosts` delivers the message, or the design says the guest needs the entry.
- Automatic retry of a refused Rex message (a full mailbox, a WSL guest that is briefly away). Needs its own design: one scheduler for retries, a back-off for each recipient and a budget for each pull, so that retries can't hold up the pull thread, use up a host's message rate or keep an idle host polled. The local branch `fix/rex-delivery` (0735a5a, not pushed) failed review and is reference only. Done when a test shows a message refused for a full mailbox delivered after the mailbox is read, with another host's delay, the pull count and the sender's rate budget unchanged.
- The Rex inbox drops the `retry` flag and the refusal reason: `wire.parse_reply` rejects extra keys, so a calling machine can't tell a full mailbox from a closed session. Done when a refused reply carries the difference through the inbox and an older caller still reads it.


## Done

- 2026-12-23 13:52, branch `fix/reply-card`: a message that answers another renders as a peer card. Evidence: the new mod test failed before the pattern change and 125 mod tests pass after it.
- 2026-12-23 13:47, PR #80: code graph refreshed. Evidence: 94 stale files to 0, 29 unmapped to 0, `kg_validate` clean; source read only, no tests run.
- 2026-12-23 12:53, PR #79: hand-off waits for the stopped session, resume confirmation for expensive sessions, Rex message ids, read order, audit rotation. Evidence: `node scripts/check.mjs` exit 0 on macOS (3453 tests on Python 3.13 and 3.9, 124 mod, 180 IDE); the hosted macOS jobs never got a runner.
- 2026-12-22 22:05, `97dbfef` (fix/known-bugs): `test_ide_launch.FallbackTest` budget raised from 0.2 s to 2.0 s, with the sync window at 60 ms. Cause: a sleep of 10 ms woke after about 200 ms on this machine, so the launch budget ended before the window was checked and the open returned the fallback, not pending (`KeyError: 'pending'`). Evidence: the unchanged test failed 15 to 27 of 20 to 40 runs at 0.2 s and 0 of 15 at 2.0 s; FallbackTest 10 of 10 passes; full `scripts/check.mjs` exits 0 (3.13: 3460 OK; 3.9: 3460 OK; mod 124; ide 180 pass).
- 2026-12-18 20:30, release 0.14.11 (1f532fc): the macOS fixes are published and tagged. Evidence: all 14 CI jobs passed on that commit, two of them on a re-run (a failed Android Studio download, and the Windows lock failure in Planned), and the release run 50443477088 succeeded. On a Mac, `net status` shows the listener and the shared server on 0.14.11, and both hub members online.

- 2026-12-18 19:58, release 0.14.11: isolate `test_sync` from installed editors. Two of its tests failed on a Mac that has Antigravity IDE installed. Evidence: `node scripts/check.mjs --skip-ide` passes on that Mac.
- 2026-12-18 17:15, branch `fix/macos-interface`: isolate `test_register_bridge` from installed editors. Evidence: `mcp/tests/run.py` passes on a Mac that has VS Code installed.
- 2026-12-18 16:51, branch `fix/macos-interface`: read network interfaces with `ifconfig` on macOS, so Tailscale mode can start there. Evidence: ruff, pyright and 3,434 of 3,435 Python tests pass on a Mac (the other is the Planned item, which also fails on `main`); CI runs the suite on macOS; a Mac joined a hub in Tailscale mode with this code. Ships with the next version.
