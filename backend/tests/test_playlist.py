"""What follows a file on the TV."""

import pytest

import config
import library
import playlist
from store import database


@pytest.fixture
def root(monkeypatch, tmp_path):
    root = (tmp_path / "films").resolve()
    monkeypatch.setattr(config, "DOWNLOAD_DIR", root)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr("media.probe", lambda *args, **kwargs: None)
    yield root
    library.close_media_probes()


def add(root, *names):
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"video")


def names(path):
    following = playlist.of(path)
    return [entry.rsplit("/", 1)[-1] for entry in following.after]


def test_a_show_goes_on_through_its_seasons_and_nothing_else(root):
    add(
        root,
        "Show.S01-S02/S01/Show.S01E01.mkv",
        "Show.S01-S02/S01/Show.S01E02.mkv",
        "Show.S01-S02/S01/Show.S01E02.sample.mkv",
        "Show.S01-S02/S01/Show.S01E03.mkv",
        "Show.S01-S02/S01/Behind the scenes.mkv",
        "Show.S01-S02/S02/Show.S02E01.mkv",
        "Another.S01/Another.S01E01.mkv",
    )
    following = playlist.of(root / "Show.S01-S02/S01/Show.S01E02.mkv")
    assert [path.rsplit("/", 1)[-1] for path in following.after] == ["Show.S01E03.mkv", "Show.S02E01.mkv"]
    assert following.file["episode"] == 2 and following.next["path"] == following.after[0]
    assert names(root / "Show.S01-S02/S02/Show.S02E01.mkv") == []
    # An extra stands alone.
    assert names(root / "Show.S01-S02/S01/Behind the scenes.mkv") == []


def test_it_ends_before_an_episode_that_is_still_arriving(root, monkeypatch):
    add(root, *(f"Show.S01/Show.S01E0{number}.mkv" for number in (1, 2, 3, 4)))
    scan = library.scan_title

    def arriving(title_id):
        title = scan(title_id)
        title["files"][2]["download"] = 0.4
        return title

    monkeypatch.setattr(library, "scan_title", arriving)
    assert names(root / "Show.S01/Show.S01E01.mkv") == ["Show.S01E02.mkv"]
    assert playlist.of(root / "Show.S01/Show.S01E02.mkv").next is None


def test_a_film_goes_on_with_its_second_part_only(root, monkeypatch):
    add(root, "Film.2020/Film.2020.CD1.mkv", "Film.2020/Film.2020.CD2.mkv", "Film.2020/Trailer.mkv")
    scan = library.scan_title

    def told_apart(title_id):
        title = scan(title_id)
        for file in title["files"]:
            file["extra"] = file["name"] == "Trailer.mkv"
        return title

    monkeypatch.setattr(library, "scan_title", told_apart)
    assert names(root / "Film.2020/Film.2020.CD1.mkv") == ["Film.2020.CD2.mkv"]
    assert names(root / "Film.2020/Trailer.mkv") == []


def test_the_next_one_is_named(root):
    add(root, "Show.S01/Show.S01E01.mkv", "Show.S01/Show.S01E02-E03.mkv")
    first, second = (root / "Show.S01" / name for name in ("Show.S01E01.mkv", "Show.S01E02-E03.mkv"))
    unnamed = {"path": str(second), "title": "Show", "season": 1, "episode": 2, "episodeTitle": None}
    assert playlist.of(first).next == unnamed
    with database() as db:
        db.execute("INSERT INTO matches (title_id, tmdb_id, title, looked_up) VALUES ('Show.S01', 7, 'The Show', 0)")
        for episode, title in ((1, "Begin"), (2, "Middle"), (3, "End")):
            db.execute("INSERT INTO episodes (tmdb_id, season, episode, title) VALUES (7, 1, ?, ?)", (episode, title))
    assert playlist.of(first).next == unnamed | {"title": "The Show", "episodeTitle": "Middle / End"}


def test_a_file_the_catalog_leaves_out_has_nothing(root):
    add(root, "Film.2020/Film.2020.mkv", "Film.2020/Film.2020.sample.mkv")
    assert playlist.of(root / "Film.2020/Film.2020.sample.mkv") is None
    assert playlist.of(root / "Gone.2020/Gone.2020.mkv") is None
