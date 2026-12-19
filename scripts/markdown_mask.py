"""Protect non-prose Markdown report blocks during Korean prose polishing."""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class MaskStore:
    items: dict[str, str] = field(default_factory=dict)
    kinds: dict[str, str] = field(default_factory=dict)
    counter: int = 0

    def put(self, original: str, kind: str) -> str:
        token = f"⟪RFM_MASK_{self.counter:04d}⟫"
        self.counter += 1
        self.items[token] = original
        self.kinds[token] = kind
        return token


_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---\r?\n?", re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})([^\n]*)$")
_LANDSCAPE_OPEN_RE = re.compile(r"^[ \t]*:{3,}[ \t]*\{[^}]*\.kami-landscape[^}]*\}[ \t]*$")
_DIV_CLOSE_RE = re.compile(r"^[ \t]*:{3,}[ \t]*$")
_TABLE_LINE_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_DISPLAY_MATH_RE = re.compile(r"\$\$.*?\$\$", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_INLINE_MATH_RE = re.compile(r"(?<!\\)\$(?!\$)(?=\S)([^$\n]+?)(?<=\S)(?<!\\)\$")
_MD_LINK_RE = re.compile(r"(!?\[[^\]\n]*\])\(([^)\n]+)\)")


DEFAULT_PROTECT_BLOCKS = frozenset({
    "yaml_frontmatter",
    "fenced_code",
    "kami_visual",
    "kami_landscape",
    "markdown_table",
    "latex_math",
    "inline_code",
    "markdown_links",
})


def _mask_line_blocks(text: str, store: MaskStore, active: frozenset[str]) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]

        # 1) Fenced code / kami-visual / mermaid / pseudocode blocks
        m_fence = _FENCE_OPEN_RE.match(line.rstrip("\r\n"))
        if m_fence:
            fence_char = m_fence.group(2)[0]
            fence_len = len(m_fence.group(2))
            info = m_fence.group(3).strip().lower()
            kind = "kami_visual" if "kami-visual" in info else "fenced_code"
            buf = [line]
            idx += 1
            close_re = re.compile(rf"^[ \t]*{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            while idx < total:
                buf.append(lines[idx])
                if close_re.match(lines[idx].rstrip("\r\n")):
                    idx += 1
                    break
                idx += 1
            raw_block = "".join(buf)
            if kind in active:
                out.append(store.put(raw_block, kind) + "\n")
            else:
                out.append(raw_block)
            continue

        # 2) .kami-landscape fenced div blocks (depth-aware for nested divs)
        if "kami_landscape" in active and _LANDSCAPE_OPEN_RE.match(line.rstrip("\r\n")):
            buf = [line]
            idx += 1
            depth = 1
            while idx < total and depth > 0:
                cur = lines[idx]
                buf.append(cur)
                stripped = cur.rstrip("\r\n")
                if re.match(r"^[ \t]*:{3,}[ \t]*\S", stripped):
                    depth += 1
                elif _DIV_CLOSE_RE.match(stripped):
                    depth -= 1
                idx += 1
            out.append(store.put("".join(buf), "kami_landscape") + "\n")
            continue

        # 3) Markdown pipe tables (2+ consecutive pipe rows)
        if "markdown_table" in active and _TABLE_LINE_RE.match(line.rstrip("\r\n")):
            j = idx
            while j < total and _TABLE_LINE_RE.match(lines[j].rstrip("\r\n")):
                j += 1
            if j - idx >= 2:
                out.append(store.put("".join(lines[idx:j]), "markdown_table") + "\n")
                idx = j
                continue

        out.append(line)
        idx += 1

    return "".join(out)


def mask_markdown(text: str, protect_blocks: list[str] | None = None) -> tuple[str, MaskStore]:
    """Mask structural Markdown blocks configured in protect_blocks while preserving prose."""
    active = DEFAULT_PROTECT_BLOCKS if protect_blocks is None else frozenset(protect_blocks)
    store = MaskStore()
    working = text

    if "yaml_frontmatter" in active:
        m_fm = _FRONTMATTER_RE.match(working)
        if m_fm:
            token = store.put(m_fm.group(0), "yaml_frontmatter")
            working = token + "\n" + working[m_fm.end():]

    working = _mask_line_blocks(working, store, active)

    if "latex_math" in active:
        working = _DISPLAY_MATH_RE.sub(lambda m: store.put(m.group(0), "latex_math_display"), working)

    if "inline_code" in active:
        working = _INLINE_CODE_RE.sub(lambda m: store.put(m.group(0), "inline_code"), working)

    if "latex_math" in active:
        working = _INLINE_MATH_RE.sub(lambda m: store.put(m.group(0), "latex_math_inline"), working)

    if "markdown_links" in active:
        def _mask_link(m: re.Match[str]) -> str:
            url_token = store.put(m.group(2), "markdown_link_url")
            return f"{m.group(1)}({url_token})"

        working = _MD_LINK_RE.sub(_mask_link, working)

    return working, store


def unmask_markdown(text: str, store: MaskStore) -> tuple[str, list[str]]:
    """Restore masked blocks in reverse order and return any missing mask tokens."""
    restored = text
    missing: list[str] = []
    # Restore in reverse creation order so nested tokens unwrap cleanly
    for token in reversed(list(store.items.keys())):
        if token not in restored:
            missing.append(token)
            continue
        original = store.items[token]
        if store.kinds[token] in ("yaml_frontmatter", "fenced_code", "kami_visual", "kami_landscape", "markdown_table"):
            if (token + "\n") in restored:
                restored = restored.replace(token + "\n", original, 1)
            else:
                restored = restored.replace(token, original, 1)
        else:
            restored = restored.replace(token, original, 1)
    return restored, missing
