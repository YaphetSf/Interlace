import Foundation

struct MultipartBody: Sendable {
    let contentType: String
    let prefix: Data
    let suffix: Data

    init(fields: [(String, String)], fileName: String, contentType: String) throws {
        guard !contentType.utf8.contains(13), !contentType.utf8.contains(10) else {
            throw InterlaceError.invalidRequest
        }
        let boundary = "Interlace-" + UUID().uuidString
        self.contentType = "multipart/form-data; boundary=\(boundary)"
        var header = ""
        for (name, value) in fields {
            header += "--\(boundary)\r\nContent-Disposition: form-data; name=\"\(Self.quoted(name))\"\r\n\r\n\(value)\r\n"
        }
        header += "--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"\(Self.quoted(fileName))\"\r\n"
        header += "Content-Type: \(contentType)\r\n\r\n"
        prefix = Data(header.utf8)
        suffix = Data("\r\n--\(boundary)--\r\n".utf8)
    }

    func body(_ bytes: Data) -> Data {
        prefix + bytes + suffix
    }

    private static func quoted(_ value: String) -> String {
        value.replacingOccurrences(of: "%", with: "%25")
            .replacingOccurrences(of: "\r", with: "%0D")
            .replacingOccurrences(of: "\n", with: "%0A")
            .replacingOccurrences(of: "\"", with: "%22")
    }
}
