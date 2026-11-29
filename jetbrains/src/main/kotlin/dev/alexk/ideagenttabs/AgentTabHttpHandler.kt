package dev.alexk.ideagenttabs

import com.google.gson.JsonArray
import com.google.gson.JsonObject
import com.intellij.openapi.application.ApplicationInfo
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.application.ApplicationNamesInfo
import com.intellij.openapi.components.service
import com.intellij.openapi.diagnostic.logger
import com.intellij.openapi.progress.ProcessCanceledException
import com.intellij.openapi.project.Project
import com.intellij.openapi.project.ProjectManager
import com.intellij.openapi.wm.IdeFocusManager
import com.intellij.ide.actions.RevealFileAction
import com.intellij.util.concurrency.AppExecutorUtil
import io.netty.buffer.Unpooled
import io.netty.channel.ChannelFutureListener
import io.netty.channel.ChannelHandlerContext
import io.netty.handler.codec.http.DefaultFullHttpResponse
import io.netty.handler.codec.http.FullHttpRequest
import io.netty.handler.codec.http.HttpHeaderNames
import io.netty.handler.codec.http.HttpResponseStatus
import io.netty.handler.codec.http.HttpVersion
import io.netty.handler.codec.http.QueryStringDecoder
import org.jetbrains.ide.HttpRequestHandler
import java.net.InetSocketAddress
import java.nio.file.Path
import java.util.UUID
import kotlin.coroutines.cancellation.CancellationException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

const val ENDPOINT_BASE = "/ide-agent-tabs"
const val START_TIMEOUT_SECONDS = 10L

private val ROUTES = setOf("info", "agents", "open", "close", "close-window", "list", "input", "reveal")

private class Reply(val status: Int, val body: JsonObject)

class AgentTabHttpHandler : HttpRequestHandler() {

    override fun isSupported(request: FullHttpRequest): Boolean = route(QueryStringDecoder(request.uri()).path()) != null

    private fun route(path: String): String? = path.removePrefix("$ENDPOINT_BASE/").takeIf { it != path && it in ROUTES }

    override fun process(urlDecoder: QueryStringDecoder, request: FullHttpRequest, context: ChannelHandlerContext): Boolean {
        val remote = (context.channel().remoteAddress() as? InetSocketAddress)?.address
        Admission.check(remote, request.method().name(), service<EndpointFile>().token) { request.headers().get(it) }?.let {
            respond(context, Reply(it.status, error(it.message)))
            return true
        }
        val body = request.content().toString(Charsets.UTF_8)
        try {
            when (route(urlDecoder.path())) {
                "open" -> background(context) {
                    val id = UUID.randomUUID().toString()
                    val (open, profile, launch) = try {
                        val open = OpenRequest.parse(body)
                        val profile = open.agent?.let {
                            Agents.settings.profile(it) ?: throw IllegalArgumentException("unknown agent: $it")
                        } ?: Agents.settings.defaultProfile()
                        Triple(open, profile, Agents.launchFor(profile, open, tabId = id, copilot = Agents.copilotFor(profile)))
                    } catch (e: IllegalArgumentException) {
                        respond(context, badRequest(e))
                        return@background
                    } catch (e: Exception) {
                        respond(context, internalError(e))
                        return@background
                    }
                    val shell = try {
                        AgentTabLauncher.prepare(launch, id)
                    } catch (e: Exception) {
                        respond(context, internalError(e))
                        return@background
                    }
                    onEdt(context) { open(open, profile, launch, shell, id) }
                }
                "close" -> parseClose(body).let { onEdt(context) { close(it) } }
                "close-window" -> parseWindowPath(body).let { onEdt(context) { closeWindow(it) } }
                "input" -> parseInput(body).let { onEdt(context) { input(it) } }
                "reveal" -> parseRevealPath(body).let { path ->
                    background(context) {
                        val real = try {
                            checkRevealTarget(path, knownFolders())
                        } catch (e: IllegalArgumentException) {
                            respond(context, badRequest(e))
                            return@background
                        } catch (e: Exception) {
                            respond(context, internalError(e))
                            return@background
                        }
                        onEdt(context) { reveal(real) }
                    }
                }
                "agents" -> {
                    parseEmpty(body)
                    background(context) { respond(context, attempt(::agents)) }
                }
                "info" -> {
                    parseEmpty(body)
                    onEdt(context) { info() }
                }
                "list" -> {
                    parseEmpty(body)
                    onEdt(context) { list() }
                }
                else -> respond(context, Reply(404, error("unknown route")))
            }
        } catch (e: IllegalArgumentException) {
            respond(context, badRequest(e))
        }
        return true
    }

    private fun onEdt(context: ChannelHandlerContext, work: () -> Reply) {
        val claimed = AtomicBoolean(false)
        val timeout = AppExecutorUtil.getAppScheduledExecutorService().schedule({
            if (claimed.compareAndSet(false, true)) {
                respond(context, Reply(503, error("the IDE did not respond in $START_TIMEOUT_SECONDS s, likely a modal dialog; nothing was done")))
            }
        }, START_TIMEOUT_SECONDS, TimeUnit.SECONDS)
        ApplicationManager.getApplication().invokeLater {
            if (!claimed.compareAndSet(false, true)) return@invokeLater
            timeout.cancel(false)
            var reply: Reply? = null
            try {
                reply = attempt(work)
            } finally {
                // A cancellation passes through attempt, and the request is still answered.
                respond(context, reply ?: Reply(503, error("the IDE cancelled the request")))
            }
        }
    }

    // Runs on the pool. Anything that escapes the route's own handling is answered as an error, so a request is
    // never left open; only a LinkageError (a platform change under the plugin) is swallowed after that.
    private fun background(context: ChannelHandlerContext, work: () -> Unit) {
        AppExecutorUtil.getAppExecutorService().execute {
            try {
                work()
            } catch (e: Throwable) {
                val control = e is ProcessCanceledException || e is CancellationException
                respond(context, if (control) Reply(503, error("the IDE cancelled the request")) else internalError(e))
                if (control || (e is Error && e !is LinkageError)) throw e
            }
        }
    }

    // ProcessCanceledException and CancellationException must reach the platform, so they are not turned into a reply here.
    private fun attempt(work: () -> Reply): Reply = try {
        work()
    } catch (e: ProcessCanceledException) {
        throw e
    } catch (e: CancellationException) {
        throw e
    } catch (e: Exception) {
        internalError(e)
    } catch (e: LinkageError) {
        internalError(e)
    }

    private fun badRequest(e: IllegalArgumentException) = Reply(400, error(e.message ?: "bad request"))

    private fun internalError(e: Throwable): Reply {
        LOG.warn("Agent tab request failed", e)
        return Reply(500, error(if (e is LinkageError) "this IDE version does not match the Agent Tabs plugin; update the plugin" else "internal error"))
    }

    private fun open(request: OpenRequest, profile: AgentProfile, launch: AgentLaunch, shell: ShellLaunch, tabId: String): Reply {
        val project = chooseProject(request.path) ?: return Reply(409, error("no open project to host the tab"))
        AgentTabLauncher.open(project, request.path.toString(), profile, launch, shell, request.focus, tabId)
        return Reply(200, ok().apply {
            addProperty("id", tabId)
            addProperty("agent", profile.name)
            addProperty("project", project.name)
            addProperty("path", request.path.toString())
            addProperty("via", launch.via.value)
        })
    }

    private fun knownFolders(): List<Path> =
        openProjects().mapNotNull { it.basePath?.let(Path::of) } + AgentTabRegistry.getInstance().live().map { Path.of(it.path) }

    private fun reveal(real: Path): Reply {
        RevealFileAction.openDirectory(real)
        return Reply(200, ok().apply { addProperty("path", real.toString()) })
    }

    private fun close(request: CloseRequest): Reply {
        val id = request.id
        val entry = AgentTabRegistry.getInstance().remove(id)
            ?: return Reply(404, error("no open agent tab with id $id; only tabs this plugin opened can be closed"))
        AgentTabLauncher.close(entry)
        return Reply(200, ok().apply {
            addProperty("id", id)
            if (request.closeWindow) {
                val left = tabsIn(entry.project)
                if (left > 0) {
                    addProperty("window", "kept")
                    addProperty("tabsLeft", left)
                } else {
                    AgentTabLauncher.closeProjectLater(entry.project)
                    addProperty("window", "closing")
                }
            }
        })
    }

    // A project's frame is its window. The check and the close both run on the EDT, so no tab opens in between.
    private fun closeWindow(path: Path): Reply {
        val project = openProjects().firstOrNull { p -> p.basePath?.let { sameFolder(Path.of(it), path) } == true }
            ?: return Reply(404, error("this IDE has no project at $path open"))
        val left = tabsIn(project)
        if (left > 0) {
            val tabs = if (left == 1) "1 agent tab" else "$left agent tabs"
            return Reply(409, error("the window still holds $tabs; close them with close_tab first"))
        }
        AgentTabLauncher.closeProjectLater(project)
        return Reply(200, ok().apply {
            addProperty("path", path.toString())
            addProperty("closing", true)
        })
    }

    private fun tabsIn(project: Project): Int = AgentTabRegistry.getInstance().live().count { it.project == project }

    private fun input(request: InputRequest): Reply {
        val entry = AgentTabRegistry.getInstance().find(request.id)
            ?: return Reply(404, error("no open agent tab with id ${request.id}; only tabs this plugin opened take input"))
        AgentTabLauncher.type(entry, request.text)
        return Reply(200, ok().apply { addProperty("id", request.id) })
    }

    private fun list(): Reply {
        val tabs = JsonArray()
        for (entry in AgentTabRegistry.getInstance().live()) {
            tabs.add(JsonObject().apply {
                addProperty("id", entry.id)
                addProperty("agent", entry.agent)
                addProperty("project", entry.project.name)
                addProperty("path", entry.path)
            })
        }
        return Reply(200, ok().apply { add("tabs", tabs) })
    }

    private fun info(): Reply {
        val focused = lastFocusedProject()
        val projects = JsonArray()
        for (project in openProjects()) {
            val path = project.basePath ?: continue
            projects.add(JsonObject().apply {
                addProperty("name", project.name)
                addProperty("path", Path.of(path).toString())
                addProperty("focused", project == focused)
            })
        }
        return Reply(200, ok().apply {
            addProperty("ide", "jetbrains")
            addProperty("product", ApplicationNamesInfo.getInstance().fullProductName)
            addProperty("version", ApplicationInfo.getInstance().fullVersion)
            addProperty("pid", ProcessHandle.current().pid())
            add("projects", projects)
        })
    }

    private fun agents(): Reply {
        val agents = JsonArray()
        for (profile in Agents.settings.profiles()) {
            agents.add(JsonObject().apply {
                addProperty("name", profile.name)
                addProperty("label", profile.label)
                addProperty("command", profile.command)
                addProperty("installed", Agents.isInstalled(profile))
            })
        }
        return Reply(200, ok().apply {
            addProperty("default", Agents.settings.defaultProfile().name)
            add("agents", agents)
        })
    }

    private fun openProjects(): List<Project> =
        ProjectManager.getInstance().openProjects.filter { !it.isDisposed && !it.isDefault }

    private fun lastFocusedProject(): Project? = IdeFocusManager.getGlobalInstance().lastFocusedFrame?.project

    private fun chooseProject(path: Path): Project? {
        val projects = openProjects()
        closestBase(path, projects.map { p -> p.basePath?.let { Path.of(it) } })?.let { return projects[it] }
        return lastFocusedProject()?.takeIf { it in projects } ?: projects.firstOrNull()
    }

    private fun ok() = JsonObject().apply { addProperty("ok", true) }

    private fun error(message: String) = JsonObject().apply {
        addProperty("ok", false)
        addProperty("error", message)
    }

    private fun respond(context: ChannelHandlerContext, reply: Reply) {
        val bytes = reply.body.toString().toByteArray(Charsets.UTF_8)
        val response = DefaultFullHttpResponse(HttpVersion.HTTP_1_1, HttpResponseStatus.valueOf(reply.status), Unpooled.wrappedBuffer(bytes))
        response.headers()
            .set(HttpHeaderNames.CONTENT_TYPE, "application/json; charset=utf-8")
            .set(HttpHeaderNames.CONTENT_LENGTH, bytes.size)
        context.channel().writeAndFlush(response).addListener(ChannelFutureListener.CLOSE)
    }

    private companion object {
        val LOG = logger<AgentTabHttpHandler>()
    }
}
