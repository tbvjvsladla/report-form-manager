"""Tell which font drew a letter by its shape.

Office gives an embedded font a private name in the PDF it exports ("1", "___WRD_EMBED_SUB_45"),
so a font name cannot say whether a letter was drawn with the font the document asks for.
"""
from __future__ import annotations

import itertools
import math
import re
import struct
from collections.abc import Sequence
from pathlib import Path

Point = tuple[float, float]
Contour = tuple[Point, ...]
Outline = tuple[Contour, ...]

_ON_CURVE, _X_SHORT, _Y_SHORT, _REPEAT, _X_SAME, _Y_SAME = 1, 2, 4, 8, 16, 32
_ARGS_ARE_WORDS, _ARGS_ARE_XY, _MORE_COMPONENTS = 0x1, 0x2, 0x20
_ANY_SCALE = 0x8 | 0x40 | 0x80
# pdftocairo rounds glyph coordinates to 1/64 pt. Letters of the right font stay within 0.02 pt.
_TOLERANCE_PT = 0.05
# A point this close to the line between its neighbours, in font units, may be missing in the drawing.
_STRAIGHT_UNITS = 9
_MAX_ALIGNMENTS = 500
_PATH_TOKEN_RE = re.compile(r"[MLCZ]|-?[\d.]+")


class TrueTypeFont:
    """The letter shapes of one TrueType file.

    Raises:
        ValueError: The file has no `glyf` outlines or no format 4/12 character map.
    """

    def __init__(self, path: Path) -> None:
        self._data = path.read_bytes()
        count = struct.unpack_from(">H", self._data, 4)[0]
        self._tables: dict[bytes, int] = {}
        for index in range(count):
            tag, _, offset, _ = struct.unpack_from(">4sIII", self._data, 12 + 16 * index)
            self._tables[tag] = offset
        if b"glyf" not in self._tables:
            raise ValueError(f"Not a TrueType font with glyf outlines: {path}")
        self._long_offsets = struct.unpack_from(">h", self._data, self._tables[b"head"] + 50)[0] == 1
        self._groups, self._format4 = self._read_cmap(path)
        self._outlines: dict[str, Outline] = {}

    def outline(self, character: str) -> Outline:
        """Return the contours of a character; empty when the font does not have it."""
        if character not in self._outlines:
            glyph = self._glyph_id(ord(character))
            self._outlines[character] = self._contours(glyph) if glyph else ()
        return self._outlines[character]

    def _glyph_id(self, code: int) -> int:
        if self._groups is not None:
            return next((first + code - start for start, end, first in self._groups if start <= code <= end), 0)
        assert self._format4 is not None
        if code > 0xFFFF:
            return 0
        for start, end, delta, range_offset, offset_pos in self._format4:
            if start <= code <= end:
                if range_offset == 0:
                    return (code + delta) & 0xFFFF
                glyph_pos = offset_pos + range_offset + 2 * (code - start)
                raw = struct.unpack_from(">H", self._data, glyph_pos)[0]
                return (raw + delta) & 0xFFFF if raw else 0
        return 0

    def _read_cmap(
        self, path: Path
    ) -> tuple[list[tuple[int, int, int]] | None, list[tuple[int, int, int, int, int]] | None]:
        cmap = self._tables[b"cmap"]
        subtables = [
            cmap + struct.unpack_from(">I", self._data, cmap + 8 + 8 * index)[0]
            for index in range(struct.unpack_from(">H", self._data, cmap + 2)[0])
        ]
        for table in subtables:
            if struct.unpack_from(">H", self._data, table)[0] == 12:
                count = struct.unpack_from(">I", self._data, table + 12)[0]
                groups = [struct.unpack_from(">III", self._data, table + 16 + 12 * group) for group in range(count)]
                return groups, None
        for table in subtables:
            if struct.unpack_from(">H", self._data, table)[0] == 4:
                seg_x2 = struct.unpack_from(">H", self._data, table + 6)[0]
                seg_count = seg_x2 // 2
                ends = struct.unpack_from(f">{seg_count}H", self._data, table + 14)
                starts = struct.unpack_from(f">{seg_count}H", self._data, table + 16 + seg_x2)
                deltas = struct.unpack_from(f">{seg_count}h", self._data, table + 16 + 2 * seg_x2)
                range_base = table + 16 + 3 * seg_x2
                offsets = struct.unpack_from(f">{seg_count}H", self._data, range_base)
                segments = [
                    (start, end, delta, rng_off, range_base + 2 * i)
                    for i, (start, end, delta, rng_off) in enumerate(zip(starts, ends, deltas, offsets, strict=True))
                    if not (start == 0xFFFF and end == 0xFFFF)
                ]
                return None, segments
        raise ValueError(f"The font has no format 4 or format 12 character map: {path}")

    def _contours(self, glyph: int) -> Outline:
        loca = self._tables[b"loca"]
        if self._long_offsets:
            start, end = struct.unpack_from(">II", self._data, loca + 4 * glyph)
        else:
            start, end = (2 * value for value in struct.unpack_from(">HH", self._data, loca + 2 * glyph))
        if start == end:
            return ()
        position = self._tables[b"glyf"] + start
        count = struct.unpack_from(">h", self._data, position)[0]
        if count < 0:
            return self._composite(position + 10)
        return self._simple(position + 10, count)

    def _simple(self, position: int, count: int) -> Outline:
        ends = struct.unpack_from(f">{count}H", self._data, position)
        position += 2 * count
        position += 2 + struct.unpack_from(">H", self._data, position)[0]
        flags: list[int] = []
        while len(flags) <= ends[-1]:
            flag = self._data[position]
            position += 1
            repeats = 1
            if flag & _REPEAT:
                repeats += self._data[position]
                position += 1
            flags += [flag] * repeats
        xs, position = self._coordinates(position, flags, _X_SHORT, _X_SAME)
        ys, _ = self._coordinates(position, flags, _Y_SHORT, _Y_SAME)
        starts = (0, *(end + 1 for end in ends[:-1]))
        return tuple(
            _curve_ends([(x, y, bool(flag & _ON_CURVE)) for x, y, flag in zip(xs[a:b + 1], ys[a:b + 1], flags[a:b + 1], strict=True)])
            for a, b in zip(starts, ends, strict=True)
        )

    def _coordinates(self, position: int, flags: Sequence[int], short: int, same: int) -> tuple[list[int], int]:
        values, value = [], 0
        for flag in flags:
            if flag & short:
                value += self._data[position] if flag & same else -self._data[position]
                position += 1
            elif not flag & same:
                value += struct.unpack_from(">h", self._data, position)[0]
                position += 2
            values.append(value)
        return values, position

    def _composite(self, position: int) -> Outline:
        contours: list[Contour] = []
        flags = _MORE_COMPONENTS
        while flags & _MORE_COMPONENTS:
            flags, glyph = struct.unpack_from(">HH", self._data, position)
            if flags & _ANY_SCALE or not flags & _ARGS_ARE_XY:
                raise ValueError("A composite glyph with scaled or point-aligned parts is not supported")
            layout = ">hh" if flags & _ARGS_ARE_WORDS else ">bb"
            dx, dy = struct.unpack_from(layout, self._data, position + 4)
            position += 4 + struct.calcsize(layout)
            contours += [tuple((x + dx, y + dy) for x, y in contour) for contour in self._contours(glyph)]
        return tuple(contours)


def _curve_ends(points: Sequence[tuple[int, int, bool]]) -> Contour:
    """Return where the curves of a contour meet, with the points TrueType leaves implicit."""
    ends: list[Point] = []
    for (x, y, on_curve), (next_x, next_y, next_on_curve) in zip(points, (*points[1:], points[0]), strict=True):
        if on_curve:
            ends.append((x, y))
        elif not next_on_curve:
            ends.append(((x + next_x) / 2, (y + next_y) / 2))
    if not points[0][2]:
        # Renderers start such a contour at the end that closes it.
        ends = [ends[-1], *ends[:-1]]
    return tuple(ends)


def read_svg_path(path: str) -> Outline:
    """Return where the curves of each contour of an SVG path (M, L, C and Z) meet."""
    contours: list[Contour] = []
    numbers: list[float] = []
    points: list[Point] = []
    command = ""
    for token in _PATH_TOKEN_RE.findall(path):
        if token == "Z":
            # TrueType contours do not repeat the first point at the end.
            closed = len(points) > 1 and math.dist(points[0], points[-1]) < _TOLERANCE_PT / 2
            contours.append(tuple(points[:-1] if closed else points))
            points = []
        elif token in "MLC":
            command = token
        else:
            numbers.append(float(token))
            if len(numbers) == (6 if command == "C" else 2):
                if command == "M":
                    points = []
                points.append((numbers[-2], numbers[-1]))
                numbers = []
    return tuple(contours)


def same_shape(expected: Outline, drawn: Outline) -> bool:
    """Return whether a drawn outline is the expected one, scaled, turned or slanted.

    Renderers slant a letter to imitate italics, so any affine image counts as the same shape.
    """
    if not expected or len(expected) != len(drawn):
        return False
    sources: list[Point] = []
    for contour, drawn_contour in zip(expected, drawn, strict=True):
        aligned = _align(contour, drawn_contour)
        if aligned is None:
            return False
        sources += aligned
    return _misfit(sources, [point for contour in drawn for point in contour]) <= _TOLERANCE_PT


def _align(contour: Contour, drawn: Contour) -> Contour | None:
    """Return the points of a contour that a drawn contour kept, or None when it is another shape.

    cairo joins lines that run in one direction and drops steps that round to nothing.
    """
    surplus = len(contour) - len(drawn)
    if surplus == 0:
        return contour
    removable = [
        index
        for index, point in enumerate(contour)
        if _distance_from_line(point, contour[index - 1], contour[(index + 1) % len(contour)]) <= _STRAIGHT_UNITS
    ]
    if surplus < 0 or not 0 < math.comb(len(removable), surplus) <= _MAX_ALIGNMENTS:
        return None
    shortened = (
        tuple(point for index, point in enumerate(contour) if index not in removed)
        for removed in itertools.combinations(removable, surplus)
    )
    return min(shortened, key=lambda points: _misfit(points, drawn))


def _distance_from_line(point: Point, start: Point, end: Point) -> float:
    length = math.dist(start, end)
    if length == 0:
        return math.dist(point, start)
    cross = (end[0] - start[0]) * (point[1] - start[1]) - (end[1] - start[1]) * (point[0] - start[0])
    return abs(cross) / length


def _misfit(sources: Sequence[Point], targets: Sequence[Point]) -> float:
    """Return the largest distance along an axis that the best affine map leaves between the points."""
    sources, targets = _centred(sources), _centred(targets)
    xx = sum(x * x for x, _ in sources)
    xy = sum(x * y for x, y in sources)
    yy = sum(y * y for _, y in sources)
    determinant = xx * yy - xy * xy
    if determinant == 0:
        return math.inf
    worst = 0.0
    for axis in (0, 1):
        x_sum = sum(x * target[axis] for (x, _), target in zip(sources, targets, strict=True))
        y_sum = sum(y * target[axis] for (_, y), target in zip(sources, targets, strict=True))
        x_factor = (x_sum * yy - y_sum * xy) / determinant
        y_factor = (y_sum * xx - x_sum * xy) / determinant
        errors = (abs(x * x_factor + y * y_factor - target[axis]) for (x, y), target in zip(sources, targets, strict=True))
        worst = max(worst, *errors)
    return worst


def _centred(points: Sequence[Point]) -> list[Point]:
    middle_x = sum(x for x, _ in points) / len(points)
    middle_y = sum(y for _, y in points) / len(points)
    return [(x - middle_x, y - middle_y) for x, y in points]
