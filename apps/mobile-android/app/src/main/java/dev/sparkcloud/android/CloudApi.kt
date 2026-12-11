package dev.sparkcloud.android

import java.io.IOException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okio.Buffer
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.util.concurrent.TimeUnit

internal const val SERVER = "https://spark.spark-cloud.dev"

internal enum class Category(val label: String) {
    ALL("全部"), PODCAST("播客"), TRACK("信息"), MEETINGS("会议"), PAPERS("论文"), OTHER("其他");

    companion object {
        fun of(kind: String): Category = when (kind) {
            "podcast", "episode" -> PODCAST
            "track", "article" -> TRACK
            "meetings", "meeting" -> MEETINGS
            "papers", "paper" -> PAPERS
            else -> OTHER
        }
    }
}

internal data class Account(val email: String, val nickname: String?)
internal class Session(val token: String, val account: Account)
internal data class Subscription(
    val id: String,
    val name: String,
    val category: Category,
    val description: String,
    val following: Boolean,
    val removed: Boolean,
)

internal enum class Edition(val label: String, val field: String, val folder: String) {
    SUMMARY("小结", "note", "notes"),
    SCRIPT("整理稿", "speech", "speech"),
    TRANSCRIPT("文字记录", "transcript", "transcripts"),
}

internal data class Entry(
    val subscriptionId: String,
    val subscriptionName: String,
    val title: String,
    val date: String,
    val kind: String,
    val path: String,
    val scope: String,
    val editions: Map<Edition, String>,
) {
    val isPodcast: Boolean get() = kind == "episode" || kind == "podcast"

    val initialEdition: Edition
        get() = editions.entries.firstOrNull { it.value == path }?.key
            ?: Edition.entries.firstOrNull { it.folder == path.split('/').dropLast(1).lastOrNull() }
            ?: Edition.SUMMARY

    fun withLinkedEditions(markdown: String): Entry {
        val parts = path.split('/')
        if (!isPodcast || parts.size < 5 || parts[parts.lastIndex - 1] !in editionFolders) return this
        val showFolder = parts.dropLast(2).joinToString("/")
        val discovered = episodeLink.findAll(markdown).mapNotNull { match ->
            val relative = match.groupValues[1]
            val directory = relative.substringBefore('/')
            val edition = Edition.entries.firstOrNull { it.folder == directory } ?: return@mapNotNull null
            val file = "$showFolder/$relative"
            if (validVaultPath(file)) edition to file else null
        }.toMap()
        return copy(editions = discovered + editions)
    }

    fun candidates(edition: Edition): List<String> {
        val base = path.substringBeforeLast('/', "").substringBeforeLast('/', "")
        val parts = path.split('/')
        val name = parts.last()
        val matched = episodeFileName.matchEntire(name)
        val date = matched?.groupValues?.get(1)
        val title = matched?.groupValues?.get(2)
        return buildList {
            editions[edition]?.let(::add)
            if (edition == initialEdition) add(path)
            if (isPodcast && date != null && title != null && parts.size >= 5 &&
                parts[parts.lastIndex - 1] in editionFolders
            ) {
                val directory = "$base/${edition.folder}"
                add("$directory/$name")
                add("$directory/${date}_$title")
                add("$directory/$date $title")
            }
        }.distinct().filter(::validVaultPath)
    }
}

private val editionFolders = Edition.entries.map(Edition::folder).toSet()
private val episodeLink = Regex("""\[(?:整理稿|(?:完整|原始)?文字记录|(?:单集)?小结)]\(<\.\./((?:speech|transcripts|notes)/[^<>/\r\n]+\.md)>\)""")
private val episodeFileName = Regex("""(\d{8})[ _](.+\.md)""", RegexOption.IGNORE_CASE)
private val windowsDrive = Regex("""^[A-Za-z]:""")

internal fun validVaultPath(path: String): Boolean =
    path.length in 1..2048 && !path.contains('\\') && !path.startsWith('~') &&
        !windowsDrive.containsMatchIn(path) && path.none { it.code < 32 || it.code == 127 } &&
        path.split('/').all { it.isNotEmpty() && !it.startsWith('.') }

internal data class LatestPage(val items: List<Entry>, val nextBefore: String?)
internal class CloudError(val status: Int, message: String) : IOException(message)

internal class CloudApi(private val base: HttpUrl = SERVER.toHttpUrl()) {
    private val client = OkHttpClient.Builder()
        .followRedirects(false)
        .followSslRedirects(false)
        .retryOnConnectionFailure(false)
        .writeTimeout(30, TimeUnit.SECONDS)
        .callTimeout(30, TimeUnit.SECONDS)
        .build()

    suspend fun signIn(email: String, password: String): Session {
        val data = json(
            "auth/login", method = "POST",
            body = JSONObject().put("email", email).put("password", password)
                .put("device_name", "Spark Android"),
        )
        val account = data.getJSONObject("account")
        return Session(data.getString("token"), Account(account.getString("email"), account.stringOrNull("nickname")))
    }

    suspend fun signOut(token: String) {
        request("auth/logout", token, method = "POST")
    }

    suspend fun catalog(token: String): List<Subscription> =
        json("catalog", token).getJSONArray("subscriptions").mapObjects { item ->
            Subscription(
                item.getString("id"), item.getString("name"), Category.of(item.optString("kind")),
                item.stringOrNull("description").orEmpty(), item.optBoolean("following"), item.optBoolean("removed"),
            )
        }

    suspend fun setFollowing(token: String, id: String, follow: Boolean) {
        request("follows", token, method = if (follow) "PUT" else "DELETE", segment = id)
    }

    suspend fun latest(token: String, before: String? = null): LatestPage {
        val result = json("latest", token, query = buildMap {
            put("limit", "50")
            before?.let { put("before", it) }
        })
        val entries = result.getJSONArray("items").mapObjects { item ->
            val rawFiles = item.optJSONObject("episode_files")
            val paths = buildMap {
                for (edition in Edition.entries) {
                    rawFiles?.stringOrNull(edition.field)?.takeIf(::validVaultPath)?.let { put(edition, it) }
                }
            }
            Entry(
                item.optString("sub_id"), item.optString("sub_name"), item.getString("title"),
                item.optString("date"), item.optString("kind"), item.getString("path"),
                item.optString("scope", "public"), paths,
            )
        }
        return LatestPage(entries, result.stringOrNull("next_before"))
    }

    suspend fun read(token: String, entry: Entry, edition: Edition): String? {
        val endpoint = when (entry.scope) {
            "public" -> "public/file"
            "private" -> "private/file"
            else -> throw CloudError(0, "不支持这个文件的存储位置。")
        }
        val candidates = if (entry.isPodcast) entry.candidates(edition) else listOf(entry.path).filter(::validVaultPath)
        for (path in candidates) {
            try {
                return request(endpoint, token, query = mapOf("path" to path))
            } catch (error: CloudError) {
                if (error.status != 404) throw error
            }
        }
        return null
    }

    suspend fun readingFlags(token: String, entry: Entry): ReadingFlags? = try {
        json("reading/flags", token, query = mapOf("scope" to entry.scope, "path" to entry.path)).toFlags()
    } catch (error: CloudError) {
        if (error.status != 404) throw error
        null
    }

    suspend fun savedNotes(token: String, flag: ReadingFlag): List<SavedNote>? = try {
        json("reading/flags", token, query = mapOf("flag" to flag.wireName))
            .getJSONArray("entries").mapObjects {
                SavedNote(it.getString("scope"), it.getString("path"), it.optString("title"))
            }.filter { it.scope in setOf("public", "private") && validVaultPath(it.path) &&
                it.path.endsWith(".md", ignoreCase = true) }
    } catch (error: CloudError) {
        if (error.status != 404) throw error
        null
    }

    suspend fun setReadingFlag(token: String, entry: Entry, flag: ReadingFlag, enabled: Boolean): ReadingFlags {
        val body = JSONObject().put("scope", entry.scope).put("path", entry.path)
            .put("title", entry.title.take(200)).put("flag", flag.wireName).put("enabled", enabled)
        return json("reading/flags", token, "PUT", body).toFlags()
    }

    suspend fun json(
        path: String, token: String? = null, method: String = "GET",
        body: JSONObject? = null, query: Map<String, String> = emptyMap(),
        upload: RequestBody? = null,
    ): JSONObject = try {
        JSONObject(request(path, token, method, body, query, upload = upload))
    } catch (_: JSONException) {
        throw CloudError(0, "Spark Cloud 返回了无法识别的数据。")
    }

    private suspend fun request(
        path: String, token: String?, method: String = "GET", body: JSONObject? = null,
        query: Map<String, String> = emptyMap(), segment: String? = null, upload: RequestBody? = null,
        ifMatch: String? = null,
    ): String = withContext(Dispatchers.IO) {
        val url = base.newBuilder().addPathSegments("api/v1/$path").apply {
            segment?.let(::addPathSegment)
            query.forEach { (name, value) -> addQueryParameter(name, value) }
        }.build()
        val jsonBytes = body?.toString()?.toByteArray(Charsets.UTF_8)
        if ((jsonBytes?.size ?: 0) > 64 * 1024) throw CloudError(413, "提交的文字太长，请缩短后重试。")
        val payload = upload ?: when (method) {
            "POST", "PUT" -> (jsonBytes ?: byteArrayOf()).toRequestBody("application/json".toMediaType())
            else -> null
        }
        val request = Request.Builder().url(url).method(method, payload).apply {
            token?.let { header("Authorization", "Bearer $it") }
            ifMatch?.let { header("If-Match", "\"$it\"") }
        }.build()
        val call = client.newCall(request)
        if (upload != null) call.timeout().timeout(330, TimeUnit.SECONDS)
        call.execute().use { response ->
            val limit = if (response.isSuccessful) 8L * 1024 * 1024 else 64L * 1024
            val buffer = Buffer()
            val source = response.body?.source()
            if (source != null) {
                var remaining = limit + 1
                while (remaining > 0) {
                    val count = source.read(buffer, minOf(remaining, 16_384))
                    if (count == -1L) break
                    remaining -= count
                }
            }
            if (!response.isSuccessful) {
                val data = runCatching { JSONObject(buffer.readUtf8()) }.getOrNull()
                val message = data?.optJSONObject("error")?.stringOrNull("message")
                    ?: data?.stringOrNull("message")
                    ?: when (response.code) {
                        401 -> "请登录 Spark Cloud。"
                        429 -> "请求太频繁，请稍后再试。"
                        else -> "Spark Cloud 请求失败（HTTP ${response.code}）。"
                    }
                throw CloudError(response.code, message)
            }
            if (buffer.size > limit) throw CloudError(0, "文件太大，暂时无法在手机上打开。")
            buffer.readUtf8()
        }
    }
}

internal fun JSONObject.stringOrNull(key: String): String? = (opt(key) as? String)?.takeIf(String::isNotEmpty)
internal inline fun <T> JSONArray.mapObjects(transform: (JSONObject) -> T): List<T> =
    List(length()) { transform(getJSONObject(it)) }

private fun JSONObject.toFlags() = ReadingFlags(getBoolean("starred"), getBoolean("later"))
