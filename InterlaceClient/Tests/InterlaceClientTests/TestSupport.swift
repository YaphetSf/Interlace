import Foundation
import Testing
@testable import InterlaceClient

func fixture(_ name: String) throws -> Data {
    let url = try #require(Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures"))
    return try Data(contentsOf: url)
}

func decodeFixture<Value: Decodable>(_ name: String, as type: Value.Type) throws -> Value {
    try JSONDecoder().decode(type, from: fixture(name))
}

struct FixedTransport: Transport {
    let response: InterlaceResponse

    func perform(_ request: InterlaceRequest) async throws -> InterlaceResponse { response }
}

actor RecordingTransport: Transport {
    private(set) var requests: [InterlaceRequest] = []

    func perform(_ request: InterlaceRequest) throws -> InterlaceResponse {
        requests.append(request)
        let name: String
        switch (request.method, request.path) {
        case (.get, "/api/health"): name = "ok"
        case (.get, "/api/downloads"): name = "downloads"
        case (.post, "/api/downloads"), (.post, "/api/downloads/torrent"): name = "download"
        case (.get, "/api/catalog"), (_, "/api/catalog/match"), (_, "/api/catalog/watched"), (_, "/api/catalog/title"),
             (_, "/api/catalog/place"), (_, "/api/catalog/file"), (_, "/api/catalog/subtitle"), (_, "/api/bookmark"):
            name = "catalog"
        case (.get, "/api/catalog/search"): name = "catalog-search"
        case (.get, "/api/progress"): name = "progress"
        case (.get, "/api/subtitle-choice"), (.post, "/api/subtitle-choice"): name = "subtitle-choice"
        case (.post, "/api/upload/subtitle"): name = "subtitle-upload"
        case (.post, "/api/stream"): name = "stream"
        case (.get, "/api/player"): name = "player-active"
        case (.get, "/api/art") where request.queryItems.contains(.init(name: "kind", value: "logo")):
            return InterlaceResponse(status: 200, body: Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]))
        case (.get, "/api/art"), (.get, "/api/catalog/poster"), (.get, "/api/frame"), (.get, "/api/strip"):
            return InterlaceResponse(status: 200, body: Data([0xFF, 0xD8, 0xFF, 0xD9]))
        default: name = "ok"
        }
        return InterlaceResponse(status: 200, body: try fixture(name))
    }
}

func expectMultipart(
    _ request: InterlaceRequest, body: Data, fileName: String, bytes: Data,
    contentType: String, fields: [(String, String)] = []
) throws {
    #expect(request.method == .post)
    #expect(request.queryItems.isEmpty)
    let header = try #require(request.contentType)
    #expect(header.hasPrefix("multipart/form-data; boundary="))
    let boundary = try #require(header.components(separatedBy: "boundary=").last)
    var expected = Data()
    for (name, value) in fields {
        expected.append(Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"\(name)\"\r\n\r\n\(value)\r\n".utf8))
    }
    expected.append(Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"\(fileName)\"\r\n".utf8))
    expected.append(Data("Content-Type: \(contentType)\r\n\r\n".utf8))
    expected.append(bytes)
    expected.append(Data("\r\n--\(boundary)--\r\n".utf8))
    #expect(body == expected)
}
