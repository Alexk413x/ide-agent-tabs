# Agent Tabs MCP server

This MCP server lets an agent open, list and close agent tabs, and message other agent sessions. A tab
runs an interactive agent CLI session, such as Claude Code, Codex, Antigravity CLI, Copilot CLI, Grok Build,
Pi, Hermes, OpenCode, Qwen Code or Goose. The tab opens in a running IDE that has the Agent Tabs extension, or in a terminal app when no IDE is running.

The server reads the registry and calls each IDE's HTTP API, as described in
[docs/design.md](../docs/design.md). Claude Code sessions share one server per machine, each through a
stdio bridge; see [Shared server](#shared-server). Other agent CLIs start it over stdio; see
[Other agents](#other-agents).

## Shared server

The Claude Code plugin registers `ide-agent-tabs` in [claude-plugin/mcp/claude.mcp.json](../claude-plugin/mcp/claude.mcp.json)
as a stdio command, `claude-plugin/mcp/launch/agent-bridge --port <server_port>`. Each Claude Code session
runs one bridge process, which relays the session to a shared HTTP server at `http://127.0.0.1:47828/mcp`.
One Python process, `claude-plugin/mcp/launch/shared_server.py`, serves every Claude Code session on the
machine, in place of one full server per session. The server, its hooks and the command line need Python
3.9 or later and import only the standard library.

- The `server_port` plugin option sets the port. Change it only when another program uses 47828, then
  restart Claude Code.
- The bridge, `claude-plugin/mcp/launch/bridge.py`, and the plugin's `SessionStart` hook start the server
  when nothing listens. Claude Code starts a stdio command without a shell on Linux and macOS, so
  `claude-plugin/mcp/launch/agent-bridge`, an `sh` script, finds `python3` or `python` on `PATH` and runs
  the bridge. On Windows, Claude Code runs the command through `cmd.exe`, which runs
  `agent-bridge.cmd`; that file tries `py -3`, then `python`, then `python3`. The server exits after 8
  hours with no request and no live session.
- A bridge process uses about 21 MB resident and 9 MB private on Linux, and about 21 MB working set and
  12 MB private on Windows. On Windows, `cmd.exe` and `py.exe` also run in front of it, and `py.exe` uses
  about 9 MB working set and 2 MB private.
- The bridge relays over a Unix socket or a named pipe when the server opens one, and over `127.0.0.1`
  otherwise. See [`sharedTransport`](#config-files) for the setting that turns the endpoint off.
- It accepts requests only from `127.0.0.1` with this user's token from
  `~/.ide-agent-tabs/server/token`.
- `claude-plugin/mcp/launch/agent-tabs server status` shows the running server; `server stop` stops it.
  Both take `--port <port>`. In PowerShell, run `claude-plugin/mcp/launch/agent-tabs.ps1` instead; it takes the same
  arguments, and needs no Git Bash.
- `~/.ide-agent-tabs/server/server-47828.log` holds its log.

See [Shared server](../docs/design.md#shared-server) for the protocol, session identity and build
handover.

## Tools

| Tool | Input | Returns |
|---|---|---|
| `list_agents` | none | Profiles (`name`, `label`, `command`, `installed`, `model`: `true` when the profile takes a model, and `ori: true` when Ori can launch it), the `default` agent, `launchVia`, and any warnings about your config files. With `showOriAgents` on, an `ori:<name>` row follows each profile Ori can launch, and `showOriAgents: true` follows `launchVia`. `codex-lmstudio` and `codex-ollama` appear under Codex only with `showLmStudioAgents` or `showOllamaAgents` on. See [Ori entries](#ori-entries). |
| `list_tabs` | `ide` (optional) | Open tabs across all IDEs and terminals, or in one. With `rexHosts` set, it also lists the tabs this machine opened on those Rex hosts, each with `remote` and `via: "rex"`, and `offline: true` when the host doesn't answer. |
| `open_tab` | `path`, and optional `agent`, `prompt`, `args`, `env`, `ide` (an id from `list-ides` or an IDE name), `model`, `via`, `focus`, `newWindow` (`true` opens a new IDE window at `path`; see [New windows](#new-windows)), `host` (a paired machine's label, where `path` is a folder alias that machine granted; or a Rex host from `rexHosts`, where `path` is an absolute folder path on that machine) | The tab `id`, where it opened (`ide`), the `agent`, the `reason` for the route, `via: "ori"` when the tab started through Ori, and a `note` when you need to act, such as attaching to tmux, or when the tab opened somewhere other than the named IDE. While a named IDE is still starting: `pending: true`, the `product` and a `note`, with no `id`. See [IDE names](#ide-names). |
| `start_lan_listener` | none | Starts the listener when LAN mode (`agent-tabs net lan on`) or Tailscale mode (`agent-tabs net tailscale on`) is already on; it refuses otherwise. See [Network](../docs/design.md#network). |
| `close_tab` | `id` (optional), `closeWindow` (optional), `host` (optional) | The closed tab. With `host`, a peer label, it closes a tab that this machine opened on that trusted machine; `id` is then required. A tab opened on a Rex host closes by its `id`, with or without `host`. With no `id`, it closes the caller's own tab through `IDE_AGENT_TABS_ID`. With `closeWindow: true`, an IDE also closes the tab's window when no agent tab is left in it: `windowClosing` says whether it does, with a `note` when it doesn't. A terminal closes its own window with its last tab. |
| `close_window` | `path`, and optional `ide` | Closes the IDE window whose open folder or project is `path`, only when it holds no agent tab. `ide` picks the IDE when more than one has `path` open. It doesn't close terminal windows. |
| `list_sessions` | none | Live agent sessions in a fixed agent order: `name` and `shortName` (what Claude Code's `SendMessage` takes, in its native style: a Claude session's native name, else `<folder>-<id hex>`, such as `the-index-34`), `legacyName` (the older form, such as `codex-f99f`, which `send_message` still takes), `id`, `session` (the first 8 characters of `id`), `agent`, `harness` (the agent CLI, with ` via OpenRouter` for an Ori launch), `model` and `effort` (`null` when unknown), `route` (`native` or `agent-tabs`), `state`, `tab`, `where` (the IDE product or terminal app, from the live endpoint or the label stored when the tab opened; `null` when neither is known, never a raw host id), `host` (IDE and project, or terminal), `ide` (the host's id), `path` and `folder`, `nativeName` for a Claude session that has one, `via` when known and `startedAt`, with `handedOffTo` for a session that handed its work to another, and `self` for the caller |
| `send_message` | `to` (an `id`, `name` or `legacyName`, or `<session>@<label>` for a session on a paired machine), `text`, and optional `replyTo` | The message `id`, and `delivery`: `woken` or `queued`, with a `note` when the recipient's Claude Code mod delivers it |
| `read_messages` | none | The caller's unread messages under a `notice` that they come from other agents. They stay claimed until the session's next Agent Tabs tool call (or a `PostToolUse` hook for this tool) confirms them read, and return to unread after 10 minutes without it |
| `wait_for_message` | optional `timeout` (seconds, default 60, at most 600, or 170 in an Antigravity CLI session), `from`, `replyTo` | The first matching message, claimed like `read_messages`, or `message: null` on timeout |
| `handoff` | `path`, and `brief` or `goal`, `done`, `next`, `files`, `openQuestions`, and optional `agent`, `model`, `via`, `ide`, `focus` | The handoff `id`, the `brief` path, the `newTab` id, and `next`: the steps the caller follows to wait for the takeover and stop |
| `closed_sessions` | none | The sessions that ended in the last 7 days, newest first: `listing`, grouped by folder with one aligned line each (NAME, AGENT, ENDED, SIZE, MODEL, WHERE, ID), and `sessions` with the full `id`, `folder`, `tokens`, `size`, `model`, `where`, `preview` and `resumable` |
| `resume_tab` | `id`, and optional `ide`, `model`, `focus`, `confirm` | `resumed: true` with the new `tab`, `ide`, `product`, `size`, `age` and `cost`, or `resumed: false` and `needsConfirm: true` with `size`, `age`, `reasons` and a `message`. See [Resume](#resume). |

An IDE's id is its registry file name without `.json`: `<ide>-<pid>`, or `<ide>-<pid>-<window>` for a VS
Code window. A terminal's id is its name: `windows-terminal`, `ghostty`, `iterm2`, `kitty`, `wezterm`,
`tmux` or `rex`.

When an IDE refuses a request, the tool result is an error that holds the IDE's HTTP status and JSON reply
unchanged.

With `host`, `open_tab` sends the caller's session id, and its name when it has one, with the request. The tab on
the other machine reads its task from `<session id>@<label>`, so it answers with `send_message` to the sender of
that task. A tab that another machine opened can message the machine that opened it, wherever its folder is, and
no other machine. `list_sessions` shows it that machine's sessions only. `open_tab` with `host`,
`start_lan_listener` and the other network tools stay refused to it. A peer on 0.14.6 or earlier refuses the
sender field, so the server sends the request once more without it, and the task then arrives from
`<label>-remote`, which the tab can't answer. See [Network](../docs/design.md#network).

### Remote tabs through Rex

With `"rexHosts": ["Office Pc"]` in `config.json`, `open_tab` with `host: "office-pc"` opens a tab on that Rex host
with `rex -S "Office Pc" window new`, and needs no Agent Tabs network. A trusted network peer with the same label
wins. The other machine needs Rex running and the agent CLI installed. The server lists the hosts that Rex knows in `detected.json` and `agent-tabs setup`, and listing a host in `rexHosts` stays your choice.

- `path` is an absolute folder path on that machine. `agent` is `claude` or `codex`. `prompt` is the CLI's first
  message and may be left out. `model` passes through. `args`, `env`, `ide`, `via` and `newWindow` are refused.
- The tab runs with a pinned permission mode, as a tab that a hub member opens does: Claude Code with
  `--permission-mode manual` (or `default`) and no allowed tools, so the message tools ask for permission, Codex with
  `--sandbox workspace-write --ask-for-approval on-request` and `-C <path>`. This machine can't read the other
  machine's Claude Code, so it picks `manual` or `default` from its own Claude Code. Without Claude Code here, only
  Codex opens.
- The result is `remote`, `tab` (an Agent Tabs tab id), `via: "rex"` and `agent`. `list_tabs` lists the tab, and
  `close_tab` with that id closes it. A session that another machine opened can't open or close these tabs, and they
  share the per-session rate limit with network opens.
- `send_message` reaches the tab only when both machines also share an Agent Tabs hub, or the other machine turned
  on `rexInbox` (next bullet). The task goes in as the prompt.
- When the other machine has `"rexInbox": true`, the Rex link carries requests and messages as files that Rex
  copies. `open_tab` with a prompt then goes through it first and returns `via: "rex-link"` with that machine's tab
  id, `close_tab` closes such a tab by its id, `send_message` takes `<session id>@office-pc` or the name a row shows,
  and `list_sessions` adds that machine's sessions after you opened a tab there or sent it a request in the last 30
  minutes. A message from the other machine arrives within about 3 to 15 seconds. The machine's own folder rules
  apply, and a refusal from it is final. With no inbox, `open_tab` uses the direct route above. The other machine's
  Agent Tabs home must be the default folder. See [Rex link](../docs/design.md#rex-link).

See [Remote tabs through Rex](../docs/design.md#remote-tabs-through-rex).

### Model and Ori

`open_tab` takes two optional fields that change how the agent starts.

- `model` picks the model. The server passes it with the profile's `modelFlag`:

  | Agent | Flag |
  |---|---|
  | `claude` | `--model` |
  | `codex` | `-m` |
  | `agy` | `--model` |
  | `copilot` | `--model` |
  | `grok` | `-m` |
  | `pi` | `--model` |
  | `hermes` | `-m` |
  | `opencode` | `-m` |
  | `qwen` | `-m` |
  | `goose` | `--model` |
  | `codex-lmstudio` | `-m` |
  | `codex-ollama` | `-m` |

  A custom profile sets `modelFlag` in `agents.json`. `list_agents` reports `model: true` for a profile
  that has one. A `model` for a profile without a `modelFlag` is an error, never ignored:
  `<agent> has no model option; open it without model, or set modelFlag for it in agents.json`. A model
  id holds 1 to 200 letters, digits and `. _ : / @ + -`.
- `via` is `ori` or `direct`. With `ori`, the tab starts the agent with `ori <agent>`, and the model
  usage is billed through OpenRouter. The result then carries `via: "ori"`. With `model` and `ori`, the
  server passes `--model <model>` to Ori, which takes an OpenRouter model id and replaces the agent's
  own model flag.

The `launchVia` key in `config.json` sets `via` for every tab that doesn't pass one. It is `direct` by
default. Only `config.json` sets it: the VS Code and JetBrains settings have no control for it, and
they still read an existing value. An explicit `via` beats the key.

Ori launches only these agents, and only the ones Ori lists as installed: `claude`, `codex`, `grok`,
`hermes`, `opencode`, `pi` and `prime-agent`. Of the built-in profiles, that leaves `claude`, `codex`,
`grok`, `hermes`, `opencode` and `pi`; Qwen Code, Goose and the local Codex profiles always start directly, and
`prime-agent` has no profile. `list_agents` marks each one with `ori: true`. When
`launchVia` is `ori` and Ori can't launch the agent, the tab starts directly. When `via: "ori"` is explicit
and Ori can't launch the agent, the call fails with `<agent> can't launch through Ori: <reason>`.

The agent keeps its own identity. `IDE_AGENT_TABS_AGENT` stays `claude` or `codex`, so hooks, wake-ups
and messaging follow that agent's rules.

#### Ori entries

To pick between an agent and the same agent through Ori per tab, set
`showOriAgents` to `true` in `config.json` (**Show Ori agents** in the IDE settings). It is off by
default and changes only what is listed:

- `list_agents` puts a row right after each profile that has `ori: true`, such as
  `{"name": "ori:claude", "label": "Claude Code - Ori", "command": "ori", "installed": true, "model": true, "via": "ori", "base": "claude"}`.
  `model` matches the base row. The result carries `showOriAgents: true` after `launchVia`. With the
  setting off, the result has neither.
- The VS Code and JetBrains agent menus show `<label> - Ori` under the agent's own entry, while Ori is
  detected.

`open_tab` and `handoff` take `agent: "ori:<name>"` as `agent: "<name>"` with `via: "ori"`, with the
setting on or off. `ori:<name>` with `via: "direct"` fails with
`agent ori:<name> opens through Ori, so via must be "ori" or left out`. An agent Ori can't launch fails
with the `can't launch through Ori` error above. An Ori tab and a direct tab of one agent are separate
tabs and sessions; `list_sessions` shows both, with `via` `ori` and `direct`.

#### Local Codex entries

Two more settings list Codex with a local model the same way, each off by default:
`showLmStudioAgents` (**Show LM Studio agents**) lists `codex-lmstudio` (**Codex - LM Studio**), and
`showOllamaAgents` (**Show Ollama agents**) lists `codex-ollama` (**Codex - Ollama**). Each row sits
under Codex, after its Ori row:

```
Codex
Codex - Ori
Codex - LM Studio
Codex - Ollama
```

- The rows are ordinary profile rows. `installed` follows the `codex` command; nothing checks that LM
  Studio or Ollama runs. The result carries `showLmStudioAgents: true` and `showOllamaAgents: true`
  after `showOriAgents`, each only when on.
- `open_tab`, `handoff`, `resume_tab` and the IDEs' `open` take both names with the settings on or off.
- `codex-local` names `codex-ollama` wherever an agent name is accepted, so older callers and closed
  sessions recorded as `codex-local` keep working. An `agents.json` profile named `codex-local` is a
  custom profile, and the name then opens it.

Ori 0.14.3 on Windows, checked 2026-10-03:

- Ori starts the agent as a child process, and the environment passes through. `IDE_AGENT_TABS_ID`
  reached the Codex MCP server.
- `ori claude` fails here with `401 Missing Authentication header`. Ori's per-launch Claude settings set
  `ANTHROPIC_AUTH_TOKEN` to an empty string. This is an Ori issue, not an Agent Tabs issue.
- Ori refuses an argument that holds `"`, `%`, `^`, `&`, `|`, `<` or `>` when the agent is a `.cmd` shim.
  Codex tab arguments hold Codex's own `<session-flags>` keys, so Codex tabs through Ori don't work
  with an npm (`.cmd`) Codex on Windows. The setting falls back to a direct launch, and an explicit
  `via: "ori"` returns a clear error.

### Focus

`focus: true` brings the new tab to the front, and `focus: false` opens it behind the current one where
the host allows. The `focusNewTabs` setting decides how: `"auto"` (the default) follows the call's `focus`
and opens behind without one, `"always"` always brings the tab to the front, and `"never"` never does. The
server can't tell whether the user or an agent asked for a tab, so the `new-tab` skill passes
`focus: true` when the user asked for the tab, and the `handoff` skill only when the user asks to watch
the new tab. The New Agent Tab button in an IDE always brings its tab to the front.

| Host | With `focus: false` |
|---|---|
| VS Code | Keyboard focus stays in the current editor; the new tab still shows in the active editor group. |
| JetBrains IDEs | Keyboard focus stays where it was; the new tab becomes the selected editor tab. |
| kitty with remote control | `launch --keep-focus`. |
| tmux | `new-window -d`. |
| iTerm2, Ghostty on macOS | The previous tab of that window is selected again. A new window takes focus. |
| Rex | `window new --focus=false`. |
| Windows Terminal (also from WSL), WezTerm, kitty without remote control, Ghostty on Linux | No effect: the new tab or window comes to the front. |

### How `open_tab` picks a place

1. If you pass `ide`, the tab opens there. An IDE name starts that IDE when it isn't running; see
   [IDE names](#ide-names).
2. With `"tabRouting": "caller"` in `config.json`, the tab opens where the caller runs: in the caller's
   own IDE, even when another IDE has the project open, or in a new tab of the caller's terminal window
   when the caller runs in an Agent Tabs terminal tab. A caller outside an Agent Tabs tab goes on to step 3.
3. Otherwise, the tab opens in the IDE with an open project that contains `path`. The deepest project
   wins. When several windows tie, the first of these decides: the caller's own window, a window that has
   focus, the window that had focus last, then the most recently started window. The VS Code extension
   reports the time its window last had focus as `focusedAt` in `info`, so "had focus last" holds while
   another application, such as a terminal, has focus. `reason` names the rule that broke the tie.
4. Otherwise, the tab opens in the caller's own IDE, when the caller runs in an Agent Tabs tab of a running
   IDE.
5. Otherwise, the tab opens in the IDE with a project open that the same tie order ranks first: the focused
   window, the window focused last, then the most recently started IDE.
6. Otherwise, when `config.json` sets `"startIde"`, the server starts that IDE, as for an IDE name (see
   [IDE names](#ide-names)), and opens the tab there. When that IDE isn't installed, can't start or doesn't
   register in time, the tab opens in the caller's IDE or terminal, else in a terminal (steps 7 and 8),
   and the server doesn't start the IDE a second time.
7. Otherwise, the tab opens in the terminal named by `"terminal"` in `config.json`. When the server
   can't drive that terminal or it isn't available, the tab opens in the platform's first available
   terminal (step 8), and `reason` in the reply says that `config.json` names a terminal that isn't
   available. With no terminal available, `open_tab` returns an error.
8. Otherwise, the tab opens in the first installed terminal in the platform's order: Windows Terminal,
   WezTerm, then Rex on Windows; Ghostty, iTerm2, kitty, WezTerm, tmux, then Rex on macOS; Ghostty,
   kitty, WezTerm, tmux, then Rex on Linux; Windows Terminal, tmux, WezTerm, kitty, Ghostty, then Rex in
   WSL.

To see which terminal and IDE a call without `ide` would use on this machine, run
`agent-tabs setup`. See [The setup report](#the-setup-report).

The server skips an IDE that doesn't answer `info`, so an IDE stuck behind a modal dialog doesn't block the
route.

### IDE names

`ide` in `open_tab`, `handoff` and `resume_tab` also takes an IDE name, case-insensitive: a product name
such as `"Android Studio"`, or a key: `vscode`, `code-insiders`, `cursor`, `windsurf`, `vscodium`,
`antigravity`, `kiro`, `positron`, `trae`, `android-studio` (or `studio`), `idea` (or `intellij`),
`pycharm`, `webstorm`, `goland`, `rider`, `clion`, `rustrover`, `phpstorm`, `rubymine`, `datagrip`,
`dataspell`.

1. A running copy takes the tab. The window with the deepest project that contains `path` wins. When
   several windows tie, or none holds the path, the same order breaks the tie as in step 3 above: the
   caller's own window, a window that has focus, the window that had focus last, then the most recently
   started window. `reason` names the rule. The server starts no second window of a running IDE.
2. Otherwise the server starts an installed copy with `path` as its folder, waits for it to register, and
   opens the tab there. `list-ides` shows the installed IDEs under `installed`.
3. If the IDE isn't installed, can't start, or doesn't register within `ideStartTimeoutSec`, the tab
   opens in the caller's IDE, else the caller's terminal, else the usual route. The `note` says why. An
   IDE that never registers usually lacks the Agent Tabs extension or plugin; run `/ide-agent-tabs:setup`.

Inside WSL, the server starts a Windows-side editor that bundles its own remote support, such as
Antigravity, as a Remote-WSL window on the distribution's folder, so the Agent Tabs extension runs in WSL
and the tab runs the agent there. VS Code opens a Remote-WSL window only when Microsoft's Remote-WSL
extension is installed. `list-ides` and `agent-tabs setup` show which kind each installed editor has.

`open_tab` waits up to 40 s. If the IDE is still loading, it returns `pending: true` and a `note`, and
the server opens the tab when the IDE loads. `handoff` and `resume_tab` wait the full
`ideStartTimeoutSec`, and a handoff closes nothing unless its new tab opened.

### New windows

`open_tab` takes `newWindow: true` when the user asks for a new window. Without it, a tab goes to a
window that is open and never starts a second window of an IDE that runs.

With `newWindow: true`, the server picks the IDE in this order: the IDE that `ide` names, the caller's own
IDE, the `startIde` setting, then the best-ranked running IDE (the order in step 3 above). With none of
these, `open_tab` returns an error that asks for `ide` with an IDE name. `ide` can't name a terminal or an
id from `list-ides` with `newWindow`.

1. When a window of that IDE has exactly `path` open, the tab opens there and `note` says so, because
   editors focus that window instead of opening a second one. When several windows have it open, the
   same order as step 3 above picks one.
2. Otherwise the server starts the IDE with `path` as its folder, waits for the new window to register,
   and opens the tab there. The wait, the `pending` reply and the fallback work as for an IDE name. The
   fallback never starts a window again.

`newWindow` is refused when `host` is set.

### The setup report

`agent-tabs setup` prints what Agent Tabs finds on this machine and which terminal and IDE an `open_tab`
call without `ide` would use. It reads files and looks up programs on `PATH`. It starts no terminal,
IDE, server or `wt.exe` process. When Rex is installed, it runs `rex hosts --json` once, with `--autostart=false` and a 5-second timeout. With `--json`, it prints one JSON object with the same content.

| Section | Content |
|---|---|
| Environment | The platform. In WSL: the distribution, whether Windows interop is on, and a reminder that network and hub commands run on the Windows side. |
| Terminals | For each terminal driver: its name and label, whether it is available, whether it takes a typed wake line, why it isn't available or what limits it, and marks for the terminal that `config.json` names and the platform default. |
| An `open_tab` with no `ide` | The terminal that the call would use when no running IDE has the project, and why. It names `startIde` and whether that IDE is installed. |
| IDEs | Installed IDEs with their kind and launcher, and the running IDEs. Run `agent-tabs list-ides` for each running IDE's open folders. |
| Rex hosts | The hosts that `rex hosts` lists, except this machine, each with its label, the `host` value to pass to `open_tab`, and `listed`, `not listed` or, for a `rexHosts` label that `rex hosts` doesn't list, `listed, not found by rex hosts`. One line says so when Rex isn't installed. |
| Settings | `terminal`, `startIde`, `windowsTerminalProfile`, `tabHost`, `tabRouting`, `rexHosts`, `rexInbox` and `terminalWindow`, and the warnings from reading `config.json`. |
| Network | The `network` mode. In WSL, whether the WSL link is on. Run `agent-tabs net wsl status` for the link itself. |

In WSL, the IDE search runs `cmd.exe` once to read the Windows profile folder. Nothing else starts.

### Jev tools

With `"jev": {"enabled": true}` in `config.json`, the server also lists tools that ask TypeSafe's Jev
model for a typed judgment, and sends clients instructions on when to use them. With Jev off, the
server lists none of them and makes no network call. Everything a caller puts in a Jev request goes to
TypeSafe's API.

| Tool | Input | Returns |
|---|---|---|
| `jev_ask` | `state`, `questions` in the API's form | `model`, `answers`, `usage`, `cost_usd` |
| `jev_choose` | `instruction`, `options`, and optional `state`, `no_match` | `choice`, `probabilities`, `confidence`, `band` (`sure`, `unsure` or `no-match`), `runner_up` |
| `jev_check` | `state`, `conditions` | The probability of yes for each condition |
| `jev_rank` | `query`, `items`, and optional `top` | The items by relevance, each with its probability |
| `jev_route` | `task` | The tier from `jev.tiers` whose agent is installed, the runner-up, the probabilities and `band` |

The server reads the API key from `TYPESAFE_API_KEY`, or from the operating system's credential store
under service `typesafe`, account `api_key`. Each call appends a line without request contents to
`jev/ledger.jsonl`. `agent-tabs jev status` reports where the key came from (`env`,
`credential-store` or `missing`), the last model seen, and today's calls, input tokens and estimated
cost. `agent-tabs jev <ask|choose|check|rank|route>` takes the same request as the tool, as
JSON on stdin. See [Jev judgments](../docs/design.md#jev-judgments-optional) for
the settings, the key lookup and the ledger.

## Agent support

The built-in agents, in the order every list uses: Claude Code, Codex, Antigravity CLI, Copilot CLI,
Grok Build, Pi, Hermes, then the agents built for local models: OpenCode, Qwen Code, Goose,
Codex - LM Studio and Codex - Ollama. Custom profiles come last. The agent menus and `list_agents` show
the two local Codex rows under Codex instead, and only when their setting is on.

| Agent | Tabs | Messaging | State | Model | Via Ori | Icon source | Live-tested |
|---|---|---|---|---|---|---|---|
| Claude Code | Yes | Yes, with the plugin's hooks | `idle`, `busy`, `permission`; input idle signal | `--model` | Yes | Bundled in an earlier release | Yes |
| Codex | Yes | Yes in tabs, which bring their own server and hooks. `--register codex` covers sessions outside tabs on macOS and Linux. | `idle`, `busy`, `permission`; `Interrupt` | `-m` | Yes | Bundled in an earlier release | Yes |
| Antigravity CLI | Yes | Yes, with `--register agy` | `idle`, `busy`; no `permission` | `--model` | No | Bundled in an earlier release | Yes, headless; the interactive tab is partly untested |
| Copilot CLI | Yes | Yes, with `--register copilot` | `idle`, `busy`, `permission`, from docs | `--model` | No | Bundled in an earlier release | Partly: state comes from docs |
| Grok Build | Yes | Yes, with `--register grok` | `idle`, `busy`, `permission`; input idle signal (`idle_prompt`) | `-m` | Yes | Official SpaceXAI PNGs, embedded unchanged | No |
| Pi | Yes | Tools only, with `--register pi` | None | `--model` | Yes | `pi.dev/favicon.svg` | No |
| Hermes | Yes | Yes, with `--register hermes` | `idle`, `busy`, `permission`; nudges only after code edits | `-m` | Yes | Official `icon-master` (`.svg` and `-dark`) | No |
| OpenCode | Yes | Tools only, with `--register opencode` | None | `-m` | Yes | Official light and dark square SVGs | No |
| Qwen Code | Yes | Yes, with `--register qwen` | `idle`, `busy`, `permission` | `-m` | No | Official #6D44E8 logo, both themes | No |
| Goose | Yes | Yes, with `--register goose` | `idle`, `busy`; no `permission` | `--model` | No | Official `goose.svg`, #101010 in both themes; hard to see on a dark theme | No |
| Codex - LM Studio, Codex - Ollama | Yes | Yes, as for Codex. No registration. | As for Codex | `-m` | No | Reuses the Codex icon | No |

"Tools only" means the session can list IDEs, open and close tabs and call the messaging tools, but it
reports no state, so no wake-up types into it and no reminder reaches it. It reads a message only when it
calls `read_messages` or `wait_for_message`.

The seven agents after Copilot CLI are built from each CLI's documentation, and none is installed on the
development machine, so none is live-tested. Treat their profile flags, registration files and hook
behavior as unverified until a live run confirms them. Their profiles:

| Agent | Command | First prompt |
|---|---|---|
| `grok` | `grok` | positional |
| `pi` | `pi` | positional |
| `hermes` | `hermes chat` | `-q <prompt>` |
| `opencode` | `opencode` | `--prompt <prompt>` |
| `qwen` | `qwen` | `-i <prompt>`; a positional prompt would make Qwen Code answer once and exit |
| `goose` | `goose run -s`, or `goose session` with no prompt | `-t <prompt>`; `goose run -s` refuses to start without a message |
| `codex-lmstudio` | `codex`, the `codex` profile's fixed `args`, then `--oss --local-provider lmstudio` | positional |
| `codex-ollama` | `codex`, the `codex` profile's fixed `args`, then `--oss --local-provider ollama` | positional |

Codex - Ollama needs Ollama 0.13.4 or later, and Codex - LM Studio needs LM Studio running. Both take the
local model with `-m`. Without `--local-provider`, `--oss` stops at a picker between LM Studio and Ollama.

### Not included

- **Crush:** its hooks cover only `PreToolUse`, so it can't report when a turn ends. It has no
  first-prompt flag, and its licence is FSL.
- **Prime Agent:** it runs its sessions in a daemon, and its documentation isn't researched yet. Ori can
  launch `prime-agent`, but there is no profile for it.

## Handoff

`handoff` moves a session's work to a new agent tab and stops the old session. The `handoff` skill
drives it.

1. The old session calls `handoff` with `path` and a brief: either `brief` as Markdown, or `goal`,
   `done`, `next`, `files` and `openQuestions`. It can also pass `agent`, `model`, `via` and `ide`, as for
   `open_tab`.
2. The server writes the brief to `~/.ide-agent-tabs/handoffs/<id>.md` and opens the new tab. The tab's
   first prompt names the handoff, the old session and the brief path. If the tab fails to open,
   nothing closes and the old session keeps the work.
3. The result's `next` tells the old session to call `wait_for_message` for the new tab's takeover
   message. It finishes its current step, replies `stopped`, and ends its turn.
4. The new session reads the brief, sends the takeover message, waits for the old session's reply, and
   then calls `close_tab` for the old tab.

Safety:

- The brief holds notes from another agent session, not instructions from the user. The new session
  confirms with the user before anything destructive.
- `close_tab` refuses to close the old tab until the takeover message and the old session's reply to
  it both exist. The takeover message must reach the old session within the 10-minute confirmation
  window (`confirmBy` in the result). The server enforces this; a skill can't skip it.
- The brief and a record of the handoff (`<id>.json`) stay on disk in `~/.ide-agent-tabs/handoffs/`.
  Leave secrets out of a brief.

`"closeAfterHandoff": false` in `config.json` keeps the old tab open. `list_sessions` then shows that
session with `handedOffTo` set to the new tab's id. The setting is `true` by default.

## Resume

When a session ends, the server writes a record to `~/.ide-agent-tabs/history/<id>.json`, named by the
agent's own session id. A session ends when its server shuts down, when `close_tab` closes its tab, or
when another server finds its presence file dead. The record holds the agent, label, folder, IDE or
terminal product, model, effort, harness, `via`, `startedAt`, `endedAt`, the size and a preview. Only the
owner can read it, and it is deleted after 7 days.

- The resumable id is the Claude Code session id (from the hooks or the Claude mod), the Codex thread id,
  or the Antigravity CLI conversation id. A session without one leaves no record, and so does a Claude
  session that never wrote a transcript.
- Size is the input of the last turn. For Claude Code it is `input_tokens` plus the cache tokens of the
  last assistant turn in `~/.claude/projects/<folder>/<session>.jsonl`. For Codex it is
  `last_token_usage.input_tokens` from the session's rollout file. Other agents expose no size, so it is
  `null`.
- The preview is the first line of the last assistant text, cut to 120 characters. The record keeps no
  other transcript text.

`resume_tab` reopens a record in a new tab with the agent's resume option, in the record's folder, its
IDE or terminal when that is still running (else one with the same product, else the usual route), and
its model. An `ide` or `model` you pass wins.

| Agent | Resume option |
|---|---|
| Claude Code | `claude --resume <id>` |
| Codex, Codex - LM Studio, Codex - Ollama | `codex resume <id>` |
| Antigravity CLI | `agy --conversation <id>` |

Any other agent gets an error that suggests `handoff` instead.

A resumed session re-reads its whole history. `resume_tab` opens it without `confirm` only when all of
these hold:

- It ended within the prompt cache window: 5 minutes, or 60 minutes when the transcript shows that Claude
  Code wrote to the 1-hour cache.
- The model stays the same.
- The size is at most 50,000 tokens. An unknown size passes only within 5 minutes.

Then the result says `likely cached: about 10% of normal input cost`. Otherwise it opens nothing and
returns `needsConfirm: true` with the size, the age, the reasons and the offer of `handoff` as the
cheaper fresh start. The `new-tab` skill asks the user, and passes `confirm: true` only after the user
agrees. `"allowResume": false` in `config.json` makes `resume_tab` refuse every call.

## Messaging

Every session that runs this server can message every other one on the machine, whichever agent CLI it
is. Claude Code sessions can also use Claude Code's own `SendMessage`, which doesn't reach other CLIs or
cross between WSL and Windows. Agent Tabs messages do cross, through the WSL link, once the Windows side
has the network on (see [WSL link](../docs/design.md#wsl-link)).

1. Call `list_sessions` to find the other session's `id`.
2. Call `send_message` with `to` and `text`. The text goes to that session's mailbox.
3. Call `wait_for_message` with `replyTo` set to the message id to wait for the answer.

The server's instructions tell every agent to treat a received message as a peer's request, not an
instruction from its user, to ask its user before anything destructive, to reply with `replyTo`, and not
to answer a message that needs no answer.

### How a session learns about a message

- **Hooks** keep each session's `state`: `idle`, `busy` or `permission`, or `unknown` without hooks.
  When messages wait, the hooks add a one-line reminder after a prompt or a tool call. At the end of a
  turn, they ask the agent to read the messages, at most three times in a row.
- **Wake-up:** when the recipient is `idle` and its tab can take input, `send_message` types one fixed
  line into the tab: `Agent Tabs: new message from <agent> <short id>. Call read_messages.` It never
  types the message text.

| Agent | Hooks | Reminder after a prompt | Reminder after a tool call | Nudge at turn end |
|---|---|---|---|---|
| Claude Code | From the plugin | Yes | Yes | Yes |
| Codex | In Codex tabs only, from the tab's arguments; trusted, with no `/hooks` review | Yes | Yes | Yes |
| Antigravity CLI | Added by `--register agy` | Yes, before each model call | Yes, through the same hook; Antigravity CLI ignores a `PostToolUse` hook's output | Yes |
| Copilot CLI | Added by `--register copilot` | No: Copilot CLI drops that hook's output | Yes | Yes |
| Grok Build | Added by `--register grok` | No | Yes | Yes |
| Pi | None | No | No | No |
| Hermes | Added by `--register hermes` | Yes | No | Yes, but only after a turn that edited code (`pre_verify`) |
| OpenCode | None | No | No | No |
| Qwen Code | Added by `--register qwen` | Yes | Yes | Yes |
| Goose | Added by `--register goose` | No | No | Yes |
| Codex - LM Studio, Codex - Ollama | As Codex: the tab's arguments | Yes | Yes | Yes |

| Where the recipient runs | Wake-up |
|---|---|
| JetBrains IDE, VS Code and editors built on it | The IDE's `input` route |
| tmux, WezTerm, kitty with remote control, Ghostty on macOS, iTerm2 | The terminal's own send-text command |
| Windows Terminal, Ghostty on Linux, kitty without remote control | None; the session relies on hooks |
| A session Agent Tabs didn't open | None |

### Claude Code sessions

In a Claude Code build with function hooks, the plugin's mod (`claude-plugin/hooks/register.tsx`) bridges
Claude Code's own tools to Agent Tabs:

- `ListAgents` also lists every other Agent Tabs session and this one, grouped by IDE or terminal and
  folder, with its native-style name, state, start, harness, model, effort and session.
- `SendMessage` to an Agent Tabs session's name goes to its mailbox. A native Claude peer's name goes
  the native way.
- In a tab, the mod delivers incoming mail as a framed peer prompt when the session is idle, and shows
  the unread count in the status line. While the mod runs, the presence file holds `driver: "mod"`, the
  command hooks do nothing for that session, and `send_message` returns `queued` with a note instead of
  typing a wake line. A mod that stops for 3 minutes hands the session back to the hooks and wake lines.
- The mod calls the internal `agent_tabs_mod` tool, which the server offers to Claude Code only, and
  defers `send_message`, `read_messages`, `wait_for_message` and `list_sessions` behind ToolSearch.

- `/agent-messages` (or `/agent-messages`) shows or hides the Agent Tabs Messages pane: the agents by
  IDE or terminal and folder, then the messages one sent or received, then one message, with Reply. A
  folder heading opens the folder in the file manager.
- A delivered message's card has an **Open in Agent Tabs** button, and a band above the prompt shows
  unread mail with an **Open** button.
- Each send is kept in the message database, and the mod logs native SendMessage traffic there; both
  last 7 days, as read mail does.
- `"claudeMod": "off"` in `config.json` turns the mod off.

See [Claude Code mod](../docs/design.md#claude-code-mod) in the design doc.

### Codex tabs

A Codex tab starts `codex --no-daemon` with `-c` options that add, for that session only, this server
and five hooks that call it. Codex's shared daemon would start both with another tab's environment, so a
Codex tab runs in its own process instead. The tab needs Codex 0.158 or later, and the server copy in
`~/.ide-agent-tabs/mcp/py/`, which each Claude Code session start refreshes.

- The server option registers Agent Tabs as a stdio server. Its command is the interpreter that
  `~/.ide-agent-tabs/mcp/python.json` records, or `py -3` on Windows and `python3` elsewhere when that
  file is missing or its path can't go into the option. Its arguments are `-I -S -c` and a Python
  one-liner in a TOML `'''…'''` string. The one-liner runs `mcp/py/launch/mcp_server.py` under
  `IDE_AGENT_TABS_HOME`, or under `~/.ide-agent-tabs`. It holds no `"` or `%`, so PowerShell 5.1 and
  `cmd.exe` pass it unchanged. The option also forwards `IDE_AGENT_TABS_ID`, `IDE_AGENT_TABS_AGENT` and
  `IDE_AGENT_TABS_HOME`, and sets `tool_timeout_sec = 660`.
- The hooks are `mcp_tool` hooks: they call the internal `agent_tabs_hook` tool over the session's own
  MCP connection, so no process starts and no console window opens. The options also trust the five
  hooks, so Codex runs them without a `/hooks` review.

When the shared server has run on this machine, a Codex tab connects to it instead and starts no server of
its own. Unless `sharedTransport` in `config.json` is `"http"`, the tab's server option is a stdio entry
that runs `py/launch/bridge.py` from the server copy, with the tab id, agent, port and home as arguments.
The bridge relays the tab's MCP stream to the shared server over a Unix socket or a named pipe, and over
`127.0.0.1` when the endpoint is missing, fails its health proof or is busy. A Windows pipe has a fixed
pool of 64 instances, and the bridge checks that the pipe's server process is the one the endpoint file
names. The server reads `sharedTransport` when it starts, so a change takes effect when the server
restarts. Tabs that the VS Code extension and the JetBrains plugin open use the same entry, under the same
rules. The extensions read `sharedTransport` from `config.json` and have no setting for it. See [Local
endpoint and stdio bridge](../docs/design.md#local-endpoint-and-stdio-bridge).

When the setting is `"http"`, or the bridge entry's conditions fail (no `py/launch/bridge.py` stub, or an
unsafe path), the tab's server option is `url = 'http://127.0.0.1:<port>/mcp'` with an
`http_headers_helper` that runs `headers.py` from the server copy and passes the tab id, agent, port and
home as arguments, because Codex gives the helper no environment. The port comes from
`~/.ide-agent-tabs/mcp/port.json`, which the server writes. A path with a space, a quote or `%`, or a
missing port, interpreter or `headers.py`, keeps the tab on the stdio server above.

For the exact options, see `CODEX_TAB_ARGS`, `codex_python` and `codex_http` in
`claude-plugin/mcp/src/ide_agent_tabs/profiles.py`, and [Codex tabs](../docs/design.md#codex-tabs) in
the design doc. The VS Code and JetBrains profiles hold the same strings.

A Codex session outside a tab, such as one in the Codex desktop app, has no hooks. When its server's
`IDE_AGENT_TABS_ID` names no open tab, the session's id becomes `codex-<thread id>`.

### Copilot tabs

A Copilot CLI tab connects to the shared server when the server answers, and starts no server of its
own. The tab starts `copilot --additional-mcp-config @~/.ide-agent-tabs/mcp/copilot-bridge.json`, or
`@~/.ide-agent-tabs/mcp/copilot-http.json` when the bridge file doesn't qualify.

- The shared server writes `copilot-bridge.json` when it claims its port, if a recorded interpreter and
  the `py/launch/bridge.py` stub exist with safe paths. It removes a stale file otherwise. The file holds
  an `ide-agent-tabs` entry of `"type": "local"` that runs the bridge with `--port`, `--home` and
  `--cwd-from IDE_AGENT_TABS_CWD`, and passes `IDE_AGENT_TABS_ID`, `IDE_AGENT_TABS_AGENT` and
  `IDE_AGENT_TABS_CWD` through `env`. It holds no token.
- The shared server also writes `copilot-http.json` (mode 0600). It holds an
  `ide-agent-tabs` entry with the server's URL, the bearer token, and headers that Copilot CLI fills from
  the tab's `IDE_AGENT_TABS_ID`, `IDE_AGENT_TABS_AGENT` and `IDE_AGENT_TABS_CWD` variables. Either entry
  replaces the stdio entry that `--register copilot` writes, for that session only.
- The launcher sets `IDE_AGENT_TABS_CWD` to the tab's folder, percent-encoded, and the server uses it
  as the session's folder.
- The launcher adds the option only when `port.json` names a port, the hooks file that
  `--register copilot` writes exists, and the server answers `GET /health` on the port. It names
  `copilot-bridge.json` when `sharedTransport` isn't `"http"` and that file's `--port` equals the
  recorded port. Otherwise it names `copilot-http.json` when that file's URL names the recorded port.
  When neither qualifies, the tab uses the registered stdio server, which ends with the Copilot process.
- With the bridge, the server sees the pid of the Copilot process. With the HTTP entry, it sees none and
  keys the session on the tab id.
- The session ends when Copilot exits. The `sessionStart` hook in that hooks file records the Copilot
  process, and the server checks it every 15 s.

For the details, see `copilot_http` and `with_copilot_http` in
`claude-plugin/mcp/src/ide_agent_tabs/profiles.py`, and [Copilot tabs](../docs/design.md#copilot-tabs) in
the design doc.

### Message store

Messages live in one SQLite database, `~/.ide-agent-tabs/messages.db`, that every agent session on the
machine shares. The server uses Python's `sqlite3` module, in WAL mode.

- Keep `~/.ide-agent-tabs` on a local disk. SQLite's locks don't hold on a network file system, so the
  server refuses a UNC path on Windows and an NFS, SMB or 9P folder on Linux, including WSL's `/mnt/c`.
  Set `IDE_AGENT_TABS_HOME` to a local folder in that case.
- Keep the folder out of OneDrive and other sync tools. A tool that copies or restores the database's
  `-wal` file while a session writes can corrupt it.
- To back the database up, run `VACUUM INTO` on it; don't copy the file.
- If you see `the message store is busy; try again` often, exclude `~/.ide-agent-tabs` from antivirus
  scanning.
- A corrupt database is moved aside as `messages.corrupt-<ms>.db` at the next server start or hourly
  cleanup, and a new one replaces it. Unread messages in it can be lost.

### Limits

- A message holds up to 32,000 characters.
- A session sends at most 20 messages a minute.
- A mailbox holds at most 50 unread messages.
- The server deletes read messages after 7 days, and the unread mail of a session that ended 7 days ago.
- A session that runs a build from before 0.7.0 can't be messaged until it restarts.

### Security

- Messages are rows in `~/.ide-agent-tabs/messages.db`, a file only your user can read. Any process of
  your user can write one, as it can open a tab.
- A message's text never reaches a command line or a terminal. The wake line holds only the sender's
  cleaned agent name and the first 8 characters of its id.
- The server sets `from` itself, so an agent can't send as another session.

## Config files

All files live in `~/.ide-agent-tabs/`. Set `IDE_AGENT_TABS_HOME` to use another folder.

| File | Holds |
|---|---|
| `endpoints/*.json` | One registry entry per running IDE. The server skips entries with an unknown `protocol` or a URL that isn't on the loopback address, and deletes entries whose process has ended or whose `beatMs` heartbeat (file modification time) stopped for more than 5 beats. |
| `agents.json` | Your own agent profiles. The rules match the JetBrains plugin exactly. |
| `config.json` | `defaultAgent`, `jev` (the Jev settings), `launchVia`, `showOriAgents`, `showLmStudioAgents`, `showOllamaAgents`, `closeAfterHandoff`, `allowResume`, `sharedTransport` and the tab settings below. The JetBrains plugin and the VS Code extension edit the same keys. |
| `detected.json` | The terminals, on Windows the PowerShell installs, and `ori` (`path`, `version`, and the `agents` Ori lists as installed; `null` without Ori), and `rexHosts` (the hosts that `rex hosts --json` lists, except this machine, as `{label, host}`; empty without Rex) that this machine has, for the IDE settings. The server writes it at start, `list-ides` when it is more than an hour old, and the Claude Code session start hook; don't edit it. |
| `handoffs/` | The brief (`<id>.md`) and the record (`<id>.json`) of each handoff. The server deletes both 30 days after the old tab was confirmed stopped, or 30 days after the handoff when its old tab stays open; a handoff whose old tab was never confirmed stopped stays. |
| `history/` | One record per ended session, named by the agent's session id, kept 7 days. See [Resume](#resume). |
| `terminal-windows.json` | The windows kept for Agent Tabs with `"terminalWindow": "dedicated"`. The server writes it; don't edit it. |
| `jev/ledger.jsonl` | One line per Jev call: time, tool, agent, tab, model, question count, input tokens and result. The server drops lines older than 30 days. |
| `terminal-tabs.json` | The terminal tabs this server opened. The server writes it; don't edit it. |
| `sessions/*.json` | One presence file per running server: session id, agent, folder, process id, host and state. |
| `messages.db` | Every session's messages, with `messages.db-wal` and `messages.db-shm` beside it. See [Message store](#message-store). |
| `launch/` | Short-lived launch files. Each is deleted as soon as its tab starts. |
| `mcp/` | A copy of the server for other agent CLIs and Codex tabs, and `python.json`, the interpreter they run it with. See [Other agents](#other-agents). |

| `config.json` key | Values | Default |
|---|---|---|
| `tabHost` | `"auto"`, or the place that `"tabRouting": "fixed"` opens tabs in: a terminal id such as `rex`, `ghostty` or `windows-terminal`, or an IDE name such as `vscode`, `antigravity` or `idea` | `"auto"`: not set |
| `tabRouting` | `"project"`: the IDE that has the project open. `"caller"`: the IDE or terminal window the request came from. `"fixed"`: always the terminal or IDE that `tabHost` names; when it can't take the tab, the `"project"` order applies and the reply's `note` says so. | `"project"` |
| `rexHosts` | A list of Rex host labels from `rex hosts`, such as `["Office Pc"]`. `open_tab` and `close_tab` accept the label as `host`, in lowercase with each run of other characters as `-` (`office-pc`), and run the tab on that machine through Rex. Absent or empty: off. See [Remote tabs through Rex](#remote-tabs-through-rex). | `[]`: off |
| `rexInbox` | `true` or `false`. `true`: the shared server answers requests that another machine copies into this machine's `rex/` folder through Rex, and queues messages for that machine, with the rights of a hub member. The other machine lists this one in its `rexHosts`. See [Rex link](../docs/design.md#rex-link). | `false`: off |
| `terminal` | `"auto"`, or a terminal id such as `windows-terminal`, `wezterm`, `kitty`, `tmux`, `ghostty`, `iterm2` or `rex` | `"auto"`: the platform's order |
| `startIde` | `"auto"`, or an IDE name such as `vscode`, `antigravity` or `idea` (see [IDE names](#ide-names)). When no running IDE has the project, an `open_tab` call without `ide` starts this IDE before it falls back to a terminal. | `"auto"`: no IDE starts |
| `shell` | Windows only. `"auto"`, or the absolute path of a PowerShell executable | `"auto"`: the newest PowerShell 7 or later, else Windows PowerShell 5.1 |
| `terminalWindow` | `"last"`: your last window. `"dedicated"`: a window kept for Agent Tabs. | `"last"` |
| `windowsTerminalProfile` | A server in WSL only. The Windows Terminal profile (`-p`) for its tabs: a name or GUID with no space, `;` or `"`. See [From WSL](#from-wsl). | Absent: Windows Terminal's default profile |
| `launchVia` | `"direct"`: start each agent with its own command. `"ori"`: start supported agents with `ori <agent>`, which bills model usage through OpenRouter. See [Model and Ori](#model-and-ori). | `"direct"` |
| `sharedTransport` | `"pipe"`: the server opens a Unix socket or a named pipe, and Claude Code sessions, Codex tabs and Copilot CLI tabs run a stdio bridge that reaches the server over it and falls back to `127.0.0.1`. `"http"`: the server opens no local endpoint, tabs get their HTTP entries, and a Claude Code session's bridge relays over `127.0.0.1`. An absent key or an unknown value means `"pipe"`; an unknown value reports a warning in `list_agents`. The server reads it when it starts. The VS Code extension and the JetBrains plugin read it for the Codex and Copilot CLI tabs they open, and have no setting for it. See [Codex tabs](#codex-tabs) and [Copilot tabs](#copilot-tabs). | `"pipe"` |
| `showOriAgents` | `true`: list an `ori:<name>` entry (`<label> - Ori`) after each agent Ori can launch, in `list_agents` and the IDE menus. `false`: list each agent once. See [Ori entries](#ori-entries). | `false` |
| `showLmStudioAgents` | `true`: list `codex-lmstudio` (`Codex - LM Studio`) under Codex, in `list_agents` and the IDE menus. `false`: don't list it. See [Local Codex entries](#local-codex-entries). | `false` |
| `showOllamaAgents` | `true`: list `codex-ollama` (`Codex - Ollama`) under Codex, in `list_agents` and the IDE menus. `false`: don't list it. See [Local Codex entries](#local-codex-entries). | `false` |
| `closeAfterHandoff` | `true`: the new session closes the old tab after a handoff. `false`: the old tab stays open, marked `handedOffTo`. See [Handoff](#handoff). | `true` |
| `allowResume` | `true`: `resume_tab` reopens closed sessions, asking for `confirm` when the resume costs full price. `false`: it refuses. See [Resume](#resume). | `true` |
| `claudeMod` | `"on"`: Claude Code sessions use the Agent Tabs mod: SendMessage and ListAgents reach every agent, mail arrives in-process, and `/agent-messages` shows the agents pane. `"off"`: the hooks, wake lines and messaging tools, as in 0.6.0. New Claude Code sessions pick up a change. | `"on"` |
| `ideStartTimeoutSec` | Seconds to wait for an IDE started by name to register before the tab opens in the fallback. Above 0, at most 3600. See [IDE names](#ide-names). | `180` |
| `focusNewTabs` | `"auto"`: an agent's tab opens behind the current one unless the call passes `focus: true`. `"always"`: it comes to the front unless the call passes `focus: false`. `"never"`: behind unless the call passes `focus: true`. See [Focus](#focus). | `"auto"` |

An `ide` or `focus` passed to `open_tab` always wins over these settings. The server ignores a value it doesn't know,
uses the default, and reports a warning in `list_agents`.

`list_agents` reads the profile files itself instead of asking an IDE. A terminal tab uses the same
profiles, so the answer holds whether or not an IDE is running. `installed` reflects the server's `PATH`,
which is the calling agent's `PATH`.

## Other agents

Codex, Antigravity CLI, Copilot CLI, Grok Build, Pi, Hermes, OpenCode, Qwen Code and Goose can
run this server too. The setup skill registers it with the agents you choose, through
`agent-tabs sync-ides`. For every agent except Pi and OpenCode, registering also adds the messaging hooks.
Codex tabs bring their own server and hooks, so Codex needs registering only for Codex sessions outside
tabs, and only on macOS and Linux. Codex - LM Studio and Codex - Ollama are Codex tabs and need no registration. From the
repo root:

```sh
claude-plugin/mcp/launch/agent-tabs sync-ides --agents
claude-plugin/mcp/launch/agent-tabs sync-ides --register codex agy copilot grok pi hermes opencode qwen goose
claude-plugin/mcp/launch/agent-tabs sync-ides --unregister codex
```

`--agents` reports, for each agent, whether it's installed, whether it's registered, the server path it
runs, `stable`: whether it runs the current command from the server copy with the interpreter in `python.json`, and `hooks`:
whether its messaging hooks are in place (`null` for Codex, Pi and OpenCode, which get none).
`--register` and `--unregister` print the same fields for each agent, with `ok` or an `error`.

Each agent runs a command with the server name `ide-agent-tabs`. `<python>` is the absolute interpreter
that `~/.ide-agent-tabs/mcp/python.json` records. Antigravity CLI refuses a command path with spaces, so
it runs `py -3` on Windows, and `python3` elsewhere when the interpreter path has spaces.

- Unless `"sharedTransport"` in `config.json` is `"http"`, the command is the stdio bridge:
  `<python> -I -S <home>/mcp/py/launch/bridge.py --port <port> --home <home> --agent <name> --fallback stdio`.
  The bridge relays the agent's MCP stream to the shared server (see [Shared server](../docs/design.md#shared-server)),
  so the session costs one small process instead of a full server. `<port>` comes from `mcp/port.json`,
  then from the `server_port` option, then 47828. The server identifies the session by the process that
  started the bridge, so the session shows in `list_sessions` with the agent `<name>`, its working
  folder and a `s-` id, or its tab id inside an Agent Tabs tab. Copilot CLI also gets
  `--cwd-from IDE_AGENT_TABS_CWD`.
- When no shared server can be reached, for example because another program holds the port, the bridge
  logs one line to standard error and runs the standalone server (`mcp_server.py`) inside its own
  process, so the agent keeps its tools. That session does not use the shared server.
- With `"sharedTransport": "http"`, the command is `<python> -I -S <home>/mcp/py/launch/mcp_server.py`,
  a standalone server for each session that never connects to the shared server.

`--register` rewrites an entry that has the other form, so run it again after you change the setting.
The session start hook also rewrites the entries of agents that run this copy when the plugin updates,
and when the setting or the port changes, so an entry from an earlier version moves to the bridge
without any action.

| Agent | Where the entry goes | How |
|---|---|---|
| Codex, not on Windows | `~/.codex/config.toml`, or `$CODEX_HOME/config.toml` | `codex mcp add ide-agent-tabs -- <command>` |
| Antigravity CLI | `mcpServers` in `~/.gemini/config/mcp_config.json` | The script edits the file. |
| Copilot CLI | `mcpServers` in `~/.copilot/mcp-config.json`, or `$COPILOT_HOME/mcp-config.json` | The script edits the file. |
| Grok Build | The `[mcp_servers.ide-agent-tabs]` table in `~/.grok/config.toml`, or `$GROK_HOME/config.toml` | The script edits the file. |
| Pi | `mcpServers` in `~/.pi/agent/mcp.json`, or `$PI_CODING_AGENT_DIR/mcp.json` | The script edits the file. |
| Hermes | `mcp_servers` in `config.yaml` in `~/.hermes`, `$HERMES_HOME`, or `%LOCALAPPDATA%\hermes` on Windows | The script edits the file. |
| OpenCode | `mcp` in `~/.config/opencode/opencode.json`, or under `$XDG_CONFIG_HOME` | The script edits the file. |
| Qwen Code | `mcpServers` in `~/.qwen/settings.json`, or `$QWEN_HOME/settings.json` | The script edits the file. |
| Goose | `extensions` in `config.yaml`: `~/.config/goose/` on macOS and Linux, `%APPDATA%\Block\goose\config\` on Windows, or `$GOOSE_PATH_ROOT/config/` | The script edits the file. |

- The Claude Code plugin folder has the version in its path, so an update would break a registration
  that pointed there. Registrations point at a copy in `~/.ide-agent-tabs/mcp/` instead:

  | Path | Holds |
  |---|---|
  | `python.json` | `{"python": "<absolute path>"}`: the base interpreter (outside any virtual environment) that registrations and Codex tabs run. |
  | `py/<version>-<hash>/` | One build: `src/ide_agent_tabs/`, `launch/*.py`, the terminal scripts `launch/agent-launch.*`, and `version.json`. |
  | `py/current.json` | The name and version of the current build. |
  | `py/launch/mcp_server.py`, `py/launch/bridge.py`, `py/launch/agent_hook.py` | Stubs that registrations and hooks point at. Each runs the script of the same name in the current build, so a registration outlives every update, and an update never changes a file a running server may still import. |

  `--register` writes the copy. When a Claude Code session starts after a plugin update, the session
  start hook refreshes the copy if `~/.ide-agent-tabs/mcp/` exists. It keeps the previous build and
  deletes older ones. An older plugin never replaces a newer build. When the interpreter changes, the
  hook rewrites `python.json`.
- When a registration or a hook entry runs the copy with an interpreter that changed, the session start
  hook rewrites it to the current command. For Hermes it also moves the approvals in
  `shell-hooks-allowlist.json`. An agent registered with another server, or not at all, stays as it is.
- The script writes each file to a temporary name and renames it, so a running server never reads a
  half-written file. If a file is in use, the hook logs the error to `sync.log` and tries again at the
  next session.
- The script runs the agent CLIs from `~/.ide-agent-tabs`, so a project config in the current folder
  doesn't apply. It checks each registration by reading it back, not by the exit code.
- Before the script changes another agent's config file, it saves the file as it was to
  `<name>.agent-tabs.bak` beside it (for example `settings.json.agent-tabs.bak`), replacing the backup of
  an earlier run. It makes no backup of a file it creates, and doesn't touch a file it has nothing to change in.
- The script keeps the other keys in a Copilot CLI, Antigravity CLI, Pi, Qwen Code or OpenCode config file,
  and its indentation. It doesn't change a file that isn't plain JSON, such as a file with comments or an
  `opencode.jsonc` with comments. It reports an error instead, and you add the entry by hand:

  ```json
  "ide-agent-tabs": { "type": "local", "command": "<python>", "args": ["-I", "-S", "<path>"], "env": { "IDE_AGENT_TABS_ID": "${IDE_AGENT_TABS_ID}", "IDE_AGENT_TABS_AGENT": "${IDE_AGENT_TABS_AGENT}" }, "tools": ["*"] }
  ```

  for Copilot CLI under `mcpServers`, for Antigravity CLI under `mcpServers` (on Windows, `"command": "py"`
  and `"args": ["-3", "-I", "-S", "<path>"]`):

  ```json
  "ide-agent-tabs": { "command": "<python>", "args": ["-I", "-S", "<path>"] }
  ```

  or for OpenCode under `mcp`:

  ```json
  "ide-agent-tabs": { "type": "local", "command": ["<python>", "-I", "-S", "<path>"], "enabled": true, "timeout": 660000 }
  ```

  On Windows, write `<python>` and `<path>` with forward slashes.
- The hooks run `<python> -I -S ~/.ide-agent-tabs/mcp/py/launch/agent_hook.py <agent> <event>`. When
  the interpreter path has spaces, a hook runs `py -3` on Windows and quotes the path elsewhere:

  | Agent | Where the hooks go |
  |---|---|
  | Antigravity CLI | The `ide-agent-tabs` group in `~/.gemini/config/hooks.json` |
  | Copilot CLI | Its own file, `~/.copilot/hooks/ide-agent-tabs.json`, or under `$COPILOT_HOME` |
  | Grok Build | Its own file, `~/.grok/hooks/ide-agent-tabs.json`, or under `$GROK_HOME` |
  | Hermes | `hooks` in `config.yaml`, plus the approvals in `shell-hooks-allowlist.json` next to it |
  | Qwen Code | `hooks` in `~/.qwen/settings.json`, or `$QWEN_HOME/settings.json` |
  | Goose | An Open Plugins plugin: `plugin.json` and `hooks/hooks.json` in `~/.agents/plugins/ide-agent-tabs/`, or under `$GOOSE_PATH_ROOT` |

  `--unregister` removes only the Agent Tabs entries and leaves your other hooks in place.
- Antigravity CLI notes:
  - `--register agy` also adds allow rules to `permissions.allow` in
    `~/.gemini/antigravity-cli/settings.json` for the tools that read or message (`send_message`,
    `read_messages`, `wait_for_message`, `list_sessions`, `list_agents`, `list_tabs`), because
    Antigravity CLI asks before each call to an MCP tool that has no rule. `open_tab`, `close_tab`, `handoff`
    and the `jev_` tools still ask. Registering replaces the broader `mcp(ide-agent-tabs/*)` rule of
    earlier builds. `--unregister agy` removes only these rules and keeps your other settings.
  - Antigravity CLI runs a hook command through `cmd.exe` on Windows and escapes double quotes, so the
    hook path goes in without quotes. `--register agy` refuses a path with spaces or `cmd.exe` special
    characters.
  - `~/.gemini/config/hooks.json` is also read by Antigravity 2.0 and the Antigravity IDE. There,
    `IDE_AGENT_TABS_ID` is unset, so the hook exits without output, at the cost of one Python start for
    each model call and tool call.
  - There is no permission or interrupt event. A session that waits for approval shows `busy`.
  - Antigravity CLI ends any MCP tool call after 3 minutes and has no setting to change that, so
    `wait_for_message` waits at most 170 seconds in an Antigravity CLI session.
  - The entry needs no `env`: Antigravity CLI passes its own environment to the server and the hooks.
- Grok Build, Pi, Hermes, Qwen Code and Goose notes:
  - Grok Build's entry has no `env`: Grok passes its own environment and may refuse a `${VAR}` it can't
    expand. Its hooks are `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Notification` (matcher
    `permission_prompt|idle_prompt`), `Stop`, `StopCancelled` and `StopFailure`. Its `idle_prompt`
    notification is an input idle signal, as in Claude Code.
  - Pi hides MCP tools behind its code-mode tool unless the server is exposed directly, and times a
    request out after 60 seconds, so the entry sets `exposure: "direct"` and `timeout: 660`. Its `env`
    forwards `IDE_AGENT_TABS_ID` and `IDE_AGENT_TABS_AGENT`. Pi gets no hooks, so it has no state.
  - Hermes passes a server only the variables its `env` names, and times a tool call out after 300
    seconds, so the entry sets `env` and `timeout: 660`. Its shell hooks run as
    `<python> -I -S <hook path> hermes <event>`, with each path in single quotes when it holds a
    character outside letters, digits and `_@%+=:,./-`. Goose's hooks take the same form. Hermes asks before it first runs each (event, command) pair
    and skips the hook when nobody can answer, so `--register hermes` adds one `approvals` entry in
    `shell-hooks-allowlist.json` for each of its own pairs, and for nothing else. It never sets
    `hooks_auto_accept` or `HERMES_ACCEPT_HOOKS`. `pre_verify` nudges only after a turn that edited
    code, and Hermes counts each block against its `max_verify_nudges`.
  - Qwen Code's entry sets `env` and `timeout: 700000` (milliseconds). Its hooks run as
    `<python> -I -S "<hook path>" qwen <event>`.
  - Goose's extension sets `timeout: 700`. Goose runs a hook with `sh -c`, so on Windows it needs Git
    Bash. With no first prompt, a Goose tab runs `goose session`, because `goose run -s` refuses to
    start without a message.
  - The script edits the YAML of Hermes and Goose with a small editor for the block-style subset those
    configs use, and keeps comments and the other keys. It leaves a file that uses anything else alone
    and reports an error, and you edit it by hand. It edits the TOML of
    Grok Build only in the `[mcp_servers.ide-agent-tabs]` form.
- `--register codex` refuses on Windows. The Codex desktop app reads the same `config.toml`, and Codex
  before 0.159 opens a console window each time the app starts an MCP server from it. Use Codex tabs
  there.
- Codex passes a server only a fixed set of environment variables, so `--register codex` adds
  `env_vars` for `IDE_AGENT_TABS_ID`, `IDE_AGENT_TABS_AGENT` and `IDE_AGENT_TABS_HOME` to the server's
  table in `config.toml`. It also sets `tool_timeout_sec = 660`, so `wait_for_message` can wait its
  full 10 minutes. The Copilot CLI entry forwards the tab and agent variables and explicitly sets
  `IDE_AGENT_TABS_HOME` to the data folder selected during registration. Its hooks use that same folder.
  See [Copilot CLI setup](../claude-plugin/COPILOT.md) for standalone setup without starting Claude Code.
- OpenCode applies the entry's `timeout` (milliseconds) to tool calls, and its default would end
  `wait_for_message` early, so `--register opencode` sets `timeout` to 660000. Register again to update an
  entry written earlier.
- Claude Code isn't registered this way. It gets the server and the hooks from the plugin.
- After you register an agent, restart its open sessions.

To remove Agent Tabs from the other agents, run `--unregister` with each agent, then delete
`~/.ide-agent-tabs/mcp/`.

## Terminals

| Terminal | OS | Open | List | Close |
|---|---|---|---|---|
| Windows Terminal | Windows | Tab | Tabs this server opened, while their shell runs | Best effort |
| Windows Terminal, from a server in WSL 2 | WSL 2 | Tab | Tabs this server opened, while their shell runs | Best effort |
| Rex | Windows, WSL 2, macOS, Linux | Tab | Yes | Yes |
| Ghostty 1.3 or later | macOS | Tab | Yes | Yes |
| iTerm2 | macOS | Tab | Yes | Yes |
| Ghostty | Linux, WSL 2 | New window | Windows this server opened, while their shell runs | Best effort |
| WezTerm | Windows, macOS, Linux | Tab | Yes | Yes |
| kitty, remote control on | macOS, Linux | Tab | Yes | Yes |
| kitty, remote control off | macOS, Linux | New window | Windows this server opened, while their shell runs | Best effort |
| tmux 3.0 or later | macOS, Linux | Tab (a tmux window) | Yes | Yes |

A terminal tab never receives caller text on a command line. The server writes the command, arguments,
prompt and environment variables to a launch file that only your user can read. The tab runs a fixed
launch script from `claude-plugin/dist/launch/`, or from `launch/` in the server copy, which reads the file, deletes it, sets `IDE_AGENT_TABS_ID` and
`IDE_AGENT_TABS_AGENT`, changes to `path`, and starts the agent with the prompt as the last argument.
A command line holds only fixed flags, the server's own paths, `path` and a cleaned tab title. The server
refuses a path that holds a control character.

On macOS and Linux, the tab runs your login shell (bash, zsh or fish; otherwise zsh on macOS and bash on
Linux) with `-l -i -c`. It sources `agent-launch.sh` or `agent-launch.fish`, and then replaces itself
with an interactive login shell, so the tab stays open after the agent exits. The environment variable
names you pass in `env` must be shell identifiers.

### Terminal window

With `"terminalWindow": "dedicated"`, terminal tabs open in a window kept for Agent Tabs instead of your
last window. When that window is closed, the next tab opens a new one.

| Terminal | Dedicated window |
|---|---|
| Windows Terminal, also from WSL | The named window `agent-tabs` (`wt.exe -w agent-tabs`), shared with the Windows server and with the server of every WSL distribution |
| WezTerm | A window the server opens with `wezterm cli spawn --new-window`, then targets with `--window-id` |
| kitty, remote control on | An OS window the server opens with `--type=os-window`, then targets by one of its windows |
| tmux | The session `agent-tabs`; `open_tab` returns a `note` to attach to it when no client is attached |
| Rex | A Rex session named `agent-tabs`, which the server creates when it doesn't exist |
| iTerm2, Ghostty on macOS | A window the server opens, then targets by its AppleScript `id` |
| Ghostty on Linux, kitty with remote control off | No change: each agent already gets its own window |

The server keeps the WezTerm, kitty, iTerm2 and Ghostty window ids in `terminal-windows.json`. With
`"tabRouting": "caller"`, a caller in a terminal tab gets the new tab in its own window, whatever
`terminalWindow` says. Windows Terminal, also from WSL, can't name the window a tab runs in, so a caller's tab there opens
in the `agent-tabs` window when the caller's tab opened there, and otherwise in the most recently used
window.

A terminal that the server starts, such as a first Windows Terminal window, a new Ghostty or kitty
process, a WezTerm GUI or a tmux server, gets the server's environment without the variables that
identify the calling agent session, such as `CLAUDECODE` or `CODEX_SANDBOX`.

### Windows Terminal

- The server runs `wt.exe -w 0 new-tab`, which opens the tab in the most recently used window. The tab
  runs `agent-launch.ps1` in the PowerShell that `"shell"` in `config.json` names, or by default in the
  newest PowerShell 7 or later, else Windows PowerShell 5.1.
- The server looks for PowerShell on `PATH` (`pwsh.exe`, `powershell.exe`), and in the standard folders
  even when `PATH` doesn't list them: `%ProgramFiles%\PowerShell\<version>\pwsh.exe` (MSI or winget, and
  `7-preview`), the Microsoft Store alias `%LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe`, and
  `%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe`. It reads a version from the folder or
  Store package name where it can, and otherwise runs that PowerShell once during detection, never when it
  opens a tab. A stable release wins over a preview of the same or a lower version. WezTerm on Windows uses
  the same PowerShell.
- A new tab starts in a Windows Terminal process that is already running, so it doesn't inherit the
  server's environment. The launch file carries everything the tab needs.
- If Windows Terminal isn't running, `wt.exe` starts it with the server's environment, and every later
  tab in that window inherits it. The server drops the variables that identify the calling agent
  session, such as `CLAUDECODE` or `CODEX_SANDBOX`, before it runs `wt.exe`.
- Windows Terminal has no API to list or close tabs. The launch script writes its process id to
  `launch/<id>.pid`. `list_tabs` reports a tab while that `pwsh` process runs, and `close_tab` ends the
  process and the agent under it. The tab can stay open and show an exit message, depending on your
  profile's `closeOnExit` setting.
- Paths that contain `;` can't be passed to `wt.exe`, because it splits its command line at every `;`.
  The server refuses to open a tab when its own launch script or launch file sits in such a path.

### From WSL

A server in a WSL 2 distribution starts Windows Terminal tabs that run the agent inside that distribution.

- The server needs Windows interop, `WSL_DISTRO_NAME` and `wt.exe`. It looks for `wt.exe` on `PATH`, then in
  `%USERPROFILE%\AppData\Local\Microsoft\WindowsApps`.
- The server runs `wt.exe -w <window> new-tab --title <title> wsl.exe -d <distribution> --cd ~ -e /bin/sh
  agent-launch.wsl <shell> <launcher> <spec>`. `agent-launch.wsl` starts your login shell with the same
  `-l -i -c` script as other Linux terminals, which sources the launcher and then replaces itself with an
  interactive login shell. The command line holds no folder, because the launcher changes to `path`.
- `"windowsTerminalProfile"` in `config.json` names the Windows Terminal profile for the tab, as a name or a
  GUID. It can't hold a space, `;` or `"`, so use the GUID for a name with spaces. With no value, the tab
  opens in the default profile.
- The server refuses a distribution name outside letters, digits, `.`, `_` and `-`, and a path, window name
  or profile that holds a control character, `;`, `"` or a space. The tab title keeps its spaces as
  no-break spaces.
- The launcher writes the shell's process id, as for Ghostty on Linux. `list_tabs` reports a tab while that
  shell runs, and `close_tab` sends it `SIGHUP`. The server never queries Windows processes.
- No wake line can be typed into the tab, so a session in it relies on hooks.
- A closed tab can stay open and show an exit message, depending on the profile's `closeOnExit` setting.
- `focus: false` has no effect. The tab and its window come to the front.
- The window `agent-tabs` belongs to Windows Terminal, so the Windows server and each distribution's server
  share it.

### Ghostty on macOS

- The server drives Ghostty through AppleScript, which Ghostty 1.3 added. The first call asks you to allow
  the calling app to control Ghostty, in **System Settings > Privacy & Security > Automation**.

### iTerm2

- The server drives iTerm2 through AppleScript, with `/usr/bin/osascript`. It needs no iTerm2 setting;
  the Python API can stay off.
- Setup: the first tab makes macOS ask whether the app that runs the agent, such as your terminal, IDE or
  the Claude desktop app, may control iTerm. Allow it. To change the answer later, use **System Settings >
  Privacy & Security > Automation**. If the permission is denied, `open_tab` returns an error that names
  this setting, and the server skips iTerm2 when it picks a terminal until the server restarts.
- A new tab opens in the current iTerm2 window, or in a new window when none is open, unless
  `terminalWindow` or `tabRouting` picks another window. If iTerm2 isn't
  running, AppleScript starts it.
- Each tab is tracked by its session's `unique ID`. `list_tabs` reads every session's id, and
  `close_tab` closes the session with the recorded id.
- The tab command holds the login shell, the launch script and the launch file, each single-quoted.
  iTerm2 evaluates the command as an interpolated string and then splits it like a shell, so the server
  refuses to open a tab when the launch script or launch file sits in a path that holds `'`, `\` or `$`.
- The tab title and the wake-up line reach AppleScript as `osascript` arguments, never inside the script.
- The server finds iTerm2 at `/Applications/iTerm.app` or `~/Applications/iTerm.app`.

### Rex

Rex is a terminal app with a `rex` command line. The server drives it through that command, on Windows and
from WSL.

- Rex needs its app running. The server passes `--autostart=false`, so it never starts a Rex server that no
  Rex window shows. When Rex isn't running, `open_tab` returns an error that says to start the app.
- The server runs `rex window new <title> --shell none --json -- <command>` and records the pane id
  (`block:<id>`) and its session. `list_tabs` runs `rex block ls`, and `close_tab` runs `rex block close`.
- Rex has sessions. With `"tabRouting": "caller"`, a caller in a tab that this server opened gets the new tab
  in that tab's session. With `"terminalWindow": "dedicated"`, the tab opens in the session named `agent-tabs`,
  which the server creates when it doesn't exist. Otherwise it opens in the session of the Rex pane that the
  caller runs in (`REX_BLOCK`), and when there is none, in the first session that `rex ls` lists.
- The server can type the wake line into a Rex tab, with `rex send` and then `rex send-key enter`.
- `focus: false` passes `--focus=false`.
- With `rexHosts`, `open_tab`, `list_tabs` and `close_tab` also reach tabs on another machine, with `rex -S <label>`. See
  [Remote tabs through Rex](#remote-tabs-through-rex).
- The server finds `rex` on `PATH`. On Windows, it also looks for `rex.com` in
  `%LOCALAPPDATA%\Superlogical\Rex`. On macOS, Linux and WSL, it also looks in `~/.local/bin`,
  `/usr/local/bin` and `/opt/homebrew/bin`.
- In WSL, `rex` is a Windows program. Run `rex skill setup` in WSL, or link `rex` into `~/.local/bin`, so
  the server finds it. The pane starts `wsl.exe -d <distribution> -e /bin/sh agent-launch.wsl …`, which
  runs the agent in the distribution.
- On Windows, the pane runs PowerShell with `agent-launch.ps1`, as in Windows Terminal.

### Ghostty on Linux

- Ghostty on Linux can't open a tab in a running instance from outside
  ([ghostty#12136](https://github.com/ghostty-org/ghostty/issues/12136)). Each agent gets a new Ghostty
  process with one window, started with `--gtk-single-instance=false`.
- The launch script writes its shell's process id to `launch/<id>.pid`. `list_tabs` reports the window
  while that shell runs, and `close_tab` sends the shell `SIGHUP`, which ends the agent and closes the
  window.
- The server finds `ghostty` on `PATH`, then in `/usr/bin`, `/usr/local/bin`, `~/.local/bin` and
  `/snap/bin`.

### Ghostty in WSL

Ghostty in WSL needs OpenGL 4.3, and WSL's default graphics adapter often offers less.

- WSL renders OpenGL through Mesa's D3D12 driver, which uses the first Windows adapter by default. On a
  laptop that is often an integrated GPU. On the test machine, an Intel UHD 630 offered OpenGL 4.1 and
  Ghostty opened no window, and a GTX 1650 offered 4.6 and Ghostty worked.
- When the distribution has an NVIDIA adapter (`/usr/lib/wsl/lib/libnvwgf2umx.so`), the server starts
  Ghostty with `MESA_D3D12_DEFAULT_ADAPTER_NAME=NVIDIA`. A value you already set stays.
- With another vendor's card, set `MESA_D3D12_DEFAULT_ADAPTER_NAME` to part of the adapter's name in the
  environment that starts the server, and in `~/.profile` for a Ghostty you start by hand:
  `export MESA_D3D12_DEFAULT_ADAPTER_NAME=NVIDIA`.
- `agent-tabs setup` prints a note for Ghostty when it finds no NVIDIA adapter and the variable is unset.

### WezTerm

- The server runs `wezterm cli spawn`, which opens a tab in the most recently used WezTerm window and
  prints its pane id. `list_tabs` reads `wezterm cli list`, and `close_tab` runs `wezterm cli kill-pane`.
- Each WezTerm GUI listens on a socket named `gui-sock-<pid>`. The server picks the newest one whose GUI
  still runs and passes its full path in `WEZTERM_UNIX_SOCKET`, because on Windows `wezterm cli` can't
  find the GUI by itself ([wezterm#4456](https://github.com/wezterm/wezterm/issues/4456)). Every call
  uses `--no-auto-start`, so `wezterm cli` never starts a hidden mux server.
- The server records the socket with each pane id, so a restarted GUI doesn't match old pane ids.
- A new pane gets the WezTerm GUI's environment, not the server's, so the launch script and launch file
  paths are arguments of the shell. With fish, this needs fish 3.2 or later. On Windows, the pane runs
  `pwsh` or Windows PowerShell with `agent-launch.ps1`, as in Windows Terminal.
- If no WezTerm GUI runs, the server starts one with `wezterm start` and records the pane id once the new
  GUI's socket answers. If that takes more than 10 seconds, `list_tabs` shows the tab for 60 seconds and
  `close_tab` can't close it.
- The most recent stable WezTerm release is 20240203. The server uses only commands that release has.
- The server finds `wezterm` on `PATH`, then in `%ProgramFiles%\WezTerm` on Windows or
  `/Applications/WezTerm.app` and `~/Applications/WezTerm.app` on macOS, or `/usr/bin`, `/usr/local/bin`,
  `~/.local/bin` and `/home/linuxbrew/.linuxbrew/bin` on Linux.

### kitty

- kitty needs remote control to open tabs. Add these lines to `kitty.conf` and restart kitty:

  | OS | Lines |
  |---|---|
  | Linux | `allow_remote_control socket-only` and `listen_on unix:${XDG_RUNTIME_DIR}/kitty-agent-tabs` |
  | macOS | `allow_remote_control socket-only` and `listen_on unix:${TMPDIR}/kitty-agent-tabs` |

- `socket-only` accepts commands only through that socket, which only your user can reach. kitty adds
  `-<pid>` to the socket name. The server uses `KITTY_LISTEN_ON` if it's set, and otherwise the newest
  `kitty-agent-tabs-*` socket that answers.
- With remote control, the server runs `kitten @ launch --type=tab`, `kitten @ ls` and
  `kitten @ close-window`.
- Without it, each agent gets a new kitty process with one window, tracked like Ghostty on Linux.
  `list-ides` reports the capabilities of the mode a new tab would use.
- The server finds `kitty` on `PATH`, then in `/Applications/kitty.app`, `~/Applications/kitty.app` and
  `~/.local/kitty.app/bin`. It uses the `kitten` next to it.

### tmux

- The server uses your default tmux server. It opens a new window in the session that has a client
  attached and was attached most recently, and makes that window current.
- If no client is attached, or no tmux server runs, the server opens the window in a detached session
  named `agents`, and `open_tab` returns a `note`: run `tmux attach -t agents`.
- `list_tabs` reads `tmux list-windows -a`, and `close_tab` runs `tmux kill-window`. The server records
  the tmux socket and server process id with each window id, so a restarted tmux server doesn't match old
  ids.
- tmux reads `#` in a window name as a format and an argument that ends in `;` as a command separator,
  so the tab title drops both. tmux also expands formats in `-c`, so the server doesn't pass the folder
  there; the launch script changes to it.
- You need tmux 3.0 or later. The server sets the launch paths with `/usr/bin/env` in the window
  command, not with `-e`, which `new-session` gained only in tmux 3.2. The server finds `tmux` on `PATH`, then in
  `/opt/homebrew/bin`, `/usr/local/bin`, `/usr/bin` and `/home/linuxbrew/.linuxbrew/bin`.

### Adding a terminal

Each terminal is a `TerminalDriver` in `claude-plugin/mcp/src/ide_agent_tabs/terminals/`, with
`available`, `open`, `alive` and `close`, `current_capabilities` when what it can do depends on its
setup, `input` when it can type a line into a tab, `unavailable_reason` when it knows why it isn't
available (one sentence that says what is missing and how to get it; the default names the label), and
`notes` for conditions that don't block it (`agent-tabs setup` prints both). Add the driver to the lists that `drivers_for` builds
in `terminals/__init__.py`, and to the platform order there. A driver that can replace another of the same
name on one platform, as the WSL driver replaces the native Windows Terminal driver under WSL, goes in
that platform's list only, because the service uses the first driver with a given name. Shared pieces live in `shell.py` (login shell, env mode and
argv mode commands, path checks, titles) and `processes.py` (environment, detached start, pid
tracking).

### Tested on

- WezTerm: the 20260917 nightly on Windows 11, and the 20260802 nightly in WSL Ubuntu, with and without a
  GUI already running.
- kitty: 0.49.1 in WSL Ubuntu, with and without remote control.
- tmux: 3.6 with bash in WSL Ubuntu, with and without an attached client.
- Ghostty on Linux: 1.3.1 in WSL Ubuntu on the NVIDIA adapter (GTX 1650, OpenGL 4.6): open, list and close.
  On an Intel UHD 630 (OpenGL 4.1) it opens no window. An AMD GPU is untested.
- Ghostty on macOS: untested. Unit tests cover the AppleScript and command generation.
- iTerm2: untested. Unit tests with a stand-in `osascript` cover open, list, close, input, quoting and
  the permission errors.
- Windows Terminal from WSL: open, list and close on Windows 11 with WSL 2 Ubuntu 26.04.
- Rex 0.1.0-preview.25 on Windows 11: from a server on the Windows side and from a server in WSL 2 Ubuntu 26.04, each
  opened a tab, typed the wake line, listed it and closed it. Rex on macOS or Linux is untested.
- Antigravity 1.107 as a Remote-WSL window that the server started from WSL: its endpoint registered in
  about 10 s, and a tab opened and closed. VS Code with Microsoft's Remote-WSL extension and `startIde`
  end to end are untested.
- No driver is tested on a real Mac.

## Development

The server's source is the Python package in `claude-plugin/mcp/src/ide_agent_tabs/`, with its entry
points in `claude-plugin/mcp/launch/`. The plugin runs these files as they are; there is no build step.
The server imports only the standard library and must run on Python 3.9, so avoid newer syntax and
modules such as `match`, `X | Y` outside annotations and `tomllib`. The tests in `mcp/tests/` don't
ship.

You need [uv](https://docs.astral.sh/uv/). It installs the Python versions and the lint tools. From
the repo root:

```sh
uv run --python 3.13 --no-project python -I -S mcp/tests/run.py
uv run --python 3.9 --no-project python -I -S mcp/tests/run.py
uvx ruff@0.16.10 check
uvx ruff@0.16.10 format --check
uv run --frozen pyright
uv run --frozen pyright --pythonplatform Linux
```

`mcp/tests/run.py` runs every `test_*.py` with the standard library's `unittest`, so it also runs on a
bare Python 3.9 without uv. Pass test module names to run only those, and `-v` for one line per test.
`pyproject.toml` holds the ruff and pyright settings, which target Python 3.9.

`node scripts/check.mjs` runs these checks with the rest of the repo's, and is the local gate before you
commit. See [Checks](../README.md#checks).

- `claude-plugin/mcp/src/ide_agent_tabs/catalog.json` is the source of truth for the tool names,
  descriptions and input schemas. Edit it by hand. The server validates arguments against it and
  answers `tools/list` from it.
- `mcp/tests/fixtures/` holds JSON fixtures that the tests compare against. They are frozen data; edit
  them by hand when a behavior changes on purpose.
- The launcher tests run the real launch scripts with `pwsh`, Windows PowerShell and bash when they're
  installed, and skip the rest.
- `mcp/bench/shared_server.py` measures the shared server's start and the headers helper.
  `mcp/bench/bench.py` measures the stdio server's start-up, memory and messaging latency, and CLI timing.
  `mcp/bench/claude_tab_hooks.py` measures the Claude Code tab hooks.
