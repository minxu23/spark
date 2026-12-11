@file:OptIn(androidx.compose.material3.ExperimentalMaterial3Api::class)

package dev.sparkcloud.android

import android.content.ActivityNotFoundException
import android.content.Intent
import android.graphics.Typeface
import android.net.Uri
import android.os.Bundle
import android.text.Spanned
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.ArrowBack
import androidx.compose.material.icons.automirrored.outlined.List
import androidx.compose.material.icons.outlined.Home
import androidx.compose.material.icons.outlined.Person
import androidx.compose.material.icons.outlined.Star
import androidx.compose.material3.Button
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import io.noties.markwon.AbstractMarkwonPlugin
import io.noties.markwon.Markwon
import io.noties.markwon.MarkwonConfiguration
import io.noties.markwon.core.MarkwonTheme
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

class MainActivity : ComponentActivity() {
    private val viewModel: SparkViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent {
            SparkTheme {
                val ui by viewModel.state.collectAsStateWithLifecycle()
                SparkApp(ui, viewModel)
            }
        }
    }
}

private val bottomTabs = listOf(
    Screen.LATEST to Icons.Outlined.Home,
    Screen.CATALOG to Icons.AutoMirrored.Outlined.List,
    Screen.SAVED to Icons.Outlined.Star,
    Screen.MINE to Icons.Outlined.Person,
)

@Composable
private fun SparkApp(ui: SparkUi, model: SparkViewModel) {
    if (ui.account == null) {
        Login(ui, model::signIn)
        return
    }
    val latestList = rememberLazyListState()
    val catalogList = rememberLazyListState()
    val reader = ui.reader
    val inWorkbench = ui.screen == Screen.WORKBENCH
    val goBack: () -> Unit = {
        if (reader != null) model.closeReader() else model.navigate(Screen.MINE)
    }
    BackHandler(enabled = reader != null || inWorkbench, onBack = goBack)
    Scaffold(
        topBar = {
            Column {
                TopAppBar(
                    title = {
                        Text(
                            reader?.entry?.subscriptionName?.ifBlank { "笔记" } ?: ui.screen.label,
                            style = MaterialTheme.typography.titleMedium,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                        )
                    },
                    navigationIcon = {
                        if (reader != null || inWorkbench) {
                            IconButton(onClick = goBack) {
                                Icon(Icons.AutoMirrored.Outlined.ArrowBack, contentDescription = "返回",
                                    tint = MaterialTheme.colorScheme.primary)
                            }
                        }
                    },
                    actions = {
                        if (reader == null && ui.screen != Screen.MINE) {
                            TextButton(onClick = model::refresh, enabled = !ui.busy) { Text("刷新") }
                        }
                    },
                    colors = TopAppBarDefaults.topAppBarColors(containerColor = MaterialTheme.colorScheme.surface),
                )
                HorizontalDivider()
            }
        },
        bottomBar = {
            if (reader == null && !inWorkbench) {
                val colors = MaterialTheme.colorScheme
                Column {
                    HorizontalDivider()
                    NavigationBar(containerColor = colors.surface, tonalElevation = 0.dp) {
                        for ((screen, icon) in bottomTabs) {
                            NavigationBarItem(
                                selected = ui.screen == screen,
                                enabled = !ui.busy,
                                onClick = { model.navigate(screen) },
                                icon = { Icon(icon, contentDescription = null) },
                                label = { Text(screen.label, maxLines = 1) },
                                colors = NavigationBarItemDefaults.colors(
                                    selectedIconColor = colors.primary,
                                    selectedTextColor = colors.primary,
                                    indicatorColor = colors.secondaryContainer,
                                    unselectedIconColor = colors.onSurfaceVariant,
                                    unselectedTextColor = colors.onSurfaceVariant,
                                ),
                            )
                        }
                    }
                }
            }
        },
    ) { insets ->
        Column(Modifier.fillMaxSize().padding(insets)) {
            if (reader != null) {
                Notice(ui.message)
                ReadingScreen(reader, ui.busy, model::toggleReadingFlag,
                    select = { model.open(reader.entry, it) }, openPrivate = { model.open(it) })
            } else {
                if (ui.screen == Screen.LATEST || ui.screen == Screen.CATALOG) {
                    CategoryPicker(ui.category, model::choose)
                }
                if (ui.busy) LinearProgressIndicator(Modifier.fillMaxWidth())
                Notice(ui.message)
                when (ui.screen) {
                    Screen.CATALOG -> Catalog(ui, catalogList, model::follow)
                    Screen.SAVED -> SavedNotes(ui, model::selectReadingList, model::openSavedNote)
                    Screen.MINE -> Mine(ui.account, ui.busy, { model.navigate(Screen.WORKBENCH) }, model::signOut)
                    Screen.WORKBENCH -> WorkbenchScreen(ui.workbench, ui.busy, model)
                    Screen.LATEST -> Latest(ui, latestList, { model.open(it) }, model::more) {
                        model.navigate(Screen.CATALOG)
                    }
                }
            }
        }
    }
}

@Composable
private fun Login(ui: SparkUi, signIn: (String, String) -> Unit) {
    var email by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var resetError by remember { mutableStateOf<String?>(null) }
    val context = LocalContext.current
    Scaffold { insets ->
        Column(
            Modifier.fillMaxSize().padding(insets).imePadding().verticalScroll(rememberScrollState())
                .padding(horizontal = 24.dp, vertical = 40.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            Text("Spark", style = MaterialTheme.typography.displayLarge, fontFamily = FontFamily.Serif)
            Text("登录 Spark Cloud", style = MaterialTheme.typography.headlineSmall)
            Text("spark.spark-cloud.dev", color = MaterialTheme.colorScheme.onSurfaceVariant)
            Spacer(Modifier.height(12.dp))
            OutlinedTextField(
                value = email, onValueChange = { email = it }, label = { Text("邮箱") },
                modifier = Modifier.fillMaxWidth(), singleLine = true, enabled = !ui.busy,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Email, imeAction = ImeAction.Next),
            )
            OutlinedTextField(
                value = password, onValueChange = { password = it }, label = { Text("密码") },
                modifier = Modifier.fillMaxWidth(), singleLine = true, enabled = !ui.busy,
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, imeAction = ImeAction.Done),
            )
            Button(
                onClick = {
                    signIn(email, password)
                    password = ""
                },
                enabled = email.isNotBlank() && password.isNotEmpty() && !ui.busy,
                modifier = Modifier.fillMaxWidth(),
            ) { Text(if (ui.busy) "正在登录…" else "登录") }
            TextButton(onClick = {
                resetError = null
                try {
                    context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("$SERVER/account/reset"))
                        .addCategory(Intent.CATEGORY_BROWSABLE))
                } catch (_: ActivityNotFoundException) {
                    resetError = "未找到浏览器。请在浏览器打开 $SERVER/account/reset"
                }
            }) { Text("找回密码") }
            Notice(resetError)
            Notice(ui.message)
        }
    }
}

@Composable
private fun Mine(account: Account, busy: Boolean, openWorkbench: () -> Unit, signOut: () -> Unit) {
    Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Text(account.nickname ?: account.email, style = MaterialTheme.typography.titleLarge)
        if (account.nickname != null) {
            Text(account.email, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        FilledTonalButton(onClick = openWorkbench, modifier = Modifier.fillMaxWidth(), enabled = !busy) {
            Text("工作台")
        }
        TextButton(onClick = signOut, enabled = !busy) { Text("退出登录") }
    }
}

@Composable
private fun SavedNotes(ui: SparkUi, select: (ReadingFlag) -> Unit, open: (SavedNote) -> Unit) {
    val notes = ui.savedNotes
    Column(Modifier.fillMaxSize()) {
        Row(Modifier.padding(horizontal = 20.dp, vertical = 6.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            for (flag in ReadingFlag.entries) {
                SparkChip(flag.label, ui.listFlag == flag, { select(flag) }, enabled = !ui.busy)
            }
        }
        when {
            ui.savedUnavailable -> Empty("当前服务器暂未开放云端收藏。")
            notes == null -> Unit
            notes.isEmpty() && !ui.busy -> Empty("这里还没有笔记。")
            else -> LazyColumn(contentPadding = PaddingValues(horizontal = 20.dp, vertical = 8.dp)) {
                items(notes, key = { it.scope + ":" + it.path }) { note ->
                    Column(
                        Modifier.fillMaxWidth().clickable(enabled = !ui.busy, role = Role.Button) { open(note) }
                            .padding(vertical = 12.dp),
                        verticalArrangement = Arrangement.spacedBy(4.dp),
                    ) {
                        Text(note.title.ifBlank { note.path.substringAfterLast('/') },
                            style = MaterialTheme.typography.titleMedium)
                        Text(if (note.scope == "private") "私有库" else "公共内容",
                            style = MaterialTheme.typography.labelMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                    HorizontalDivider()
                }
            }
        }
    }
}

@Composable
private fun CategoryPicker(selected: Category, choose: (Category) -> Unit) {
    LazyRow(
        contentPadding = PaddingValues(horizontal = 20.dp, vertical = 6.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        items(Category.entries) { category ->
            SparkChip(category.label, selected == category, { choose(category) })
        }
    }
}

@Composable
private fun Catalog(ui: SparkUi, listState: LazyListState, follow: (Subscription) -> Unit) {
    val visible = ui.subscriptions.filter { ui.category == Category.ALL || ui.category == it.category }
    LazyColumn(state = listState, contentPadding = PaddingValues(horizontal = 20.dp, vertical = 8.dp)) {
        if (visible.isEmpty() && !ui.busy && ui.message == null) {
            item { Empty("这个分类暂时没有订阅。") }
        }
        items(visible, key = Subscription::id) { subscription ->
            Row(Modifier.fillMaxWidth().padding(vertical = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text(subscription.name, style = MaterialTheme.typography.titleMedium)
                    Text(
                        if (subscription.removed) "${subscription.category.label} · 已移除" else subscription.category.label,
                        style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    if (subscription.description.isNotBlank()) {
                        Text(subscription.description, style = MaterialTheme.typography.bodyMedium)
                    }
                }
                TextButton(
                    enabled = !ui.busy && (!subscription.removed || subscription.following),
                    onClick = { follow(subscription) },
                ) { Text(if (subscription.following) "取消关注" else "关注") }
            }
            HorizontalDivider()
        }
    }
}

@Composable
private fun Latest(
    ui: SparkUi,
    listState: LazyListState,
    open: (Entry) -> Unit,
    more: () -> Unit,
    browse: () -> Unit,
) {
    val visible = ui.entries.filter { ui.category == Category.ALL || ui.category == Category.of(it.kind) }
    LazyColumn(state = listState, contentPadding = PaddingValues(horizontal = 20.dp, vertical = 8.dp)) {
        if (visible.isEmpty() && !ui.busy && ui.message == null) {
            item {
                Empty(if (ui.entries.isEmpty()) "关注有笔记的订阅后，内容会出现在这里。" else "已加载的内容里没有这个分类。")
                if (ui.entries.isEmpty()) TextButton(onClick = browse) { Text("去看订阅") }
            }
        }
        items(visible, key = Entry::path) { entry ->
            Column(
                Modifier.fillMaxWidth().clickable(role = Role.Button) { open(entry) }.padding(vertical = 12.dp),
                verticalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                Text(entry.title, style = MaterialTheme.typography.titleMedium)
                val metadata = listOf(Category.of(entry.kind).label, entry.subscriptionName, entry.date)
                    .filter(String::isNotBlank).joinToString(" · ")
                Text(metadata, style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            HorizontalDivider()
        }
        if (ui.nextBefore != null) item { TextButton(onClick = more, enabled = !ui.busy) { Text("加载更多") } }
    }
}

@Composable
private fun ReadingScreen(reader: Reader, busy: Boolean, toggleFlag: (ReadingFlag) -> Unit,
                          select: (Edition) -> Unit, openPrivate: (Entry) -> Unit) {
    Column(Modifier.fillMaxSize()) {
        if (reader.entry.isPodcast) {
            LazyRow(
                contentPadding = PaddingValues(horizontal = 20.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(Edition.entries) { edition ->
                    SparkChip(edition.label, reader.edition == edition, { select(edition) })
                }
            }
        }
        key(reader.entry.path, reader.edition) {
            Column(
                Modifier.align(Alignment.CenterHorizontally).widthIn(max = 720.dp).fillMaxSize()
                    .verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                Text(reader.entry.title, style = MaterialTheme.typography.headlineSmall)
                reader.flags?.let { flags ->
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        for (flag in ReadingFlag.entries) {
                            SparkChip(flag.label, flags[flag], { toggleFlag(flag) }, enabled = !busy)
                        }
                    }
                }
                Notice(reader.flagError)
                when (val content = reader.content) {
                    NoteContent.Loading -> LinearProgressIndicator(Modifier.fillMaxWidth())
                    NoteContent.Missing -> Empty(
                        if (reader.entry.isPodcast) "这一期暂时没有${reader.edition.label}。" else "这个文件暂时无法读取。",
                    )
                    is NoteContent.Markdown -> MarkdownNote(content.value, reader.entry) { href ->
                        if (reader.entry.scope == "private") {
                            privateMarkdownPath(reader.entry.path, href)?.let { path ->
                                openPrivate(privateEntry(path, path.substringAfterLast('/').substringBeforeLast('.')))
                            }
                        }
                    }
                    is NoteContent.Failure -> {
                        Notice(content.message)
                        TextButton(onClick = { select(reader.edition) }) { Text("重试") }
                    }
                }
            }
        }
    }
}

@Composable
private fun MarkdownNote(raw: String, entry: Entry, onRelativeLink: (String) -> Unit) {
    val context = LocalContext.current
    val color = MaterialTheme.colorScheme.onSurface.toArgb()
    val linkColor = MaterialTheme.colorScheme.primary.toArgb()
    val ruleColor = MaterialTheme.colorScheme.outlineVariant.toArgb()
    val relativeLink by rememberUpdatedState(onRelativeLink)
    val markwon = remember(context, linkColor, ruleColor) {
        Markwon.builder(context).usePlugin(object : AbstractMarkwonPlugin() {
            override fun configureTheme(builder: MarkwonTheme.Builder) {
                builder.linkColor(linkColor)
                    .headingTypeface(Typeface.DEFAULT_BOLD)
                    .headingTextSizeMultipliers(floatArrayOf(1.18f, 1.12f, 1.06f, 1f, 1f, 1f))
                    .headingBreakHeight(0)
                    .thematicBreakColor(ruleColor)
                    .blockQuoteColor(ruleColor)
            }

            override fun configureConfiguration(builder: MarkwonConfiguration.Builder) {
                builder.linkResolver { view, href ->
                    val url = Uri.parse(href)
                    if (url.scheme.equals("https", ignoreCase = true) && !url.host.isNullOrBlank()) {
                        try {
                            view.context.startActivity(Intent(Intent.ACTION_VIEW, url).addCategory(Intent.CATEGORY_BROWSABLE))
                        } catch (_: ActivityNotFoundException) {
                            // Keep the note visible if no browser is available.
                        }
                    } else if (url.scheme == null) {
                        relativeLink(href)
                    }
                }
            }
        }).build()
    }
    val markdown by produceState<Spanned?>(null, raw, entry, markwon) {
        value = withContext(Dispatchers.Default) { markwon.toMarkdown(readerMarkdown(raw, entry)) }
    }
    Box(Modifier.fillMaxWidth()) {
        val parsed = markdown
        if (parsed == null) LinearProgressIndicator(Modifier.fillMaxWidth()) else {
            AndroidView(
                factory = { TextView(it).apply { textSize = 17f; setLineSpacing(0f, 1.32f) } },
                update = {
                    it.setTextColor(color)
                    it.setLinkTextColor(linkColor)
                    if (it.tag !== parsed) {
                        it.tag = parsed
                        it.setTextIsSelectable(true)
                        markwon.setParsedMarkdown(it, parsed)
                        it.movementMethod = android.text.method.LinkMovementMethod.getInstance()
                    }
                },
                modifier = Modifier.fillMaxWidth(),
            )
        }
    }
}

@Composable
private fun Empty(text: String) {
    Text(text, style = MaterialTheme.typography.bodyLarge, color = MaterialTheme.colorScheme.onSurfaceVariant)
}

@Composable
private fun Notice(text: String?) {
    if (text == null) return
    SelectionContainer {
        Text(
            text, Modifier.fillMaxWidth().background(MaterialTheme.colorScheme.errorContainer, RoundedCornerShape(12.dp))
                .padding(12.dp),
            color = MaterialTheme.colorScheme.onErrorContainer,
        )
    }
}
