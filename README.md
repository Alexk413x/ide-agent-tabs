# Agent Tabs Claude Code plugin

This folder is the Agent Tabs plugin for Claude Code. It lets an agent open, list and close agent
sessions in IDE tabs and terminal tabs, and delegate work to other agent CLIs. It also carries the IDE
extensions and keeps them up to date.

For an overview of the whole project, see the [root README](https://github.com/Alexk413x/ide-agent-tabs#readme).

For additive Copilot CLI setup without starting Claude Code, see [Copilot CLI setup](COPILOT.md).

## Install

Add the marketplace and install the plugin:

```sh
claude plugin marketplace add Alexk413x/marketplace
claude plugin install ide-agent-tabs@alexk413x
```

Then, in a Claude Code session, run `/ide-agent-tabs:setup` to install the IDE extensions.

## Contents

| Path | What it is |
|---|---|
| `.claude-plugin/plugin.json` | The plugin manifest. |
| `mcp/claude.mcp.json` | Named by `mcpServers` in `.claude-plugin/plugin.json`. Registers the `ide-agent-tabs` MCP server as a stdio command, `mcp/launch/agent-bridge --port <server_port>`. Each Claude Code session runs one bridge process (`mcp/launch/bridge.py`, about 21 MB resident), which relays the session to the shared HTTP server `mcp/launch/shared_server.py` on `127.0.0.1` at the `server_port` option (47828 by default). Claude Code starts the command without a shell on Linux and macOS, where `agent-bridge` finds `python3` or `python`, and through `cmd.exe` on Windows, where `agent-bridge.cmd` tries `py -3`, `python` and `python3`. Its tools are `list_agents`, `list_tabs`, `open_tab`, `close_tab`, `closed_sessions`, `resume_tab` and `handoff`, and for messaging between agent sessions, `list_sessions`, `send_message`, `read_messages` and `wait_for_message`. With Jev turned on, it also lists `jev_ask`, `jev_choose`, `jev_check`, `jev_rank` and `jev_route`. `mcp/launch/agent-tabs list-ides` and `agent-tabs jev status` run on the command line, and `mcp/launch/agent-tabs.ps1` is the same command for PowerShell. |
| `skills/new-tab/` | `/ide-agent-tabs:new-tab` opens, lists and closes agent tabs. |
| `skills/delegate/` | `/ide-agent-tabs:delegate` hands a task, review or question to another agent CLI in headless mode. With Jev on and no agent named, it asks `jev_route` which tier takes the task. |
| `skills/setup/` | `/ide-agent-tabs:setup` installs the IDE extensions, picks a default agent and terminal, and can turn on Jev. Only you start it; Claude doesn't run it on its own. `agent-profiles.md` holds the custom profile format. |
| `skills/jev/` | When the `jev_` tools are listed, tells Claude Code when to ask Jev for a pick, a yes or no, or a ranking instead of spending a model turn, and how to write the question. |
| `skills/handoff/` | `/ide-agent-tabs:handoff` hands this session's work to a new agent tab with a written brief, then stops. |
| `skills/message/` | `/ide-agent-tabs:message` splits work with another live agent session, of any CLI, by messaging it, and says how to answer a message. |
| `skills/update/` | `/ide-agent-tabs:update` updates the plugin and the IDE extensions. Only you start it. |
| `evals/` | Trigger and behavior cases for `claude plugin eval`. |
| `.codex-plugin/plugin.json` | The plugin manifest for Codex. |
| `types/index.d.ts` | Type declarations for the Claude Code mod API that `hooks/register.tsx` and `hooks/list.tsx` use. |
| `hooks/hooks.json` | A `SessionStart` hook that runs `mcp/launch/server_hook.py` to start the shared MCP server, and a `SessionEnd` hook that tells the server the session ended. A `SessionStart` hook that runs `agent_tabs.py sync-ides --hook` through `mcp/launch/sync-hook.ps1`. When the bundled IDE versions change, it updates the extension in each editor that has it, and the local JetBrains plugin repository. When the bundled MCP server changes, it refreshes the copy in `~/.ide-agent-tabs/mcp/py/` that other agent CLIs run. The hooks are commands that source `mcp/launch/server-hook.ps1` and `mcp/launch/sync-hook.ps1`. Each file is a script for both sh and PowerShell, so the hooks run in Git Bash, sh, or PowerShell on Windows without Git Bash. Without Python, the sync hook does nothing and exits 0; `/ide-agent-tabs:setup` reports a missing Python. The plugin has no agent hooks: Agent Tabs starts each Claude Code tab with `--settings ~/.ide-agent-tabs/mcp/claude-tab-settings.json`, whose hooks run `mcp/launch/agent_hook.py` from the server copy to keep the tab's messaging state and remind the agent of unread messages. `register.tsx` is the Claude Code mod, and `list.tsx` draws its lists. `codex-hooks.json` holds no hooks, because a Codex tab gets its server and hooks from the options the tab starts with. |
| `mcp/launch/` | Entry points, all for Python 3.9 or later: `agent-tabs` (a POSIX `sh` launcher that picks `py -3`, `python3` or `python`, skipping the Microsoft Store stubs, and runs `agent_tabs.py`), `agent-bridge` and `agent-bridge.cmd` (the launchers that start `bridge.py` for a Claude Code session), `bridge.py` (the stdio bridge), `mcp_server.py` (the stdio server), `shared_server.py`, `headers.py` (the headers helper for a Codex tab's HTTP entry), `server_hook.py`, `agent_hook.py` and the two hook scripts. |
| `mcp/src/ide_agent_tabs/` | The MCP server's Python package. It imports only the standard library. `catalog.json` holds the tool names, descriptions and input schemas. |
| `dist/launch/` | The terminal launch scripts `agent-launch.sh`, `agent-launch.fish`, `agent-launch.ps1` and `agent-launch.wsl`, which start an agent in a terminal tab. |
| `dist/ide/` | The bundled IDE extensions: `ide-agent-tabs.vsix`, `ide-agent-tabs-jetbrains.zip` and `versions.json`. |

## Generated files

Don't edit `dist/ide/` by hand. `scripts/pack-ides.mjs` writes it: it builds the JetBrains plugin and
the VS Code extension from `jetbrains/` and `vscode/`. Commit the result. Everything else in this folder
is source, edited in place.

[docs/design.md](https://github.com/Alexk413x/ide-agent-tabs/blob/main/docs/design.md#distribution-and-updates) describes how the plugin
distributes and updates the IDE extensions.
