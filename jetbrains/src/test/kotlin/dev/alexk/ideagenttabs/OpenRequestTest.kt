package dev.alexk.ideagenttabs

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import java.nio.file.Files
import java.nio.file.Path

class OpenRequestTest {

    @get:Rule
    val temp = TempDirs()

    private val dir: Path = temp.create("cst")

    private fun body(path: String, prompt: String? = null): String {
        val escaped = path.replace("\\", "\\\\")
        return if (prompt == null) """{"path":"$escaped"}""" else """{"path":"$escaped","prompt":"$prompt"}"""
    }

    @Test
    fun `parses path and prompt`() {
        val request = OpenRequest.parse(body(dir.toString(), "hello"))
        assertEquals(dir, request.path)
        assertEquals("hello", request.prompt)
    }

    @Test
    fun `blank prompt means no prompt`() {
        assertNull(OpenRequest.parse(body(dir.toString())).prompt)
        assertNull(OpenRequest.parse(body(dir.toString(), "  ")).prompt)
    }

    @Test
    fun `reveal parses an absolute path and refuses a bad body`() {
        assertEquals(dir, parseRevealPath(body(dir.toString())))
        for ((bad, message) in listOf(
            "{}" to "path is required",
            body("relative/dir") to "path must be absolute: relative/dir",
            "not json" to "body is not JSON",
        )) {
            val error = assertThrows(bad, IllegalArgumentException::class.java) { parseRevealPath(bad) }
            assertEquals(message, error.message)
        }
    }

    @Test
    fun `reveal allows a known project folder and refuses a file, a missing path and an unknown folder`() {
        val real = dir.toRealPath()
        assertEquals(real, checkRevealTarget(dir, listOf(dir)))
        val file = Files.createFile(dir.resolve("note.txt"))
        val missing = dir.resolve("missing")
        val outside = temp.create("cst-outside")
        assertEquals("not a folder on this machine: $file", assertThrows(IllegalArgumentException::class.java) { checkRevealTarget(file, listOf(dir)) }.message)
        assertEquals("not a folder on this machine: $missing", assertThrows(IllegalArgumentException::class.java) { checkRevealTarget(missing, listOf(dir)) }.message)
        assertEquals(
            "refused: $outside is not a folder of this IDE's projects or agent tabs",
            assertThrows(IllegalArgumentException::class.java) { checkRevealTarget(outside, listOf(dir)) }.message,
        )
    }

    @Test
    fun `reveal resolves links first and refuses macOS bundles`() {
        val links = mapOf(Path.of("/work/link") to Path.of("/elsewhere/secret"), Path.of("/work/repo") to Path.of("/work/repo"))
        val bundle = Path.of("/Applications/Foo.app/Contents")
        val resolve = { p: Path -> links[p] ?: p }
        assertThrows(IllegalArgumentException::class.java) {
            checkRevealTarget(Path.of("/work/link"), listOf(Path.of("/work/repo")), mac = false, realPath = resolve, isDirectory = { true })
        }
        val error = assertThrows(IllegalArgumentException::class.java) {
            checkRevealTarget(bundle, listOf(bundle), mac = true, realPath = resolve, isDirectory = { true })
        }
        assertEquals("refused: $bundle is inside a macOS bundle", error.message)
        assertEquals(bundle, checkRevealTarget(bundle, listOf(bundle), mac = false, realPath = resolve, isDirectory = { true }))
    }

    @Test
    fun `a bundle name must end the segment, so a trailing newline is not a bundle`() {
        listOf("Foo.app", "Foo.APP", "Foo.prefpane", "x.app.plugin").forEach { assertTrue(it, BUNDLE_SEGMENT.containsMatchIn(it)) }
        listOf("Foo.app\n", "Foo.app\r\n", "Foo.app\r", "Foo.app\u0085", "Foo.app ", "Foo.app.bak", "Foo.apps").forEach {
            assertFalse(it, BUNDLE_SEGMENT.containsMatchIn(it))
        }
    }

    @Test
    fun `a model with a trailing newline is refused`() {
        for (end in listOf("\n", "\r\n", "\r", "\u0085", " ")) {
            assertFalse(MODEL_PATTERN.matches("gpt-5$end"))
            assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), null, model = "gpt-5$end") }
        }
        assertTrue(MODEL_PATTERN.matches("gpt-5"))
    }

    @Test
    fun `rejects bad bodies`() {
        for (bad in listOf("", "not json", "[]", """{"prompt":"x"}""", """{"path":1}""", """{"path":"${dir.toString().replace("\\", "\\\\")}","prompt":{}}""")) {
            assertThrows(bad, IllegalArgumentException::class.java) { OpenRequest.parse(bad) }
        }
    }

    @Test
    fun `rejects relative and missing directories`() {
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of("relative\\dir", null) }
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.resolve("absent").toString(), null) }
        val file = Files.createTempFile(dir, "f", ".txt")
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(file.toString(), null) }
    }

    @Test
    fun `rejects an oversized prompt`() {
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), "x".repeat(MAX_PROMPT_CHARS + 1)) }
        assertEquals(MAX_PROMPT_CHARS, OpenRequest.of(dir.toString(), "x".repeat(MAX_PROMPT_CHARS)).prompt?.length)
    }

    @Test
    fun `parses args and env`() {
        val path = dir.toString().replace("\\", "\\\\")
        val request = OpenRequest.parse("""{"path":"$path","args":["--plugin-dir","C:\\a b"],"env":{"FOO":"x y","EMPTY":""}}""")
        assertEquals(listOf("--plugin-dir", "C:\\a b"), request.args)
        assertEquals(mapOf("FOO" to "x y", "EMPTY" to ""), request.env)
    }

    @Test
    fun `parses an optional agent`() {
        val path = dir.toString().replace("\\", "\\\\")
        assertEquals("codex", OpenRequest.parse("""{"path":"$path","agent":"codex"}""").agent)
        assertNull(OpenRequest.parse("""{"path":"$path"}""").agent)
        assertNull(OpenRequest.parse("""{"path":"$path","agent":null}""").agent)
        for (bad in listOf(""""agent":1""", """"agent":"  """", """"agent":["codex"]""")) {
            val body = """{"path":"$path",$bad}"""
            assertThrows(body, IllegalArgumentException::class.java) { OpenRequest.parse(body) }
        }
    }

    @Test
    fun `args and env are optional`() {
        val request = OpenRequest.parse(body(dir.toString()))
        assertEquals(emptyList<String>(), request.args)
        assertEquals(emptyMap<String, String>(), request.env)
        val path = dir.toString().replace("\\", "\\\\")
        assertEquals(emptyList<String>(), OpenRequest.parse("""{"path":"$path","args":null,"env":null}""").args)
    }

    @Test
    fun `rejects bad args and env`() {
        val path = dir.toString().replace("\\", "\\\\")
        val bad = listOf(
            """"args":"--x"""",
            """"args":[1]""",
            """"args":[["x"]]""",
            """"env":["A"]""",
            """"env":{"A":1}""",
            """"env":{"A=B":"x"}""",
            """"env":{"A B":"x"}""",
            """"env":{"":"x"}""",
            """"env":{"$STARTUP_ENV":"x"}""",
            """"env":{"ide_agent_tabs_id":"x"}""",
            """"env":{"IDE_AGENT_TABS_ARG_0":"x"}""",
            """"env":{"JEDITERM_SOURCE_ARGS":"x"}""",
        )
        for (field in bad) {
            val body = """{"path":"$path",$field}"""
            assertThrows(body, IllegalArgumentException::class.java) { OpenRequest.parse(body) }
        }
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), null, List(MAX_ENTRIES + 1) { "x" }) }
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), null, listOf("x".repeat(MAX_PROMPT_CHARS + 1))) }
        assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), null, env = mapOf("A" to "x\u0000y")) }
        assertEquals("an arg holds a NUL", assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), null, listOf("a\u0000b")) }.message)
        assertEquals("prompt holds a NUL", assertThrows(IllegalArgumentException::class.java) { OpenRequest.of(dir.toString(), "a\u0000b") }.message)
    }

    @Test
    fun `close takes a string id and an optional closeWindow`() {
        assertEquals(CloseRequest("abc"), parseClose("""{"id":"abc"}"""))
        assertEquals(CloseRequest("abc", true), parseClose("""{"id":"abc","closeWindow":true}"""))
        assertEquals(CloseRequest("abc"), parseClose("""{"id":"abc","closeWindow":null}"""))
        for (bad in listOf("", "{}", """{"id":""}""", """{"id":"  "}""", """{"id":7}""", "[]", "nope", """{"id":"abc","closeWindow":"yes"}""")) {
            assertThrows(bad, IllegalArgumentException::class.java) { parseClose(bad) }
        }
    }

    @Test
    fun `close-window takes an absolute folder path`() {
        assertEquals(dir, parseWindowPath(body(dir.toString())))
        for (bad in listOf("{}", """{"path":"relative"}""", """{"path":7}""")) {
            assertThrows(bad, IllegalArgumentException::class.java) { parseWindowPath(bad) }
        }
    }

    @Test
    fun `same folder ignores a trailing separator and dot segments`() {
        assertTrue(sameFolder(dir, dir.resolve("sub").resolve("..")))
        assertTrue(sameFolder(dir, Path.of(dir.toString() + java.io.File.separator)))
        assertFalse(sameFolder(dir, dir.resolve("sub")))
    }

    @Test
    fun `input takes an id and one line of text`() {
        val line = "Agent Tabs: new message from codex 1a2b. Call read_messages."
        assertEquals(InputRequest("abc", line), parseInput("""{"id":"abc","text":"$line"}"""))
        val longest = "é".repeat(MAX_INPUT_CHARS)
        assertEquals(longest, parseInput("""{"id":"abc","text":"$longest"}""").text)
    }

    @Test
    fun `input rejects a missing id, missing text, long text and control characters`() {
        val bad = listOf(
            "", "[]", "nope", "{}",
            """{"text":"hi"}""",
            """{"id":"","text":"hi"}""",
            """{"id":"abc"}""",
            """{"id":"abc","text":""}""",
            """{"id":"abc","text":"  "}""",
            """{"id":"abc","text":7}""",
            """{"id":"abc","text":"${"x".repeat(MAX_INPUT_CHARS + 1)}"}""",
        ) + listOf("\\r", "\\n", "\\t", "\\u001b", "\\u0000", "\\u007f", "\\u009b").map { """{"id":"abc","text":"a${it}b"}""" }
        for (body in bad) {
            assertThrows(body, IllegalArgumentException::class.java) { parseInput(body) }
        }
    }

    @Test
    fun `list accepts an empty body or an object`() {
        parseEmpty("")
        parseEmpty("{}")
        assertThrows(IllegalArgumentException::class.java) { parseEmpty("[]") }
        assertThrows(IllegalArgumentException::class.java) { parseEmpty("nope") }
    }

    @Test
    fun `closest base picks the deepest containing project`() {
        val a = dir.resolve("work")
        val b = a.resolve("repo")
        val c = dir.resolve("other")
        assertEquals(1, closestBase(b.resolve("sub"), listOf(a, b, c)))
        assertEquals(0, closestBase(a.resolve("x"), listOf(a, b, null)))
        assertNull(closestBase(dir.resolve("none"), listOf(a, b, c)))
    }

    @Test
    fun `closest base ignores case on Windows`() {
        assumeTrue("Windows paths", IS_WINDOWS)
        assertEquals(1, closestBase(Path.of("c:\\WORK\\Repo"), listOf(Path.of("C:\\work"), Path.of("C:\\work\\repo"))))
    }

    @Test
    fun `an ori agent name opens its base agent through Ori`() {
        val path = dir.toString().replace("\\", "\\\\")
        for (extra in listOf("", ""","via":"ori"""")) {
            val request = OpenRequest.parse("""{"path":"$path","agent":"ori:claude"$extra}""")
            assertEquals("claude", request.agent)
            assertEquals(LaunchVia.ORI, request.via)
        }
        val direct = assertThrows(IllegalArgumentException::class.java) {
            OpenRequest.parse("""{"path":"$path","agent":"ori:claude","via":"direct"}""")
        }
        assertEquals("agent ori:claude opens through Ori, so via must be 'ori' or left out", direct.message)
        val blank = assertThrows(IllegalArgumentException::class.java) { OpenRequest.parse("""{"path":"$path","agent":"ori: "}""") }
        assertEquals("agent ori:  names no agent after ori:", blank.message)
    }

    @Test
    fun `parses an optional model and via`() {
        val path = dir.toString().replace("\\", "\\\\")
        val request = OpenRequest.parse("""{"path":"$path","model":"anthropic/claude-sonnet-4.5:beta","via":"ori"}""")
        assertEquals("anthropic/claude-sonnet-4.5:beta", request.model)
        assertEquals(LaunchVia.ORI, request.via)
        assertEquals(LaunchVia.DIRECT, OpenRequest.parse("""{"path":"$path","via":"direct"}""").via)
        val bare = OpenRequest.parse("""{"path":"$path"}""")
        assertNull(bare.model)
        assertNull(bare.via)
        assertNull(OpenRequest.parse("""{"path":"$path","model":null,"via":null}""").model)
        val bad = listOf(
            """"model":"" """,
            """"model":"has space"""",
            """"model":"a;b"""",
            """"model":"${"x".repeat(201)}"""",
            """"model":1""",
            """"via":"cloud"""",
            """"via":"ORI"""",
            """"via":1""",
        )
        for (field in bad) {
            val body = """{"path":"$path",$field}"""
            assertThrows(body, IllegalArgumentException::class.java) { OpenRequest.parse(body) }
        }
        assertEquals(200, OpenRequest.of(dir.toString(), null, model = "x".repeat(200)).model?.length)
    }

    @Test
    fun `focus is an optional boolean that defaults to false`() {
        val path = dir.toString().replace("\\", "\\\\")
        assertEquals(false, OpenRequest.parse("""{"path":"$path"}""").focus)
        assertEquals(false, OpenRequest.parse("""{"path":"$path","focus":null}""").focus)
        assertEquals(true, OpenRequest.parse("""{"path":"$path","focus":true}""").focus)
        assertEquals(false, OpenRequest.parse("""{"path":"$path","focus":false}""").focus)
        for (bad in listOf("\"true\"", "1", "{}")) {
            val body = """{"path":"$path","focus":$bad}"""
            assertThrows(body, IllegalArgumentException::class.java) { OpenRequest.parse(body) }
        }
        assertEquals(false, OpenRequest.of(dir.toString(), null).focus)
    }
}
