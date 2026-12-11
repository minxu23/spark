# Spark Android 本地原型

原生 Kotlin 和 Jetpack Compose 工程。连接 `https://spark.spark-cloud.dev/api/v1`，可登录现有 Spark 账号、按类型浏览和关注公共订阅，在「最新」阅读笔记并切换播客的小结、整理稿和文字记录。云端缺少某一稿件时，阅读页会显示对应的空状态。

## 工作台

在底部打开「工作台」，用当前账号在现有 Spark Cloud 提交任务。

- 会议整理支持会议链接和议题预览、粘贴文字记录、选择云端私有库里的 Markdown。可以选择文字记录、议题小结、整理稿和大会总结。
- 转写可选手机上的录音或音视频 HTTPS 直链，支持查看队列、暂停、续跑、停止批次和取消排队中的任务。
- 私人订阅支持播客和信息订阅、定时导入、手动选择候选条目和一次性处理。可以从订阅详情打开已保存的笔记。
- 「私有库」读取同一个 Spark 账号在网页端使用的云端 Markdown 文件。生成任务完成后，在工作台点右上角的「刷新」，再打开对应结果。

会议小结和整理稿使用 OpenRouter，录音转写使用 OpenAI。API 密钥在界面上遮盖，Android 客户端不持久保存。私人订阅填写的密钥按与网页版相同的授权交由服务器加密托管。

## 本机运行

1. 在 Android Studio 打开这个目录。Gradle JDK 选 17，并通过 SDK Manager 安装 Android SDK Platform 35。
2. 用 Device Manager 创建模拟器，或用 USB 连一部开启了 USB 调试的 Android 手机。
3. 选择 `app` 并点 Run。用已有 Spark 账号登录，在「订阅」关注播客，再到「最新」打开一期。
4. 分别打开三种稿件。每种稿件独立向服务器读取。彻底退出 App 进程后需要重新登录。

已有 JDK 17 和 SDK 时，可运行 `./gradlew testDebugUnitTest assembleDebug`。调试 APK 位于 `app/build/outputs/apk/debug/app-debug.apk`。单元测试使用隔离的 HTTP 测试服务器，不需要正式账号。

App 在当前进程内保存会话令牌。密码只用于登录请求。
