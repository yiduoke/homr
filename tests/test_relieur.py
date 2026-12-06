import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

from homr.relieur import get_children_of_type, process_concat


def _page(divisions: str, fifths: str, duration: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>{divisions}</divisions>
        <key><fifths>{fifths}</fifths></key>
        <time><beats>4</beats><beat-type>4</beat-type></time>
        <clef><sign>G</sign><line>2</line></clef>
      </attributes>
      <note><pitch><step>C</step><octave>4</octave></pitch>
        <duration>{duration}</duration><type>whole</type></note>
    </measure>
  </part>
</score-partwise>
"""


def _merge(pages: list[str]) -> list[ET.Element]:
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for i, page in enumerate(pages):
            path = os.path.join(tmp, f"page{i}.musicxml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(page)
            files.append(path)
        root, _, _ = process_concat(files)
    part = get_children_of_type(root, "part")[0]
    return get_children_of_type(part, "measure")


def _divisions(measure: ET.Element) -> str | None:
    for attrib in get_children_of_type(measure, "attributes"):
        for div in get_children_of_type(attrib, "divisions"):
            return div.text
    return None


def _fifths(measure: ET.Element) -> str | None:
    for attrib in get_children_of_type(measure, "attributes"):
        for key in get_children_of_type(attrib, "key"):
            return get_children_of_type(key, "fifths")[0].text
    return None


class TestRelieur(unittest.TestCase):

    def test_divisions_kept_when_they_change_back_to_the_first_pages_value(self) -> None:
        # Divisions 4, then 2, then 4 again: the third page's divisions must be kept,
        # otherwise its durations are read with the second page's divisions (doubled).
        measures = _merge([_page("4", "0", "16"), _page("2", "0", "8"), _page("4", "0", "16")])
        self.assertEqual([_divisions(m) for m in measures], ["4", "2", "4"])

    def test_divisions_removed_when_unchanged_from_previous_page(self) -> None:
        measures = _merge([_page("4", "0", "16"), _page("2", "0", "8"), _page("2", "0", "8")])
        self.assertEqual([_divisions(m) for m in measures], ["4", "2", None])

    def test_key_kept_when_it_changes_back(self) -> None:
        measures = _merge([_page("4", "0", "16"), _page("4", "-1", "16"), _page("4", "0", "16")])
        self.assertEqual([_fifths(m) for m in measures], ["0", "-1", "0"])


def _voice_page(bars: list[int], beats: str = "3", divisions: str = "2") -> str:
    """One page of single-staff parts named Voice (two hands homr did not join)."""
    duration = str(int(beats) * int(divisions))
    first = (
        f"<attributes><divisions>{divisions}</divisions><key><fifths>0</fifths></key>"
        f"<time><beats>{beats}</beats><beat-type>4</beat-type></time>"
        "<clef><sign>G</sign><line>2</line></clef></attributes>"
    )
    part_list = "".join(
        f'<score-part id="P{i + 1}"><part-name>Voice</part-name></score-part>'
        for i in range(len(bars))
    )
    parts = ""
    for i, count in enumerate(bars):
        body = "".join(
            f'<measure number="{n}">{first if n == 1 else ""}'
            "<note><pitch><step>C</step><octave>4</octave></pitch>"
            f"<duration>{duration}</duration></note></measure>"
            for n in range(1, count + 1)
        )
        parts += f'<part id="P{i + 1}">{body}</part>'
    return (
        '<?xml version="1.0" encoding="UTF-8"?><score-partwise version="4.0">'
        f"<part-list>{part_list}</part-list>{parts}</score-partwise>"
    )


def _join_parts(pages: list[str]) -> list[list[ET.Element]]:
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for i, page in enumerate(pages):
            path = os.path.join(tmp, f"page{i}.musicxml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(page)
            files.append(path)
        root, _, _ = process_concat(files)
    return [get_children_of_type(part, "measure") for part in get_children_of_type(root, "part")]


class TestPadSimultaneousParts(unittest.TestCase):

    def test_hand_that_lost_a_bar_is_padded_at_the_page_end(self) -> None:
        # Page 1: right hand 3 bars, the left hand lost one (2 bars). Page 2: 2 + 2.
        rh, lh = _join_parts([_voice_page([3, 2]), _voice_page([2, 2])])
        self.assertEqual(len(rh), 5)
        self.assertEqual(len(lh), 5)
        # Page 2 starts at bar 4 in both hands
        self.assertEqual(rh[3].get("number"), "4")
        self.assertEqual(lh[3].get("number"), "4")
        # The pad bar is the last bar of page 1: a whole-bar rest of the 3/4 meter
        pad = lh[2]
        rest = pad.find("note/rest")
        duration = pad.find("note/duration")
        assert rest is not None and duration is not None  # noqa: S101
        self.assertEqual(rest.get("measure"), "yes")
        self.assertEqual(duration.text, "6")  # 3 quarters, divisions 2
        self.assertIsNotNone(lh[3].find("note/pitch"))

    def test_later_page_is_padded_too(self) -> None:
        rh, lh = _join_parts([_voice_page([2, 2]), _voice_page([2, 4]), _voice_page([1, 1])])
        self.assertEqual((len(rh), len(lh)), (7, 7))
        self.assertEqual([m.get("number") for m in rh], [str(n) for n in range(1, 8)])
        self.assertIsNotNone(rh[4].find("note/rest"))
        self.assertIsNotNone(rh[5].find("note/rest"))

    def test_equal_pages_are_unchanged(self) -> None:
        rh, lh = _join_parts([_voice_page([2, 2]), _voice_page([3, 3])])
        self.assertEqual((len(rh), len(lh)), (5, 5))
        self.assertEqual(len([m for m in rh + lh if m.find("note/rest") is not None]), 0)
