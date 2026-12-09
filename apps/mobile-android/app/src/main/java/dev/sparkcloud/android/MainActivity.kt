@file:OptIn(androidx.compose.material3.ExperimentalMaterial3Api::class)

package dev.sparkcloud.android

import android.content.ActivityNotFoundException
import android.content.Intent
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
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.lightColorScheme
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
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import io.noties.markwon.AbstractMarkwonPlugin
import io.noties.markwon.Markwon
import io.noties.markwon.MarkwonConfiguration
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

class MainActivity : ComponentActivity() {
    private val viewModel: SparkViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent {
            MaterialTheme(colorScheme = sparkColors) {
                val ui by viewModel.state.collectAsStateWithLifecycle()
                SparkApp(ui, viewModel)
            }
        }
    }
}

private val sparkColors = lightColorScheme(
    primary = Color(0xFF225843),
    onPrimary = Color.White,
    primaryContainer = Color(0xFFD8EADF),
    onPrimaryContainer = Color(0xFF163D2D),
    background = Color(0xFFF7F9F4),
    onBackground = Color(0xFF18241C),
    surface = Color(0xFFF7F9F4),
    onSurface = Color(0xFF18241C),
    surfaceVariant = Color(0xFFE6EDE6),
    onSurfaceVariant = Color(0xFF46554B),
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
    BackHandler(enabled = reader != null) { model.closeReader() }
    Scaffold(
        topBar = {
            if (reader != null) {
                TopAppBar(
                    title = { Text(reader.entry.subscriptionName.ifBlank { "笔记" }, maxLines = 1) },
                    navigationIcon = { TextButton(onClick = model::closeReader) { Text("返回") } },
                )
            } else {
                TopAppBar(
                    title = { Text("Spark", fontFamily = FontFamily.Serif, fontWeight = FontWeight.Bold) },
                    actions = {
                        TextButton(onClick = model::refresh, enabled = !ui.busy) { Text("刷新") }
                        TextButton(onClick = model::signOut, enabled = !ui.busy) { Text("退出") }
                    },
                )
            }
        },
        bottomBar = {
            if (reader == null) {
                NavigationBar {
                    for (screen in Screen.entries) {
                        NavigationBarItem(
                            selected = ui.screen == screen,
                            enabled = !ui.busy,
                            onClick = { model.navigate(screen) },
                            icon = {
                                Text(when (screen) {
                                    Screen.LATEST -> "◉"
                                    Screen.CATALOG -> "▤"
                                    Screen.WORKBENCH -> "▦"
                                })
                            },
                            label = { Text(screen.label) },
                        )
                    }
                }
            }
        },
    ) { insets ->
        Column(Modifier.fillMaxSize().padding(insets)) {
            if (reader != null) {
                ReadingScreen(reader, select = { model.open(reader.entry, it) }, openPrivate = { model.open(it) })
            } else {
                Text(
                    ui.account.nickname ?: ui.account.email,
                    modifier = Modifier.padding(horizontal = 20.dp),
                    style = MaterialTheme.typography.labelLarge,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                if (ui.screen != Screen.WORKBENCH) CategoryPicker(ui.category, model::choose)
                if (ui.busy) LinearProgressIndicator(Modifier.fillMaxWidth())
                Notice(ui.message)
                when (ui.screen) {
                    Screen.CATALOG -> Catalog(ui, catalogList, model::follow)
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
            Notice(ui.message)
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
            FilterChip(selected = selected == category, onClick = { choose(category) },
                label = { Text(category.label) })
        }
    }
}

@Composable
private fun Catalog(ui: SparkUi, listState: LazyListState, follow: (Subscription) -> Unit) {
    val visible = ui.subscriptions.filter { ui.category == Category.ALL || ui.category == it.category }
    LazyColumn(state = listState, contentPadding = PaddingValues(20.dp), verticalArrangement = Arrangement.spacedBy(9.dp)) {
        if (visible.isEmpty() && !ui.busy && ui.message == null) {
            item { Empty("这个分类暂时没有订阅。") }
        }
        items(visible, key = Subscription::id) { subscription ->
            Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant)) {
                Row(Modifier.fillMaxWidth().padding(14.dp), verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                        Text(subscription.name, style = MaterialTheme.typography.titleMedium)
                        Text(
                            if (subscription.removed) "${subscription.category.label} · 已移除" else subscription.category.label,
                            style = MaterialTheme.typography.labelMedium,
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
            }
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
    LazyColumn(state = listState, contentPadding = PaddingValues(20.dp), verticalArrangement = Arrangement.spacedBy(9.dp)) {
        if (visible.isEmpty() && !ui.busy && ui.message == null) {
            item {
                Empty(if (ui.entries.isEmpty()) "关注有笔记的订阅后，内容会出现在这里。" else "已加载的内容里没有这个分类。")
                if (ui.entries.isEmpty()) TextButton(onClick = browse) { Text("去看订阅") }
            }
        }
        items(visible, key = Entry::path) { entry ->
            Card(
                onClick = { open(entry) },
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant),
            ) {
                Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    val metadata = listOf(Category.of(entry.kind).label, entry.subscriptionName, entry.date)
                        .filter(String::isNotBlank).joinToString(" · ")
                    Text(metadata, style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.primary)
                    Text(entry.title, style = MaterialTheme.typography.titleLarge)
                }
            }
        }
        if (ui.nextBefore != null) item { TextButton(onClick = more, enabled = !ui.busy) { Text("加载更多") } }
    }
}

@Composable
private fun ReadingScreen(reader: Reader, select: (Edition) -> Unit, openPrivate: (Entry) -> Unit) {
    Column(Modifier.fillMaxSize()) {
        if (reader.entry.isPodcast) {
            LazyRow(
                contentPadding = PaddingValues(horizontal = 20.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(Edition.entries) { edition ->
                    FilterChip(selected = reader.edition == edition, onClick = { select(edition) },
                        label = { Text(edition.label) })
                }
            }
        }
        key(reader.entry.path, reader.edition) {
            Column(
                Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 16.dp),
                verticalArrangement = Arrangement.spacedBy(14.dp),
            ) {
                Text(reader.entry.title, style = MaterialTheme.typography.headlineSmall)
                when (val content = reader.content) {
                    NoteContent.Loading -> LinearProgressIndicator(Modifier.fillMaxWidth())
                    NoteContent.Missing -> Empty(
                        if (reader.entry.isPodcast) "这一期暂时没有${reader.edition.label}。" else "这个文件暂时无法读取。",
                    )
                    is NoteContent.Markdown -> MarkdownNote(content.value) { href ->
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

private val headerBlock = Regex("""^\uFEFF?---[ \t]*\r?\n[A-Za-z_][\w-]*:[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)""")

@Composable
private fun MarkdownNote(raw: String, onRelativeLink: (String) -> Unit) {
    val context = LocalContext.current
    val color = MaterialTheme.colorScheme.onSurface.toArgb()
    val linkColor = MaterialTheme.colorScheme.primary.toArgb()
    val relativeLink by rememberUpdatedState(onRelativeLink)
    val markwon = remember(context) {
        Markwon.builder(context).usePlugin(object : AbstractMarkwonPlugin() {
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
    val markdown by produceState<Spanned?>(null, raw, markwon) {
        value = withContext(Dispatchers.Default) { markwon.toMarkdown(raw.replaceFirst(headerBlock, "")) }
    }
    Box(Modifier.fillMaxWidth()) {
        val parsed = markdown
        if (parsed == null) LinearProgressIndicator(Modifier.fillMaxWidth()) else {
            AndroidView(
                factory = { TextView(it).apply { textSize = 17f; setLineSpacing(3f, 1.19f) } },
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
