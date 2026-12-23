import Foundation

public struct InterlaceEndpoint: Equatable, Sendable {
    public let url: URL

    public init(url: URL) {
        self.url = url
    }
}

public final class HTTPTransport: EventTransport, Sendable {
    private let resolve: @Sendable () -> InterlaceEndpoint?
    private let key: @Sendable () -> String?
    private let session: URLSession

    public init(
        configuration: URLSessionConfiguration = HTTPTransport.defaultConfiguration,
        key: @escaping @Sendable () -> String?,
        endpoint resolve: @escaping @Sendable () -> InterlaceEndpoint?
    ) {
        self.resolve = resolve
        self.key = key
        self.session = URLSession(configuration: configuration)
    }

    public static var defaultConfiguration: URLSessionConfiguration {
        let configuration = URLSessionConfiguration.default
        configuration.timeoutIntervalForRequest = 30
        configuration.timeoutIntervalForResource = 24 * 3600
        configuration.waitsForConnectivity = false
        return configuration
    }

    /// URLSession ends a cancelled Task's request with URLError.cancelled; callers get CancellationError.
    public func perform(_ request: InterlaceRequest) async throws -> InterlaceResponse {
        do {
            let (body, response) = try await session.data(for: urlRequest(request))
            return try Self.response(response, body: body)
        } catch let error as URLError where error.code == .cancelled && Task.isCancelled {
            throw CancellationError()
        }
    }

    public func stream(_ request: InterlaceRequest) async throws -> URLSession.AsyncBytes {
        var built = try urlRequest(request)
        built.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        // It is silent between changes but for the server's keepalive every 15 s.
        built.timeoutInterval = 45
        let (bytes, response) = try await session.bytes(for: built)
        guard let http = response as? HTTPURLResponse else { throw InterlaceError.badResponse }
        switch http.statusCode {
        case 200: return bytes
        case 401: throw InterlaceError.unauthorized
        default: throw InterlaceError.http(status: http.statusCode, detail: "")
        }
    }

    public func fileRequest(path: String) throws -> URLRequest {
        var request = try urlRequest(InterlaceRequest(
            path: "/api/file", queryItems: [.init(name: "path", value: path)]
        ))
        request.setValue("*/*", forHTTPHeaderField: "Accept")
        return request
    }

    func urlRequest(_ request: InterlaceRequest) throws -> URLRequest {
        guard let endpoint = resolve() else { throw InterlaceError.notConfigured }
        guard var components = URLComponents(url: endpoint.url, resolvingAgainstBaseURL: false),
              ["http", "https"].contains(components.scheme?.lowercased() ?? ""),
              components.host?.isEmpty == false,
              request.path.hasPrefix("/api/"),
              !request.path.contains("?"), !request.path.contains("#") else {
            throw InterlaceError.invalidRequest
        }
        let basePath = components.percentEncodedPath.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        // Setting percentEncodedPath requires a valid escape sequence at every percent sign.
        guard let path = URLComponents(string: request.path), path.percentEncodedPath == request.path else {
            throw InterlaceError.invalidRequest
        }
        components.percentEncodedPath = (basePath.isEmpty ? "" : "/" + basePath) + request.path
        components.queryItems = request.queryItems.isEmpty ? nil : request.queryItems.map {
            URLQueryItem(name: $0.name, value: $0.value)
        }
        // FastAPI treats a literal plus in a query as a space.
        components.percentEncodedQuery = components.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        components.fragment = nil
        components.user = nil
        components.password = nil
        guard let url = components.url else { throw InterlaceError.invalidRequest }
        var built = URLRequest(url: url)
        built.httpMethod = request.method.rawValue
        built.setValue(key().map { "Bearer \($0)" }, forHTTPHeaderField: "Authorization")
        built.setValue("application/json, image/jpeg", forHTTPHeaderField: "Accept")
        built.setValue(request.contentType, forHTTPHeaderField: "Content-Type")
        built.httpBody = request.body
        return built
    }

    private static func response(_ response: URLResponse, body: Data) throws -> InterlaceResponse {
        guard let http = response as? HTTPURLResponse else { throw InterlaceError.badResponse }
        return InterlaceResponse(status: http.statusCode, body: body)
    }
}
