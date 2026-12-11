package dev.sparkcloud.android

internal enum class ReadingFlag(val wireName: String, val label: String) {
    STARRED("starred", "星标"),
    LATER("later", "稍后再读"),
}

internal data class ReadingFlags(val starred: Boolean, val later: Boolean) {
    operator fun get(flag: ReadingFlag): Boolean = when (flag) {
        ReadingFlag.STARRED -> starred
        ReadingFlag.LATER -> later
    }
}

internal data class SavedNote(val scope: String, val path: String, val title: String) {
    fun toEntry(known: List<Entry>): Entry {
        known.firstOrNull { it.scope == scope && it.path == path }?.let { return it }
        val parts = path.split('/')
        val isEpisode = parts.size >= 5 && parts.take(2) == listOf("Spark", "播客") &&
            Edition.entries.any { it.folder == parts[parts.lastIndex - 1] }
        val label = title.ifBlank { path.substringAfterLast('/').substringBeforeLast('.') }
        return Entry("", "", label, "", if (isEpisode) "episode" else "article", path, scope, emptyMap())
    }
}

private val metadataBlock = Regex("""^\uFEFF?---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)""")
private val metadataField = Regex("""^[\p{L}_][\p{L}\p{M}\p{N}_-]*:(?:[ \t]|$)""")
private val metadataContinuation = Regex("""^(?:[ \t]|-[ \t]|$)""")

internal fun markdownBody(raw: String): String {
    val header = metadataBlock.find(raw) ?: return raw
    val lines = header.groupValues[1].lines()
    if (!metadataField.containsMatchIn(lines.first()) ||
        !lines.drop(1).all { metadataField.containsMatchIn(it) || metadataContinuation.containsMatchIn(it) }
    ) return raw
    return raw.substring(header.range.last + 1)
}

private val episodeEditionLink =
    Regex("""\[(?:整理稿|英文稿|完整文字记录|文字记录)]\((?:<\.\./[^<>]+>|\.\./[^)]+)\)""")
private val episodeSourceLink = Regex("""\[原链接]\(https?://[^\s)]+\)""")

internal fun readerMarkdown(raw: String, entry: Entry): String {
    val markdown = markdownBody(raw)
    val trimmed = markdown.trimStart('\r', '\n')
    val first = trimmed.substringBefore('\n').trimEnd()
    val body = if (first == "# " + entry.title.trim()) trimmed.substringAfter('\n', "").trimStart('\r', '\n')
        else markdown
    if (!entry.isPodcast || entry.scope != "public") return body

    val lines = body.trimEnd().lines()
    val links = lines.last().split(" · ").map(String::trim)
    if (links.none(episodeEditionLink::matches) ||
        links.any { !episodeEditionLink.matches(it) && !episodeSourceLink.matches(it) }
    ) return body
    val before = lines.dropLast(1).dropLastWhile(String::isBlank)
    if (before.lastOrNull()?.trim() != "---") return body
    val source = links.firstOrNull(episodeSourceLink::matches)
    return if (source == null) before.dropLast(1).joinToString("\n").trimEnd()
        else (before + "" + source).joinToString("\n")
}
