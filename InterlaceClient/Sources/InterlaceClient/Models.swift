import Foundation

public struct OperationResponse: Codable, Equatable, Sendable {
    public let ok: Bool
}

public struct DownloadResponse: Codable, Equatable, Sendable {
    public let gid: String
}

/// A download that is not finished. A magnet link is one of its own, which waits, until it is known what it stands for.
public struct DownloadItem: Codable, Equatable, Identifiable, Sendable {
    public let gid: String
    /// The torrent's or the file's own name, what a link calls it until somebody has answered for that.
    public let name: String
    /// The title it brings, by the id, name and season the catalog has for it, which holds it from then on. nil when it
    /// brings no video, or it is not known yet; `title` is `name` then.
    public let titleId: String?
    public let title: String
    public let season: Int?
    public let status: DownloadStatus
    public let total: Int64
    public let completed: Int64
    public let progress: Double
    public let speed: Int64
    /// Seconds until it is whole; nil when that cannot be told.
    public let left: Int?
    /// The videos it brings, in the order of the catalog. None while it is not known what a link stands for.
    public let files: [DownloadFile]
    public let isTorrent: Bool
    /// Why it failed, as a sentence.
    public let error: String?

    public var id: String { gid }

    enum CodingKeys: String, CodingKey {
        case gid, name, titleId, title, season, status, total, completed, progress, speed, left, files, error
        case isTorrent = "is_torrent"
    }
}

/// One video of a download.
public struct DownloadFile: Codable, Equatable, Identifiable, Sendable {
    /// The catalog's path for it.
    public let path: String
    public let size: Int64
    /// How much of it has arrived, from 0 to 1.
    public let share: Double

    public var id: String { path }
}

public enum DownloadStatus: String, Codable, Equatable, Sendable {
    case downloading, waiting, paused, failed
    /// A status newer than this client.
    case other

    public init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
    }
}

/// A title this client cannot decode is left out rather than failing the whole catalog.
public struct CatalogResponse: Codable, Equatable, Sendable {
    /// Rises with every change, so an older answer that comes late can be told from the newest.
    public let revision: Int
    public let disk: CatalogDisk
    /// The titles still arriving, the others on disk, newest first, then those somebody watched before their files
    /// went.
    public let titles: [CatalogTitle]

    public init(from decoder: any Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        revision = try values.decode(Int.self, forKey: .revision)
        disk = try values.decode(CatalogDisk.self, forKey: .disk)
        titles = try values.decodeLossy([CatalogTitle].self, forKey: .titles)
    }
}

/// The disk the titles are on, in bytes.
public struct CatalogDisk: Codable, Equatable, Sendable {
    public let free: Int64
    public let total: Int64
}

/// How far somebody is with a title.
public struct CatalogStanding: Codable, Equatable, Sendable {
    public enum State: String, Codable, Equatable, Sendable {
        case want, watching, watched
    }

    /// The person's id, the name of their device key.
    public let person: String
    /// nil when the title is not theirs.
    public let state: State?
    public let since: Int?
    /// The file they go on with; nil while it is still arriving, and once the files are gone.
    public let next: CatalogFile.ID?
}

/// Who watched a title together the last time the key's person did, themself alone before that.
public struct CatalogCompany: Codable, Equatable, Sendable {
    public let tv: [String]
    public let device: [String]
}

public struct CatalogTitle: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let kind: CatalogKind
    public let title: String
    public let year: Int?
    /// The one season a show's entry holds, by its name.
    public let season: Int?
    public let overview: String?
    public let tmdbId: Int?
    public let poster: Bool
    public let backdrop: Bool
    public let logo: Bool
    public let runtime: Int?
    public let certification: String?
    public let genres: [String]
    public let crew: [CatalogCrewMember]
    public let matched: MatchSource?
    public let cast: [CatalogCastMember]
    public let added: Int
    /// Everyone in the house, in the same order for all.
    public let people: [CatalogStanding]
    public let company: CatalogCompany
    /// Where the caller last watched it.
    public let screen: CatalogScreen?
    /// None for a title that is gone from the disk.
    public let files: [CatalogFile]
}

/// What a title is watched on: the TV, or somebody's own device.
public enum CatalogScreen: String, Codable, Equatable, Sendable {
    case tv, device
}

public struct CatalogCrewMember: Codable, Equatable, Sendable {
    public let personId: Int
    public let name: String
    public let job: String
    public let profile: Bool
}

public struct CatalogCastMember: Codable, Equatable, Sendable {
    public let personId: Int
    public let name: String
    public let character: String
    public let profile: Bool
}

public enum CatalogKind: String, Codable, Equatable, Sendable {
    case movie, show
    /// A kind newer than this client.
    case other

    public init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
    }
}

public enum MatchSource: String, Codable, Equatable, Sendable {
    case auto, manual
    /// A source newer than this client.
    case other

    public init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
    }
}

public struct MatchCandidate: Codable, Equatable, Identifiable, Sendable {
    public let tmdbId: Int
    public let title: String
    public let year: Int?
    public let overview: String?
    public let poster: Bool

    public var id: Int { tmdbId }
}

public struct CatalogFile: Codable, Equatable, Identifiable, Sendable {
    public let path: String
    public let name: String
    public let size: Int64
    /// How much of it has arrived, from 0 to 1; nil once it is whole, and only then can it be played.
    public let download: Double?
    /// Neither the film nor an episode.
    public let extra: Bool
    public let season: Int?
    public let episode: Int?
    /// The last episode a double-episode file holds, as 13 for S03E12E13; nil for one episode.
    public let lastEpisode: Int?
    public let episodeTitle: String?
    public let episodeOverview: String?
    public let airDate: String?
    public let runtime: Int?
    public let still: Bool
    /// Whether its strip of frames can be asked for.
    public let strip: Bool
    public let media: CatalogMedia?
    public let subtitles: [CatalogSubtitle]
    /// Where its Chinese subtitle is from. nil while that is not known, for an extra, and for a film in Chinese.
    public let chinese: ChineseSubtitle?
    /// Everyone's bookmark in it, by person.
    public let progress: [String: PlaybackProgress]

    public var id: String { path }
}

public struct CatalogMedia: Codable, Equatable, Sendable {
    public struct Video: Codable, Equatable, Sendable {
        public let codec: String
        public let width: Int
        public let height: Int
        public let bitDepth: Int
        public let hdr: HDRFormat?
    }

    public struct Audio: Codable, Equatable, Sendable {
        public let codec: String
        public let channels: Int
        public let language: String?
        public let title: String?
        public let atmos: Bool
        public let `default`: Bool
    }

    public struct Subtitle: Codable, Equatable, Sendable {
        public let codec: String
        public let language: String?
        public let title: String?
        public let forced: Bool
    }

    public let duration: Double
    public let video: Video
    public let audio: [Audio]
    public let subtitles: [Subtitle]
}

public enum HDRFormat: String, Codable, Equatable, Sendable {
    case dolbyVision, hdr10plus, hdr10, hlg
    /// An HDR format newer than this client.
    case other

    public init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
    }
}

public struct CatalogSubtitle: Codable, Equatable, Identifiable, Sendable {
    public let path: String
    public let name: String
    public let label: String

    public var id: String { path }
}

/// The Chinese subtitle of a film or an episode. The server sees to one by itself once the file is whole: what the file
/// has or came with, else a fansub's that fits it, else a translation, each with the film's own words under the Chinese
/// where these are known as text. It is what is shown until somebody chooses.
public struct ChineseSubtitle: Codable, Equatable, Sendable {
    public enum Source: String, Codable, Equatable, Sendable {
        /// A track of the film.
        case embedded
        /// A file that came with it, or that somebody added.
        case supplied
        case fansub, translated
        /// A source newer than this client.
        case other

        public init(from decoder: any Decoder) throws {
            self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
        }
    }

    /// nil when there is none to be had; `error` says why.
    public let source: Source?
    /// The fansub's name, or the model's that translated it. nil when that is not known.
    public let by: String?
    /// Which of the file's `subtitles` was made on the server for it; nil when a track of the film, or a file that came
    /// with it, is shown as it is.
    public let path: CatalogSubtitle.ID?
    /// Why there is none, as a sentence.
    public let error: String?
}

/// A Chinese subtitle on its way.
public struct SubtitleJob: Codable, Equatable, Identifiable, Sendable {
    public enum Stage: String, Codable, Equatable, Sendable {
        /// Another one's turn comes first, or what it needs does not answer now.
        case waiting
        /// Looking for one that fits the film.
        case finding
        case translating
        /// A stage newer than this client.
        case other

        public init(from decoder: any Decoder) throws {
            self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
        }
    }

    /// The video it is for, and that one's title.
    public let path: CatalogFile.ID
    public let titleId: CatalogTitle.ID
    public let stage: Stage
    /// How far this stage is, from 0 to 1.
    public let share: Double

    public var id: String { path }
}

public struct PlaybackProgress: Codable, Equatable, Sendable {
    public let position: Double
    public let duration: Double
    public let finished: Bool
    public let updated: Int
}

/// The subtitle picked for a file: off, a catalog sidecar (its own file finds it by `name`, the title's
/// other files by `label`), or an embedded stream by its container stream index.
public enum SubtitleChoice: Codable, Equatable, Sendable {
    case off
    case sidecar(label: String, name: String?)
    case stream(index: Int, language: String?)

    private enum CodingKeys: String, CodingKey { case kind, label, name, index, language }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        switch try container.decode(String.self, forKey: .kind) {
        case "off":
            self = .off
        case "sidecar":
            self = .sidecar(label: try container.decode(String.self, forKey: .label),
                            name: try container.decodeIfPresent(String.self, forKey: .name))
        case "stream":
            self = .stream(index: try container.decode(Int.self, forKey: .index),
                           language: try container.decodeIfPresent(String.self, forKey: .language))
        case let kind:
            throw DecodingError.dataCorruptedError(forKey: .kind, in: container, debugDescription: "Unknown subtitle kind \(kind)")
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .off:
            try container.encode("off", forKey: .kind)
        case .sidecar(let label, let name):
            try container.encode("sidecar", forKey: .kind)
            try container.encode(label, forKey: .label)
            try container.encodeIfPresent(name, forKey: .name)
        case .stream(let index, let language):
            try container.encode("stream", forKey: .kind)
            try container.encode(index, forKey: .index)
            try container.encodeIfPresent(language, forKey: .language)
        }
    }
}

public struct SubtitleChoiceRecord: Codable, Equatable, Sendable {
    public let path: String
    /// What was chosen for the file, or for another file of its title, else its Chinese subtitle. nil when it has none
    /// either, or the choice is a kind this client predates.
    public let subtitle: SubtitleChoice?

    public init(from decoder: any Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        path = try values.decode(String.self, forKey: .path)
        subtitle = try? values.decodeIfPresent(SubtitleChoice.self, forKey: .subtitle)
    }
}

public enum ArtKind: Equatable, Sendable {
    case poster, backdrop, logo
    case profile(personID: Int)
    case still(season: Int, episode: Int)
}

public struct SubtitleUploadResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let filename: String
    /// Where it lies now, and what the catalog calls it.
    public let path: String
    public let label: String
    /// Whether the TV shows it.
    public let activated: Bool
}

/// What `InterlaceClient.events()` tells.
public enum InterlaceChange: Equatable, Sendable {
    case player(PlayerState)
    case downloads([DownloadItem])
    /// The Chinese subtitles on their way, in the order they are made. What becomes of one is in the catalog.
    case subtitles([SubtitleJob])
    /// The catalog is another one now, to be read when its `revision` is not this.
    case catalog(revision: Int)
}

/// What the TV does, as of `received`.
public struct PlayerState: Codable, Equatable, Sendable {
    public let active: Bool
    /// Kodi does not answer.
    public let away: Bool
    public let playerID: Int?
    public let title: String?
    public let file: String?
    public let percentage: Double
    public let time: Double
    public let totalTime: Double
    /// How fast it runs now, 0 while it is paused.
    public let speed: Double
    /// How fast it was asked to run.
    public let tempo: Double
    public let volume: Int?
    public let muted: Bool?
    public let audioStreams: [MediaStream]
    public let currentAudioStream: MediaStream?
    public let videoStreams: [MediaStream]
    public let currentVideoStream: MediaStream?
    public let subtitles: [MediaStream]
    public let currentSubtitle: MediaStream?
    public let subtitleEnabled: Bool
    /// Whose bookmarks move with it.
    public let people: [String]
    /// It stops after this file.
    public let last: Bool
    /// What follows by itself.
    public let next: PlayerNext?
    /// nil when nothing is on.
    public let source: PlayerSource?
    /// A web video's, as `1080p`.
    public let quality: String?
    /// When `time` was so.
    public let received: Date

    /// Seconds into the file at `date`.
    public func position(at date: Date) -> Double {
        let now = max(time + max(date.timeIntervalSince(received), 0) * speed, 0)
        return totalTime > 0 ? min(now, totalTime) : now
    }

    public var currentAudioIndex: Int? { currentAudioStream?.index }
    public var currentVideoIndex: Int? { currentVideoStream?.index }
    public var currentSubtitleIndex: Int? { currentSubtitle?.index }

    enum CodingKeys: String, CodingKey {
        case active, away, title, file, percentage, time, speed, tempo, volume, muted, subtitles, people, last, next, source, quality
        case playerID = "playerid"
        case totalTime = "totaltime"
        case audioStreams = "audiostreams"
        case currentAudioStream = "currentaudiostream"
        case videoStreams = "videostreams"
        case currentVideoStream = "currentvideostream"
        case currentSubtitle = "currentsubtitle"
        case subtitleEnabled = "subtitleenabled"
    }

    public init(from decoder: any Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        active = try values.decode(Bool.self, forKey: .active)
        away = try values.decodeIfPresent(Bool.self, forKey: .away) ?? false
        playerID = try values.decodeIfPresent(Int.self, forKey: .playerID)
        title = try values.decodeIfPresent(String.self, forKey: .title)
        file = try values.decodeIfPresent(String.self, forKey: .file)
        percentage = try values.decodeIfPresent(Double.self, forKey: .percentage) ?? 0
        time = try values.decodeIfPresent(Double.self, forKey: .time) ?? 0
        totalTime = try values.decodeIfPresent(Double.self, forKey: .totalTime) ?? 0
        speed = try values.decodeIfPresent(Double.self, forKey: .speed) ?? 0
        tempo = try values.decodeIfPresent(Double.self, forKey: .tempo) ?? 1
        volume = try values.decodeIfPresent(Int.self, forKey: .volume)
        muted = try values.decodeIfPresent(Bool.self, forKey: .muted)
        audioStreams = try values.decodeIfPresent([MediaStream].self, forKey: .audioStreams) ?? []
        videoStreams = try values.decodeIfPresent([MediaStream].self, forKey: .videoStreams) ?? []
        subtitles = try values.decodeIfPresent([MediaStream].self, forKey: .subtitles) ?? []
        currentAudioStream = try Self.current(values, key: .currentAudioStream)
        currentVideoStream = try Self.current(values, key: .currentVideoStream)
        currentSubtitle = try Self.current(values, key: .currentSubtitle)
        subtitleEnabled = try values.decodeIfPresent(Bool.self, forKey: .subtitleEnabled) ?? false
        people = try values.decode([String].self, forKey: .people)
        last = try values.decodeIfPresent(Bool.self, forKey: .last) ?? false
        next = try values.decodeIfPresent(PlayerNext.self, forKey: .next)
        source = try values.decodeIfPresent(PlayerSource.self, forKey: .source)
        quality = try values.decodeIfPresent(String.self, forKey: .quality)
        received = .now
    }

    private static func current(_ values: KeyedDecodingContainer<CodingKeys>, key: CodingKeys) throws -> MediaStream? {
        let stream = try values.decodeIfPresent(MediaStream.self, forKey: key)
        return stream?.index == nil ? nil : stream
    }
}

public enum PlayerSource: String, Codable, Equatable, Sendable {
    case file, web
    /// A source newer than this client.
    case other

    public init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .other
    }
}

/// The file after the one that is on; the last three are an episode's.
public struct PlayerNext: Codable, Equatable, Sendable {
    public let path: String
    public let title: String
    public let season: Int?
    public let episode: Int?
    public let episodeTitle: String?
}

public struct MediaStream: Codable, Equatable, Hashable, Identifiable, Sendable {
    public let index: Int?
    public let name: String?
    public let language: String?
    public let codec: String?
    public let type: String?
    public let width: Int?
    public let height: Int?
    public let channels: Int?

    public var id: Int? { index }
}

public enum DelayDirection: String, Codable, Sendable {
    case minus, plus
}

public enum StreamQuality: String, CaseIterable, Codable, Sendable {
    case compatible
    case p720 = "720p"
    case p1080 = "1080p"
}

public enum SubtitleSelection: Encodable, Equatable, Sendable {
    case index(Int)
    case off
    case on
    case next
    case previous

    public func encode(to encoder: any Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .index(let index): try value.encode(index)
        case .off: try value.encode("off")
        case .on: try value.encode("on")
        case .next: try value.encode("next")
        case .previous: try value.encode("previous")
        }
    }
}

public struct StreamResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let title: String
    public let source: String
    public let quality: String
}

extension KeyedDecodingContainer {
    /// The array at `key` without the elements that fail to decode.
    func decodeLossy<Element: Decodable>(_ type: [Element].Type, forKey key: Key) throws -> [Element] {
        var values = try nestedUnkeyedContainer(forKey: key)
        var elements: [Element] = []
        while !values.isAtEnd {
            if let element = try? values.decode(Element.self) {
                elements.append(element)
            } else {
                // A failed decode leaves the container on the same element.
                _ = try values.decode(Skipped.self)
            }
        }
        return elements
    }
}

private struct Skipped: Decodable {
    init(from decoder: any Decoder) {}
}
