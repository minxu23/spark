package dev.sparkcloud.android

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext

internal data class FeedDetails(val id: String, val notes: List<FeedNote>, val candidates: List<FeedCandidate>)

internal data class WorkbenchState(
    val panel: WorkPanel = WorkPanel.MEETING,
    val reports: WorkReports? = null,
    val vault: List<VaultNote>? = null,
    val preview: MeetingPreview? = null,
    val feeds: List<PrivateFeed>? = null,
    val feedDetails: FeedDetails? = null,
    val feedWorkspace: FeedWorkspace? = null,
    val notice: String? = null,
)

internal fun privateEntry(path: String, title: String, date: String = "") =
    Entry("", "私有库", title, date, "private-note", path, "private", emptyMap())

internal data class AudioPick(val uri: Uri, val name: String, val size: Long?)

internal suspend fun inspectAudio(context: Context, uri: Uri): AudioPick = withContext(Dispatchers.IO) {
    var name: String? = null
    var size: Long? = null
    context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null)
        ?.use { cursor ->
            if (cursor.moveToFirst()) {
                name = cursor.getString(0)
                if (!cursor.isNull(1)) size = cursor.getLong(1)
            }
        }
    AudioPick(uri, name?.substringAfterLast('/') ?: "录音", size)
}

internal suspend fun <T> withAudioFile(
    context: Context,
    pick: AudioPick,
    maxBytes: Long,
    action: suspend (File) -> T,
): T = withContext(Dispatchers.IO) {
    val temp = File.createTempFile("spark-audio-", ".tmp", context.cacheDir)
    try {
        val input = context.contentResolver.openInputStream(pick.uri)
            ?: throw CloudError(0, "无法读取这份录音，请重新选择。")
        input.use { source ->
            temp.outputStream().use { out ->
                val chunk = ByteArray(64 * 1024)
                var copied = 0L
                while (true) {
                    ensureActive()
                    val count = source.read(chunk)
                    if (count == -1) break
                    copied += count
                    if (copied > maxBytes) throw CloudError(413, "录音超过服务器允许的大小。")
                    out.write(chunk, 0, count)
                }
                if (copied == 0L) throw CloudError(0, "这份录音是空文件。")
            }
        }
        action(temp)
    } finally {
        temp.delete()
    }
}
