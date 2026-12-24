import Foundation

/// Puts server-sent events together, one byte at a time.
struct EventFramer {
    private var line: [UInt8] = []
    private var name = ""
    private var data: [String] = []

    /// The change this byte completes. Events of a name this client does not know are passed over.
    mutating func consume(_ byte: UInt8) throws -> InterlaceChange? {
        guard byte == UInt8(ascii: "\n") else {
            line.append(byte)
            guard line.count <= 1_000_000 else { throw InterlaceError.badResponse }
            return nil
        }
        var text = String(decoding: line, as: UTF8.self)
        line.removeAll(keepingCapacity: true)
        if text.hasSuffix("\r") { text.removeLast() }
        if text.isEmpty {
            defer { name = ""; data.removeAll() }
            return data.isEmpty ? nil : try InterlaceChange(name: name, json: Data(data.joined(separator: "\n").utf8))
        }
        let parts = text.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
        guard parts.count == 2 else { return nil }
        let value = String(parts[1].hasPrefix(" ") ? parts[1].dropFirst() : parts[1])
        switch parts[0] {
        case "event": name = value
        case "data": data.append(value)
        default: break
        }
        return nil
    }
}

private struct CatalogRevision: Decodable { let revision: Int }

private extension InterlaceChange {
    init?(name: String, json: Data) throws {
        do {
            let decoder = JSONDecoder()
            switch name {
            case "player": self = .player(try decoder.decode(PlayerState.self, from: json))
            case "downloads": self = .downloads(try decoder.decode([DownloadItem].self, from: json))
            case "subtitles": self = .subtitles(try decoder.decode([SubtitleJob].self, from: json))
            case "catalog": self = .catalog(revision: try decoder.decode(CatalogRevision.self, from: json).revision)
            default: return nil
            }
        } catch {
            throw InterlaceError.badResponse
        }
    }
}
