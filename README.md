# Interlace

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

The self-hosted API behind Incandenza's TV page. Incandenza on iPhone and
Apple Watch controls aria2 downloads and Kodi playback on a Linux media box;
Apple Watch requests go through the iPhone. The native apps use the
`InterlaceClient/` Swift package.

- **Downloads** — add a magnet / HTTP link or upload a `.torrent`; it downloads
  via [aria2](https://aria2.github.io/) with live progress.
- **Playback** — browse the library and play files on the TV via
  [Kodi](https://kodi.tv/)'s JSON-RPC, with full transport controls.
- **Bookmarks** — everyone in the house has their own in every title, and
  watching together moves the bookmarks of everyone who is there.
- **Online streams** — paste a direct media URL or a website supported by
  [yt-dlp](https://github.com/yt-dlp/yt-dlp) and play it on Kodi without first
  downloading the complete video.

## Quick start

```bash
# 1. Configure
cp .env.example .env
# edit .env: set ARIA2_TOKEN, DOWNLOAD_DIR

# 2. Backend
cd backend
uv sync

# 3. Run
uv run python -m uvicorn app:app --host 0.0.0.0 --port 8000
```

Incandenza finds this URL as the `media` capability in its hub's `fleet.toml`
and sends its device key. See who gets in, below.

For production, run both aria2 and Interlace as systemd user services (see
below).

## Architecture

```
Incandenza (iPhone / Apple Watch via iPhone)
        │ HTTP + device key, over LAN or the gateway
        ▼
  Interlace  (FastAPI, :8000)  — REST API
        ├──► aria2 JSON-RPC   (127.0.0.1:6800)   add / list / control downloads
        ├──► library scan                         list playable videos
        └──► Kodi JSON-RPC    (127.0.0.1:9090)   plays, and tells what it does
```

Kodi runs in the GNOME desktop as the on-TV renderer. Interlace talks to it only
over JSON-RPC. Incandenza uses the API — never talks directly to aria2,
Kodi, or the filesystem.

## Features

- Add downloads by magnet/URL or `.torrent` upload; pause, resume, remove
- A catalog of films and seasons with TMDB's artwork; films and subtitles sent from the phone; deleting
- A subtitle in Chinese and the film's language for every film and episode by itself: with its own Chinese, else with a
  fansub's that fits, else with a translation
- Playback: pause, jump, stop, stop after this episode, volume, mute
- The phones hear of what the TV does as it does it, whoever did it
- Single pictures and a strip of 60 out of every video, HDR shown as SDR
- Online playback from direct MP4/WebM/HLS/DASH URLs and yt-dlp-supported sites
- 720p/1080p website playback via an ffmpeg copy-mux relay (no video re-encoding)
- Audio-track and video-stream selection
- Subtitle selection (including off), subtitle upload, audio/subtitle delay
- `npm run doctor` — built-in diagnostics for env, systemd services, disk,
  connectivity, and audio routing

## Tech stack

| Component | Technology |
|---|---|
| Backend | FastAPI + httpx (Python 3.14) |
| Services | aria2 and interlace as systemd user services |
| Chinese subtitles | ffmpeg, Xunlei's subtitle library, OpenSubtitles, Claude through Incandenza's hub |
| Client | Incandenza via the `InterlaceClient/` Swift package |

## Project layout

```
backend/
  app.py              FastAPI app + REST API
  auth.py             who a device key is, from Incandenza's registry
  events.py           what changed, for the phones that listen
  aria2_client.py     aria2 JSON-RPC client
  kodi_client.py      the line to Kodi: calls, and what it announces
  config.py           env-backed configuration
  downloads.py        what is on its way, and how much of it has arrived
  library.py          catalog scanning and metadata cache
  subtitles.py        which subtitle a video is seen with; files from a phone, their name and place
  chinese.py          a Chinese subtitle for every video: which it has, and the job that makes the others
  dialogue.py         what is said in a video and when, from its own subtitle or its sound
  fansubs.py          subtitles other people have made, and which of them fits a video
  translator.py       Claude's Chinese for a video's dialogue, through Incandenza's hub
  cues.py             subtitle files as cues: reading, writing, two languages together
  bookmarks.py        where each person is in what, and who they watch it with
  tv.py               what is on the TV, who is watching it, and their bookmarks
  playlist.py         what the TV plays after a file
  tv_subtitles.py     the subtitles the TV offers for a file
  stream_resolver.py  what a web address plays, by yt-dlp
  stream_relay.py     ffmpeg joining a web video's picture and sound for Kodi
  frames.py           single pictures and strips out of the videos
  store.py            library.db: schema and connection
  media.py            what ffprobe says about a file
  tmdb.py             TMDB metadata and art client
  doctor.py           CLI diagnostics
  pyproject.toml      Python project metadata + ruff config
  tests/              pytest suite
InterlaceClient/     Swift API package used by Incandenza
```

## Who gets in

Interlace listens on every interface and serves requests carrying a valid
Incandenza device key, including requests from the home LAN and requests using a
hostname. Every API route, including `/api/health`, requires:

```http
Authorization: Bearer <key>
```

Missing, unknown or revoked keys return HTTP 401 with
`{"detail": "device key required"}`, a known key that is neither an admin's nor
granted `media` 403 with `{"detail": "service not granted"}`. The peer address,
Host and `X-Incandenza` header do not decide access.

The verifier reads `~/.config/incandenza/devices.toml` at startup and reloads it
when its mtime changes. Set `INCANDENZA_DEVICES` to use another path. The registry
stores each device's name, SHA-256 key hash, admin flag, the `services` it was
granted and the `person` it belongs to; Incandenza's hub owns its add, grant and
revoke commands. Removing a device refuses its next request and ends its event
stream. While the registry is missing or invalid every request receives 503.

Kodi fetches `GET` / `HEAD /api/stream/relay/{token}` without a device key; those
routes accept only loopback peers and return HTTP 403 otherwise. Keep
`STREAM_RELAY_BASE_URL=http://127.0.0.1:8000`. The local doctor probe treats a
401 from `/api/health` as alive.

```bash
curl -H "Authorization: Bearer $INCANDENZA_KEY" http://<lan-ip>:8000/api/health
curl -H "Authorization: Bearer $INCANDENZA_KEY" http://<lan-ip>:8000/api/catalog
```

## Configuration reference

| Variable | Description |
|---|---|
| `INCANDENZA_DEVICES` | device registry path; defaults to `~/.config/incandenza/devices.toml` |
| `ARIA2_RPC_URL` | aria2 JSON-RPC endpoint |
| `ARIA2_TOKEN` | aria2 `rpc-secret` token |
| `DOWNLOAD_DIR` | directory aria2 saves to / library scans |
| `DATA_DIR` | database (`library.db`), art cache, frames and strips; defaults to `~/.local/share/interlace` |
| `TMDB_TOKEN` | TMDB API Read Access Token; empty serves parsed titles without art |
| `TMDB_LANGUAGE` | TMDB metadata language (default `en-US`) |
| `HUB_URL` | Incandenza's hub, which has Claude translate; without it and its key a video waits until a fansub's fits |
| `HUB_KEY` | this machine's device key, granted `translate` |
| `YT_DLP_PATH` | optional yt-dlp executable override; defaults to the installed Python module |
| `STREAM_COOKIES_FILE` | optional Netscape cookies file for authenticated sites |
| `STREAM_IMPERSONATE` | the browser yt-dlp passes for (default `chrome`) |
| `STREAM_RELAY_BASE_URL` | loopback URL Kodi uses to reach Interlace's local stream relay (default `http://127.0.0.1:8000`) |
| `STREAM_RELAY_INITIAL_BUFFER` | seconds of initial high-quality stream buffer |
| `STREAM_RELAY_READ_RATE` | relay input speed multiplier; values above 1 let the buffer recover after network stalls |
| `CONSOLE_PORT` | the port `doctor` probes (the systemd unit binds `0.0.0.0:8000` itself) |

## NPM scripts

| Script | What it does |
|---|---|
| `npm run doctor` | Run system diagnostics (env, services, disk, audio) |
| `npm run lint:backend` | ruff check |
| `npm run lint:backend:fix` | ruff check with auto-fix |
| `npm run test:backend` | Run the pytest suite |
| `npm run test:client` | Run the `InterlaceClient` Swift tests (macOS) |
| `npm run ci` | lint + test |
| `npm run restart` | doctor → restart aria2, backend and Kodi |

## Running as systemd user services

The units are `systemd/aria2.service` and `systemd/interlace.service`. `sudo apt install ffmpeg nodejs aria2` brings
what they call.

```bash
cp systemd/aria2.service systemd/interlace.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now aria2.service interlace.service
loginctl enable-linger "$USER"
```

After that `scripts/deploy.sh`, run on the Mac after a push, brings the box to what `main` holds and installs what
`backend/uv.lock` says.

### aria2 daemon

Example `~/.aria2/aria2.conf`:

```ini
enable-rpc=true
rpc-listen-port=6800
rpc-secret=YOUR_TOKEN
dir=/home/you/Downloads
continue=true
file-allocation=falloc
seed-time=0
save-session=/home/you/.aria2/aria2.session
input-file=/home/you/.aria2/aria2.session
bt-save-metadata=true
bt-load-saved-metadata=true
```

The last two keep what a magnet link stands for. Without them aria2 has to ask for it again after a restart, and until
somebody answers the download has no title and no files.

Avoid `force-save=true`: it leaves the `.aria2` control files of completed
downloads, and the catalog takes a file that has one for one still arriving.

### Kodi

Kodi runs inside the GNOME session as the user service `interlace-kodi-desktop.service`
(Wayland, fullscreen on the TV), started after GDM auto-login. It inherits the session's
PipeWire, so it needs no audio environment of its own. Machine setup: [SERVER.md](SERVER.md).

Interlace reaches it on 127.0.0.1:9090, which Kodi opens with Settings > Services > Control > Allow remote control from
applications on this system (`services.esenabled`). It does not use Kodi's web server.

Ctrl+Alt+K on the box's own keyboard shows or hides Kodi, even offline:
`scripts/local-rescue-hotkey.py`, installed by `systemd/interlace-local-rescue.service`.
Kodi's user service is `systemd/interlace-kodi-desktop.service`.

## API

The REST API is Incandenza's control plane. Use a LAN, tailnet or gateway base URL.
Requests carry the device key except for the loopback-only Kodi relay.

The key also says who is asking: its `name` in `devices.toml` is the person's id, under which their bookmarks
and subtitle choices are kept, and its `person` what the app calls them. A key without `person` is nobody's.

An error is `{"detail": "<a sentence for a person>"}`; only a malformed request gets FastAPI's own list.

- `GET /api/health` — liveness check

### Downloads

- `GET /api/downloads` — what is on its way, the failed ones last

```json
[
  {
    "gid": "0123456789abcdef",
    "name": "The.Office.US.S02.1080p.BluRay.x265-RARBG",
    "titleId": "The.Office.US.S02.1080p.BluRay.x265-RARBG",
    "title": "The Office",
    "season": 2,
    "status": "downloading",
    "total": 8589934592,
    "completed": 4294967296,
    "progress": 50.0,
    "speed": 1048576,
    "left": 4096,
    "files": [
      {
        "path": "/downloads/The.Office.US.S02.1080p.BluRay.x265-RARBG/The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv",
        "size": 734003200,
        "share": 0.43
      }
    ],
    "is_torrent": true,
    "error": null
  }
]
```

A download leaves the list when it is whole, also while aria2 still seeds it. What a magnet link stands for is looked
up first. Until that is known the link itself is listed as `waiting`, with nothing to count; then its download takes its
place, under another `gid`.

| Field | Rule |
|---|---|
| `titleId`, `title`, `season` | the title it brings, by the catalog's `id`, `title` and `season`; the catalog holds it from then on, but no more once it has `failed` with nothing on the disk. `titleId` and `season` are null and `title` is `name` when there is no video in it, or as long as nobody has answered for a link; `name` is then what the link calls it, `Magnet link` when it doesn't |
| `status` | `downloading`, `waiting`, `paused` or `failed` |
| `progress` | percent |
| `left` | seconds until it is whole at the present `speed` (bytes per second); null when that cannot be told |
| `files` | the videos it brings, in the catalog's order and by its `path`, each with its `size` in bytes and the `share` of it that has arrived, 0 to 1; `[]` when there is none, or as long as nobody has answered for a link |
| `error` | why it failed, as a sentence |

- `POST /api/downloads` — `{"uri"}`; adds a magnet or HTTP link and answers with its `gid`
- `POST /api/downloads/torrent` — the same for a `.torrent` file, the multipart field `file`
- `POST /api/downloads/{gid}/pause` / `POST /api/downloads/{gid}/resume`
- `DELETE /api/downloads/{gid}` — ends a download and deletes what has arrived of it, with the torrent file aria2 keeps;
  of a finished one only aria2's entry goes. The `gid` of a magnet link also ends the download it has led to

What aria2 refuses answers 400, and so does a link to a web page; a `gid` it does not know answers 404. Without aria2
all of these answer 503.

### Uploads

- `PUT /api/upload?name=Film.mkv` — a video, itself the body of the request; it is a title once it is whole. Answers
  `{"ok", "filename"}`, 409 when there is a file of that name, 422 when the catalog would not show it, and 507 when the
  disk is full. One that breaks off or stands still for five minutes leaves nothing behind
- `POST /api/upload/subtitle` — a `.srt`, `.ass`, `.ssa` or `.vtt` in the multipart field `file`, for the library video
  in `video_path`, or without that for what is on the TV. Answers
  `{"ok", "filename", "path", "label", "activated"}`; `activated` is whether the TV shows it now

A subtitle is kept as UTF-8, whatever it came in, as `<the video's name>.<label>` beside its video. The `label` is what
its name has after the video's, else the language its name ends in (`en`, `zh-Hans`, `chs&eng`), else its whole name; the
same label again replaces it. That of a web video is kept in `DATA_DIR/subtitles` for a day.

### Catalog

Every visible top-level entry of `DOWNLOAD_DIR` that is or holds a video is one
title: a show when any of its videos is named `SxxEyy`, otherwise a movie. Hidden
entries (leading `.`) and `sample` videos are left out. A title is there with all
its files from the moment aria2 knows their names, also when nothing of it is on the
disk yet, under the name its entry gives; what TMDB (with
`TMDB_TOKEN`) and `ffprobe` say about it is fetched in the background, so the
catalog waits for neither.

- `GET /api/catalog` — every title and how far everyone is with it

```json
{
  "revision": 1763600000000,
  "disk": {"free": 324000000000, "total": 490000000000},
  "titles": [
    {
      "id": "The.Office.US.S02.1080p.BluRay.x265-RARBG",
      "kind": "show",
      "title": "The Office",
      "year": 2005,
      "season": 2,
      "overview": "A mockumentary on a group of typical office workers.",
      "tmdbId": 2316,
      "poster": true,
      "backdrop": true,
      "logo": true,
      "runtime": 22,
      "certification": "15",
      "genres": ["Comedy"],
      "crew": [{"personId": 35796, "name": "Greg Daniels", "job": "Creator", "profile": true}],
      "matched": "auto",
      "cast": [{"personId": 17419, "name": "Steve Carell", "character": "Michael Scott", "profile": true}],
      "added": 1763251200,
      "people": [
        {"person": "ding", "state": "watching", "since": 1763337600, "next": "/downloads/The.Office.US.S02.1080p.BluRay.x265-RARBG/The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv"},
        {"person": "sienna", "state": null, "since": null, "next": null}
      ],
      "company": {"tv": ["ding", "sienna"], "device": ["ding"]},
      "screen": "tv",
      "files": [
        {
          "path": "/downloads/The.Office.US.S02.1080p.BluRay.x265-RARBG/The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv",
          "name": "The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv",
          "size": 734003200,
          "download": null,
          "extra": false,
          "season": 2,
          "episode": 1,
          "lastEpisode": null,
          "episodeTitle": "The Dundies",
          "episodeOverview": "Michael hosts the annual office awards at a local restaurant.",
          "airDate": "2005-09-20",
          "runtime": 22,
          "still": true,
          "strip": true,
          "media": {
            "duration": 1318.4,
            "video": {"codec": "hevc", "width": 1920, "height": 1080, "bitDepth": 10, "hdr": null},
            "audio": [{"codec": "aac", "channels": 2, "language": "eng", "title": null, "atmos": false, "default": true}],
            "subtitles": [{"index": 2, "codec": "subrip", "language": "eng", "title": "English", "forced": false}]
          },
          "chinese": {"source": "supplied", "by": null, "path": null, "error": null},
          "subtitles": [
            {
              "path": "/downloads/The.Office.US.S02.1080p.BluRay.x265-RARBG/The.Office.US.S02E01.1080p.BluRay.x265-RARBG-cn.srt",
              "name": "The.Office.US.S02E01.1080p.BluRay.x265-RARBG-cn.srt",
              "label": "cn"
            }
          ],
          "progress": {"ding": {"position": 754.2, "duration": 1320.0, "finished": false, "updated": 1763337600}}
        }
      ]
    }
  ]
}
```

`revision` rises with every change, by whoever or whatever made it. `disk` is the one the titles are on, in bytes.
`titles` holds those with a file still arriving, then the others on disk, newest `added` first, then those somebody
finished before their files went.

| Field | Rule |
|---|---|
| `id` | the entry's name under `DOWNLOAD_DIR` |
| `kind` | `movie` or `show` |
| `title`, `year` | TMDB's when matched, else parsed from the name; `year` is null when there is none |
| `season` (title) | the one season the entry's name says it holds, null otherwise and when its videos are of several. Such a title wears the season's own poster, overview, year and cast where TMDB has them, the show's otherwise |
| `overview`, `tmdbId`, `episodeTitle` | null without a TMDB match |
| `poster`, `backdrop`, `logo` | whether `/api/art` has that image; `logo` is TMDB's English or language-neutral title logo |
| `runtime` | minutes: a movie's runtime, a show's usual episode length, an episode's own length; null when TMDB has none |
| `certification` | the United Kingdom rating (a movie's GB release date, a show's GB content rating), null when TMDB has none |
| `genres` | TMDB's genre names in TMDB's order, `[]` without a match |
| `crew` | at most three: a movie's directors (`job` `Director`), a show's creators (`job` `Creator`); `profile` as for `cast` |
| `matched` | `auto` when the server picked the TMDB entry, `manual` when a client set it with `POST /api/catalog/match`, null without a match |
| `cast` | TMDB's billing order, at most twelve; `profile` is whether `/api/art` has the person's photo |
| `episodeOverview`, `airDate`, `still` | the episode's TMDB overview, air date (`YYYY-MM-DD`) and whether `/api/art` has its still; null / false for files that are not a matched episode |
| `media` | what `ffprobe` reads from the file, cached by path, size and mtime; null until the file has been probed or when probing fails. `hdr` is `dolbyVision`, `hdr10plus`, `hdr10`, `hlg` or null, the best the file carries; `language` is the stream's ISO 639-2 tag or null; `atmos` marks a Dolby Atmos (TrueHD or E-AC-3 JOC) track; a subtitle's `index` is that of its stream in the file |
| `added` | the mtime of its newest video, Unix seconds; 0 as long as none of them is on the disk |
| `people` | how far everyone is, in registry order: `state` is `want` until they play it, `watching` until they finish it, then `watched`, and null when it is not theirs; `since` is when they put it there or last played it, Unix seconds; `next` is the file to go on with: the one they played last, else the next unfinished one, and the first once all are finished; null while that file is still arriving. A title's `extra` files do not count |
| `company` | the ids of everyone who was watching the last time the caller watched it, on the TV and on a device; the caller alone before that |
| `screen` | what the caller last watched it on, `tv` or `device`; null before that |
| `files` | a show's episodes by season and episode, specials last; a movie's videos by name; then the `extra` ones. `[]` for a watched title whose files are gone |
| `download` | how much of the file has arrived, 0 to 1, by aria2's own count (0 for one aria2 does not name that has a `.aria2` beside it or beside its entry); null once it is whole, and only then can it be played |
| `extra` | neither the film nor an episode: a show's videos without an episode number, a movie's that are less than half as long as its longest |
| `strip` | whether `/api/strip` has the file's strip of frames |
| `season`, `episode` | from `SxxEyy`, null otherwise |
| `lastEpisode` | the last episode of a double-episode file (`S03E12E13`, `S03E12-E13`, `S03E12-13` give 13), null otherwise; such a file's `episodeTitle` joins its episodes' titles with ` / ` and its `runtime` sums theirs |
| `subtitles` | `.srt .ass .ssa .vtt` files named after the video, beside it or in a folder `Subs` or `Subtitles` there; `label` is what sits between the video's stem and the extension, leading `.`, `-`, `_` and spaces stripped, `""` when nothing is left. Then all that lie in `Subs/<the video's stem>/`, and in `Subs/` itself when no other video is beside this one; their `label` is their name without its leading number, so `2_English.srt` and `3_English.srt` are `English` and `English 2` |
| `chinese` | where its Chinese subtitle is from, see [Chinese subtitles](#chinese-subtitles); null while that is not known, for an `extra` file and for a film in Chinese |
| `progress` | the bookmark of everyone who has one in the file, by person |

- `GET /api/art?id=<title id>&kind=poster|backdrop|logo` — the title's cached image:
  poster `image/jpeg` 500 px wide, backdrop `image/jpeg` 1280 px wide, logo `image/png` 500 px wide
  with transparency; 404 when the title has none
- `GET /api/art?id=<title id>&kind=profile&person=<personId>` — a cast or crew member's photo,
  `image/jpeg` 185 px wide; only for a person in that title's `cast` or `crew`
- `GET /api/art?id=<title id>&kind=still&season=<n>&episode=<n>` — an episode still,
  `image/jpeg` 1280 px wide; only for an episode in that title's `files`

Clients never reach TMDB: every image is fetched once by the server and served from its cache, `DATA_DIR/art`, which
can be emptied at any time.

Every call below that changes the catalog returns it, as `GET /api/catalog` does. One that names a title answers
404 when there is none with that `id`.

### Bookmarks

A title is a person's once they want to watch it, play it or mark it watched. One that is still to come counts as on
disk, here and under [Watched and deleting](#watched-and-deleting).

- `POST /api/bookmark` — `{"id"}`; the caller wants to watch a title on disk
- `DELETE /api/bookmark` — `{"id"}`; takes the caller's bookmark out, and forgets where they were in the title

### Watching together

Whoever starts a video says who is watching, and it moves the bookmarks of exactly those `people`. A sitting is
one opening of a file, on the TV or on a device:

- it starts where the one furthest back is; those who have finished the file hold nobody back
- someone who is further on keeps their place until the sitting reaches it, and moves with it from there, so
  watching with somebody never puts anyone back
- people may join and leave while it plays
- afterwards each goes on from their own bookmark; who was watching is only the suggestion for the next time, on
  the same kind of screen

### Matching

A wrong automatic match is corrected by hand. A manual match outlives rescans and server restarts and
is keyed by the title `id`.

- `GET /api/catalog/search?id=<title id>&query=<text>` — TMDB candidates of the title's `kind`, at most
  ten in TMDB's order: `[{"tmdbId", "title", "year", "overview", "poster"}]`. `query` defaults to the
  title's current name; `year` and `overview` may be null; `poster` is whether `/api/catalog/poster` has one
- `GET /api/catalog/poster?id=<title id>&tmdbId=<n>` — a candidate's poster, `image/jpeg` 342 px wide;
  only for a `tmdbId` that the latest search for that title returned, 404 otherwise
- `POST /api/catalog/match` — `{"id", "tmdbId"}`; stores the manual match and refetches the title's details
  and artwork. A `tmdbId` TMDB does not know for the title's `kind` answers 404
- `DELETE /api/catalog/match` — `{"id"}`; drops the manual match and matches automatically again

Watched titles match the same way.

### Watched and deleting

Watched and deleted are separate: the server never deletes on its own. A deleted title stays in the
catalog, with its match and artwork, as watched by everyone who had finished it. One downloaded again under the
same name is there to watch again.

- `POST /api/catalog/watched` — `{"id"}`; finishes every file of a title on disk the caller has not, at its known duration
- `DELETE /api/catalog/watched` — `{"id"}`; forgets the caller's progress in every file of a title on disk
- `POST /api/catalog/place` — `{"path"}`; the caller goes on from that file: everything before it in its title is
  watched, it and what follows is not
- `DELETE /api/catalog/title` — `{"id"}`; deletes the title's entry under `DOWNLOAD_DIR`, a loose file with its
  subtitles, and ends its download if it is still arriving
- `DELETE /api/catalog/file` — `{"path"}`; deletes one file with its subtitles and everyone's places in it. A title's
  last file takes the title along, as above. 409 for one of several as long as aria2 has the title's download, which
  would write it anew
- `DELETE /api/catalog/subtitle` — `{"path"}`; deletes one of a file's `subtitles` and forgets who chose it. The TV stops
  showing it first. 409 as long as it is still arriving

### Progress

One record per person and file. `path` is a library video's absolute path: outside `DOWNLOAD_DIR` answers 403, a
missing file 404.

- `GET /api/progress?path=` — everyone's record by person: `{"ding": {"position", "duration", "finished", "updated"}}`
- `POST /api/progress` — `{"path", "position", "duration", "people", "sitting"}`; moves the bookmarks of `people`,
  the caller's when none are named, under the rules above. `sitting` is any id the player gives one opening of the
  file. Times are seconds; `finished` is `position >= 0.9 × duration`; `updated` is the server's Unix time

### Chinese subtitles

Every film and episode gets a subtitle in Chinese and its own language by itself once its file is whole, one after the
other, whoever watches meanwhile. The first Chinese of these that there is counts, and the catalog names it in the
file's `chinese`:

| `source` | The Chinese | `by` |
|---|---|---|
| `embedded` | a track of the film | null |
| `supplied` | a file that came with it, or that somebody added | null |
| `fansub` | one from Xunlei's subtitle library, chosen by how it fits the film | the fansub's name, null when the file does not say |
| `translated` | the film's own dialogue, translated by Claude | the model, as `Opus 5.6` |
| null | none to be had, and `error` says why in a sentence; it is tried again another day | null |

`path` is the file that was made for it, one of the file's `subtitles`: the Chinese and below it what the film says.
What the Chinese passes over is translated. The Chinese is the larger of the two on the TV, by tags in braces that
whoever draws the lines in another way leaves out. `path` is null when a track of the film or a file that came with it
is shown as it is: until the other is made, and for good when it has both languages already or is pictures. It also
stays as it is while the film's own words are nowhere to be had as text, and a fansub's is in Chinese only then.

The file is `<the video's name>.zh.srt`, or `<the video's name>.zh-Hans.srt` where one that came with the film is called
that; none is written over. When somebody deletes it, the film's own Chinese takes its place as it is, a translation
that of a fansub's, and nothing that of a translation.

It is what is shown until somebody chooses otherwise. A choice made while there was no Chinese yet does not count
against it.

The `subtitles` event tells of those on their way, in the order they are made:

```json
[{"path": "/downloads/…/The.Office.US.S02E01.1080p.BluRay.x265-RARBG.mkv", "titleId": "The.Office.US.S02.1080p.BluRay.x265-RARBG", "stage": "translating", "share": 0.43}]
```

`stage` is `waiting` while another one's turn comes first or somebody does not answer, `finding` while the film's own
track is read and a fansub's looked for, then `translating`; `share` is how far that stage is, 0 to 1. A film with a
Chinese of its own is among them while the film's words are put under that.

### Subtitle choice

The subtitle a person picked for a file, with the same `path` rules as progress.
`subtitle` is one of:

| `subtitle` | Means |
|---|---|
| `{"kind": "off"}` | subtitles off |
| `{"kind": "sidecar", "label": "cn", "name": "…-cn.srt"}` | a sidecar from the catalog's `subtitles`: the file finds its own by `name` (optional), another file of the title the one with the same `label` |
| `{"kind": "stream", "index": 3, "language": "eng"}` | the embedded subtitle stream at this container stream index; `language` is optional |

- `GET /api/subtitle-choice?path=` — `{"path", "subtitle"}`: the file's own choice, else the latest made for
  another file of the same title, else its Chinese subtitle, else `null`
- `POST /api/subtitle-choice` — `{"path", "subtitle"}`; stores and returns it

### Files

- `GET` / `HEAD /api/file?path=<absolute>` — the file's bytes for on-device playback,
  with `Range` requests (206, `Content-Range`, `Accept-Ranges: bytes`). Serves only
  videos and `.srt .ass .ssa .vtt` subtitles under `DOWNLOAD_DIR`: 403 outside it or
  for any other extension, 404 when missing. The device key goes in the
  `Authorization` header as on every other route.
- `GET /api/frame?path=<absolute>&at=<seconds>` — the picture at that moment, `image/jpeg` 1280 px wide; 404 where there
  is none
- `GET /api/strip?path=<absolute>` — 60 pictures of 320 x 180 spread evenly over a video, ten across and six down, each
  from the middle of its 60th: `image/jpeg`, 404 until it has been made

The strips are made in the background, one after the other, and only while nothing is on the TV and no phone reads a
video. They stay in `DATA_DIR/strips` as long as their video is there, the latest 200 single pictures in
`DATA_DIR/frames`.

### Live

- `GET /api/events` — server-sent events: `player` with the body of `GET /api/player`, `downloads` with that of
  `GET /api/downloads`, `subtitles` with the [Chinese subtitles](#chinese-subtitles) on their way, `catalog` with
  `{"revision": n}`. One of each comes at once and another whenever that part has changed; a comment every 15 s shows
  that the connection still stands

A phone counts a film's seconds itself. A `player` event comes when something starts, stops, jumps, pauses or is set
otherwise, not because time passes.

### Playback

- `POST /api/play` — `{"path", "people", "position"}`; plays a library video on the TV. `people` are who is watching,
  those who last watched the title on the TV with the caller when none are named; `position` is where to start, where
  they are in it when left out
- `POST /api/stream` — `{"url", "quality"}`; plays a link: a media file, or a page in which yt-dlp finds a video.
  `quality` is `1080p` (when left out), `720p` or `compatible`. Answers `{"ok", "title", "source", "quality"}`

Both answer once it plays, after 28 s at most, and only from then on do `GET /api/player` and the events name it. A
later start or a stop calls off the one under way, which answers 409.

A library video is followed by the later ones of its title in the catalog's order, up to the first that is still
arriving; `extra` files neither follow nor are followed. Whoever is watching stays with it: their bookmarks move on
through these files, also when one is picked at the TV and when Kodi or this service starts anew, until something else
plays or nothing has for 30 s. So does the subtitle one of them chose or sent. Where nobody has, a library video is
shown with its [Chinese subtitle](#chinese-subtitles), also with one that is made while it plays.

- `GET /api/player` — what is on

| Field | Rule |
|---|---|
| `active` | whether something is on. If not there are only `away`, `volume`, `muted` and an empty `people` |
| `away` | Kodi does not answer; `volume` and `muted` are null then |
| `file`, `source` | the path or address, and `file` or `web` |
| `title`, `quality` | a web video's own title, a file's name; a web video's height as `1080p`, null when it is not known |
| `time`, `totaltime` | in seconds, to the millisecond; `totaltime` is 0 when there is no end. After a jump `time` is at once where it goes |
| `speed` | how fast it runs now, 0 while it is paused |
| `tempo` | how fast it was asked to run, 1 for what is newly started. Kodi gets there within two seconds, and runs the last two seconds of a file at 1 |
| `people` | whose bookmarks move with it |
| `last` | whether the TV stops after this file |
| `next` | the file that follows by itself, `{"path", "title", "season", "episode", "episodeTitle"}`, or null |
| `audiostreams`, `videostreams` | as Kodi has them, `currentaudiostream` and `currentvideostream` too |
| `subtitles` | those Kodi has, then the files in the catalog it has not loaded, `[{"index", "language", "name"}]`; one that is deleted meanwhile is no longer there, so `index` can have gaps. The `name` of one that was made here is its `by`, `Fansub` without that, and `Bilingual` when the Chinese in it is the film's own. `subtitleenabled` tells whether `currentsubtitle` is shown |

- `POST /api/player/paused` — `{"paused"}`
- `POST /api/player/tempo` — `{"tempo"}`, 0.8 to 1.5, also for the files that follow by themselves; the voices keep their
  pitch. Kodi has no sound outside of that
- `POST /api/player/stop` — takes off what is on, and calls off what is on its way
- `POST /api/player/last` — `{"last"}`; whether the TV stops after this file
- `POST /api/player/people` — `{"people"}`; who is watching from now on, also of a library video that was picked at the TV
- `POST /api/player/seek` — `{"percentage"}`; `POST /api/player/skip` — `{"seconds"}`, back when negative
- `POST /api/player/audio` / `POST /api/player/video` — `{"index"}`
- `POST /api/player/subtitle` — `{"value"}`, an `index` or `off`, `on`, `next`, `previous`; kept for everyone watching
- `POST /api/player/volume` — `{"level"}`; `POST /api/player/mute` — `{"muted"}`
- `POST /api/player/subtitle-delay` / `POST /api/player/audio-delay` — `{"direction", "steps"}`; `minus` or `plus`, 25 ms
  a step, one when left out

These answer 409 when what is on does not allow it, 502 when Kodi refuses and 503 while Kodi is not running.

#### Web videos

Most sites have 720p and 1080p as two streams, picture and sound. `ffmpeg` (`sudo apt install ffmpeg`) joins them for
Kodi as they are, without encoding anything. What it joins cannot be sought in, so a jump runs another `ffmpeg` from
the keyframe before the second asked for, and `time` then says which that is.

#### Bilibili login cookies

Bilibili limits anonymous playback to lower resolutions. A logged-in standard
account can access normal 1080p when the video provides it. 1080P high bitrate
and 4K may still require a premium account.

1. Log into Bilibili in a browser and export cookies for `.bilibili.com` in
   Netscape `cookies.txt` format.
2. Save the exported file at:

   ```text
   backend/.secrets/bilibili-cookies.txt
   ```

3. Restrict access to the file:

   ```bash
   chmod 600 backend/.secrets/bilibili-cookies.txt
   ```

4. Add its absolute path to the project `.env`:

   ```env
   STREAM_COOKIES_FILE=/home/you/Interlace/backend/.secrets/bilibili-cookies.txt
   ```

5. Restart Interlace:

   ```bash
   systemctl --user restart interlace.service
   ```

The `backend/.secrets/` directory is ignored by Git. Cookies are equivalent to
login credentials: never commit, publish, or share this file.

## Audio / HDMI troubleshooting

**Symptom:** video on TV, audio from built-in speakers.

The audio chain is:

```
Kodi → PipeWire (PIPEWIRE sink) → WirePlumber → correct ALSA sink
```

When any link breaks, audio falls back to internal speakers. `npm run doctor`
checks most of these automatically.

1. **User in `audio` group** — `sudo usermod -aG audio $USER && reboot`
2. **Kodi audio device** — set `PIPEWIRE:Default` in `~/.kodi/userdata/guisettings.xml`
3. **WirePlumber HDMI priority** — create a rule at `~/.config/wireplumber/wireplumber.conf.d/51-hdmi-default.conf` that gives HDMI sinks higher priority than built-in speakers

---

**Symptom:** audio comes out of the right HDMI device, but even with Kodi *and*
the TV both maxed it is far quieter than a laptop plugged straight into the same
HDMI input.

The PipeWire HDMI sink has its own master volume, applied **as a software gain
before the signal leaves the box**. HDMI is a fixed 0 dB passthrough at the ALSA
level, so this sink volume is the *only* gain stage in the chain — if it sits
below 100% (e.g. `vol: 0.40`), nothing downstream (Kodi, the TV) can recover the
lost level. WirePlumber persists per-route volume in
`~/.local/state/wireplumber/default-routes` and restores it on every boot, so a
value that was once turned down stays down across reboots.

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
wpctl get-volume @DEFAULT_AUDIO_SINK@        # check current; 1.00 = full 0 dB
wpctl set-volume  @DEFAULT_AUDIO_SINK@ 1.0   # set HDMI sink to 100%
```

⚠️ With Kodi and the TV already turned up, jumping the sink to 100% is loud —
turn the TV down before testing. The new value is saved by WirePlumber and
survives reboot; confirm it stuck with:

```bash
grep hdmi ~/.local/state/wireplumber/default-routes
# channelVolumes should read [1.000000, 1.000000]
```

## Black screen / Kodi has no video output

RPC checks can all pass while the TV shows nothing. Restart Kodi with
`systemctl --user restart interlace-kodi-desktop`. Full checklist: SERVER.md.

## Known limitations

- **Subtitle/audio delay** — Kodi's JSON-RPC only exposes relative `+/-` step
  actions; absolute values can't be read or set.
- **Broadcasts** — a web video without an end can be stopped, not paused or jumped in.
- **`python-dotenv` vs `import dotenv`** — the pip package is `python-dotenv`;
  the Python import is `dotenv`.

## License

MIT — see [LICENSE](LICENSE).
