# ruff: noqa: S101
"""The port of upstream's digit CNN: switch, adapter, and the meter carry on its readings."""

import copy
import os
import unittest
from fractions import Fraction
from unittest import mock

import numpy as np

from homr.model import Staff, StaffPoint
from homr.number_recognition import (
    Reading,
    adapt_time_signature,
    digit_cnn_enabled,
    numeric_time_signature,
    read_numbers,
)
from homr.transformer.bar_fill import page_meter, prints_other_meter
from homr.transformer.vocabulary import EncodedSymbol
from tests.test_number_recognition import _reader, _staff, _staff_image, _symbols


def _read(digits: Reading | None, text: str, x: float = 100.0) -> list[EncodedSymbol]:
    symbols = _symbols(text)
    for symbol in symbols:
        if symbol.rhythm.startswith("timeSignature"):
            symbol.coordinates = (x, 124.0)
    reader = _reader(digits) if digits is not None else None
    with mock.patch("homr.number_recognition._get_reader", return_value=reader):
        return read_numbers(_staff_image([959]), symbols, _staff([959]))


class SwitchTest(unittest.TestCase):
    def test_default_is_on(self) -> None:
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("HOMR_DIGIT_CNN", None)
            self.assertTrue(digit_cnn_enabled())

    def test_opt_out_with_zero(self) -> None:
        with mock.patch.dict(os.environ, {"HOMR_DIGIT_CNN": "0"}):
            self.assertFalse(digit_cnn_enabled())

    def test_switch(self) -> None:
        with mock.patch.dict(os.environ, {"HOMR_DIGIT_CNN": "1"}):
            self.assertTrue(digit_cnn_enabled())
        with mock.patch.dict(os.environ, {"HOMR_DIGIT_CNN": "0"}):
            self.assertFalse(digit_cnn_enabled())

    def test_staff_parsing_reads_nothing_when_off(self) -> None:
        from homr import staff_parsing  # noqa: PLC0415

        started = mock.Mock(image_staff=None)
        with (
            mock.patch.object(staff_parsing, "finish_parse_staff_tromr", return_value=[]),
            mock.patch.object(staff_parsing, "read_numbers") as read,
        ):
            started.debug.debug = False
            staff_parsing.finish_parse_staff_image(started)
        read.assert_not_called()


class DownloadTest(unittest.TestCase):
    def _downloaded(self) -> list[str]:
        from homr import main  # noqa: PLC0415

        urls: list[str] = []
        checked: dict[str, str | None] = {}

        def fake_verify(path: str, sha: str | None) -> None:
            checked[os.path.basename(path)] = sha

        with (
            mock.patch("os.path.exists", side_effect=lambda p: "numbers_v1.onnx" not in str(p)),
            mock.patch("os.makedirs"),
            mock.patch("os.remove"),
            mock.patch.object(
                main.download_utils, "download_file", side_effect=lambda u, d: urls.append(u)
            ),
            mock.patch.object(main.download_utils, "verify_sha256", side_effect=fake_verify),
            mock.patch.object(main.download_utils, "unzip_file"),
        ):
            main.download_weights(False, False, False)
        self.assertEqual(
            checked.get("numbers_v1.zip") is not None, any("numbers_v1" in u for u in urls)
        )
        return urls

    def test_init_downloads_and_verifies_the_number_model_by_default(self) -> None:
        from homr import main  # noqa: PLC0415

        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("HOMR_DIGIT_CNN", None)
            urls = self._downloaded()
        self.assertEqual(1, len([u for u in urls if u.endswith("/numbers_v1.zip")]))
        self.assertEqual(64, len(main.RELEASE_SHA256["numbers_v1.zip"]))

    def test_init_skips_the_number_model_when_opted_out(self) -> None:
        with mock.patch.dict(os.environ, {"HOMR_DIGIT_CNN": "0"}):
            urls = self._downloaded()
        self.assertEqual([], [u for u in urls if "numbers_v1" in u])


class AdapterTest(unittest.TestCase):
    def test_numeric_tokens(self) -> None:
        for token in ("timeSignature_4/4", "timeSignature_6/8", "timeSignature/4"):
            self.assertTrue(numeric_time_signature(token), token)
        for token in ("timeSignature_common", "timeSignature_cut", "note_4", "timeSignature_x"):
            self.assertFalse(numeric_time_signature(token), token)

    def test_mapping(self) -> None:
        confident = Reading(3, 4, None, 0.9, 0.0)
        self.assertEqual(adapt_time_signature("timeSignature_4/4", confident), "timeSignature_3/4")
        # Upstream's beat type only token becomes a complete one
        self.assertEqual(adapt_time_signature("timeSignature/4", confident), "timeSignature_3/4")
        # The reading wins over a transformer beat type that disagrees
        self.assertEqual(
            adapt_time_signature("timeSignature_6/8", Reading(2, 4, None, 0.9, 0.0)),
            "timeSignature_2/4",
        )
        # Same reading: unchanged
        self.assertEqual(adapt_time_signature("timeSignature_3/4", confident), "timeSignature_3/4")
        # Two digit numerator
        self.assertEqual(
            adapt_time_signature("timeSignature_6/8", Reading(12, 8, None, 0.9, 0.0)),
            "timeSignature_12/8",
        )

    def test_unused_readings(self) -> None:
        token = "timeSignature_4/4"
        for reading in (
            Reading(None, 4, None, 0.9, 0.0),  # no numerator
            Reading(3, None, None, 0.9, 0.0),  # no time signature class
            Reading(3, 1, None, 0.9, 0.0),  # beat type the CNN doesn't read
            Reading(3, 32, None, 0.9, 0.0),
            Reading(3, 4, None, 0.5, 0.0),  # below the probability
        ):
            self.assertIsNone(adapt_time_signature(token, reading), reading)

    def test_common_and_cut_are_kept(self) -> None:
        reading = Reading(3, 4, None, 0.99, 0.0)
        self.assertIsNone(adapt_time_signature("timeSignature_common", reading))
        self.assertIsNone(adapt_time_signature("timeSignature_cut", reading))
        result = _read(reading, "clef_G2 timeSignature_cut note_4 barline")
        self.assertEqual(result[1].rhythm, "timeSignature_cut")


class CnnPathTest(unittest.TestCase):
    TEXT = (
        "clef_G2 keySignature_0 timeSignature_4/4 note_4 note_4 chord note_8 barline "
        "note_4 rest_4 barline"
    )

    def test_only_the_time_signature_changes(self) -> None:
        before = _symbols(self.TEXT)
        after = _read(Reading(3, 4, None, 0.9, 0.0), self.TEXT)
        self.assertEqual(len(before), len(after))
        changed = [
            (b.rhythm, a.rhythm) for b, a in zip(before, after, strict=True) if b.rhythm != a.rhythm
        ]
        self.assertEqual(changed, [("timeSignature_4/4", "timeSignature_3/4")])
        for b, a in zip(before, after, strict=True):
            self.assertEqual(
                (b.pitch, b.lift, b.articulation, b.slur, b.position),
                (a.pitch, a.lift, a.articulation, a.slur, a.position),
            )

    def test_unreadable_changes_nothing(self) -> None:
        before = [s.rhythm for s in _symbols(self.TEXT)]
        after = [s.rhythm for s in _read(Reading(None, None, None, 0.1, 0.0), self.TEXT)]
        self.assertEqual(before, after)

    def test_multirest_count_changes_the_rest_only(self) -> None:
        symbols = _symbols("clef_G2 rest_2m barline note_4 note_4 barline")
        seven = _reader(Reading(None, None, 7, 0.9, 0.9))
        with mock.patch("homr.number_recognition._get_reader", return_value=seven):
            result = read_numbers(_staff_image([500, 959]), symbols, _staff([500, 959]))
        self.assertEqual([s.rhythm for s in result][:2], ["clef_G2", "rest_7m"])
        self.assertEqual(result[1].get_duration().fraction, 1)
        # rest_15m is a count of measures, not a tuplet of rest_10
        multirest = EncodedSymbol("rest_15m", position="upper")
        self.assertEqual(multirest.remove_tuplet().rhythm, "rest_15m")
        self.assertEqual(EncodedSymbol("rest_12").remove_tuplet().rhythm, "rest_8")


STAFF_TEXT = """
clef_G2 _ _ _ _ upper&clef_F4 _ _ _ _ lower
timeSignature_4/4 . . . . .
note_4 C5 _ _ _ upper&note_2. C3 _ _ _ lower
note_4 D5 _ _ _ upper
note_4 E5 _ _ _ upper
barline . . . . .
note_4 C5 _ _ _ upper&note_2. C3 _ _ _ lower
note_4 D5 _ _ _ upper
note_4 E5 _ _ _ upper
barline . . . . .
note_4 C5 _ _ _ upper&note_2. C3 _ _ _ lower
note_4 D5 _ _ _ upper
note_4 E5 _ _ _ upper
barline . . . . .
"""


class MeterCarryTest(unittest.TestCase):
    def _staff_after_cnn(self, reading: Reading | None) -> list[EncodedSymbol]:
        from training.transformer.training_vocabulary import read_token_lines  # noqa: PLC0415

        symbols = read_token_lines([x for x in STAFF_TEXT.strip().split("\n") if x.strip()])
        for symbol in symbols:
            if symbol.rhythm.startswith("timeSignature"):
                symbol.coordinates = (100.0, 124.0)
        if reading is None:
            return symbols
        with mock.patch("homr.number_recognition._get_reader", return_value=_reader(reading)):
            return read_numbers(_staff_image([959]), copy.copy(symbols), _staff([959]))

    def test_page_meter_is_the_digit_reading(self) -> None:
        model = self._staff_after_cnn(None)
        self.assertEqual(page_meter([model], None), Fraction(4, 4))
        cnn = self._staff_after_cnn(Reading(3, 4, None, 0.95, 0.0))
        self.assertEqual(page_meter([cnn], None), Fraction(3, 4))
        # the page now prints another meter than the carried 4/4 one: no re-rank under it
        self.assertTrue(prints_other_meter([cnn], Fraction(1)))
        self.assertFalse(prints_other_meter([model], Fraction(1)))

    def test_unread_digits_leave_the_model_meter(self) -> None:
        cnn = self._staff_after_cnn(Reading(None, None, None, 0.2, 0.0))
        self.assertEqual(page_meter([cnn], None), Fraction(1))


if __name__ == "__main__":
    np.seterr(all="ignore")
    unittest.main()


class RobustnessTest(unittest.TestCase):
    """The CNN path never drops a page (Lieder U v2: grandval-4 and reichardt-03 lost it)."""

    def _false_staff(self) -> tuple[np.ndarray, Staff]:
        """A false staff (spacing 40) whose lines 160..320 run out of the 256 pixel high image."""
        grid = [StaffPoint(x, [160.0 + 40.0 * i for i in range(5)], 0) for x in range(40, 961, 10)]
        return _staff_image([500, 959]), Staff(grid)

    def test_staff_lines_outside_of_the_image_are_not_used(self) -> None:
        from homr.number_recognition import staff_lines  # noqa: PLC0415

        image, staff = self._false_staff()
        self.assertIsNone(staff_lines(staff, image.shape[0]))

    def test_false_staff_keeps_the_symbols(self) -> None:
        image, staff = self._false_staff()
        symbols = _symbols("clef_G2 timeSignature_4/4 note_4 note_4 barline note_4")
        for symbol in symbols:
            symbol.coordinates = (100.0, 124.0)
        reader = _reader(Reading(3, 4, None, 0.9, 0.0))
        with mock.patch("homr.number_recognition._get_reader", return_value=reader):
            result = read_numbers(image, copy.copy(symbols), staff)
        self.assertEqual([s.rhythm for s in result], [s.rhythm for s in symbols])

    def test_any_exception_keeps_the_transformer_tokens(self) -> None:
        symbols = _symbols("clef_G2 timeSignature_4/4 note_4 note_4 barline rest_4 rest_4")
        for symbol in symbols:
            symbol.coordinates = (100.0, 124.0)
        before = [copy.copy(s) for s in symbols]
        reader = _reader(Reading(3, 4, None, 0.9, 0.0))
        # the time signature is replaced first, then the multirest part raises: all is undone
        with (
            mock.patch("homr.number_recognition._get_reader", return_value=reader),
            mock.patch("homr.number_recognition.measure_intervals", side_effect=IndexError("boom")),
        ):
            result = read_numbers(_staff_image([959]), symbols, _staff([959]))
        self.assertIs(result, symbols)
        self.assertEqual([s.__dict__ for s in result], [s.__dict__ for s in before])
        self.assertEqual(result[1].rhythm, "timeSignature_4/4")
