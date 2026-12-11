# yt-dlp 下载服务

Spark 的外部工具。Spark 不导入它、不安装它、不自动启动它。用来在 FxTwitter 直链不可用时下载 X 贴文里的视频（规格-摘要目录模型视频四项 §4.4）。

安装（用户自己运行）：`./install.sh`。启动：`ytdlpctl start`。停止：`ytdlpctl stop`。

- 只听 127.0.0.1:8791，请求带 `Authorization: Bearer <密钥>`；密钥在 `~/services/yt-dlp/.api_key`，安装时复制一份到 `~/.spark/keys/ytdlp.key` 给 Spark 读。
- `POST /download` `{"url": 推文链接, "max_bytes": 上限}` → `{"id"}`；`GET /jobs/{id}` → `{"status", "file", "error"}`。
- 只写 `~/services/yt-dlp/downloads`，一小时后清掉；不写笔记库。不用 cookie。大小上限由服务执行。
