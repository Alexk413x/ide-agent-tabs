---
name: new-tab
description: Open a new agent session (Claude Code, Codex, Antigravity CLI, Copilot CLI, Grok Build, Pi, Hermes, OpenCode, Qwen Code, Goose, Codex - LM Studio, Codex - Ollama, or a custom profile) in an IDE editor tab or a terminal tab, optionally in another folder and with a first message. Also lists and closes those tabs, and reopens a closed session. Use when the user asks to open a new tab, session or agent somewhere, to see which agent tabs are open, to close one, or to reopen or resume a session that ended. Not for opening a file or a web page in a tab.
argument-hint: "[agent] [folder] [-- first message]"
allowed-tools: Bash("${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" list-ides)
---

When `CLAUDE_PLUGIN_ROOT` is empty, as it is in Codex, the plugin root is the folder two levels above this `SKILL.md`.

Open, list or close agent tabs through the `ide-agent-tabs` MCP server. The tab can be in any running IDE
(JetBrains IDEs, VS Code and VS Code-based editors) or in a terminal app. The tools are
`mcp__plugin_ide-agent-tabs_ide-agent-tabs__list_agents`,
`mcp__plugin_ide-agent-tabs_ide-agent-tabs__open_tab`, `mcp__plugin_ide-agent-tabs_ide-agent-tabs__list_tabs`,
`mcp__plugin_ide-agent-tabs_ide-agent-tabs__close_tab`, `mcp__plugin_ide-agent-tabs_ide-agent-tabs__close_window`,
`mcp__plugin_ide-agent-tabs_ide-agent-tabs__closed_sessions` and
`mcp__plugin_ide-agent-tabs_ide-agent-tabs__resume_tab`; below they go by their short names.

Arguments: `$ARGUMENTS`

## Parse the arguments

- Everything after a standalone `--` is the first message. It is optional.
- Before `--`: an agent name (a profile such as `claude`, `codex`, `agy`, `copilot`, `grok`, `pi`, `hermes`,
  `opencode`, `qwen`, `goose`, `codex-lmstudio`, `codex-ollama`, or a custom one)
  and a folder. Either can be missing. Call `list_agents` when you need to tell a profile name from a
  folder name.
- No folder means the current working directory. Resolve a relative folder to an absolute path and check
  that it exists. If it doesn't, tell the user and stop.
- No agent means the default agent. Don't pass `agent`.

## Open

Call `open_tab` with `path`, and `agent` and `prompt` when given. Pass `ide` only when the user names an
IDE or terminal. For an IDE, pass the name the user said, such as `Android Studio`, `vscode` or
`pycharm`; the server finds it, starts it when it isn't running, and opens the tab there. For a
terminal, or one of several windows of the same IDE, pass its id. If the IDE is still loading, the result has `pending: true`, and the tab opens there once it loads. Tell the
user, and don't open the tab again. To list the running IDEs and the
terminals with their ids, run:

```sh
"${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs" list-ides
```

In PowerShell, which Claude Code uses on Windows without Git Bash, run `& "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-tabs.ps1" list-ides` instead.

It prints JSON: `ides` (id, product and open projects), `installed`, `terminals` and `shells`. Pass `args` or `env`
only when the user asks for extra agent flags or variables.

Pass `focus: true` when the user asked for the tab, so it comes to the front. Leave `focus` out when you
open a tab on your own, such as for a test, a peer session or delegated work. Without `focus`, the
`focusNewTabs` setting decides, and by default the tab opens behind the current one. Some terminals,
such as Windows Terminal and WezTerm, always bring a new tab to the front.

Pass `model` only when the user names a model. The server passes it with the agent's model flag. An
agent whose `list_agents` entry has `model: false` has no model option, and `open_tab` returns an error
for it instead of ignoring the model.

Pass `via` only when the user asks to launch through Ori (OpenRouter, billed there) or to launch
directly. `list_agents` marks the agents Ori can launch with `ori: true`, and `launchVia` shows the
`config.json` value that applies when you pass no `via`. A result with `via: "ori"` started through Ori.

When the user turned on `showOriAgents`, `list_agents` also lists an entry such as `ori:claude`
(`Claude Code - Ori`, with `via: "ori"` and `base: "claude"`) after each agent Ori can launch. Pass
that name as `agent` when the user picks the Ori entry; it opens the base agent through Ori, in a tab of
its own next to any direct tab. Don't pass `via: "direct"` with an `ori:` name.

`codex-lmstudio` (`Codex - LM Studio`) and `codex-ollama` (`Codex - Ollama`) run Codex with a local
model in LM Studio or Ollama. `list_agents` lists them under Codex only when the user turned on
`showLmStudioAgents` or `showOllamaAgents`, but `open_tab` opens them either way. `codex-local` still
opens `codex-ollama`.

To open a tab on another machine that the user's `rexHosts` lists (a Rex host such as `Office Pc`), pass `host` set
to its lowercase name with dashes, such as `office-pc`, `path` as an absolute folder path on that machine, `agent`
as `claude` or `codex`, and the task as `prompt`. It needs no Agent Tabs network. The tab runs with pinned
permissions and takes no `args` or `env`. When the other machine turned on `rexInbox`, the open goes through its Agent Tabs
inbox (`via` is `rex-link`), its own folder rules apply, and `send_message` reaches the tab. Otherwise `send_message`
doesn't reach it unless both machines share an Agent Tabs hub.

Report the folder, where the tab opened (IDE and project, or terminal), the agent, the model when you
passed one, `via` when it is `ori`, and the tab id.

## When a subagent fits better

When you start a session for your own task, and it would work in the same folder or project as this
session and you only need its result, run a subagent in this session instead. A subagent reports back
directly and ends by itself. Open a tab for another repository, for a session the user will work in, or
for a handoff that needs a fresh session, such as one that loads an updated plugin.

To move this session's own work to a new tab and stop here, use the `handoff` skill instead.

## List and close

- "Which tabs are open": call `list_tabs` and show agent, folder and where each tab is.
- "Close that tab": call `close_tab` with its id.
- "Close that tab on the other machine": call `close_tab` with the tab id that `open_tab` returned and
  `host` set to the peer label. A tab on a Rex host closes by its id alone, and `list_tabs` shows it with
  `remote` set to the host name and `via` set to `rex` or `rex-link`.
- "Close that tab and its window": call `close_tab` with its id and `closeWindow: true`. Tell the user the
  `note` when the window stays open.
- "Close the empty window": call `close_window` with the folder the window has open. It refuses a window
  that still holds agent tabs. Terminal windows close by themselves with their last tab, so it doesn't
  close those.

## Resume a closed session

For "reopen my Codex session from this morning", "resume the Claude tab I closed" and the like:

1. Call `closed_sessions`. It lists the sessions that ended in the last 7 days, newest first, by folder.
2. Pick the record that matches the agent, the folder and the time the user names. If more than one fits,
   show the candidate lines from `listing` with their previews and ask which one. If none fits, say so.
3. Call `resume_tab` with its `id`. Pass `ide`, `model` or `focus` only as for `open_tab`. Never pass
   `confirm` on this first call.
4. A result with `resumed: true` opened the tab. Report where, the size and the age, and the `cost` line
   as given. Don't call a resume free.
5. A result with `needsConfirm: true` opened nothing. Tell the user the size, the age and the reasons
   from `message`: the agent re-reads the whole history at full input price. Offer handoff, a fresh
   session that starts from a short brief, as the cheaper option. Call `resume_tab` again with
   `confirm: true` only after the user says yes to the resume. Never decide that for them.

An error that names handoff means the agent has no resume option, or the `allowResume` setting is off.
Pass it on, and offer the `handoff` skill or a new tab instead.

## Errors

An IDE error from the server ends with the next step. Follow it, and retry at most once. After an
unknown-agent error, show the user the installed agents from `list_agents`.

## Without the MCP server

If the `ide-agent-tabs` tools aren't available, call the IDE's HTTP API directly. Read the newest file in
`~/.ide-agent-tabs/endpoints/`, then `POST` JSON to `<url>/open` with the header
`Authorization: Bearer <token>`. In PowerShell, pass `-UserAgent 'ide-agent-tabs'`, because the IDE
refuses PowerShell's default browser-like User-Agent. Tell the user the MCP server isn't running and
suggest `/ide-agent-tabs:setup`.
