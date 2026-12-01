import os
import tempfile
import unittest
import unittest.mock
import xml.etree.ElementTree as ET
from fractions import Fraction

from homr.transformer.bar_fill import (
    Hypothesis,
    carried_meter,
    choose,
    closed_bars,
    current_carried_meter,
    last_printed_meter,
    meter_carry_enabled,
    misfit_bars,
    page_meter,
    prints_other_meter,
    rerank,
)
from training.transformer.training_vocabulary import read_token_lines


def _symbols(text: str) -> list:
    return read_token_lines([line for line in text.strip().split("\n") if line.strip()])


THREE_FOUR = """
clef_G2 _ _ _ _ upper&clef_F4 _ _ _ _ lower
timeSignature_3/4 . . . . .
note_4 C5 _ _ _ upper&note_2. C3 _ _ _ lower
note_4 D5 _ _ _ upper
note_4 E5 _ _ _ upper
barline . . . . .
note_12 C5 _ _ _ upper&rest_2. _ _ _ _ lower
note_12 D5 _ _ _ upper
note_12 E5 _ _ _ upper
note_2 F5 _ _ _ upper
barline . . . . .
note_4 G5 _ _ _ upper
"""


class BarFillTest(unittest.TestCase):
    def test_only_closed_bars_count_and_tuplets_fill(self) -> None:
        bars = closed_bars(_symbols(THREE_FOUR))
        self.assertEqual(len(bars), 2)
        self.assertEqual([b.length for b in bars], [Fraction(3, 4), Fraction(3, 4)])
        self.assertEqual(misfit_bars(_symbols(THREE_FOUR)), (0, 2))

    def test_a_wrong_duration_is_a_misfit_of_the_printed_meter(self) -> None:
        wrong = THREE_FOUR.replace("note_4 D5", "note_8 D5", 1)
        self.assertEqual(misfit_bars(_symbols(wrong)), (1, 2))

    def test_the_meter_from_earlier_staffs_counts_without_a_printed_one(self) -> None:
        text = THREE_FOUR.replace("timeSignature_3/4 . . . . .\n", "")
        self.assertEqual(misfit_bars(_symbols(text), Fraction(3, 4)), (0, 2))
        self.assertEqual(misfit_bars(_symbols(text), Fraction(1)), (2, 2))

    def test_a_staff_with_only_rests_is_a_bar_rest(self) -> None:
        text = THREE_FOUR.replace("rest_2. _ _ _ _ lower", "rest_1 _ _ _ _ lower")
        self.assertEqual(misfit_bars(_symbols(text)), (0, 2))

    def test_grace_notes_take_no_time(self) -> None:
        text = THREE_FOUR.replace(
            "note_4 E5 _ _ _ upper\n", "note_8G D5 _ _ _ upper\nnote_4 E5 _ _ _ upper\n", 1
        )
        self.assertEqual(misfit_bars(_symbols(text)), (0, 2))

    def test_last_printed_meter(self) -> None:
        self.assertEqual(last_printed_meter(_symbols(THREE_FOUR)), Fraction(3, 4))
        self.assertIsNone(last_printed_meter(_symbols("note_4 C5 _ _ _ upper")))

    def test_rerank_prefers_bar_fill_then_likelihood(self) -> None:
        good = _symbols(THREE_FOUR)
        bad = _symbols(THREE_FOUR.replace("note_4 D5", "note_8 D5", 1))
        chosen = rerank([Hypothesis(bad, -1.0), Hypothesis(good, -2.0)])
        self.assertIs(chosen.symbols, good)
        chosen = rerank([Hypothesis(good, -3.0), Hypothesis(list(good), -2.0)])
        self.assertEqual(chosen.log_prob, -2.0)

    def test_rerank_does_not_prefer_a_hypothesis_without_bar_lines(self) -> None:
        bad = _symbols(THREE_FOUR.replace("note_4 D5", "note_8 D5", 1))
        no_bars = [s for s in bad if s.rhythm != "barline"]
        chosen = rerank([Hypothesis(no_bars, -1.0), Hypothesis(bad, -2.0)])
        self.assertIs(chosen.symbols, bad)


class ChooseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.good = _symbols(THREE_FOUR)
        self.bad = _symbols(THREE_FOUR.replace("note_4 D5", "note_8 D5", 1))
        self.env = unittest.mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for key in ("HOMR_BEAM_RERANK", "HOMR_BEAM_MARGIN"):
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        self.env.stop()

    def test_anchored_takes_a_hypothesis_whose_bars_fill_better(self) -> None:
        greedy = Hypothesis(self.bad, -5.0)
        chosen = choose([Hypothesis(self.bad, -4.0), Hypothesis(self.good, -6.0)], None, greedy)
        self.assertIs(chosen.symbols, self.good)

    def test_anchored_keeps_greedy_when_the_bars_are_no_better(self) -> None:
        greedy = Hypothesis(self.good, -5.0)
        other = Hypothesis(list(self.good), -4.0)
        self.assertIs(choose([other, Hypothesis(self.good, -5.0)], None, greedy), greedy)

    def test_a_decisive_lead_of_the_model_replaces_greedy(self) -> None:
        greedy = Hypothesis(self.good, -50.0)
        top = Hypothesis(list(self.good), -30.0)
        self.assertIs(choose([top], None, greedy), top)
        os.environ["HOMR_BEAM_MARGIN"] = "none"
        self.assertIs(choose([top], None, greedy), greedy)

    def test_fill_and_most_likely_modes(self) -> None:
        greedy = Hypothesis(self.good, -5.0)
        hyps = [Hypothesis(self.bad, -1.0), Hypothesis(self.good, -2.0)]
        os.environ["HOMR_BEAM_RERANK"] = "fill"
        self.assertIs(choose(hyps, None, greedy), hyps[1])
        os.environ["HOMR_BEAM_RERANK"] = "0"
        self.assertIs(choose(hyps, None, greedy), hyps[0])


TWELVE_EIGHT_BARS = """
note_8 C5 _ _ _ upper
note_8 D5 _ _ _ upper
note_8 E5 _ _ _ upper
note_8 F5 _ _ _ upper
note_8 G5 _ _ _ upper
note_8 A5 _ _ _ upper
note_8 B5 _ _ _ upper
note_8 C6 _ _ _ upper
note_8 B5 _ _ _ upper
note_8 A5 _ _ _ upper
note_8 G5 _ _ _ upper
note_8 F5 _ _ _ upper
barline . . . . .
"""


def _twelve_eight(bars: int, printed: str = "") -> list:
    return _symbols(printed + TWELVE_EIGHT_BARS * bars)


class MeterCarryTest(unittest.TestCase):
    def test_a_meter_confirmed_by_the_bars_is_carried(self) -> None:
        staff = _twelve_eight(3, "timeSignature_12/8 . . . . .\n")
        self.assertEqual(page_meter([staff], None), Fraction(3, 2))

    def test_a_page_without_a_signature_continues_the_carried_meter(self) -> None:
        self.assertEqual(page_meter([_twelve_eight(3)], Fraction(3, 2)), Fraction(3, 2))

    def test_a_printed_signature_is_carried_without_bar_confirmation(self) -> None:
        # the bars do not follow the printed 3/4 (twelve-eight bars), the signature still stands
        staff = _twelve_eight(3, "timeSignature_3/4 . . . . .\n")
        self.assertEqual(page_meter([staff], None), Fraction(3, 4))
        # even when the page's bars are mostly misfits (Chopin Op. 10/10 page 1: 7 of 19 filled)
        staff = _symbols("timeSignature_12/8 . . . . .\n") + _twelve_eight(1)
        self.assertEqual(page_meter([staff], Fraction(3, 4)), Fraction(3, 2))

    def test_the_last_printed_signature_wins(self) -> None:
        first = _twelve_eight(3, "timeSignature_12/8 . . . . .\n")
        second = _twelve_eight(3, "timeSignature_3/4 . . . . .\n")
        self.assertEqual(page_meter([first, second], None), Fraction(3, 4))

    def test_a_meter_the_bars_do_not_follow_is_dropped(self) -> None:
        self.assertIsNone(page_meter([_twelve_eight(3)], Fraction(3, 4)))

    def test_one_filled_bar_is_not_a_confirmation_of_a_carried_meter(self) -> None:
        self.assertIsNone(page_meter([_twelve_eight(1)], Fraction(3, 2)))

    def test_a_staff_of_fewer_than_three_bars_is_not_reranked_by_the_carried_meter(self) -> None:
        triplets = _symbols(
            "\n".join(
                "note_12 C5 _ _ _ upper" if i < 12 else "barline . . . . ." for i in range(13)
            )
        )
        eights = _twelve_eight(1)
        hyps = [Hypothesis(triplets, -1.0), Hypothesis(eights, -2.0)]
        greedy = Hypothesis(triplets, -1.0)
        # one bar: the carried 12/8 is ignored, the greedy reading stands
        self.assertIs(choose(hyps, Fraction(3, 2), greedy).symbols, triplets)
        # three bars of each: the carried meter picks the reading that fills it
        three_triplets = triplets + triplets + triplets
        three_eights = _twelve_eight(3)
        hyps3 = [Hypothesis(three_triplets, -1.0), Hypothesis(three_eights, -2.0)]
        self.assertIs(
            choose(hyps3, Fraction(3, 2), Hypothesis(three_triplets, -1.0)).symbols, three_eights
        )

    def test_a_printed_change_replaces_the_carried_meter(self) -> None:
        staff = _twelve_eight(3, "timeSignature_12/8 . . . . .\n")
        self.assertTrue(prints_other_meter([staff], Fraction(3, 4)))
        self.assertFalse(prints_other_meter([staff], Fraction(3, 2)))
        self.assertFalse(prints_other_meter([_twelve_eight(2)], Fraction(3, 2)))

    def test_no_meter_without_a_signature_or_carry(self) -> None:
        self.assertIsNone(page_meter([_twelve_eight(3)], None))

    def test_the_carried_meter_decides_the_rerank_of_a_page_without_signature(self) -> None:
        # Eight triplet eighths per bar (4/4 in triplets) against twelve plain eighths
        triplets = _symbols(
            "\n".join(
                "note_12 C5 _ _ _ upper" if i < 12 else "barline . . . . ." for i in range(13)
            )
        )
        eights = _twelve_eight(1)
        hyps = [Hypothesis(triplets, -1.0), Hypothesis(eights, -2.0)]
        self.assertEqual(misfit_bars(eights, Fraction(3, 2)), (0, 1))
        self.assertIs(rerank(hyps, Fraction(3, 2)).symbols, eights)

    def test_the_context_sets_and_restores_the_carried_meter(self) -> None:
        self.assertIsNone(current_carried_meter())
        with carried_meter(Fraction(3, 2)):
            self.assertEqual(current_carried_meter(), Fraction(3, 2))
        self.assertIsNone(current_carried_meter())


class MeterCarryRunTest(unittest.TestCase):
    def test_pages_are_read_again_under_the_carried_meter_unless_they_print_another(self) -> None:
        from homr import main  # noqa: PLC0415

        printed = _twelve_eight(3, "timeSignature_12/8 . . . . .\n")
        plain = _twelve_eight(3)
        other = _twelve_eight(3, "timeSignature_3/4 . . . . .\n")
        calls: list[Fraction | None] = []

        def again(image: str, config: object, carried_meter: Fraction | None = None) -> object:
            calls.append(carried_meter)
            return main.RecognizedPage(image, [plain], "")

        carry = main._MeterCarry(None)  # type: ignore[arg-type]
        with unittest.mock.patch.object(main, "recognize_page", again):
            carry.page("p1", main.RecognizedPage("p1", [printed], ""))
            self.assertEqual(calls, [])
            self.assertEqual(carry.meter, Fraction(3, 2))
            carry.page("p2", main.RecognizedPage("p2", [plain], ""))
            self.assertEqual(calls, [Fraction(3, 2)])
            self.assertEqual(carry.meter, Fraction(3, 2))
            carry.page("p3", main.RecognizedPage("p3", [other], ""))
            self.assertEqual(calls, [Fraction(3, 2)])  # printed change: not read again
            self.assertEqual(carry.meter, Fraction(3, 4))  # printed: carried without confirmation


class MeterCarryDefaultTest(unittest.TestCase):
    """The carry is on unless HOMR_METER_CARRY=0, and then run_homr behaves as without it."""

    def setUp(self) -> None:
        self.env = unittest.mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("HOMR_METER_CARRY", None)
        os.environ.pop("HOMR_BEAM_DUMP", None)

    def tearDown(self) -> None:
        self.env.stop()

    def test_on_by_default_and_off_with_zero(self) -> None:
        self.assertTrue(meter_carry_enabled())
        os.environ["HOMR_METER_CARRY"] = "1"
        self.assertTrue(meter_carry_enabled())
        os.environ["HOMR_METER_CARRY"] = "0"
        self.assertFalse(meter_carry_enabled())

    def _run(self) -> tuple[list[str], bool]:
        from homr import main  # noqa: PLC0415

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        images = [os.path.join(tmp.name, f"p{i}.png") for i in (1, 2)]
        pages = [main.RecognizedPage(image, [_twelve_eight(3)], "") for image in images]
        order: list[str] = []

        def recognized(images: list, config: object, workers: object = None) -> list:
            return [(page.xml_file, page, None) for page in pages]

        class Spy(main._MeterCarry):
            def page(self, image_file: str, page: main.RecognizedPage) -> main.RecognizedPage:
                order.append(image_file)
                return page

        with (
            unittest.mock.patch.object(main, "recognize_pages", recognized),
            unittest.mock.patch.object(main, "_MeterCarry", Spy),
            unittest.mock.patch.object(main, "write_page", lambda *args: "/nonexistent.xml"),
            unittest.mock.patch.object(main, "continue_tuplets"),
            unittest.mock.patch.object(
                main, "process_concat", lambda paths: (ET.Element("x"), 0, 0)
            ),
        ):
            main.run_homr(images, None, None)  # type: ignore[arg-type]
        return order, "HOMR_BEAM_DUMP" in os.environ

    def test_run_homr_carries_by_default(self) -> None:
        order, dump = self._run()
        self.assertEqual([os.path.basename(p) for p in order], ["p1.png", "p2.png"])
        self.assertTrue(dump)  # the beam hypotheses are stored for the second reading

    def test_run_homr_without_carry_when_opted_out(self) -> None:
        os.environ["HOMR_METER_CARRY"] = "0"
        order, dump = self._run()
        self.assertEqual(order, [])
        self.assertFalse(dump)


if __name__ == "__main__":
    unittest.main()
