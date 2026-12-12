import Foundation

struct CloudResponse {
    let status: Int
    let body: Data
    let headers: [String: String]   // 键小写
}

/// 一次请求的会话代理：不跟随重定向（Authorization 头不会被带到别的主机，拒绝后收到的是 3xx 响应，按 .redirect 处理）；
/// 响应头一到就看长度，声明的长度超过上限直接取消、不下载；没有声明长度的，收到的超过上限就取消
final class CloudCollector: NSObject, URLSessionDataDelegate {
    private let maxBytes: Int
    private let lock = NSLock()
    private var data = Data()
    private var response: HTTPURLResponse?
    private var failure: Error?
    private var continuation: CheckedContinuation<(Data, HTTPURLResponse), Error>?

    init(maxBytes: Int) { self.maxBytes = maxBytes }

    func start(_ c: CheckedContinuation<(Data, HTTPURLResponse), Error>) {
        lock.lock(); continuation = c; lock.unlock()
    }

    private func setFailure(_ e: Error) {
        lock.lock(); if failure == nil { failure = e }; lock.unlock()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        guard let h = response as? HTTPURLResponse else { setFailure(CloudError.badResponse); completionHandler(.cancel); return }
        lock.lock(); self.response = h; lock.unlock()
        if (300..<400).contains(h.statusCode) { setFailure(CloudError.redirect); completionHandler(.cancel); return }
        if h.expectedContentLength > Int64(maxBytes) { setFailure(CloudError.badResponse); completionHandler(.cancel); return }
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive chunk: Data) {
        lock.lock()
        data.append(chunk)
        let over = data.count > maxBytes
        lock.unlock()
        if over { setFailure(CloudError.badResponse); dataTask.cancel() }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        lock.lock()
        let c = continuation; continuation = nil
        let fail = failure, h = response, d = data
        lock.unlock()
        guard let c else { return }
        if let fail { c.resume(throwing: fail); return }
        if let e = error as? URLError {
            switch e.code {
            case .serverCertificateUntrusted, .serverCertificateHasBadDate, .serverCertificateHasUnknownRoot,
                 .serverCertificateNotYetValid, .clientCertificateRejected, .secureConnectionFailed:
                c.resume(throwing: CloudError.tls)
            case .cancelled: c.resume(throwing: CancellationError())
            default: c.resume(throwing: CloudError.network)
            }
            return
        }
        if error != nil { c.resume(throwing: CloudError.network); return }
        guard let h else { c.resume(throwing: CloudError.badResponse); return }
        c.resume(returning: (d, h))
    }
}

enum CloudHTTP {
    /// 只许 https；http 只给回环地址（Release 也一样）。send 和 download 共用这一处
    static func requireAllowedURL(_ spec: CloudRequestSpec) throws {
        let host = spec.url.host(percentEncoded: false) ?? ""
        guard spec.url.scheme == "https" || (spec.url.scheme == "http" && CloudAddress.loopbackHosts.contains(host)) else { throw CloudError.network }
    }

    /// maxBytes：响应体上限。头里声明的长度超了直接放弃（不下载）；没有声明长度的，收到超过就中止
    static func send(_ spec: CloudRequestSpec, maxBytes: Int = 8_000_000) async throws -> CloudResponse {
        #if DEBUG
        if Fixture.isOn { return try CloudFixtureStub.respond(spec) }
        #endif
        try NetGate.check()      // 样例库模式不联网（上面的 DEBUG 分支是本地替身，不发请求）
        try requireAllowedURL(spec)
        var req = URLRequest(url: spec.url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: spec.timeout ?? CloudRequest.timeout)
        req.httpMethod = spec.method
        for (k, v) in spec.headers { req.setValue(v, forHTTPHeaderField: k) }
        req.httpBody = spec.body
        let cfg = URLSessionConfiguration.ephemeral     // 不落盘：没有缓存、Cookie、凭据存储
        cfg.timeoutIntervalForRequest = spec.timeout ?? CloudRequest.timeout
        cfg.timeoutIntervalForResource = spec.timeout ?? CloudRequest.timeout
        cfg.waitsForConnectivity = false
        cfg.urlCache = nil
        cfg.httpCookieStorage = nil
        cfg.urlCredentialStorage = nil
        cfg.httpShouldSetCookies = false
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        // 系统证书校验照常：代理里不处理证书质询，不自签、不关校验
        let collector = CloudCollector(maxBytes: maxBytes)
        let session = URLSession(configuration: cfg, delegate: collector, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let task = session.dataTask(with: req)
        let (data, http): (Data, HTTPURLResponse) = try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { c in
                collector.start(c)
                task.resume()
            }
        } onCancel: { task.cancel() }
        var lower: [String: String] = [:]
        for (k, v) in http.allHeaderFields { if let k = k as? String, let v = v as? String { lower[k.lowercased()] = v } }
        return CloudResponse(status: http.statusCode, body: data, headers: lower)
    }
}


// MARK: 下载到本机文件（导出我的数据）

/// 下载好的文件：在临时目录里，调用的人负责移走或删掉
struct CloudDownload: Equatable {
    let file: URL
    let filename: String
}

/// 下载任务的代理。数据由系统直接写进临时文件，不进内存。不跟随重定向。
/// 状态码不是 2xx：读出（最多 64 KB 的）错误体，按服务端的错误格式抛 CloudError，临时文件删掉
final class CloudDownloader: NSObject, URLSessionDownloadDelegate {
    private let progress: @Sendable (Int64) -> Void
    private let lock = NSLock()
    private var continuation: CheckedContinuation<CloudDownload, Error>?
    private var result: Result<CloudDownload, Error>?
    private var redirected = false

    init(progress: @escaping @Sendable (Int64) -> Void) { self.progress = progress }

    func start(_ c: CheckedContinuation<CloudDownload, Error>) {
        lock.lock(); continuation = c; lock.unlock()
    }

    private func finish(_ r: Result<CloudDownload, Error>) {
        lock.lock()
        if result == nil { result = r }
        lock.unlock()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        lock.lock(); redirected = true; lock.unlock()
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didWriteData bytesWritten: Int64,
                    totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {
        progress(totalBytesWritten)
    }

    /// 系统在这个函数返回后就删掉它的临时文件，所以必须在这里移走
    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo location: URL) {
        guard let h = downloadTask.response as? HTTPURLResponse else { finish(.failure(CloudError.badResponse)); return }
        if (300..<400).contains(h.statusCode) { finish(.failure(CloudError.redirect)); return }
        if !(200..<300).contains(h.statusCode) {
            let body = (try? FileHandle(forReadingFrom: location))?.readData(ofLength: 65_536) ?? Data()
            var lower: [String: String] = [:]
            for (k, v) in h.allHeaderFields { if let k = k as? String, let v = v as? String { lower[k.lowercased()] = v } }
            finish(.failure(CloudText.parseError(status: h.statusCode, body: body, retryAfter: lower["retry-after"])))
            return
        }
        let dest = FileManager.default.temporaryDirectory.appendingPathComponent("spark-export-" + UUID().uuidString + ".zip")
        do {
            try FileManager.default.moveItem(at: location, to: dest)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dest.path)
            finish(.success(CloudDownload(file: dest, filename: CloudDownloadName.parse(h.value(forHTTPHeaderField: "Content-Disposition")))))
        } catch {
            finish(.failure(CloudError.network))
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        lock.lock()
        let c = continuation; continuation = nil
        var r = result
        let redirect = redirected
        lock.unlock()
        guard let c else { return }
        if r == nil {
            if let e = error as? URLError {
                switch e.code {
                case .serverCertificateUntrusted, .serverCertificateHasBadDate, .serverCertificateHasUnknownRoot,
                     .serverCertificateNotYetValid, .clientCertificateRejected, .secureConnectionFailed: r = .failure(CloudError.tls)
                case .cancelled: r = .failure(redirect ? CloudError.redirect : CancellationError())
                default: r = .failure(CloudError.network)
                }
            } else if error != nil {
                r = .failure(CloudError.network)
            } else {
                r = .failure(redirect ? CloudError.redirect : CloudError.badResponse)     // 3xx 没有文件可下
            }
        }
        c.resume(with: r ?? .failure(CloudError.badResponse))
    }
}

extension CloudHTTP {
    /// 下载 spec 的响应到临时文件，不整个读进内存。progress 收到的是已下载的字节数（在后台线程调）。
    /// 任务被取消：抛 CancellationError，临时文件由系统删掉。不写日志，不记文件内容
    static func download(_ spec: CloudRequestSpec, progress: @escaping @Sendable (Int64) -> Void = { _ in }) async throws -> CloudDownload {
        #if DEBUG
        if Fixture.isOn { throw CloudError.offlineFixture }
        #endif
        try NetGate.check()
        try requireAllowedURL(spec)
        var req = URLRequest(url: spec.url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: spec.timeout ?? CloudRequest.timeout)
        req.httpMethod = spec.method
        for (k, v) in spec.headers { req.setValue(v, forHTTPHeaderField: k) }
        req.httpBody = spec.body
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = spec.timeout ?? CloudRequest.timeout       // 两次收到数据之间最多等多久
        cfg.timeoutIntervalForResource = 4 * 3600                                  // 整个下载最多 4 小时
        cfg.waitsForConnectivity = false
        cfg.urlCache = nil
        cfg.httpCookieStorage = nil
        cfg.urlCredentialStorage = nil
        cfg.httpShouldSetCookies = false
        cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
        let downloader = CloudDownloader(progress: progress)
        let session = URLSession(configuration: cfg, delegate: downloader, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let task = session.downloadTask(with: req)
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { c in
                downloader.start(c)
                task.resume()
            }
        } onCancel: { task.cancel() }
    }
}
