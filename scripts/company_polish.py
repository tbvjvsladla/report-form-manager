"""Company polishing rules (Culture Layer): sentence functions a company wants removed, on top of im-not-ai.

Rules live in culture/local/<slug>/company_polish_rules.json. A culture without the file behaves as before.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+")
_BLOCK_START = re.compile(r"^[ \t]*(#{1,6}[ \t]|[-*+][ \t]|\d+[.)][ \t]|:{3,}|\||⟪RFM_MASK_\d{4}⟫[ \t]*$)")
_LEAD = re.compile(r"^[ \t>]*(?:[-*+][ \t]+|\d+[.)][ \t]+)?")
_LABEL_ONLY = re.compile(r"^\**[^.!?*]{0,20}[::]\**$")
_SKIP = re.compile(r"\A---\r?\n.*?\r?\n---\r?\n?|^[ \t]*(`{3,}|~{3,}).*?^[ \t]*\1[ \t]*$|<!--.*?-->", re.S | re.M)
_FRONT = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.S)
_FRONT_TITLE = re.compile(r"^(?:title|subtitle):[ \t]*(.+)$", re.M)
_INLINE_CODE = re.compile(r"`[^`\n]+`")
_KEYS = ("id", "name", "pattern", "fix", "must_hit", "must_pass")


def load_rules(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1 or not isinstance(data.get("rules"), list):
        raise ValueError(f"Invalid company polish rules: {path}")
    for rule in data["rules"]:
        missing = [k for k in _KEYS if k not in rule]
        if missing or rule.get("scope", "sentence") not in ("sentence", "title"):
            raise ValueError(f"Invalid company polish rule {rule.get('id')!r}: missing={missing} scope={rule.get('scope')!r}")
        if rule.get("action", "delete") not in ("delete", "rewrite"):
            raise ValueError(f"Invalid company polish rule {rule['id']!r}: action={rule['action']!r}")
        rule["_re"] = re.compile(rule["pattern"])
        rule["_not"] = re.compile(rule["unless"]) if rule.get("unless") else None
    for item in data.get("allow", []):
        if not item.get("text") or not item.get("reason"):
            raise ValueError("Company polish 'allow' items need both text and reason")
    return data


def _units(text: str) -> list[list[str]]:
    """Blocks of sentences. Soft-wrapped prose lines are joined; headings and list items stay separate."""
    blocks: list[list[str]] = []
    prose = False
    for line in text.splitlines():
        if not line.strip():
            prose = False
            continue
        if prose and not _BLOCK_START.match(line):
            blocks[-1][0] += " " + line.strip().lstrip("> ")
        else:
            blocks.append([line.rstrip()])
            prose = not _HEADING.match(line) and not line.lstrip().startswith("|")
    return [_sentences(b[0]) for b in blocks]


def _sentences(line: str) -> list[str]:
    if _HEADING.match(line) or line.lstrip().startswith("|"):
        return [line]
    lead = _LEAD.match(line).group(0)
    parts = re.split(r"(?<=[.!?。])\s+", line[len(lead):])
    return [lead + parts[0], *parts[1:]]


def _match(rules: dict[str, Any], sentence: str, block: list[str]) -> list[tuple[dict[str, Any], str]]:
    if any(a["text"] in sentence for a in rules.get("allow", [])):
        return []
    sentence = _INLINE_CODE.sub("`…`", sentence)  # paths and identifiers are not prose
    is_title = bool(_HEADING.match(block[0])) or (len(block) == 1 and len(sentence) <= 60 and not re.search(r"[.!?。]\**$", sentence))
    out = []
    for rule in rules["rules"]:
        if rule.get("scope") == "title" and not is_title:
            continue
        m = rule["_re"].search(sentence)
        if m and not (rule["_not"] and rule["_not"].search(sentence)):
            out.append((rule, m.group(0)))
    return out


def find_hits(text: str, rules: dict[str, Any]) -> list[dict[str, Any]]:
    hits = []
    front = _FRONT.match(text)
    titles = [[t.strip().strip("\"'")] for t in _FRONT_TITLE.findall(front.group(1))] if front else []
    for block in titles + _units(_SKIP.sub("\n", text)):
        for sentence in block:
            for rule, matched in _match(rules, sentence, block):
                hits.append({"id": rule["id"], "name": rule["name"], "match": matched, "sentence": sentence.strip()[:240], "fix": rule["fix"]})
    return hits


def drop_hits(masked: str, rules: dict[str, Any]) -> str:
    """The same text without the matched sentences; preservation gates use it as the floor of what must survive."""
    rules = {**rules, "rules": [r for r in rules["rules"] if r.get("action") != "rewrite"]}
    parts = re.split(r"(\r?\n\r?\n)", masked)
    for i in range(0, len(parts), 2):
        blocks = _units(parts[i])
        if not any(_match(rules, s, b) for b in blocks for s in b):
            continue
        kept = []
        for block in blocks:
            rest = [s for s in block if not _match(rules, s, block)]
            body = " ".join(rest)
            stripped = _LEAD.sub("", body).strip()
            if len(rest) == len(block) or (stripped and not _LABEL_ONLY.match(stripped)):
                kept.append(body)
        parts[i] = "\n".join(kept)
    return "".join(parts)


def brief_section(rules: dict[str, Any], hits: list[dict[str, Any]]) -> list[str]:
    lines = ["", f"## 회사 윤문 — {rules.get('title', '회사 규칙')}", rules.get("instruction", "").strip(), "",
             "아래 문장의 삭제 · 수정은 위 「필수 보존」 규칙보다 앞선다. 「단어만」 규칙은 단어를 바꾸고 문장과 수치는 남긴다. 그 밖의 문장과 수치는 그대로 보존한다.",
             "문서 제목(frontmatter)과 표 안의 표현은 윤문본이 아니라 원고에서 직접 고친다.", "",
             "| 규칙 | 막는 표현 | 고치는 법 |", "|---|---|---|"]
    lines += [f"| {r['id']}{'(단어만)' if r.get('action') == 'rewrite' else ''} | {r['name']} — 예: 「{r['must_hit'][0]}」 | {r['fix']} |" for r in rules["rules"]]
    lines += ["", f"### 이 원고에서 걸린 문장: {len(hits)}건"]
    lines += [f"- **{h['id']} {h['name']}**: 「{h['sentence']}」 → {h['fix']}" for h in hits]
    return lines


def selftest(rules: dict[str, Any]) -> list[str]:
    bad = []
    for rule in rules["rules"]:
        for s in rule["must_hit"]:
            if rule["id"] not in {h["id"] for h in find_hits(s, rules)}:
                bad.append(f"{rule['id']} missed: {s}")
        for s in rule["must_pass"]:
            if find_hits(s, rules):
                bad.append(f"{rule['id']} false hit: {s}")
    return bad


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: company_polish.py <company_polish_rules.json>")
    loaded = load_rules(Path(sys.argv[1]))
    failures = selftest(loaded)
    print("\n".join(failures) if failures else f"COMPANY_POLISH OK rules={len(loaded['rules'])} examples={sum(len(r['must_hit']) + len(r['must_pass']) for r in loaded['rules'])}")
    sys.exit(1 if failures else 0)
