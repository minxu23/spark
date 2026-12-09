package dev.sparkcloud.android

import java.io.File
import kotlinx.coroutines.delay
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.asRequestBody
import org.json.JSONArray
import org.json.JSONObject

internal const val DEFAULT_AUDIO_LIMIT = 24_000_000L
internal val DEFAULT_AUDIO_FORMATS = listOf(".flac", ".mp3", ".mp4", ".mpeg", ".mpga", ".m4a", ".ogg", ".wav", ".webm")

internal enum class WorkPanel(val label: String) {
    MEETING("会议整理"), TRANSCRIPTION("转写"), FEEDS("私人订阅"), VAULT("私有库"),
}
internal enum class FeedKind(val id: String, val label: String) {
    PODCAST("podcast", "播客"), TRACK("track", "信息订阅"),
}
internal enum class FeedMode(val id: String, val label: String) {
    MANUAL("manual", "手动选取"), AUTO("auto", "自动导入"), ONCE("once", "仅处理一次"),
}
internal enum class WorkStatus(val id: String, val label: String) {
    QUEUED("queued", "已排队"), RUNNING("running", "处理中"), DONE("done", "已完成"), FAILED("failed", "失败"), UNKNOWN("", "状态未知");

    companion object {
        fun of(id: String) = entries.firstOrNull { it.id == id } ?: UNKNOWN
    }
}
internal data class WorkJob(val id: String, val title: String, val kind: String, val status: WorkStatus, val path: String?, val error: String?)
internal data class TranscriptionQueue(val paused: Boolean, val stopped: Boolean, val limit: Int)
internal enum class QueueAction(val id: String) { PAUSE("pause"), RESUME("resume"), STOP("stop") }
internal data class WorkReports(
    val enabled: Boolean,
    val jobs: List<WorkJob>,
    val audioMax: Long,
    val audioFormats: List<String>,
    val maxLinks: Int,
    val canPreview: Boolean,
    val queue: TranscriptionQueue?,
)
internal data class VaultNote(val path: String, val sha: String) {
    val title: String get() = path.substringAfterLast('/').substringBeforeLast('.')
}
internal enum class MeetingOutput(val id: String, val label: String) {
    TRANSCRIPT("transcript", "文字记录"), SUMMARY("summary", "议题小结"),
    SPEECH("speech", "整理稿"), OVERALL("overall", "大会总结"),
}
internal enum class SummaryLength(val id: String, val label: String) {
    SHORT("short", "简短"), MEDIUM("medium", "中等"), DETAILED("detailed", "详细"),
}
internal enum class SpeechLanguage(val id: String, val label: String) {
    ORIGINAL("original", "原文"), CHINESE("zh", "中文"), BILINGUAL("bilingual", "中外对照"), SEPARATE("separate", "分开保存"),
}
internal enum class Subtitles(val id: String, val label: String) { AUTO("auto", "自动"), CHINESE("zh", "中文"), ENGLISH("en", "英文") }
internal sealed interface MeetingMaterial {
    data class Pasted(val text: String) : MeetingMaterial
    data class Links(val text: String) : MeetingMaterial
    data class Selected(val urls: List<String>) : MeetingMaterial
    data class Note(val document: VaultNote) : MeetingMaterial
}
internal data class MeetingTopic(val url: String, val title: String, val track: String, val speaker: String)
internal data class MeetingPreview(val title: String, val topics: List<MeetingTopic>, val missing: Int, val truncated: Boolean)
internal data class MeetingDraft(
    val title: String,
    val material: MeetingMaterial,
    val outputs: Set<MeetingOutput>,
    val length: SummaryLength,
    val language: SpeechLanguage,
    val subtitles: Subtitles,
    val key: String,
    val consent: Boolean,
)
internal data class PrivateFeed(
    val id: String, val title: String, val host: String, val kind: FeedKind, val mode: FeedMode,
    val enabled: Boolean, val status: WorkStatus, val detail: String?,
)
internal data class FeedDraft(
    val title: String, val url: String, val kind: FeedKind, val mode: FeedMode, val length: SummaryLength,
    val modelKey: String, val audioKey: String, val consent: Boolean,
)
internal data class FeedNote(val path: String, val title: String, val date: String)
internal data class FeedCandidate(val id: String, val title: String, val date: String, val requested: Boolean)
internal enum class FeedAction(val id: String) { CHECK("check"), PAUSE("pause"), RESUME("resume"), REMOVE("remove"), MODE("mode") }

internal class WorkbenchApi(private val cloud: CloudApi) {
    suspend fun reports(token: String): WorkReports {
        val data = cloud.json("workbench/reports", token)
        val formats = data.optJSONArray("audio_formats")
        return WorkReports(
            data.optBoolean("enabled"), data.getJSONArray("jobs").mapObjects(::job),
            data.optLong("audio_max_bytes", DEFAULT_AUDIO_LIMIT),
            if (formats == null) DEFAULT_AUDIO_FORMATS else List(formats.length()) { formats.getString(it) },
            data.optInt("max_links", 6), data.optInt("meeting_preview") > 0,
            data.optJSONObject("transcription_queue")?.let(::queue),
        )
    }

    suspend fun vault(token: String): List<VaultNote> =
        cloud.json("private/tree", token).getJSONArray("files").mapObjects {
            VaultNote(it.getString("path"), it.getString("sha"))
        }.filter { validVaultPath(it.path) && it.path.endsWith(".md", ignoreCase = true) }

    suspend fun preview(token: String, text: String, agenda: String): MeetingPreview {
        val input = JSONObject().put("link_text", text.trim()).put("agenda_url", agenda.trim())
        val id = cloud.json("workbench/meeting-topics", token, "POST", input).getString("id")
        val path = "workbench/meeting-topics/${safeId(id)}"
        repeat(60) {
            delay(1_200)
            val state = cloud.json(path, token)
            when (WorkStatus.of(state.optString("status"))) {
                WorkStatus.DONE -> return meetingPreview(state.getJSONObject("result"))
                WorkStatus.FAILED -> throw CloudError(0, "无法读取议题列表或官网议程，请检查链接。")
                else -> Unit
            }
        }
        throw CloudError(0, "还没有取得议题列表，请稍后重试。")
    }

    suspend fun meeting(token: String, draft: MeetingDraft): WorkJob {
        val body = JSONObject().put("kind", "meeting").put("title", draft.title.trim())
            .put("api_key", draft.key.trim()).put("consent", draft.consent)
            .put("sources", JSONArray())
            .put("meeting_options", JSONObject()
                .put("outputs", JSONArray(draft.outputs.map(MeetingOutput::id)))
                .put("summary_length", draft.length.id).put("speech_language", draft.language.id)
                .put("subtitle", draft.subtitles.id))
        when (val source = draft.material) {
            is MeetingMaterial.Pasted -> body.put("transcript", source.text.trim())
            is MeetingMaterial.Links -> body.put("link_text", source.text.trim())
            is MeetingMaterial.Selected -> body.put("links", JSONArray(source.urls))
            is MeetingMaterial.Note -> body.put("sources", JSONArray().put(
                JSONObject().put("path", source.document.path).put("sha", source.document.sha),
            ))
        }
        return job(cloud.json("workbench/reports", token, "POST", body))
    }

    suspend fun transcribeLink(token: String, title: String, url: String, key: String, consent: Boolean): WorkJob =
        job(cloud.json("workbench/transcription-links", token, "POST", JSONObject()
            .put("title", title.trim()).put("url", url.trim()).put("api_key", key.trim()).put("consent", consent)))

    suspend fun transcribeFile(token: String, title: String, name: String, file: File, key: String, consent: Boolean): WorkJob {
        val multipart = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("title", title.trim()).addFormDataPart("api_key", key.trim())
            .addFormDataPart("consent", consent.toString())
            .addFormDataPart("audio", name, file.asRequestBody("application/octet-stream".toMediaType()))
            .build()
        return job(cloud.json("workbench/transcriptions", token, "POST", upload = multipart))
    }

    suspend fun transcriptionQueue(token: String, action: QueueAction): TranscriptionQueue =
        queue(cloud.json("workbench/transcriptions", token, "PUT", JSONObject().put("action", action.id)))

    suspend fun cancelTranscription(token: String, id: String) {
        cloud.json("workbench/transcriptions/${safeId(id)}", token, "DELETE")
    }

    suspend fun feeds(token: String): List<PrivateFeed> =
        cloud.json("workbench/subscriptions", token).getJSONArray("items").mapObjects(::feed)

    suspend fun addFeed(token: String, draft: FeedDraft): PrivateFeed = feed(
        cloud.json("workbench/subscriptions", token, "POST", JSONObject()
            .put("title", draft.title.trim()).put("url", draft.url.trim()).put("kind", draft.kind.id)
            .put("run_mode", draft.mode.id).put("summary_length", draft.length.id)
            .put("model_key", draft.modelKey.trim()).put("asr_key", draft.audioKey.trim())
            .put("consent", draft.consent)),
    )

    suspend fun changeFeed(token: String, id: String, action: FeedAction, mode: FeedMode? = null): PrivateFeed? {
        val path = "workbench/subscriptions/${safeId(id)}"
        if (action == FeedAction.REMOVE) {
            cloud.json(path, token, "DELETE")
            return null
        }
        val body = JSONObject().put("action", action.id)
        mode?.let { body.put("run_mode", it.id) }
        return feed(cloud.json(path, token, "PUT", body))
    }

    suspend fun feedNotes(token: String, id: String): List<FeedNote> =
        cloud.json("workbench/subscriptions/${safeId(id)}/items", token).getJSONArray("items").mapObjects {
            FeedNote(it.getString("path"), it.getString("title"), it.optString("published"))
        }

    suspend fun feedCandidates(token: String, id: String): List<FeedCandidate> =
        cloud.json("workbench/subscriptions/${safeId(id)}/candidates", token).getJSONArray("items").mapObjects {
            FeedCandidate(it.getString("item_id"), it.getString("title"), it.optString("published"), it.optInt("requested") != 0)
        }

    suspend fun importFeed(token: String, id: String, items: List<String>): Int =
        cloud.json("workbench/subscriptions/${safeId(id)}/candidates", token, "POST",
            JSONObject().put("items", JSONArray(items))).getInt("queued")
}

private val idPattern = Regex("[a-f0-9]{32}")
private fun safeId(id: String): String {
    if (!idPattern.matches(id)) throw CloudError(0, "Spark Cloud 返回了无效的任务编号。")
    return id
}

private fun job(item: JSONObject) = WorkJob(
    item.getString("id"), item.getString("title"), item.getString("kind"), WorkStatus.of(item.optString("status")),
    item.stringOrNull("path"), item.stringOrNull("error"),
)
private fun queue(item: JSONObject) =
    TranscriptionQueue(item.optBoolean("paused"), item.optBoolean("stopped"), item.optInt("max_pending", 1))

private fun feed(item: JSONObject) = PrivateFeed(
    item.getString("id"), item.getString("title"), item.optString("host"),
    FeedKind.entries.firstOrNull { it.id == item.optString("kind") } ?: FeedKind.TRACK,
    FeedMode.entries.firstOrNull { it.id == item.optString("run_mode") } ?: FeedMode.AUTO,
    item.optInt("enabled") != 0, WorkStatus.of(item.optString("status")), item.stringOrNull("detail"),
)
private fun meetingPreview(item: JSONObject) = MeetingPreview(
    item.optString("title"), item.getJSONArray("entries").mapObjects {
        MeetingTopic(it.getString("url"), it.getString("title"), it.optString("track"), it.optString("speaker"))
    }, item.optJSONArray("missing")?.length() ?: 0, item.optBoolean("truncated"),
)

internal fun privateMarkdownPath(from: String, href: String): String? {
    val link = href.substringBefore('#').substringBefore('?')
    val relative = try {
        java.net.URLDecoder.decode(link.replace("+", "%2B"), "UTF-8")
    } catch (_: IllegalArgumentException) {
        return null
    }
    if (relative.startsWith('/') || relative.contains(':') || !relative.endsWith(".md", ignoreCase = true)) return null
    val parts = from.split('/').dropLast(1).toMutableList()
    for (part in relative.split('/')) {
        when (part) {
            "" -> return null
            "." -> Unit
            ".." -> if (parts.isEmpty()) return null else parts.removeAt(parts.lastIndex)
            else -> parts.add(part)
        }
    }
    return parts.joinToString("/").takeIf(::validVaultPath)
}
