# InterlaceClient

Interlace's `/api` contract for iOS 27, watchOS 27 and macOS 26, in Swift 6.

```swift
import InterlaceClient

let client = InterlaceClient(key: { deviceKey }) {
    // Read the app's current configuration on every request.
    InterlaceEndpoint(url: serverURL)
}
// A person goes by the name of their device key.
let catalog = try await client.catalog()
if let file = catalog.titles.first?.next(for: [person]) {
    try await client.play(path: file.path, people: [person])
}
```

The endpoint URL is the server root, optionally including a reverse proxy's base
path, without `/api`. The endpoint closure is `@Sendable`; the app owns its
synchronization. A nil endpoint throws `InterlaceError.notConfigured`.
Every HTTP request carries `Authorization: Bearer <device key>` from the key closure the app passes in.

For the watch, implement `Transport.perform(_:)` and initialize
`InterlaceClient(transport: relay)`. Put `JSONEncoder().encode(request)` in a
WatchConnectivity message dictionary as `Data`. On the phone, decode the request,
call its `HTTPTransport.perform(_:)`, and send the encoded `InterlaceResponse`
back. Requests contain no endpoint; the phone supplies its own.
Transports return non-2xx statuses unchanged; the client maps them to typed errors.

`events()` follows the server over one connection: the player, the downloads and the catalog's revision come at
once and again whenever they change. It ends by throwing when the connection drops, and the app follows again after a
moment. It needs an `EventTransport`, which `HTTPTransport` is; a watch relay asks for `player()` instead.
The server says nothing while a film just plays on: `PlayerState.position(at:)` runs its clock from the last word.
`play(path:people:position:)` and `stream(url:quality:)` return once it is on, and throw when the TV cannot play it.

`catalog()` and `art(titleID:kind:)` fetch titles and images; `progress(path:)` reads everyone's bookmark in a file and `saveProgress(path:position:duration:people:sitting:)` moves those of the people watching; `play(path:people:position:)` and `setPeople(_:)` say who is watching the TV. `markWatched(titleID:)` and `markUnwatched(titleID:)` finish or clear a whole title, and `goOn(from:)` puts the key's person at one of its files; `deleteTitle(titleID:)` deletes its files, `deleteFile(path:)` one of them. `addBookmark(titleID:)` and `removeBookmark(titleID:)` make a title the key's person's or not. `subtitleChoice(path:)` and `saveSubtitleChoice(path:choice:)` read and store the subtitle picked for a file.
Every call that changes the catalog returns the new one, so an app shows it without reading again; the higher
`revision` is the newer one. A file with a `download` is still arriving and cannot be played yet, and
`CatalogTitle.next(for:)` is nil while that is the one to go on with.
`downloads()` lists what is on its way under the name its title will have; `removeDownload(gid:)` also deletes what
has arrived of it.
`HTTPTransport.fileRequest(path:)` builds an authenticated request for file streaming. `frame(path:at:)` gives the
picture at one moment of a video and `strip(path:)` one picture of 60 moments, ten across and six down, both as JPEG.
Only `HTTPTransport` streams files; a watch relay cannot.

`uploadRequest(fileName:)` is the request that brings a film to the TV. The app gives it with the file to
`uploadTask(with:fromFile:)` of a session of its own, a background one, so that the film goes on its way while
the app is away. 409 means that a file of that name is there, 507 that the disk is full.

`upload(fileURL:to:fileName:progress:)` requires `FileUploadTransport`, which `HTTPTransport`
implements. HTTP uploads stream the multipart headers, the file in chunks, and the
closing boundary as the request body, so they need no copy of the file; `progress`
gets the fraction sent. Cancelling the calling Task cancels the upload and throws
`CancellationError`.
Torrent and subtitle uploads also accept `Data` for a relay, or a file URL for
streaming. A subtitle upload without `videoPath` attaches to whatever Kodi is
playing, library file or online stream; `label` is what the catalog calls it from then on, and the same label
again replaces it. There is no in-memory video upload API.

Response models and transport values are `Sendable`. Client calls can be made
from a main-actor app, and actor-based relays can conform to `Transport`.

The models follow the current backend dictionaries rather than the old remote's
permissive coercions. Wire enums decode a value newer than the client as `other`;
the catalog leaves out a title it cannot decode, and a subtitle choice of a newer
kind reads as none. An error status without a string `detail` reads as a plain
sentence, never the server's JSON. Library directory sizes are absent; inactive player fields
default to zero/empty, and Kodi's empty current-stream objects become nil. Volume
and mute are optional because nobody knows them while Kodi is away.
Request arguments are sent unchanged; validation and path policy belong to the
server. Stream quality defaults to `1080p`, matching `StreamIn`.

```sh
swift build
swift test
```

In an environment that prevents SwiftPM's nested sandbox, use
`swift build --disable-sandbox` and `swift test --disable-sandbox`.
