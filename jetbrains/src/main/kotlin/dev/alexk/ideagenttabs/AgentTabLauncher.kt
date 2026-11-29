package dev.alexk.ideagenttabs

import com.google.gson.JsonArray
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.application.ModalityState
import com.intellij.openapi.application.PathManager
import com.intellij.openapi.fileEditor.FileEditorManager
import com.intellij.openapi.fileEditor.FileEditorManagerKeys
import com.intellij.openapi.progress.ProcessCanceledException
import com.intellij.openapi.project.Project
import com.intellij.openapi.project.ProjectManager
import com.intellij.openapi.util.Disposer
import com.intellij.openapi.util.SystemInfo
import com.intellij.openapi.wm.ToolWindowManager
import com.intellij.terminal.frontend.toolwindow.TerminalToolWindowTab
import com.intellij.terminal.frontend.toolwindow.TerminalToolWindowTabsManager
import com.intellij.util.EnvironmentUtil
import com.intellij.util.concurrency.AppExecutorUtil
import com.intellij.util.concurrency.annotations.RequiresBackgroundThread
import com.intellij.util.concurrency.annotations.RequiresEdt
import java.io.File
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.util.concurrent.TimeUnit

const val PROMPT_ENV = "${PLUGIN_ENV_PREFIX}PROMPT"
const val TAB_ID_ENV = "${PLUGIN_ENV_PREFIX}ID"
const val AGENT_ENV = "${PLUGIN_ENV_PREFIX}AGENT"
const val COMMAND_ENV = "${PLUGIN_ENV_PREFIX}COMMAND"
const val ARGS_ENV = "${PLUGIN_ENV_PREFIX}ARGS"
const val ARG_COUNT_ENV = "${PLUGIN_ENV_PREFIX}ARGC"
const val ARG_ENV_PREFIX = "${PLUGIN_ENV_PREFIX}ARG_"
private const val TERMINAL_TOOL_WINDOW = "Terminal"
const val CHAR_DELAY_MS = 20L
const val ENTER_DELAY_MS = 300L

enum class ShellKind { POWERSHELL, POSIX, FISH }

class Shell(val path: String, val kind: ShellKind, val flags: List<String> = emptyList())

fun shellKind(path: String): ShellKind? = when (File(path).name.lowercase().removeSuffix(".exe")) {
    "pwsh", "powershell" -> ShellKind.POWERSHELL
    "bash", "zsh" -> ShellKind.POSIX
    "fish" -> ShellKind.FISH
    else -> null
}

fun windowsShell(path: String): Shell =
    Shell(findOnPath(path, "pwsh.exe") ?: findOnPath(path, "powershell.exe") ?: "powershell.exe", ShellKind.POWERSHELL)

// The terminal only runs JEDITERM_SOURCE through its bash, zsh, fish and PowerShell integrations, so any
// other login shell falls back to bash. The terminal adds -l (macOS) and -i only to its own default shell,
// never to a given shell command, so they are added here; without -l, macOS skips ~/.zprofile and with it
// the Homebrew PATH.
fun unixShell(loginShell: String?, isMac: Boolean): Shell {
    val flags = if (isMac) listOf("-l", "-i") else listOf("-i")
    val bash = Shell("/bin/bash", ShellKind.POSIX, flags)
    if (loginShell == null) return bash
    return when (val kind = shellKind(loginShell)) {
        null -> bash
        ShellKind.POWERSHELL -> Shell(loginShell, kind)
        else -> Shell(loginShell, kind, flags)
    }
}

object AgentTabLauncher {

    @RequiresBackgroundThread
    fun prepare(agent: AgentLaunch, id: String): ShellLaunch {
        val shell = if (SystemInfo.isWindows) {
            windowsShell(Agents.searchPath)
        } else {
            unixShell(EnvironmentUtil.getValue("SHELL") ?: System.getenv("SHELL"), SystemInfo.isMac)
        }
        val inherited = EnvironmentUtil.getEnvironmentMap()
        return shellLaunch(shell, SCRIPT_DIR, agent, id, homeOverride()?.toString(), inherited)
    }

    @RequiresEdt
    fun open(
        project: Project,
        directory: String,
        profile: AgentProfile,
        agent: AgentLaunch,
        launch: ShellLaunch,
        focus: Boolean,
        id: String,
    ) {
        val manager = TerminalToolWindowTabsManager.getInstance(project)
        val tab = manager.createTabBuilder()
            .workingDirectory(directory)
            .shellCommand(launch.command)
            .envVariables(launch.env)
            .tabName(viaLabel(profile.label, agent.via))
            .requestFocus(false)
            .createTab()

        // TerminalEditorFiles reaches a class of the terminal plugin that a platform update can change, which
        // surfaces as a LinkageError. The file is made while the tab is still in the tool window, so a failure
        // there closes the tab instead of leaving a running agent attached to nothing.
        val file = try {
            TerminalEditorFiles.of(tab)
        } catch (e: Throwable) {
            cleanUp(e) { manager.closeTab(tab) }
            throw e
        }
        // Mirrors the terminal's own MoveTerminalSessionToEditorAction: the tab is detached from the
        // tool window, then reopened as an editor; CLOSING_TO_REOPEN keeps the session alive across the move.
        manager.detachTab(tab)
        file.putUserData(FileEditorManagerKeys.CLOSING_TO_REOPEN, true)
        try {
            FileEditorManager.getInstance(project).openFile(file, focus)
        } catch (e: Throwable) {
            cleanUp(e) { returnToToolWindow(project, manager, tab) }
            throw e
        } finally {
            file.putUserData(FileEditorManagerKeys.CLOSING_TO_REOPEN, null)
        }
        AgentTabRegistry.getInstance().add(AgentTabRegistry.Entry(id, profile.name, project, file, directory, tab))
    }

    // A detached tab is no longer in the tool window, where closeTab looks for it, so it goes back there first.
    private fun returnToToolWindow(project: Project, manager: TerminalToolWindowTabsManager, tab: TerminalToolWindowTab) {
        val contents = ToolWindowManager.getInstance(project).getToolWindow(TERMINAL_TOOL_WINDOW)?.contentManager
        if (contents == null) Disposer.dispose(tab.content) else manager.attachTab(tab, contents)
        manager.closeTab(tab)
    }

    // The failure being handled is the one reported; a failure in the cleanup rides along as suppressed.
    private fun cleanUp(cause: Throwable, cleanup: () -> Unit) {
        try {
            cleanup()
        } catch (e: ProcessCanceledException) {
            throw e
        } catch (e: Throwable) {
            cause.addSuppressed(e)
        }
    }

    @RequiresEdt
    fun close(entry: AgentTabRegistry.Entry) {
        if (!entry.project.isDisposed) FileEditorManager.getInstance(entry.project).closeFile(entry.file)
    }

    // Later, so the request that asked is answered before the frame closes; the platform still asks about
    // unsaved changes or running processes as it does for File | Close Project.
    fun closeProjectLater(project: Project) {
        ApplicationManager.getApplication().invokeLater({
            if (!project.isDisposed) ProjectManager.getInstance().closeAndDispose(project)
        }, ModalityState.nonModal())
    }

    // Codex reads characters that arrive under 8 ms apart as a paste and turns a following Enter into a
    // newline (paste_burst.rs), even 500 ms later on Windows, so the line is typed one character at a time.
    @RequiresEdt
    fun type(entry: AgentTabRegistry.Entry, text: String) {
        val keys = text.codePoints().toArray().map { String(Character.toChars(it)) } + "\r"
        fun press(index: Int) {
            if (AgentTabRegistry.getInstance().find(entry.id) !== entry) return
            entry.tab.view.sendText(keys[index])
            if (index + 1 == keys.size) return
            val delay = if (index + 2 == keys.size) ENTER_DELAY_MS else CHAR_DELAY_MS
            AppExecutorUtil.getAppScheduledExecutorService().schedule({
                ApplicationManager.getApplication().invokeLater { press(index + 1) }
            }, delay, TimeUnit.MILLISECONDS)
        }
        press(0)
    }

    private val SCRIPT_DIR: Path get() = PathManager.getSystemDir().resolve("ide-agent-tabs")
}

// Every shell integration runs JEDITERM_SOURCE as a file when it names one, so the script ships as a
// resource and is copied out. It is rewritten only when it differs, so a shell starting in another tab
// never reads a half-written file.
fun launchScript(kind: ShellKind, dir: Path): Path {
    val name = when (kind) {
        ShellKind.POWERSHELL -> "agent.ps1"
        ShellKind.FISH -> "agent.fish"
        ShellKind.POSIX -> "agent.sh"
    }
    val content = ShellLaunch::class.java.getResourceAsStream("/launch/$name")!!.use { it.readAllBytes() }
    val target = dir.resolve(name)
    if (Files.isRegularFile(target) && Files.readAllBytes(target).contentEquals(content)) return target
    Files.createDirectories(dir)
    val temp = Files.createTempFile(dir, name, ".tmp")
    Files.write(temp, content)
    Files.move(temp, target, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE)
    return target
}

class ShellLaunch(val command: List<String>, val env: Map<String, String>)

fun shellLaunch(
    shell: Shell,
    scriptDir: Path,
    agent: AgentLaunch,
    tabId: String,
    home: String? = null,
    inherited: Map<String, String> = emptyMap(),
): ShellLaunch {
    val script = launchScript(shell.kind, scriptDir)
    return when (shell.kind) {
        ShellKind.POWERSHELL -> powerShellLaunch(shell.path, script, agent, tabId, home, inherited)
        else -> sourcedLaunch(shell, script, agent, tabId, home, inherited)
    }
}

// home is the Agent Tabs folder when the IDE was pointed at another one, so the tab's agent and MCP server use it too.
private fun launchEnv(agent: AgentLaunch, tabId: String, home: String?): MutableMap<String, String> =
    agent.env.toMutableMap().apply {
        this[TAB_ID_ENV] = tabId
        this[AGENT_ENV] = agent.agent
        this[COMMAND_ENV] = agent.command
        if (home != null) this[HOME_ENV] = home
    }

// The terminal starts the shell with the IDE's own environment, and a tab can only add or replace variables. An
// IDE started from an agent tab carries that tab's reserved variables, so those the launch doesn't set are
// emptied; the launch scripts treat an empty one as unset.
private fun MutableMap<String, String>.emptyInheritedReserved(inherited: Map<String, String>): MutableMap<String, String> {
    val own = keys.mapTo(HashSet()) { it.uppercase() }
    for (name in inherited.keys) {
        if (isReservedEnv(name) && !name.equals(HOME_ENV, ignoreCase = true) && name.uppercase() !in own) this[name] = ""
    }
    return this
}

// The terminal appends its own "-NoExit -ExecutionPolicy Bypass -File powershell-integration.ps1" after
// the shell's arguments, so any "-Command" here would swallow them. The shell gets no arguments; the
// integration script runs the JEDITERM_SOURCE file once its setup is done.
fun powerShellLaunch(
    shell: String,
    script: Path,
    agent: AgentLaunch,
    tabId: String,
    home: String? = null,
    inherited: Map<String, String> = emptyMap(),
): ShellLaunch {
    val env = launchEnv(agent, tabId, home)
    if (agent.args.isNotEmpty()) env[ARGS_ENV] = JsonArray().apply { agent.args.forEach(::add) }.toString()
    if (agent.prompt != null) env[PROMPT_ENV] = agent.prompt
    env[STARTUP_ENV] = script.toString()
    return ShellLaunch(listOf(shell), env.emptyInheritedReserved(inherited))
}

// bash, zsh and fish have no JSON parser, so unlike the PowerShell launch each arg travels in its own variable.
fun sourcedLaunch(
    shell: Shell,
    script: Path,
    agent: AgentLaunch,
    tabId: String,
    home: String? = null,
    inherited: Map<String, String> = emptyMap(),
): ShellLaunch {
    val env = launchEnv(agent, tabId, home)
    if (agent.args.isNotEmpty()) {
        env[ARG_COUNT_ENV] = agent.args.size.toString()
        agent.args.forEachIndexed { i, arg -> env["$ARG_ENV_PREFIX$i"] = arg }
    }
    if (agent.prompt != null) env[PROMPT_ENV] = agent.prompt
    env[STARTUP_ENV] = script.toString()
    return ShellLaunch(listOf(shell.path) + shell.flags, env.emptyInheritedReserved(inherited))
}
