"""Subtitle files as cues: what is read out of them, what is said in them, and Chinese put together with a film's words."""

import pytest

from cues import (
    Cue,
    decode,
    in_turn,
    is_bilingual,
    is_chinese,
    is_english,
    merged,
    read,
    spoken,
    srt,
    together,
    translated,
)


def says(*texts: str) -> list[Cue]:
    """One cue a text, two seconds each and a second apart."""
    return [Cue(3.0 * number, 3.0 * number + 2, text) for number, text in enumerate(texts)]


def texts(cues: list[Cue]) -> list[str]:
    return [cue.text for cue in cues]


# ---------- reading ----------
def test_an_srt_is_read_whatever_stands_between_its_cues():
    raw = (
        b"1\r\n00:00:01,000 --> 00:00:02,500\r\n<i>The door</i>\r\nis {\\an8}open.\r\n\r\n"
        b"2\r\n0:00:03.000 --> 0:00:04.000 X1:10\r\n\r\nTwo  &amp;\r\n\r\nthree.\r\n"
        # Neither an empty line nor a number before the next.
        b"3\r\n00:00:05,000 --> 00:00:06,000\r\n1984\r\n00:01:07,000 --> 01:00:08,000\r\nLast.\r\n"
    )
    assert read(raw) == [
        Cue(1, 2.5, "The door\nis open."),
        Cue(3, 4, "Two &\nthree."),
        Cue(67, 3608, "Last."),
    ]


def test_a_vtt_is_read_without_its_notes():
    raw = (
        b"WEBVTT\n\nSTYLE\n::cue { color: red }\n\nfirst\n01:01.500 --> 01:02.000 line:80%\n<v Anna>Come in.\n\n"
        b"NOTE nobody hears this\n\n01:00:00.000 --> 01:00:01.000\nSit down.\n"
    )
    assert read(raw) == [Cue(61.5, 62, "Come in."), Cue(3600, 3601, "Sit down.")]


def test_an_ass_is_read_by_its_own_order_and_without_drawings():
    raw = (
        "[Script Info]\nTitle: x\n[V4+ Styles]\nFormat: Name\nStyle: Default\n[Events]\n"
        "Format: Layer, Start, End, Style, Text\n"
        "Comment: 0,0:00:00.00,0:00:09.00,Default,not shown\n"
        "Dialogue: 0,0:00:05.00,0:00:06.00,Default,{\\fad(200,200)}门开了, 对吧\\N{\\fs14}The door\\his open, right?\n"
        "Dialogue: 0,0:00:01.10,0:00:02.00,Default,早\n"
        "Dialogue: 0,0:00:03.00,0:00:04.00,Default,{\\p1}m 0 0 l 100 0 100 100{\\p0}\n"
        "Dialogue: 0,0:00:03.00,0:00:04.00,Default,m 0 0 l 100 0 b 1 2 3 4 5 6\n"
        "Dialogue: 0,0:00:07.00,0:00:08.00,Default,■\n"
    ).encode("utf-16")
    assert read(raw) == [Cue(1.1, 2, "早"), Cue(5, 6, "门开了, 对吧\nThe door is open, right?")]


def test_two_languages_at_the_same_time_are_one_cue():
    raw = srt(
        [Cue(1, 2, "门开了"), Cue(1.02, 2, "The door is open."), Cue(1.02, 2, "门开了"), Cue(3, 4, "进来")]
    ).encode()
    assert read(raw) == [Cue(1, 2, "门开了\nThe door is open."), Cue(3, 4, "进来")]


def test_what_is_written_anew_for_every_picture_is_one_cue():
    pictures = [(1 + step / 25, 1 + (step + 1) / 25) for step in range(25)]
    moving = [Cue(*times, sign) for times in pictures for sign in ("车站", "旅馆")]
    assert read(srt([*moving, Cue(1.5, 3, "他来了")]).encode()) == [Cue(1, 2, "车站\n旅馆"), Cue(1.5, 3, "他来了")]
    # Said twice it is two.
    assert len(read(srt([Cue(1, 2, "不"), Cue(2.1, 3, "不")]).encode())) == 2


def test_the_moment_when_two_overlap_is_no_cue_of_its_own():
    overlapping = [
        Cue(1, 3, "谁啊"),
        Cue(3, 3.1, "是我\n谁啊"),
        Cue(3.1, 5, "是我"),
        Cue(5, 5.4, "进来"),
        Cue(5.4, 7, "坐"),
    ]
    assert texts(read(srt(overlapping).encode())) == ["谁啊", "是我", "进来", "坐"]
    # A sign that stays while somebody speaks.
    beside = [Cue(1, 3, "车站"), Cue(3, 5, "车站\n谁啊"), Cue(5, 7, "车站")]
    assert read(srt(beside).encode()) == beside


def test_the_cues_are_in_order_and_last_a_while():
    raw = srt([Cue(5, 6, "later"), Cue(1, 1, "never"), Cue(4, 3, "backwards"), Cue(1, 2, "sooner")]).encode()
    assert texts(read(raw)) == ["sooner", "later"]


@pytest.mark.parametrize("raw", [b"", b"Just a letter.\n", b"\0\1\2\3" * 40, bytes(range(256)) * 4])
def test_what_holds_no_cues_gives_none(raw):
    assert read(raw) == []


def test_what_is_written_has_two_sizes_and_is_read_again():
    cues = [
        Cue(0, 1.25, "- 门开了\n- 是吗？", "- The door is open. - Is it?"),
        # Neither an empty line nor a brace is what it would be in the file.
        Cue(2, 3, "进来\n\n坐"),
        Cue(3599.999, 3661.5, "Wh{o is it?"),
        # One that nobody has translated can also come like this.
        Cue(3662, 3663, "", "It's me."),
    ]
    assert srt(cues) == (
        "1\n00:00:00,000 --> 00:00:01,250\n{\\fscx130\\fscy130}- 门开了\n- 是吗？\n"
        "{\\fscx66\\fscy66\\1c&HD1D1D1&}- The door is open. - Is it?\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\n{\\fscx130\\fscy130}进来\n坐\n\n"
        "3\n00:59:59,999 --> 01:01:01,500\n{\\fscx66\\fscy66\\1c&HD1D1D1&}Who is it?\n\n"
        "4\n01:01:02,000 --> 01:01:03,000\n{\\fscx66\\fscy66\\1c&HD1D1D1&}It's me.\n"
    )
    assert read(srt(cues).encode()) == [
        Cue(0, 1.25, "- 门开了\n- 是吗？\n- The door is open. - Is it?"),
        Cue(2, 3, "进来\n坐"),
        Cue(3599.999, 3661.5, "Who is it?"),
        Cue(3662, 3663, "It's me."),
    ]


# ---------- encodings ----------
def test_half_a_character_at_the_end_does_not_matter():
    text = "1\n00:00:01,000 --> 00:00:02,000\n他们在车站等我们\n"
    assert decode(text.encode("utf-16") + b"\n") == text
    assert decode(text.encode("utf-16-le") + b"\n") == text


def test_a_few_broken_characters_do_not_make_it_another_encoding():
    lines = "\n".join(["他们说会在车站等我们，一直等到天亮。"] * 20)
    raw = lines.encode()
    broken = raw[:30] + b"\xff" + raw[31:]
    assert decode(broken).count("他们说会在车站等我们，一直等到天亮。") == 19
    assert decode(lines.encode("gb18030")) == lines


# ---------- languages ----------
def test_chinese_is_told_from_the_others():
    assert is_chinese(says("门开了", "The door is open.\n门开了", "进来"))
    assert not is_chinese(says("The door is open.", "Come in.", "他"))
    # Japanese has the characters too.
    assert not is_chinese(says("扉が開いた", "中に入って", "電車を待つ"))
    assert not is_chinese([])


def test_english_is_told_from_the_others():
    assert is_english(says("You know what they said about the door?", "It's open, and I don't care."))
    assert not is_english(says("Vet du hva de sa om døren?", "Den er åpen, og det er det samme for meg."))
    assert not is_english(says("Weißt du, was sie über die Tür gesagt haben?", "Sie ist offen."))
    assert not is_english([])


# ---------- what is said ----------
def test_only_what_is_said_stays():
    heard = spoken(
        says(
            "(DOOR OPENS)",
            "MAN 2: Who's there? [knocking]",
            "- (SIGHS)\n- ANNA: It's me.",
            "- Come in.\n- Thanks.",
            "♪ Row, row your boat ♪",
            "♪♪",
            "It is a\n(whispers) secret（笑）",
            "(stammering): Is it?",
            '("The Song (Live)" playing)',
            "Subtitles by somebody\nwww.example.org",
        )
    )
    assert texts(heard) == [
        "Who's there?",
        "It's me.",
        "- Come in.\n- Thanks.",
        "Row, row your boat",
        "It is a\nsecret",
        "Is it?",
    ]
    assert [cue.start for cue in heard] == [3, 6, 9, 12, 18, 21]


def test_a_name_in_small_letters_goes_only_where_names_stand_all_the_time():
    few = says("Listen: it's raining.", "The thing is: I left.")
    assert spoken(few) == few
    many = says(*["Anna: It's raining.", "- Old man: Still?\n- Anna: Still."] * 5)
    assert texts(spoken(many))[:2] == ["It's raining.", "- Still?\n- Still."]
    # What a clock says is no name.
    assert texts(spoken(says("ANNA: At 10:30."))) == ["At 10:30."]


def test_one_in_two_languages_is_told_from_one_in_chinese_only():
    assert is_bilingual(says("门开了\nThe door is open.", "进来\nCome in.", "一月"))
    assert is_bilingual([Cue(1, 2, "门开了", "The door is open.")])
    assert not is_bilingual(says("门开了", "- Alan\n- 进来", "Alan!", "一月"))
    assert not is_bilingual([])


# ---------- together ----------
def test_the_films_words_stand_under_the_chinese_line_of_their_time():
    chinese = [
        Cue(1, 3, "门开了\nThe door's opened."),
        Cue(3.1, 6, "进来吧\n外面冷\nCome."),
        Cue(8, 9, "一月\nJanuary"),
    ]
    words = [
        Cue(1.2, 3.2, "The door\nis open."),
        Cue(3.3, 4.4, "Come in."),
        Cue(4.5, 6, "It's cold."),
        Cue(6.5, 7.5, "Thanks."),
    ]
    lines, given = together(chinese, words)
    assert lines == [
        Cue(1, 3, "门开了", "The door is open."),
        Cue(3.1, 6, "进来吧\n外面冷", "Come in. It's cold."),
        # Nobody says this one.
        Cue(8, 9, "一月", "January"),
    ]
    # Nobody has translated the thanks yet.
    assert given == {0: "门开了", 1: "进来吧\n外面冷", 2: "进来吧\n外面冷"}
    assert together(lines, words) == (lines, given)


def test_a_line_that_only_touches_the_words_is_not_theirs():
    lines, given = together([Cue(1, 3, "门开了\nThe door.")], [Cue(2.8, 5, "Who is it?")])
    assert (lines, given) == ([Cue(1, 3, "门开了", "The door.")], {})


def test_a_sentence_over_several_lines_stays_parted_as_it_is():
    chinese = [Cue(1, 3, "如果门开了\nIf the door's open,"), Cue(3, 5, "就进来\ncome in!"), Cue(5, 6, "坐\nSit!")]
    words = [Cue(1, 4.8, "If the door is open, come in."), Cue(5, 6, "Sit.")]
    lines, given = together(chinese, words)
    assert [cue.under for cue in lines] == ["If the door's open,", "come in!", "Sit."]
    assert given == {0: "如果门开了", 1: "坐"}
    # One that is in Chinese only has nothing of its own to part it.
    alone = [Cue(1, 3, "如果门开了"), Cue(3, 5, "就进来"), Cue(5, 6, "坐")]
    assert [cue.under for cue in together(alone, words)[0]] == ["If the door is open, come in.", "", "Sit."]


def test_what_a_subtitle_in_two_languages_leaves_in_the_other_is_for_the_translator():
    chinese = [Cue(1, 3, "Hello?"), Cue(4, 5, "进来\nCome in."), Cue(6, 7, "坐\nSit.")]
    lines, given = together(chinese, [Cue(1, 3, "Hello?"), Cue(4, 5, "Do come in.")])
    assert lines == [Cue(4, 5, "进来", "Do come in."), Cue(6, 7, "坐", "Sit.")]
    assert given == {1: "进来"}
    # Without the film's words it is all there is.
    alone = [Cue(1, 3, "Hello?"), Cue(4, 5, "进来", "Come in."), Cue(6, 7, "坐", "Sit.")]
    assert together(chinese, []) == (alone, {}) and together(alone, []) == (alone, {})


def test_a_name_in_a_chinese_subtitle_stays_where_it_is():
    chinese = [Cue(1, 3, "- Alan\n- 工作怎么样？"), Cue(4, 5, "Jim"), Cue(6, 7, "进来"), Cue(8, 9, "坐")]
    assert together(chinese, []) == (chinese, {})
    lines, given = together(chinese, [Cue(1, 3, "- Alan? - How's work?"), Cue(4, 5, "Jim!")])
    # There is no use in the same name twice.
    assert lines == [Cue(1, 3, "- Alan\n- 工作怎么样？", "- Alan? - How's work?"), *chinese[1:]]
    assert given == {0: "- Alan\n- 工作怎么样？", 1: "Jim"}


def test_no_line_stands_over_the_next():
    # The first is read before the second comes; the note comes with the line it is about.
    cues = [Cue(0, 5, "一月", "January"), Cue(3, 6, "门开了"), Cue(6, 9, "进来", "Come in."), Cue(6.2, 8, "一个玩笑")]
    assert in_turn(cues) == [Cue(0, 3, "一月", "January"), Cue(3, 6, "门开了"), Cue(6, 9, "进来\n一个玩笑", "Come in.")]
    # The two languages can have their own times.
    apart = [Cue(1, 3, "进来"), Cue(1.4, 3.5, "Come in."), Cue(4, 5, "坐\nSit."), Cue(6, 7, "谢谢\nThanks.")]
    assert together(apart, [])[0][0] == Cue(1, 3.5, "进来", "Come in.")


def test_a_translation_stands_over_the_words():
    words = says("The door\nis open.", "Come in.", "Thanks.", "Jim.", "OK, Jim.")
    assert translated(words, {0: "门开了", 2: "谢谢", 3: "Jim", 4: "好 Jim"}) == [
        Cue(0, 2, "门开了", "The door is open."),
        Cue(6, 8, "谢谢", "Thanks."),
        Cue(9, 11, "Jim"),
        Cue(12, 14, "好 Jim", "OK, Jim."),
    ]


def test_what_is_added_fills_only_the_gaps():
    first = [Cue(10, 12, "一", "one"), Cue(14, 16, "二")]
    second = [Cue(1, 2, "a"), Cue(9, 11, "三", "b"), Cue(10.5, 11.5, "c"), Cue(11, 15, "d"), Cue(15, 20, "e")]
    assert merged(first, second) == [
        Cue(1, 2, "a"),
        Cue(9, 10, "三", "b"),
        Cue(10, 12, "一", "one"),
        Cue(12, 14, "d"),
        Cue(14, 16, "二"),
        Cue(16, 20, "e"),
    ]
    assert merged([], second[:1]) == second[:1]
