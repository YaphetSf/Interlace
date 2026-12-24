import Foundation
import Testing
@testable import InterlaceClient

private func changes(in stream: String) throws -> [InterlaceChange] {
    var framer = EventFramer()
    return try stream.utf8.compactMap { try framer.consume($0) }
}

private func event(_ name: String, _ fixtureName: String) throws -> String {
    // Line by line, as the server may send a body.
    let lines = try #require(String(data: fixture(fixtureName), encoding: .utf8)).split(separator: "\n")
    return "event: \(name)\n" + lines.map { "data: \($0)\n" }.joined() + "\n"
}

@Test func eachKindOfEventDecodes() throws {
    let stream = try event("player", "player-active") + event("downloads", "downloads") + event("subtitles", "subtitles")
        + "event: catalog\r\ndata: {\"revision\":1760000000000}\r\n\r\n"
    let heard = try changes(in: stream)
    let player = try decodeFixture("player-active", as: PlayerState.self)
    #expect(heard.count == 4)
    guard case .player(let state) = heard.first else { Issue.record("The player comes first"); return }
    #expect(state.file == player.file && state.next == player.next && state.time == player.time)
    #expect(heard[1] == .downloads(try decodeFixture("downloads", as: [DownloadItem].self)))
    #expect(heard[2] == .subtitles(try decodeFixture("subtitles", as: [SubtitleJob].self)))
    #expect(heard[3] == .catalog(revision: 1_760_000_000_000))
}

@Test func keepalivesAndEventsOfOtherNamesArePassedOver() throws {
    let stream = ": ping - 2026\n\nevent: weather\ndata: {}\n\nid: 4\nretry: 3000\nevent: catalog\ndata:{\"revision\":7}\n\n\n"
    #expect(try changes(in: stream) == [.catalog(revision: 7)])
}

@Test func anEventThatCannotBeReadIsAnError() {
    #expect(throws: InterlaceError.badResponse) { try changes(in: "event: player\ndata: {\"active\":1}\n\n") }
    #expect(throws: InterlaceError.badResponse) { try changes(in: String(repeating: "a", count: 1_000_001)) }
}

/// Serves an event stream in pieces that end anywhere, to whoever asks for it as the client does.
private final class PiecesProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard let url = request.url else { return }
        let known = request.value(forHTTPHeaderField: "Authorization") == "Bearer event-key"
        let asked = url.path == "/api/events" && request.value(forHTTPHeaderField: "Accept") == "text/event-stream"
        let status = known ? asked ? 200 : 404 : 401
        let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: ["Content-Type": "text/event-stream"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        // Two events in one piece, and one over two.
        for piece in ["event: catalog\ndata: {\"revision\":1}\n\nevent: catalog\ndata: {\"revision\":2}\n\nevent: cat", "alog\ndata: {\"revision\":3}\n\n"] {
            client?.urlProtocol(self, didLoad: Data(piece.utf8))
        }
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private func client(key: String) -> InterlaceClient {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [PiecesProtocol.self]
    return InterlaceClient(configuration: configuration, key: { key }) { InterlaceEndpoint(url: URL(string: "http://example.test")!) }
}

@Test func eventsComeUntilTheConnectionDrops() async throws {
    var heard: [InterlaceChange] = []
    await #expect(throws: InterlaceError.disconnected) {
        for try await change in client(key: "event-key").events() { heard.append(change) }
    }
    #expect(heard == [.catalog(revision: 1), .catalog(revision: 2), .catalog(revision: 3)])
    #expect(InterlaceError.disconnected.localizedDescription == "Not connected")
}

@Test func eventsNeedAKeyAndATransportThatStreams() async {
    await #expect(throws: InterlaceError.unauthorized) {
        for try await _ in client(key: "another").events() {}
    }
    let relayed = InterlaceClient(transport: FixedTransport(response: .init(status: 200, body: Data())))
    await #expect(throws: InterlaceError.invalidRequest) {
        for try await _ in relayed.events() {}
    }
}
