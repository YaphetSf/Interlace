"""Which subtitles the TV offers, and which one a choice made on another file or screen means."""

import pytest

from tv_subtitles import counterpart, offered


def kodi(index, language, name):
    return {"index": index, "language": language, "name": name}


def sidecar(name, label):
    return {"path": f"/films/{name}", "name": name, "label": label}


def video(name, sidecars=(), streams=(), chinese=None):
    return {"name": name, "subtitles": list(sidecars), "media": {"subtitles": list(streams)}, "chinese": chinese}


def stream(index, language, title=None):
    return {"index": index, "codec": "subrip", "language": language, "title": title, "forced": False}


def shown(subtitles):
    return [(entry.shown["index"], entry.shown["language"], entry.shown["name"]) for entry in subtitles]


def test_kodis_list_is_told_without_its_marks():
    listed = [kodi(0, "eng", "(External)"), kodi(1, "chi", "Simplified (External)"), kodi(2, "eng", "SDH")]
    file = video(
        "Show.S01E01.mkv",
        [sidecar("Show.S01E01.en.srt", "en"), sidecar("Show.S01E01.Simplified.zh.srt", "Simplified.zh")],
        [stream(3, "eng", "SDH")],
    )
    subtitles = offered(listed, file)
    assert shown(subtitles) == [(0, "eng", ""), (1, "chi", "Simplified"), (2, "eng", "SDH")]
    assert [entry.choice for entry in subtitles] == [
        {"kind": "sidecar", "label": "en", "name": "Show.S01E01.en.srt"},
        {"kind": "sidecar", "label": "Simplified.zh", "name": "Show.S01E01.Simplified.zh.srt"},
        {"kind": "stream", "index": 3, "language": "eng"},
    ]
    assert [entry.path for entry in subtitles] == [f"/films/{sidecar['name']}" for sidecar in file["subtitles"]] + [
        None
    ]
    assert all(entry.listed for entry in subtitles)


def test_files_kodi_has_not_found_come_after_its_own():
    file = video(
        "Show.S01E01.mkv",
        [
            sidecar("Show.S01E01.en.srt", "en"),
            sidecar("2_English.srt", "English"),
            sidecar("3_English.srt", "English 2"),
        ],
    )
    subtitles = offered([kodi(0, "eng", "(External)")], file)
    assert shown(subtitles) == [(0, "eng", ""), (1, "", "English"), (2, "", "English 2")]
    assert [(entry.path, entry.listed) for entry in subtitles] == [
        ("/films/Show.S01E01.en.srt", True),
        ("/films/2_English.srt", False),
        ("/films/3_English.srt", False),
    ]
    # Once Kodi has loaded one it is in its list, and still the same choice.
    again = offered([kodi(0, "eng", "(External)"), kodi(1, "", "3_English (External)")], file)
    assert shown(again) == [(0, "eng", ""), (1, "", "English 2"), (2, "", "English")]
    assert again[1].choice == subtitles[2].choice


@pytest.mark.parametrize(
    ("source", "by", "name"),
    [
        ("translated", "Opus 5.6", "Opus 5.6"),
        ("fansub", "霧港字幕组", "霧港字幕组"),
        ("fansub", None, "Fansub"),
        # With the film's own words under the Chinese it has or came with.
        ("embedded", None, "Bilingual"),
        ("supplied", None, "Bilingual"),
    ],
)
def test_one_that_was_made_here_has_the_name_of_who_made_it(source, by, name):
    english, chinese = sidecar("Film.en.srt", "en"), sidecar("Film.zh.srt", "zh")
    made = {"source": source, "by": by, "path": chinese["path"], "error": None}
    file = video("Film.mkv", [english, chinese], chinese=made)
    # Whether Kodi has it yet or not.
    for listed in ([kodi(0, "eng", "(External)")], [kodi(0, "eng", "(External)"), kodi(1, "chi", "(External)")]):
        subtitles = offered(listed, file)
        assert shown(subtitles) == [(0, "eng", ""), (1, "chi", name)]
        assert subtitles[1].choice == {"kind": "sidecar", "label": "zh", "name": "Film.zh.srt"}
    # One that came with the film is what Kodi calls it.
    supplied = {"source": "supplied", "by": None, "path": None, "error": None}
    assert shown(offered(listed, file | {"chinese": supplied})) == [(0, "eng", ""), (1, "chi", "")]


def test_one_that_is_deleted_is_not_offered_though_kodi_lists_it():
    listed = [kodi(0, "eng", "(External)"), kodi(1, "eng", "(External)"), kodi(2, "ger", "")]
    english, other = sidecar("Film.en.srt", "en"), sidecar("Film.eng.srt", "eng")
    late = sidecar("2_Late.srt", "Late")
    gone = {english["path"]: 0, "/films/3_Never_loaded.srt": None}
    # The catalog may have it for a moment more.
    for files in ([english, other, sidecar("3_Never_loaded.srt", "Never_loaded"), late], [other, late]):
        subtitles = offered(listed, video("Film.mkv", files, [stream(4, "ger")]), gone)
        assert shown(subtitles) == [(1, "eng", ""), (2, "ger", ""), (3, "", "Late")]
        assert [entry.path for entry in subtitles] == [other["path"], None, late["path"]]
        assert subtitles[1].choice == {"kind": "stream", "index": 4, "language": "ger"}


def test_what_the_catalog_does_not_know_is_offered_and_not_kept():
    subtitles = offered([kodi(0, "eng", "(External)"), kodi(1, "", "")], None)
    assert shown(subtitles) == [(0, "eng", ""), (1, "", "")]
    assert [entry.choice for entry in subtitles] == [None, None]
    # An older probe did not say which stream it was.
    unnumbered = video("Film.mkv", streams=[{"codec": "subrip", "language": "eng", "title": None, "forced": False}])
    assert offered([kodi(0, "eng", "")], unnumbered)[0].choice is None


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ({"kind": "sidecar", "label": "en", "name": "Show.S01E01.en.srt"}, 0),
        # In another episode the label tells.
        ({"kind": "sidecar", "label": "zh", "name": "Show.S01E05.zh.srt"}, 1),
        ({"kind": "sidecar", "label": "fr", "name": "Show.S01E05.fr.srt"}, None),
        ({"kind": "stream", "index": 4, "language": "eng"}, 3),
        ({"kind": "stream", "index": 9, "language": "eng"}, 2),
        ({"kind": "stream", "index": 3, "language": "ger"}, None),
        ({"kind": "stream", "index": 4}, 3),
    ],
)
def test_a_choice_goes_over_to_another_file(choice, expected):
    listed = [kodi(0, "eng", "(External)"), kodi(1, "chi", "(External)"), kodi(2, "eng", ""), kodi(3, "eng", "SDH")]
    file = video(
        "Show.S01E01.mkv",
        [sidecar("Show.S01E01.en.srt", "en"), sidecar("Show.S01E01.zh.srt", "zh")],
        [stream(3, "eng"), stream(4, "eng", "SDH")],
    )
    found = counterpart(choice, offered(listed, file))
    assert (found and found.shown["index"]) == expected
