import copy
import itertools
import math
import os
from concurrent.futures import Future
from dataclasses import dataclass

import cv2
import numpy as np

from homr import constants
from homr.combined_switches import strict_cut_level
from homr.debug import Debug
from homr.hires_page import HiresPage
from homr.image_utils import crop_image_and_return_new_top
from homr.model import MultiStaff, Staff
from homr.number_recognition import digit_cnn_enabled, read_numbers
from homr.octave_bracket_rows import find_dashed_line_rows, find_top_of_content
from homr.octave_bracket_strict import strict_region_y
from homr.piano_staffs import STAFFS_PER_SYSTEM as STAFFS_PER_PIANO_SYSTEM
from homr.piano_staffs import is_piano_system, merge_piano_system
from homr.point_mapping import PointMapping, chain, identity, undo_crop, undo_resize
from homr.simple_logging import eprint
from homr.staff_dewarping import StaffDewarping, dewarp_staff_image
from homr.staff_parsing_tromr import finish_parse_staff_tromr, start_parse_staff_tromr
from homr.staff_regions import StaffRegions
from homr.system_repair import _layout
from homr.transformer.configs import BASE_HEIGHT, BASE_WIDTH, Config, default_config
from homr.transformer.vocabulary import EncodedSymbol, remove_duplicated_symbols
from homr.triplet_restoration import restore_unmarked_triplets
from homr.type_definitions import NDArray

tr_omr_max_height = default_config.max_height
tr_omr_max_width = default_config.max_width


def enlarge_base_crop() -> bool:
    """
    HOMR_ENLARGE_BASE_CROP=1 (only with HOMR_INPUT_SCALE other than 1): the staff is cut and
    laid out for the canvas of the released resolution and the finished canvas is then enlarged
    to the one of the model, so a model with a finer grid sees exactly the pixels of the
    released model, only interpolated, like the training images which are enlarged on the fly.
    """
    return os.environ.get("HOMR_ENLARGE_BASE_CROP") == "1" and default_config.input_scale != 1


def _crop_canvas() -> tuple[int, int]:
    """Height and width of the canvas which the staff crop is laid out on."""
    if enlarge_base_crop():
        return BASE_HEIGHT, BASE_WIDTH
    return tr_omr_max_height, tr_omr_max_width


def get_tr_omr_canvas_size(
    image_shape: tuple[int, ...],
    margin_top: int = 0,
    margin_bottom: int = 0,
    canvas: tuple[int, int] | None = None,
) -> NDArray:
    canvas_height, canvas_width = canvas or (tr_omr_max_height, tr_omr_max_width)
    tr_omr_max_height_with_margin = canvas_height - margin_top - margin_bottom
    tr_omr_ratio = float(tr_omr_max_height_with_margin) / canvas_width
    height, width = image_shape[:2]

    # Calculate the new size such that it fits exactly into the
    # tr_omr_max_height and tr_omr_max_width
    # while maintaining the aspect ratio of height and width.

    if height / width > tr_omr_ratio:
        # The height is the limiting factor.
        new_shape = [
            int(width / height * tr_omr_max_height_with_margin),
            tr_omr_max_height_with_margin,
        ]
    else:
        # The width is the limiting factor.
        new_shape = [canvas_width, int(height / width * canvas_width)]
    return np.array(new_shape)


def _canvas_y_offset(
    resized_height: int,
    margin_top: int = 0,
    margin_bottom: int = 0,
    canvas: tuple[int, int] | None = None,
) -> int:
    canvas_height = (canvas or (tr_omr_max_height, tr_omr_max_width))[0]
    tr_omr_max_height_with_margin = canvas_height - margin_top - margin_bottom
    return (tr_omr_max_height_with_margin - resized_height) // 2 + margin_top


def center_image_on_canvas(
    image: NDArray,
    canvas_size: NDArray,
    margin_top: int = 0,
    margin_bottom: int = 0,
    canvas: tuple[int, int] | None = None,
) -> NDArray:
    canvas_height, canvas_width = canvas or (tr_omr_max_height, tr_omr_max_width)
    is_grayscale = image.ndim == 2 or (image.ndim == 3 and image.shape[2] == 1)

    resized = cv2.resize(image, canvas_size)  # type: ignore

    if is_grayscale:
        new_image = np.full(
            (canvas_height, canvas_width),
            255,
            dtype=np.uint8,
        )
    else:
        new_image = np.full(
            (canvas_height, canvas_width, 3),
            255,
            dtype=np.uint8,
        )

    x_offset = 0
    y_offset = _canvas_y_offset(resized.shape[0], margin_top, margin_bottom, canvas)

    new_image[
        y_offset : y_offset + resized.shape[0],
        x_offset : x_offset + resized.shape[1],
    ] = resized

    return new_image


def add_image_into_tr_omr_canvas(image: NDArray) -> NDArray:
    new_shape = get_tr_omr_canvas_size(image.shape)
    new_image = center_image_on_canvas(image, new_shape)
    return new_image


def remove_black_contours_at_edges_of_image(gray: NDArray, unit_size: float) -> NDArray:
    _, thresh = cv2.threshold(gray, 97, 255, cv2.THRESH_BINARY)
    thresh = 255 - thresh
    contours, _hierarchy = cv2.findContours(thresh, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    threshold = constants.black_spot_removal_threshold(unit_size)
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < threshold or h < threshold:
            continue
        is_at_edge_of_image = x == 0 or y == 0 or x + w == gray.shape[1] or y + h == gray.shape[0]
        if not is_at_edge_of_image:
            continue
        average_gray_intensity = 127
        is_mostly_dark = np.mean(thresh[y : y + h, x : x + w]) < average_gray_intensity
        if is_mostly_dark:
            continue
        gray[y : y + h, x : x + w] = 255
    return gray


# How far above or below the staff lines an octave bracket is looked for
_MAX_BRACKET_DISTANCE_IN_UNITS = 12
# Room kept around the line of a bracket for its "8" label and its hook
_BRACKET_PADDING_IN_UNITS = 2.0


def _calculate_region(staff: Staff, regions: StaffRegions, image: NDArray | None = None) -> NDArray:
    unit = staff.average_unit_size
    x_min = staff.min_x - 2 * unit
    x_max = staff.max_x + 2 * unit
    staff_above = regions.get_start_of_closest_staff_above(staff.min_y)
    staff_below = regions.get_start_of_closest_staff_below(staff.max_y)
    y_min = max(staff.min_y - 4 * unit, staff_above)
    y_max = min(staff.max_y + 4 * unit, staff_below)
    if image is not None and strict_cut_level():
        # opt-in: the fixed region, widened only for a verified printed octave bracket
        y_min, y_max = strict_region_y(
            staff.min_y,
            staff.max_y,
            unit,
            image,
            (x_min, x_max),
            (y_min, y_max),
            (staff_above, staff_below),
        )
    elif image is not None and not os.environ.get("HOMR_FIXED_MARGIN"):
        y_min, y_max = _include_octave_brackets(
            staff, image, (x_min, x_max), (y_min, y_max), (staff_above, staff_below)
        )
    return np.array([int(x_min), int(y_min), int(x_max), int(y_max)])


def _owner_is_below(line_y: float, bottom_of_upper: float, top_of_lower: float) -> bool:
    """
    A dashed line between two staffs is the octave bracket of the lower one, unless it is
    clearly closer to the upper one. Octave-higher brackets are far more common than
    octave-lower ones and float high above their staff over ledger lines.
    """
    return (top_of_lower - line_y) <= 2 * (line_y - bottom_of_upper)


def _include_octave_brackets(
    staff: Staff,
    image: NDArray,
    x_range: tuple[float, float],
    y_range: tuple[float, float],
    neighbors: tuple[float, float],
) -> tuple[float, float]:
    unit = staff.average_unit_size
    y_min, y_max = y_range
    staff_above, staff_below = neighbors
    reach = _MAX_BRACKET_DISTANCE_IN_UNITS * unit
    padding = _BRACKET_PADDING_IN_UNITS * unit

    # Above the staff: brackets which belong to it must be inside the region
    top = max(staff_above + 0.5 * unit, staff.min_y - reach, 0)
    for line_y in find_dashed_line_rows(image, *x_range, top, staff.min_y - 0.5 * unit, unit):
        if _owner_is_below(line_y, staff_above, staff.min_y):
            y_min = min(y_min, line_y - padding)
    # High notes take what is attached to them (beams, short brackets) above the fixed
    # margin. The training crops always hold the whole content plus a margin.
    if staff_above > 0:
        content_top = find_top_of_content(
            image, *x_range, y_min, max(staff_above + unit, staff.min_y - reach), unit
        )
        if content_top < y_min:
            y_min = content_top - 1.5 * unit
    y_min = max(y_min, staff_above, 0)

    # Below the staff: brackets of the next staff must stay outside the region
    bottom = min(staff_below - 0.5 * unit, staff.max_y + reach, image.shape[0])
    for line_y in find_dashed_line_rows(image, *x_range, staff.max_y + 0.5 * unit, bottom, unit):
        if staff_below < image.shape[0] and _owner_is_below(line_y, staff.max_y, staff_below):
            y_max = min(y_max, line_y - 0.5 * unit)
        else:
            y_max = max(y_max, line_y + padding)
    y_max = min(max(y_max, staff.max_y + unit), staff_below)
    return y_min, y_max


def prepare_staff_image(
    debug: Debug,
    index: int,
    staff: Staff,
    staff_image: NDArray,
    regions: StaffRegions,
    hires: HiresPage | None = None,
) -> tuple[NDArray, Staff, PointMapping]:
    prepared = prepare_staff_image_with_image_staff(
        debug, index, staff, staff_image, regions, hires
    )
    return prepared[0], prepared[1], prepared[2]


def prepare_staff_image_with_image_staff(
    debug: Debug,
    index: int,
    staff: Staff,
    staff_image: NDArray,
    regions: StaffRegions,
    hires: HiresPage | None = None,
) -> tuple[NDArray, Staff, PointMapping, Staff | None]:
    """
    Returns the staff image for the transformer, the staff (before the dewarping, as the
    transformer's decoding uses it), a mapping from the coordinates of that image back to the
    coordinates of the page, and, with the digit CNN on (default), the staff in the coordinates
    of the staff image (for the digit CNN, which crops the image around the staff lines and bar
    lines).

    The crop rectangle and the layout on the canvas are always derived from the page image
    and its staff coordinates. With hires (HOMR_HIRES_DIR) the pixels are cut from a render
    of the same page at a higher resolution, the rectangle scaled to it. With
    HOMR_ENLARGE_BASE_CROP the crop is laid out on the canvas of the released resolution and
    enlarged to the one of the model at the end.
    """
    canvas = _crop_canvas()
    region = _calculate_region(staff, regions, staff_image)
    image_dimensions = get_tr_omr_canvas_size(
        (int(region[3] - region[1]), int(region[2] - region[0])), canvas=canvas
    )
    page_shape = staff_image.shape
    if hires is not None:
        scale_x, scale_y = hires.scale_x, hires.scale_y
        region = region * np.array([scale_x, scale_y, scale_x, scale_y])
        staff = staff.transform_coordinates(lambda point: (point[0] * scale_x, point[1] * scale_y))
        staff_image = hires.image
    scaling_factor = image_dimensions[1] / (region[3] - region[1])
    source_shape = staff_image.shape
    staff_image = cv2.resize(
        staff_image,
        (int(staff_image.shape[1] * scaling_factor), int(staff_image.shape[0] * scaling_factor)),
    )
    undo_scaling = chain(
        undo_resize(source_shape, staff_image.shape), undo_resize(page_shape, source_shape)
    )
    region = np.round(region * scaling_factor)
    eprint("Dewarping staff", index)
    region_step1 = np.array(region) + np.array([-10, -50, 10, 50])
    staff_image, top_left = crop_image_and_return_new_top(staff_image, *region_step1)
    undo_crop1 = undo_crop(*top_left)
    region_step2 = np.array(region) - np.array([*top_left, *top_left])
    top_left = top_left / scaling_factor
    staff = _dewarp_staff(staff, None, top_left, scaling_factor)
    dewarp = dewarp_staff_image(staff_image, staff, index, debug)
    staff_image = dewarp.dewarp(staff_image)
    staff_image, top_left = crop_image_and_return_new_top(staff_image, *region_step2)
    undo_crop2 = undo_crop(*top_left)
    scaling_factor = 1

    eprint("Dewarping staff", index, "done")

    staff_image = remove_black_contours_at_edges_of_image(staff_image, staff.average_unit_size)
    before_canvas_shape = staff_image.shape
    staff_image = center_image_on_canvas(staff_image, image_dimensions, canvas=canvas)
    canvas_content_shape = (int(image_dimensions[1]), int(image_dimensions[0]))
    canvas_y_offset = _canvas_y_offset(canvas_content_shape[0], canvas=canvas)
    scale_x = canvas_content_shape[1] / before_canvas_shape[1]
    scale_y = canvas_content_shape[0] / before_canvas_shape[0]
    undo_enlarging: PointMapping = identity
    if canvas != (tr_omr_max_height, tr_omr_max_width):
        enlarged = cv2.resize(staff_image, (tr_omr_max_width, tr_omr_max_height))
        undo_enlarging = undo_resize(staff_image.shape, enlarged.shape)
        staff_image = enlarged
    to_page = chain(
        undo_enlarging,
        undo_crop(0, -_canvas_y_offset(canvas_content_shape[0], canvas=canvas)),
        undo_resize(before_canvas_shape, canvas_content_shape),
        undo_crop2,
        dewarp.undewarp_point,
        undo_crop1,
        undo_scaling,
    )
    enlarge_x = staff_image.shape[1] / canvas[1]
    enlarge_y = staff_image.shape[0] / canvas[0]
    final_top_left = top_left

    def to_staff_image(point: tuple[float, float]) -> tuple[float, float]:
        x, y = dewarp.dewarp_point(point)
        x = (x - final_top_left[0]) * scale_x
        y = (y - final_top_left[1]) * scale_y + canvas_y_offset
        return x * enlarge_x, y * enlarge_y

    image_staff = staff.transform_coordinates(to_staff_image) if digit_cnn_enabled() else None
    debug.write_image_with_fixed_suffix(f"_staff-{index}_input.jpg", staff_image)
    if debug.debug:
        transformed_staff = _dewarp_staff(staff, dewarp, top_left, scaling_factor)
        transformed_staff_image = staff_image.copy()
        for symbol in transformed_staff.symbols:
            center = symbol.center
            cv2.circle(transformed_staff_image, (int(center[0]), int(center[1])), 5, (0, 0, 255))
            cv2.putText(
                transformed_staff_image,
                type(symbol).__name__,
                (int(center[0]), int(center[1])),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.3,
                (0, 0, 255),
                1,
            )
        debug.write_image_with_fixed_suffix(
            f"_staff-{index}_debug_annotated.jpg", transformed_staff_image
        )
    return staff_image, staff, to_page, image_staff


def _dewarp_staff(
    staff: Staff, dewarp: StaffDewarping | None, region: NDArray, scaling: float
) -> Staff:
    """
    Applies the same transformation on the staff coordinates as we did on the image.
    """

    def transform_coordinates(point: tuple[float, float]) -> tuple[float, float]:
        x, y = point
        x -= region[0]
        y -= region[1]
        if dewarp is not None:
            x, y = dewarp.dewarp_point((x, y))
        x = x * scaling
        y = y * scaling
        return x, y

    return staff.transform_coordinates(transform_coordinates)


def _get_symbol_center(symbol: EncodedSymbol) -> tuple[float, float] | None:
    if symbol.coordinates is None or symbol.rhythm.startswith("chord"):
        return None
    center = np.asarray(symbol.coordinates, dtype=np.float64).reshape(-1)
    if len(center) < 2 or math.isnan(center[0]) or math.isnan(center[1]):  # noqa: PLR2004
        return None
    return float(center[0]), float(center[1])


@dataclass
class StartedStaff:
    """A staff whose image is prepared and whose transformer inference is running."""

    index: int
    debug: Debug
    staff: Staff
    staff_image: NDArray
    staff_to_page: PointMapping
    page_to_input_image: PointMapping
    future: "Future[list[EncodedSymbol]]"
    image_staff: Staff | None = None


def start_parse_staff_image(
    debug: Debug,
    index: int,
    staff: Staff,
    image: NDArray,
    regions: StaffRegions,
    config: Config,
    page_to_input_image: PointMapping = identity,
    hires: HiresPage | None = None,
) -> StartedStaff:
    staff_image, transformed_staff, staff_to_page, image_staff = (
        prepare_staff_image_with_image_staff(debug, index, staff, image, regions, hires)
    )
    eprint("Running TrOmr inference on staff image", index)
    future = start_parse_staff_tromr(transformed_staff, staff_image, config)
    return StartedStaff(
        index,
        debug,
        transformed_staff,
        staff_image,
        staff_to_page,
        page_to_input_image,
        future,
        image_staff,
    )


def finish_parse_staff_image(started: StartedStaff) -> list[EncodedSymbol]:
    debug, staff_image = started.debug, started.staff_image
    result = finish_parse_staff_tromr(started.staff, started.future.result())
    if started.image_staff is not None:
        result = read_numbers(staff_image, result, started.image_staff)
    for symbol in result:
        center = _get_symbol_center(symbol)
        if center is not None:
            symbol.image_coordinates = started.page_to_input_image(started.staff_to_page(center))
    if debug.debug:
        result_image = staff_image.copy()
        for i, symbol in enumerate(result):
            center = _get_symbol_center(symbol)
            if center is None:
                continue
            center_int = (int(center[0]), int(center[1]))
            cv2.circle(result_image, center_int, 5, color=(0, 0, 255), thickness=2)
            cv2.putText(
                result_image,
                str(i) + ": " + symbol.rhythm,
                (center_int[0], center_int[1] - 10),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.3,
                (0, 0, 255),
                1,
            )

        debug.write_image_with_fixed_suffix(f"_staff-{started.index}_output.jpg", result_image)
    return result


def parse_staff_image(
    debug: Debug,
    index: int,
    staff: Staff,
    image: NDArray,
    regions: StaffRegions,
    config: Config,
    page_to_input_image: PointMapping = identity,
    hires: HiresPage | None = None,
) -> list[EncodedSymbol]:
    started = start_parse_staff_image(
        debug, index, staff, image, regions, config, page_to_input_image, hires
    )
    return finish_parse_staff_image(started)


def _slots_in_layout(row: tuple[bool, ...], layout: tuple[bool, ...]) -> tuple[int, ...] | None:
    """
    The staffs of the layout which the staffs of a system are, None if that isn't
    unique, e.g. a system shows only the piano as the voice is hidden.
    """
    matches = [
        slots
        for slots in itertools.combinations(range(len(layout)), len(row))
        if all(
            layout[slot] == is_grandstaff for slot, is_grandstaff in zip(slots, row, strict=True)
        )
    ]
    return matches[0] if len(matches) == 1 else None


def _assign_parts(staffs: list[MultiStaff]) -> list[tuple[int, ...]] | None:
    """
    For every system the parts which its staffs belong to, the parts are the staffs
    of the largest system. None if a system doesn't fit into it unambiguously.
    """
    layouts = {_layout(row) for row in staffs}
    largest = max(layouts, key=len)
    if any(len(layout) == len(largest) and layout != largest for layout in layouts):
        return None
    result = []
    for row in staffs:
        slots = _slots_in_layout(_layout(row), largest)
        if slots is None:
            return None
        result.append(slots)
    return result


# An ossia system is printed at the right of the page and starts further inside: its left edge
# is at least this share of the typical staff width to the right of the typical left edge.
late_start_share = 0.3
# Its right edge stays within this share of the typical width of the typical right edge.
late_start_right_tolerance = 0.1
# The inner bar lines of a printed variant sit where those of its main staff are, this close
# as a share of the position of the last bar line.
variant_bar_tolerance = 0.03


def _starts_late(row: MultiStaff, left: float, right: float) -> bool:
    return all(
        staff.min_x - left > late_start_share * (right - left)
        and abs(staff.max_x - right) < late_start_right_tolerance * (right - left)
        for staff in row.staffs
    )


def _drop_ossias(staffs: list[MultiStaff]) -> list[tuple[int, MultiStaff]]:
    """
    For a page of grand staffs whose layout can't be resolved: drops the systems which start far
    right of the others and end with them, they are ossias and would become extra bars. Returns
    the kept systems with their index in the given list. A page where a staff isn't a grand
    staff is left as it is, a second staff could be a voice there.
    """
    kept = list(enumerate(staffs))
    flat = [staff for row in staffs for staff in row.staffs]
    if len(flat) < 3 or not all(staff.is_grandstaff for staff in flat):  # noqa: PLR2004
        return kept
    left = float(np.median([staff.min_x for staff in flat]))
    right = float(np.median([staff.max_x for staff in flat]))
    if right > left:
        late = [(i, row) for i, row in kept if _starts_late(row, left, right)]
        if 0 < len(late) < len(kept) / 2:
            eprint("Dropping", len(late), "systems which start far right, they are ossias")
            kept = [(i, row) for i, row in kept if (i, row) not in late]
    return kept


def _inner_bar_line_positions(symbols: list[EncodedSymbol]) -> list[float]:
    """The x of the bar lines of a staff read, without the last one which ends the staff."""
    xs = [
        symbol.image_coordinates[0]
        for symbol in symbols
        if symbol.rhythm == "barline" and symbol.image_coordinates is not None
    ]
    return xs[:-1]


def _is_variant_of(main: list[EncodedSymbol], other: list[EncodedSymbol]) -> bool:
    """
    A staff which the staff relation model puts into one system with the main staff, on a page
    whose layout can't be resolved, is a printed variant of it if it has the same bars: the same
    number of them, with their bar lines at the same places. Staffs of different systems don't
    line up like that, even if the model takes them for one system (e.g. a handwritten page).
    """
    xs_main = _inner_bar_line_positions(main)
    xs_other = _inner_bar_line_positions(other)
    if len(xs_main) == 0 or len(xs_main) != len(xs_other):
        return False
    tolerance = variant_bar_tolerance * max(xs_main[-1], xs_other[-1])
    return all(abs(x - y) <= tolerance for x, y in zip(xs_main, xs_other, strict=True))


def _drop_variants(
    results: dict[tuple[int, int], list[EncodedSymbol]],
    system_of_staff: list[int],
    is_grandstaff: list[bool],
) -> None:
    """
    Removes the read of every staff which is a printed variant of the first staff of its
    system, see _is_variant_of. Staffs are read on their own (one voice), results are keyed
    (index of the staff, 0). Only staffs of systems of grand staffs are variants: with other
    staffs a second staff could be a voice.
    """
    for system in sorted(set(system_of_staff)):
        members = [i for i, k in enumerate(system_of_staff) if k == system]
        if len(members) < 2 or not all(is_grandstaff[i] for i in members):  # noqa: PLR2004
            continue
        main = results.get((members[0], 0))
        if main is None:
            continue
        for i in members[1:]:
            if (i, 0) in results and _is_variant_of(main, results[(i, 0)]):
                eprint("Staff", i, "is a variant of staff", members[0], "dropping it")
                del results[(i, 0)]


def _measure_rests_like(symbols: list[EncodedSymbol], is_grandstaff: bool) -> list[EncodedSymbol]:
    """
    Rests for a staff which is hidden in a system: one per measure of the symbols
    another staff of the system has, with the same barlines.
    """
    positions = ["upper", "lower"] if is_grandstaff else ["upper"]
    result: list[EncodedSymbol] = []
    in_measure = False
    for symbol in symbols:
        if symbol.rhythm.startswith(("note", "rest")) and not in_measure:
            for i, position in enumerate(positions):
                if i > 0:
                    result.append(EncodedSymbol("chord"))
                result.append(EncodedSymbol("measureRest", position=position))
            in_measure = True
        elif "barline" in symbol.rhythm or "repeat" in symbol.rhythm:
            result.append(EncodedSymbol(symbol.rhythm))
            in_measure = False
    return result


def _clean_up_voice(symbols: list[EncodedSymbol]) -> list[EncodedSymbol]:
    return restore_unmarked_triplets(remove_duplicated_symbols(symbols))


def _stand_in_for_piano_system(row: MultiStaff) -> MultiStaff:
    """A system of one grand staff which takes the place of the four staffs of a piano system."""
    grand_staff = copy.copy(row.staffs[0])
    grand_staff.is_grandstaff = True
    return MultiStaff([grand_staff], row.connections, row.certain)


def _read_piano_systems(
    debug: Debug,
    staffs: list[MultiStaff],
    image: NDArray,
    regions: StaffRegions,
    config: Config,
    page_to_input_image: PointMapping,
    merged_systems: dict[int, list[EncodedSymbol]],
    read_staffs: dict[int, list[EncodedSymbol]],
    hires: HiresPage | None = None,
) -> int:
    """
    Reads the systems of four single staffs. If their clefs are those of a piano system the
    merged symbols go to merged_systems (by index of the system), else the symbols of their staffs
    to read_staffs (by id), which are read once only. Returns the number of staffs read.
    """
    candidates = [
        (row_index, row)
        for row_index, row in enumerate(staffs)
        if len(row.staffs) == STAFFS_PER_PIANO_SYSTEM
        and not any(staff.is_grandstaff for staff in row.staffs)
    ]
    index = 0
    started: list[tuple[int, list[StartedStaff]]] = []
    for row_index, row in candidates:
        started_row = []
        for staff in row.staffs:
            started_row.append(
                start_parse_staff_image(
                    debug, index, staff, image, regions, config, page_to_input_image, hires
                )
            )
            index += 1
        started.append((row_index, started_row))
    read = [
        (row_index, [finish_parse_staff_image(staff) for staff in started_row])
        for row_index, started_row in started
    ]
    complete = {
        row_index for row_index, symbols in read if all(len(staff) > 0 for staff in symbols)
    }
    # A piano system shows how the page is built: its third staff may start in the treble clef
    piano_on_page = any(staff.is_grandstaff for row in staffs for staff in row.staffs) or any(
        is_piano_system(symbols) for row_index, symbols in read if row_index in complete
    )
    for row_index, symbols in read:
        if row_index in complete and is_piano_system(symbols, piano_on_page):
            eprint("Four staffs of system", row_index, "are a piano system, merging them")
            merged_systems[row_index] = merge_piano_system(symbols)
        else:
            for staff, staff_symbols in zip(staffs[row_index].staffs, symbols, strict=True):
                read_staffs[id(staff)] = staff_symbols
    return index


def parse_staffs(
    debug: Debug,
    staffs: list[MultiStaff],
    image: NDArray,
    config: Config,
    selected_staff: int = -1,
    page_to_input_image: PointMapping = identity,
    hires: HiresPage | None = None,
) -> list[list[EncodedSymbol]]:
    """
    Dewarps each staff and then runs it through an algorithm which extracts
    the rhythm and pitch information.

    page_to_input_image maps the coordinates of image back to the image the user provided,
    it's used to fill EncodedSymbol.image_coordinates. hires is an optional render of the
    page at a higher resolution to cut the staff images from (HOMR_HIRES_DIR).
    """
    regions = StaffRegions(staffs)
    index = 0
    # Systems of four single staffs which are a piano system: the tokens of its staffs are
    # merged into one grand staff. The other staffs of such systems are read below as usual.
    merged_systems: dict[int, list[EncodedSymbol]] = {}
    read_staffs: dict[int, list[EncodedSymbol]] = {}
    if selected_staff < 0:
        index = _read_piano_systems(
            debug,
            staffs,
            image,
            regions,
            config,
            page_to_input_image,
            merged_systems,
            read_staffs,
            hires,
        )
        staffs = [
            _stand_in_for_piano_system(row) if row_index in merged_systems else row
            for row_index, row in enumerate(staffs)
        ]
    parts = [tuple(range(len(row.staffs))) for row in staffs]
    # Set where every staff is read on its own: the system each staff came from
    system_of_staff: list[int] = []
    if len({len(staff.staffs) for staff in staffs}) > 1:
        # The voices are read across systems, a system with fewer staffs hides some
        assigned = _assign_parts(staffs)
        if assigned is None:
            kept = _drop_ossias(staffs)
            if len(kept) < len(staffs):
                merged_systems = {
                    new_index: merged_systems[k]
                    for new_index, (k, _) in enumerate(kept)
                    if k in merged_systems
                }
                staffs = [row for _, row in kept]
                parts = [tuple(range(len(row.staffs))) for row in staffs]
                if len({len(row.staffs) for row in staffs}) > 1:
                    assigned = _assign_parts(staffs)
                    if assigned is not None:
                        parts = assigned
                else:
                    assigned = parts
            if assigned is None:
                eprint("The layout changes on the page, reading every staff on its own")
                singles = [
                    (k, single) for k, row in enumerate(staffs) for single in row.break_apart()
                ]
                merged_systems = {
                    new_index: merged_systems[k]
                    for new_index, (k, _) in enumerate(singles)
                    if k in merged_systems
                }
                system_of_staff = [k for k, _ in singles]
                staffs = [single for _, single in singles]
                parts = [(0,)] * len(staffs)
        else:
            eprint("Staffs are hidden in some systems, parts of the systems:", assigned)
            parts = assigned
    # For simplicity we call every staff in a multi staff a voice,
    # even if it's part of a grand staff.
    number_of_voices = max(len(staff.staffs) for staff in staffs)
    layout = next(_layout(row) for row in staffs if len(row.staffs) == number_of_voices)
    i = index
    results: dict[tuple[int, int], list[EncodedSymbol]] = {}
    # The inference of a staff runs in the background while the next staff is prepared
    started: list[tuple[tuple[int, int], int, StartedStaff]] = []
    for voice in range(number_of_voices):
        for staff_index, row in enumerate(staffs):
            if voice not in parts[staff_index]:
                continue
            if selected_staff >= 0 and staff_index != selected_staff:
                eprint("Ignoring staff due to selected_staff argument", i)
                i += 1
                continue
            staff = row.staffs[parts[staff_index].index(voice)]
            if staff_index in merged_systems:
                results[(staff_index, voice)] = merged_systems[staff_index]
                continue
            if id(staff) in read_staffs:
                if len(read_staffs[id(staff)]) > 0:
                    results[(staff_index, voice)] = read_staffs[id(staff)]
                continue
            started.append(
                (
                    (staff_index, voice),
                    i,
                    start_parse_staff_image(
                        debug, i, staff, image, regions, config, page_to_input_image, hires
                    ),
                )
            )
            i += 1
    for key, index, started_staff in started:
        result_staff = finish_parse_staff_image(started_staff)
        if len(result_staff) == 0:
            eprint("Skipping empty staff", index)
            continue
        results[key] = result_staff
    if system_of_staff:
        _drop_variants(results, system_of_staff, [row.staffs[0].is_grandstaff for row in staffs])

    voices = []
    for voice in range(number_of_voices):
        result_for_voice = []
        for staff_index, slots in enumerate(parts):
            symbols = results.get((staff_index, voice))
            shown = [results[(staff_index, v)] for v in slots if (staff_index, v) in results]
            if voice not in slots and len(shown) > 0:
                symbols = _measure_rests_like(shown[0], layout[voice])
            if symbols is None:
                continue
            result_for_voice.extend(symbols)
            result_for_voice.append(EncodedSymbol("newline"))

        voices.append(_clean_up_voice(result_for_voice))
    return voices
