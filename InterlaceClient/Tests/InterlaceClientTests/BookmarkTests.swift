import Foundation
import InterlaceClient
import Testing

private func progress(_ marks: [String: Double]) -> [String: [String: Any]] {
    marks.mapValues { ["position": $0, "duration": 100, "finished": $0 >= 90, "updated": 1] }
}

/// A show of three episodes and an extra, with where two people are in it.
private func show(
    _ people: [(id: String, state: String?, next: String?)], marks: [String: [String: Double]] = [:], arriving: [String] = []
) throws -> CatalogTitle {
    let fixture = try #require(JSONSerialization.jsonObject(with: fixture("catalog")) as? [String: Any])
    var title = try #require(fixture["titles"] as? [[String: Any]])[1]
    let file = try #require(title["files"] as? [[String: Any]])[0]
    title["files"] = ["1", "2", "3", "extra"].map { name in
        file.merging([
            "path": name, "episode": Int(name) as Any? ?? NSNull(), "progress": progress(marks[name] ?? [:]),
            "extra": Int(name) == nil, "download": arriving.contains(name) ? 0.4 : NSNull(),
        ]) { $1 }
    }
    title["people"] = people.map { person in
        [
            "person": person.id, "state": person.state as Any? ?? NSNull(), "since": NSNull(),
            "next": person.next as Any? ?? NSNull(),
        ]
    }
    return try JSONDecoder().decode(CatalogTitle.self, from: JSONSerialization.data(withJSONObject: title))
}

@Test func togetherGoesOnWithWhoeverIsFurthestBack() throws {
    let title = try show([("d", "watching", "3"), ("t", "watching", "2")], marks: ["2": ["d": 100, "t": 20], "3": ["d": 40]])
    #expect(title.next(for: ["d"])?.path == "3" && title.next(for: ["t"])?.path == "2")
    #expect(title.next(for: ["d", "t"])?.path == "2")
    #expect(title.files[1].place(of: ["d", "t"]) == 20 && title.files[2].place(of: ["d"]) == 40)
    #expect(title.files[2].place(of: ["d", "t"]) == 0)
    #expect(title.owners == ["d", "t"])
}

@Test func whoeverHasWatchedItHoldsNobodyBack() throws {
    let title = try show([("d", "watched", "1"), ("t", "watching", "2")], marks: ["2": ["d": 100, "t": 20]])
    #expect(title.next(for: ["d", "t"])?.path == "2" && title.next(for: ["d"])?.path == "1")
    #expect(title.files[1].place(of: ["d"]) == 0)
}

@Test func whoeverHasNotBegunStartsAtTheFirstEpisode() throws {
    let title = try show([("d", nil, nil), ("t", "watching", "2")])
    #expect(title.next(for: ["d"])?.path == "1" && title.next(for: ["d", "t"])?.path == "1")
    #expect(title.owners == ["t"] && title.state(of: "d") == nil && title.state(of: nil) == nil)
    #expect(title.sequence.map(\.path) == ["1", "2", "3"])
}

@Test func nobodyIsSentBackOrAheadWhileTheNextEpisodeArrives() throws {
    let marks = ["1": ["d": 100.0, "t": 20.0]]
    let title = try show([("d", "watching", nil), ("t", "watching", "1")], marks: marks, arriving: ["2"])
    #expect(title.next(for: ["d"]) == nil)
    // Whoever is further back can go on.
    #expect(title.next(for: ["d", "t"])?.path == "1")
    let untouched = try show([("d", "want", nil), ("t", nil, nil)], arriving: ["1"])
    #expect(untouched.next(for: ["d"]) == nil && untouched.next(for: ["t"]) == nil)
}
