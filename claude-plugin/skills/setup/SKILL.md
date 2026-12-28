---
name: setup
description: Set up Agent Tabs on this machine - check Python, report which terminals and IDEs this machine offers, install the IDE extensions that ship with this plugin into JetBrains IDEs, VS Code and editors built on it, pick a default agent and where new tabs open, let other agent CLIs use Agent Tabs, and optionally add OpenAI's Codex plugin and turn on Jev judgments. Use after installing the ide-agent-tabs plugin, or when the user asks to set up, repair or check Agent Tabs.
argument-hint: "[--check]"
disable-model-invocation: true
---

When `CLAUDE_PLUGIN_ROOT` is empty, as it is in Codex, the plugin root is the folder two levels above this `SKILL.md`.

Set up Agent Tabs, one step at a time. With `--check`, only report what's installed and what's
missing; change nothing.

Arguments: `$ARGUMENTS`

Ask before each change. Show the exact command you will run. At the end, give a short table of what's
done, what's skipped, and anything the user must do by hand, such as restarting an IDE.

This plugin carries the IDE extensions in `${CLAUDE_PLUGIN_ROOT}/dist/ide/`. You don't download
anything. `"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" sync-ides` installs them and reports on them. Every step runs
on this machine and needs a local shell, so this skill can't run in claude.ai chat or a cloud session.

Claude Code runs shell commands in Git Bash on Windows, or in PowerShell when Git Bash isn't installed. In
PowerShell, run `& "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs.ps1" <arguments>` wherever this skill shows
`"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" <arguments>`; the arguments are the same.

## 1. Prerequisites

The MCP server, its hooks and the `agent-tabs` command need Python 3.9 or later. Nothing else is required.
On Windows, Git Bash is optional: the plugin runs in PowerShell without it.

1. Check Python:

   - Windows: run `py -3 --version`. If the `py` launcher is missing, list `python3` and `python` (in Git
     Bash `command -v python3 python`, in PowerShell `(Get-Command python3.exe, python.exe -All -ErrorAction
     SilentlyContinue).Source`) and ignore any path under `WindowsApps`: those are Microsoft Store stubs that
     open the Store instead of running Python. Run `--version` on a path that remains.
   - macOS and Linux: run `python3 --version`.

   If no Python 3.9 or later is found, tell the user how to install it, and stop:

   - Windows: the installer from https://www.python.org/downloads/ with the `py` launcher selected, or
     `winget install Python.Python.3.13`.
   - macOS: the installer from https://www.python.org/downloads/, or `brew install python`. The
     `/usr/bin/python3` that the Xcode Command Line Tools install is Python 3.9 and works.
   - Linux: the distribution's `python3` package, such as `sudo apt install python3`.

## 2. Read the setup report

Run the report before you change anything. It is read-only: it reads files and looks up programs on `PATH`,
and it starts no terminal, IDE, server or `wt.exe` process. When Rex is installed, it runs `rex hosts --json` once.

```sh
"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" setup
```

Add `--json` for one JSON object with the same content. Read these parts:

- **Environment**: the platform. In WSL, also the distribution and whether Windows interop is on.
- **Terminals**: every terminal the server can drive, whether it is available, and why not when it isn't.
  A line under a terminal gives what limits it. `named in config.json` marks the terminal that `terminal`
  names, and `platform default here` marks the one the server uses when `config.json` names none.
- **An `open_tab` with no `ide`**: the terminal that a call would use when no running IDE has the project,
  and why. When `config.json` names a terminal that isn't available, this line says the server falls back
  to the platform default.
- **IDEs**: the installed IDEs with their kind, and the running ones.
- **Rex hosts**: the hosts that `rex hosts` lists, each with the `host` value for `open_tab` and whether
  `rexHosts` lists it. Listing a host is the user's choice.
- **Settings**: the current `terminal`, `startIde`, `windowsTerminalProfile`, `tabHost`, `tabRouting`,
  `rexHosts`, `rexInbox` and `terminalWindow`, and any warnings from reading `config.json`.
- **Network**: the network mode. In WSL, run `agent-tabs net wsl status` for the link.

Show the user the terminals that are available and the one a tab would open in. Then follow the section in
step 3 for the platform that the report names. With `--check`, report what steps 2 to 4 find and change
nothing.

## 3. Your environment

Each section lists the terminals and IDEs that the server supports there, what each needs, the
`config.json` key that chooses it, and what doesn't work. Settings go in `~/.ide-agent-tabs/config.json`;
step 9 lists every key.

### Windows

Terminals, in the order the server tries them when `terminal` isn't set:

| `terminal` | Needs | Notes |
|---|---|---|
| `windows-terminal` | `wt.exe` from the Microsoft Store | Tracked tabs; closing is best effort. No wake line can be typed, so an idle agent reads a message on its next turn. |
| `wezterm` | WezTerm | Tabs; the wake line can be typed. |
| `rex` | The Rex app running, and `rex.com` in `%LOCALAPPDATA%\Superlogical\Rex` or on `PATH` | Tabs; the wake line can be typed. |

- IDEs: JetBrains IDEs and VS Code and the editors built on it, such as Cursor, Windsurf, Antigravity,
  Kiro, Positron and Trae. Name one in `startIde` and `open_tab` starts it when no running IDE has the
  project.
- Config keys: `terminal` picks the terminal, `shell` picks the PowerShell that runs the agent,
  `terminalWindow` picks the last window or a window kept for Agent Tabs, and `tabRouting` picks the IDE
  that has the project, the IDE of the caller, or with `fixed` the one terminal or IDE that `tabHost` names.
- Doesn't work: Ghostty, iTerm2, kitty and tmux. The server doesn't drive them on Windows.

### WSL

A server in a WSL 2 distribution drives Windows programs through Windows interop. The report's Environment
section shows whether interop is on. Terminals, in the order the server tries them:

| `terminal` | Needs | Notes |
|---|---|---|
| `windows-terminal` | Windows interop, and `wt.exe` (install Windows Terminal from the Microsoft Store) | Opens a Windows Terminal tab that runs the agent in the distribution. No wake line can be typed, so an idle agent there reads a message on its next turn. `windowsTerminalProfile` names the Windows Terminal profile for these tabs. |
| `tmux` | `tmux` in the distribution | A tab is a tmux window. See the tmux note in step 9. |
| `wezterm` | WezTerm in the distribution | Tabs; the wake line can be typed. |
| `kitty` | kitty in the distribution, with remote control (see Linux) | Tabs. WSLg shows the window. |
| `ghostty` | Ghostty in the distribution, and a dedicated GPU | One window for each agent. See below. |
| `rex` | The Rex app running on Windows, and `rex` found by the server | Tabs; the wake line can be typed. See below. |

- **Windows-side commands.** The network, hub and Tailscale commands (`net discoverable`, `net hub`,
  `net tailscale`) belong on the Windows side, and the distribution needs no network setup. To run one from
  WSL, call the Windows launcher through `powershell.exe`, for example
  `powershell.exe -NoProfile -Command "& '<Windows plugin folder>\mcp\launch\agent-tabs.ps1' net status"`.
  The Windows plugin folder is the plugin's install folder on the Windows side, usually under
  `C:\Users\<you>\.claude\plugins\cache\`. The `network` skill has the steps and the WSL link checks.
- **Windows Terminal.** The tab opens, lists and closes from the Linux side, but nothing can type into it.
  Set `"windowsTerminalProfile"` to a profile name or GUID with no space, `;` or `"`, or leave it unset for
  the default profile.
- **Rex.** Start the Rex app on Windows first: the server never starts Rex, because a tab in a Rex server
  that no window shows is invisible. The server looks for `rex` on `PATH` and in `~/.local/bin`. If the
  report says `rex` isn't found, run `rex skill setup` or link the Windows `rex.com` to `~/.local/bin/rex`.
  Choose it with `"terminal": "rex"`. `"terminalWindow": "dedicated"` uses a Rex session named
  `agent-tabs`.
- **tmux.** A tab opens in a session with an attached client, else in the session `agents`. A tab in a
  session with no attached client is not visible.
- **Ghostty.** Ghostty needs OpenGL 4.3, and WSL's default graphics adapter is often an integrated GPU
  that offers 4.1, so Ghostty opens no window. When the distribution has an NVIDIA adapter, the server
  starts Ghostty with `MESA_D3D12_DEFAULT_ADAPTER_NAME=NVIDIA`. For a Ghostty you start by hand, add
  `export MESA_D3D12_DEFAULT_ADAPTER_NAME=NVIDIA` to `~/.profile`. For another vendor's card, set the
  variable to part of that adapter's name. The report prints a note for Ghostty when it finds no NVIDIA
  adapter and the variable is unset. An AMD GPU is untested.
- **IDEs.** The server finds the VS Code-family editors installed on Windows and the JetBrains IDEs
  installed in the distribution.
  - Antigravity (and other editors that bundle their own remote support) starts as a Remote-WSL window on the
    folder, so its extension runs in the distribution. The report lists such an editor with kind
    `vscode-wsl`.
  - VS Code opens a Remote-WSL window only when Microsoft's Remote-WSL extension is installed. The report
    marks VS Code with this note. This path is untested.
  - `"startIde": "antigravity"` starts that editor when no running IDE has the project, before a terminal
    opens a tab.
- Config keys: `terminal`, `startIde`, `windowsTerminalProfile`, `tabHost`, `tabRouting`, `rexHosts`, `rexInbox` and `terminalWindow`.
- Doesn't work: iTerm2 (macOS only), a distribution with interop off (Windows Terminal and Rex need it), WSL 1,
  and the WSL link with a distribution that has its own network turned on.

### macOS

Terminals, in the order the server tries them:

| `terminal` | Needs | Notes |
|---|---|---|
| `ghostty` | Ghostty 1.3 or later | Tabs. The first tab makes macOS ask whether the app that runs the agent may control Ghostty. Allow it in **System Settings > Privacy & Security > Automation**. |
| `iterm2` | iTerm2 | Tabs. The first tab makes macOS ask whether the app that runs the agent may control iTerm. Allow it. If the user denies it, `open_tab` returns an error that names the setting, and the server skips iTerm2 until it restarts. |
| `kitty` | kitty, with remote control | Tabs with remote control, a new window for each agent without it. Add `allow_remote_control socket-only` and `listen_on unix:${TMPDIR}/kitty-agent-tabs` to `kitty.conf` and restart kitty. |
| `wezterm` | WezTerm | Tabs. |
| `tmux` | tmux 3.0 or later | A tab is a tmux window. See the tmux note in step 9. |
| `rex` | The Rex app running, and `rex` | Untested on macOS. |

- IDEs: JetBrains IDEs, and VS Code and the editors built on it. `startIde` takes any of their names.
- Config keys: `terminal`, `startIde`, `tabHost`, `tabRouting`, `rexHosts`, `rexInbox` and `terminalWindow`.
- Doesn't work: Windows Terminal. The `shell` and `windowsTerminalProfile` keys apply to Windows and WSL
  only.
- Untested: every macOS driver. No terminal is tested on a real Mac.

### Linux

Terminals, in the order the server tries them:

| `terminal` | Needs | Notes |
|---|---|---|
| `ghostty` | Ghostty | One window for each agent, because Ghostty can't open a tab in a running instance. |
| `kitty` | kitty, with remote control | Tabs with remote control, a new window for each agent without it. Add `allow_remote_control socket-only` and `listen_on unix:${XDG_RUNTIME_DIR}/kitty-agent-tabs` to `kitty.conf` and restart kitty. |
| `wezterm` | WezTerm | Tabs. |
| `tmux` | tmux 3.0 or later | A tab is a tmux window. See the tmux note in step 9. |
| `rex` | The Rex app running, and `rex` | Untested on Linux. |

- IDEs: JetBrains IDEs, and VS Code and the editors built on it. `startIde` takes any of their names.
- Config keys: `terminal`, `startIde`, `tabHost`, `tabRouting`, `rexHosts`, `rexInbox` and `terminalWindow`.
- Doesn't work: Windows Terminal and iTerm2.

## 4. Find the IDEs

1. Find VS Code and editors built on it, such as Cursor, Windsurf, VSCodium, Antigravity, Kiro,
   Positron and Trae:

   ```sh
   "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" sync-ides --status
   ```

   The JSON lists each editor's command-line tool (`cli`, `path`) and the extension version installed
   there (`installed`, or `null`). It also shows the bundled versions and the JetBrains repository.
   The script looks for `code`, `code-insiders`, `cursor`, `windsurf`, `codium`, `antigravity-ide`,
   `kiro`, `positron` and `trae` on `PATH` and in the usual install folders. If the user has an editor it misses, ask for the path to
   its command-line tool.

2. Find JetBrains IDEs, including Android Studio. Look for folders that contain `product-info.json`
   (on macOS, `Contents/Resources/product-info.json`):

   - Windows: `C:\Program Files\Android\Android Studio*`, `C:\Program Files\JetBrains\*`,
     `%LOCALAPPDATA%\Programs\*` (Toolbox 2.x installs IDEs here), and
     `%LOCALAPPDATA%\JetBrains\Toolbox\apps\*`.
   - macOS: `/Applications/*.app`, `~/Applications/*.app` (Toolbox 2.x), and
     `~/Library/Application Support/JetBrains/Toolbox/apps/*` (Toolbox 1.x).
   - Linux: `~/.local/share/JetBrains/Toolbox/apps/*`, `/opt/*`, `/usr/share/*`, `/usr/local/*`,
     `/snap/*/current`, and Flatpak apps in `/var/lib/flatpak/app/*/current/active/files` and
     `~/.local/share/flatpak/app/*/current/active/files`.

   Toolbox 1.x nests each IDE in `<ide>/ch-<n>/<build>/` under its `apps` folder, so search the
   Toolbox `apps` folders three levels down. Toolbox 2.1 and later can install to a folder the user
   chose; ask the user for it if a Toolbox IDE is missing.

   Read each IDE's `product-info.json` for its `name` and `buildNumber`. The plugin needs build
   262.10315 or later (2026.2.2). List an older IDE as too old; don't set it up.

3. Show one list of every IDE found, with the installed Agent Tabs version where there is one. Ask
   once which ones to set up. The default is all of them.

Stop here with `--check`.

## 5. VS Code and editors built on it

Install the extension into the editors the user chose. Pass each `cli` name, or the `path` for a tool
that isn't on `PATH`:

```sh
"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" sync-ides --install <cli> [<cli>...]
```

The JSON report lists each editor with `ok`, or an `error`. Tell the user to reload open windows
(**Developer: Reload Window**).

## 6. JetBrains IDEs

1. Create the local plugin repository:

   ```sh
   "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" sync-ides --install --jetbrains
   ```

   The report's `jetbrains.url` is the `file:///` URL of `updatePlugins.xml` in
   `~/.ide-agent-tabs/repository/`.

2. Give the user these one-time steps for each JetBrains IDE they chose:
   1. Open **Settings > Plugins**, click **⚙**, and choose **Manage Plugin Repositories**.
   2. Add the `jetbrains.url` from the report, and click **OK**.
   3. On the **Marketplace** tab, find **Agent Tabs** and click **Install**.
   4. Restart the IDE.

3. Tell the user that later versions arrive as normal JetBrains plugin updates. The IDE offers each one
   at its next update check, or at once from **Settings > Plugins > Installed > Check for Updates**.

## 7. Default agent

1. Call `mcp__plugin_ide-agent-tabs_ide-agent-tabs__list_agents` and show which agent CLIs are installed.
2. Ask which agent the **New Agent Tab** button opens by default. The default is `claude`, or the only
   installed agent. Write it to `~/.ide-agent-tabs/config.json` as `"defaultAgent"`. Keep any other
   keys in that file.
3. To add a custom agent, such as another agent CLI or a CLI set to a specific model, add a profile to
   `~/.ide-agent-tabs/agents.json`. Read `${CLAUDE_SKILL_DIR}/agent-profiles.md` for the format.

## 8. Other agents

Codex, Antigravity CLI, Copilot CLI, Grok Build, Pi, Hermes, OpenCode, Qwen Code and Goose can use
Agent Tabs too. With it, they can list IDEs, open,
list and close agent tabs, and message any other agent session on this machine, including this one.

A Codex agent tab needs no registration: it starts Codex with its own Agent Tabs server and messaging
hooks. It needs Codex 0.158 or later. Register Codex only for Codex sessions outside tabs, and only on
macOS and Linux. On Windows, `--register codex` refuses, because the Codex desktop app reads the same
config and would open a console window each time it starts the server.

1. Run:

   ```sh
   "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" sync-ides --agents
   ```

   The JSON lists each agent with `installed`, `registered`, the server `path` it's registered with,
   `stable`, which is `true` when the agent runs the server copy in `~/.ide-agent-tabs/mcp/py/` with the
   interpreter that `~/.ide-agent-tabs/mcp/python.json` records, and `hooks`, which
   is `true` when the messaging hooks are in place (`null` for Codex, Pi and OpenCode, which get none). Claude Code
   isn't listed, because it gets the server and the hooks from this plugin.

2. Show the installed agents and whether each can already use Agent Tabs. Treat an agent with
   `registered` but not `stable`, or with `hooks: false`, as one that needs registering again. If no
   agent is installed, skip this step.

3. Ask once which agents to register. The default is every installed agent that isn't registered with
   the stable copy, except Codex on Windows. Then run:

   ```sh
   "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" sync-ides --register <agent> [<agent>...]
   ```

   Registering also adds the messaging hooks: as the `ide-agent-tabs` group in
   `~/.gemini/config/hooks.json` for Antigravity CLI, as `~/.copilot/hooks/ide-agent-tabs.json` for
   Copilot CLI, to `$GROK_HOME/hooks/ide-agent-tabs.json` for Grok Build, to `hooks` in `config.yaml` (and the allowlist `shell-hooks-allowlist.json`) under
   `HERMES_HOME` for Hermes, to `~/.qwen/settings.json` for Qwen Code, and as a plugin in
   `~/.agents/plugins/ide-agent-tabs/` for Goose. For Antigravity CLI, it also adds allow rules to
   `permissions.allow` in `~/.gemini/antigravity-cli/settings.json` for the tools that read or message, so
   the agent doesn't ask before each of those calls. `open_tab`, `close_tab`, `close_window`, `handoff` and the `jev_`
   tools still ask. For Codex, it sets `env_vars` and
   `tool_timeout_sec` in the server's table in `~/.codex/config.toml`; it adds no hooks and leaves
   `~/.codex/hooks.json` alone. The script keeps every other entry in the other files, and saves each
   config file it changes as `<name>.agent-tabs.bak` beside it first.

   The JSON report lists each agent with `ok`, or an `error`. For a config file the script can't edit
   safely, such as a JSON file with comments, the error says so; show the user the entry to add by hand
   from the "Other agents" section of the MCP server README.

4. Tell the user to restart open sessions of those agents, so they load the server and the hooks. Tell
   them that Codex sessions get messaging hooks only in Codex agent tabs.

   Tell them also that Grok Build, Pi, Hermes, OpenCode, Qwen Code, Goose, Codex - LM Studio and Codex - Ollama are untested:
   they come from each CLI's documentation. Pi and OpenCode get no hooks, so a session of either reads a
   message only when it calls `read_messages` or `wait_for_message`. Goose runs hooks with `sh -c`, so
   Windows needs Git Bash. Codex - Ollama needs Ollama 0.13.4 or later, Codex - LM Studio needs LM Studio
   running, and neither needs registration.
   Registering Hermes adds an allowlist entry for each of Agent Tabs' own hook commands and nothing else;
   never set `hooks_auto_accept` or `HERMES_ACCEPT_HOOKS`.

## 9. Tab settings and terminal

Settings in `~/.ide-agent-tabs/config.json` decide where a new tab opens when a request names no IDE or
terminal, whether it comes to the front, how an agent starts, and what happens to the old tab after a
handoff. An explicit request always wins: an `open_tab` call that names `ide`, an agent, `via` or
`focus`, or a user who names an IDE, a terminal or a launch, overrides these settings. A missing key means the default.

**IDE tabs**

| Setting | Key | Values | Default |
|---|---|---|---|
| Tab host | `tabHost` | `auto` (not set), or a terminal such as `rex`, `ghostty` or `windows-terminal`, or an IDE name such as `vscode`, `antigravity` or `idea` | `auto` |
| Open new tabs in | `tabRouting` | `project` (IDE that has the project open), `caller` (IDE the request came from), `fixed` (always the tab host) | `project` |
| Rex hosts | `rexHosts` | A list of Rex host labels, such as `["Office Pc"]`, that `open_tab` and `close_tab` may use as `host` to open and close tabs on that machine through Rex. Set in `config.json` only. | none (off) |
| Rex inbox | `rexInbox` | `true` lets a machine that lists this one in its `rexHosts` list sessions, open and close tabs and exchange messages with it through Rex. Opens stay inside `network.memberFolders`. Set in `config.json`. | `false` |
| Start an IDE when none has the project | `startIde` | `auto` (none), or an IDE name such as `vscode`, `antigravity` or `idea` | `auto` |
| Bring new agent tabs to the front | `focusNewTabs` | `auto` (when you asked for the tab), `always`, `never` | `auto` |

- Open new tabs in: Where a new agent tab opens when no IDE or terminal is named.
- Start an IDE when none has the project: With a name, an `open_tab` call that names no IDE starts that IDE
  when no running IDE has the project open, and opens the tab there once the IDE registers. When the IDE
  isn't installed or doesn't start, the tab opens in a terminal, and the server doesn't start the IDE again.
  Offer it when the user wants agent tabs in an IDE but doesn't keep one open.
- Bring new agent tabs to the front: Whether a tab that an agent opens with `open_tab` or `handoff`
  takes focus. With `auto`, it opens behind the current tab unless the agent passes `focus: true`, which
  the skills do when the user asked for the tab. `always` brings it to the front unless the call passes
  `focus: false`. `never` opens it behind unless the call passes `focus: true`. The **New Agent Tab**
  button always brings its tab to the front. Windows Terminal, WezTerm, Ghostty on Linux and kitty
  without remote control always bring a new tab or window to the front.

**Terminal tabs**

| Setting | Key | Values | Default |
|---|---|---|---|
| Preferred terminal | `terminal` | `auto`, or a terminal id such as `windows-terminal`, `wezterm`, `kitty`, `tmux`, `ghostty`, `iterm2` or `rex` | `auto` |
| Shell (Windows) | `shell` | `auto`, or the absolute path to a PowerShell executable | `auto` |
| Terminal window | `terminalWindow` | `last` (use my last window), `dedicated` (a dedicated Agent Tabs window) | `last` |
| Windows Terminal profile (WSL) | `windowsTerminalProfile` | A Windows Terminal profile name or GUID with no space, `;` or `"`. Applies to a server inside WSL only. | not set |

- Preferred terminal: Terminal for agent tabs when no IDE is running or a terminal is asked for.
- Shell (Windows): PowerShell that runs agent tabs in a terminal. `auto` picks the newest PowerShell 7
  of any install (Store, MSI or winget), else Windows PowerShell 5.1.
- Terminal window: Whether terminal tabs join your last window or a window kept for Agent Tabs.
- Windows Terminal profile (WSL): The profile that holds a Windows Terminal tab opened from a server inside
  WSL. Leave it unset to use Windows Terminal's default profile.

**Agents**

| Setting | Key | Values | Default |
|---|---|---|---|
| Show Ori agents | `showOriAgents` | `true`, `false` | `false` |
| Show LM Studio agents | `showLmStudioAgents` | `true`, `false` | `false` |
| Show Ollama agents | `showOllamaAgents` | `true`, `false` | `false` |
| Close the old tab after a handoff | `closeAfterHandoff` | `true`, `false` | `true` |
| Allow resuming closed sessions | `allowResume` | `true`, `false` | `true` |
| Use the Claude Code mod (in-process messaging) | `claudeMod` | `on`, `off` | `on` |
| Shared transport (Claude Code, Codex tabs and Copilot CLI tabs) | `sharedTransport` | `pipe`, `http` | `pipe` |

- Show Ori agents: With `true`, the agent menus and `list_agents` list an entry such as
  **Claude Code - Ori** (`ori:claude`) under each agent Ori can launch, so the user picks per tab.
  Offer it only when `~/.ide-agent-tabs/detected.json` has a non-null `ori`, or `list_agents` shows
  `ori: true` for an agent. Ori launches `claude`, `codex`, `grok`, `hermes`, `opencode`, `pi` and
  `prime-agent`, only those it lists as installed. Tell the user that usage through Ori is billed
  through OpenRouter. It changes only what is listed. A Codex tab doesn't launch through Ori with an
  npm Codex on Windows, and `ori claude` may fail with `401 Missing Authentication header` in Ori
  0.14.3; both are Ori limits.
- Show LM Studio agents, Show Ollama agents: With `true`, the agent menus and `list_agents` list
  **Codex - LM Studio** (`codex-lmstudio`) or **Codex - Ollama** (`codex-ollama`) under Codex, after
  its Ori entry. Each runs Codex with `--oss --local-provider lmstudio` or `ollama`, so a local model
  answers. Offer one when the user runs LM Studio or Ollama. They change only what is listed: `open_tab`
  opens both names either way.
- Close the old tab after a handoff: After a handoff, the new session closes the old tab once both
  sides confirm. `false` leaves the old tab open, marked as handed off.
- Allow resuming closed sessions: With `true`, agents can reopen a Claude Code, Codex or Antigravity CLI
  session that ended in the last 7 days with `resume_tab`. A resume past the prompt cache, or of a large
  session, re-reads the whole history at full input price, so the agent asks the user first. `false`
  refuses every resume. The record of each ended session, in `~/.ide-agent-tabs/history/`, keeps no
  transcript text beyond a 120-character preview of the last answer.
- Use the Claude Code mod (in-process messaging): With `on`, Claude Code sessions message other agents
  with SendMessage and ListAgents, get their messages in-process, and have the `/agent-messages` pane.
  `off` turns the mod off; Claude Code then uses the hooks, wake lines and messaging tools. Claude Code
  sessions that start after the change pick it up. Suggest `off` only when the user reports a problem
  with the mod.

`launchVia` (`direct` or `ori`) is a `config.json` key with no IDE setting. With `ori`, supported agents
start as `ori <agent>` unless the request passes `via`. Set it only when the user asks to start every
agent through Ori, and keep `direct` otherwise.

To change a setting, use the IDE settings or edit `config.json` and keep every other key:

- VS Code and editors built on it: **Settings > Extensions > Agent Tabs**, in the sections **Agent Tabs:
  IDE tabs** and **Agent Tabs: Terminal tabs**. The terminal and shell settings have a **Choose…** link
  that lists the detected options. The agent list, handoff and resume settings are in the **Agent Tabs**
  section.
- JetBrains IDEs: **Settings > Tools > Agent Tabs**, in the groups **IDE tabs** and **Terminal tabs**.
  The Shell row shows on Windows only. The agent list settings sit under **Default agent**, and **Show Ori
  agents** shows only when Ori is detected.

The lists of terminals and PowerShell installs come from `~/.ide-agent-tabs/detected.json`, which the
MCP server writes. `"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" list-ides` prints the same `terminals`, and on
Windows the `shells`.

Ask whether the user wants to change any of them. Write only the keys they change. Ask whether they want agent tabs outside IDEs, in a
terminal app. If not, skip the rest of this step. Otherwise ask which terminal `open_tab` uses when no
IDE fits, and write the choice as `"terminal"`. Without one, the server uses the first installed
terminal in this order:

- Windows: `windows-terminal`, `wezterm`, `rex`.
- macOS: `ghostty`, `iterm2`, `kitty`, `wezterm`, `tmux`, `rex`.
- Linux: `ghostty`, `kitty`, `wezterm`, `tmux`, `rex`.
- WSL: `windows-terminal`, `tmux`, `wezterm`, `kitty`, `ghostty`, `rex`.

Step 3 lists what each terminal needs. When `config.json` names a terminal that isn't available, the server
opens the tab in the first available terminal of this order, and `reason` in the reply says so.

If the user picks `kitty`, tell them to add these two lines to `kitty.conf` (usually
`~/.config/kitty/kitty.conf`) and restart kitty, so it can open tabs. Without them, each agent opens
in a new kitty window that `close_tab` can only close on a best-effort basis.

- Linux: `allow_remote_control socket-only` and `listen_on unix:${XDG_RUNTIME_DIR}/kitty-agent-tabs`
- macOS: `allow_remote_control socket-only` and `listen_on unix:${TMPDIR}/kitty-agent-tabs`

If the user picks `iterm2`, tell them that the first tab makes macOS ask whether the app that runs the
agent may control iTerm. They must allow it. They can change the answer later in **System Settings >
Privacy & Security > Automation**.

If the user picks `tmux`, tell them that tabs open in their most recently attached session, or in a
detached session named `agents` (`agent-tabs` with `"terminalWindow": "dedicated"`) that they open with
`tmux attach -t agents`.

## 10. Codex plugin (optional)

If `codex` is installed, offer OpenAI's Codex plugin for Claude Code. It gives `/codex:review` and
`/codex:rescue`, and the `delegate` skill uses it when present:

```sh
claude plugin marketplace add openai/codex-plugin-cc
claude plugin install codex@openai-codex
```

Then run `/reload-plugins`.

## 11. Jev (optional)

Jev is TypeSafe's "System One" model. With Jev on, the MCP server adds `jev_` tools that let every
agent it serves ask Jev for a pick, a yes or no, or a ranking instead of spending a model turn. Each
request goes to TypeSafe's API and needs a TypeSafe API key. Ask whether the user wants it. If not,
skip this step.

1. Ask before you change `~/.ide-agent-tabs/config.json`. Then set `"jev": {"enabled": true}` in it,
   and keep every other key.
2. Offer to add tiers for `jev_route`, which the `delegate` skill uses to pick an agent. Each key is
   `<profile>` or `<profile>:<model>`, and each value says what that tier is for:

   ```json
   "jev": {
     "enabled": true,
     "tiers": {
       "claude:haiku": "Short lookups, renames and one-file edits",
       "claude:sonnet": "Well-specified implementation and reviews",
       "claude:opus": "Design judgment, changes across many files and long-horizon work",
       "codex": "A second opinion or an independent review"
     }
   }
   ```

   Write only the tiers the user agrees to, for agents that `list_agents` shows as installed. The
   `sonnet` alias resolves to Sonnet 5.5 only on the Anthropic API with Claude Code 2.1.284 or later;
   Bedrock, Google Cloud and Microsoft Foundry resolve it to an older Sonnet.
3. Check that the server finds a key:

   ```sh
   "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" jev status
   ```

   The reply's `key` is `env`, `credential-store` or `missing`. This check sends nothing to TypeSafe.
4. If `key` is `missing`, show the `key_error` text. Never ask the user to paste the key into this
   conversation or into a command. Tell them to do one of these themselves:
   - Set `TYPESAFE_API_KEY` in the environment that agent CLIs start from.
   - Store the key in the operating system's credential store under service `typesafe`, account
     `api_key`. On Windows, that's the generic credential `typesafe` with user name `api_key`. Python's
     `keyring` writes this entry, so a key stored with it works here too.
5. Tell the user to restart open agent sessions, so the server lists the Jev tools.

## 12. Check it works

1. Run `"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" list-ides`. Every IDE with the extension installed and a window
   open appears under `ides`.
2. Offer to open a test tab with `mcp__plugin_ide-agent-tabs_ide-agent-tabs__open_tab` in the current folder, then close it with
   `mcp__plugin_ide-agent-tabs_ide-agent-tabs__close_tab`.

Tell the user that the plugin keeps the IDE extensions up to date. When a Claude Code session starts
after a plugin update, it updates the extension in each editor that has it, puts the new JetBrains
plugin in the local repository, and refreshes the server copy that other agents use.
