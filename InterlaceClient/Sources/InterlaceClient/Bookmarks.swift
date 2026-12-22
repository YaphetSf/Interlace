/// Where people are in a title, by the server's rules for watching together.
public extension CatalogTitle {
    /// Whose it is, by id: everyone who wants to watch it, is watching it or has.
    var owners: [String] { people.filter { $0.state != nil }.map(\.person) }

    func standing(of person: String) -> CatalogStanding? { people.first { $0.person == person } }

    func state(of person: String?) -> CatalogStanding.State? { person.flatMap { standing(of: $0) }?.state }

    /// The files that are watched one after the other: a movie's, or a show's episodes without its extras.
    var sequence: [CatalogFile] { kind == .show ? files.filter { $0.episode != nil } : files }

    /// The file these people go on with together: that of whoever is furthest back. Those who have watched it all
    /// hold nobody back; once everybody has, it starts over.
    func next(for people: [String]) -> CatalogFile? {
        let sequence = sequence
        let unfinished = people.filter { state(of: $0) != .watched }
        return unfinished.map { person in
            let next = standing(of: person)?.next
            return sequence.firstIndex { $0.path == next } ?? 0
        }.min().map { sequence.indices.contains($0) ? sequence[$0] : nil } ?? sequence.first
    }
}

public extension CatalogFile {
    /// Where these people start it together.
    func place(of people: [String]) -> Double { progress.place(of: people) }
}

public extension [String: PlaybackProgress] {
    /// Where these people start a file together: with whoever is furthest back. Those who have finished it hold
    /// nobody back; once everybody has, it starts over.
    func place(of people: [String]) -> Double {
        people.filter { self[$0]?.finished != true }.map { self[$0]?.position ?? 0 }.min() ?? 0
    }
}
