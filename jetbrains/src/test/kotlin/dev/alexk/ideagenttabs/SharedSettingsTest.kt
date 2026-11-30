package dev.alexk.ideagenttabs

import com.google.gson.JsonParser
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.file.Files

class SharedSettingsTest : SettingsFixture("cst-shared") {

    private val config = home.resolve(CONFIG_FILE)

    private fun saved() = JsonParser.parseString(Files.readString(config)).asJsonObject

    @Test
    fun `defaults apply when config is missing or lacks the keys`() {
        assertEquals(SharedSettings(), settings.shared())
        write(CONFIG_FILE, """{"defaultAgent": "codex"}""")
        assertEquals(SharedSettings(TabRouting.PROJECT, AUTO, AUTO, TerminalWindow.LAST), settings.shared())
        assertTrue(warnings.isEmpty())
    }

    @Test
    fun `the routing, terminal, shell and window keys are read and invalid values fall back`() {
        write(CONFIG_FILE, """{"tabRouting": "caller", "terminal": "wezterm", "shell": "/opt/pwsh", "terminalWindow": "dedicated"}""")
        assertEquals(SharedSettings(TabRouting.CALLER, "wezterm", "/opt/pwsh", TerminalWindow.DEDICATED), settings.shared())
        write(CONFIG_FILE, """{"tabRouting": "nowhere", "terminal": 3, "shell": " ", "terminalWindow": ""}""")
        assertEquals(SharedSettings(), settings.shared())
        write(CONFIG_FILE, "broken")
        assertEquals(SharedSettings(), settings.shared())
        assertEquals(1, warnings.size)
    }

    @Test
    fun `tabRouting reads fixed`() {
        write(CONFIG_FILE, """{"tabRouting": "fixed"}""")
        assertEquals(TabRouting.FIXED, settings.shared().tabRouting)
        assertTrue(settings.setTabRouting(TabRouting.FIXED))
        assertEquals("fixed", saved().get("tabRouting").asString)
    }

    @Test
    fun `tabHost is null when absent, auto, blank or not a string, and reads any other string`() {
        assertNull(settings.shared().tabHost)
        write(CONFIG_FILE, """{"defaultAgent": "codex"}""")
        assertNull(settings.shared().tabHost)
        write(CONFIG_FILE, """{"tabHost": "wezterm"}""")
        assertEquals("wezterm", settings.shared().tabHost)
        write(CONFIG_FILE, """{"tabHost": "android-studio"}""")
        assertEquals("android-studio", settings.shared().tabHost)
        for (junk in listOf("\"auto\"", "\"\"", "\" \"", "3", "true", "null", "[\"kitty\"]")) {
            write(CONFIG_FILE, """{"tabHost": $junk}""")
            assertNull(junk, settings.shared().tabHost)
        }
        write(CONFIG_FILE, "broken")
        assertNull(settings.shared().tabHost)
    }

    @Test
    fun `saving the tab host keeps other keys and auto removes the key`() {
        Files.writeString(config, """{"defaultAgent": "codex", "tabRouting": "fixed"}""")
        assertTrue(settings.setTabHost("kitty"))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "tabRouting": "fixed", "tabHost": "kitty"}"""), saved())
        assertEquals("kitty", settings.shared().tabHost)
        assertTrue(settings.setTabHost(AUTO))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "tabRouting": "fixed"}"""), saved())
        assertNull(settings.shared().tabHost)
    }

    @Test
    fun `saving the tab host leaves a broken config alone`() {
        Files.writeString(config, "{broken")
        assertFalse(settings.setTabHost("kitty"))
        assertEquals("{broken", Files.readString(config))
        assertEquals(1, warnings.size)
    }

    @Test
    fun `rexHosts is empty when absent, not an array or broken, and reads trimmed unique strings`() {
        assertEquals(emptyList<String>(), settings.shared().rexHosts)
        write(CONFIG_FILE, """{"defaultAgent": "codex"}""")
        assertEquals(emptyList<String>(), settings.shared().rexHosts)
        write(CONFIG_FILE, """{"rexHosts": ["Office Pc"]}""")
        assertEquals(listOf("Office Pc"), settings.shared().rexHosts)
        write(CONFIG_FILE, """{"rexHosts": ["Office Pc", " Lab Pc ", "", "  ", 3, null, true, ["x"], {"a": 1}, "Office Pc"]}""")
        assertEquals(listOf("Office Pc", "Lab Pc"), settings.shared().rexHosts)
        write(CONFIG_FILE, """{"rexHosts": []}""")
        assertEquals(emptyList<String>(), settings.shared().rexHosts)
        for (junk in listOf("\"Office Pc\"", "\"\"", "3", "true", "null", "{\"Office Pc\": true}")) {
            write(CONFIG_FILE, """{"rexHosts": $junk}""")
            assertEquals(junk, emptyList<String>(), settings.shared().rexHosts)
        }
        write(CONFIG_FILE, "broken")
        assertEquals(emptyList<String>(), settings.shared().rexHosts)
    }

    @Test
    fun `saving rexHosts writes an array, keeps other keys and an empty list removes the key`() {
        Files.writeString(config, """{"defaultAgent": "codex", "tabRouting": "fixed"}""")
        assertTrue(settings.setRexHosts(listOf("Office Pc", " Lab Pc ", "Office Pc", "")))
        assertEquals(
            JsonParser.parseString("""{"defaultAgent": "codex", "tabRouting": "fixed", "rexHosts": ["Office Pc", "Lab Pc"]}"""),
            saved(),
        )
        assertEquals(listOf("Office Pc", "Lab Pc"), settings.shared().rexHosts)
        assertTrue(settings.setRexHosts(listOf("Lab Pc")))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "tabRouting": "fixed", "rexHosts": ["Lab Pc"]}"""), saved())
        assertTrue(settings.setRexHosts(emptyList()))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "tabRouting": "fixed"}"""), saved())
        assertEquals(emptyList<String>(), settings.shared().rexHosts)
    }

    @Test
    fun `saving rexHosts creates the config when it is missing`() {
        assertTrue(settings.setRexHosts(listOf("Office Pc")))
        assertEquals(JsonParser.parseString("""{"rexHosts": ["Office Pc"]}"""), saved())
    }

    @Test
    fun `saving rexHosts leaves a broken config alone`() {
        Files.writeString(config, "{broken")
        assertFalse(settings.setRexHosts(listOf("Office Pc")))
        assertEquals("{broken", Files.readString(config))
        assertEquals(1, warnings.size)
    }

    @Test
    fun `detection lists the Rex hosts and skips malformed entries`() {
        assertEquals(emptyList<DetectedRexHost>(), settings.detected().rexHosts)
        write(DETECTED_FILE, """{"terminals": [{"id": "kitty"}]}""")
        assertEquals(emptyList<DetectedRexHost>(), settings.detected().rexHosts)
        write(
            DETECTED_FILE,
            """{"rexHosts": [{"label": "Office Pc", "host": "office-pc"}, {"label": " Lab Pc ", "host": " lab-pc "},
              {"label": "No host"}, {"host": "no-label"}, {"label": " ", "host": "blank-label"}, {"label": "Blank host", "host": ""},
              {"label": 3, "host": "number-label"}, "office-pc", 7]}""",
        )
        assertEquals(
            listOf(DetectedRexHost("Office Pc", "office-pc"), DetectedRexHost("Lab Pc", "lab-pc")),
            settings.detected().rexHosts,
        )
        write(DETECTED_FILE, """{"rexHosts": "none"}""")
        assertEquals(emptyList<DetectedRexHost>(), settings.detected().rexHosts)
        write(DETECTED_FILE, """{"rexHosts": []}""")
        assertEquals(Detected(), settings.detected())
    }

    @Test
    fun `saving a shared setting keeps unknown keys`() {
        assertTrue(settings.setTabRouting(TabRouting.CALLER))
        assertEquals("caller", saved().get("tabRouting").asString)

        Files.writeString(config, """{"defaultAgent": "codex", "jev": {"enabled": true, "tiers": {"codex": "x"}}, "terminal": "kitty"}""")
        assertTrue(settings.setTerminalWindow(TerminalWindow.DEDICATED))
        assertTrue(settings.setShell("/opt/microsoft/powershell/7/pwsh"))
        assertEquals(
            JsonParser.parseString("""{"defaultAgent": "codex", "jev": {"enabled": true, "tiers": {"codex": "x"}}, "terminal": "kitty", "terminalWindow": "dedicated", "shell": "/opt/microsoft/powershell/7/pwsh"}"""),
            saved(),
        )
        assertEquals(listOf(CONFIG_FILE), Files.list(home).use { s -> s.map { it.fileName.toString() }.toList() })
    }

    @Test
    fun `choosing Automatic removes the terminal and shell keys`() {
        Files.writeString(config, """{"terminal": "tmux", "shell": "/opt/pwsh", "other": 1}""")
        assertTrue(settings.setTerminal(AUTO))
        assertTrue(settings.setShell(""))
        assertEquals(JsonParser.parseString("""{"other": 1}"""), saved())
    }

    @Test
    fun `saving leaves a broken config alone`() {
        Files.writeString(config, "{broken")
        assertFalse(settings.setTerminal("wezterm"))
        assertEquals("{broken", Files.readString(config))
        assertEquals(1, warnings.size)
    }

    @Test
    fun `detection lists terminals and shells and is empty when the file is missing or broken`() {
        assertEquals(Detected(), settings.detected())
        write(
            DETECTED_FILE,
            """{"version": 1,
              "terminals": [{"id": "wezterm", "name": "WezTerm"}, {"id": "kitty"}, {"name": "no id"}, 7],
              "shells": [{"path": "/opt/pwsh", "label": "PowerShell 7.5.2 (MSI)", "source": "msi"}, {"path": "/opt/ps"}, {"label": "no path"}]}""",
        )
        assertEquals(
            Detected(
                listOf(DetectedTerminal("wezterm", "WezTerm"), DetectedTerminal("kitty", "kitty")),
                listOf(DetectedShell("/opt/pwsh", "PowerShell 7.5.2 (MSI)"), DetectedShell("/opt/ps", "/opt/ps")),
            ),
            settings.detected(),
        )
        write(DETECTED_FILE, """{"terminals": "none", "shells": {}}""")
        assertEquals(Detected(), settings.detected())
        assertTrue(warnings.isEmpty())
        write(DETECTED_FILE, "broken")
        assertEquals(Detected(), settings.detected())
        assertEquals(Detected(), settings.detected())
        assertEquals(1, warnings.size)
    }

    @Test
    fun `shared settings and detection are read again only when their files change`() {
        write(CONFIG_FILE, """{"tabRouting": "caller"}""")
        assertSame(settings.shared(), settings.shared())
        write(CONFIG_FILE, """{"tabRouting": "project"}""")
        assertEquals(TabRouting.PROJECT, settings.shared().tabRouting)
        write(DETECTED_FILE, """{"terminals": [{"id": "kitty"}]}""")
        assertSame(settings.detected(), settings.detected())
        write(DETECTED_FILE, """{"terminals": [{"id": "tmux"}]}""")
        assertEquals("tmux", settings.detected().terminals.single().id)
        assertTrue(settings.setTabRouting(TabRouting.CALLER))
        assertEquals(TabRouting.CALLER, settings.shared().tabRouting)
        Files.delete(config)
        assertEquals(SharedSettings(), settings.shared())
    }

    @Test
    fun `launchVia defaults to direct and reads direct or ori`() {
        assertEquals(LaunchVia.DIRECT, settings.shared().launchVia)
        write(CONFIG_FILE, """{"launchVia": "ori"}""")
        assertEquals(LaunchVia.ORI, settings.shared().launchVia)
        write(CONFIG_FILE, """{"launchVia": "both"}""")
        assertEquals(LaunchVia.DIRECT, settings.shared().launchVia)
    }

    @Test
    fun `sharedTransport defaults to pipe and only the exact string http turns it off`() {
        assertEquals(SharedTransport.PIPE, settings.shared().sharedTransport)
        write(CONFIG_FILE, """{"sharedTransport": "http"}""")
        assertEquals(SharedTransport.HTTP, settings.shared().sharedTransport)
        write(CONFIG_FILE, """{"sharedTransport": "pipe"}""")
        assertEquals(SharedTransport.PIPE, settings.shared().sharedTransport)
        write(CONFIG_FILE, """{"defaultAgent": "codex"}""")
        assertEquals(SharedTransport.PIPE, settings.shared().sharedTransport)
        for (junk in listOf("\"HTTP\"", "\"both\"", "\"\"", "3", "true", "null", "[\"http\"]")) {
            write(CONFIG_FILE, """{"sharedTransport": $junk}""")
            assertEquals(junk, SharedTransport.PIPE, settings.shared().sharedTransport)
        }
        write(CONFIG_FILE, "broken")
        assertEquals(SharedTransport.PIPE, settings.shared().sharedTransport)
    }

    @Test
    fun `focusNewTabs defaults to auto, reads the three modes, and auto removes the key`() {
        assertEquals(FocusNewTabs.AUTO_FOCUS, settings.shared().focusNewTabs)
        for (mode in FocusNewTabs.entries) {
            write(CONFIG_FILE, """{"focusNewTabs": "${mode.value}"}""")
            assertEquals(mode, settings.shared().focusNewTabs)
        }
        write(CONFIG_FILE, """{"focusNewTabs": true}""")
        assertEquals(FocusNewTabs.AUTO_FOCUS, settings.shared().focusNewTabs)
        Files.writeString(config, """{"defaultAgent": "codex"}""")
        assertTrue(settings.setFocusNewTabs(FocusNewTabs.NEVER))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "focusNewTabs": "never"}"""), saved())
        assertTrue(settings.setFocusNewTabs(FocusNewTabs.AUTO_FOCUS))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
    }

    @Test
    fun `claudeMod defaults to on, reads off, and on removes the key`() {
        assertTrue(settings.shared().claudeMod)
        write(CONFIG_FILE, """{"claudeMod": "off"}""")
        assertFalse(settings.shared().claudeMod)
        write(CONFIG_FILE, """{"claudeMod": "on"}""")
        assertTrue(settings.shared().claudeMod)
        write(CONFIG_FILE, """{"claudeMod": false}""")
        assertTrue(settings.shared().claudeMod)
        Files.writeString(config, """{"defaultAgent": "codex"}""")
        assertTrue(settings.setClaudeMod(false))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "claudeMod": "off"}"""), saved())
        assertTrue(settings.setClaudeMod(true))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
    }

    @Test
    fun `a launchVia value in config survives writes to other keys`() {
        Files.writeString(config, """{"defaultAgent": "codex", "launchVia": "ori"}""")
        assertTrue(settings.setClaudeMod(false))
        assertTrue(settings.setShowOriAgents(true))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "launchVia": "ori", "claudeMod": "off", "showOriAgents": true}"""), saved())
    }

    @Test
    fun `no settings method writes launchVia`() {
        val writers = AgentSettings::class.java.methods.filter { method ->
            method.name.contains("LaunchVia", ignoreCase = true) || method.parameterTypes.any { it == LaunchVia::class.java }
        }
        assertEquals(emptyList<String>(), writers.map { it.name })
    }

    @Test
    fun `a sharedTransport value in config survives writes to other keys and no settings method writes it`() {
        Files.writeString(config, """{"defaultAgent": "codex", "sharedTransport": "http"}""")
        assertTrue(settings.setClaudeMod(false))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "sharedTransport": "http", "claudeMod": "off"}"""), saved())
        val writers = AgentSettings::class.java.methods.filter { method ->
            method.name.contains("Transport", ignoreCase = true) || method.parameterTypes.any { it == SharedTransport::class.java }
        }
        assertEquals(emptyList<String>(), writers.map { it.name })
    }

    @Test
    fun `closeAfterHandoff defaults to true, reads a boolean and drops other values`() {
        assertTrue(settings.shared().closeAfterHandoff)
        write(CONFIG_FILE, """{"closeAfterHandoff": false}""")
        assertFalse(settings.shared().closeAfterHandoff)
        write(CONFIG_FILE, """{"closeAfterHandoff": "false"}""")
        assertTrue(settings.shared().closeAfterHandoff)
        write(CONFIG_FILE, """{"closeAfterHandoff": 0}""")
        assertTrue(settings.shared().closeAfterHandoff)
    }

    @Test
    fun `closeAfterHandoff writes false only when unchecked and removes the key when checked`() {
        Files.writeString(config, """{"defaultAgent": "codex"}""")
        assertTrue(settings.setCloseAfterHandoff(true))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
        assertTrue(settings.setCloseAfterHandoff(false))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "closeAfterHandoff": false}"""), saved())
        assertTrue(settings.setCloseAfterHandoff(true))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
    }

    @Test
    fun `allowResume defaults to true, reads a boolean and drops other values`() {
        assertTrue(settings.shared().allowResume)
        write(CONFIG_FILE, """{"allowResume": false}""")
        assertFalse(settings.shared().allowResume)
        write(CONFIG_FILE, """{"allowResume": "false"}""")
        assertTrue(settings.shared().allowResume)
    }

    @Test
    fun `allowResume writes false only when unchecked and removes the key when checked`() {
        Files.writeString(config, """{"defaultAgent": "codex"}""")
        assertTrue(settings.setAllowResume(false))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "allowResume": false}"""), saved())
        assertTrue(settings.setAllowResume(true))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
    }

    @Test
    fun `showOriAgents defaults to off, reads a boolean and saves only when on`() {
        assertFalse(settings.shared().showOriAgents)
        write(CONFIG_FILE, """{"showOriAgents": true}""")
        assertTrue(settings.shared().showOriAgents)
        write(CONFIG_FILE, """{"showOriAgents": "true"}""")
        assertFalse(settings.shared().showOriAgents)
        Files.writeString(config, """{"defaultAgent": "codex"}""")
        assertTrue(settings.setShowOriAgents(true))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "showOriAgents": true}"""), saved())
        assertTrue(settings.setShowOriAgents(false))
        assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
    }

    @Test
    fun `the local toggles default to off, read a boolean and save only when on`() {
        val toggles = listOf<Triple<String, (SharedSettings) -> Boolean, (Boolean) -> Boolean>>(
            Triple("showLmStudioAgents", { it.showLmStudioAgents }, settings::setShowLmStudioAgents),
            Triple("showOllamaAgents", { it.showOllamaAgents }, settings::setShowOllamaAgents),
        )
        for ((key, read, save) in toggles) {
            Files.deleteIfExists(config)
            assertFalse(read(settings.shared()))
            write(CONFIG_FILE, """{"$key": true}""")
            assertTrue(read(settings.shared()))
            write(CONFIG_FILE, """{"$key": "true"}""")
            assertFalse(read(settings.shared()))
            Files.writeString(config, """{"defaultAgent": "codex"}""")
            assertTrue(save(true))
            assertEquals(JsonParser.parseString("""{"defaultAgent": "codex", "$key": true}"""), saved())
            assertTrue(save(false))
            assertEquals(JsonParser.parseString("""{"defaultAgent": "codex"}"""), saved())
        }
    }

    @Test
    fun `closeAfterHandoff leaves a broken config alone`() {
        Files.writeString(config, "{broken")
        assertFalse(settings.setCloseAfterHandoff(false))
        assertEquals("{broken", Files.readString(config))
        assertEquals(1, warnings.size)
    }

    @Test
    fun `detection reads the Ori entry and is null without it`() {
        write(DETECTED_FILE, """{"ori": {"path": "/x/ori", "version": "0.14.3", "agents": ["claude", 3, "codex"]}}""")
        assertEquals(DetectedOri("/x/ori", "0.14.3", listOf("claude", "codex")), settings.detected().ori)
        write(DETECTED_FILE, """{"ori": null}""")
        assertNull(settings.detected().ori)
        write(DETECTED_FILE, """{"ori": {"agents": ["claude"]}}""")
        assertNull(settings.detected().ori)
        write(DETECTED_FILE, """{"ori": []}""")
        assertNull(settings.detected().ori)
        write(DETECTED_FILE, """{"ori": {"path": "/x/ori"}}""")
        assertEquals(DetectedOri("/x/ori", null, emptyList()), settings.detected().ori)
    }
}
