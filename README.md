# Agent Tabs

Agent Tabs opens AI coding-agent sessions, such as Claude Code, Codex, Antigravity CLI, Copilot CLI,
Grok Build, Pi, Hermes, OpenCode, Qwen Code and Goose, in IDE editor tabs. You open a tab with one button. An agent opens, lists and closes tabs in any IDE
that runs on the same computer.

## Install

Agent Tabs installs from the `alexk413x` plugin marketplace. Add it and install the plugin:

```sh
claude plugin marketplace add Alexk413x/marketplace
claude plugin install ide-agent-tabs@alexk413x
```

Then, in a Claude Code session, run `/ide-agent-tabs:setup`. The setup skill finds your IDEs, installs
the extension in VS Code and editors built on it, and gives you two one-time steps for each JetBrains
IDE. It also reports which agent CLIs it finds.

The plugin carries the IDE extensions and keeps them up to date. When you update the plugin, the next
Claude Code session updates the extension in each editor that has it. Each JetBrains IDE then offers
the new plugin as a normal plugin update.

## Requirements

- Windows, macOS or Linux. Windows is tested, Linux is tested in WSL, and macOS is tested with tmux
  only.
- Claude Code, at a version that speaks MCP 2026-07-28 over HTTP. Tested with 2.1.293.
- Python 3.9 or later. The MCP server, its hooks and the `agent-tabs` command run on it and import only
  the standard library. On macOS, the `/usr/bin/python3` from the Xcode Command Line Tools works.
- On Windows, Git Bash is optional. Claude Code runs the plugin's hooks and commands in PowerShell when Git Bash
  isn't installed, and the plugin works in both. Only a Goose hook needs it (`sh -c`); install
  [Git for Windows](https://git-scm.com/download/win) for that.
- An IDE: IntelliJ IDEA, Android Studio or another JetBrains IDE at build 262.10315 or later (2026.2.2),
  or VS Code 1.100 or later and editors built on it, such as Cursor, Windsurf, VSCodium, Antigravity, Kiro,
  Positron and Trae.
- Or, without an IDE, a terminal: Windows Terminal, WezTerm or Rex on Windows; Ghostty, iTerm2, kitty,
  WezTerm, tmux or Rex on macOS; Ghostty, kitty, WezTerm, tmux or Rex on Linux; Windows Terminal, tmux,
  WezTerm, kitty, Ghostty or Rex in WSL. iTerm2 and Ghostty on macOS need the Automation permission that
  macOS asks for on the first tab. To see which terminals and IDEs this machine offers, and which one
  `open_tab` would use, run `agent-tabs setup`. The `setup` skill runs it first and then guides you through
  your environment.
- At least one agent CLI, such as Claude Code, Codex, Antigravity CLI, Copilot CLI, Grok Build, Pi,
  Hermes, OpenCode, Qwen Code or Goose. Codex - LM Studio and Codex - Ollama run Codex with a local model
  and need LM Studio, or Ollama 0.13.4 or later.

## Where it works

The plugin needs a computer with IDEs or a terminal, and agent CLIs, that it can reach.

| Surface | What works |
|---|---|
| Claude Code: terminal, IDE extensions, desktop app | Everything. |
| Cowork, local session in the desktop app | The MCP server runs on your computer, so opening, listing and closing tabs, messaging and the Jev tools reach your IDEs and terminals. `delegate`, `setup` and `update` run their shell steps in Cowork's Linux VM, which has no IDE and may lack the agent CLIs. |
| claude.ai chat, cloud Cowork | Nothing. These surfaces don't run the local MCP server or the hooks, and have no local shell. |

Claude Code sessions share one local MCP server, at `127.0.0.1:47828` by default. If another program
uses that port, set the plugin's `server_port` option to a free port and restart Claude Code.

Each Claude Code session runs one stdio bridge process, about 21 MB resident, that relays the session to
the shared server. Unless `"sharedTransport"` in `config.json` is `"http"`, the shared server also listens
on a Unix socket (Linux, macOS) or a named pipe (Windows), and Claude Code sessions, Codex tabs and
Copilot CLI tabs reach the server through the bridge over that endpoint. The server reads the setting when
it starts. With `"http"`, the server opens no endpoint, and the bridge relays over loopback. On Linux and
macOS the server reads the calling process from the kernel and drops a request from a process that has exited.
On Windows the pipe reports the calling process, which the server treats as a strong hint, not proof. See
[Local endpoint and stdio bridge](docs/design.md#local-endpoint-and-stdio-bridge).

Where local Cowork runs a plugin hook is not documented. The `SessionStart` sync always exits 0, and
the messaging hooks do nothing outside an agent tab, so a hook that runs in the VM changes nothing.

## Parts

| Part | Folder | What it does |
|---|---|---|
| JetBrains plugin | [`jetbrains/`](jetbrains/) | Adds the **New Agent Tab** button and a local HTTP API to IntelliJ IDEA, Android Studio and other JetBrains IDEs. |
| VS Code extension | [`vscode/`](vscode/) | Adds the same button and API to VS Code and editors built on it. |
| MCP server | [`claude-plugin/mcp/`](claude-plugin/mcp/); docs, tests and benchmarks in [`mcp/`](mcp/) | Gives an agent tools to open, list and close tabs, to message other sessions, and to hand its work to a new tab. One shared server serves every Claude Code session, and Codex and Copilot CLI tabs while it runs; other agent CLIs run it over stdio. |
| Claude Code plugin | [`claude-plugin/`](claude-plugin/) | Bundles the MCP server, the skills and the IDE extensions. |

## Models, Ori and handoff

- **Model.** `open_tab` takes a `model` and passes it with the agent's model flag: `--model` for Claude
  Code, Antigravity CLI, Copilot CLI, Pi and Goose, and `-m` for Codex, Grok Build, Hermes,
  OpenCode, Qwen Code, Codex - LM Studio and Codex - Ollama. A custom profile sets `modelFlag` in
  `~/.ide-agent-tabs/agents.json`. A model for a profile without one is an error.
- **Ori.** With Ori installed, `open_tab` takes `via: "ori"` to start a supported agent with
  `ori <agent>`. Ori bills model usage through OpenRouter. The `launchVia` key in `config.json` makes it
  the default for every tab that passes no `via`. It is `direct` by default, and no IDE setting
  shows it. To pick per tab, turn on **Show Ori agents** (`showOriAgents`), which shows only when Ori is
  detected: the agent menus and
  `list_agents` then show an entry such as **Claude Code - Ori** under each agent Ori can launch, and
  `open_tab` takes `agent: "ori:claude"`. See [Model and Ori](mcp/README.md#model-and-ori).
- **Local models.** **Show LM Studio agents** (`showLmStudioAgents`) and **Show Ollama agents**
  (`showOllamaAgents`), both off by default, list **Codex - LM Studio** and **Codex - Ollama** under
  Codex. `open_tab` takes `codex-lmstudio` and `codex-ollama` either way, and `codex-local` still opens
  `codex-ollama`. See [Local Codex entries](mcp/README.md#local-codex-entries).
- **Handoff.** The `handoff` tool and skill move a session's work to a new tab with a written brief, then
  close the old tab once both sessions confirm. The `closeAfterHandoff` setting, on by default, controls
  the close. See [Handoff](mcp/README.md#handoff).
- **Resume.** `closed_sessions` lists the sessions that ended in the last 7 days, and `resume_tab`
  reopens a Claude Code, Codex or Antigravity CLI session with the agent's resume option. A resume past
  the prompt cache re-reads the whole history at full price, so it needs the user's confirmation. The
  **Allow resuming closed sessions** setting (`allowResume`), on by default, turns it off. See
  [Resume](mcp/README.md#resume).

## Agents

The built-in agents are Claude Code, Codex, Antigravity CLI, Copilot CLI, Grok Build, Pi,
Hermes, and the agents built for local models: OpenCode, Qwen Code, Goose, Codex - LM Studio and Codex -
Ollama. Grok Build, Pi, Hermes, OpenCode, Qwen Code, Goose and the two local Codex profiles come from each
CLI's documentation and haven't had a live test. Crush and Prime Agent aren't included. See [Agent support](mcp/README.md#agent-support) for
what each agent gets and why.

## Your other machines

LAN mode, off by default, lets an agent open Claude Code and Codex tabs on your other machines on the
same local network, and message the sessions there. Tell an agent which two machines to connect: it runs
`agent-tabs net discoverable on` on one and `agent-tabs net hub join <device id>` on the other, through
Remote Control. You type nothing; on Windows you approve one firewall
prompt per machine, the first time. The machines then connect over mutual TLS pinned to each other's
certificates, and the listener starts at each login. A hub member has no per-peer grants: on each machine,
you choose the folders a member may open tabs in. LAN mode works on Private networks only. Tailscale mode
(`agent-tabs net tailscale on`, back with `net lan on --bind <address>`) runs the same hub over your own Tailscale
devices, on any network. Two Windows machines on Tailscale 1.104.7 are the only tested setup, and the reviewers
haven't reviewed it. WSL needs no setup of its own: once the Windows side is in a hub, the sessions in a WSL
distribution on that machine use it through the WSL link, and the other machines list them as that machine's
sessions. See the `network` skill or [Network](docs/design.md#network). Version 1 needs Python with TLS 1.3 and
`openssl`, and has been tested on Windows only.

## Design

[docs/design.md](docs/design.md) describes the registry, the HTTP API, agent profiles, distribution
and possible future work. Change the design before you change the protocol.

## Checks

Before you commit, run `node scripts/check.mjs` from the repo root. Node.js is a development tool here:
the checks, the IDE packaging and the VS Code build use it, and users of the plugin don't need it. The
script runs ruff and pyright on the Python MCP server, its tests on Python 3.13 and 3.9 (see
[Development](mcp/README.md#development)), checks the plugin version, confirms the bundled IDE
packages match their sources (see below), runs `claude plugin validate --strict`, the mod tests and the
script tests, then the JetBrains and VS Code tests. Gradle runs
without its build cache, so a stale cache entry can't fail or skip a test. The JetBrains tests need JDK 25
or later, found the way `scripts/pack-ides.mjs` finds it. Pass `--skip-ide` to skip the IDE tests, or
`--skip-tests` to skip every test.

The step "ide packages current" compares a sha256 of the sources that go into each IDE package
(`vscode/src`, `package.json` and `resources`; `shared`; `jetbrains/src/main`, `build.gradle.kts`,
`gradle.properties` and `settings.gradle.kts`) with the hashes that `node scripts/pack-ides.mjs` records
in `claude-plugin/dist/ide/versions.json`. It needs no build. When a source changed, it fails with
"vscode/ changed since the last repack; run node scripts/pack-ides.mjs".

To release, run `node scripts/bump.mjs <version>`. It sets the version in
`claude-plugin/.claude-plugin/plugin.json`, which the MCP server reads its version from, adds a
`## <version>` stub to `CHANGELOG.md` if none exists, and prints the next steps: build the IDE packages
when you bumped one, check, commit and tag `ide-agent-tabs--v<version>`. Add `--vscode <version>` or `--jetbrains <version>` to bump the
extension (`package.json` and its lock) or the plugin (`pluginVersion` in `gradle.properties`). The script
never commits or tags.

## Shared icons and launch scripts

`shared/icons` and `shared/launch` hold the agent icons and the terminal launch scripts (`agent.sh`,
`agent.ps1`, `agent.fish`) that both IDE packages use. Edit them there, then run
`node scripts/sync-shared.mjs` to copy them into `vscode/resources` and `jetbrains/src/main/resources`.
Commit the copies: the `vsce` and Gradle builds read only their own folder and don't run Node.
`node scripts/sync-shared.mjs --check` lists copies that differ from `shared/` without writing, and
`node scripts/check.mjs` and CI run it. `node scripts/pack-ides.mjs` syncs before it builds. Icons used by
one IDE only, such as `newBadge*.svg` (JetBrains) and `openrouter*.svg` (VS Code), stay in that IDE's
folder.

## Privacy

Agent Tabs sends nothing to its author and has no telemetry or analytics. The code in the MCP server,
the VS Code extension and the JetBrains plugin makes these network requests, and no others:

- **Jev.** Only with `"jev": {"enabled": true}` in `config.json`, and only when a `jev_` tool runs, the
  server sends that call's `state` and questions, with your TypeSafe API key, to TypeSafe's API
  (`https://api.typesafe.ai`, or the address in `TYPESAFE_BASE_URL`, which must be `https://` unless it is
  `localhost`, `127.0.0.0/8` or `::1`). With Jev off it makes no network call.
  Don't put secrets in a Jev request.
- **Ori.** Only when you launch a tab with `via: "ori"` (or `launchVia` in `config.json`), the agent runs
  through the Ori CLI, which uses OpenRouter. Agent Tabs itself sends nothing there. A tab started
  directly runs the agent CLI as you would, and that CLI talks to its own provider.
- **Update.** The `update` skill reads `plugin.json` from `raw.githubusercontent.com` on this repository's
  `release` branch when you run it.
- **LAN mode.** Only after you run `agent-tabs net lan setup` and `net lan on`, a listener on the
  private address you give accepts mutual TLS connections from the machines you paired, and the server
  connects to those machines' listeners. Nothing announces or searches for machines, and nothing leaves
  your local network. After `agent-tabs net tailscale on` the listener binds the machine's Tailscale address
  instead, and the server connects to your own Tailscale devices only. Nothing announces in that mode, and the
  agent-tabs code runs `tailscale` (by its installed path) to read the addresses and owners of your devices.
- **WSL link.** Only while the network is on on the Windows side, the server in a WSL distribution starts one
  Windows process and exchanges messages with the Windows server through that process's standard input and
  output. Nothing leaves the machine on this path, and it opens no port.

Everything else stays on your machine. The MCP server and the IDE endpoints listen on `127.0.0.1`
only, and the message store, handoff briefs, Jev ledger and settings are files under `~/.ide-agent-tabs`.

## License

Free to use, including at work, and free to fork and share. You may not sell it, a fork
of it, or paid setup or hosting of it, and you may not use it for fraud or scams. See
[LICENSE](LICENSE) for the full terms.
