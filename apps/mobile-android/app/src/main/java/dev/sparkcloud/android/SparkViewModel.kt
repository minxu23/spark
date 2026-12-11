package dev.sparkcloud.android

import android.content.Context
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.json.JSONException
import java.io.IOException

internal enum class Screen(val label: String) {
    LATEST("我的最新"), CATALOG("订阅"), SAVED("收藏"), MINE("我的"), WORKBENCH("工作台"),
}

internal sealed interface NoteContent {
    data object Loading : NoteContent
    data object Missing : NoteContent
    data class Markdown(val value: String) : NoteContent
    data class Failure(val message: String) : NoteContent
}

internal data class Reader(
    val entry: Entry,
    val edition: Edition,
    val content: NoteContent,
    val flags: ReadingFlags? = null,
    val flagError: String? = null,
)
internal data class SparkUi(
    val account: Account? = null,
    val screen: Screen = Screen.LATEST,
    val category: Category = Category.ALL,
    val subscriptions: List<Subscription> = emptyList(),
    val entries: List<Entry> = emptyList(),
    val nextBefore: String? = null,
    val busy: Boolean = false,
    val message: String? = null,
    val reader: Reader? = null,
    val listFlag: ReadingFlag = ReadingFlag.STARRED,
    val savedNotes: List<SavedNote>? = null,
    val savedUnavailable: Boolean = false,
    val workbench: WorkbenchState = WorkbenchState(),
)

internal class SparkViewModel : ViewModel() {
    private val api = CloudApi()
    private val workApi = WorkbenchApi(api)
    private var session: Session? = null
    private var readerJob: Job? = null
    private val mutableState = MutableStateFlow(SparkUi())
    val state = mutableState.asStateFlow()

    fun signIn(email: String, password: String) {
        if (session != null) return
        action {
            val signedIn = api.signIn(email.trim(), password)
            session = signedIn
            mutableState.value = SparkUi(account = signedIn.account, busy = true)
            loadLatest(signedIn.token)
        }
    }

    fun signOut() {
        val current = session ?: return
        if (state.value.busy) return
        closeReader()
        action {
            try {
                api.signOut(current.token)
            } finally {
                resetSession()
            }
        }
    }

    fun navigate(screen: Screen) {
        if (state.value.busy || state.value.screen == screen || session == null) return
        mutableState.update { it.copy(screen = screen, category = Category.ALL) }
        refresh()
    }

    fun choose(category: Category) {
        mutableState.update { it.copy(category = category) }
    }

    fun refresh() {
        val token = session?.token ?: return
        if (state.value.screen == Screen.MINE) return
        action {
            when (state.value.screen) {
                Screen.LATEST -> loadLatest(token)
                Screen.CATALOG -> loadCatalog(token)
                Screen.SAVED -> loadSavedNotes(token)
                Screen.WORKBENCH -> loadWorkbench(token)
                Screen.MINE -> Unit
            }
        }
    }

    fun selectReadingList(flag: ReadingFlag) {
        if (state.value.busy || state.value.listFlag == flag) return
        mutableState.update { it.copy(listFlag = flag, savedNotes = null, savedUnavailable = false) }
        refresh()
    }

    fun openSavedNote(note: SavedNote) = open(note.toEntry(state.value.entries))

    private suspend fun loadSavedNotes(token: String) {
        val flag = state.value.listFlag
        val notes = api.savedNotes(token, flag)
        if (session?.token == token) {
            mutableState.update { it.copy(savedNotes = notes, savedUnavailable = notes == null) }
        }
    }

    fun more() {
        val token = session?.token ?: return
        val cursor = state.value.nextBefore ?: return
        action { loadLatest(token, cursor) }
    }

    fun follow(subscription: Subscription) {
        val token = session?.token ?: return
        action {
            val following = !subscription.following
            api.setFollowing(token, subscription.id, following)
            if (session?.token != token) return@action
            mutableState.update { ui ->
                ui.copy(subscriptions = ui.subscriptions.map {
                    if (it.id == subscription.id) it.copy(following = following) else it
                }.filterNot { it.removed && !it.following })
            }
        }
    }

    fun workPanel(panel: WorkPanel) {
        if (state.value.busy || panel == state.value.workbench.panel) return
        updateWork { it.copy(panel = panel, notice = null) }
        refresh()
    }

    fun meetingPreview(text: String, agenda: String) = withWorkbench { token ->
        updateWork { it.copy(preview = null, notice = null) }
        val preview = workApi.preview(token, text, agenda)
        updateWork { it.copy(preview = preview) }
    }

    fun clearMeetingPreview() = updateWork { it.copy(preview = null) }

    suspend fun pollWorkbenchJobs() {
        val token = session?.token ?: return
        if (state.value.busy || state.value.screen != Screen.WORKBENCH) return
        try {
            val current = workApi.reports(token)
            if (session?.token == token && !state.value.busy) {
                updateWork { it.copy(reports = current) }
            }
        } catch (_: IOException) {
            // Keep the visible task status. A manual refresh can report the connection error.
        }
    }

    fun saveWorkSettings(provider: WorkProvider, key: String?, removeKey: Boolean, model: String?) = withWorkbench { token ->
        val settings = workApi.saveSettings(token, provider, key, removeKey, model)
        updateWork { it.copy(reports = it.reports?.copy(settings = settings), notice = "设置已保存。") }
    }

    fun generateReport(draft: MaterialReport) = withWorkbench { token ->
        val job = workApi.report(token, draft)
        updateWork { current ->
            current.copy(reports = current.reports?.let { it.copy(jobs = listOf(job) + it.jobs) }, notice = "报告已加入队列。")
        }
    }

    fun loadMeetingSources() = withWorkbench { token ->
        val files = workApi.vault(token)
        updateWork { it.copy(vault = files) }
    }

    fun createMeeting(draft: MeetingDraft) = withWorkbench { token ->
        val job = workApi.meeting(token, draft)
        addJob(job)
    }

    fun transcribeLink(title: String, url: String, key: String, consent: Boolean) = withWorkbench { token ->
        addJob(workApi.transcribeLink(token, title, url, key, consent))
    }

    fun transcribeAudio(context: Context, title: String, recordings: List<AudioPick>, key: String,
                        consent: Boolean, onAccepted: (AudioPick) -> Unit) = withWorkbench { token ->
        val limit = state.value.workbench.reports?.audioMax ?: DEFAULT_AUDIO_LIMIT
        for (file in recordings) {
            val documentTitle = title.ifBlank { file.name.substringBeforeLast('.').take(100).ifBlank { "录音" } }
            val job = withAudioFile(context, file, limit) { temp ->
                workApi.transcribeFile(token, documentTitle, file.name, temp, key, consent)
            }
            addJob(job)
            onAccepted(file)
        }
    }

    fun queue(action: QueueAction) = withWorkbench { token ->
        val queue = workApi.transcriptionQueue(token, action)
        updateWork { it.copy(reports = it.reports?.copy(queue = queue), notice = "转写队列已更新。") }
    }

    fun cancelTranscription(job: WorkJob) = withWorkbench { token ->
        workApi.cancelTranscription(token, job.id)
        updateWork { current ->
            current.copy(
                reports = current.reports?.copy(jobs = current.reports.jobs.map {
                    if (it.id == job.id) it.copy(status = WorkStatus.FAILED, error = "已取消") else it
                }),
                notice = "已取消待转写任务。",
            )
        }
    }

    fun addFeed(draft: FeedDraft) = withWorkbench { token ->
        val feed = workApi.addFeed(token, draft)
        updateWork { it.copy(feeds = (listOf(feed) + it.feeds.orEmpty()).distinctBy(PrivateFeed::id), notice = "私人订阅已加入处理队列。") }
    }

    fun changeFeed(feed: PrivateFeed, action: FeedAction, mode: FeedMode? = null) = withWorkbench { token ->
        val updated = workApi.changeFeed(token, feed.id, action, mode)
        updateWork { current ->
            current.copy(
                feeds = current.feeds.orEmpty().mapNotNull { if (it.id == feed.id) updated else it },
                feedDetails = current.feedDetails?.takeUnless { updated == null && it.id == feed.id },
                notice = when (action) {
                    FeedAction.REMOVE -> "已移除私人订阅。"
                    FeedAction.CHECK -> "已安排检查订阅，请稍后刷新。"
                    else -> "私人订阅已更新。"
                },
            )
        }
    }

    fun feedDetails(feed: PrivateFeed) = withWorkbench { token ->
        loadFeedDetails(token, feed)
    }

    fun closeFeedDetails() = updateWork { it.copy(feedDetails = null) }

    fun checkSubscriptions(kind: FeedKind) = withWorkbench { token ->
        for (feed in state.value.workbench.feeds.orEmpty()) {
            if (feed.kind == kind && feed.enabled && feed.mode != FeedMode.ONCE && feed.status != WorkStatus.RUNNING) {
                workApi.changeFeed(token, feed.id, FeedAction.CHECK)
            }
        }
        updateWork { it.copy(notice = "已安排检查订阅，请稍后刷新。") }
    }

    fun importInbox(kind: FeedKind, items: List<InboxItem>) = withWorkbench { token ->
        var count = 0
        for ((feedId, group) in items.groupBy(InboxItem::feedId)) {
            val ids = group.map { it.candidate.id }.toSet()
            count += workApi.importFeed(token, feedId, ids.toList())
            updateWork { current ->
                val workspace = current.feedWorkspace?.takeIf { it.kind == kind } ?: return@updateWork current
                current.copy(feedWorkspace = workspace.copy(pending = workspace.pending.map { item ->
                    if (item.feedId == feedId && item.candidate.id in ids) {
                        item.copy(candidate = item.candidate.copy(requested = true))
                    } else item
                }), notice = "已加入导入队列 $count 条。")
            }
        }
    }

    fun importCandidates(feed: PrivateFeed, ids: List<String>) = withWorkbench { token ->
        val count = workApi.importFeed(token, feed.id, ids)
        updateWork { current ->
            current.copy(
                notice = "已选取 $count 条，处理完成后会出现在私有库。",
                feedDetails = current.feedDetails?.let { details ->
                    details.copy(candidates = details.candidates.map { if (it.id in ids) it.copy(requested = true) else it })
                },
            )
        }
    }

    private fun withWorkbench(block: suspend (String) -> Unit) {
        val token = session?.token ?: return
        action {
            updateWork { it.copy(notice = null) }
            block(token)
        }
    }

    private suspend fun loadWorkbench(token: String) {
        val reports = workApi.reports(token)
        if (session?.token != token) return
        updateWork { it.copy(reports = reports) }
        when (state.value.workbench.panel) {
            WorkPanel.MEETING, WorkPanel.TRANSCRIPTION, WorkPanel.SETTINGS -> Unit
            WorkPanel.VAULT, WorkPanel.INSIGHT, WorkPanel.REVIEW -> {
                val notes = workApi.vault(token)
                updateWork { it.copy(vault = notes) }
            }
            WorkPanel.PODCAST, WorkPanel.TRACK -> {
                val feeds = workApi.feeds(token)
                updateWork { it.copy(feeds = feeds) }
                val kind = if (state.value.workbench.panel == WorkPanel.PODCAST) FeedKind.PODCAST else FeedKind.TRACK
                val workspace = workApi.feedWorkspace(token, kind)
                updateWork { it.copy(feedWorkspace = workspace) }
                val selected = feeds.firstOrNull { it.id == state.value.workbench.feedDetails?.id }
                if (selected == null) closeFeedDetails() else loadFeedDetails(token, selected)
            }
        }
    }

    private suspend fun loadFeedDetails(token: String, feed: PrivateFeed) {
        val notes = workApi.feedNotes(token, feed.id)
        val candidates = if (feed.mode == FeedMode.MANUAL) workApi.feedCandidates(token, feed.id) else emptyList()
        updateWork { it.copy(feedDetails = FeedDetails(feed.id, notes, candidates)) }
    }

    private fun addJob(job: WorkJob) = updateWork { current ->
        current.copy(
            reports = current.reports?.copy(jobs = (listOf(job) + current.reports.jobs).distinctBy(WorkJob::id)),
            notice = "任务已加入队列。处理完成后可在这里打开结果。",
        )
    }

    private fun updateWork(transform: (WorkbenchState) -> WorkbenchState) {
        mutableState.update { if (it.account == null) it else it.copy(workbench = transform(it.workbench)) }
    }

    fun open(entry: Entry, edition: Edition = entry.initialEdition) {
        val currentSession = session ?: return
        readerJob?.cancel()
        mutableState.update { it.copy(reader = Reader(entry, edition, NoteContent.Loading)) }
        readerJob = viewModelScope.launch {
            val content = try {
                val text = api.read(currentSession.token, entry, edition)
                if (text == null) NoteContent.Missing else NoteContent.Markdown(text)
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: IOException) {
                if (error is CloudError && error.status == 401 && session === currentSession) {
                    resetSession("登录已过期，请重新登录。")
                    return@launch
                }
                NoteContent.Failure(message(error))
            }
            if (session === currentSession) {
                val updatedEntry = if (content is NoteContent.Markdown) entry.withLinkedEditions(content.value) else entry
                mutableState.update { it.copy(reader = Reader(updatedEntry, edition, content)) }
                if (content is NoteContent.Markdown && entry.path.endsWith(".md", ignoreCase = true)) {
                    loadReaderFlags(currentSession, entry)
                }
            }
        }
    }

    private suspend fun loadReaderFlags(current: Session, entry: Entry) {
        try {
            val flags = api.readingFlags(current.token, entry)
            if (session === current) updateReaderFlags(entry, flags)
        } catch (error: IOException) {
            if (session !== current) return
            if (error is CloudError && error.status == 401) resetSession("登录已过期，请重新登录。")
            else updateReaderFlags(entry, null, message(error))
        } catch (_: JSONException) {
            if (session === current) updateReaderFlags(entry, null, "无法读取收藏状态。")
        }
    }

    fun toggleReadingFlag(flag: ReadingFlag) {
        val current = session ?: return
        val reader = state.value.reader ?: return
        val flags = reader.flags ?: return
        val entry = reader.entry
        action {
            val updated = api.setReadingFlag(current.token, entry, flag, !flags[flag])
            if (session === current) {
                updateReaderFlags(entry, updated)
                if (!updated[flag]) {
                    mutableState.update { ui ->
                        if (ui.listFlag != flag) ui else ui.copy(
                            savedNotes = ui.savedNotes?.filterNot { it.scope == entry.scope && it.path == entry.path },
                        )
                    }
                }
            }
        }
    }

    private fun updateReaderFlags(entry: Entry, flags: ReadingFlags?, error: String? = null) {
        mutableState.update { ui ->
            val reader = ui.reader
            if (reader?.entry?.scope == entry.scope && reader.entry.path == entry.path) {
                ui.copy(reader = reader.copy(flags = flags, flagError = error))
            } else ui
        }
    }

    fun closeReader() {
        readerJob?.cancel()
        readerJob = null
        mutableState.update { it.copy(reader = null) }
    }

    private suspend fun loadLatest(token: String, cursor: String? = null) {
        val page = api.latest(token, cursor)
        if (session?.token != token) return
        mutableState.update { ui ->
            val items = if (cursor == null) page.items else (ui.entries + page.items).distinctBy(Entry::path)
            ui.copy(entries = items, nextBefore = page.nextBefore)
        }
    }

    private suspend fun loadCatalog(token: String) {
        val subscriptions = api.catalog(token)
        if (session?.token != token) return
        mutableState.update { it.copy(subscriptions = subscriptions) }
    }

    private fun resetSession(message: String? = null) {
        session = null
        readerJob?.cancel()
        readerJob = null
        mutableState.value = SparkUi(message = message)
    }

    private fun action(block: suspend () -> Unit) {
        if (state.value.busy) return
        val hadSession = session != null
        mutableState.update { it.copy(busy = true, message = null) }
        viewModelScope.launch {
            try {
                block()
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: IOException) {
                if (error is CloudError && error.status == 401 && (hadSession || session != null)) {
                    resetSession("登录已过期，请重新登录。")
                } else {
                    mutableState.update { it.copy(message = message(error)) }
                }
            } catch (_: JSONException) {
                mutableState.update { it.copy(message = "Spark Cloud 返回了无法识别的数据。") }
            } finally {
                mutableState.update { it.copy(busy = false) }
            }
        }
    }

    private fun message(error: IOException): String =
        if (error is CloudError) error.message.orEmpty() else "无法连接 Spark Cloud，请检查网络后重试。"
}
