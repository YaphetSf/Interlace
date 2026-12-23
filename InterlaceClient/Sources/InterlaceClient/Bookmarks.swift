/// Where people are in a title, by the server's rules for watching together.
public extension CatalogTitle {
    /// Whose it is, by id: everyone who wants to watch it, is watching it or has.
    var owners: [String] { people.filter { $0.state != nil }.map(\.person) }

    func standing(of person: String) -> CatalogStanding? { people.first { $0.person == person } }

    func state(of person: String?) -> CatalogStanding.State? { person.flatMap { standing(of: $0) }?.state }

    /// The files that are watched one after the other: a movie's or a show's, without the extras.
    var sequence: [CatalogFile] { files.filter { !$0.extra } }

    /// The file these people go on with together: that of whoever is furthest back, nil while it is still arriving.
    /// Those who have watched it all hold nobody back; once everybody has, it starts over.
    func next(for people: [String]) -> CatalogFile? {
        let sequence = sequence
        let index = people.filter { state(of: $0) != .watched }.map { person in
            let standing = standing(of: person)
            if standing?.state == .watching, standing?.next == nil {
                return sequence.firstIndex { $0.download != nil && $0.progress[person]?.finished != true } ?? 0
            }
            return sequence.firstIndex { $0.path == standing?.next } ?? 0
        }.min() ?? 0
        return sequence.dropFirst(index).first.flatMap { $0.download == nil ? $0 : nil }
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
