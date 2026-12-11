package dev.sparkcloud.android

import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CloudApiTest {
    private val folder = "Spark/播客/硬地骇客"
    private val path = "$folder/notes/20261208 一期节目.md"
    private val entry = Entry("show", "硬地骇客", "一期节目", "2026-12-08", "episode", path, "public", emptyMap())

    @Test
    fun signInFollowAndReadAllThreeEditions() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(json("""{"token":"test-session","account":{"email":"tester@example.test","nickname":null}}"""))
            server.enqueue(json("""{"subscriptions":[{"id":"show","name":"硬地骇客","kind":"podcast","following":false},{"id":"x","name":"新类型","kind":"future"}]}"""))
            server.enqueue(json("""{"sub_id":"show","following":true}"""))
            server.enqueue(json("""{"items":[{"sub_id":"show","kind":"episode","title":"一期节目","path":"$path","episode_files":{"note":"$path","speech":"$folder/speech/custom.md","transcript":"$folder/transcripts/custom.md"}}],"next_before":"opaque-token"}"""))
            server.enqueue(MockResponse().setBody("# 小结"))
            server.enqueue(MockResponse().setBody("# 整理稿"))
            server.enqueue(MockResponse().setBody("# 文字记录"))
            server.enqueue(json("""{"ok":true}"""))

            val api = CloudApi(server.url("/"))
            val session = api.signIn("tester@example.test", "test-password")
            val login = server.takeRequest()
            assertEquals("/api/v1/auth/login", login.path)
            assertNull(login.getHeader("Authorization"))
            assertEquals("Spark Android", JSONObject(login.body.readUtf8()).getString("device_name"))
            assertEquals("tester@example.test", session.account.email)

            val subscriptions = api.catalog(session.token)
            assertEquals("Bearer test-session", server.takeRequest().getHeader("Authorization"))
            assertEquals(listOf(Category.PODCAST, Category.OTHER), subscriptions.map { it.category })
            assertFalse(subscriptions.first().following)
            api.setFollowing(session.token, subscriptions.first().id, true)
            val follow = server.takeRequest()
            assertEquals("PUT", follow.method)
            assertEquals("/api/v1/follows/show", follow.path)

            val page = api.latest(session.token, "prior+cursor")
            assertEquals("prior+cursor", server.takeRequest().requestUrl!!.queryParameter("before"))
            assertEquals("opaque-token", page.nextBefore)
            val episode = page.items.single()
            val editionPaths = listOf(path, "$folder/speech/custom.md", "$folder/transcripts/custom.md")
            for ((index, edition) in Edition.entries.withIndex()) {
                assertEquals("# ${edition.label}", api.read(session.token, episode, edition))
                val file = server.takeRequest()
                assertEquals("/api/v1/public/file", file.requestUrl!!.encodedPath)
                assertEquals(editionPaths[index], file.requestUrl!!.queryParameter("path"))
            }
            api.signOut(session.token)
            assertEquals("/api/v1/auth/logout", server.takeRequest().path)
        }
    }

    @Test
    fun legacyPodcastFindsCompanionWithUnderscoreAndShowsMissingEdition() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(404))
            server.enqueue(MockResponse().setBody("# 旧版整理稿"))
            server.enqueue(MockResponse().setResponseCode(404))
            server.enqueue(MockResponse().setResponseCode(404))
            val api = CloudApi(server.url("/"))
            assertEquals("# 旧版整理稿", api.read("token", entry, Edition.SCRIPT))
            assertEquals("$folder/speech/20261208 一期节目.md", server.takeRequest().requestUrl!!.queryParameter("path"))
            assertEquals("$folder/speech/20261208_一期节目.md", server.takeRequest().requestUrl!!.queryParameter("path"))
            assertNull(api.read("token", entry, Edition.TRANSCRIPT))
        }
    }

    @Test
    fun malformedEditionPathsAreRejectedAndAuthFailureIsNotTreatedAsMissing() = runBlocking {
        val unsafe = entry.copy(editions = mapOf(Edition.SCRIPT to "../outside.md"))
        assertTrue(unsafe.candidates(Edition.SCRIPT).all { it.startsWith("$folder/speech/") })
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(401))
            val error = runCatching { CloudApi(server.url("/")).read("token", unsafe, Edition.SCRIPT) }.exceptionOrNull()
            assertEquals(401, (error as CloudError).status)
            assertEquals(1, server.requestCount)
        }
    }

    @Test
    fun generatedMarkdownLinksResolveExactCompanionNamesWithinTheSameShow() {
        val markdown = "[整理稿](<../speech/存档稿.md>) · [完整文字记录](<../transcripts/存档文字.md>)"
        val enriched = entry.withLinkedEditions(markdown)
        assertEquals("$folder/speech/存档稿.md", enriched.candidates(Edition.SCRIPT).first())
        assertEquals("$folder/transcripts/存档文字.md", enriched.candidates(Edition.TRANSCRIPT).first())
        assertEquals(entry, entry.withLinkedEditions("[整理稿](<../../别的节目/speech/存档稿.md>)"))
    }

    private fun json(body: String) = MockResponse().setHeader("Content-Type", "application/json").setBody(body)
}
