import Foundation

/// 管 Spark 服务（bin/spark-server）这个进程：端口上已经有 Spark（比如终端里开着的）就直接用，
/// 没有才自己启动。只有自己启动的才会在退出时停掉。
final class SparkServer {
    enum State: Equatable {
        case starting
        case running
        case failed(String)
    }

    struct Activity: Decodable {
        var jobs = 0
        var syncing = false
        /// 在同步什么：「推到 GitHub」「跟手机同步：拷到…」
        var syncs: [String]? = nil
        /// 上次看手机（数据线连着时每分钟看一眼发件箱）
        var phone: Phone? = nil
        init() {}
    }

    struct Phone: Decodable, Equatable {
        var device = ""
        var device_id = ""
        var at: Double = 0
        var ok = true
        var error = ""
        var saved = 0
        var tasks = 0
        var checking = false
    }

    static let defaultPort = 8760

    static func resolvePort(env: [String: String]) -> Int {
        guard let raw = env["SPARK_PORT"]?.trimmingCharacters(in: .whitespacesAndNewlines),
              let value = Int(raw), (1...65535).contains(value) else {
            return defaultPort
        }
        return value
    }

    static func resolveRepo(env: [String: String], bundleRepo: String?, home: String) -> String {
        if let raw = env["SPARK_REPO"]?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
            return raw
        }
        if let bundle = bundleRepo?.trimmingCharacters(in: .whitespacesAndNewlines), !bundle.isEmpty {
            return bundle
        }
        return home + "/Developer/spark"
    }

    static let port = resolvePort(env: ProcessInfo.processInfo.environment)
    static let baseURL = URL(string: "http://127.0.0.1:\(port)/")!
    static let logURL: URL = {
        let envHome = ProcessInfo.processInfo.environment["HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let homeURL = envHome.isEmpty ? FileManager.default.homeDirectoryForCurrentUser : URL(fileURLWithPath: envHome)
        return homeURL.appendingPathComponent("Library/Logs/Spark/server.log")
    }()

    private(set) var state = State.starting { didSet { if state != oldValue { onChange?() } } }
    private(set) var activity = Activity() { didSet { onChange?() } }
    var onChange: (() -> Void)?
    var ownsProcess: Bool { process != nil }

    private var process: Process?
    private var timer: Timer?
    let repo: String

    static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 10
        return URLSession(configuration: config)
    }()

    init() {
        repo = SparkServer.resolveRepo(
            env: ProcessInfo.processInfo.environment,
            bundleRepo: Bundle.main.object(forInfoDictionaryKey: "SparkRepo") as? String,
            home: NSHomeDirectory()
        )
    }

    func start() {
        state = .starting
        probe { [weak self] alive in
            guard let self else { return }
            if alive {
                self.state = .running
            } else {
                self.spawn()
            }
            self.watch()
        }
    }

    func restart() {
        guard let process else { return }
        process.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                self?.process = nil
                self?.start()
            }
        }
        state = .starting
        process.terminate()
    }

    func stop() {
        guard let process else { return }
        process.terminationHandler = nil
        process.terminate()
        process.waitUntilExit()
        self.process = nil
    }

    private func spawn() {
        // 启动入口是 bin/spark-server（D5）；spark.py 只是调同一个入口的兼容壳
        guard FileManager.default.fileExists(atPath: repo + "/bin/spark-server") else {
            state = .failed("找不到 \(repo)/bin/spark-server。仓库搬过位置的话，重新运行 tools/make_app.sh。")
            return
        }
        let logs = SparkServer.logURL
        try? FileManager.default.createDirectory(at: logs.deletingLastPathComponent(), withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: logs.path) {
            FileManager.default.createFile(atPath: logs.path, contents: nil)
        }
        guard let log = try? FileHandle(forWritingTo: logs) else {
            state = .failed("打不开日志文件 \(logs.path)")
            return
        }
        log.seekToEndOfFile()

        // 从 Finder 打开的 App 只有系统默认的 PATH，经登录 shell 启动才找得到 python3、ffmpeg 这些
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/zsh")
        let cmd = SparkServer.port == SparkServer.defaultPort
            ? "exec python3 bin/spark-server"
            : "exec python3 bin/spark-server --port \(SparkServer.port)"
        p.arguments = ["-ilc", cmd]
        p.currentDirectoryURL = URL(fileURLWithPath: repo)
        var env = ProcessInfo.processInfo.environment
        env["SPARK_NO_BROWSER"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        p.environment = env
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = log
        p.standardError = log
        p.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                self?.process = nil
                self?.state = .failed(SparkServer.logTail())
            }
        }
        do {
            try p.run()
            process = p
        } catch {
            state = .failed("启动失败：\(error.localizedDescription)")
        }
    }

    /// 启动中等服务起来；起来之后每 5 秒问一次有没有任务在跑
    private func watch() {
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] t in
            guard let self else { return }
            switch self.state {
            case .starting:
                self.probe { alive in
                    if alive, self.state == .starting { self.state = .running }
                }
            case .running:
                t.invalidate()
                self.pollActivity()
                self.timer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { _ in self.pollActivity() }
            case .failed:
                t.invalidate()
            }
        }
    }

    private func probe(_ done: @escaping (Bool) -> Void) {
        let url = SparkServer.baseURL.appendingPathComponent("api/apps")
        SparkServer.session.dataTask(with: url) { _, response, _ in
            let ok = (response as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { done(ok) }
        }.resume()
    }

    private func pollActivity() {
        let url = SparkServer.baseURL.appendingPathComponent("api/activity")
        SparkServer.session.dataTask(with: url) { [weak self] data, _, _ in
            let value = data.flatMap { try? JSONDecoder().decode(Activity.self, from: $0) }
            DispatchQueue.main.async { self?.activity = value ?? Activity() }
        }.resume()
    }

    private static func logTail() -> String {
        let text = (try? String(contentsOf: logURL, encoding: .utf8)) ?? ""
        let plain = text.replacingOccurrences(of: "\u{1B}\\[[0-9;]*m", with: "", options: .regularExpression)
        return plain.split(separator: "\n").suffix(12).joined(separator: "\n")
    }
}
