@file:OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class)

package dev.sparkcloud.android

import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedCard
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch
import kotlinx.coroutines.delay

@Composable
internal fun WorkbenchScreen(state: WorkbenchState, busy: Boolean, model: SparkViewModel) {
    val savedPanels = rememberSaveableStateHolder()
    val reports = state.reports
    val activeWork = reports?.jobs.orEmpty().any { job ->
        job.status == WorkStatus.RUNNING || (job.status == WorkStatus.QUEUED
            && (job.kind != "transcribe" || reports?.queue?.paused != true))
    }
    LaunchedEffect(activeWork) {
        if (activeWork) {
            while (true) {
                delay(3000)
                model.pollWorkbenchJobs()
            }
        }
    }
    Column(Modifier.fillMaxSize().imePadding()) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 4.dp)) {
            Options(WorkPanel.entries, state.panel, WorkPanel::label, !busy, model::workPanel)
            state.notice?.let { Text(it, color = MaterialTheme.colorScheme.primary, modifier = Modifier.padding(vertical = 6.dp)) }
        }
        if (state.panel == WorkPanel.VAULT) {
            VaultPanel(state.vault, busy, model)
        } else {
            savedPanels.SaveableStateProvider(state.panel.name) {
                Column(
                    Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 12.dp),
                    verticalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    if (reports?.enabled == false) Text("这台服务器暂未启用云端工作台。")
                    val enabled = !busy && reports?.enabled == true
                    when (state.panel) {
                        WorkPanel.MEETING -> MeetingPanel(state, model, enabled)
                        WorkPanel.TRANSCRIPTION -> TranscriptionPanel(reports, model, enabled)
                        WorkPanel.PODCAST -> FeedPanel(FeedKind.PODCAST, state, model, enabled, busy)
                        WorkPanel.TRACK -> FeedPanel(FeedKind.TRACK, state, model, enabled, busy)
                        WorkPanel.INSIGHT -> ReportPanel(ReportKind.INSIGHT, state, model, enabled)
                        WorkPanel.REVIEW -> ReportPanel(ReportKind.REVIEW, state, model, enabled)
                        WorkPanel.SETTINGS -> SettingsPanel(reports, model, enabled)
                        WorkPanel.VAULT -> Unit
                    }
                }
            }
        }
    }
}

private enum class MeetingInput(val label: String) { LINK("会议链接"), TEXT("粘贴记录"), VAULT("私有库笔记") }

@Composable
private fun MeetingPanel(state: WorkbenchState, model: SparkViewModel, enabled: Boolean) {
    var input by rememberSaveable { mutableStateOf(MeetingInput.LINK) }
    var title by rememberSaveable { mutableStateOf("") }
    var links by rememberSaveable { mutableStateOf("") }
    var agenda by rememberSaveable { mutableStateOf("") }
    var transcript by rememberSaveable { mutableStateOf("") }
    var selectedFile by remember { mutableStateOf<VaultNote?>(null) }
    var vaultQuery by remember { mutableStateOf("") }
    var selectedOutputs by remember { mutableStateOf(MeetingOutput.entries.toSet()) }
    var length by remember { mutableStateOf(SummaryLength.MEDIUM) }
    var language by rememberSaveable { mutableStateOf(SpeechLanguage.BILINGUAL) }
    var subtitles by remember { mutableStateOf(Subtitles.AUTO) }
    var selectedModel by rememberSaveable { mutableStateOf("") }
    var apiKey by remember { mutableStateOf("") }
    var consent by remember { mutableStateOf(false) }
    val preview = state.preview.takeIf { links.isNotBlank() }
    val maxLinks = state.reports?.maxLinks ?: 6
    var track by remember(preview) { mutableStateOf("") }
    var selectedTopics by remember(preview) { mutableStateOf(preview?.topics.orEmpty().take(maxLinks).map(MeetingTopic::url).toSet()) }

    Heading("会议整理")
    Text("提交云端处理，生成的文件保存在你的私有库。")
    WorkField(title, { title = it }, "会议标题", enabled)
    Options(MeetingInput.entries, input, MeetingInput::label, enabled) {
        input = it
        if (it == MeetingInput.VAULT && state.vault == null) model.loadMeetingSources()
    }
    when (input) {
        MeetingInput.LINK -> {
            WorkField(links, { links = it; model.clearMeetingPreview() }, "会议网址或含链接的文字", enabled, multiline = true)
            WorkField(agenda, { agenda = it; model.clearMeetingPreview() }, "官网议程网址（可选）", enabled, type = KeyboardType.Uri)
            if (state.reports?.canPreview == true) {
                TextButton(enabled = enabled && links.isNotBlank(), onClick = { model.meetingPreview(links, agenda) }) {
                    Text("获取议题列表")
                }
            }
            if (preview != null) {
                if (preview.title.isNotBlank()) Text(preview.title, style = MaterialTheme.typography.titleMedium)
                if (preview.missing > 0 || preview.truncated) Text("部分议题未能读取。")
                if (preview.topics.isEmpty()) Text("未找到可处理的议题，请调整链接后重试。")
                val tracks = preview.topics.map(MeetingTopic::track).filter(String::isNotBlank).distinct()
                if (tracks.isNotEmpty()) {
                    Options(listOf("") + tracks, track, { it.ifBlank { "全部专题" } }, enabled) { track = it }
                }
                val visible = preview.topics.filter { track.isBlank() || it.track == track }
                Text("已选 ${selectedTopics.size} / $maxLinks 个议题")
                for (topic in visible) {
                    val label = listOf(topic.title, topic.track, topic.speaker).filter(String::isNotBlank).joinToString(" · ")
                    Choice(label, topic.url in selectedTopics, enabled && (topic.url in selectedTopics || selectedTopics.size < maxLinks)) {
                        selectedTopics = if (it) selectedTopics + topic.url else selectedTopics - topic.url
                    }
                }
                if (preview.topics.isNotEmpty()) Text("已选 ${selectedTopics.size} 项，最多 $maxLinks 项")
            }
        }
        MeetingInput.TEXT -> WorkField(transcript, { transcript = it }, "会议文字记录（最多 18,000 字）", enabled, multiline = true)
        MeetingInput.VAULT -> {
            WorkField(vaultQuery, { vaultQuery = it }, "搜索私有库笔记", enabled)
            if (selectedFile != null) Text("已选 ${selectedFile?.path}")
            val notes = state.vault.orEmpty().filter { it.path.contains(vaultQuery.trim(), ignoreCase = true) }
            if (notes.isEmpty()) Text("没有找到可选的 Markdown 笔记。")
            for (note in notes.take(12)) {
                Choice(note.path, note == selectedFile, enabled) { selectedFile = if (it) note else null }
            }
            if (notes.size > 12) Text("输入文件名可查找更多笔记。")
            TextButton(onClick = model::loadMeetingSources, enabled = enabled) { Text("刷新可选笔记") }
        }
    }

    SectionHeading("生成内容")
    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        for (output in MeetingOutput.entries) {
            SparkChip(output.label, output in selectedOutputs, enabled = enabled, onClick = {
                selectedOutputs = if (output in selectedOutputs) selectedOutputs - output else selectedOutputs + output
            })
        }
    }
    if (input == MeetingInput.LINK) {
        Text("字幕语言")
        Options(Subtitles.entries, subtitles, Subtitles::label, enabled) { subtitles = it }
    }
    if (MeetingOutput.SUMMARY in selectedOutputs || MeetingOutput.OVERALL in selectedOutputs) {
        Text("小结篇幅")
        Options(SummaryLength.entries, length, SummaryLength::label, enabled) { length = it }
    }
    if (MeetingOutput.SPEECH in selectedOutputs) {
        Text("整理稿语言")
        Options(SpeechLanguage.entries, language, SpeechLanguage::label, enabled) { language = it }
    }
    val needsKey = selectedOutputs.any { it != MeetingOutput.TRANSCRIPT }
    val defaults = state.reports?.settings?.get(WorkProvider.OPENROUTER)
    val configured = defaults?.configured == true
    val modelOptions = state.reports?.openRouterModels.orEmpty()
    if (needsKey) {
        if (modelOptions.isNotEmpty()) {
            ModelField(modelOptions, selectedModel, modelFallback(defaults?.model), enabled) { selectedModel = it }
        }
        WorkField(apiKey, { apiKey = it }, providerKeyLabel(WorkProvider.OPENROUTER, configured), enabled, secret = true)
        Choice("我同意将本次材料交给 OpenRouter 处理。", consent, enabled) { consent = it }
    }

    val material = when (input) {
        MeetingInput.LINK -> when {
            preview != null && selectedTopics.isNotEmpty() -> MeetingMaterial.Selected(preview.topics.map(MeetingTopic::url).filter { it in selectedTopics })
            preview == null && agenda.isBlank() && links.isNotBlank() && links.length <= 18_000 -> MeetingMaterial.Links(links)
            else -> null
        }
        MeetingInput.TEXT -> transcript.takeIf { it.isNotBlank() && it.length <= 18_000 }?.let { MeetingMaterial.Pasted(it) }
        MeetingInput.VAULT -> selectedFile?.let { MeetingMaterial.Note(it) }
    }
    Button(
        enabled = enabled && validTitle(title) && material != null && selectedOutputs.isNotEmpty() &&
            (!needsKey || ((configured || apiKey.isNotBlank()) && consent)),
        onClick = {
            if (material != null) {
                model.createMeeting(MeetingDraft(title, material, selectedOutputs, length, language, subtitles,
                    if (needsKey) apiKey else "", needsKey && consent,
                    if (needsKey && modelOptions.isNotEmpty()) selectedModel else ""))
                apiKey = ""
                consent = false
            }
        },
    ) { Text("提交会议整理") }
    JobList(state.reports?.jobs.orEmpty().filter { it.kind == "meeting" }, false, enabled, model)
}

private enum class AudioView(val label: String) { ALL("全部"), QUEUE("队列"), HISTORY("转写历史") }

@Composable
private fun TranscriptionPanel(reports: WorkReports?, model: SparkViewModel, enabled: Boolean) {
    var fromFile by remember { mutableStateOf(true) }
    var title by remember { mutableStateOf("") }
    var url by remember { mutableStateOf("") }
    var apiKey by remember { mutableStateOf("") }
    var consent by remember { mutableStateOf(false) }
    var recordings by remember { mutableStateOf(emptyList<AudioPick>()) }
    var view by rememberSaveable { mutableStateOf(AudioView.ALL) }
    var pickError by remember { mutableStateOf<String?>(null) }
    var picking by remember { mutableStateOf(false) }
    var stopConfirm by remember { mutableStateOf(false) }
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val maxBytes = reports?.audioMax ?: DEFAULT_AUDIO_LIMIT
    val formats = reports?.audioFormats ?: DEFAULT_AUDIO_FORMATS
    val launcher = rememberLauncherForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (uris.isNotEmpty()) {
            scope.launch {
                picking = true
                try {
                    recordings = uris.distinct().map { inspectAudio(context, it) }
                    pickError = null
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Exception) {
                    recordings = emptyList()
                    pickError = "无法读取所选文件，请重新选择。"
                } finally {
                    picking = false
                }
            }
        }
    }
    val jobs = reports?.jobs.orEmpty().filter { it.kind == "transcribe" }
    val pending = jobs.count { it.status == WorkStatus.QUEUED || it.status == WorkStatus.RUNNING }
    val queue = reports?.queue
    val available = ((queue?.limit ?: 1) - pending).coerceAtLeast(0)
    val full = available == 0

    Heading("转写队列")
    if (queue != null) {
        val status = when {
            queue.stopped -> "已停止，待转写项目保留"
            queue.paused -> "已暂停，当前任务完成后不再领取新任务"
            else -> "队列运行中"
        }
        Text("$status · 待处理 $pending / ${queue.limit}")
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TextButton(enabled = enabled, onClick = { model.queue(if (queue.paused) QueueAction.RESUME else QueueAction.PAUSE) }) {
                Text(if (queue.paused) "续跑" else "暂停")
            }
            TextButton(enabled = enabled && !queue.stopped && pending > 0, onClick = { stopConfirm = true }) { Text("停止这一批") }
        }
    }
    if (stopConfirm) {
        Confirm("停止批次？", "当前任务完成后停止，排队中的录音会保留。", { stopConfirm = false }) {
            stopConfirm = false
            model.queue(QueueAction.STOP)
        }
    }
    Options(listOf(true, false), fromFile, { if (it) "上传录音" else "录音链接" }, enabled) { fromFile = it }
    val multiple = fromFile && recordings.size > 1
    if (!multiple) WorkField(title, { title = it }, if (fromFile) "标题（可选）" else "标题", enabled)
    val filesValid = recordings.isNotEmpty() && recordings.all { file ->
        formats.any { file.name.endsWith(it, ignoreCase = true) } && (file.size == null || file.size in 1..maxBytes)
    }
    if (fromFile) {
        TextButton(enabled = enabled && !picking, onClick = { launcher.launch(arrayOf("audio/*", "video/*", "application/octet-stream")) }) {
            Text(if (picking) "正在读取文件…" else if (recordings.isEmpty()) "选择手机里的录音" else "更换录音")
        }
        val mib = 1024L * 1024
        val maxSize = if (maxBytes % mib == 0L) "${maxBytes / mib} MiB" else "${maxBytes / 1_000_000} MB"
        Text("每个文件最多 $maxSize。支持 ${formats.joinToString("、")}")
        for (file in recordings) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(file.name, modifier = Modifier.weight(1f))
                TextButton(enabled = enabled, onClick = { recordings = recordings - file }) { Text("移出") }
            }
        }
        if (recordings.isNotEmpty() && !filesValid) {
            Text("所选文件的格式或大小不符合要求。", color = MaterialTheme.colorScheme.error)
        }
        if (recordings.size > available) {
            Text("队列还能接收 $available 个文件。", color = MaterialTheme.colorScheme.error)
        }
        pickError?.let { Text(it, color = MaterialTheme.colorScheme.error) }
    } else {
        WorkField(url, { url = it }, "音视频文件的 HTTPS 直链", enabled, type = KeyboardType.Uri)
    }
    val configured = reports?.settings?.get(WorkProvider.OPENAI)?.configured == true
    WorkField(apiKey, { apiKey = it }, providerKeyLabel(WorkProvider.OPENAI, configured), enabled, secret = true)
    Choice("我同意将所选录音交给 OpenAI 转写。文字记录保存在我的私有库。", consent, enabled) { consent = it }
    Button(
        enabled = enabled && !full && !picking && (configured || apiKey.isNotBlank()) && consent &&
            (if (fromFile) filesValid && recordings.size <= available && (multiple || title.isBlank() || validTitle(title))
             else validTitle(title) && https(url)),
        onClick = {
            if (fromFile) {
                model.transcribeAudio(context.applicationContext, title.takeUnless { multiple }.orEmpty(),
                    recordings, apiKey, consent) { file -> recordings = recordings - file }
            } else model.transcribeLink(title, url, apiKey, consent)
            apiKey = ""
            consent = false
        },
    ) { Text(if (full) "转写队列已满" else "加入转写队列") }
    Options(AudioView.entries, view, AudioView::label, true) { view = it }
    val visible = jobs.filter { job ->
        val inQueue = job.status == WorkStatus.QUEUED || job.status == WorkStatus.RUNNING
        view == AudioView.ALL || (view == AudioView.QUEUE) == inQueue
    }
    JobList(visible, true, enabled, model)
}

private enum class FeedView(val label: String) { INBOX("新内容"), FIND("找内容"), MANAGE("订阅管理"), ONCE("临时链接") }

@Composable
private fun FeedPanel(kind: FeedKind, state: WorkbenchState, model: SparkViewModel, enabled: Boolean, busy: Boolean) {
    var view by rememberSaveable { mutableStateOf(FeedView.INBOX) }
    var adding by rememberSaveable { mutableStateOf(false) }
    var removing by remember { mutableStateOf<PrivateFeed?>(null) }
    Heading(if (kind == FeedKind.PODCAST) "播客订阅" else "信息订阅")
    Options(FeedView.entries, view, {
        if (it == FeedView.INBOX && kind == FeedKind.PODCAST) "新单集" else it.label
    }, !busy) { view = it }
    when (view) {
        FeedView.INBOX -> {
            val canCheck = state.feeds.orEmpty().any { it.kind == kind && it.enabled && it.mode != FeedMode.ONCE }
            TextButton(enabled = enabled && canCheck, onClick = { model.checkSubscriptions(kind) }) { Text("检查订阅") }
            FeedInbox(kind, state.feedWorkspace?.takeIf { it.kind == kind }?.pending.orEmpty(), model, enabled)
            return
        }
        FeedView.FIND -> {
            FeedLibrary(state.feedWorkspace?.takeIf { it.kind == kind }?.notes.orEmpty(), model, !busy)
            return
        }
        FeedView.ONCE -> {
            FeedForm(kind, model, enabled, once = true)
            return
        }
        FeedView.MANAGE -> Unit
    }
    val details = state.feedDetails
    val selected = state.feeds.orEmpty().firstOrNull { it.id == details?.id && it.kind == kind }
    if (details != null && selected != null) {
        FeedDetailPanel(selected, details, model, enabled)
        return
    }
    Text("处理完成的笔记保存在你的私有库。")
    TextButton(enabled = enabled, onClick = { adding = !adding }) { Text(if (adding) "收起表单" else "添加订阅") }
    if (adding) FeedForm(kind, model, enabled)
    val feeds = state.feeds.orEmpty().filter { it.kind == kind && it.mode != FeedMode.ONCE }
    if (feeds.isEmpty() && !busy && state.feeds != null) Text("还没有私人订阅。")
    for (feed in feeds) {
        key(feed.id) {
            WorkCard {
                Text(feed.title, style = MaterialTheme.typography.titleMedium)
                Text(listOf(feed.kind.label, feed.host, feed.mode.label, if (feed.enabled) feed.status.label else "已暂停")
                    .filter(String::isNotBlank).joinToString(" · "))
                feed.detail?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    TextButton(enabled = !busy, onClick = { model.feedDetails(feed) }) { Text("查看条目") }
                    if (feed.enabled) {
                        TextButton(enabled = enabled && feed.status != WorkStatus.RUNNING, onClick = { model.changeFeed(feed, FeedAction.CHECK) }) { Text("立即检查") }
                    }
                    if (feed.mode != FeedMode.ONCE) {
                        val action = if (feed.enabled) FeedAction.PAUSE else FeedAction.RESUME
                        TextButton(enabled = enabled, onClick = { model.changeFeed(feed, action) }) { Text(if (feed.enabled) "暂停" else "恢复") }
                        val mode = if (feed.mode == FeedMode.MANUAL) FeedMode.AUTO else FeedMode.MANUAL
                        TextButton(enabled = enabled, onClick = { model.changeFeed(feed, FeedAction.MODE, mode) }) { Text("改为${mode.label}") }
                    }
                    TextButton(enabled = enabled, onClick = { removing = feed }) { Text("移除") }
                }
            }
        }
    }
    removing?.let { feed ->
        Confirm("移除「${feed.title}」？", "已经保存的笔记仍在私有库。", { removing = null }) {
            removing = null
            model.changeFeed(feed, FeedAction.REMOVE)
        }
    }
}

@Composable
private fun FeedInbox(kind: FeedKind, items: List<InboxItem>, model: SparkViewModel, enabled: Boolean) {
    var chosen by remember { mutableStateOf(setOf<Pair<String, String>>()) }
    val selected = items.filter { it.enabled && !it.candidate.requested && (it.feedId to it.candidate.id) in chosen }
    if (items.isEmpty()) Text("新条目会列在这里，可以勾选后导入。")
    Button(enabled = enabled && selected.isNotEmpty(), onClick = {
        model.importInbox(kind, selected)
    }) { Text("导入所选内容（${selected.size}）") }
    for (item in items) {
        val id = item.feedId to item.candidate.id
        val checked = id in chosen && !item.candidate.requested
        val label = listOf(item.candidate.title, item.feed, item.candidate.date,
            if (item.candidate.requested) "已排队" else "").filter(String::isNotBlank).joinToString(" · ")
        Choice(label, checked, enabled && item.enabled && !item.candidate.requested && (checked || selected.size < 30)) {
            chosen = if (it) chosen + id else chosen - id
        }
    }
}

@Composable
private fun FeedLibrary(items: List<ImportedFeedNote>, model: SparkViewModel, enabled: Boolean) {
    var query by rememberSaveable { mutableStateOf("") }
    WorkField(query, { query = it }, "搜索已导入内容", enabled)
    val results = items.filter { (it.note.title + " " + it.feed).contains(query.trim(), ignoreCase = true) }
    if (results.isEmpty()) Text("没有匹配的内容。")
    for ((feed, note) in results) {
        TextButton(enabled = enabled, onClick = { model.open(privateEntry(note.path, note.title, note.date)) }) {
            Text("${note.title} · $feed")
        }
    }
}

@Composable
private fun FeedForm(kind: FeedKind, model: SparkViewModel, enabled: Boolean, once: Boolean = false) {
    var mode by remember(once) { mutableStateOf(if (once) FeedMode.ONCE else FeedMode.MANUAL) }
    var length by remember { mutableStateOf(SummaryLength.MEDIUM) }
    var title by remember { mutableStateOf("") }
    var url by remember { mutableStateOf("") }
    var modelKey by remember { mutableStateOf("") }
    var audioKey by remember { mutableStateOf("") }
    var consent by remember { mutableStateOf(false) }
    WorkField(title, { title = it }, "订阅名称", enabled)
    WorkField(url, { url = it }, "HTTPS 订阅链接", enabled, type = KeyboardType.Uri)
    if (!once) {
        Text("处理方式")
        Options(listOf(FeedMode.MANUAL, FeedMode.AUTO), mode, FeedMode::label, enabled) { mode = it }
    }
    WorkField(modelKey, { modelKey = it }, "OpenRouter API 密钥（可选）", enabled, secret = true)
    if (modelKey.isNotBlank()) {
        Text("小结篇幅")
        Options(SummaryLength.entries, length, SummaryLength::label, enabled) { length = it }
    }
    if (kind == FeedKind.PODCAST && mode != FeedMode.ONCE) {
        WorkField(audioKey, { audioKey = it }, "OpenAI API 密钥（可选，用于转写）", enabled, secret = true)
    }
    val needsConsent = modelKey.isNotBlank() || audioKey.isNotBlank()
    if (needsConsent) {
        val explanation = if (mode == FeedMode.ONCE) "我同意使用所选密钥处理本次内容。"
            else "我同意在订阅有效期间加密托管密钥，并将选定内容交给相应服务处理。"
        Choice(explanation, consent, enabled) { consent = it }
    }
    Button(
        enabled = enabled && validTitle(title) && https(url) && (!needsConsent || consent),
        onClick = {
            model.addFeed(FeedDraft(title, url, kind, mode, length, modelKey, audioKey,
                needsConsent && consent))
            modelKey = ""
            audioKey = ""
            consent = false
        },
    ) { Text("添加并处理") }
}

@Composable
private fun FeedDetailPanel(feed: PrivateFeed, details: FeedDetails, model: SparkViewModel, enabled: Boolean) {
    val pickable = details.candidates.filterNot(FeedCandidate::requested)
    var selected by remember(details) { mutableStateOf(emptySet<String>()) }
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        TextButton(onClick = model::closeFeedDetails) { Text("返回订阅") }
        TextButton(enabled = enabled, onClick = { model.feedDetails(feed) }) { Text("刷新条目") }
    }
    Heading(feed.title)
    if (feed.mode == FeedMode.MANUAL) {
        SectionHeading("待选条目")
        if (pickable.isEmpty()) Text("当前没有待选条目。检查订阅后可刷新查看。")
        for (item in pickable) {
            Choice(listOf(item.title, item.date).filter(String::isNotBlank).joinToString(" · "), item.id in selected,
                enabled && (item.id in selected || selected.size < 30)) {
                selected = if (it) selected + item.id else selected - item.id
            }
        }
        if (pickable.isNotEmpty()) {
            Button(enabled = enabled && selected.isNotEmpty(),
                onClick = { model.importCandidates(feed, selected.toList()) }) { Text("导入已选 ${selected.size} 条") }
        }
        val requested = details.candidates.count(FeedCandidate::requested)
        if (requested > 0) Text("已提交处理 $requested 条")
    }
    SectionHeading("已保存笔记")
    if (details.notes.isEmpty()) Text("这一订阅还没有生成笔记。")
    for (note in details.notes) {
        TextButton(onClick = { model.open(privateEntry(note.path, note.title, note.date)) }) { Text(note.title) }
    }
}

@Composable
private fun VaultPanel(notes: List<VaultNote>?, busy: Boolean, model: SparkViewModel) {
    var query by remember { mutableStateOf("") }
    val results = remember(notes, query) {
        notes.orEmpty().filter { it.path.contains(query.trim(), ignoreCase = true) }
    }
    Column(Modifier.fillMaxSize().padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Heading("云端私有库")
        WorkField(query, { query = it }, "搜索笔记", true)
        if (results.isEmpty() && notes != null && !busy) Text("没有找到笔记。")
        LazyColumn(verticalArrangement = Arrangement.spacedBy(7.dp)) {
            items(results, key = VaultNote::path) { note ->
                OutlinedCard(
                    onClick = { model.open(privateEntry(note.path, note.title)) },
                    modifier = Modifier.fillMaxWidth(),
                    colors = CardDefaults.outlinedCardColors(containerColor = MaterialTheme.colorScheme.surface),
                    border = BorderStroke(1.dp, MaterialTheme.colorScheme.outlineVariant),
                ) {
                    Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(3.dp)) {
                        Text(note.title, style = MaterialTheme.typography.titleMedium)
                        Text(note.path, color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodySmall)
                    }
                }
            }
        }
    }
}

private fun modelFallback(value: String?) =
    value?.takeIf { it.isNotBlank() }?.let { "使用账号默认模型（$it）" } ?: "使用服务器默认模型"

@Composable
private fun ModelField(options: List<WorkModelOption>, value: String, fallback: String, enabled: Boolean,
                       change: (String) -> Unit) {
    if (options.isEmpty()) {
        WorkField(value, { change(it.take(160)) }, "OpenRouter 模型（$fallback）", enabled)
        return
    }
    var expanded by remember { mutableStateOf(false) }
    var custom by rememberSaveable { mutableStateOf(value.isNotBlank() && options.none { it.id == value }) }
    Text("OpenRouter 模型")
    TextButton(enabled = enabled, onClick = { expanded = true }) {
        Text(if (custom) "输入其他模型 ID" else value.ifBlank { fallback })
    }
    DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
        DropdownMenuItem(text = { Text(fallback) }, onClick = {
            custom = false
            expanded = false
            change("")
        })
        for (option in options) {
            DropdownMenuItem(text = { Text(option.name) }, onClick = {
                custom = false
                expanded = false
                change(option.id)
            })
        }
        DropdownMenuItem(text = { Text("输入其他模型 ID") }, onClick = {
            custom = true
            expanded = false
        })
    }
    if (custom) {
        WorkField(value, { change(it.take(160)) }, "OpenRouter 模型 ID", enabled)
    }
}

private fun providerKeyLabel(provider: WorkProvider, configured: Boolean) =
    provider.label + if (configured) " API 密钥（留空使用已保存的密钥）" else " API 密钥"

@Composable
private fun SettingsPanel(reports: WorkReports?, model: SparkViewModel, enabled: Boolean) {
    Heading("系统设置")
    val settings = reports?.settings
    if (settings == null) {
        if (enabled) Text("当前云端版本暂无账号级工作台设置。")
        return
    }
    for ((provider, defaults) in settings) {
        key(provider) {
            var keyText by remember { mutableStateOf("") }
            var defaultModel by remember(defaults.model) { mutableStateOf(defaults.model) }
            WorkCard {
                SectionHeading(if (provider == WorkProvider.OPENROUTER) "AI 默认值" else "语音识别")
                Text("${provider.label} 密钥${if (defaults.configured) "已配置" else "未配置"}")
                WorkField(keyText, { keyText = it.take(256) }, "新 API 密钥", enabled, secret = true)
                val hasModel = provider == WorkProvider.OPENROUTER
                if (hasModel) {
                    ModelField(reports.openRouterModels, defaultModel, "使用服务器默认模型", enabled) { defaultModel = it }
                }
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    Button(enabled = enabled && (hasModel || keyText.isNotBlank()), onClick = {
                        model.saveWorkSettings(provider, keyText, false, defaultModel.takeIf { hasModel })
                        keyText = ""
                    }) { Text("保存") }
                    if (defaults.configured) {
                        TextButton(enabled = enabled, onClick = {
                            model.saveWorkSettings(provider, null, true, null)
                        }) { Text("移除密钥") }
                    }
                }
            }
        }
    }
}

@Composable
private fun ReportPanel(kind: ReportKind, state: WorkbenchState, model: SparkViewModel, enabled: Boolean) {
    var title by remember { mutableStateOf("") }
    var variant by remember { mutableStateOf(ReviewType.READING) }
    var depth by remember { mutableStateOf(ReportDepth.BRIEF) }
    var focus by remember { mutableStateOf("") }
    var selectedModel by remember { mutableStateOf("") }
    var apiKey by remember { mutableStateOf("") }
    var consent by remember { mutableStateOf(false) }
    var search by remember { mutableStateOf("") }
    var selected by remember { mutableStateOf(setOf<String>()) }
    val jobs = state.reports?.jobs.orEmpty()
    val pending = jobs.any { it.kind != "transcribe" && (it.status == WorkStatus.QUEUED || it.status == WorkStatus.RUNNING) }
    val notes = state.vault.orEmpty()
    val materials = notes.filter { it.path in selected }
    val limit = state.reports?.maxSources ?: 12
    val settings = state.reports?.settings?.get(WorkProvider.OPENROUTER)
    Heading(kind.label)
    WorkField(title, { title = it }, "标题", enabled)
    if (kind == ReportKind.REVIEW) Options(ReviewType.entries, variant, ReviewType::label, enabled) { variant = it }
    Options(ReportDepth.entries, depth, ReportDepth::label, enabled) { depth = it }
    WorkField(focus, { focus = it.take(1500) }, "关注点（可选）", enabled, multiline = true)
    ModelField(state.reports?.openRouterModels.orEmpty(), selectedModel, modelFallback(settings?.model), enabled) {
        selectedModel = it
    }
    WorkField(search, { search = it }, "搜索私有笔记", enabled)
    Text("已选 ${materials.size} / $limit 篇")
    val shown = notes.filter { it.path in selected || it.path.contains(search.trim(), ignoreCase = true) }
    for (note in (materials + shown.take(30)).distinctBy(VaultNote::path)) {
        val checked = note.path in selected
        Choice(note.title, checked, enabled && (checked || materials.size < limit)) {
            selected = if (it) selected + note.path else selected - note.path
        }
    }
    WorkField(apiKey, { apiKey = it }, providerKeyLabel(WorkProvider.OPENROUTER, settings?.configured == true), enabled, secret = true)
    Choice("我同意将所选笔记交给 OpenRouter 处理，报告保存在我的私有库。", consent, enabled) { consent = it }
    Button(enabled = enabled && !pending && validTitle(title) && materials.isNotEmpty()
        && (settings?.configured == true || apiKey.isNotBlank()) && consent, onClick = {
        model.generateReport(MaterialReport(kind, title, materials, variant, depth, focus, selectedModel, apiKey, consent))
        apiKey = ""
    }) { Text(if (pending) "已有报告在处理" else "生成") }
    JobList(jobs.filter { it.kind == kind.id }, false, enabled, model, heading = "报告任务")
}

@Composable
private fun JobList(
    jobs: List<WorkJob>, transcriptions: Boolean, enabled: Boolean, model: SparkViewModel,
    heading: String = if (transcriptions) "转写记录" else "会议任务",
) {
    HorizontalDivider()
    SectionHeading(heading)
    if (jobs.isEmpty()) Text("暂时没有任务。")
    for (job in jobs) {
        key(job.id) {
            WorkCard {
                Text(job.title, style = MaterialTheme.typography.titleMedium)
                Text(job.status.label)
                job.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                if (job.path != null) {
                    TextButton(onClick = { model.open(privateEntry(job.path, job.title)) }) { Text("查看结果") }
                }
                if (transcriptions && job.status == WorkStatus.QUEUED) {
                    TextButton(enabled = enabled, onClick = { model.cancelTranscription(job) }) { Text("取消待转写") }
                }
            }
        }
    }
}

@Composable
private fun WorkCard(content: @Composable () -> Unit) {
    OutlinedCard(
        colors = CardDefaults.outlinedCardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant),
        border = BorderStroke(1.dp, MaterialTheme.colorScheme.outlineVariant),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(5.dp)) { content() }
    }
}

@Composable
private fun Heading(text: String) {
    Text(text, style = MaterialTheme.typography.titleLarge)
}

@Composable
private fun SectionHeading(text: String) {
    Text(text, style = MaterialTheme.typography.titleSmall)
}

@Composable
private fun Choice(label: String, selected: Boolean, enabled: Boolean, change: (Boolean) -> Unit) {
    Row(Modifier.fillMaxWidth().toggleable(value = selected, enabled = enabled, role = Role.Checkbox, onValueChange = change)
        .padding(vertical = 5.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        Checkbox(checked = selected, enabled = enabled, onCheckedChange = null)
        Text(label)
    }
}

@Composable
private fun WorkField(
    value: String, change: (String) -> Unit, label: String, enabled: Boolean,
    multiline: Boolean = false, secret: Boolean = false, type: KeyboardType = KeyboardType.Text,
) {
    OutlinedTextField(
        value = value, onValueChange = change, label = { Text(label) }, enabled = enabled,
        singleLine = !multiline, minLines = if (multiline) 3 else 1, maxLines = if (multiline) 7 else 1,
        modifier = Modifier.fillMaxWidth(),
        visualTransformation = if (secret) PasswordVisualTransformation() else VisualTransformation.None,
        keyboardOptions = KeyboardOptions(keyboardType = if (secret) KeyboardType.Password else type),
    )
}

@Composable
private fun <T> Options(options: List<T>, value: T, label: (T) -> String, enabled: Boolean, change: (T) -> Unit) {
    FlowRow(horizontalArrangement = Arrangement.spacedBy(7.dp)) {
        for (option in options) {
            SparkChip(label(option), option == value, { change(option) }, enabled = enabled)
        }
    }
}

@Composable
private fun Confirm(title: String, message: String, dismiss: () -> Unit, confirm: () -> Unit) {
    AlertDialog(onDismissRequest = dismiss, title = { Text(title) }, text = { Text(message) },
        confirmButton = { TextButton(onClick = confirm) { Text("确认") } },
        dismissButton = { TextButton(onClick = dismiss) { Text("取消") } })
}

private fun validTitle(title: String) = title.trim().length in 1..100
private fun https(text: String) = text.trim().startsWith("https://", ignoreCase = true) && text.trim().length <= 2048
