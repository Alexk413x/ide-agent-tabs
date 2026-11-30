# Agent Tabs for VS Code

Agent Tabs opens AI coding-agent sessions, such as Claude Code, Codex, Antigravity CLI, Copilot CLI, Grok Build, Pi, Hermes, OpenCode,
Qwen Code and Goose, in editor tabs. You open a tab with one button. Another agent opens, lists and closes tabs through a local
HTTP API, the same API the JetBrains plugin serves.

The extension runs in VS Code 1.100 or later, and in editors built on it, such as Cursor, Windsurf,
VSCodium, Antigravity, Kiro, Positron and Trae.

## Install

Install the Agent Tabs Claude Code plugin, then run its setup skill. The Claude Code plugin carries this
extension, installs it in the editors you pick, and updates it when the plugin updates:

```sh
claude plugin marketplace add Alexk413x/marketplace
claude plugin install ide-agent-tabs@alexk413x
```

In a Claude Code session, run `/ide-agent-tabs:setup`.

To install by hand instead, use `claude-plugin/dist/ide/ide-agent-tabs.vsix` from the repository, and
install it with your editor's command-line tool:

```sh
<cli> --install-extension ide-agent-tabs-<version>.vsix
```

Common command-line tools:

| Editor | Command |
| --- | --- |
| VS Code | `code` |
| VS Code Insiders | `code-insiders` |
| Cursor | `cursor` |
| Windsurf | `windsurf` |
| VSCodium | `codium` |
| Antigravity | `antigravity-ide` |
| Kiro | `kiro` |
| Positron | `positron` |
| Trae | `trae` |

Without the Claude Code plugin, an extension installed by hand doesn't update by itself.

To build the `.vsix` yourself, you need Node.js 20 or later:

```sh
npm ci
npm test
npm run package
```

## Open a tab

- When a window opens a project with a `.claude` folder, the default agent opens in an editor tab.
- Click **New Agent Tab** in the editor title bar or the agent name at the right of the status bar, or press
  **Ctrl+Alt+A** (**⌘⌥A** on macOS). The default agent
  opens in a terminal tab in the editor area. The tab starts in the folder of the active editor, or in the
  first workspace folder.
- To open a different agent, click the arrow next to **New Agent Tab** and pick one from the menu. The
  menu lists each agent whose command is on your `PATH`. Custom agents from `agents.json` are under
  **New Agent Tab With…**, which the Command Palette also has.
- Hover over the status bar item to see a link, with its logo, for each installed agent. Click one to open it. The
  tooltip also names supported agents that aren't installed.
- The arrow menu and the status bar tooltip both have a **Settings** link to this extension's settings.

Opening an agent from a menu or a link doesn't change the default agent. To change it, use the
`ideAgentTabs.defaultAgent` setting.

## Settings

| Setting | Values | Default |
| --- | --- | --- |
| `ideAgentTabs.defaultAgent` | `claude`, `codex`, `agy`, `copilot`, `grok`, `pi`, `hermes`, `opencode`, `qwen`, `goose`, `codex-lmstudio`, `codex-ollama` | `claude` |
| `ideAgentTabs.openOnStartup` | `claudeFolder` (the project has a `.claude` folder), `always`, `never` | `claudeFolder` |
| `ideAgentTabs.showOriAgents` | `true` (list an **&lt;agent&gt; - Ori** entry under each agent that Ori can launch, in the agent menus and in `list_agents`; it opens the agent with `ori <agent>` in its own tab), `false`. Needs Ori (`ori`) installed. | `false` |
| `ideAgentTabs.showLmStudioAgents` | `true` (list **Codex - LM Studio** under Codex, in the agent menus and in `list_agents`; it opens Codex with `--oss --local-provider lmstudio`), `false`. Needs LM Studio running. | `false` |
| `ideAgentTabs.showOllamaAgents` | `true` (list **Codex - Ollama** under Codex, in the agent menus and in `list_agents`; it opens Codex with `--oss --local-provider ollama`), `false`. Needs Ollama 0.13.4 or later. | `false` |
| `ideAgentTabs.closeAfterHandoff` | `true` (the new session closes the old tab once both sides confirm a handoff), `false` (leave the old tab open, marked as handed off) | `true` |
| `ideAgentTabs.allowResume` | `true` (agents can reopen a session that ended in the last 7 days with `resume_tab`, and ask you first when the resume re-reads its history at full price), `false` (refuse every resume) | `true` |
| `ideAgentTabs.claudeMod` | `on` (Claude Code sessions message other agents through SendMessage and ListAgents and get their messages in-process), `off` (the Agent Tabs hooks, wake lines and messaging tools, as in 0.6.0). Claude Code sessions that start after the change pick it up. | `on` |

Two more sections hold the settings that the MCP server and JetBrains IDEs share. They stay in sync with
`~/.ide-agent-tabs/config.json`. A tab request that names an IDE, a terminal or an agent overrides them.
The settings in these two sections are user-level only: a workspace's `.vscode/settings.json` can't set them.
`ideAgentTabs.defaultAgent` and `ideAgentTabs.openOnStartup` can be set per workspace. In an untrusted workspace
VS Code ignores their workspace values, and the extension never opens an agent on startup, even when the folder
has a `.claude` folder. It opens the default agent once you trust the workspace, if the settings say to. A
workspace's default agent is never written to `~/.ide-agent-tabs/config.json`; only the user-level value is.

**Agent Tabs: IDE tabs**

| Setting | Key | Values | Default |
| --- | --- | --- | --- |
| `ideAgentTabs.tabHost` | `tabHost` | `auto` (not set), a terminal (`windows-terminal`, `ghostty`, `iterm2`, `kitty`, `wezterm`, `tmux`, `rex`) or an IDE (`vscode`, `cursor`, `windsurf`, `antigravity`, `idea`, `pycharm`, `android-studio`). Used when `openNewTabsIn` is `fixed`. | `auto` |
| `ideAgentTabs.openNewTabsIn` | `tabRouting` | `project` (IDE that has the project open), `caller` (IDE the request came from), `fixed` (always the tab host) | `project` |
| `ideAgentTabs.focusNewTabs` | `focusNewTabs` | `auto` (bring an agent's tab to the front only when the agent says you asked for it), `always`, `never`. A request's `focus` field wins. The New Agent Tab button always brings its tab to the front. | `auto` |

**Agent Tabs: Terminal tabs**

| Setting | Key | Values | Default |
| --- | --- | --- | --- |
| `ideAgentTabs.preferredTerminal` | `terminal` | `auto` or a terminal id, such as `windows-terminal` or `wezterm` | `auto` |
| `ideAgentTabs.windowsShell` | `shell` | `auto` or the path to a PowerShell executable. Windows only. | `auto` |
| `ideAgentTabs.terminalWindow` | `terminalWindow` | `last` (use my last window), `dedicated` (a dedicated Agent Tabs window) | `last` |
| `ideAgentTabs.rexHosts` | `rexHosts` | A list of Rex host labels, as `rex hosts` lists them, that Agent Tabs may use to open, list and close agent tabs on another machine through Rex. Pass the lowercase label with dashes as host, such as `office-pc` for `Office Pc`. An empty list turns this off. | `[]` |

The terminal and shell settings are text settings, because VS Code fixes a dropdown's choices in
`package.json`. Each has a **Choose…** link, and a command (**Agent Tabs: Choose Preferred Terminal…**,
**Agent Tabs: Choose Windows Shell…**) that lists the options in `~/.ide-agent-tabs/detected.json`, plus
**Automatic** and, for the shell, **Custom path…**. The Rex hosts setting is a list. Its **Choose…** link and
the command **Agent Tabs: Choose Rex Hosts…** show the hosts Rex reports in `detected.json` as a multi-select
list. When Rex reports no other hosts, type the labels into the setting.

The extension has no setting for `launchVia`. It stays a key in `~/.ide-agent-tabs/config.json`, and the
extension reads an existing value and never writes it. When it is `ori`, the status bar tooltip and the
**New Agent Tab With…** menu tag the agents that start through Ori with "via OpenRouter", and the tab name
carries the same tag. An agent that Ori can't launch starts directly. A request's `via` field overrides
the key for one tab. To pick Ori per tab, turn on `ideAgentTabs.showOriAgents`.

The editor title button, the status bar item and startup all use `ideAgentTabs.defaultAgent`. The
setting stays in sync with `defaultAgent` in `~/.ide-agent-tabs/config.json`, so a change in the JetBrains
plugin or any other window shows up here too, and the MCP server uses the same default.

## Agent profiles

The built-in profiles are `claude`, `codex`, `agy`, `copilot`, `grok`, `pi`, `hermes`, `opencode`,
`qwen`, `goose`, `codex-lmstudio` and `codex-ollama` (Codex with a local model in LM Studio or Ollama;
`codex-local` still opens `codex-ollama`). The Grok Build, Pi, Hermes, OpenCode, Qwen Code, Goose and local
Codex profiles come from each CLI's documentation and haven't had a live test. The menus list the local Codex
profiles under Codex only when their **Show** setting is on. The menus
list only agents whose command is on `PATH`. To add a profile or change a built-in one, edit
`~/.ide-agent-tabs/agents.json`:

```json
{
  "opencode-local": {
    "label": "OpenCode (local model)",
    "command": "opencode",
    "args": ["--model", "<provider>/<model>"],
    "promptFlag": "--prompt",
    "icon": "icons/opencode.svg"
  }
}
```

Set `modelFlag` to the option that picks a model, such as `"--model"`, to let a request's `model` field
reach the agent. The built-in profiles set it. A request with `model` for a profile without `modelFlag`
fails, unless the tab starts through Ori.

A relative `icon` path starts from `~/.ide-agent-tabs`. The extension reads both files again when they
change.

## API for agents

Each VS Code window runs its own server on `127.0.0.1` and writes a registry file to
`~/.ide-agent-tabs/endpoints/vscode-<pid>-<window>.json`. The file holds the server URL and a token. The
window deletes its file when it closes.

The routes are `info`, `agents`, `open`, `close`, `close-window`, `list`, `input` and `reveal`. The
[design document](https://github.com/Alexk413x/ide-agent-tabs/blob/main/docs/design.md) describes the
registry, each route, the status codes and the security rules.

- `open` opens the tab in the window that serves the request. The caller picks the window from the
  registry, for example by the folders that `info` lists.
- A tab opened through the API takes focus only when the request sets `"focus": true`. Otherwise
  keyboard focus stays in the current editor, though the new tab still shows in the active editor
  group. A tab opened from the button takes focus.
- `info` reports every workspace folder in the window. Each folder's `focused` value is `true` when the
  window has focus. `focusedAt` is the time in epoch milliseconds when the window last gained focus, or `0`
  when it never had focus. The server uses it to tell which window the user used last while another
  application has focus.
- `close` with `"closeWindow": true` also closes the window once no agent tab is left in it, and
  `close-window` closes the window whose folder is `path` only when it holds no agent tab (409
  otherwise). Both count agent tabs only, and VS Code may still ask to save changed files.

Set the `IDE_AGENT_TABS_HOME` environment variable before you start the editor to use a folder other than
`~/.ide-agent-tabs`.

## How a tab starts the agent

The extension never builds a shell command from caller text. It passes the command, arguments and prompt
in environment variables, and a fixed launch script in the extension reads them:

- Windows: PowerShell 7 (`pwsh`) runs `resources/launch/agent.ps1`, or Windows PowerShell 5.1 when
  `pwsh` isn't on `PATH`.
- macOS and Linux: your login shell from `$SHELL`. bash and zsh source `agent.sh`, then start a new
  interactive shell. fish sources `agent.fish`. Any other shell falls back to bash.

When the agent exits, the tab stays open at a shell prompt. `IDE_AGENT_TABS_ID` stays set, so the session
can close its own tab.

## Limits

- A prompt holds up to 30,000 characters. `args` and `env` hold up to 64 entries each.
- On Windows, a single environment variable holds up to 32,767 characters, so very long `args` lists can
  fail to start.
- Agent tabs don't survive a window reload. The tab closes, and its id stops working. An extension host
  restart, as after an extension update, keeps the tabs: the extension finds them again by their
  `IDE_AGENT_TABS_ID` and lists, closes and types into them under its new endpoint id.
- Windows PowerShell 5.1 drops empty arguments and can split arguments that contain double quotes.
  Install PowerShell 7 to avoid this.
- Tested on Windows. The bash launcher is tested through WSL. zsh, fish, macOS and remote workspaces
  are untested.

## License

Free to use, including at work, and free to fork and share. You may not sell it, a fork
of it, or paid setup or hosting of it, and you may not use it for fraud or scams. See
the LICENSE file that ships with this extension for the full terms.
