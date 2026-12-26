"""Read the words of SVG drawings as they stand on the page.

A drawing breaks a line by giving each half a place of its own, so one name can lie in two <text> elements
or in two positioned <tspan>. The source does not tell which of them belong together; their places do. The
places are estimates, because the widths of the letters are not known here.
"""
from __future__ import annotations

import bisect
import dataclasses
import math
import re
import unicodedata
from array import array
from collections.abc import Iterator, Mapping, Sequence
from typing import TypeVar

import pii_text

_Matrix = tuple[float, float, float, float, float, float]  # As in the SVG transform "matrix(a b c d e f)".

_T = TypeVar("_T")

_IDENTITY: _Matrix = (1, 0, 0, 1, 0, 0)
_DEFAULT_SIZE = 16.0
_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_ATTRIBUTE = re.compile(r"""([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_LENGTH = re.compile(rf"\s*({_NUMBER})(em|%)?")
_TRANSFORM = re.compile(r"(matrix|translate|scale|rotate)\s*\(([^)]*)\)")
_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_NARROW, _WIDE = frozenset(" iljtfrI.,:;'|!()[]"), frozenset("mwMW@%")


@dataclasses.dataclass(frozen=True)
class Drawing:
    """One <svg> in a text.

    Attributes:
        start: Where it starts in the source.
        is_outline: Whether it has shapes but no words, so that words in it could only be shapes.
        joined: Readings in which the words that stand beside or below each other follow each other.
    """

    start: int
    is_outline: bool
    joined: tuple[pii_text.Reading, ...]


@dataclasses.dataclass
class _Run:
    """Words that are drawn from one place, on a baseline that is turned by `angle`."""

    left: float
    base: float
    size: float
    angle: int
    anchor: str
    parts: list[tuple[int, int]] = dataclasses.field(default_factory=list)
    width: float = 0.0

    @property
    def right(self) -> float:
        return self.left + self.width


@dataclasses.dataclass(frozen=True)
class _Element:
    tag: str
    matrix: _Matrix = _IDENTITY
    size: float = _DEFAULT_SIZE
    anchor: str = "start"


def drawings(text: pii_text.Reading, source: str) -> list[Drawing]:
    """Finds the outermost <svg> elements of a text.

    Args:
        text: The text without embedded files, as pii_text.split_embedded gives it.
        source: What it was read from. It still has the coordinates.
    """
    if "<svg" not in text.text:
        return []
    css = _css(text.text)
    found: list[Drawing] = []
    reader: _Reader | None = None
    for match in pii_text.MARKUP.finditer(text.text):
        if reader:
            reader.words(match.start())
            if match["cdata"] is not None:
                reader.position = match.start("cdata")
                reader.words(match.end("cdata"))
            reader.position = match.end()
        tag = (match["tag"] or "").rpartition(":")[2].lower()
        if not tag:
            continue
        if reader is None and tag == "svg" and not match.group().startswith("</"):
            reader = _Reader(text, match.start(), match.end(), css)
        if reader:
            start, end = text.source_span(*match.span())
            reader.tag(tag, source[start:end])
            if not reader.elements:
                found.append(reader.drawing())
                reader = None
    if reader:
        found.append(reader.drawing())
    return found


def _css(text: str) -> dict[str, dict[str, str]]:
    """Returns the declarations of the plain rules in <style>, by class (".name") or element name."""
    rules: dict[str, dict[str, str]] = {}
    for style in re.finditer(r"<style\b[^>]*>(.*?)</style", text, re.DOTALL | re.IGNORECASE):
        for selectors, body in _CSS_RULE.findall(style[1]):
            for selector in selectors.split(","):
                name = selector.split()[-1:] or [""]
                rules.setdefault(name[0], {}).update(_declarations(body))
    return rules


def _declarations(text: str) -> dict[str, str]:
    pairs = (part.partition(":") for part in text.split(";"))
    return {name.strip().lower(): value.strip() for name, _, value in pairs if value}


class _Reader:
    """Follows the tags of one drawing and collects its words with their places."""

    def __init__(self, text: pii_text.Reading, start: int, position: int, css: Mapping[str, dict[str, str]]) -> None:
        self.elements: list[_Element] = []
        self.position = position
        self._text = text
        self._start = start
        self._css = css
        self._runs: list[_Run] = []
        self._run: _Run | None = None
        self._pen = (0.0, 0.0)
        self._has_words = False
        self._has_shapes = False

    def tag(self, tag: str, source: str) -> None:
        if source.startswith("</"):
            open_tags = [element.tag for element in self.elements]
            if tag in open_tags:
                del self.elements[len(open_tags) - 1 - open_tags[::-1].index(tag) :]
            if tag == "text":
                self._run = None
            return
        self._has_shapes |= tag in ("path", "use")
        attributes = {name.lower(): double or single for name, double, single in _ATTRIBUTE.findall(source)}
        parent = self.elements[-1] if self.elements else _Element("")
        element = self._element(tag, attributes, parent)
        if tag == "text" or (tag == "tspan" and self._run and {"x", "y", "dx", "dy"} & set(attributes)):
            self._start_run(element, attributes, is_new=tag == "text")
        if not source.endswith("/>"):
            self.elements.append(element)

    def _element(self, tag: str, attributes: Mapping[str, str], parent: _Element) -> _Element:
        declared = {**attributes, **self._css.get(tag, {})}
        for name in attributes.get("class", "").split():
            declared |= self._css.get(f".{name}", {})
        declared |= _declarations(attributes.get("style", ""))
        return _Element(
            tag,
            _multiplied(parent.matrix, _matrix(attributes.get("transform", ""))),
            _length(declared.get("font-size"), parent.size, parent.size) or parent.size,
            declared.get("text-anchor", parent.anchor),
        )

    def _start_run(self, element: _Element, attributes: Mapping[str, str], *, is_new: bool) -> None:
        x, y = (0.0, 0.0) if is_new or not self._run else self._pen
        x = _length(attributes.get("x"), x, element.size) + _length(attributes.get("dx"), 0, element.size)
        y = _length(attributes.get("y"), y, element.size) + _length(attributes.get("dy"), 0, element.size)
        self._pen = (x, y)
        a, b, c, d, e, f = element.matrix
        across, down = a * x + c * y + e, b * x + d * y + f
        angle = math.atan2(b, a)
        # Coordinates along and across the line of the letters.
        left = across * math.cos(angle) + down * math.sin(angle)
        base = down * math.cos(angle) - across * math.sin(angle)
        size = element.size * math.sqrt(abs(a * d - b * c))
        self._run = _Run(left, base, size, round(math.degrees(angle)), element.anchor)
        self._runs.append(self._run)

    def words(self, end: int) -> None:
        """Takes the text from the last position to `end`."""
        words = self._text.text[self.position : end]
        if not words.strip() or not any(element.tag in ("text", "foreignobject") for element in self.elements):
            return
        self._has_words = True
        if self._run:
            self._run.parts.append((self.position, end))
            ems = _ems(" ".join(pii_text.without_entities(self._text.part(self.position, end)).text.split()))
            self._run.width += ems * self._run.size
            self._pen = (self._pen[0] + ems * self.elements[-1].size, self._pen[1])

    def drawing(self) -> Drawing:
        runs = [run for run in self._runs if run.parts and run.size > 0]
        for run in runs:
            run.left -= {"middle": run.width / 2, "end": run.width}.get(run.anchor, 0)
        groups = [group for group in _blocks(runs) if sum(map(len, group)) > 1]
        joined = tuple(self._joined(groups, gap) for gap in (None, " ", "")) if groups else ()
        start, _ = self._text.source_span(self._start, self._start + 1)
        return Drawing(start, self._has_shapes and not self._has_words, joined)

    def _joined(self, groups: Sequence[Sequence[Sequence[_Run]]], gap: str | None) -> pii_text.Reading:
        """Returns the words of each group in one line; `gap` stands between runs, None for what their places say."""
        texts: list[str] = []
        starts, ends = array("q"), array("q")

        def add(part: pii_text.Reading) -> None:
            texts.append(part.text)
            starts.extend(part.starts)
            ends.extend(part.ends)

        def add_sign(sign: str) -> None:
            texts.append(sign)
            starts.extend([starts[-1]] * len(sign))
            ends.extend([ends[-1]] * len(sign))

        for group in groups:
            if texts:
                add_sign(pii_text.BREAK)
            last: _Run | None = None
            for line in group:
                for run in line:
                    if last:
                        is_close = last in line and run.left - last.right < 0.15 * run.size
                        add_sign(("" if is_close else " ") if gap is None else gap)
                    for number, (start, end) in enumerate(run.parts):
                        words = self._text.text[start:end]
                        start += len(words) - len(words.lstrip()) if number == 0 else 0
                        end -= len(words) - len(words.rstrip()) if number == len(run.parts) - 1 else 0
                        add(self._text.part(start, end))
                    last = run
        return pii_text.without_entities(pii_text.Reading("".join(texts), starts, ends, phrases_only=True))


# --- Which words belong together -----------------------------------------------------------------


def _blocks(runs: Sequence[_Run]) -> Iterator[list[list[_Run]]]:
    """Yields the blocks of text: lines below each other, each of runs beside each other."""
    for angle in sorted({run.angle for run in runs}):
        turned = sorted((run for run in runs if run.angle == angle), key=lambda run: (run.base, run.left))
        lines = _chains(turned, [_beside(turned, run) for run in turned])
        lines.sort(key=lambda line: line[0].base)
        yield from _chains(lines, [_below(lines, line) for line in lines])


def _chains(items: Sequence[_T], following: Sequence[int | None]) -> list[list[_T]]:
    """Returns the chains that start where nothing leads to, so that each item is in at least one."""
    followed = {index for index in following if index is not None}
    chains = []
    for first in range(len(items)):
        if first in followed:
            continue
        chain: list[_T] = []
        index: int | None = first
        while index is not None:
            chain.append(items[index])
            index = following[index]
        chains.append(chain)
    return chains


def _beside(runs: Sequence[_Run], run: _Run) -> int | None:
    """Returns the index of the run that goes on in the same line, at most about a space away."""
    best: tuple[float, int] | None = None
    first = bisect.bisect_left(runs, run.base - 0.3 * run.size, key=lambda other: other.base)
    for index in range(first, len(runs)):
        other = runs[index]
        if other.base > run.base + 0.3 * run.size:
            break
        gap = other.left - run.right
        is_near = -0.3 * run.size - 0.2 * run.width <= gap <= 0.6 * run.size + 0.1 * run.width
        if is_near and other.left > run.left and _is_like(run, other) and (best is None or abs(gap) < best[0]):
            best = abs(gap), index
    return best[1] if best else None


def _below(lines: Sequence[Sequence[_Run]], line: Sequence[_Run]) -> int | None:
    """Returns the index of the next line of the same block: close below, and aligned on some side."""
    best: tuple[float, float, int] | None = None
    size, base = line[0].size, line[0].base
    first = bisect.bisect_left(lines, base + 0.5 * size, key=lambda other: other[0].base)
    for index in range(first, len(lines)):
        other = lines[index]
        if other[0].base > base + 1.7 * size:
            break
        left, right = other[0].left - line[0].left, other[-1].right - line[-1].right
        shift = min(abs(left), abs(right), abs(left + right) / 2)
        distance = (other[0].base - base, shift, index)
        if shift <= 0.5 * size and _is_like(line[0], other[0]) and (best is None or distance < best):
            best = distance
    return best[2] if best else None


def _is_like(run: _Run, other: _Run) -> bool:
    return 0.7 < other.size / run.size < 1.4


# --- Numbers in SVG ------------------------------------------------------------------------------


def _length(text: str | None, default: float, em: float) -> float:
    """Returns the first number of an attribute; `default` when there is none or it is a percentage."""
    match = _LENGTH.match(text or "")
    if not match or match[2] == "%":
        return default
    return float(match[1]) * (em if match[2] else 1)


def _ems(words: str) -> float:
    """Estimates the width of words in units of the letter size."""

    def width(char: str) -> float:
        if unicodedata.combining(char):
            return 0
        if unicodedata.east_asian_width(char) in "WF":
            return 0.9
        return 0.3 if char in _NARROW else 0.85 if char in _WIDE else 0.65 if char.isupper() else 0.55

    return sum(map(width, unicodedata.normalize("NFC", words)))


def _matrix(transform: str) -> _Matrix:
    result = _IDENTITY
    for name, arguments in _TRANSFORM.findall(transform):
        numbers = [float(number) for number in re.findall(_NUMBER, arguments)]
        if name == "matrix" and len(numbers) == 6:
            step = tuple(numbers)
        elif name == "translate" and numbers:
            step = (1, 0, 0, 1, numbers[0], numbers[1] if len(numbers) > 1 else 0)
        elif name == "scale" and numbers:
            step = (numbers[0], 0, 0, numbers[-1], 0, 0)
        elif name == "rotate" and numbers:
            cos, sin = math.cos(math.radians(numbers[0])), math.sin(math.radians(numbers[0]))
            x, y = numbers[1:3] if len(numbers) > 2 else (0, 0)
            step = (cos, sin, -sin, cos, x - cos * x + sin * y, y - sin * x - cos * y)
        else:
            continue
        result = _multiplied(result, step)
    return result


def _multiplied(first: _Matrix, second: _Matrix) -> _Matrix:
    a, b, c, d, e, f = first
    g, h, i, j, k, m = second
    return a * g + c * h, b * g + d * h, a * i + c * j, b * i + d * j, a * k + c * m + e, b * k + d * m + f
