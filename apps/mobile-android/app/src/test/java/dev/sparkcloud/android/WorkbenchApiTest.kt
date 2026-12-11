package dev.sparkcloud.android

import java.io.File
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WorkbenchApiTest {
    private val id = "a".repeat(32)
    private val token = "fixture-session"

    @Test
    fun meetingUsesOneSourceAndOpensResultInTheSamePrivateVault() = runBlocking {
        MockWebServer().use { server ->
            val source = VaultNote("会议/原始 文字.md", "b".repeat(64))
            val output = "会议/测试/大会总结.md"
            server.reply("""{"files":[{"path":"${source.path}","sha":"${source.sha}"}]}""")
            server.reply(job("meeting", output))
            server.reply("""{"enabled":true,"jobs":[${job("meeting", output)}],"meeting_preview":60}""")
            server.reply("# 大会总结")
            val cloud = CloudApi(server.url("/"))
            val api = WorkbenchApi(cloud)
            val note = api.vault(token).single()
            assertEquals(source, note)
            assertEquals("/api/v1/private/tree", server.takeRequest().path)
            val created = api.meeting(token, MeetingDraft(
                "工作会议", MeetingMaterial.Note(note), setOf(MeetingOutput.SUMMARY, MeetingOutput.SPEECH),
                SummaryLength.DETAILED, SpeechLanguage.BILINGUAL, Subtitles.AUTO, "test-router", true,
            ))
            val request = server.takeRequest()
            val sent = JSONObject(request.body.readUtf8())
            assertEquals("Bearer $token", request.getHeader("Authorization"))
            assertEquals("/api/v1/workbench/reports", request.path)
            assertEquals(note.sha, sent.getJSONArray("sources").getJSONObject(0).getString("sha"))
            assertFalse(sent.has("transcript"))
            assertFalse(sent.has("links"))
            assertEquals("bilingual", sent.getJSONObject("meeting_options").getString("speech_language"))
            assertEquals(WorkStatus.DONE, created.status)
            assertTrue(api.reports(token).canPreview)
            assertEquals("/api/v1/workbench/reports", server.takeRequest().path)
            assertEquals("# 大会总结", cloud.read(token, privateEntry(output, "大会总结"), Edition.SUMMARY))
            val result = server.takeRequest()
            assertEquals("/api/v1/private/file", result.requestUrl!!.encodedPath)
            assertEquals(output, result.requestUrl!!.queryParameter("path"))
        }
    }

    @Test
    fun meetingPreviewPollsAndOnlySubmitsSelectedTopicLinks() = runBlocking {
        MockWebServer().use { server ->
            val chosen = "https://example.test/topic-b"
            server.reply("""{"id":"$id","status":"queued"}""", 202)
            server.reply("""{"status":"done","result":{"title":"大会","entries":[{"url":"https://example.test/topic-a","title":"议题甲"},{"url":"$chosen","title":"议题乙"}],"missing":[],"truncated":false}}""")
            server.reply(job("meeting"), 202)
            val api = WorkbenchApi(CloudApi(server.url("/")))
            val preview = api.preview(token, "https://example.test/playlist", "https://example.test/agenda")
            assertEquals("议题乙", preview.topics.last().title)
            assertEquals("https://example.test/agenda", JSONObject(server.takeRequest().body.readUtf8()).getString("agenda_url"))
            assertEquals("/api/v1/workbench/meeting-topics/$id", server.takeRequest().path)
            api.meeting(token, MeetingDraft("大会", MeetingMaterial.Selected(listOf(chosen)), setOf(MeetingOutput.TRANSCRIPT),
                SummaryLength.MEDIUM, SpeechLanguage.ORIGINAL, Subtitles.CHINESE, "", false))
            val json = JSONObject(server.takeRequest().body.readUtf8())
            assertEquals(1, json.getJSONArray("links").length())
            assertEquals(chosen, json.getJSONArray("links").getString(0))
            assertFalse(json.has("link_text"))
            assertEquals("transcript", json.getJSONObject("meeting_options").getJSONArray("outputs").getString(0))
        }
    }

    @Test
    fun transcriptionSendsAudioAndConsentAndUsesTheRealQueueRoutes() = runBlocking {
        val tmp = File.createTempFile("spark-audio-test", ".tmp")
        try {
            tmp.writeBytes("fixture-audio".toByteArray())
            MockWebServer().use { server ->
                server.reply(job("transcribe"), 202)
                server.reply(job("transcribe"), 202)
                server.reply("""{"paused":true,"stopped":true,"max_pending":5}""")
                server.reply("""{"ok":true}""")
                val api = WorkbenchApi(CloudApi(server.url("/")))
                api.transcribeFile(token, "录音", "recording.m4a", tmp, "test-openai", true)
                val upload = server.takeRequest()
                assertEquals("/api/v1/workbench/transcriptions", upload.path)
                assertTrue(upload.getHeader("Content-Type")!!.startsWith("multipart/form-data"))
                val multipart = upload.body.readUtf8()
                assertTrue(multipart.contains("name=\"audio\"; filename=\"recording.m4a\""))
                assertTrue(multipart.contains("fixture-audio"))
                assertTrue(multipart.contains("name=\"consent\""))
                api.transcribeLink(token, "录音", "https://example.test/audio.mp3", "test-openai", true)
                val link = server.takeRequest()
                assertEquals("/api/v1/workbench/transcription-links", link.path)
                assertTrue(JSONObject(link.body.readUtf8()).getBoolean("consent"))
                assertTrue(api.transcriptionQueue(token, QueueAction.STOP).stopped)
                val stop = server.takeRequest()
                assertEquals("PUT", stop.method)
                assertEquals("stop", JSONObject(stop.body.readUtf8()).getString("action"))
                api.cancelTranscription(token, id)
                val cancel = server.takeRequest()
                assertEquals("DELETE", cancel.method)
                assertEquals("/api/v1/workbench/transcriptions/$id", cancel.path)
            }
        } finally {
            tmp.delete()
        }
    }

    @Test
    fun privateFeedCanDiscoverImportAndReadItsNotes() = runBlocking {
        MockWebServer().use { server ->
            val candidate = "c".repeat(64)
            val path = "播客/私人节目/小结.md"
            val feed = """{"id":"$id","title":"私人节目","kind":"podcast","host":"example.test","enabled":1,"run_mode":"manual","status":"queued"}"""
            server.reply(feed, 201)
            server.reply(feed)
            server.reply("""{"items":[{"item_id":"$candidate","title":"待处理节目","requested":0}]}""")
            server.reply("""{"queued":1}""", 202)
            server.reply("""{"items":[{"path":"$path","title":"小结","published":"2026-12-09"}]}""")
            server.reply("# 私人小结")
            val cloud = CloudApi(server.url("/"))
            val api = WorkbenchApi(cloud)
            val saved = api.addFeed(token, FeedDraft("私人节目", "https://example.test/feed.xml", FeedKind.PODCAST,
                FeedMode.MANUAL, SummaryLength.MEDIUM, "", "", false))
            assertTrue(saved.enabled)
            val added = server.takeRequest()
            assertEquals("/api/v1/workbench/subscriptions", added.path)
            assertEquals("manual", JSONObject(added.body.readUtf8()).getString("run_mode"))
            api.changeFeed(token, saved.id, FeedAction.CHECK)
            assertEquals("check", JSONObject(server.takeRequest().body.readUtf8()).getString("action"))
            val found = api.feedCandidates(token, saved.id).single()
            assertFalse(found.requested)
            assertEquals("/api/v1/workbench/subscriptions/$id/candidates", server.takeRequest().path)
            assertEquals(1, api.importFeed(token, saved.id, listOf(found.id)))
            assertEquals(candidate, JSONObject(server.takeRequest().body.readUtf8()).getJSONArray("items").getString(0))
            val note = api.feedNotes(token, saved.id).single()
            assertEquals("/api/v1/workbench/subscriptions/$id/items", server.takeRequest().path)
            assertEquals("# 私人小结", cloud.read(token, privateEntry(note.path, note.title), Edition.SUMMARY))
            val read = server.takeRequest()
            assertEquals("/api/v1/private/file", read.requestUrl!!.encodedPath)
            assertEquals(path, read.requestUrl!!.queryParameter("path"))
        }
    }

    @Test
    fun workbenchRelativeLinksRemainMarkdownFilesInsideThePrivateVault() {
        val from = "Spark/会议/主报告.md"
        assertEquals("Spark/会议/日程整理/A + B.md", privateMarkdownPath(from, "日程整理/A%20+%20B.md#摘要"))
        assertEquals("Spark/文字记录.md", privateMarkdownPath(from, "../文字记录.md"))
        assertNull(privateMarkdownPath(from, "../../../其他.md"))
        assertNull(privateMarkdownPath(from, "//external.test/笔记.md"))
        assertNull(privateMarkdownPath(from, "data:text/html,test.md"))
        assertNull(privateMarkdownPath(from, "附件.pdf"))
    }

    @Test
    fun accountSettingsAndReportUseServerModelChoicesWithoutEchoingAStoredKey() = runBlocking {
        MockWebServer().use { server ->
            val settings = """{"openrouter":{"configured":true,"model":"provider/default"},"openai":{"configured":true,"model":""}}"""
            server.reply("""{"enabled":true,"jobs":[],"settings":$settings,"openrouter_models":[{"v":"provider/other","t":"Other"}]}""")
            server.reply(settings)
            server.reply(settings)
            server.reply(job("review"), 202)
            val api = WorkbenchApi(CloudApi(server.url("/")))
            val state = api.reports(token)
            assertEquals("provider/other", state.openRouterModels.single().id)
            assertTrue(state.settings!!.getValue(WorkProvider.OPENAI).configured)
            assertEquals("/api/v1/workbench/reports", server.takeRequest().path)
            api.saveSettings(token, WorkProvider.OPENROUTER, null, false, "provider/default")
            val settingsRequest = server.takeRequest()
            assertEquals("/api/v1/workbench/settings", settingsRequest.path)
            val saved = JSONObject(settingsRequest.body.readUtf8())
            assertEquals("provider/default", saved.getString("model"))
            assertFalse(saved.has("key"))
            api.saveSettings(token, WorkProvider.OPENAI, null, true, null)
            val removed = JSONObject(server.takeRequest().body.readUtf8())
            assertTrue(removed.has("key") && removed.isNull("key"))
            assertFalse(removed.has("model"))

            val note = VaultNote("Spark/笔记/材料.md", "a".repeat(40))
            api.report(token, MaterialReport(ReportKind.REVIEW, "复盘", listOf(note), ReviewType.READING,
                ReportDepth.STANDARD, "", "provider/other", "", true))
            val submitted = JSONObject(server.takeRequest().body.readUtf8())
            assertEquals(note.path, submitted.getJSONArray("sources").getJSONObject(0).getString("path"))
            assertEquals("provider/other", submitted.getJSONObject("report_options").getString("model"))
            assertEquals("", submitted.getString("api_key"))
            assertTrue(submitted.getBoolean("consent"))
        }
    }

    private fun job(kind: String, path: String? = null) = JSONObject().put("id", id).put("title", "测试任务")
        .put("kind", kind).put("status", if (path == null) "queued" else "done").put("path", path).toString()

    private fun MockWebServer.reply(body: String, status: Int = 200) {
        enqueue(MockResponse().setResponseCode(status).setHeader("Content-Type", "application/json").setBody(body))
    }
}
