"""The PII matrix of one company: what is private, and what happens to it in each document classification.

It lives in culture/local/<slug>/pii_policy.json; the fields are in culture/schema/pii_policy.schema.json.
An item is found by exact phrases, a built-in format or a regular expression. Its matrix says "allow",
"warn" or "block" for confidential and external documents. A cell that is not given is "warn", and an
internal document allows everything. Error messages name items by id and never repeat a registered phrase.
"""
from __future__ import annotations

import dataclasses
import datetime
import ipaddress
import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from form_overlay import CLASSIFICATIONS

ACTIONS = ("allow", "warn", "block")
DEFAULT_ACTION = "warn"
DEFAULT_REPLACEMENT = "[비공개]"

_CELLS = ("confidential", "external")
_WAYS = ("values", "format", "pattern")
_EXAMPLES = ("must_hit", "must_pass")
_ITEM_KEYS = ("id", "name", *_WAYS, *_EXAMPLES, "matrix", "replacement", "reason", "registered")
_FILE_KEYS = ("schema_version", "items", "allow")
_ID = re.compile(r"\w[\w.-]*")
_ACTION_LABELS = {"allow": "허용", "warn": "경고", "block": "차단"}
_TABLE_HEAD = ("항목", "id", "찾는 방법", "내부용", "대외비", "외부 배포용", "대체 표현")

# What a search reads as one gap between words.
GAPS = re.compile(r"\s{2,}|[^\S \n]")

_Span = tuple[int, int]
_Finder = Callable[[str], Iterable[_Span]]


@dataclasses.dataclass(frozen=True)
class Item:
    """One row of the matrix.

    Attributes:
        id: Unique word; "format:<name>" for a built-in format that nobody registered.
        name: Unique name for people.
        matrix: The cells that the file gives.
        replacement: The text that takes the place of a blocked hit.
        finder: Gives the spans of the item in a text, before `allow` is applied.
        fields: The entry of the file as it is written there.
    """

    id: str
    name: str
    matrix: Mapping[str, str]
    replacement: str
    finder: _Finder
    fields: Mapping[str, Any]


@dataclasses.dataclass(frozen=True)
class Hit:
    """A place in a text that belongs to an item: text[start:end]."""

    item: Item
    start: int
    end: int


@dataclasses.dataclass(frozen=True)
class Policy:
    """A valid matrix.

    Attributes:
        items: The registered items in file order.
        unregistered_formats: Items for the built-in formats that warn although nobody registered them.
        allow: Entries {value, reason}; a hit inside such a phrase is no hit.
    """

    items: tuple[Item, ...]
    unregistered_formats: tuple[Item, ...]
    allow: tuple[Mapping[str, str], ...]


# --- Built-in formats ----------------------------------------------------------------------------

# Korean particles follow a value without a space, so the edges below are ASCII classes and not \b.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9])")
_KR_PHONE = re.compile(r"(?:(?<!\d)0|\+82[ .-]?0?)1[016789][ .-]?\d{3,4}[ .-]?\d{4}(?!\d)")
_KR_RRN = re.compile(r"(?<!\d)\d{6}-[1-4]\d{6}(?!\d)")
# The digits after a decimal point, as in the sizes of a drawing, are no card number.
_CARD = re.compile(r"(?<!\d)(?<!\d\.)\d(?:[ -]?\d){12,18}(?!\d)(?!\.\d)")
# A path and an address can hold Hangul, so only a known particle after ASCII is no part of them.
_PARTICLE = (
    r"(?<=[A-Za-z0-9/_-])(?:은|는|이|가|을|를|의|와|과|도|만|에|에서|에는|에도|에서는|에서도|으?로|으?로는|으?로부터"
    r"|까지|부터|마다|보다|처럼|에게|이나|이며|이고|이다|다|입니다|이라|이라고|이라는|인|인데|이었다|였다)"
)
_URL = re.compile(rf"""https?://[^\s<>)"'`\]|]+?(?=(?:{_PARTICLE})?[.,;:!?]*(?:[\s<>)"'`\]|]|\Z))""")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_IPV6 = re.compile(r"(?<![A-Za-z0-9:.])(?=[A-Fa-f0-9]*:[A-Fa-f0-9]*:)[A-Fa-f0-9:]{3,39}(?![A-Za-z0-9:])")
_MAC = re.compile(r"(?<![A-Fa-f0-9:-])(?:[A-Fa-f0-9]{2}[:-]){5}[A-Fa-f0-9]{2}(?![:-]?[A-Fa-f0-9])")
_LOCAL_PATH = re.compile(
    r"""(?:(?<![A-Za-z])[A-Za-z]:|/mnt/[A-Za-z])?
        (?:/(?:home|Users)/|\\{1,2}(?i:users|home)\\{1,2})
        [^\s`"'<>()\[\]{},;:|]+?(?<!\.)(?=(?:"""
    + _PARTICLE
    + r""")?\.*(?:[\s`"'<>()\[\]{},;:|]|\Z))""",
    re.VERBOSE,
)
_SECRET_KEYWORD = r"(?:pass(?:word|wd|phrase)|pwd|secret(?:[_-]?(?:access[_-]?)?key)?|token|(?:api|access|private)[_-]?key)"
_SECRETS = (
    # A private key: the whole block, or its first line when the end is missing.
    re.compile(
        r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
        r"(?:(?:(?!-----BEGIN ).)*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----)?",
        re.DOTALL,
    ),
    # Tokens with a well-known prefix: GitHub, GitLab, AWS, Slack, Google, Hugging Face, npm, OpenAI, Anthropic.
    re.compile(
        r"(?<![A-Za-z0-9])(?:gh[opsur]_[A-Za-z0-9]{36,}|github_pat_\w{22,}|glpat-[\w-]{20,}"
        r"|(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])|xox[a-z]-[\w-]{10,}|AIza[\w-]{35}|hf_[A-Za-z0-9]{30,}"
        r"|npm_[A-Za-z0-9]{36}|sk-(?=[\w-]*\d)[\w-]{20,})",
        re.ASCII,
    ),
    # password=…, "api_key": "…". References such as ${NAME}, <name> and *** are no secrets, and after
    # a colon an unquoted value needs a digit, or every "password: required" would be one.
    re.compile(
        rf"""(?:(["'])[\w-]{{0,40}}{_SECRET_KEYWORD}\1|{_SECRET_KEYWORD})
             \s*(?:=(?!=)|:=?(?=\s*(?:["']|[!-~]*\d)))\s*
             (?!["']?(?:(?-i:\$[{{(A-Z_])|<|\{{|\*{{3}}))
             (?:"[^"\n]{{4,}}"|'[^'\n]{{4,}}'|(?!["'])[!#-&(-;=?-_a-{{}}~]{{4,}}(?<![.,;:)\]}}]))""",
        re.VERBOSE | re.IGNORECASE | re.ASCII,
    ),
)


def _line_finder(pattern: str) -> _Finder:
    """Finds a pattern in a text and in each of its lines alone, so that "^", "$", "\\A" and "\\Z" fit a line.

    The space around a line is no part of it.
    """
    in_text = _regex_finder(re.compile(pattern, re.MULTILINE))
    in_line = _regex_finder(re.compile(pattern))

    def find_spans(text: str) -> Iterator[_Span]:
        yield from in_text(text)
        for line in re.finditer(r"\S(?:[^\n]*\S)?", text):
            for start, end in in_line(line.group()):
                yield line.start() + start, line.start() + end

    return find_spans


def _regex_finder(*patterns: re.Pattern[str]) -> _Finder:
    def find_spans(text: str) -> Iterator[_Span]:
        for pattern in patterns:
            for match in pattern.finditer(text):
                if match.group():
                    yield match.span()

    return find_spans


def _find_cards(text: str) -> Iterator[_Span]:
    """Yields the numbers of card length whose check digit (Luhn) is right."""
    for match in _CARD.finditer(text):
        digits = [int(char) for char in reversed(match.group()) if char.isdigit()]
        doubled = [sum(divmod(2 * digit, 10)) for digit in digits[1::2]]
        if (sum(digits[::2]) + sum(doubled)) % 10 == 0:
            yield match.span()


def _find_ips(text: str) -> Iterator[_Span]:
    for pattern in (_IPV4, _IPV6):
        for match in pattern.finditer(text):
            try:
                ipaddress.ip_address(match.group())
            except ValueError:
                continue
            yield match.span()


@dataclasses.dataclass(frozen=True)
class _Format:
    label: str
    finder: _Finder
    warned: bool = True  # Found although no item registers it.


FORMATS: Mapping[str, _Format] = {
    "email": _Format("이메일", _regex_finder(_EMAIL)),
    "kr_phone": _Format("국내 휴대전화", _regex_finder(_KR_PHONE)),
    "kr_rrn": _Format("주민등록번호", _regex_finder(_KR_RRN)),
    "credit_card": _Format("카드번호", _find_cards),
    "local_path": _Format("로컬 홈 경로", _regex_finder(_LOCAL_PATH)),
    "secret": _Format("비밀값", _regex_finder(*_SECRETS)),
    "url": _Format("URL", _regex_finder(_URL), warned=False),
    "ip": _Format("IP 주소", _find_ips, warned=False),
    "mac_address": _Format("MAC 주소", _regex_finder(_MAC), warned=False),
}


# --- Texts as a search reads them ----------------------------------------------------------------


def is_invisible(char: str) -> bool:
    """Returns whether a character shows nothing and takes no space, such as a zero-width space or a BOM."""
    return unicodedata.category(char) == "Cf"


def one_gap(spaces: str) -> str:
    """Returns a line break for a gap that holds one, a space for one space of any kind, and else a tab."""
    if spaces.splitlines() != [spaces]:
        return "\n"
    return " " if len(spaces) == 1 and unicodedata.category(spaces) == "Zs" else "\t"


def as_read(text: str) -> str:
    """Drops invisible characters, makes one character of each gap and composes letters (NFC)."""
    visible = "".join(char for char in text if not is_invisible(char))
    return unicodedata.normalize("NFC", GAPS.sub(lambda match: one_gap(match.group()), visible))


def as_phrase(text: str) -> str:
    """Returns a registered phrase as a document is read: with one plain space for each gap and none around it."""
    return " ".join(as_read(text).split())


# --- Using a matrix ------------------------------------------------------------------------------


def action(item: Item, classification: str) -> str:
    """Returns "allow", "warn" or "block" for an item in a document of this classification."""
    if classification not in CLASSIFICATIONS:
        raise ValueError(f"Unknown classification {classification!r}; available: {list(CLASSIFICATIONS)}")
    if classification == "internal":
        return "allow"
    return item.matrix.get(classification, DEFAULT_ACTION)


def find(policy: Policy, text: str) -> list[Hit]:
    """Finds every item in plain text that is as `as_read` gives it.

    Hits of one item never overlap each other, but hits of two items may.

    Returns:
        The hits in text order, without those inside an `allow` phrase.
    """
    allowed = allowed_spans(policy, text)
    hits: list[Hit] = []
    for item in (*policy.items, *policy.unregistered_formats):
        spans = [
            (start, end)
            for start, end in item.finder(text)
            if not any(first <= start and end <= last for first, last in allowed)
        ]
        hits += [Hit(item, start, end) for start, end in _merged(spans)]
    return sorted(hits, key=lambda hit: (hit.start, hit.end))


def allowed_spans(policy: Policy, text: str) -> list[_Span]:
    """Returns where the `allow` phrases stand in plain text that is as `as_read` gives it."""
    return list(_phrase_finder([entry["value"] for entry in policy.allow])(text))


def _phrase_finder(phrases: Sequence[str]) -> _Finder:
    return _regex_finder(*(re.compile(re.escape(as_phrase(phrase))) for phrase in phrases))


def phrase_item(item_id: str, phrase: str, replacement: str) -> Item:
    """Returns an item that no file registers."""
    return Item(item_id, item_id, {}, replacement, _phrase_finder([phrase]), {"values": [phrase]})


def _merged(spans: Iterable[_Span]) -> list[_Span]:
    """Joins spans that overlap, so that one place is replaced once."""
    merged: list[_Span] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


# --- Reading and checking the file ---------------------------------------------------------------


def load_policy(path: Path) -> Policy:
    """Reads and checks a matrix.

    Returns:
        The matrix; without a file, one that registers nothing.

    Raises:
        ValueError: The file breaks a rule. The message names the file and the item.
    """
    return _load(path)[1]


def _load(path: Path) -> tuple[dict[str, Any], Policy]:
    """Returns the content of the file and the matrix it gives."""
    if not path.exists():
        data: Any = {"schema_version": 2, "items": [], "allow": []}
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"{path}: not a JSON file in UTF-8 ({exc})") from exc
    return data, _checked(data, path)


def _checked(data: Any, path: Path) -> Policy:
    try:
        return _parse(data)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _parse(data: Any) -> Policy:
    if not isinstance(data, dict):
        raise ValueError("the file must hold one JSON object")
    version = data.get("schema_version")
    if version == 1:
        raise ValueError(
            "schema_version 1 is no longer read. Write a version 2 file: each entry of 'rules' becomes an entry of "
            "'items', its 'strategy' becomes the 'matrix' of confidential and external (allow, warn, block), and "
            "'global_allowlist' becomes 'allow'. See culture/templates/pii_policy.example.json"
        )
    if version != 2:
        raise ValueError(f"schema_version must be 2, got {version!r}")
    _refuse_unknown_keys(data, _FILE_KEYS, "the file")
    if not isinstance(data.get("items"), list):
        raise ValueError("'items' must be a list")

    allow = _parse_allow(data.get("allow", []))
    items = tuple(_parse_item(entry, f"items[{index}]") for index, entry in enumerate(data["items"]))
    for key, texts in (("id", [item.id for item in items]), ("name", [item.name for item in items])):
        repeated = sorted({text for text in texts if texts.count(text) > 1})
        if repeated:
            raise ValueError(f"two items have the same {key}: {repeated}")

    registered = {item.fields.get("format") for item in items}
    unregistered = tuple(
        Item(f"format:{name}", known.label, {}, DEFAULT_REPLACEMENT, known.finder, {"format": name})
        for name, known in FORMATS.items()
        if known.warned and name not in registered
    )
    policy = Policy(items, unregistered, allow)
    _refuse_blocked_replacements(policy)
    return policy


def _refuse_unknown_keys(entry: Mapping[str, Any], known: Sequence[str], where: str) -> None:
    unknown = [key for key in entry if key not in known]
    if unknown:
        raise ValueError(f"{where} has unknown keys {unknown}; known: {list(known)}")


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_allow(allow: Any) -> tuple[Mapping[str, str], ...]:
    if not isinstance(allow, list):
        raise ValueError("'allow' must be a list")
    for index, entry in enumerate(allow):
        where = f"allow[{index}]"
        if not isinstance(entry, dict) or not (_is_text(entry.get("value")) and _is_text(entry.get("reason"))):
            raise ValueError(f"{where} must be an object with the texts 'value' and 'reason'")
        _refuse_invisible([entry["value"]], f"{where}: 'value'")
        _refuse_unknown_keys(entry, ("value", "reason"), where)
    return tuple(allow)


def _parse_item(entry: Any, position: str) -> Item:
    if not isinstance(entry, dict):
        raise ValueError(f"{position} must be an object")
    where = f"item {entry['id']!r}" if _is_text(entry.get("id")) else position
    _refuse_unknown_keys(entry, _ITEM_KEYS, where)
    for key in ("id", "name", "reason", "registered"):
        if not _is_text(entry.get(key)):
            raise ValueError(f"{where}: {key!r} must be a text that is not empty")
    if not _ID.fullmatch(entry["id"]):
        raise ValueError(f"{where}: 'id' must be one word of letters, digits, '_', '-' and '.'")
    if not _is_date(entry["registered"]):
        raise ValueError(f"{where}: 'registered' must be a date YYYY-MM-DD")

    matrix = entry.get("matrix", {})
    _check_matrix(matrix, where)
    replacement = entry.get("replacement", DEFAULT_REPLACEMENT)
    # A replacement also goes into inline code and into one-line fields.
    if not _is_text(replacement) or "`" in replacement or replacement.splitlines() != [replacement]:
        raise ValueError(f"{where}: 'replacement' must be one line of text without a backtick")
    return Item(entry["id"], entry["name"], matrix, replacement, _item_finder(entry, where), entry)


def _is_date(text: str) -> bool:
    try:
        return datetime.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def _check_matrix(matrix: Any, where: str) -> None:
    if not isinstance(matrix, dict):
        raise ValueError(f"{where}: 'matrix' must be an object")
    if "internal" in matrix:
        raise ValueError(f"{where}: 'matrix' must not have 'internal'; an internal document allows everything")
    _refuse_unknown_keys(matrix, _CELLS, f"{where}: 'matrix'")
    for cell, value in matrix.items():
        if value not in ACTIONS:
            raise ValueError(f"{where}: matrix cell {cell!r} must be one of {list(ACTIONS)}, got {value!r}")


def _item_finder(entry: Mapping[str, Any], where: str) -> _Finder:
    ways = [way for way in _WAYS if way in entry]
    if len(ways) != 1:
        raise ValueError(f"{where}: exactly one of 'values', 'format' and 'pattern' is needed, got {ways}")
    if ways == ["pattern"]:
        return _pattern_finder(entry, where)
    examples = [key for key in _EXAMPLES if key in entry]
    if examples:
        raise ValueError(f"{where}: {examples} belong to a 'pattern'")
    if ways == ["format"]:
        name = entry["format"]
        if not isinstance(name, str) or name not in FORMATS:
            raise ValueError(f"{where}: unknown format {name!r}; available: {list(FORMATS)}")
        return FORMATS[name].finder

    values = _text_list(entry, "values", where)
    _refuse_invisible(values, f"{where}: 'values'")
    if any(_has_span(FORMATS["secret"].finder, as_phrase(value)) for value in values):
        raise ValueError(
            f"{where}: 'values' holds a secret. Do not write secrets into this file; "
            'use "format": "secret" (--format secret), which finds them by their form'
        )
    return _phrase_finder(values)


def _refuse_invisible(phrases: Iterable[str], where: str) -> None:
    if not all(map(as_phrase, phrases)):
        raise ValueError(f"{where} holds a phrase without a visible character")


def _pattern_finder(entry: Mapping[str, Any], where: str) -> _Finder:
    if not _is_text(entry["pattern"]):
        raise ValueError(f"{where}: 'pattern' must be a text that is not empty")
    try:
        finder = _line_finder(entry["pattern"])
    except re.error as exc:
        raise ValueError(f"{where}: 'pattern' is no regular expression ({exc})") from exc
    for key, expected in (("must_hit", True), ("must_pass", False)):
        for index, example in enumerate(_text_list(entry, key, where)):
            if _has_span(finder, as_read(example)) != expected:
                verb = "does not find" if expected else "finds"
                raise ValueError(f"{where}: 'pattern' {verb} its example {key}[{index}]")
    return finder


def _text_list(entry: Mapping[str, Any], key: str, where: str) -> list[str]:
    texts = entry.get(key)
    if not isinstance(texts, list) or not texts or not all(map(_is_text, texts)):
        raise ValueError(f"{where}: {key!r} must be a list of texts that are not empty")
    return texts


def _has_span(finder: _Finder, text: str) -> bool:
    return any(True for _ in finder(text))


def _refuse_blocked_replacements(policy: Policy) -> None:
    """Refuses a replacement that would be blocked itself in a document it is written into."""
    for item in policy.items:
        hits = find(policy, as_phrase(item.replacement))
        for classification in CLASSIFICATIONS:
            if action(item, classification) != "block":
                continue
            blocking = sorted({hit.item.id for hit in hits if action(hit.item, classification) == "block"})
            if blocking:
                raise ValueError(
                    f"item {item.id!r}: its replacement is blocked in {classification} documents by {blocking}"
                )


# --- Commands ------------------------------------------------------------------------------------


def show(path: Path) -> dict[str, Any]:
    """Returns the whole matrix with every cell filled in, also as a Markdown table."""
    policy = load_policy(path)
    return {
        "path": str(path.resolve()),
        "exists": path.exists(),
        "items": [_described(item) for item in policy.items],
        "unregistered_formats": [
            {"format": item.fields["format"], "matrix": _full_matrix(item)} for item in policy.unregistered_formats
        ],
        "allow": list(policy.allow),
        "table": _table((*policy.items, *policy.unregistered_formats)),
    }


def add_item(path: Path, changes: Mapping[str, Any]) -> dict[str, Any]:
    """Registers an item, or changes the item that has the same name.

    Args:
        path: The matrix. It is created when it does not exist.
        changes: The fields of the item that are given, always with `name`. For an item that exists, the
            other fields and matrix cells stay, but a new way to find it takes the place of the old one.

    Raises:
        ValueError: The result would break a rule. Nothing is written.
    """
    data, _ = _load(path)
    entries = data["items"]
    index = next((i for i, entry in enumerate(entries) if entry["name"] == changes["name"]), None)
    if index is None:
        index = len(entries)
        old = {"id": _new_id(entries), "registered": datetime.date.today().isoformat()}
        entries.append(old)
        result = "added"
    else:
        old = entries[index]
        result = "updated"
    entries[index] = _changed(old, changes)
    return _written(path, data, result, _checked(data, path).items[index])


def remove_item(path: Path, item_id: str) -> dict[str, Any]:
    """Takes an item out of the matrix.

    Raises:
        ValueError: No item has this id. Nothing is written.
    """
    data, policy = _load(path)
    item = next((item for item in policy.items if item.id == item_id), None)
    if item is None:
        raise ValueError(f"{path}: no item {item_id!r}; registered: {[item.id for item in policy.items]}")
    data["items"].remove(item.fields)
    return _written(path, data, "removed", item)


def _new_id(entries: Sequence[Mapping[str, Any]]) -> str:
    used = {entry["id"] for entry in entries}
    number = len(entries) + 1
    while f"item-{number:03d}" in used:
        number += 1
    return f"item-{number:03d}"


def _changed(old: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    entry = {**old, **changes}
    if "matrix" in changes:
        entry["matrix"] = {**old.get("matrix", {}), **changes["matrix"]}
    if any(way in changes for way in _WAYS):
        dropped = [way for way in _WAYS if way not in changes]
        if "pattern" in dropped:
            dropped += [key for key in _EXAMPLES if key not in changes]
        entry = {key: value for key, value in entry.items() if key not in dropped}
    return {key: entry[key] for key in _ITEM_KEYS if key in entry}


def _written(path: Path, data: Mapping[str, Any], result: str, item: Item) -> dict[str, Any]:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"result": result, "path": str(path.resolve()), "item": _described(item)}


def _full_matrix(item: Item) -> dict[str, str]:
    return {classification: action(item, classification) for classification in CLASSIFICATIONS}


def _described(item: Item) -> dict[str, Any]:
    return {
        **item.fields,
        "matrix": _full_matrix(item),
        "defaulted": [cell for cell in _CELLS if cell not in item.matrix],
        "replacement": item.replacement,
    }


def _table(items: Iterable[Item]) -> str:
    rows = [_TABLE_HEAD, ("---",) * len(_TABLE_HEAD)]
    for item in items:
        cells = [
            _ACTION_LABELS[action(item, classification)]
            + ("(기본값)" if classification in _CELLS and classification not in item.matrix else "")
            for classification in CLASSIFICATIONS
        ]
        texts = (item.name, item.id, _way_label(item.fields), *cells, item.replacement)
        rows.append(tuple(map(_table_cell, texts)))
    return "\n".join(f"| {' | '.join(row)} |" for row in rows)


def _way_label(fields: Mapping[str, Any]) -> str:
    if "values" in fields:
        return f"구문: {', '.join(fields['values'])}"
    if "format" in fields:
        return f"형식: {fields['format']}"
    return f"정규식: {fields['pattern']}"


def _table_cell(text: str) -> str:
    """Escapes what Markdown would not show as it is."""
    return re.sub(r"([\\`*_\[\]<>|~])", r"\\\1", " ".join(text.split()))
