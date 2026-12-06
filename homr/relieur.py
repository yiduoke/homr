"""
This code is based on relieur: https://github.com/papoteur-mga/relieur/tree/master
which is licensed under Apache-2.0.
We thank Papoteur (https://github.com/papoteur-mga) and contributors for their work!
"""

import os
import xml.etree.ElementTree as ET
from glob import glob
from pathlib import Path

from homr.simple_logging import eprint


def get_children_of_type(element, tag_):
    return element.findall(tag_)


def clef_attributes(clef) -> dict[str]:  # type ignore
    # take an ElementTree <clef> element
    attributes = {}
    for a in get_children_of_type(clef, "sign"):
        attributes["Sign"] = a.text
    for a in get_children_of_type(clef, "sign"):
        attributes["Line"] = a.text
    for a in get_children_of_type(clef, "clef-octave-change"):
        attributes["ClefOctaveChange"] = a.text
    return attributes


def meter_signature(element: ET.Element) -> tuple:
    # Preserve ordered beat pairs, unmeasured time and nested interchangeable meters.
    layout = {"number", "id", "default-x", "default-y", "relative-x", "relative-y"}
    attrs = tuple(sorted((k, v) for k, v in element.attrib.items() if k not in layout))
    return element.tag, attrs, (element.text or "").strip(), tuple(map(meter_signature, element))


def update_meters(in_force: dict, measure: ET.Element, page_start: bool = False) -> None:
    meters = in_force.setdefault("Meters", {})
    for child in measure:
        if child.tag in {"note", "forward", "backup"}:
            # A later attributes element may change meter within the same measure.
            page_start = False
        if child.tag != "attributes":
            continue
        for time in child.findall("time"):
            staff = time.get("number")
            signature = meter_signature(time)
            if staff is None:
                repeated = None in meters and all(value == signature for value in meters.values())
                meters.clear()  # An unnumbered time applies to all staves.
            else:
                repeated = meters.get(staff, meters.get(None)) == signature
            meters[staff] = signature
            if page_start and repeated:
                child.remove(time)


def key_attributes(key) -> dict[str]:  # type ignore
    # take an ElementTree <key> element
    attributes = {}
    for a in get_children_of_type(key, "fifths"):
        attributes["Fifths"] = a.text
    for a in get_children_of_type(key, "key-alter"):
        attributes["KeyAlter"] = a.text
    for a in get_children_of_type(key, "mode"):
        attributes["Mode"] = a.text
    return attributes


def update_attributes_in_force(part_attributes: dict, measure) -> None:  # type: ignore
    for attrib in get_children_of_type(measure, "attributes"):
        for div in get_children_of_type(attrib, "divisions"):
            part_attributes["Divisions"] = div.text
        for key in get_children_of_type(attrib, "key"):
            part_attributes["Key"] = key_attributes(key)
        for clef in get_children_of_type(attrib, "clef"):
            part_attributes["Clef"] = clef_attributes(clef)
        for staves in get_children_of_type(attrib, "staves"):
            part_attributes["Staves"] = staves.text


def bar_quarters(in_force: dict) -> float:
    """Length in quarters of one bar of the meter in force (4/4 if none is known)."""
    meters = in_force.get("Meters", {})
    signature = meters.get(None) or next(iter(meters.values()), None)
    if signature is None:
        return 4.0
    children = signature[3]
    beats = [text for tag, _, text, _ in children if tag == "beats"]
    beat_types = [text for tag, _, text, _ in children if tag == "beat-type"]
    try:
        return (
            sum(
                sum(float(b) for b in beat.split("+")) * 4.0 / float(beat_type)
                for beat, beat_type in zip(beats, beat_types, strict=False)
            )
            or 4.0
        )
    except ValueError:
        return 4.0


def pad_rest_measure(in_force: dict, number: int) -> ET.Element:
    """A bar holding one whole-bar rest per staff, in the meter and divisions in force."""
    divisions = float(in_force.get("Divisions") or 1)
    duration = str(max(1, round(bar_quarters(in_force) * divisions)))
    staves = int(in_force.get("Staves") or 1)
    measure = ET.Element("measure", number=str(number))
    for staff in range(1, staves + 1):
        if staff > 1:
            ET.SubElement(ET.SubElement(measure, "backup"), "duration").text = duration
        rest = ET.SubElement(measure, "note")
        ET.SubElement(rest, "rest", measure="yes")
        ET.SubElement(rest, "duration").text = duration
        ET.SubElement(rest, "voice").text = "1" if staff == 1 else "5"
        if staves > 1:
            ET.SubElement(rest, "staff").text = str(staff)
    return measure


def part_names(score: ET.Element) -> dict:
    names = {}
    for score_part in score.iter("score-part"):
        name = score_part.find("part-name")
        names[score_part.get("id")] = name.text if name is not None else None
    return names


def pad_simultaneous_parts(
    page_parts: list[tuple[ET.Element, str | None, int, dict]], debug: bool = False
) -> int:
    """Pad lost bars of the simultaneous parts of one page.

    Parts of the same name on one page are the staves of one system block read as
    separate parts (homr did not join them as a grand staff), so they hold the same bars.
    Where a page lost bars of one of them, the shorter part gets whole-bar rests for the
    missing bars at the end of the page. Otherwise the hands drift apart for the rest of
    the score. The lost bars cannot be located within the page. Port of the research
    joiner (eval_kit/joiner/merge_pages.py).
    page_parts: (joined part, page part name, bars the page gave it, attributes in force).
    """
    groups: dict = {}
    for entry in page_parts:
        groups.setdefault(entry[1], []).append(entry)
    padded = 0
    for group in groups.values():
        if len(group) < 2:  # noqa: PLR2004
            continue
        most = max(count for _, _, count, _ in group)
        for target, _, count, in_force in group:
            for _ in range(most - count):
                number = len(get_children_of_type(target, "measure")) + 1
                target.append(pad_rest_measure(in_force, number))
                padded += 1
    if padded and debug:
        eprint(f"Padded {padded} lost bars of simultaneous parts")
    return padded


def process_concat(
    concat: list[str],
    debug=False,
) -> tuple:
    sorted_list = get_file_list(concat, debug=debug)
    eprint(sorted_list)
    if not sorted_list:
        return None, 0, 0
    # Main file is the first of the list
    main_file = sorted_list[0]
    eprint(f"Starting with {main_file}")
    m = ET.parse(main_file).getroot()  # noqa: S314
    # look for the last key and last divisions
    last_parts_attributes = []
    part1 = None  # Initialize part1 to avoid UnboundLocalError
    names = part_names(m)
    first_page = []
    for part1 in get_children_of_type(m, "part"):
        part_attributes: dict = {}
        for measure in get_children_of_type(part1, "measure"):
            update_meters(part_attributes, measure)
            update_attributes_in_force(part_attributes, measure)
        last_parts_attributes.append(part_attributes)
        count = len(get_children_of_type(part1, "measure"))
        first_page.append((part1, names.get(part1.get("id")), count, part_attributes))
    pad_simultaneous_parts(first_page, debug=debug)
    for f in sorted_list[1:]:
        # new file to add
        if debug:
            eprint(f"Processing {f}")
        b = ET.parse(f).getroot()  # noqa: S314
        names = part_names(b)
        page_parts = []
        ip = 0
        for part1 in get_children_of_type(m, "part"):
            # each part from the main score
            current_len = len(get_children_of_type(part1, "measure"))
            if debug:
                eprint(f"Main part has {current_len} measures")
            ib = 0
            for part in get_children_of_type(b, "part"):
                if ib == ip:
                    # we add the part of the new file having the same order
                    # as the part from the main score, else we pass
                    for index, measure in enumerate(get_children_of_type(part, "measure")):
                        update_meters(last_parts_attributes[ib], measure, page_start=index == 0)
                        new_number = str(int(measure.get("number")) + current_len)
                        if int(measure.get("number")) == 1:
                            in_force = last_parts_attributes[ib]
                            for attrib in get_children_of_type(measure, "attributes"):
                                for div in get_children_of_type(attrib, "divisions"):
                                    if in_force.get("Divisions") == div.text:
                                        attrib.remove(div)
                                        if debug:
                                            eprint(
                                                f"Remove division at measure {new_number}, part {ib + 1}"  # noqa: E501
                                            )
                                for key in get_children_of_type(attrib, "key"):
                                    if in_force.get("Key") == key_attributes(key):
                                        if debug:
                                            eprint(
                                                f"Remove key at measure {new_number} part {ib + 1}"
                                            )
                                        attrib.remove(key)
                                for clef in get_children_of_type(attrib, "clef"):
                                    if in_force.get("Clef") == clef_attributes(clef):
                                        attrib.remove(clef)
                                        if debug:
                                            eprint(
                                                f"Remove clef at measure {new_number} part {ib + 1}"
                                            )
                        measure.set("number", new_number)
                        part1.append(measure)
                        # Track what is in force after this measure, so the next file is
                        # compared with the previous page and not with the first one.
                        update_attributes_in_force(last_parts_attributes[ib], measure)
                        if debug:
                            eprint(f"Added measure {new_number}, part {ib + 1}")
                    page_parts.append(
                        (
                            part1,
                            names.get(part.get("id")),
                            len(get_children_of_type(part1, "measure")) - current_len,
                            last_parts_attributes[ib],
                        )
                    )
                    current_len = len(get_children_of_type(part1, "measure"))
                ib += 1
            ip += 1
        pad_simultaneous_parts(page_parts, debug=debug)
    return (
        m,
        len(sorted_list),
        len(get_children_of_type(part1, "measure")) if part1 is not None else 0,
    )


def get_file_list(
    concat: tuple[str],
    debug=False,
) -> list[str]:
    # get the list of files
    sorted_list = []

    for pattern in concat:
        if not Path(pattern).suffix:
            pattern += "*.musicxml"  # noqa: PLW2901

        matched_files = list(glob(pattern))

        if len(matched_files) == 0 and debug:
            eprint(f"No file found for {pattern}")

        for fichier in matched_files:
            if not os.path.exists(fichier):
                if debug:
                    eprint(f"The file {fichier} does not exist.")
                return None
            if os.path.isdir(fichier):
                if debug:
                    eprint(f"{fichier} is a directory.")
                return None

            sorted_list.append(fichier)
    if len(sorted_list) == 0:
        eprint(f"No files found for {concat}")
        return None
    return sorted_list
