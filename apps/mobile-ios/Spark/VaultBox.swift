import CommonCrypto
import CryptoKit
import Foundation

/// 保险箱的格式（docs/方案-保险箱.md §3）：读写和电脑 core/vault_box.py 同一份格式。
/// 这个文件只用 Foundation、CryptoKit、CommonCrypto，不碰界面、钥匙串和笔记库：
/// tests/test_vault_box_ios.py 用 swiftc 单独编它，跟 Python 互相加解密，再测输错计时和自动锁。
///
/// - 包密钥：密码先做 NFC 规范化，PBKDF2-HMAC-SHA256（迭代次数、盐从 .vault.json 读），32 字节。
/// - .vault.json 里的数据密钥：AES-256-GCM，AAD 固定「SPKVAULT1」。
/// - 文章文件：「SPKENC1」+ 12 字节 nonce + 密文 + 16 字节标签；AAD 是「SPKENC1」+ 文件 id 的 UTF-8。
/// 格式不对、版本更高、标签对不上都抛 VaultBoxError，不返回半截明文。
enum VaultBox {
    static let folder = "Spark/保险箱"
    static let headerName = ".vault.json"
    static let fileSuffix = ".spark-enc"
    static let conflictSuffix = ".conflict.spark-enc"

    static let version = 1
    static let kdfName = "pbkdf2-sha256"
    static let magic = Data("SPKENC1".utf8)
    static let wrapAAD = Data("SPKVAULT1".utf8)
    static let nonceSize = 12
    static let tagSize = 16
    static let keySize = 32
    static let saltSize = 16
    /// 迭代次数的范围（同 core/vault_box.py 的 MIN_ITERATIONS、MAX_ITERATIONS）：太少不安全；
    /// 上限防坏文件写个天文数字把 App 卡死
    static let iterationsRange = 100_000...10_000_000

    #if SPARK_VAULT_TEST
    /// 只给测试用（同 Python 的 allow_weak_kdf）：放行少于 100000 次的迭代，测试向量用 1000。
    /// 这个开关只在编译时加 -D SPARK_VAULT_TEST 才有（tests/test_vault_box_ios.py），App 的构建里不存在
    nonisolated(unsafe) static var allowWeakKDF = false
    #endif

    static func iterationsOK(_ n: Int) -> Bool {
        if iterationsRange.contains(n) { return true }
        #if SPARK_VAULT_TEST
        if allowWeakKDF, n >= 1, n <= iterationsRange.upperBound { return true }
        #endif
        return false
    }

    // MARK: 密钥

    /// 密码 → 包密钥。密码先做 NFC 规范化（同一个字在不同输入法下可能是不同的码点序列）
    static func deriveKey(password: String, salt: Data, iterations: Int) throws -> SymmetricKey {
        guard iterationsOK(iterations) else { throw VaultBoxError.badHeader("迭代次数 \(iterations) 不在允许的范围内") }
        guard !salt.isEmpty else { throw VaultBoxError.badHeader("盐是空的") }
        let pw = Data(password.precomposedStringWithCanonicalMapping.utf8)
        var out = [UInt8](repeating: 0, count: keySize)
        let status = pw.withUnsafeBytes { p in
            salt.withUnsafeBytes { s in
                CCKeyDerivationPBKDF(CCPBKDFAlgorithm(kCCPBKDF2),
                                     p.baseAddress?.assumingMemoryBound(to: CChar.self), pw.count,
                                     s.baseAddress?.assumingMemoryBound(to: UInt8.self), salt.count,
                                     CCPseudoRandomAlgorithm(kCCPRFHmacAlgSHA256), UInt32(iterations),
                                     &out, out.count)
            }
        }
        defer { _ = out.withUnsafeMutableBytes { memset_s($0.baseAddress, $0.count, 0, $0.count) } }
        guard status == kCCSuccess else { throw VaultBoxError.badHeader("PBKDF2 出错（\(status)）") }
        return SymmetricKey(data: out)
    }

    /// 用密码解开 .vault.json 里的数据密钥。密码不对（标签对不上）抛 wrongPassword
    static func unlock(_ header: VaultBoxHeader, password: String) throws -> SymmetricKey {
        let wrapKey = try deriveKey(password: password, salt: header.salt, iterations: header.iterations)
        let raw: Data
        do {
            raw = try open(key: wrapKey, nonce: header.wrapNonce, ciphertext: header.wrapCiphertext, tag: header.wrapTag, aad: wrapAAD)
        } catch VaultBoxError.tagMismatch {
            throw VaultBoxError.wrongPassword
        }
        guard raw.count == keySize else { throw VaultBoxError.badHeader("数据密钥长度是 \(raw.count) 字节，应该是 \(keySize)") }
        return SymmetricKey(data: raw)
    }

    /// 用密码把数据密钥包起来，做成 .vault.json 的内容。手机这一期不建保险箱，测试和样例库用
    static func wrap(dataKey: SymmetricKey, password: String, salt: Data, iterations: Int, nonce: Data? = nil) throws -> VaultBoxHeader {
        let wrapKey = try deriveKey(password: password, salt: salt, iterations: iterations)
        let raw = dataKey.withUnsafeBytes { Data($0) }
        let (n, ct, tag) = try seal(key: wrapKey, plaintext: raw, aad: wrapAAD, nonce: nonce)
        return VaultBoxHeader(version: version, iterations: iterations, salt: salt, wrapNonce: n, wrapCiphertext: ct, wrapTag: tag)
    }

    /// 密码的限制（同电脑：不能为空；另加不超过 1024 个字符）
    static let passwordMaxChars = 1024

    static func checkNewPassword(_ password: String) throws {
        guard !password.isEmpty else { throw VaultBoxError.badPassword("密码不能为空") }
        // 同电脑端：按 Unicode 码点数（不是字形数）；原文和 NFC 后都不能超过上限
        guard password.unicodeScalars.count <= passwordMaxChars, password.precomposedStringWithCanonicalMapping.unicodeScalars.count <= passwordMaxChars else { throw VaultBoxError.badPassword("密码太长（最多 \(passwordMaxChars) 个字符）") }
    }

    /// 系统随机数（SystemRandomNumberGenerator，苹果平台上是 arc4random，密码学上够用）
    private static func randomData(_ n: Int) -> Data {
        var g = SystemRandomNumberGenerator()
        return Data((0..<n).map { _ in UInt8.random(in: 0...255, using: &g) })
    }

    /// 新建保险箱：数据密钥 32 字节、盐 16 字节、nonce 12 字节都是随机的。返回要写进 .vault.json 的头和数据密钥。
    /// 写盘由调用方做；这里建完用密码解一次核对
    static func create(password: String, iterations: Int = 600_000) throws -> (header: VaultBoxHeader, dataKey: SymmetricKey) {
        try checkNewPassword(password)
        guard iterationsOK(iterations) else { throw VaultBoxError.badHeader("迭代次数 \(iterations) 不在允许的范围内") }
        let dataKey = SymmetricKey(data: randomData(keySize))
        let header = try wrap(dataKey: dataKey, password: password, salt: randomData(saltSize), iterations: iterations)
        guard try keyBytes(unlock(header, password: password)) == keyBytes(dataKey) else { throw VaultBoxError.badHeader("新建后核对不一致") }
        return (header, dataKey)
    }

    /// 改密码：用旧密码解出数据密钥，迭代次数沿用，换新盐、新 nonce 重新包；换完用新密码解新头，数据密钥逐字节等于旧的。
    /// sample：保险箱里的一篇（文件 id 和文件体）。给了就再用新头解出的数据密钥解一次这篇，解不开抛错，不返回新头
    /// （防止头换了、数据密钥却不对，文章从此打不开）。
    /// 调用方必须自己传 sample：保险箱里有文章时一定要传一篇；只有保险箱里一篇都没有时才传 nil（没有默认值，免得漏传就跳过自检）。
    /// 旧密码不对抛 wrongPassword，不改任何东西。写盘由调用方做（原子替换）
    static func rekey(_ header: VaultBoxHeader, old: String, new: String, sample: (fileID: String, blob: Data)?) throws -> VaultBoxHeader {
        try checkNewPassword(new)
        let dataKey = try unlock(header, password: old)
        let fresh = try wrap(dataKey: dataKey, password: new, salt: randomData(saltSize), iterations: header.iterations)
        let newKey = try unlock(fresh, password: new)
        guard keyBytes(newKey) == keyBytes(dataKey) else { throw VaultBoxError.badHeader("改密码后核对不一致") }
        if let sample { _ = try decrypt(sample.blob, fileID: sample.fileID, key: newKey) }
        return fresh
    }

    private static func keyBytes(_ k: SymmetricKey) -> Data { k.withUnsafeBytes { Data($0) } }

    // MARK: 文章文件

    static func aad(fileID: String) -> Data { magic + Data(fileID.utf8) }

    /// file_id 必须是 16 位小写十六进制（同 core/vault_box.py 的 ^[0-9a-f]{16}$）：读写、拼路径前都查，防路径穿越
    static func isValidFileID(_ id: String) -> Bool {
        id.utf8.count == 16 && id.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    static func checkFileID(_ id: String) throws {
        guard isValidFileID(id) else { throw VaultBoxError.badFile("file_id 不是 16 位小写十六进制") }
    }

    /// 一篇在笔记库里的路径。file_id 不合格就报错
    static func path(fileID: String) throws -> String {
        try checkFileID(fileID)
        return folder + "/" + fileID + fileSuffix
    }

    /// 明文 → 文件体
    static func encrypt(_ plaintext: Data, fileID: String, key: SymmetricKey, nonce: Data? = nil) throws -> Data {
        try checkFileID(fileID)
        let (n, ct, tag) = try seal(key: key, plaintext: plaintext, aad: aad(fileID: fileID), nonce: nonce)
        return magic + n + ct + tag
    }

    /// 文件体 → 明文。魔数不对、太短、标签对不上都抛错
    static func decrypt(_ body: Data, fileID: String, key: SymmetricKey) throws -> Data {
        try checkFileID(fileID)
        let b = Data(body)   // 下标从 0 开始
        let prefix = Data("SPKENC".utf8)
        guard b.count >= prefix.count, b.prefix(prefix.count) == prefix else { throw VaultBoxError.badFile("开头不是 SPKENC") }
        guard b.count > prefix.count else { throw VaultBoxError.badFile("文件太短") }
        let ver = b[prefix.count]
        if ver != UInt8(ascii: "1") {
            if (UInt8(ascii: "2")...UInt8(ascii: "9")).contains(ver) { throw VaultBoxError.newerVersion(Int(ver - UInt8(ascii: "0"))) }
            throw VaultBoxError.badFile("开头不是 SPKENC1")
        }
        guard b.count >= magic.count + nonceSize + tagSize else { throw VaultBoxError.badFile("文件太短（\(b.count) 字节）") }
        let nonce = b.subdata(in: magic.count..<(magic.count + nonceSize))
        let ct = b.subdata(in: (magic.count + nonceSize)..<(b.count - tagSize))
        let tag = b.subdata(in: (b.count - tagSize)..<b.count)
        return try open(key: key, nonce: nonce, ciphertext: ct, tag: tag, aad: aad(fileID: fileID))
    }

    /// 解出来的明文转成文字：不是合法 UTF-8 就报错，不做有损解码
    static func text(_ plaintext: Data) throws -> String {
        guard let s = String(data: plaintext, encoding: .utf8) else { throw VaultBoxError.badFile("解出来的不是 UTF-8 文字") }
        return s
    }

    /// 文件名 → 文件 id：<id>.spark-enc、<id>.conflict.spark-enc（同步冲突留下的另一份，§7）。
    /// id 同 core/vault_box.py：16 位小写十六进制。别的返回 nil
    static func fileID(name: String) -> String? {
        guard name.hasSuffix(fileSuffix) else { return nil }
        let stem = String(name.dropLast((name.hasSuffix(conflictSuffix) ? conflictSuffix : fileSuffix).count))
        return isValidFileID(stem) ? stem : nil
    }

    static func isConflict(name: String) -> Bool { name.hasSuffix(conflictSuffix) }

    // MARK: AES-256-GCM

    static func seal(key: SymmetricKey, plaintext: Data, aad: Data, nonce: Data? = nil) throws -> (nonce: Data, ciphertext: Data, tag: Data) {
        if let nonce, nonce.count != nonceSize { throw VaultBoxError.badFile("nonce 不是 \(nonceSize) 字节") }
        let n: AES.GCM.Nonce
        do { n = try nonce.map { try AES.GCM.Nonce(data: $0) } ?? AES.GCM.Nonce() } catch { throw VaultBoxError.badFile("nonce 不是 12 字节") }
        let box = try AES.GCM.seal(plaintext, using: key, nonce: n, authenticating: aad)
        return (Data(n), box.ciphertext, box.tag)
    }

    static func open(key: SymmetricKey, nonce: Data, ciphertext: Data, tag: Data, aad: Data) throws -> Data {
        guard nonce.count == nonceSize else { throw VaultBoxError.badFile("nonce 不是 \(nonceSize) 字节") }
        guard tag.count == tagSize else { throw VaultBoxError.badFile("标签不是 \(tagSize) 字节") }
        do {
            let box = try AES.GCM.SealedBox(nonce: AES.GCM.Nonce(data: nonce), ciphertext: ciphertext, tag: tag)
            return try AES.GCM.open(box, using: key, authenticating: aad)
        } catch {
            throw VaultBoxError.tagMismatch
        }
    }
}

enum VaultBoxError: Error, Equatable, LocalizedError {
    case badHeader(String)
    case newerVersion(Int)
    case wrongPassword
    case badFile(String)
    case tagMismatch
    case badPassword(String)

    var errorDescription: String? {
        switch self {
        case .badHeader(let s): return "保险箱头（.vault.json）格式不对：\(s)"
        case .newerVersion(let v): return "保险箱的格式版本是 \(v)，比这个 App 认得的新。请先更新 App。"
        case .wrongPassword: return "密码不对"
        case .badFile(let s): return "这篇的文件格式不对：\(s)"
        case .badPassword(let s): return s
        case .tagMismatch: return "这篇校验没通过：文件被改过、损坏了，或者不是这个保险箱的"
        }
    }
}

/// .vault.json（§3.3）：明文 JSON，二进制用标准 base64。
/// 字段名同电脑端 core/vault_box.py；kdf.algorithm 不是 pbkdf2-sha256 就报错。
/// {"version": 1,
///  "kdf": {"algorithm": "pbkdf2-sha256", "iterations": 600000, "salt": "<b64>"},
///  "wrapped_key": {"nonce": "<b64>", "ciphertext": "<b64>", "tag": "<b64>"}}
struct VaultBoxHeader: Equatable {
    var version: Int
    var iterations: Int
    var salt: Data
    var wrapNonce: Data
    var wrapCiphertext: Data
    var wrapTag: Data

    static func parse(_ data: Data) throws -> VaultBoxHeader {
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw VaultBoxError.badHeader("不是 JSON 对象")
        }
        guard let version = int(obj["version"]) else { throw VaultBoxError.badHeader("缺 version") }
        if version > VaultBox.version { throw VaultBoxError.newerVersion(version) }
        guard version == VaultBox.version else { throw VaultBoxError.badHeader("version \(version) 不认得") }
        guard let kdf = obj["kdf"] as? [String: Any] else { throw VaultBoxError.badHeader("缺 kdf") }
        guard let name = kdf["algorithm"] as? String, name == VaultBox.kdfName else {
            throw VaultBoxError.badHeader("不认识的 KDF：\(kdf["algorithm"].map { "\($0)" } ?? "缺 kdf.algorithm")")
        }
        guard let iterations = int(kdf["iterations"]), VaultBox.iterationsOK(iterations) else {
            throw VaultBoxError.badHeader("iterations 缺失或不在允许的范围内")
        }
        let salt = try b64(kdf["salt"], "kdf.salt")
        guard salt.count == VaultBox.saltSize else { throw VaultBoxError.badHeader("kdf.salt 不是 16 字节") }
        guard let w = obj["wrapped_key"] as? [String: Any] else { throw VaultBoxError.badHeader("缺 wrapped_key") }
        let nonce = try b64(w["nonce"], "wrapped_key.nonce")
        let ct = try b64(w["ciphertext"], "wrapped_key.ciphertext")
        let tag = try b64(w["tag"], "wrapped_key.tag")
        guard nonce.count == VaultBox.nonceSize else { throw VaultBoxError.badHeader("wrapped_key.nonce 不是 12 字节") }
        guard tag.count == VaultBox.tagSize else { throw VaultBoxError.badHeader("wrapped_key.tag 不是 16 字节") }
        guard ct.count == VaultBox.keySize else { throw VaultBoxError.badHeader("wrapped_key.ciphertext 不是 32 字节") }
        return VaultBoxHeader(version: version, iterations: iterations, salt: salt, wrapNonce: nonce, wrapCiphertext: ct, wrapTag: tag)
    }

    /// 写进 .vault.json 的字节，跟电脑 core/vault_box._dump_header 逐字节一样：
    /// json.dumps(indent=2, ensure_ascii=False) 加一个换行；键的顺序是 version、kdf{algorithm, iterations, salt}、
    /// wrapped_key{nonce, ciphertext, tag}（不是按字母排）。base64 里只有字母、数字、+、/、=，不需要转义
    func json() -> Data {
        let text = """
        {
          "version": \(version),
          "kdf": {
            "algorithm": "\(VaultBox.kdfName)",
            "iterations": \(iterations),
            "salt": "\(salt.base64EncodedString())"
          },
          "wrapped_key": {
            "nonce": "\(wrapNonce.base64EncodedString())",
            "ciphertext": "\(wrapCiphertext.base64EncodedString())",
            "tag": "\(wrapTag.base64EncodedString())"
          }
        }

        """
        return Data(text.utf8)
    }

    /// 认这个保险箱用的短标识（钥匙串条目的账户名）：盐的 SHA-256 前 8 字节。电脑上重建保险箱时盐会变，旧钥匙串条目就不再用
    var fingerprint: String {
        SHA256.hash(data: salt).prefix(8).map { String(format: "%02x", $0) }.joined()
    }

    private static func int(_ v: Any?) -> Int? {
        // 同 Python 的 isinstance(n, int)：true/false 和带小数点的数（1000.0）都不算
        guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(), !CFNumberIsFloatType(n) else { return nil }
        let i = n.int64Value
        guard i > -1_000_000_000_000 && i < 1_000_000_000_000 else { return nil }   // 不用 abs：Int64.min 取绝对值会溢出
        return Int(i)
    }

    private static func b64(_ v: Any?, _ field: String) throws -> Data {
        guard let s = v as? String, let d = Data(base64Encoded: s) else { throw VaultBoxError.badHeader("\(field) 不是标准 base64") }
        return d
    }
}

// MARK: 输错计时（纯函数，§4）

/// 连续输错的计数和要等到什么时候。存 App 自己的设置（UserDefaults），里面没有密钥材料，App 重启后照样有效。
/// 连续错 5 次等 30 秒，之后每错一次等待加倍，上限 10 分钟。等待期间输入不验证、也不计数。
/// 只防手滑，不防离线暴力破解（防离线靠 PBKDF2 次数和密码强度）。
struct VaultLockout: Codable, Equatable {
    var failures: Int = 0
    /// 要等到这一刻才能再试（1970 年起的秒数）；不用等是 nil
    var until: Double?

    static let freeTries = 5
    static let firstWait: Double = 30
    static let maxWait: Double = 600
    /// 次数的上限：存储里的坏数据、一直输错都不会让计数溢出
    static let maxFailures = 1000

    /// 第 n 次连续输错之后要等多久（秒）
    static func wait(afterFailures n: Int) -> Double {
        guard n >= freeTries else { return 0 }
        let step = min(n - freeTries, 10)   // 2^5 × 30 已超过上限，限住指数免得溢出
        return min(firstWait * pow(2, Double(step)), maxWait)
    }

    /// 现在还要等几秒（0 是不用等）。系统时钟往回拨过：最多等这一档的时长，不会越等越久
    func remaining(now: Double) -> Double {
        guard let until else { return 0 }
        let left = until - now
        guard left > 0 else { return 0 }
        return min(left, Self.wait(afterFailures: failures))
    }

    /// 输错一次（只在不用等的时候调）
    func failed(now: Double) -> VaultLockout {
        let n = min(max(failures, 0) + 1, Self.maxFailures)
        let w = Self.wait(afterFailures: n)
        return VaultLockout(failures: n, until: w > 0 ? now + w : nil)
    }

    /// 解开了：清零
    func succeeded() -> VaultLockout { VaultLockout() }

    static func decode(_ data: Data?) -> VaultLockout {
        guard let data, var v = try? JSONDecoder().decode(VaultLockout.self, from: data), v.failures >= 0 else { return VaultLockout() }
        v.failures = min(v.failures, maxFailures)
        return v
    }

    func encoded() -> Data { (try? JSONEncoder().encode(self)) ?? Data() }
}

// MARK: 进后台自动锁（纯函数，§4）

enum VaultAutoLock {
    /// 进后台超过这么久回来就锁
    static let limit: Double = 60

    /// 回到前台时要不要锁：在后台超过 limit 秒；系统时钟往回拨过（现在比进后台时还早）也锁
    static func shouldLock(backgroundedAt: Double?, now: Double, limit: Double = limit) -> Bool {
        guard let b = backgroundedAt else { return false }
        if now < b { return true }
        return now - b > limit
    }
}
