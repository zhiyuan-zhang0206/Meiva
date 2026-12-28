// The line-delimited JSON wire: reading and writing one message, the error an operation answers
// with, the strict readers every operation takes its request fields through, and the helper's log.

import Foundation

enum OpError: Error { case bad(String) }

// MARK: - JSON line IO

/// Longest request line the helper keeps in memory: the bound its client puts on a reply.
let requestLineLimit = 64 * 1024 * 1024

/// Read one '\n'-delimited line from a connected socket fd. Returns nil on EOF, and when the line
/// is over `requestLineLimit`: where the next request starts is then unknown.
func readLine(_ fd: Int32) -> Data? {
    var buf = Data()
    var byte = [UInt8](repeating: 0, count: 1)
    while true {
        let n = read(fd, &byte, 1)
        if n < 0 && errno == EINTR { continue }
        if n == 0 { return buf.isEmpty ? nil : buf }  // EOF
        if n < 0 { return nil }
        if byte[0] == 0x0A { return buf }  // '\n'
        if buf.count == requestLineLimit {
            logLine("request line is over \(requestLineLimit) bytes; closing its connection")
            return nil
        }
        buf.append(byte[0])
    }
}

/// Write a JSON object followed by '\n' to a connected socket fd. If `obj` is not
/// serializable (e.g. a non-finite float slipped in), write a guaranteed-safe
/// error line instead of nothing -- a silent no-write would leave the client
/// blocked in recv() forever. `data(withJSONObject:)` answers such an object with an
/// Objective-C exception, which `try` does not catch, so the object is checked first.
/// False when the line could not be written: the client has left.
func writeJSONLine(_ fd: Int32, _ obj: [String: Any]) -> Bool {
    var data: Data
    if JSONSerialization.isValidJSONObject(obj),
       let d = try? JSONSerialization.data(withJSONObject: obj) {
        data = d
    } else {
        data = Data(#"{"id":null,"ok":false,"error":"response not serializable"}"#.utf8)
    }
    data.append(0x0A)
    return data.withUnsafeBytes { raw in
        var off = 0
        let base = raw.bindMemory(to: UInt8.self).baseAddress!
        while off < data.count {
            let n = write(fd, base + off, data.count - off)
            if n < 0 && errno == EINTR { continue }
            if n <= 0 { return false }
            off += n
        }
        return true
    }
}

// MARK: - Request fields

/// Reject any request field outside `allowed` (`id` and `method` are the envelope).
func rejectUnknownFields(_ req: [String: Any], allowed: Set<String>) throws {
    let unknown = Set(req.keys).subtracting(allowed.union(["id", "method"]))
    if let field = unknown.sorted().first { throw OpError.bad("unknown field: \(field)") }
}

/// Coerce a JSON number (which may decode as Int or Double) to Double.
func numericDouble(_ v: Any?) -> Double? {
    if let d = v as? Double { return d }
    if let i = v as? Int { return Double(i) }
    return nil
}

/// Strict JSON input primitives shared by the atomic input operations.
func inputNumber(_ req: [String: Any], _ key: String, defaultValue: Double? = nil) throws -> Double {
    if req[key] == nil, let value = defaultValue { return value }
    guard let number = req[key] as? NSNumber,
          CFGetTypeID(number) != CFBooleanGetTypeID(), number.doubleValue.isFinite
    else { throw OpError.bad("\(key) must be a finite number") }
    return number.doubleValue
}

func inputInteger(_ req: [String: Any], _ key: String, lower: Int, upper: Int,
                  defaultValue: Int? = nil) throws -> Int {
    if req[key] == nil, let value = defaultValue { return value }
    guard let number = req[key] as? NSNumber,
          CFGetTypeID(number) != CFBooleanGetTypeID(),
          !["f", "d"].contains(String(cString: number.objCType)),
          let value = Int(exactly: number.doubleValue), value >= lower, value <= upper
    else { throw OpError.bad("\(key) must be an integer in \(lower)...\(upper)") }
    return value
}

func inputBool(_ req: [String: Any], _ key: String) throws -> Bool {
    if req[key] == nil { return false }
    guard let number = req[key] as? NSNumber,
          CFGetTypeID(number) == CFBooleanGetTypeID()
    else { throw OpError.bad("\(key) must be a boolean") }
    return number.boolValue
}

// MARK: - Log

/// One line in the helper's log, its stderr. A log that cannot be written (a full disk) loses the
/// line; `FileHandle.write` would raise an Objective-C exception there and end the helper.
func logLine(_ message: String) {
    fputs("MeivaPermissionsHelper: \(message)\n", stderr)
}
