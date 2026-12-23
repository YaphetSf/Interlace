import Foundation
import Testing
@testable import InterlaceClient

@Test func serverMetadataFixturesDecode() throws {
    #expect(try decodeFixture("ok", as: OperationResponse.self).ok)
    let version = try decodeFixture("version", as: VersionResponse.self)
    #expect(version.service == "interlace")
    #expect(version.version == "0.1.0")
    let status = try decodeFixture("status", as: StatusResponse.self)
    #expect(status.ok)
    #expect(status.service == "interlace")
    #expect(status.api.basePath == "/api")
    #expect(status.api.requestBaseUrl == "http://interlace:8000")
    #expect(status.server.downloadDirConfigured && status.server.downloadDirExists)
    let capabilities = try decodeFixture("capabilities", as: CapabilitiesResponse.self)
    #expect(capabilities.api.basePath == "/api")
    #expect(capabilities.service == "interlace")
    #expect(capabilities.connectionModes == ["lan", "private_network"])
    #expect(capabilities.features.downloads.addUri && capabilities.features.downloads.addTorrent)
    #expect(capabilities.features.downloads.uploadFile && capabilities.features.downloads.pauseResumeRemove)
    #expect(capabilities.features.library.scanDownloadDir && capabilities.features.library.playLocalFile)
    let catalog = capabilities.features.catalog
    #expect(catalog.titles && !catalog.art && catalog.progress && catalog.fileStreaming)
    let playback = capabilities.features.playback
    #expect(playback.streamQualities == [.compatible, .p720, .p1080])
    #expect(playback.streamUrl && playback.websiteUrlResolution && playback.playPauseStop && playback.seek)
    #expect(playback.volume && playback.mute && playback.audioStreams && playback.videoStreams && playback.subtitles)
    #expect(playback.audioDelay && playback.subtitleDelay)
    #expect(!capabilities.features.discovery.bonjour && capabilities.features.discovery.manualBaseUrl)
}

@Test func catalogFixtureDecodesEveryField() throws {
    let catalog = try decodeFixture("catalog", as: CatalogResponse.self)
    #expect(catalog.titles.count == 3 && catalog.revision == 1763600000000)
    #expect(catalog.disk == CatalogDisk(free: 324000000000, total: 490000000000))
    let movie = catalog.titles[0]
    #expect(movie.id == "Unmatched.1080p.mkv" && movie.kind == .movie && movie.title == "Unmatched")
    #expect(movie.year == nil && movie.overview == nil && movie.tmdbId == nil && movie.matched == nil)
    #expect(movie.people.map(\.person) == ["ding", "sienna"] && movie.people.allSatisfy { $0.state == nil && $0.next == nil })
    #expect(movie.company == CatalogCompany(tv: ["ding"], device: ["ding"]) && movie.screen == nil)
    #expect(!movie.poster && !movie.backdrop && !movie.logo && movie.added == 1763424000)
    #expect(movie.runtime == nil && movie.certification == nil)
    #expect(movie.genres.isEmpty && movie.crew.isEmpty && movie.cast.isEmpty)
    #expect(movie.files.count == 1)
    let movieFile = try #require(movie.files.first)
    #expect(movieFile.path == "/downloads/Unmatched.1080p.mkv" && movieFile.id == movieFile.path)
    #expect(movieFile.name == "Unmatched.1080p.mkv" && movieFile.size == 8589934592)
    #expect(movieFile.season == nil && movieFile.episode == nil && movieFile.episodeTitle == nil)
    #expect(movieFile.episodeOverview == nil && movieFile.airDate == nil && movieFile.runtime == nil)
    #expect(!movieFile.still && !movieFile.strip && movieFile.media == nil)
    #expect(movieFile.download == nil && !movieFile.extra)
    #expect(movieFile.subtitles.isEmpty && movieFile.progress.isEmpty)

    let show = catalog.titles[1]
    let showID = "The.Office.US.S02.1080p.BluRay.x265-RARBG"
    let episodeName = "The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv"
    let episodePath = "/downloads/\(showID)/\(episodeName)"
    #expect(show.id == showID && show.kind == .show && show.title == "The Office")
    #expect(show.season == 2 && movie.season == nil)
    #expect(show.year == 2005 && show.tmdbId == 2316 && show.matched == .auto)
    #expect(show.overview == "A mockumentary on a group of typical office workers.")
    #expect(show.poster && show.backdrop && show.logo && show.added == 1763251200)
    #expect(show.runtime == 22 && show.certification == "15" && show.genres == ["Comedy"])
    #expect(show.crew.count == 1 && show.cast.count == 1)
    let creator = try #require(show.crew.first)
    #expect(creator.personId == 35796 && creator.name == "Greg Daniels")
    #expect(creator.job == "Creator" && creator.profile)
    let castMember = try #require(show.cast.first)
    #expect(castMember.personId == 17419 && castMember.name == "Steve Carell")
    #expect(castMember.character == "Michael Scott" && castMember.profile)
    #expect(show.files.count == 2)
    let episode = show.files[0]
    #expect(episode.path == episodePath && episode.id == episode.path)
    #expect(episode.name == episodeName && episode.size == 734003200)
    #expect(episode.season == 2 && episode.episode == 1 && episode.episodeTitle == "The Dundies")
    #expect(episode.lastEpisode == nil && movieFile.lastEpisode == nil)
    #expect(episode.episodeOverview == "Michael hosts the annual office awards at a local restaurant.")
    #expect(episode.airDate == "2005-09-20" && episode.runtime == 22 && episode.still && episode.strip)
    let media = try #require(episode.media)
    #expect(media.duration == 1318.4)
    #expect(media.video.codec == "hevc" && media.video.width == 1920 && media.video.height == 1080)
    #expect(media.video.bitDepth == 10 && media.video.hdr == nil)
    #expect(media.audio.count == 1 && media.subtitles.count == 1)
    let audio = try #require(media.audio.first)
    #expect(audio.codec == "aac" && audio.channels == 2 && audio.language == "eng")
    #expect(audio.title == nil && !audio.atmos && audio.default)
    let embeddedSubtitle = try #require(media.subtitles.first)
    #expect(embeddedSubtitle.codec == "subrip" && embeddedSubtitle.language == "eng")
    #expect(embeddedSubtitle.title == "English" && !embeddedSubtitle.forced)
    #expect(episode.subtitles.count == 1)
    let subtitle = try #require(episode.subtitles.first)
    let subtitleName = "The.Office.US.S02E01.1080p.BluRay.x265-RARBG-cn.srt"
    #expect(subtitle.path == "/downloads/\(showID)/\(subtitleName)" && subtitle.id == subtitle.path)
    #expect(subtitle.name == subtitleName && subtitle.label == "cn")
    let progress = try #require(episode.progress["ding"])
    #expect(episode.progress.count == 1 && progress.position == 754.2 && progress.duration == 1320)
    #expect(!progress.finished && progress.updated == 1763337600)
    let nextEpisode = show.files[1]
    let nextName = "The.Office.US.S02E02.1080p.BluRay.x265-RARBG.mkv"
    #expect(nextEpisode.path == "/downloads/\(showID)/\(nextName)" && nextEpisode.id == nextEpisode.path)
    #expect(nextEpisode.name == nextName && nextEpisode.size == 735051776)
    #expect(nextEpisode.season == 2 && nextEpisode.episode == 2 && nextEpisode.episodeTitle == nil)
    #expect(nextEpisode.episodeOverview == nil && nextEpisode.airDate == nil && nextEpisode.runtime == nil)
    #expect(!nextEpisode.still && nextEpisode.media == nil && nextEpisode.download == 0.4)
    #expect(nextEpisode.subtitles.isEmpty && nextEpisode.progress.isEmpty)
    #expect(show.people == [
        CatalogStanding(person: "ding", state: .watching, since: 1763337600, next: episodePath),
        CatalogStanding(person: "sienna", state: .want, since: 1763300000, next: episodePath),
    ])
    #expect(show.company == CatalogCompany(tv: ["ding", "sienna"], device: ["ding"]) && show.screen == .tv)
    let watched = catalog.titles[2]
    #expect(watched.id == "1917 (2019) [1080p] [BluRay] [5.1] [YTS.MX]" && watched.title == "1917")
    #expect(watched.added == 1763078400 && watched.files.isEmpty && watched.matched == .manual)
    #expect(watched.people[0] == CatalogStanding(person: "ding", state: .watched, since: 1763510400, next: nil))

    let encoded = try JSONEncoder().encode(catalog)
    #expect(try JSONDecoder().decode(CatalogResponse.self, from: encoded) == catalog)
}

@Test(arguments: [
    ("dolbyVision", HDRFormat.dolbyVision), ("hdr10plus", HDRFormat.hdr10plus),
    ("hdr10", HDRFormat.hdr10), ("hlg", HDRFormat.hlg),
])
func catalogMediaDecodesHDRAndStreamMetadata(rawValue: String, hdr: HDRFormat) throws {
    let data = Data("""
        {
          "duration": 7200.5,
          "video": {"codec": "hevc", "width": 3840, "height": 2160, "bitDepth": 10, "hdr": "\(rawValue)"},
          "audio": [
            {"codec": "truehd", "channels": 8, "language": null, "title": "Dolby Atmos", "atmos": true, "default": false},
            {"codec": "aac", "channels": 2, "language": "eng", "title": null, "atmos": false, "default": true}
          ],
          "subtitles": [{"codec": "hdmv_pgs_subtitle", "language": null, "title": null, "forced": true}]
        }
        """.utf8)
    let media = try JSONDecoder().decode(CatalogMedia.self, from: data)
    #expect(media.duration == 7200.5 && media.video.hdr == hdr)
    #expect(media.video.width == 3840 && media.video.height == 2160)
    #expect(media.audio.map(\.codec) == ["truehd", "aac"])
    let atmos = try #require(media.audio.first)
    #expect(atmos.channels == 8 && atmos.language == nil && atmos.title == "Dolby Atmos")
    #expect(atmos.atmos && !atmos.default)
    let subtitle = try #require(media.subtitles.first)
    #expect(subtitle.codec == "hdmv_pgs_subtitle" && subtitle.forced)
    #expect(subtitle.language == nil && subtitle.title == nil)
    let encoded = try JSONEncoder().encode(media)
    #expect(try JSONDecoder().decode(CatalogMedia.self, from: encoded) == media)
    let json = try #require(JSONSerialization.jsonObject(with: encoded) as? [String: Any])
    let video = try #require(json["video"] as? [String: Any])
    #expect(video["hdr"] as? String == rawValue)
}

@Test func catalogMediaAllowsEmptyStreamLists() throws {
    let data = Data(#"{"duration": 10, "video": {"codec": "h264", "width": 1920, "height": 1080, "bitDepth": 8, "hdr": null}, "audio": [], "subtitles": []}"#.utf8)
    let media = try JSONDecoder().decode(CatalogMedia.self, from: data)
    #expect(media.video.hdr == nil && media.audio.isEmpty && media.subtitles.isEmpty)
}

@Test func wireEnumsDecodeNewerValuesAsOther() throws {
    func decode<Value: Decodable>(_ json: String, as type: Value.Type) throws -> Value {
        try JSONDecoder().decode(type, from: Data(json.utf8))
    }
    #expect(try decode(#""hdrVivid""#, as: HDRFormat.self) == .other)
    #expect(try decode(#""automatic""#, as: MatchSource.self) == .other)
    #expect(try decode(#""collection""#, as: CatalogKind.self) == .other)
    #expect(try decode(#""symlink""#, as: LibraryItemType.self) == .other)
    #expect(try decode(#""cast""#, as: PlayerSource.self) == .other)
    #expect(try decode(#""hlg""#, as: HDRFormat.self) == .hlg)
    #expect(throws: DecodingError.self) { try decode("1", as: HDRFormat.self) }
}

@Test func aCatalogKeepsTitlesWithNewerValuesAndDropsOnlyBrokenOnes() throws {
    var json = try #require(JSONSerialization.jsonObject(with: fixture("catalog")) as? [String: Any])
    var titles = try #require(json["titles"] as? [[String: Any]])
    var show = titles[1]
    show["kind"] = "collection"
    show["matched"] = "automatic"
    var files = try #require(show["files"] as? [[String: Any]])
    var media = try #require(files[0]["media"] as? [String: Any])
    var video = try #require(media["video"] as? [String: Any])
    video["hdr"] = "hdrVivid"
    media["video"] = video
    files[0]["media"] = media
    show["files"] = files
    titles[1] = show
    var broken = titles[0]
    broken["added"] = "yesterday"
    json["titles"] = [broken] + titles + [["id": "half a title"]]
    let catalog = try JSONDecoder().decode(CatalogResponse.self, from: JSONSerialization.data(withJSONObject: json))
    #expect(catalog.titles.map(\.id) == titles.map { $0["id"] as? String })
    let decoded = catalog.titles[1]
    #expect(decoded.kind == .other && decoded.matched == .other && decoded.files[0].media?.video.hdr == .other)
}

@Test func capabilitiesLeaveOutStreamQualitiesThisClientCannotRequest() throws {
    var json = try #require(JSONSerialization.jsonObject(with: fixture("capabilities")) as? [String: Any])
    var features = try #require(json["features"] as? [String: Any])
    var playback = try #require(features["playback"] as? [String: Any])
    playback["streamQualities"] = ["compatible", "2160p", "1080p"]
    features["playback"] = playback
    json["features"] = features
    let capabilities = try JSONDecoder().decode(CapabilitiesResponse.self, from: JSONSerialization.data(withJSONObject: json))
    #expect(capabilities.features.playback.streamQualities == [.compatible, .p1080])
    #expect(capabilities.features.playback.subtitleDelay)
}

@Test func matchFixturesDecodeCandidatesAndManualMatches() throws {
    let candidates = try decodeFixture("catalog-search", as: [MatchCandidate].self)
    #expect(candidates.count == 2)
    let candidate = try #require(candidates.first)
    #expect(candidate.id == 10491 && candidate.tmdbId == 10491)
    #expect(candidate.title == "Unmatched" && candidate.year == 2003 && candidate.poster)
    #expect(candidate.overview == "A kickboxing champion returns to the ring for one last fight.")
    let bare = candidates[1]
    #expect(bare.tmdbId == 440962 && bare.title == "Unmatched")
    #expect(bare.year == nil && bare.overview == nil && !bare.poster)
    let encodedCandidates = try JSONEncoder().encode(candidates)
    let candidateJSON = try #require(JSONSerialization.jsonObject(with: encodedCandidates) as? [[String: Any]])
    #expect(candidateJSON[0]["tmdbId"] != nil && candidateJSON[0]["tmdbID"] == nil)
}

@Test func progressFixtureHoldsEveryonesBookmark() throws {
    let marks = try decodeFixture("progress", as: [String: PlaybackProgress].self)
    #expect(marks.count == 2 && marks["sienna"]?.finished == true)
    let progress = try #require(marks["ding"])
    #expect(progress.position == 754.2 && progress.duration == 1320)
    #expect(!progress.finished && progress.updated == 1763337600)
}

@Test func subtitleChoicesDecodeEveryKindAndReadNewerKindsAsNoChoice() throws {
    let decoder = JSONDecoder()
    func decode(_ json: String) throws -> SubtitleChoiceRecord {
        try decoder.decode(SubtitleChoiceRecord.self, from: Data(#"{"path":"/downloads/a.mkv","subtitle":\#(json)}"#.utf8))
    }
    #expect(try decode(#"{"kind":"off"}"#).subtitle == .off)
    #expect(try decode(#"{"kind":"sidecar","label":""}"#).subtitle == .sidecar(label: "", name: nil))
    #expect(try decode(#"{"kind":"sidecar","label":"","name":"a.ass"}"#).subtitle == .sidecar(label: "", name: "a.ass"))
    #expect(try decode(#"{"kind":"stream","index":3,"language":"eng"}"#).subtitle == .stream(index: 3, language: "eng"))
    #expect(try decode(#"{"kind":"stream","index":2}"#).subtitle == .stream(index: 2, language: nil))
    #expect(try decode("null").subtitle == nil)
    #expect(try decode(#"{"kind":"embedded","index":1}"#).subtitle == nil)
    #expect(throws: DecodingError.self) {
        try decoder.decode(SubtitleChoice.self, from: Data(#"{"kind":"embedded","index":1}"#.utf8))
    }
    let fixture = try decodeFixture("subtitle-choice", as: SubtitleChoiceRecord.self)
    #expect(fixture.subtitle == .sidecar(label: "cn", name: "The.Office.US.S02E01.1080p.BluRay.x265-RARBG-cn.srt"))
}

@Test func downloadAndLibraryFixturesDecodeWithoutLosingSizes() throws {
    let downloads = try decodeFixture("downloads", as: [DownloadItem].self)
    #expect(downloads[0].id == "0123456789abcdef")
    #expect(downloads[0].isTorrent && downloads[0].error == nil)
    #expect(downloads[0].total == 8589934592 && downloads[0].completed == 4294967296)
    #expect(downloads[0].progress == 50 && downloads[0].speed == 1048576 && downloads[0].left == 4096)
    #expect(downloads[0].status == .downloading && downloads[0].title == "The Office" && downloads[0].season == 2)
    #expect(downloads[0].titleId == downloads[0].name)
    #expect(downloads[1].status == .failed && downloads[1].error == "There is nothing behind that link")
    #expect(!downloads[1].isTorrent && downloads[1].total == 0 && downloads[1].left == nil)
    #expect(downloads[1].titleId == nil && downloads[1].title == downloads[1].name && downloads[1].season == nil)
    #expect(try JSONDecoder().decode(DownloadStatus.self, from: Data(#""seeding""#.utf8)) == .other)
    #expect(try decodeFixture("download", as: DownloadResponse.self).gid == downloads[0].gid)
    let library = try decodeFixture("library", as: LibraryResponse.self)
    #expect(library.items[0].isDirectory)
    #expect(library.items[0].size == nil && library.items[0].thumbnail == nil)
    #expect(library.items[1].id == "/downloads/Film & Cut.mkv")
    #expect(library.items[1].rel == "Film & Cut.mkv" && library.items[1].size == 8589934592)
    #expect(library.items[1].thumbnail == "/api/thumbnail?path=/downloads/Film%20%26%20Cut.mkv")
    #expect(library.disk.total == 1000000000000 && library.disk.percent == 40)
    let upload = try decodeFixture("upload", as: UploadResponse.self)
    #expect(upload.ok && upload.filename == "Series/Episode.mkv")
    let subtitle = try decodeFixture("subtitle-upload", as: SubtitleUploadResponse.self)
    #expect(subtitle.ok && subtitle.filename == "Episode.en.srt" && !subtitle.activated)
    #expect(subtitle.path == "/downloads/Series/Episode.en.srt" && subtitle.label == "en")
}

@Test func systemAndStreamFixturesDecode() throws {
    let system = try decodeFixture("system", as: SystemInfo.self)
    #expect(system.cpu.percent == 12.5 && system.cpu.temp == nil)
    #expect(system.memory.total == 8589934592 && system.memory.percent == 25)
    #expect(system.network.downloadSpeed == 1048576 && system.network.uploadSpeed == 4096)
    #expect(system.uptime == 3600)
    let stream = try decodeFixture("stream", as: StreamResponse.self)
    #expect(stream.ok && stream.title == "An episode" && stream.source == "youtube" && stream.quality == "1080p")
}

@Test func activePlayerFixtureDecodesKodiStreamObjects() throws {
    let player = try decodeFixture("player-active", as: PlayerState.self)
    #expect(player.active && !player.away && player.playerID == 1)
    #expect(player.title == "Episode.mkv" && player.file == "/downloads/Series/Episode.mkv")
    #expect(player.source == .file && player.quality == nil)
    #expect(player.percentage == 25.5 && player.time == 122.4 && player.totalTime == 480 && player.speed == 1)
    #expect(player.volume == 65 && player.muted == false && player.people == ["ding", "sienna"])
    #expect(player.currentAudioIndex == 0 && player.currentAudioStream?.channels == 2)
    #expect(player.currentAudioStream?.language == "eng" && player.currentAudioStream?.codec == "aac")
    #expect(player.currentVideoIndex == 0 && player.currentVideoStream?.codec == "hevc")
    #expect(player.currentVideoStream?.width == 1920 && player.currentVideoStream?.height == 1080)
    #expect(player.subtitles.map(\.index) == [0, 1])
    #expect(player.currentSubtitleIndex == 1 && player.subtitleEnabled)
    #expect(player.audioStreams.first?.id == 0)
    #expect(!player.last && player.next?.path == "/downloads/Series/Next.mkv")
    #expect(player.next?.title == "The Series" && player.next?.episodeTitle == "The Next One")
    #expect(player.next?.season == 2 && player.next?.episode == 2)
}

@Test func aPlayersClockRunsFromWhenItCame() throws {
    func player(speed: Int, total: Double) throws -> PlayerState {
        try JSONDecoder().decode(PlayerState.self, from: Data(#"{"active":true,"time":100.5,"totaltime":\#(total),"speed":\#(speed),"people":[]}"#.utf8))
    }
    let playing = try player(speed: 1, total: 110)
    #expect(abs(playing.received.timeIntervalSinceNow) < 5)
    #expect(abs(playing.position(at: playing.received + 4) - 104.5) < 0.001)
    // Never past the end, nor before it came.
    #expect(playing.position(at: playing.received + 60) == 110)
    #expect(playing.position(at: playing.received - 60) == 100.5)
    // How long it is need not be known.
    let endless = try player(speed: 1, total: 0)
    #expect(abs(endless.position(at: endless.received + 60) - 160.5) < 0.001)
    let paused = try player(speed: 0, total: 110)
    #expect(paused.position(at: paused.received + 60) == 100.5)
}

@Test func playersWithNothingOnAndWithoutStreamsDecode() throws {
    let inactive = try decodeFixture("player-inactive", as: PlayerState.self)
    #expect(!inactive.active && !inactive.away && inactive.volume == 65 && inactive.muted == true)
    #expect(inactive.playerID == nil && inactive.file == nil && inactive.title == nil)
    #expect(inactive.time == 0 && inactive.totalTime == 0 && inactive.percentage == 0 && inactive.speed == 0)
    #expect(inactive.audioStreams.isEmpty && inactive.videoStreams.isEmpty && inactive.subtitles.isEmpty)
    #expect(!inactive.last && inactive.next == nil && inactive.source == nil && inactive.quality == nil)
    let away = try decodeFixture("player-away", as: PlayerState.self)
    #expect(away.away && !away.active && away.volume == nil && away.muted == nil)
    let web = try decodeFixture("player-web", as: PlayerState.self)
    #expect(web.active && web.speed == 0 && web.source == .web && web.quality == "1080p" && web.next == nil)
    #expect(web.currentAudioStream == nil && web.currentVideoStream == nil && web.currentSubtitle == nil)
    #expect(!web.subtitleEnabled)
}

@Test func metadataReportsDeviceKeyAuthenticationAndLANAccess() throws {
    let capabilities = try decodeFixture("capabilities", as: CapabilitiesResponse.self)
    let status = try decodeFixture("status", as: StatusResponse.self)
    #expect(capabilities.auth == "device-key" && capabilities.lan)
    #expect(status.auth.required && !status.auth.pairing && status.auth.scheme == "device-key")
}
