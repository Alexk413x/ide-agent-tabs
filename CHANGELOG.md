# Changelog

Each entry names the Claude Code plugin version (`claude-plugin/.claude-plugin/plugin.json`) and the
bundled IDE versions when they change. Tags are `ide-agent-tabs--v<version>`.

## 0.14.17

Plugin and MCP server 0.14.17. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Fixed

- A message from an idle Rex host arrives within about a minute. It waited until this machine sent that host a
  request, because this machine pulled only from a host used in the last 30 minutes.

## 0.14.16

Plugin and MCP server 0.14.16. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Fixed

- A WSL guest keeps its link to the Windows host after the terminal that started its server closes. The server kept
  that terminal's interop socket, so it could not start any Windows program afterward.

## 0.14.15

Plugin and MCP server 0.14.15. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Fixed

- A Mac reaches other machines when Apple's Python starts the shared server. That Python has no TLS 1.3, so every
  connection to another machine failed and its sessions showed as offline. The server starts under the network
  listener's interpreter, and the listener replaces a server that has no TLS 1.3.

## 0.14.14

Plugin and MCP server 0.14.14. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Fixed

- A session start replaces an older network listener also when the hook's Python has no TLS 1.3, as Apple's does.
  The upgrade runs under the listener's own interpreter.

## 0.14.13

Plugin and MCP server 0.14.13. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Changed

- A session start replaces a network listener that runs an older version, when a replacement can start.

### Fixed

- A delivered message draws as a card in a Claude Code session.
- A Rex machine can message a session in a WSL guest without the guest listing it, and the reply shows under
  the name that the sender addressed.
- A message that arrives before a WSL guest links is held and delivered in order.
- A Rex sender gets a notice when the other machine refuses a message, and no notice for one that arrives.
- A dropped request is noticed also on a high file descriptor.

## 0.14.12

Plugin and MCP server 0.14.12. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Changed

- A hand-off keeps the old tab open until the old session replies with the word "stopped", and a session
  cannot start a second hand-off while one is unfinished.
- Resuming an expensive session needs a second, confirming call from the same session.
- Completed listings go to `audit-listings.jsonl`, so they do not rotate other audit lines out.

### Fixed

- A message from a Rex host keeps its id, also when a WSL guest receives it, so replies match.
- Queued messages are read in send order, so a small message does not pass a large one.
- A message that answers another renders as a peer card.

## 0.14.11

Plugin and MCP server 0.14.11. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Fixed

- On macOS, Agent Tabs reads network interfaces with `ifconfig`. Before, it found no interface for the
  machine's own address, so `net status` reported "no network interface is known to carry" a working
  Tailscale address and LAN mode could not tell a VPN or VM interface from a real one.

## 0.14.10

Plugin and MCP server 0.14.10. The IDE packages stay at VS Code 0.1.41 and JetBrains 0.4.23.

### Added

- `agent-tabs connector enable|disable|status|serve|pair|revoke`, phase 1 of a Claude Duet connector. It
  is a remote MCP server with built-in OAuth and a pairing code that lists and messages sessions through
  the local shared server. It is off until you run `connector enable` in your own terminal and type yes,
  and `connector disable` closes it at once. It answers only Anthropic's published outbound addresses,
  apart from the pairing page, and logs every message it sends to `connector/sends.jsonl`. Nothing
  starts it yet. See "Claude Duet connector" in `docs/design.md`.
- `agent-tabs connector machines [allow|deny <machine>]`, a list of the machines Claude Duet may reach
  through the connector. Hub members and WSL guests start allowed; peers trusted by hand, Rex hosts and
  unknown machines start denied, and allowing one needs `yes` typed in your own terminal. The connector
  drops denied machines' sessions from `list_sessions`, refuses sends to them before they leave, withholds
  their messages from `read_messages` and `wait_for_message`, and adds a
  `list_machines` tool and a `machine` filter on `list_sessions`. Every message it forwards starts with a
  line saying it came from Claude Duet.

## 0.14.9

Plugin and MCP server 0.14.9, with VS Code 0.1.41 and JetBrains 0.4.23.

### Added

- Remote tabs through Rex. Agent Tabs can open, list and close agent tabs on another machine through the
  Rex connection between the two machines, with no Agent Tabs network. Add the Rex host labels to
  `rexHosts` in `config.json`, such as `["Office Pc"]`, then call `open_tab` or `close_tab` with `host` set
  to the lowercase label, such as `office-pc`. A trusted network peer with that label still wins while the
  network is on. The tab runs Claude Code or Codex with a pinned permission mode, takes its task as the CLI
  prompt, and its message tools ask for permission. `list_tabs` shows these tabs with `remote` and
  `via: "rex"`, and marks a host that does not answer as `offline`. `agent-tabs setup` lists `rexHosts`.
  `send_message` reaches such a tab only when both machines also share an Agent Tabs hub.
- Rex hosts in detection and the settings pages. `detected.json` has a `rexHosts` list of `{label, host}`,
  one for each host that `rex hosts --json` reports, and `agent-tabs setup` shows a "Rex hosts" block with the
  `host` value to pass to `open_tab` and whether `rexHosts` lists each host. The VS Code extension has the
  `ideAgentTabs.rexHosts` setting and the command Choose Rex Hosts…, and the JetBrains settings page has a
  Rex hosts row with a check box for each host. Listing a host in `rexHosts` stays the user's choice.
- The Rex link: messages and the session list between machines that share only Rex. The other machine sets
  `"rexInbox": true` in `config.json`, and this machine lists it in `rexHosts`. `open_tab` with a prompt then
  goes through the other machine's own Agent Tabs, which applies its member folders, its pinned launch and its
  remote-origin record; `send_message` and replies travel both ways, and `list_sessions` shows the other
  machine's sessions. Agent Tabs carries the existing peer requests as files with `rex cp`, and the calling
  machine does all the copying, because a Rex host connection runs in one direction. A message arrives within
  about 3 to 15 seconds. When the other machine has no inbox, `open_tab` and `close_tab` fall back to the
  direct Rex route; a refusal that the other machine answers is final. `rexInbox` is off by default.
- Registered agents connect through the stdio bridge. Antigravity CLI, OpenCode, Grok Build, Pi, Hermes,
  Qwen Code, Goose, and a Codex or Copilot CLI session registered outside a tab now run the bridge to the
  shared server in place of a standalone server. Each session costs one small process, about 20 MB
  resident, in place of about 35 to 41 MB. When no shared server answers, the bridge runs the standalone
  server inside its own process and logs one line. `"sharedTransport": "http"` in `config.json` keeps the
  standalone entries. A plugin update, or a change to the setting or the port, rewrites the entries at the
  next Claude Code session start; otherwise run `sync-ides --register` again.

### Fixed

- On Windows, the process start lookup reports a process that has exited as gone, even while another
  process still holds a handle to it. Before, the server could treat an exited peer as still running.
- The bridge starts the shared server when it runs from the server copy under the Agent Tabs home. Before,
  it looked for the launcher in a folder that does not exist in the copy, so a Codex tab's bridge could
  not start a stopped server.

## 0.14.8

Plugin and MCP server 0.14.8, with VS Code 0.1.40 and JetBrains 0.4.22.

### Added

- A fixed place for new tabs. `"tabRouting": "fixed"` with `"tabHost"` in `config.json` opens every new tab
  in the terminal or IDE that `tabHost` names, such as `rex`, `ghostty` or `vscode`, unless the call names an
  `ide`. A tab that another machine opens follows the same setting, so it no longer lands in whichever IDE
  runs on the receiving machine. When the host can't take the tab, the `project` order applies and the
  reply's `note` says so. The VS Code and JetBrains settings pages show **Tab host** above **Open new tabs
  in**, which gains **Always the tab host**.
- `close_tab` with `host` closes a tab that this machine opened on a trusted peer. The receiving machine
  accepts the close only for tabs that the same machine opened.

### Fixed

- `open_tab` with `host` toward a machine on 0.14.6 or earlier failed with "the peer sent an invalid frame:
  connection closed mid-frame". The older listener closes the connection on an `open` that names its sender,
  and the retry without the sender ran only after an answered refusal. The sender reads a connection that
  closes where the reply starts as a refusal with no reason, so the retry runs and the tab opens.

## 0.14.7

Plugin and MCP server 0.14.7, with VS Code 0.1.39 and JetBrains 0.4.21.

### Added

- A local endpoint and a stdio bridge. The shared server opens a Unix socket (Linux, macOS) or a named pipe
  with a fixed pool of 64 instances (Windows), and a bridge relays an agent's MCP stream to the server over it.
  The bridge falls back to loopback when the endpoint fails or the pool is busy. Claude Code sessions, Codex
  tabs (in a terminal, in VS Code and in JetBrains) and Copilot CLI tabs use the bridge. It is on by default.
  `"sharedTransport": "http"` in `config.json` turns it off: the server then opens no endpoint, tabs get their
  HTTP entries, and a Claude Code session's bridge relays over loopback. An absent key or an unknown value
  means `"pipe"`. The server reads the setting when it starts, and the VS Code and JetBrains extensions read it
  from `config.json` and have no control for it. A Copilot CLI tab connects through
  `~/.ide-agent-tabs/mcp/copilot-bridge.json`, which the server writes beside `copilot-http.json`. On Linux
  and macOS the server reads the connecting process's pid from the kernel and binds it to that process's
  start time, and it drops a request from a process that has exited. On Windows the pipe reports the pid of
  the process that opened it, which the server treats as a strong hint, not proof. Antigravity CLI,
  OpenCode, Grok Build, Pi, Hermes, Qwen Code, Goose, and Codex or Copilot CLI sessions registered outside a
  tab keep their own stdio server and never connect to the shared server.
- The WSL link. The Agent Tabs server in a WSL distribution links to the server on its Windows host, so WSL
  sessions use the host's hub with no setup inside WSL. WSL and Windows sessions on one machine list and
  message each other, WSL sessions list and message sessions on the other hub members, and the other
  members list WSL sessions as sessions of that machine and can open tabs in WSL folders. The link is one
  Windows process that stays open and talks over standard input and output, so it needs no port and works
  in every WSL networking mode. It runs while the host's network is `lan` or `tailscale`, the
  distribution's own network is `off`, and both sides run 0.14.7 or later.
- `agent-tabs net wsl [on | off | status]`, the `network.wslLink` setting, and `wsl link:` and
  `wsl guests:` lines in `net status`.
- `send_message` takes the name that `list_sessions` shows for a session on another machine, such as
  `worker-1 [3fa9c1]@laptop`, as well as its id.
- Windows Terminal tabs from a server inside WSL 2. The tab runs the agent in the distribution through
  `wsl.exe` and the new `agent-launch.wsl` wrapper, and `list_tabs` and `close_tab` work from the Linux
  side. `"windowsTerminalProfile"` in `config.json` picks the Windows Terminal profile for these tabs.
- The Rex terminal driver. `open_tab` opens a tab in the Rex app through its `rex` command, on Windows and from
  WSL, `list_tabs` and `close_tab` work, and the wake line can be typed into the tab. `"terminal": "rex"` picks
  it, it comes last in every default order, and `"terminalWindow": "dedicated"` uses a Rex session named
  `agent-tabs`.
- Remote-WSL windows. Inside WSL, an editor that bundles its own remote support, such as Antigravity, starts as a
  Remote-WSL window on the folder, so its extension runs in the distribution. A stale `remote-cli` launcher is
  ignored.
- `"startIde"` in `config.json` names an IDE that `open_tab` starts, before it falls back to a terminal, when no
  running IDE has the project.
- `agent-tabs setup [--json]` reports the terminals and IDEs that this machine offers, why a terminal isn't
  available, which terminal an `open_tab` without `ide` would use, and the tab settings. It starts nothing.
  The `setup` skill runs it first.
- Each terminal driver gives a reason when it isn't available, and the `terminal <name> is not available` error
  carries it.
- Ghostty in WSL starts on the NVIDIA adapter (`MESA_D3D12_DEFAULT_ADAPTER_NAME=NVIDIA`) when the distribution has
  one. WSL's default adapter is often an integrated GPU that offers OpenGL 4.1, and Ghostty needs 4.3. A value
  you set stays.
- `newWindow` in `open_tab`. `true` opens a new IDE window at `path` and puts the tab there. The IDE is the one
  that `ide` names, else the caller's IDE, else `startIde`, else the best-ranked running IDE. When a window of
  that IDE already has exactly that folder open, the tab opens there and `note` says so, because editors focus
  that window instead of opening a second one. A remote open with `host` refuses `newWindow`. Without
  `newWindow`, `open_tab` never starts a second window of an IDE that runs.
- `close_window` closes the VS Code or JetBrains window that has a folder open, only when no agent tab is
  left in it; a window that still holds agent tabs stays open and the error says how many. `close_tab` takes
  `closeWindow: true` to close the tab's window as well once its last agent tab is gone. A terminal window
  closes by itself with its last tab, so `close_window` leaves terminals alone. An IDE plugin from 0.14.6 or
  earlier keeps the window open and the reply says to update it. Only local sessions can call `close_window`.

### Changed

- The Claude Code server entry is a stdio command, `mcp/launch/agent-bridge --port <server_port>`, in place of
  an HTTP entry with a headers helper. Each Claude Code session runs one bridge process, about 21 MB resident
  and 9 MB private on Linux, and about 21 MB working set and 12 MB private on Windows, plus `cmd.exe` and
  `py.exe` in front of it. A tool that copies the old HTTP entry into another session needs an update, because
  the entry has no URL or headers helper to copy. `headers.py` stays for a Codex tab's HTTP entry.

### Fixed

- A Claude Code tab that a hub member opens can read its task and answer. Its launch pre-allows four of
  this plugin's tools (`read_messages`, `send_message`, `wait_for_message`, `list_sessions`), and every
  other tool still asks. Before, the tab stopped at a permission prompt on `read_messages` and never read
  the task. The tab may message the machine that opened it, and no other machine, and `list_sessions` shows it
  that machine's sessions only. The outbound folder list doesn't apply to these messages. `open_tab` with `host`
  and the other network tools stay refused to it. The `open` request carries the opener's session, so the task
  arrives from an address the tab can answer, `<id>@<label>`, instead of `<label>-remote`. A peer on 0.14.6 or
  earlier refuses that field, so the sender asks again without it, and the task then arrives from `<label>-remote`.
  Such a tab can't message or list the other sessions on the machine it runs on.
- A tab for a project that is open in more than one window goes to the caller's window, then the focused
  window, then the window focused last, then the most recently started one. Before, it went to the most
  recently started window. This applies with and without `ide`. The deepest project that contains `path`
  still comes first.
- The VS Code extension reports the window focus as `focusedAt`, so the server can tell which window the user
  used last while another application, such as a terminal, has focus. Before, `focused` was `false` for every
  window then.
- `open_tab` opens the platform's default terminal when `config.json` names a terminal that the server
  can't drive or that isn't available, and `reason` says so. Before, it returned an error. It still
  returns an error when no terminal is available.
- A server in WSL picks Windows Terminal, then tmux, WezTerm, kitty and Ghostty as its default terminal.
  Before, it used the Linux order, which has no Windows Terminal.
- `net tailscale on` creates the machine's network identity when it has none. Before, it stopped and asked
  for `net lan setup --openssl`. In WSL without Tailscale, the error says to run the command on the Windows
  side.
- The notice on received messages says that they come from this machine or a connected one. Before, it
  said "on this machine" for a message from another machine.
- A command that looks for the shared server finds it by the state files in the home, so a server on a
  port other than the one last recorded in `mcp/port.json` is found.
- A hub member that joins or is introduced with a WSL guest label (`wsl` or `wsl-<distro>`) or `windows`
  gets another label, such as `peer-wsl-ubuntu`, so it never takes over a linked guest or the name a guest
  gives its host. A send to a label that a peer and a linked guest share is refused and names the label to
  rename. A guest names its host `windows-host-2` and so on when the shorter names are taken.
- A WSL guest that said goodbye or stopped polling frees its place, so new guests can link after eight
  have come and gone.
- On Windows, finding the process that holds a shared-server connection is faster when many sessions call at
  once. The server reads the connection table of the client's address family first, compares rows without
  building them, and lets lookups that wait for one table read share the next one. A lookup never uses a read
  that began before it. With 40 lookups at once, 1,000 lookups took 0.73 s against 4.75 s before.

### Security

- The shared server checks which process holds the client end of each connection, on Linux, Windows
  and macOS, and treats a session as started by a peer when that process descends from a tab a peer
  opened. Before, a session a peer started could read the local token, call the server without a pid
  header, claim any folder, and be treated as local, which let it call other machines. Other platforms
  keep the header-based check.
- The headers helper, the `SessionStart` hook and the listener send the local token or the ingress
  credential only to a shared server that proves it can read this user's token file: `/health`
  answers a random challenge with an HMAC of the challenge, port and pid keyed by the token. Before,
  any local process that bound the port after the server stopped could answer `/health` with the pid
  in the state file and receive either one. A server from 0.14.6 or earlier answers no challenge; a
  newer build and `server stop` still replace or stop it with only its own shutdown token.
- The default member folder is never the home folder, a folder that holds it, a drive root, `/`, or a
  top-level system, users or mount folder such as `/usr`, `/tmp` or `/mnt`. When no narrower folder
  fits, as for a session at the home folder, `net discoverable on`, `net hub join`, `net hub create`
  and the 0.13.0 migration set no member or outbound folder and say how to add one. Before, a session
  at the home folder or a root shared that whole folder with every hub member. `net folders add`
  refuses such a member folder, and `net folders` warns about one already listed.
- The shared server refuses `/net/link` to a process that descends from a tab a peer opened, by the
  process that holds the connection and by the pid it claims, and every link call but `hello` must carry
  the guest's current session.
- The machine a session a peer started may answer is the opener of the tab that the process holding its
  connection descends from. When its headers name another opener, it may answer none.
- An open that a member sends to a WSL folder counts toward the host's tab and hourly limits for that
  member, so the guests add no budget of their own.
- A peer's open never starts the IDE that `startIde` names.

## 0.14.6

Plugin and MCP server 0.14.6, with VS Code 0.1.38. JetBrains is unchanged (0.4.20).

### Fixed

- A listener start replaces a shared server that runs an older version than the installed plugin.
  This covers `net lan start` and the login task, `net lan on`, `net tailscale on`,
  `net discoverable on`, `net hub join` and `net hub create`. Before, an update moved the listener to
  the new build and left the old shared server running, so requests from another machine reached
  old code. A server of the same or a newer version keeps running.
- The listener refuses to forward a request to an older shared server that still holds the port,
  and logs its version.
- The VS Code status bar tooltip shows its icons in remote windows.

### Added

- `/health` reports the shared server's build. `net status` prints `shared server:` and
  `shared server build:`, and says when the build differs from the installed one.

## 0.14.5

Plugin and MCP server 0.14.5. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Added

- Tailscale mode. `agent-tabs net tailscale on` runs the listener, the join service, hubs and pinned
  mutual TLS on the machine's Tailscale address, so members reach each other away from the home
  network. `net tailscale off` or `net lan on` switches back. LAN mode's behaviour does not change.
- In Tailscale mode, `net find` and the joins take candidates from the user's own tailnet devices
  and probe each with pinned TLS. Each connection and each dial passes an owner check from
  `tailscale whois`: one untagged node, not shared in, owned by this machine's Tailscale user.
- A hub member's stored address moves to its Tailscale address after a pinned check there matches
  its device id.
- A join between machines in different modes is refused with `network-mode-mismatch`.
- The Windows firewall rule for Tailscale mode admits the listener from `100.64.0.0/10` on the
  Tailscale interface only.

### Fixed

- The stress test gives each HTTP session a real owner process, so the liveness sweep no longer ends
  its sessions mid-run.

## 0.14.4

Plugin and MCP server 0.14.4. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Added

- Update during a join. The join hello carries the plugin version. When the other machine is newer,
  `net hub join` and `net hub create --with` run this install's own update command, restart the
  listener on the new build and retry the join once. A machine that a newer machine joins updates
  itself from its own marketplace, at most once per peer per hour and six times an hour, logs each
  attempt and sends local sessions a notice. A peer never names a source, a version or a command.
  `net auto-update on|off|status` sets `network.autoUpdate`, which defaults to on. A Codex install
  gets the manual command.
- `net folders --outbound` lists and edits outbound folders. `list_sessions` warns when this session's
  folder is outside them.
- A message from another machine carries the sending session, so the recipient can answer it at
  `<id>@<label>`. A peer on 0.14.3 or earlier gets the send once more in the older form.
- The Messages pane lists sessions on other machines under a `<label> (remote)` box, and stores sends
  to another machine in the sender's history.

### Fixed

- The login task's launcher is rewritten when the plugin updates, so login no longer starts an older
  listener build.
- The listener answers a `net find` solicitation at once, so `find` hears announcements.
- A new member's sessions appear as soon as it joins, not after the next 60 s poll.
- `net lan start` waits up to 20 s for a slow listener start. `net status` shows
  `serving joins: starting` for the first 15 s.
- A failed scheduled read of the network id keeps the last id for up to 120 s instead of closing the
  network gate.
- The message band's Open shows the message that raised it, and the band draws in the theme colours.
- A session that shares a tab but is not its driver shows the message notice.
- The 20-a-minute mailbox limit counts each session, not a sender id that many sessions share.
- The by-name history match no longer pulls in an earlier session's messages.

## 0.14.3

Plugin and MCP server 0.14.3. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Fixed

- `net hub join` and `net hub create --with` join a device that `net find` verified by probe. The
  listener spaces connections from one address by 1 second, and the join dialed inside that interval
  and failed with "the connection failed". The dialer waits and dials once more.
- `net find` lists a device that this machine still holds as a hub member when that device lost its
  own hub record. The member check failed and the join check never ran. `member: yes` now means the
  pinned mutual TLS check passed.
- A listener started by an older plugin version is restarted by `net lan start`, `net lan on`,
  `net discoverable on`, `net hub join` and `net hub create --with`. `net status` and
  `net discoverable status` print the listener's build and print `serving joins: yes` only when the
  running listener serves joins.
- A session forked from a tab, or started headless from it, gets its hook messages in its own mailbox,
  not the tab's.

### Added

- The join service logs each refused connection with its address and the reason, at most one line a
  minute per address.
- `net find` records the UDP datagrams it receives in `cli.log`.

### Changed

- Releases: a merge to `main` that keeps the version releases nothing. The release workflow tags the
  version and rebuilds the `release` branch only when `main` carries a version that has no tag.

## 0.14.2

Plugin and MCP server 0.14.2. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Removed

- `privacyPolicyUrl` from `claude-plugin/.claude-plugin/plugin.json`. The plugin schema has no such key,
  so a marketplace sync stripped it and reported a warning. The README Privacy section stays.

## 0.14.1

Plugin and MCP server 0.14.1. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Changed

- When a hub member refuses an open because the folder is outside its `network.memberFolders`, the
  requesting agent gets the reason: `<label> refused: <path> is not in that machine's member folders.
  Its user can add it there with agent-tabs net folders add.` The requesting machine writes this text
  itself. A refused reply carries an optional `reason` from a fixed list, which holds only
  `folder-not-allowed`. Other refusals keep the generic text. The receiving machine's notice is unchanged.

### Removed

- `net hub join --address` and the `<device id>@<address>` form of `net hub create --with`. Every join
  finds the device with `net find`.

## 0.14.0

Plugin and MCP server 0.14.0. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Changed

- The network code checks the mode through one transport layer, so a later Tailscale mode can plug in.
  `config.json` accepts `network.memberFolders` and `network.allowedNetworks`.
- `net status` shows the hub and the member folders. A hub member's row in `net status` reads
  `grants: hub member`.
- With `host` toward a hub member, `open_tab` takes an absolute folder path on that machine in `path`
  instead of a folder alias.
- The `open_tab` tool text describes the member form of `path`.
- `net hub join <device id>` and `net hub create --with <device id>` find the address through `net find` when no address
  is given. `--address` and `<device id>@<address>` still work and skip the search.
- Pairing failure counts and locks are kept per remote address in `net/pairing.json`. Three failures from one address lock
  that address for an hour and leave every other address free. A join attempt that fails after it was admitted counts as a
  failure, except a hub mismatch, a local save error and a busy server. A `net find` probe of a discoverable machine ends
  cleanly and never counts, so repeated finds no longer lock the finder's address. A join server takes one join at a
  time. The minimum gap between connections is kept per address. `net status` lists the locked addresses.

### Added

- `policy.json` accepts an optional `hub` object (`id`, `name`) and a `member` flag on a peer.
- A hub member has one role with no per-peer grants. It lists every live session in the inventory, messages
  any live session, and opens `claude` or `codex` tabs in an absolute folder path inside this machine's
  `network.memberFolders`. A path outside the list is refused with `folder-not-allowed`, and every local
  session that no peer opened gets a message that names the folder and `agent-tabs net folders add <path>`.
  The message omits the path and the command when the path is not an existing folder or holds shell
  syntax or control characters. A member gets at most one such message per hour, whatever path it names, and each
  refused open counts against its `opensPerHour` limit.
  The tab keeps this machine's permission mode, and the request cannot name one.
- The inventory reply to a hub member carries the machine's member folders in an optional `folders` list.
  The open request carries an optional `path` in place of `folder`.
- `agent-tabs net hub create [--name <name>] [--folder <session folder>]`, `net hub status` and
  `net hub leave`. `hub create` sets `network.memberFolders` and `network.outboundFolders` to the folder
  one level below the drive root, `/` or the home folder when they are empty. `hub leave` removes the hub
  and its members from this machine and raises the policy generation.
- `agent-tabs net folders`, `net folders add <path>` and `net folders remove <path>` change
  `network.memberFolders` with no typed confirmation.
- `agent-tabs net discoverable on` sets `network.discoverable` and keeps the listener serving open joins on port 47830
  across restarts. `off` stops serving joins and leaves members connected. `net off` also sets it to false.
- `network.allowedNetworks` is enforced. The listener drops member connections and joins on a network that is not
  listed, and `net status` reports "this network is not in network.allowedNetworks". When the network id can't be read,
  the network counts as not allowed. `agent-tabs net networks`, `net networks add` and `net networks remove <id>` change
  the list. `discoverable on`, `hub join` and `hub create --with` add the current network.
- A network id is the profile name, the subnet and the default gateway's MAC address on Windows, and the gateway MAC
  address and subnet on macOS and Linux. On Windows the MAC comes from `Get-NetNeighbor`, with `arp -a` as the fallback.
  When neither returns it, the id uses the profile name and the subnet only, and the listener logs that. A stored entry
  in the older name-and-subnet form no longer opens the gate while the gateway MAC is readable, because another network
  can share that name and subnet. `net networks` says so, and `discoverable on`, `hub join` and `networks add` replace
  the entry with the new id in `config.json`. The listener doesn't rewrite it.
- `agent-tabs net hub join <device id> --address <IP>` and `net hub create --with <device id>@<IP>` join a discoverable
  machine over TLS pinned to the expected device id, with no token and no approval. Machines in different hubs refuse
  with `already-in-another-hub` and save nothing on either side. Both sides save each other as hub members with
  `maxTabs` 4, `opensPerHour` 30 and `messagesPerMinute` 60. The hub message carries the hub id and name, a random
  32-byte `hubKey` and the other members. The joining machine stores the member list and the key in `net/hub.json`.
- The firewall helper creates a second rule, `Agent Tabs LAN discovery`, for UDP port 47831 in the same elevated run as the
  `Agent Tabs LAN` rule, so one Windows prompt covers both. `net off` removes both.
- `net folders add|remove`, `net networks add|remove`, `net discoverable on|off`, `net hub create|join|leave`,
  `net revoke` and `net grant` refuse when the calling process descends from a session that another machine opened.
- The listener announces itself over UDP port 47831, once at start, on every address change and every 30 seconds. Each
  announcement goes to the multicast group 239.255.47.31 (TTL 1, from the bind interface) and to the subnet broadcast
  address. Receivers drop duplicates by a random 16-byte announcement id and read each datagram strictly: at most
  1200 bytes, JSON, exact keys and a version field. A join announcement (`kind` `join`) goes out only while the machine is
  discoverable and carries `v`, `kind`, `id`, `deviceName`, `deviceId`, `hubId`, `hubName`, `port` and `transport`. It
  carries no token, path, session name or user name. A member beacon (`kind` `member`) goes out from every hub member and
  carries `v`, `kind`, `id`, `hubId`, `deviceId`, `port`, `ts` and `mac`, an HMAC-SHA256 under the hub key. Receivers ignore a
  beacon for another hub, with a bad MAC, with a `ts` more than 120 seconds from their clock, or older than the last one
  accepted from that device. Nothing is sent or read while LAN mode is off or the current network is not in
  `network.allowedNetworks`.
- A member beacon that names a new address for a known member starts one pinned mutual TLS check per device and address
  every 60 seconds. The address in `policy.json` and `net/hub.json` changes only after that check matches the member's
  certificate.
- At start the listener asks each member's last known address for an inventory, and `net hub status` shows each member as
  online or offline from that result and from received beacons (`net/presence.json`).
- `agent-tabs net find [--json] [--bind <address>]` lists the devices on the local network. It listens for announcements for
  up to 10 seconds. When nothing is verified within 5 seconds it connects to TCP ports 47829 and 47830 on each address of the
  /24 that holds the bind address (64 connections at a time, 300 ms each). It lists a device only after verification:
  pinned mutual TLS on port 47829 for a hub member, and TLS on port 47830 with the certificate's device id matching the
  announced one for a discoverable machine. Each row shows the device name, device id, address, hub name or `no hub`,
  whether it is a member and the source (`multicast`, `broadcast`, `probe` or `remembered`). A warning line appears when
  two rows share a name. When nothing is found, the message names the likely causes, says that Wi-Fi client isolation
  blocks all traffic between devices, and points to Tailscale mode.
- A device that joins a hub through one member is introduced to every other member over pinned mutual TLS. Each member
  saves it with the member role and posts "`<name>` joined from `<address>`" to its local sessions. The joining device
  pins and saves the members from the hub message, and the hub message now carries the key epoch. An introduction is
  accepted only from a pinned member of the same hub, only for a valid certificate that matches the device id and a private
  address, and never turns an existing non-member peer into a member.
- `net revoke <label>` on a hub member also tells every other member to remove it, replaces the hub key and sends the new
  key to the remaining members. After that, requests from the removed device are refused at once on every reachable
  member, and on an offline member once the queued removal arrives. A message that names the receiving device is
  refused, so a member cannot be removed by a message sent to itself. Each member remembers the removed device, so a
  late introduction can't add it again.
- The hub key has an epoch in `net/hub.json`. A member accepts a new key only when `(epoch, key)` is higher than its own, and
  answers with the version it holds, so two members that replace the key at the same time end with the same one. Beacons
  under an older key are ignored.
- `net hub leave` tells each member over mutual TLS before it clears local state. The member with the lowest device id
  that answers removes the leaver, replaces the key, and sends the removal and the new key to every other member. When no
  member answers, `net hub leave` says the key is not replaced yet.
- A member that is offline during an introduction, a removal or a key change gets it later. The listener keeps the
  undelivered changes in `net/hub.json` and retries every 60 seconds for up to 14 days.
- Three new peer requests, `introduce`, `remove` and `rekey`, carry these changes. Only a pinned hub member can send them.

- Machines paired with 0.13.0 become members of one hub on the first `net` command or listener start of this version. Each
  pinned peer keeps its key and label, loses its old grants and gets the member role. Both machines derive the same hub id
  from the lowest device id among them, and a queued `rekey` leaves them with one hub key. The same step adds the current
  network to `network.allowedNetworks` when it is empty, sets empty `network.memberFolders` and `network.outboundFolders`
  to the default folder, and posts one notice to the local sessions that lists the moved machines and names `net revoke`.
  `net/hub-migration.json` records that the step ran.

### Removed

- The `net pair` command, with `--invite`, `--join` and `--serve`, and the `atp1-invite:` invitation line. The hub flow
  (`net discoverable on` on one machine, `net hub join <device id>` or `net find` on the other) replaces it. `net status`
  no longer shows a `last pairing` line.

### Fixed

- When the machine's own address changed (a DHCP renewal, or a new Wi-Fi on an allowed network), the listener stopped and
  nothing rebound it, and `net find`, `net discoverable on` and `net hub join` used the stale `network.bind`. The listener
  now takes the new private address on an allowed network, saves it as `network.bind`, rebinds the member socket, the join
  server and the beacons, and sends a member beacon. When no address on an allowed network appears within 2 minutes, it
  stops as before. The commands use the current address when the saved one is gone.
- Mutual TLS with two or more pinned peers failed for one of them, because every device certificate has the subject
  `CN=agent-tabs` and OpenSSL picked the wrong certificate as the issuer. The TLS contexts now accept the exact pinned
  certificate as the trust anchor.

## 0.13.0

Plugin and MCP server 0.13.0. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Changed

- Agents run pairing end to end. `net pair --invite` starts a background listener and prints an
  invitation; the agent sends it to the session on the other machine, which runs
  `net pair --join <invitation>`. No windows open and you type nothing. See
  [Joining a hub](docs/design.md#joining-a-hub).
- The invitation pins the inviting machine's full device id and carries a secret token that never
  crosses the network. The six-digit code, `net pair` without `--invite`, and `--peer` are gone.
  Pairing protocol version 2 doesn't pair with 0.12.0.
- Pairing turns the listener on and registers it to start at login on both machines. `net status` shows
  the last pairing result.
- `--bind <address>` picks the address on a machine with more than one.

### Added

- `agent-tabs net rename <label> <new label>` changes a peer's label.
- The `network` skill suggests machine names built from the device names, with a free-form answer.

### Removed

- The pairing windows, the `agent-tabs` command shim in `~/.ide-agent-tabs/bin` and the offer to change
  the PATH.

## 0.12.0

Plugin and MCP server 0.12.0. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Added

- `agent-tabs net pair` connects two machines in LAN mode from one command. An agent runs
  `net pair --invite` on one machine and carries the invitation line to a session on the other, which
  runs `net pair --join <line>`. Without agents, run `net pair` on one machine and
  `net pair --peer <IP> --token <token>` on the other. Each machine opens a window that shows a
  six-digit code; you type the code shown on the other machine's own screen, then approve one summary
  of the label, grants (none by default), listener and login task. See
  [Joining a hub](docs/design.md#joining-a-hub).
- `net pair` creates the identity, checks the network and installs an `agent-tabs` command in
  `~/.ide-agent-tabs/bin`, and offers to add that folder to your PATH.
- The `network` skill leads with pairing.

### Changed

- The Windows firewall rule `Agent Tabs LAN` admits the listener and pairing ports (47829 and 47830)
  from the interface's subnet on the Private profile, through a fixed PowerShell helper that checks its
  values and reads the rule back. Each machine adds it once, with one UAC prompt. Later pairings and
  listener starts read the rule and show no prompt while it matches.
- The pairing summary turns the listener on and starts it at login by default, so paired machines stay
  connected after a restart.
- The setting `network.deviceName` sets the name a machine shows when pairing.

### Security

- Pairing uses short-authenticated-string numeric comparison (commit, then reveal) followed by mutual
  TLS 1.3 pinned to the two certificates just exchanged. An invitation only says where to dial; the
  typed code decides who the peer is. Agents never see the code, and the skill refuses to relay one.
- One pairing window at a time and 3 per hour; three wrong codes or `no` answers lock pairing for an
  hour. Pairing runs only on Private networks, to private addresses on the same subnet.
- A widening `net` command started without a terminal opens a new window for you to answer in, with a
  desktop notification. Started with administrator rights, it stops and asks for a normal terminal.
  Windows without UAC, and the built-in Administrator account, aren't supported.

### Not yet tested

- Pairing between two real machines, the elevated firewall helper and the at-login task.

## 0.11.0

Plugin and MCP server 0.11.0. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Added

- LAN mode, off by default: open Claude Code and Codex tabs on your other machines on the same local
  network, and message sessions there. Each machine pairs with each other machine by importing its
  certificate and checking its full device id. Machines connect over mutual TLS 1.3 pinned to those
  certificates. Pairing grants nothing: each machine lists the folders, agents and models each peer
  may use. See [Network](docs/design.md#network) and the `network` skill.
- `agent-tabs net` commands: `lan setup`, `lan on`, `lan start`, `lan stop`, `id`, `trust`, `grant`,
  `revoke`, `off` and `status`. Commands that widen access need typed confirmation in a terminal and
  show a desktop notification.
- `open_tab` takes `host`, a peer's label, with a folder alias from that peer's grant.
  `send_message` takes `<session>@<label>`. `list_sessions` and Claude Code's `ListAgents` show peers'
  sessions under `<label> (remote)`.
- The `start_lan_listener` tool starts the listener after you have turned LAN mode on with
  `net lan on`.
- On Windows, `net lan on` adds a firewall rule for the Private profile and the trusted peers'
  addresses, with a UAC prompt. `--at-login` starts the listener at login.

### Security

- A tab a peer opens runs with permissions the receiving machine picks: Claude Code in `manual` (or
  `default`) permission mode, Codex with `workspace-write` and `on-request` approval in the granted
  folder. The task arrives as a peer message, not as your instruction.
- A session a peer started can't open tabs, resume, hand off or send to other machines.
- Every request and refusal is written to `~/.ide-agent-tabs/net/audit.jsonl`. `net revoke` and
  `net off` take effect at once.

### Not yet tested

- Two machines connected to each other, the Windows firewall step, and the at-login task. Every test
  so far ran on one Windows machine.
- macOS and Linux.

## 0.10.1

Plugin and MCP server 0.10.1. The bundled IDE packages are unchanged (VS Code 0.1.37, JetBrains 0.4.20).

### Security

- Jev refuses a `TYPESAFE_BASE_URL` that is not `https://`, unless it points at localhost, so the API key
  never travels unencrypted. A refused value is reported as an error; nothing is sent.

### Fixed

- The shared server ends a session it could not tie to a process after 30 minutes with no request, and
  ends a session whose process id was reused by another process. Such sessions used to stay listed until
  the server exited.
- A message to a session in a terminal that can't take typed input, such as Windows Terminal, no longer
  sets off 10 minutes of wake retries. The message waits for the session's next prompt or tool call.
- Tool calls over HTTP receive the request's `_meta`, so a Codex thread id names the session as it does
  over stdio.
- A YAML or TOML config that starts with a byte order mark no longer gets a second `mcp_servers`
  section when an agent is registered. The byte order mark is kept.
- The shared server converts `file:` roots with `urllib.request.url2pathname` instead of `nturl2path`,
  which Python 3.14 deprecates.

### Changed

- `scripts/check.mjs` runs the Python tests on an installed interpreter outside any virtual environment,
  so the tests that walk process ancestry pass on Windows after the type-check step creates `.venv`.
- Tests that start a shell no longer inherit the runner's standard input, and the wait-and-wake test
  waits for the wake instead of a fixed half second.

## 0.10.0

Plugin and MCP server 0.10.0, with VS Code extension 0.1.37 and JetBrains plugin 0.4.20 bundled.

### Upgrading from 0.8.0 or earlier

- Run `/ide-agent-tabs:setup` again after the update. This version no longer recognises or rewrites the
  registrations and hook entries that the Node server of 0.8.0 and earlier wrote, and no longer cleans up
  its files. Old Node hook entries in other agents' configs fail until you remove them.

### Security

- VS Code: in a workspace you have not trusted, the extension ignores workspace values of
  `ideAgentTabs.defaultAgent` and `ideAgentTabs.openOnStartup` and never opens an agent on startup,
  including for a folder that holds `.claude`. It opens once you trust the workspace. A workspace default
  is never copied to `~/.ide-agent-tabs/config.json`.
- JetBrains: a project you have not trusted no longer opens an agent on startup.
- Windows: an agent command that is a `.cmd` or `.bat` file gets its arguments and prompt quoted for
  `cmd.exe`, so no part of them runs as a command. A line break in an argument becomes a space.

### Changed

- `read_messages` and `wait_for_message` no longer lose messages when their result does not arrive. A
  read claims the messages. The session's next Agent Tabs tool call, or the agent's post-tool hook for
  the read, confirms the claim. An unconfirmed claim returns to unread after 10 minutes and is delivered
  again, so a message can arrive twice after a crash.
- The plugin works on Windows without Git Bash. The startup sync hook runs in PowerShell as well as `sh`,
  and `mcp/launch/agent-tabs.ps1` is the PowerShell form of the `agent-tabs` launcher. Goose hooks still
  need Git Bash, because Goose runs hooks with `sh -c`.
- Before the server changes another agent's config file, it saves the file as `<name>.agent-tabs.bak`
  beside it. It writes nothing when the content would not change.
- The server deletes handoff briefs 30 days after the old tab was confirmed stopped, Jev ledger lines
  older than 30 days, and merged Claude tab settings 30 days after the last live Claude session.
- The JetBrains plugin reads the `IDE_AGENT_TABS_HOME` environment variable, as VS Code and the server do.
- The VS Code extension activates after startup instead of with the window, and checks which agents are
  installed at most once every 30 seconds for the status bar.
- The Claude `Notification` hook also reports an elicitation dialog as waiting for permission.
- The release branch is published only after CI passes on `main`. CI also validates the plugin, checks
  that the bundled IDE packages match their sources, verifies the JetBrains plugin, and runs the
  JetBrains tests on Windows.
- The plugin has an icon and a privacy policy link. The root README says what leaves the machine.

### Fixed

- The shared server serves a client that sends no `MCP-Protocol-Version` header as protocol 2025-03-26.
  It used to refuse every request after `initialize` from such a client.
- A failure in the JetBrains terminal integration answers the request with an error and closes the tab.
  It used to leave the request unanswered and the agent in a tab attached to nothing.
- The JetBrains plugin rejects a NUL character in `args` and `prompt`, and clears inherited
  `IDE_AGENT_TABS_` variables in a new tab.
- A VS Code tab inherits the Agent Tabs data folder the editor was started with.
- The docs no longer say that Codex registration cleans `~/.codex/hooks.json`, or that
  `hooks/codex-hooks.json` holds hooks.

### Removed

- The migration from the Node server of 0.8.0 and earlier, the wake files only that server read, and the
  tests and CI job that ran against it.

## 0.9.11

Plugin and MCP server 0.9.11.

### Fixed

- Copilot CLI registration passes the selected Agent Tabs data folder to its MCP process and messaging
  hooks. Registration and removal preserve unrelated Copilot hook handlers and metadata.
- Copilot registration status detects entries that need the data-folder setting or refreshed hooks.

### Added

- Standalone Copilot CLI setup instructions that do not require starting Claude Code, with isolated
  checks and explicit support boundaries. Copilot plugin installation alone discovers skills; MCP and
  messaging hooks require the documented registration command.
- Regression tests for Copilot registration, hook preservation, Windows paths, and setup from the
  flattened release folder.

## 0.9.10

Plugin and MCP server 0.9.10, with VS Code extension 0.1.36 and JetBrains plugin 0.4.19 bundled.

### Changed

- Cleanup with no change in behavior. The server, both IDE plugins, the Claude Code mod and the scripts
  drop unused code and share helpers that were copied across modules. The shared HTTP server no longer
  carries an unused progress argument, and the IDE plugins no longer re-read their settings files on every
  menu refresh.
- Long functions split into smaller ones: the VS Code `activate`, `profiles.ts`, the Claude Code mod's
  `register`, the JetBrains settings panel and `AgentProfiles.kt`, and the server's handoff, hook, open,
  close and front-door code.
- The VS Code extension, the JetBrains plugin and the server log errors they used to swallow, in the places
  that already had a log. Which errors they catch, and what they return, does not change.
- The JetBrains HTTP handler cancels its 10-second timeout when the work finishes first, and answers an
  unexpected failure with "internal error" and logs the detail.
- The icons and launch scripts the two IDEs share live in `shared/`. `node scripts/sync-shared.mjs` copies
  them into each IDE, and `scripts/check.mjs` and CI fail when a copy drifts.
- Tests compare the constants that the server, VS Code and JetBrains duplicate, such as the Codex tab
  arguments, the Ori profiles and the request limits, and fail when they differ.
- The JetBrains plugin does its file reads and launch-script writes on a background thread instead of the
  UI thread, for both menu launches and `open` and `reveal` requests over HTTP.
- The JetBrains bundle-name, `copilot` and `claude` patterns now match ASCII letters only, as the VS Code
  and server patterns do, and the bundle-name pattern rejects a trailing newline.
- The messaging code logs failures it used to swallow, to stderr, once per distinct message.
- The `updatePlugins.xml` file that Gradle writes escapes the zip URL.
- The unit tests share fixtures and clean up their temporary folders.
- `scripts/check.mjs` runs every test in `scripts/test`. The IDE package hash now also covers the
  VS Code build files and the Gradle wrapper settings.
- `scripts/bump.mjs` validates `jetbrains/gradle.properties` before it writes any file.
- CI type-checks the VS Code extension and no longer runs a job only to find out that `vscode/` exists.

### Fixed

- The JetBrains plugin logs a warning when `detected.json` exists but does not parse.

## 0.9.9

Plugin and MCP server 0.9.9.

### Fixed

- The Claude Code mod keeps driving a tab after `/resume` and `/clear`. Claude Code 2.1.300 keeps the
  mod's `$.state` per conversation and fires no `session.start` for the conversation that follows, so the
  mod lost its session and stopped polling, beating and merging `ListAgents`. `/resume` also handed the
  tab back to the classic hooks. The mod now hands the tab back only when the session ends, and the first
  hook that needs it after a new conversation or a `/reload-plugins` starts it again and claims the tab.
- `/agent-messages` opens the pane after `/resume`, `/clear` or `/reload-plugins` instead of failing with
  "no command.run hook answered it". With the mod off, it says why.
- A presence beat that finds the claim gone, as after the server ended the session on `/resume`, claims
  the tab again.

## 0.9.8

Plugin and MCP server 0.9.8, with VS Code extension 0.1.35 and JetBrains plugin 0.4.18 bundled.

### Removed

- The **Launch through OpenRouter (Ori)** setting leaves both IDE settings screens: `ideAgentTabs.launchVia`
  in VS Code and the combo box on the JetBrains Agent Tabs page. The Ori entries, such as **Claude Code -
  Ori**, replace it; turn on **Show Ori agents** to list them. Both IDEs no longer write `launchVia`.
- `launchVia` stays a key in `config.json`. The server still reads it, and the IDEs still read an existing
  value, so `"launchVia": "ori"` keeps starting supported agents through Ori. Edit `config.json` to change
  it. `open_tab` still takes `via`, and `list_agents` still returns `launchVia`.

## 0.9.7

Plugin and MCP server 0.9.7, with VS Code extension 0.1.34 and JetBrains plugin 0.4.17 bundled.

### Added

- Two profiles that name their local backend replace `codex-local`: `codex-lmstudio` (**Codex - LM
  Studio**, `--oss --local-provider lmstudio`) and `codex-ollama` (**Codex - Ollama**, `--oss
  --local-provider ollama`). Both are Codex tabs with the Codex tab arguments, `-m` for the model and
  the shared HTTP server, as `codex-local` had.
- The `showLmStudioAgents` and `showOllamaAgents` settings in `config.json` (**Show LM Studio agents**
  and **Show Ollama agents**, off by default) list `codex-lmstudio` and `codex-ollama` under Codex, after
  its Ori entry, in `list_agents` and in the VS Code and JetBrains agent menus. `list_agents` returns
  each setting as `true` after `showOriAgents` only when it is on. Each IDE shows the settings as
  checkboxes next to **Show Ori agents**: `ideAgentTabs.showLmStudioAgents` and
  `ideAgentTabs.showOllamaAgents` in VS Code, and on the JetBrains Agent Tabs page.
- `open_tab`, `handoff`, `resume_tab` and the IDEs' `open` take `codex-lmstudio` and `codex-ollama`
  whatever the settings say.

### Changed

- Ori entries read `<agent label> - Ori`, such as **Claude Code - Ori**, instead of **Ori - Claude
  Code**, so every launch-mode entry reads `<agent label> - <mode>`. The `ori:<name>` names and
  `showOriAgents` stay.
- `list_agents` and the agent menus no longer list a local Codex row by default. Before, they listed
  **Codex (local)** (`codex-local`) for everyone; turn on **Show Ollama agents** to list its successor,
  `codex-ollama`.
- `codex-local` is an alias of `codex-ollama` wherever an agent name is accepted: `open_tab`, `handoff`,
  `resume_tab`, the IDEs' `open`, `defaultAgent`, closed-session records and the `list_sessions` order.
  An `agents.json` profile named `codex-local` is a custom profile, and the name then opens it.

## 0.9.6

Plugin and MCP server 0.9.6, with VS Code extension 0.1.33 and JetBrains plugin 0.4.16 bundled.

### Added

- The `showOriAgents` setting in `config.json` (**Show Ori agents**, off by default) lists Ori as a
  separate entry for each agent Ori can launch. With it on and Ori detected, `list_agents` puts an
  `ori:<name>` row right after each row with `ori: true`: `label` `Ori - <label>`, `command` `ori`,
  `installed` `true`, `model` as the base row, `via` `ori` and `base` `<name>`, and the result carries
  `showOriAgents: true` after `launchVia`. With it off, `list_agents` returns what it returned before.
  `launchVia` keeps its meaning.
- `open_tab`, `handoff` and the IDEs' `open` take `agent: "ori:<name>"` as the profile `<name>` with
  `via: "ori"`, with the setting on or off. `ori:<name>` with `via: "direct"` is an error, and an agent
  Ori can't launch fails with the same `can't launch through Ori` reason as `via: "ori"`. An Ori tab and
  a direct tab of one agent open as separate tabs and sessions.
- The VS Code extension and the JetBrains plugin show **Ori - &lt;agent&gt;** under each agent's own entry
  in the New Agent Tab menus, the VS Code status bar tooltip and the agent quick pick, while the setting
  is on and Ori lists the agent. Each IDE shows the setting as a checkbox: `ideAgentTabs.showOriAgents`
  in VS Code, and **Show Ori agents** on the JetBrains Agent Tabs page when Ori is detected.

## 0.9.5

Plugin and MCP server 0.9.5, with VS Code extension 0.1.32 and JetBrains plugin 0.4.15 bundled.

### Added

- A Copilot CLI tab connects to the shared server over HTTP and starts no server of its own, while the
  server answers `GET /health` on the port in `~/.ide-agent-tabs/mcp/port.json`. The server writes
  `~/.ide-agent-tabs/mcp/copilot-http.json` (mode 0600) when it claims its port: an `ide-agent-tabs`
  entry with the URL, the bearer token, and `X-Agent-Tabs-Tab`, `X-Agent-Tabs-Agent` and
  `X-Agent-Tabs-Cwd` headers that Copilot CLI fills from the tab's environment. The tab starts with
  `--additional-mcp-config @<that file>`, which replaces the registered stdio entry for that session, and
  `IDE_AGENT_TABS_CWD` set to its percent-encoded folder. The Python service, the VS Code extension and
  the JetBrains plugin build the option at launch. A missing port or config, a server that doesn't
  answer, or a config path with a space, a quote or `%` keeps the tab on the stdio server.
- A Copilot CLI tab connects over HTTP only when the Copilot hooks file
  (`$COPILOT_HOME/hooks/ide-agent-tabs.json`, else `~/.copilot/hooks/ide-agent-tabs.json`) exists. Without
  the hooks, no process owns the session, so the tab keeps the stdio server, which ends with the tab.
- The shared server keys a session that sends neither a pid nor a client id on its tab id. The Copilot
  `sessionStart` hook records the Copilot process in the tab's presence file (`agentPid`,
  `agentPidStart`), and the server ends the tab's session when that process exits.
- A 2026-07-28 client that declares no roots capability, such as Copilot CLI, gets no roots request: its
  folder comes from `X-Agent-Tabs-Cwd`, else the home folder. The tool list on this path follows
  `X-Agent-Tabs-Agent`, so a Copilot session doesn't see `agent_tabs_mod`.

### Changed

- The JetBrains plugin plans a tab opened through its HTTP API off the request thread, and checks the
  shared server for a Copilot tab off the UI thread.

## 0.9.4

Plugin and MCP server 0.9.4, with VS Code extension 0.1.31 and JetBrains plugin 0.4.14 bundled.

### Removed

- Gemini CLI. It moved to the Antigravity CLI and gets no further updates. The `gemini` profile, its
  `--register gemini` and `--unregister gemini` handling, its hooks, its icons and its settings in the
  VS Code extension and the JetBrains plugin are gone. A registration that `--register gemini` wrote
  earlier stays in `~/.gemini/settings.json`; delete the `ide-agent-tabs` entry there by hand. The
  Antigravity CLI keeps its files under `~/.gemini/config/` and is unchanged.

### Added

- A Codex tab connects to the shared server over HTTP and starts no server of its own, when
  `~/.ide-agent-tabs/mcp/` records the interpreter (`python.json`), the server's port (`port.json`, which
  the server writes when it claims its port) and the `headers.py` stub. The tab's `-c` option names the
  URL and an `http_headers_helper` that runs `headers.py` with `--tab`, `--agent`, `--port` and `--home`,
  because Codex gives the helper no environment and expands no variable in its command. The Python
  service, the VS Code extension and the JetBrains plugin build that option at launch, and each creates
  the tab id before it plans the launch. A path with a space, a quote or `%`, or a missing port,
  interpreter or stub, keeps the tab on the stdio server.
- The shared server answers a client that opens with `initialize`, such as Codex, with the classic,
  stateless form of `initialize`, `tools/list`, `tools/call` and `ping`, for protocol versions 2025-11-25,
  2025-06-18, 2025-03-26 and 2024-11-05. Claude Code still opens with `server/discover` and is unchanged.
  The tool list follows the client's agent, so a Codex session sees `agent_tabs_hook` and not
  `agent_tabs_mod`. A session's tools run as its own agent, so the Codex hooks no longer fail with
  `Tool agent_tabs_hook not found`.
- `headers.py` takes `--tab`, `--agent`, `--port` and `--home`, and sends `X-Agent-Tabs-Cwd`, which the
  server uses as the folder of a client that can't be asked for its roots. The server copy in
  `~/.ide-agent-tabs/mcp/py/launch/` has a `headers.py` stub.

## 0.9.3

Plugin and MCP server 0.9.3.

### Fixed

- Codex followed `mcpServers` in the Claude manifest, loaded the HTTP entry in `.mcp.json`, and could
  not expand `${user_config.server_port}`. Every Codex start logged `invalid port number`, and
  `thread/start` failed with `invalid transport in mcp_servers.ide-agent-tabs`. The plugin now has a
  `.codex-plugin/plugin.json` with no MCP entry, and `.mcp.json` is now `mcp/claude.mcp.json`, named by
  `mcpServers` in the Claude manifest. A checkout of this repo no longer loads it as a project server.
- Codex ran `hooks/hooks.json`, which starts the shared Claude Code server and registers the Claude Code
  mod. The Codex manifest names `hooks/codex-hooks.json`, which declares no hooks: a Codex tab gets its
  server and hooks from the options it starts with.

### Changed

- The release checklist has a second version file, `.codex-plugin/plugin.json`, and `bump.mjs` sets it.
- A Codex session outside an Agent Tabs tab has the plugin's skills but no Agent Tabs tools. On macOS and
  Linux, run `agent-tabs sync-ides --register codex`. On Windows, open Codex through an Agent Tabs tab.

## 0.9.2

Plugin and MCP server 0.9.2.

### Fixed

- The mod's `open_agent_messages` tool returned an object as its result, which Claude Code rejects for a
  registered tool. The call opened the pane but ended in a `tool_use_error`, and a caller such as the
  Open Messages button in the-index treated that as a failure. The tool now returns a string.
- When the terminal is too narrow for Claude Code to draw a pane that the model opened, the tool
  answers `Widen Window to Display Pane` instead of reporting the pane as opened.

## 0.9.1

Plugin and MCP server 0.9.1, with VS Code extension 0.1.30 and JetBrains plugin 0.4.13 bundled.

### Update and restart every Claude Code tab

Update the plugin, then close and reopen each Claude Code tab that started before the update. Until it
restarts, such a tab has no agent hooks: its messaging state stays `unknown` and it gets no unread
reminders.

### Changed

- The plugin has no agent hooks any more, so a Claude Code session outside an Agent Tabs tab starts no
  hook process per prompt, tool call or turn end. Claude Code tabs get their agent hooks only from
  `~/.ide-agent-tabs/mcp/claude-tab-settings.json`.
- A profile or request that passes its own `--settings` to `claude` gets one generated settings file that
  merges its settings with the tab's hooks, instead of a tab without hooks.

## 0.9.0

Plugin and MCP server 0.9.0, with VS Code extension 0.1.29 and JetBrains plugin 0.4.12 bundled.

### Requirements

- Python 3.9 or later on every OS. On Windows, Agent Tabs runs it with the `py` launcher (`py -3`),
  else `python3` or `python`. It skips the Microsoft Store stubs in `WindowsApps`.
- Git Bash on Windows, which Claude Code uses to run the plugin's hooks. Install Git for Windows.
- Node.js is no longer needed.

The setup skill checks both and says how to install what is missing.

### Update and restart every session

Update, then restart every agent session on the machine, in every IDE and terminal:

```sh
claude plugin marketplace update alexk413x
claude plugin update ide-agent-tabs@alexk413x
```

A session that started on 0.8.0 keeps its Node server until it restarts. Messages still flow between
0.8.0 and 0.9.0 sessions, because both share `~/.ide-agent-tabs/messages.db`. The first 0.9.0 session
takes over the shared server port from a running 0.8.0 server.

### Changed

- The MCP server, the shared HTTP server, its headers helper, the hooks and the `agent-tabs` command
  line run on Python and import only the standard library. The plugin ships its Python sources and no
  Node bundle.
- The skills run `"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs"` with the subcommands `list-ides`,
  `jev`, `server` and `sync-ides`.
- Other agent CLIs run the server copy in `~/.ide-agent-tabs/mcp/py/` with the Python interpreter that
  `~/.ide-agent-tabs/mcp/python.json` names. Antigravity CLI uses `py -3` on Windows. The first Claude
  Code session after the update rewrites each `node …/mcp-server.mjs` registration and hook entry,
  including Hermes's hook approvals. When no registration uses the 0.8.0 Node copy any more, it
  deletes that copy from `~/.ide-agent-tabs/mcp/`.
- Codex tabs in VS Code and JetBrains IDEs start their Agent Tabs server with Python.
- Claude Code tabs run their agent hooks from `~/.ide-agent-tabs/mcp/claude-tab-settings.json`, which the
  server and the IDEs pass with `--settings` to every profile that runs `claude`, an `agents.json`
  override of `claude` included. The hooks start the recorded Python interpreter directly instead of
  through Git Bash, and the plugin's own agent hooks exit at once in such a tab.
- The first Claude Code session writes the server copy in `~/.ide-agent-tabs/mcp/py/`, even when no other
  agent CLI is registered, because Claude Code tabs run their hooks from it.

## 0.8.0

Plugin and MCP server 0.8.0.

## 0.7.0

Plugin and MCP server 0.7.0. The IDE packages don't change.

### Update and restart every session

This release moves messaging to a new store, and sessions on 0.7.0 and older sessions can't message each
other. Update, then restart every agent session on the machine, in every IDE and terminal:

```sh
claude plugin marketplace update alexk413x
claude plugin update ide-agent-tabs@alexk413x
```

Until an older session restarts, a send to it fails with `<id> runs an older Agent Tabs; restart that
session to message it`, and what it sends reaches nobody. Unread messages and message history from
before the update are dropped.

### Changed

- Messages live in one SQLite database per machine, `~/.ide-agent-tabs/messages.db`, through Node's
  built-in `node:sqlite`. The file mailbox in `~/.ide-agent-tabs/mail/` is gone; the first start deletes
  it. Each send, read, wait and claim runs in one transaction, so many sessions and processes can send
  and read at once without losing or repeating a message.
- Agent Tabs needs Node.js 22.13 or later. On an older Node, the tab tools still work and the messaging
  tools say which Node they need.
- `wait_for_message` wakes on a signal file in `~/.ide-agent-tabs/wake/` that the sender writes, and
  checks the database every second as a fallback.
- The Claude Code mod asks the server for its unread count and senders instead of listing its mailbox
  folder. Its claims live in the database, so they survive a server restart.
- The server refuses a home folder on a network file system, where SQLite's locks don't hold, and says
  to set `IDE_AGENT_TABS_HOME` to a local folder. A corrupt database is moved aside and replaced at the
  next start or hourly cleanup.

## 0.6.2

Plugin and MCP server 0.6.2. The IDE packages don't change.

### Added

- `ide` in `open_tab`, `handoff` and `resume_tab` takes an IDE name, case-insensitive: a product name
  such as `Android Studio`, or a key such as `vscode`, `cursor`, `idea`, `pycharm` or `android-studio`.
  A running copy of that IDE takes the tab: the one with a project that contains `path`, else the most
  recently started one. Otherwise the server starts an installed copy with `path` as its folder, waits
  for it to register, and opens the tab there. Endpoint and terminal ids work as before.
- The started IDE gets the server's environment without the calling agent session's variables, such as
  `NO_COLOR`, `CLAUDE*`, `VSCODE_*` and `IDE_AGENT_TABS_ID`, so its terminal tabs don't inherit them.
- When the named IDE isn't installed, can't start, or doesn't register in time, the tab opens in the
  caller's IDE, else the caller's terminal, else the usual route, and `note` says why.
- `open_tab` waits up to 40 s for a starting IDE and sends progress notifications. If the IDE is still
  loading, it returns `pending: true` with a `note`, and the server opens the tab when the IDE loads.
  `handoff` and `resume_tab` wait the full time, and a handoff closes nothing unless its tab opened.
- `ideStartTimeoutSec` in `config.json` sets how long to wait for a started IDE. The default is 180.
- `list_ides` returns `installed`: the IDEs found on disk that aren't running.
- The `new-tab` skill passes the IDE name the user says.

## 0.6.1

Plugin and MCP server 0.6.1, with VS Code extension 0.1.28 and JetBrains plugin 0.4.11 bundled. Both IDE
packages add a `reveal` route.

### Changed

- Agent Tabs is public, under the no-resale licence in `LICENSE`: Apache 2.0 terms plus no-resale and
  prohibited-use conditions. It installs from the `alexk413x` marketplace
  (`claude plugin marketplace add Alexk413x/marketplace`, then
  `claude plugin install ide-agent-tabs@alexk413x`), from this repository's `release` branch, which a
  workflow builds from `main` with the plugin folder at its root. The repository has no marketplace
  file of its own. `/ide-agent-tabs:update` tells an install from the old `ide-agent-tabs` marketplace
  how to move.

- The Claude Code mod's pane is **Agent Tabs Messages**, in its title and at the top of the agents view.
  `/agent-messages` opens and closes it; it replaces `/agent-tabs`. Nothing in the pane is pre-selected.
- On the terminal and desktop, the pane's rows are drawn by a `Client` module, so nothing in it is
  inverted under the pointer or the focus. Hovering a session marks both its lines with `▎` and
  underlines both; a left click on either line opens its messages. Once a click gives the list the keys,
  the arrow keys or Tab move a focus that looks the same, and Enter opens it. Message rows, folder
  headings and the Back and Reply chips work the same way. VS Code and mobile keep the Buttons. The list
  draws one row per line, box edges included, so the pointer lights the line under it; a folder's
  revealed path stays lit across the gap and for 300 ms after the pointer leaves.
- Each session's first line starts with its message count in the 7-day log, bold and padded so the
  names align (`3 ✻ plugins-82`), the same messages its screen lists; the state dot moves to the start of
  the second line. The server answers a new `counts` op for the pane and reads only log and mailbox
  files it hasn't parsed yet. Nothing is counted while the pane is closed.
- A session's messages screen leads with `← Back`, then its title, status line, folder and IDE or
  terminal, and full name and session id, indented under it. An empty view's text is centred.
- While the agents list loads, the pane says "Rounding up your agents…". A long message's detail shows
  "Fetching the rest of this message…" while the mod fetches its text in pieces of at most 30,000
  characters (the `message` op's `offset` and `total`), each shown as it arrives. A failed or silent
  piece (10 seconds) shows "Couldn't load the rest of this message." and a Retry chip. A text over the
  pane's 100,000-character drawing limit is drawn in part, with a chip that copies it whole.
- Every loading line in the pane follows a blank row, centred, dim and italic, with a braille spinner
  that the pane's Client module animates every 100 ms; VS Code and mobile show it without the spinner.
  The detail's load error and Retry are centred too.
- A message's detail puts a blank line under Back and Reply, then its From, To, Time, Reply to and
  Delivery in two aligned columns, indented, with grey labels and values, white party names and each
  party's session id in grey, and the text below in padded space, drawn as Markdown.
- The messages list loads in batches: `Show older messages (<n>)` at its end fetches the next one
  (`history` takes `before` and returns `older`). The messages and detail views no longer call
  ListAgents on each refresh.
- A blank line comes before each session in the agents view.
- The pane shows session names without their trailing `[ref]` (`plugins-82`). A session's messages
  screen puts the full name and `Session: <id>` on a dim line under its title. ListAgents,
  `list_sessions` and SendMessage keep the full names.
- An agent opens the pane when the user asks, through the mod's `open_agent_messages` tool, optionally on
  one agent's messages (`agent`: a name from ListAgents).
- A message line reads `HH:MM  ↑ name · text…`: the peer's name without its `[ref]`, then the first line
  of the text, cut to fit.
- The agents view groups sessions by IDE or terminal (`Antigravity IDE`, `Windows Terminal`, and so on),
  each in a rounded box with its name as the first line, with `Other` for an unknown host, then
  `Remote Control` and the cloud group last. Under each come the folders open there, by base name
  (`▸ ide-agent-tabs`), with a blank line between them.
- Each session takes two lines: a coloured state dot, an agent glyph in the agent's colour (Claude `✻`,
  Codex `◆`, Antigravity `▲`, others `•`) and the name; then, dim, the state, time since start, harness,
  model (without a leading `claude-` or `gpt-`) and effort, leaving out unknown parts. Either line opens
  the session. Nothing is selected when the pane opens. The session id moves to the messages and
  detail views.
- A folder heading shows the folder's base name. Pressing it opens the folder in the file manager:
  `explorer.exe` on Windows, `open` on macOS, `xdg-open` on Linux, run by argv with no shell. On Windows
  the folder window opens behind the IDE, because Windows doesn't let a background process take the
  foreground. Hovering the heading shows the full path to its right; pressing the path copies the
  path to the clipboard.
- Actions in the pane report on a line under its title for 6 seconds, because the pane holds toasts while
  it's open.
- The card of a delivered peer message has an **Open in Agent Tabs** button, which opens the pane on that
  message.
- While the session has unread Agent Tabs mail, a band above the prompt shows
  `✉ <n> new from <names>` and an **Open** button, which opens the pane on the newest sender's messages.
  Its hotkey is `o` once the band has the keyboard (ctrl+x tab or a click). The band hides while the
  pane is open and once nothing is unread.
- The arrival toast ends with `· /agent-messages to view`, and the toast and status line name the sender as
  `list_sessions` does.
- `ListAgents` in a Claude Code session uses the pane's layout, one line per session: IDE or terminal
  headings, folder base names indented two, session lines indented four with no `WHERE` column, then
  `Remote Control` and cloud. The native `This session is …` line stays first. `list_sessions` keeps
  the full paths.
- The pane and `ListAgents` list the calling session too, marked `(this session)`.
- Every session has a name in Claude Code's native style, such as `plugins-82`: a Claude session's
  native name, else the folder's base name, lowercased, and 2 hex characters of the session id, longer
  only when two listed names would collide. `list_sessions` gives it as `name` and `shortName`, and the
  older `codex-c66c` style as `legacyName`. `send_message`, the mod's `send` op and SendMessage through
  the mod take the name, the legacy name or the full id.

- A Claude session started as an agent type (`--agent` or the `agent` setting) records the type and
  its definition's `color` in presence. `list_sessions` shows `agentType` and `agentColor`, the pane
  draws the session's name in that colour, and line 2 shows `Claude Code (<type>)`.

### Fixed

- A folder heading in the pane opened File Explorer behind the IDE, so each click looked like nothing
  and left another window open. The mod now asks the IDE that hosts the session, else any running IDE,
  to show the folder through the new `reveal` route (VS Code `revealFileInOS`, JetBrains
  `RevealFileAction.openDirectory`), which comes to the front. Every layer reveals only an existing
  folder of a live session or an open project, by real path, and never a macOS bundle. `explorer.exe`,
  `open` or `xdg-open` runs only when no IDE can.
- Each folder click that fell back to `explorer.exe` left an invisible File Explorer window and its
  process behind, because `$.process.run` starts its child hidden and Explorer keeps that state. The
  MCP server now starts the file manager itself, visible, when no IDE can reveal the folder. On
  Windows the mod no longer runs `explorer.exe`.

- A session with 180 or more messages stayed on "Reading messages…": its first `history` reply was
  58,651 characters, which Claude Code's MCP output limit (counted in tokens) refused, and the pane
  only reported the failure on its notice line. A reply now holds at most 50 messages and about
  29,000 characters, a message piece at most 30,000, a failed read shows an error with Retry in place
  of the loading line, and the 2-second refresh never starts a second fetch while one is out.
- A session with a long history showed its message count in the agents view but `0 messages` on its
  screen. Its `history` reply was over Claude Code's MCP output limit, which swaps the result for an
  error text, so the pane parsed nothing. `history` now returns the total and text previews of the
  newest messages that fit, the screen shows the total, the detail reads the whole message with a new
  `message` op, and a failed read says so in the pane.
- A Claude tab on 0.5.3, which reports no native name, no longer shows twice. The mod joins it to the
  native peer whose name, without its suffix, matches the tab's folder and whose start time agrees
  within 2 minutes plus the native listing's precision, when exactly one peer and one tab fit. The
  joined line shows the native name with the tab's host, folder and session data.

## 0.6.0

Plugin and MCP server 0.6.0, with VS Code extension 0.1.27 and JetBrains plugin 0.4.10 bundled. Both IDE
packages add the `agy` profile and icon, the profiles and icons of seven more agents, the Codex
`Interrupt` hook, the tab settings and the **Allow resuming closed sessions** setting.

### Fixed

- A crashed IDE's endpoint no longer looks alive when Windows reuses its pid. Both IDEs write `beatMs`
  and `startedAt` into the endpoint file and touch the file every 60 seconds. The JetBrains plugin
  writes the file again if it is deleted. The MCP server skips and deletes an endpoint with `beatMs`
  that missed 5 beats, and keeps the pid-only rule for endpoints from older IDE builds.
- `send_message` wakes a fresh tab. A Claude tab reports idle at `SessionStart` with source `startup`,
  and a tab that `open_tab` starts without a prompt counts as idle 10 seconds after launch.
- A wake line no longer lands in a prompt the user is typing in a Claude tab. Claude Code's `Stop` fires
  while the user may already be typing, so `Stop`, `StopFailure` and `SessionStart` with source `clear`
  or `resume` record `inputIdle: false`, and a sender queues the message instead of typing. The
  follow-up retry types the wake line after Claude's `idle_prompt` notification (about 60 seconds with no
  input) sets `inputIdle: true`. Codex, Gemini CLI, Copilot CLI and Antigravity CLI expose no input idle
  signal, so they wake at turn end, and a line can still land in a prompt the user is typing.
- Copilot CLI's `agent_idle` notification reports a background agent, so it no longer marks the session
  idle. `elicitation_dialog` counts as `permission`, so no wake line answers a question.
- The VS Code status bar tooltip puts each line on its own line.
- The sender retries a queued wake-up every 15 seconds until the recipient reads the message, ends, or
  10 minutes pass. A lost wake line no longer needs `wait_for_message` to be retried.
- `read_messages` and `wait_for_message` return at most 40,000 characters and leave the rest unread. A
  cancelled read puts its messages back. A message file that holds no valid message moves to `bad/` and
  is reported instead of dropped.
- A headless agent started inside a tab no longer changes the tab's state. Only the agent session that
  owns the tab updates it. Another session takes the tab over only between turns, as after `/clear`,
  `/new` or resume, so this works for every CLI, including Codex and Antigravity CLI, which have no
  usable session-start hook. Hooks from a different CLI than the tab's agent are ignored, and the
  `delegate` skill clears `IDE_AGENT_TABS_ID` for its runs.
- `busy` with no hook activity for 15 minutes counts as idle. An interrupt sets idle: Claude
  `PostToolUseFailure` with `is_interrupt`, Claude `StopFailure`, and Codex `Interrupt`. A restarted
  server resets a dead server's state.
- A wake-up that fails on a cached host looks the host up again and retries once.
- Agent tabs stay listed after a VS Code extension host restart, as after an extension update, and after
  a JetBrains plugin update or reload. The terminals outlived the restart, but the IDE side forgot them,
  so `list_tabs`, `close_tab` and wake-ups failed for them. Both IDE packages find them again by their
  `IDE_AGENT_TABS_ID`, and open no startup tab when they find any.
- A failed delivery gives its rate-limit slot back. The same message sent again within 60 seconds
  returns the first id with `duplicate: true` and is not delivered twice.
- File locks record their owner. A lock whose owner is dead is broken at once, and waiters wait longer
  than the stale limit.
- Each server refreshes its presence every 60 seconds, so a reused pid no longer keeps a dead session
  alive.
- Copilot CLI tabs map `sessionStart` to idle; existing Copilot installs re-sync their hook file.
- A Windows test race that wrote presence without the lock.
- The IDE sync finds VS Code Insiders and Cursor on macOS: their app bundles name the command-line
  tool `bin/code`, not `bin/<cli>`. Cursor, Windsurf and Trae bundles are checked under both names.
- The IDE sync looks for editor command-line tools on Linux when they aren't on `PATH`: in
  `/usr/share/<cli>/bin`, `/opt/<cli>/bin`, `~/.local/bin`, `/snap/bin` for VS Code, VS Code Insiders
  and VSCodium, and the Flatpak exports of VS Code and VSCodium.
- The first tmux tab works on tmux 3.0 and 3.1. The launch paths reach the window through
  `/usr/bin/env` instead of `new-session -e`, which needs tmux 3.2.
- Ghostty and WezTerm on Linux are found in `/usr/bin`, `/usr/local/bin` and `~/.local/bin` when they
  aren't on `PATH`, and also in `/snap/bin` (Ghostty) and `/home/linuxbrew/.linuxbrew/bin` (WezTerm).
- The setup skill looks for JetBrains Toolbox 1.x installs, including the macOS Toolbox folder.
- The OpenCode MCP entry sets `timeout: 660000` (milliseconds). OpenCode applies it to tool calls, and
  its default would end `wait_for_message` early. Run `--register opencode` again to update an entry
  written earlier.
- A tab that an agent opens no longer takes focus by default. In kitty with remote control it opens with
  `--keep-focus`, in tmux with `new-window -d`, and in iTerm2 and Ghostty on macOS the previous tab is
  selected again. Windows Terminal and WezTerm have no background option, so their new tab still comes
  to the front.
- A server that fails to register its session, such as on a lock timeout, retries after 1, 3 and 9
  seconds and logs each failure to stderr. If every attempt fails, `list_sessions`, `send_message` and
  `read_messages` return a `warnings` entry, `this session isn't registered: <error>`, instead of
  leaving the session silently missing from the list.

### Added

- Resume closed sessions.
  - When a session ends (its server shuts down, `close_tab` closes it, or another server finds it dead),
    the server writes `~/.ide-agent-tabs/history/<id>.json`, named by the agent's own session id: agent,
    label, folder, product, model, effort, harness, `via`, start and end times, the last turn's input
    tokens (from the Claude Code transcript or the Codex rollout) and a 120-character preview of the
    last answer. Only the owner can read it, it holds no other transcript text, and it is deleted after
    7 days. The Claude mod reports the Claude session id for this.
  - `closed_sessions` lists them newest first, grouped by folder, one aligned line each: NAME, AGENT,
    ENDED, SIZE, MODEL, WHERE and ID.
  - `resume_tab` reopens one in its folder, IDE and model with `claude --resume`, `codex resume` or
    `agy --conversation`. Other agents get an error that suggests `handoff`.
  - A cost guard: a resume opens at once only within the prompt cache window (5 minutes, or 60 when the
    transcript shows the 1-hour cache), with the same model and at most 50,000 tokens, and then says
    "likely cached: about 10% of normal input cost". Any other resume needs `confirm: true` and returns
    the size, the age and the offer of `handoff` as the cheaper fresh start.
  - The `new-tab` skill handles "reopen my <agent> session from <when>", and asks the user before it
    passes `confirm`.
  - The setting **Allow resuming closed sessions** (`allowResume`, on by default) in VS Code, JetBrains
    and the `setup` skill. Off, `resume_tab` refuses.
- A Claude Code mod, loaded from `hooks/hooks.json` `modules` in Claude Code builds with function hooks.
  - `ListAgents` returns one list of every session that can take a message now: live native Claude
    peers and every Agent Tabs session, grouped by folder with the caller's folder first and cloud
    sessions last. Each line shows the name to message, state, time since start, harness, model,
    effort, IDE or terminal, and the session id's first 8 characters, aligned across groups. Within a
    folder, each agent's newest session comes first. A Claude tab appears once, under
    its native name. Offline sessions, including offline Remote Control ones, are left out and counted
    on the last line; `/list-agents` still shows them. `SendMessage` reaches every listed name, and
    native Claude peers still go the native way.
  - `list_sessions` adds `shortName` (such as `codex-f99f`), `session`, `harness`, `model`, `effort`,
    `where`, `folder` and `nativeName`, and `send_message` takes a `shortName`. The model comes from
    `open_tab`, hook payloads, the Claude mod, or a Codex session's `config.toml`.
  - `list_sessions` never shows a raw IDE host id. `open_tab` stores the IDE product or terminal label
    in the presence file, so a tab whose endpoint is gone, as after an extension-host restart, still
    names its IDE, and a tab found under a new host takes that host's label.
  - In a tab, the mod reports the session's state and delivers mail with `$.prompt.submit` as a framed
    peer prompt once the session is idle. A failed submit returns the message to unread.
  - The status line shows the unread count and the first sender, a toast announces each arrival, and the
    transcript draws each delivered message as a compact card.
  - The Agent Tabs messaging tools move behind ToolSearch in Claude Code.
  - `/agent-messages` shows or hides the agents pane: the merged agent list with coloured states, the
    messages the chosen agent sent or received, oldest first, and one message's detail with Reply, which
    fills the prompt. Arrow keys, Enter, Back and Esc navigate; it reads nothing while closed.
  - Each send writes an owner-only entry to `mail/<sender>/sent-log/`, and the mod logs native
    SendMessage traffic; `cleanMail` drops entries after 7 days.
  - The setting **Use the Claude Code mod (in-process messaging)** (`claudeMod` in `config.json`, `on` by
    default) in VS Code (`ideAgentTabs.claudeMod`), JetBrains and the setup skill. `off` leaves the mod
    inert, so the 0.6.0 hooks and wake lines apply.
  - While the mod runs, the presence file holds `driver: "mod"`; the command hooks skip that session and
    `send_message` types no wake line into it. A mod silent for 3 minutes, or no mod at all, leaves the
    command hooks and wake lines working as before.
- The internal `agent_tabs_mod` tool (`presence`, `send`, `take`, `ack`, `release`, `sessions`, `log`,
  `history`, `settings`) for the mod, offered to Claude Code clients only.
- `list_sessions` rows add `name`, `route`, `tab`, `ide`, `via`, and a `host` that names the IDE product
  and project or the terminal. Rows come in a fixed agent order.
- Four tab settings in `~/.ide-agent-tabs/config.json`, shared by the VS Code extension, the JetBrains
  plugin, the MCP server and the setup skill. VS Code groups them as **Agent Tabs: IDE tabs** and
  **Agent Tabs: Terminal tabs**, and JetBrains as **IDE tabs** and **Terminal tabs**. An explicit `ide`,
  agent or terminal name always wins.
  - `tabRouting`: `project` (default) or `caller`. With `caller`, a new tab opens in the IDE the request
    came from, and a request from a terminal tab opens in that terminal window.
  - `terminal`: `auto` or a detected terminal id.
  - `shell` (Windows): `auto` or the path of a PowerShell executable.
  - `terminalWindow`: `last` (default) or `dedicated`.
  VS Code settings are machine-scoped, and only the user-level value reaches `config.json`.
- `~/.ide-agent-tabs/detected.json` lists the detected terminals and PowerShell installs for the IDE
  settings. The server writes it at start, on `list_ides` and from the session start hook. `list_ides`
  also returns `shells`.
- PowerShell detection on Windows: `pwsh.exe` and `powershell.exe` on `PATH`, plus the MSI, winget,
  preview and Microsoft Store installs and Windows PowerShell 5.1 in their standard folders. `auto`
  picks the newest PowerShell 7 or later, else Windows PowerShell 5.1.
- Dedicated window mode, `"terminalWindow": "dedicated"`: Windows Terminal uses the window `agent-tabs`,
  WezTerm and kitty with remote control a window the server remembers, tmux the session `agent-tabs`,
  and iTerm2 and Ghostty on macOS a window the server remembers. Ghostty on Linux and kitty without
  remote control are unchanged.
- Agents appear in one order everywhere: Claude, Codex, Antigravity CLI, Copilot CLI, Gemini CLI, Grok
  Build, Pi, Hermes, then the agents built for local models (OpenCode, Qwen Code, Goose and Codex
  (local)), then custom profiles.
- Antigravity CLI (`agy`) is a built-in agent profile, labelled "Antigravity CLI", that starts with
  `agy -i <prompt>`. `--register agy` writes the server entry to `~/.gemini/config/mcp_config.json`, the
  `ide-agent-tabs` hook group (`PreInvocation`, `PostToolUse`, `Stop`) to `~/.gemini/config/hooks.json`,
  and allow rules to `permissions.allow` in `~/.gemini/antigravity-cli/settings.json` for the tools that
  read or message (`send_message`, `read_messages`, `wait_for_message`, `list_sessions`, `list_agents`,
  `list_ides`, `list_tabs`). `open_tab`, `close_tab`, `handoff` and the `jev_` tools still ask, and
  registering replaces the broader `mcp(ide-agent-tabs/*)` rule of earlier builds. `--unregister agy` removes only those. The hook path goes in
  unquoted, because Antigravity CLI escapes quotes in a `cmd.exe` command, so registration refuses a path
  with spaces or `cmd.exe` special characters.
- Antigravity CLI hooks set `busy` at `PreInvocation` and `PostToolUse`, add the unread-message reminder
  at `PreInvocation`, and nudge at `Stop` with `decision: "continue"`. A `PreInvocation` with
  `invocationNum` 0 counts as a new prompt. Antigravity CLI has no permission or interrupt event, so a
  session that waits for approval shows `busy`.
- `wait_for_message` waits at most 170 seconds in an Antigravity CLI session, because Antigravity CLI ends
  any MCP tool call after 3 minutes.
- The `delegate` skill runs Antigravity CLI headless with `agy -p`.
- Codex tabs report an Esc interrupt through the `Interrupt` hook (see Fixed).
- The IDE sync and setup skill support Kiro (`kiro`), Positron (`positron`) and Trae (`trae`).
- iTerm2 on macOS as a terminal host, `iterm2`: open, list and close tabs, and the messaging wake-up,
  through AppleScript. The first tab asks for the macOS Automation permission. A denied permission
  returns an error that names the setting, and later tabs open in the next terminal in the platform
  order until the server restarts.
- `open_tab` takes `model`, which the server passes with the profile's `modelFlag`: `--model` for
  `claude`, `agy`, `copilot`, `pi` and `goose`, `-m` for `codex`, `gemini`, `grok`, `hermes`, `opencode`,
  `qwen` and `codex-local`. A custom profile sets `modelFlag` in
  `agents.json`. A `model` for a profile without one is an error, never ignored. `list_agents` reports
  `model: true` for a profile that takes one.
- Launching through Ori (`ori <agent>`), which bills model usage through OpenRouter:
  - `open_tab` takes `via: "ori"` or `"direct"`, and the result carries `via: "ori"` for a tab started
    through Ori. The tab's identity stays the inner agent (`claude`, `codex`), so hooks, wake rules and
    messaging don't change.
  - The setting **Launch through OpenRouter (Ori)**, `launchVia` in `config.json` (`direct` by default),
    sets the launch for tabs that pass no `via`. It shows in the VS Code and JetBrains settings only when
    Ori is detected. An explicit `via` beats the setting. When Ori can't launch the agent, the setting
    falls back to a direct launch, and an explicit `via: "ori"` returns an error.
  - `detected.json` has an `ori` field (`path`, `version` and `agents`, or `null`), and `list_agents`
    marks launchable agents with `ori: true` and reports `launchVia`. Ori launches `claude`, `codex`,
    `grok`, `hermes`, `opencode`, `pi` and `prime-agent`, and only those Ori lists as installed.
  - Checked on Ori 0.14.3 on Windows (2026-10-03): Ori starts the agent as a child process and the
    environment passes through, so `IDE_AGENT_TABS_ID` reached the Codex MCP server. `ori claude` fails
    with `401 Missing Authentication header`, because Ori's per-launch Claude settings set
    `ANTHROPIC_AUTH_TOKEN` to an empty string. That is an Ori issue. On Windows, Ori refuses an argument
    that holds `"`, `%`, `^`, `&`, `|`, `<` or `>` when the agent is a `.cmd` shim, and Codex tab
    arguments hold `<session-flags>` keys, so Codex tabs through Ori don't work with an npm (`.cmd`)
    Codex on Windows.
- The `handoff` tool and skill move a session's work to a new tab: the old session writes a brief to
  `~/.ide-agent-tabs/handoffs/`, the server opens the new tab, and the new session takes over and closes
  the old tab.
  - The brief holds notes, not instructions. The new session confirms with the user before anything
    destructive.
  - `close_tab` refuses the old tab until the takeover message and the old session's reply that it
    stopped both exist, within a 10-minute confirmation window. If the new tab fails to open, nothing
    closes. The brief and the record stay on disk.
  - `closeAfterHandoff` in `config.json` (`true` by default) controls the close. With `false`, the old
    tab stays open and `list_sessions` shows it with `handedOffTo`.
- Seven built-in agents. All seven are untested: they come from each CLI's documentation, and none is
  installed on the development machine. A table of what each agent gets is in
  [Agent support](mcp/README.md#agent-support).
  - Grok Build (`grok`): `grok`, positional prompt, `-m`. `--register grok` writes the
    `[mcp_servers.ide-agent-tabs]` table to `$GROK_HOME/config.toml` and the hooks to
    `$GROK_HOME/hooks/ide-agent-tabs.json`. Its hooks set `idle`, `busy` and `permission`, remind after a
    tool call and nudge at `Stop`. Its `idle_prompt` notification is an input idle signal, as in Claude
    Code. Ori launches it.
  - Pi (`pi`): `pi`, positional prompt, `--model`. `--register pi` writes `mcpServers.ide-agent-tabs` to
    `~/.pi/agent/mcp.json` with `timeout: 660`, `exposure: "direct"` and an `env` that forwards the tab
    variables. Pi gets no hooks, so it has no state. Ori launches it.
  - Hermes (`hermes`): `hermes chat -q <prompt>`, `-m`. `--register hermes` edits `config.yaml` under
    `HERMES_HOME` (an `env` map, `timeout: 660`, and shell hooks), and adds an allowlist entry for each
    of its own hook commands and nothing else. It never sets `hooks_auto_accept` or `HERMES_ACCEPT_HOOKS`.
    Hermes nudges only after a turn that edited code, through `pre_verify`, and counts the blocks against
    its `max_verify_nudges`. Ori launches it.
  - OpenCode (`opencode`): `opencode --prompt <prompt>`, `-m`. Its MCP registration was already there,
    now with `timeout: 660000` and no state. Ori launches it.
  - Qwen Code (`qwen`): `qwen -i <prompt>`, `-m`. `--register qwen` edits `~/.qwen/settings.json`: an
    `env` map, `timeout: 700000` and hooks. It reports `idle`, `busy` and `permission`, reminds after a
    prompt and a tool call, and nudges at `Stop`.
  - Goose (`goose`): `goose run -s -t <prompt>`, or `goose session` when there is no prompt, because
    `goose run -s` refuses to start without a message. `--model`. `--register goose` adds an extension
    with `timeout: 700` to `config.yaml`, and the hooks as an Open Plugins plugin in
    `~/.agents/plugins/ide-agent-tabs/`. Goose runs the hooks with `sh -c`, so Windows needs Git Bash.
  - Codex (local) (`codex-local`): the Codex tab arguments plus `--oss --local-provider ollama`, `-m`. It
    needs Ollama 0.13.4 or later, and needs no registration. Its hooks and state are Codex's.
  - Hook support for `grok`, `hermes`, `qwen` and `goose` in `agent-hook.mjs`, and the MCP client names
    `grok`, `qwen`, `goose` and `pi` map to their agents.
  - Icons: Grok Build uses the official SpaceXAI PNGs, embedded unchanged. Pi uses `pi.dev/favicon.svg`.
    Hermes uses the official `icon-master` (`.svg` and `-dark`). OpenCode uses its official light and
    dark square SVGs. Qwen Code uses the official #6D44E8 logo in both themes. Goose uses the official
    `goose.svg` (#101010) in both themes, which is hard to see on a dark theme. Codex (local) reuses the
    Codex icon.
  - `--agents` reports `hooks: null` for Codex, Pi and OpenCode, which get none.
  - New dependency: the `yaml` npm package (ISC), which edits the Hermes and Goose YAML and keeps
    comments and other keys.
- Two agents are not included. Crush's hooks cover only `PreToolUse`, it has no first-prompt flag, and
  its licence is FSL. Prime Agent runs its sessions in a daemon, and its documentation isn't researched.
  Ori can launch `prime-agent`, but there is no profile for it.
- `scripts/check.mjs` runs typecheck, tests, the bundle check, the plugin version check and both
  `claude plugin validate --strict` runs.
- `open_tab` and `handoff` take `focus`. `true` brings the new tab to the front; `false` opens it behind
  the current one where the host allows. The IDE `open` route takes `focus` too, and treats a missing
  value as `false`.
- The setting **Bring new agent tabs to the front** (`focusNewTabs` in `config.json`), under IDE tabs in
  VS Code (`ideAgentTabs.focusNewTabs`) and JetBrains: `auto` (default) follows the call's `focus`; `always` and
  `never` ignore it. With `auto`, the `new-tab` skill passes `focus: true` when the user asked
  for the tab, and the `handoff` skill only when the user asks to watch the new tab. The New Agent Tab
  button always brings its tab to the front.

## 0.5.3

Plugin and MCP server 0.5.3. The IDE extensions are unchanged.

### Fixed

- `open_tab` without `ide`, for a folder that no open project contains, opens the tab in the caller's own
  IDE when the caller runs in an Agent Tabs tab. Before, it opened in the most recently started IDE,
  which could be an unrelated window. The most recently started IDE stays the fallback when there is no
  caller IDE or it isn't running.

### Changed

- The `new-tab` and `message` skills prefer a subagent in the caller's session when the new session
  would work in the same folder or project and only its result is needed. Tabs stay the choice for
  other repositories, sessions the user works in, and handoffs that need a fresh session.

## 0.5.2

Plugin and MCP server 0.5.2. The IDE extensions are unchanged.

### Fixed

- The server and the sync hook no longer stop with `write EPIPE` when an editor CLI, an agent CLI or a
  terminal CLI exits before it reads its input.

## 0.5.1

Plugin and MCP server 0.5.1. VS Code extension 0.1.19. JetBrains plugin 0.4.2, unchanged.

### Changed

- The server instructions start with the tab tools and stay under Claude Code's 2,048-character cut
  with Jev on (1,965 characters); a test guards the limit.
- Each tool description says what it returns, when to use it, and when another tool fits better.
  `open_tab` says that it returns no agent output.
- IDE errors end with the next step for 401, 409, 503, a timeout and an unknown agent. On 401 the server
  rereads the registry and retries once when the endpoint holds a new token.
- An unread message gets one factual reminder instead of an order after every tool call.
- Results are compact JSON, and `list_ides` no longer returns `pid` or `startedAt`.
- `setup` and `update` run only when you type them. The `jev` skill description is shorter.
- `delegate` passes the sandbox or permission mode again on a follow-up, offers `--max-budget-usd`,
  reports a Claude run's cost, hands Codex work to the Codex plugin's `codex:codex-rescue` subagent,
  and suggests a subagent for a second Claude that needs nothing different.
- `update` reads the newest version from the marketplace clone.
- Skills name the MCP tools by their full callable names. `setup` carries the agent profile format and
  a Sonnet tier example for Jev.
- The server and its User-Agent report the version from `mcp/package.json`.
- The licence is proprietary. The READMEs say the repository is private.

### Added

- An eval suite in `claude-plugin/evals/`: trigger, negative and behavior cases for all six skills.
- `scripts/check-plugin-version.mjs`, which fails when `claude-plugin/` changed since the last release
  tag without a version bump and a CHANGELOG entry.
- A "Where it works" section in the README.

## 0.5.0

Plugin and MCP server 0.5.0. VS Code extension 0.1.18. JetBrains plugin 0.4.2.

Cross-agent messaging (`list_sessions`, `send_message`, `read_messages`, `wait_for_message`, the
`message` skill and the messaging hooks), Codex tabs, and IDE routing by the closest project.
