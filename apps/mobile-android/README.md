# Spark Android 本地原型

原生 Kotlin 和 Jetpack Compose 工程。连接 `https://spark.spark-cloud.dev/api/v1`，可登录现有 Spark 账号、按类型浏览和关注公共订阅，在「我的最新」切换播客的小结、整理稿和文字记录。公共和私有笔记的星标、稍后再读与网页共用云端收藏。登录页可以打开云端找回密码网页。

## 工作台

从「我的」进入「工作台」，用当前账号在现有 Spark Cloud 提交任务。

- 会议整理支持会议链接和议题预览、粘贴文字记录、选择云端私有库里的 Markdown。可以选择文字记录、议题小结、整理稿和大会总结。
- 转写可选手机上的录音或音视频 HTTPS 直链，支持查看队列、暂停、续跑、停止批次和取消排队中的任务。
- 私人订阅支持播客和信息订阅、定时导入、手动选择候选条目和一次性处理。可以从订阅详情打开已保存的笔记。
- 洞察和复盘可选私有库材料并设置报告模型。工作台会更新任务状态，完成后可直接打开同一账号私有库中的结果。

会议小结、整理稿和报告使用 OpenRouter，录音转写使用 OpenAI。支持账号设置的服务器可保存密钥与默认 OpenRouter 模型。Android 客户端不持久保存密钥。私人订阅单独填写托管密钥并确认授权。

## 本机运行

1. 在 Android Studio 打开这个目录。Gradle JDK 选 17，并通过 SDK Manager 安装 Android SDK Platform 35。
2. 用 Device Manager 创建模拟器，或用 USB 连一部开启了 USB 调试的 Android 手机。
3. 选择 `app` 并点 Run。用已有 Spark 账号登录，在「订阅」关注播客，再到「最新」打开一期。
4. 分别打开三种稿件。每种稿件独立向服务器读取。彻底退出 App 进程后需要重新登录。

已有 JDK 17 和 SDK 时，可运行 `./gradlew testDebugUnitTest assembleDebug`。调试 APK 位于 `app/build/outputs/apk/debug/app-debug.apk`。单元测试使用隔离的 HTTP 测试服务器，不需要正式账号。

App 在当前进程内保存会话令牌。密码只用于登录请求。
