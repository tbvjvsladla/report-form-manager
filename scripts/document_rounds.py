"""The life of one document: `build` renders and checks rounds, `finalize` makes a package of one.

    PROJECT/temp/rfm-work/<manuscript name>/<number>/
      report.html ...           what kami-ko writes
      facts.json                the source data the document was compared with
      rfm/original.md           the manuscript before polishing
      rfm/polish_report.json
      rfm/form.json             the checked form plus {classification, mark_confidential, document_values};
                                without a company {id: null, layer: "L0", outputs}
      rfm/form-spec.json        only with a company
      rfm/sources.json          where the manuscript and the original were read
      rfm/manuscript.md         the polished manuscript, when a writer made another one from it
      rfm/context.json          what the writer (L3) or composer (L4) of the form was given
      rfm/written/              what it wrote
      rfm/pii_report.json       only with a company: what was replaced, and what is still private in the files
      rfm/given/                only when the PII matrix blocks something: the sources for the writer or
                                composer, with stand-ins for the replacements
      rfm/replaced/             only then: the sources that kami-ko renders, with the replacements
      rfm/export_check.json     and what else export_check.py leaves

    PROJECT/Generation_docs/kami-ko_<time>_<title>/    a copy of the last round

A finished file shows a drawing as shapes or pixels, so its words are checked in assets/<name>.svg.

Only the files in `distributable` of the PII report may leave the company. The others hold the original wording.

pii_report.json, which `build` and `finalize` also return as `pii`, holds {classification, policy, replaced,
not_replaced, warnings, not_inspected, distributable}. An internal document has `policy` null and no findings,
because its matrix is not read. No finding stops a document.

A writer and a composer are run as `python3 FILE CONTEXT.json FOLDER`. CONTEXT.json holds {schema_version,
manuscript, facts, form, classification, values, form_spec}. A writer leaves source.md in the folder, with
facts.json if the facts change with it and the files source.md refers to. A composer leaves spec.json for
`kami-ko compose`.
"""
from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import company_forms
import export_check
import form_overlay
import kami_ko
import pii_policy
import pii_replace
import pii_scan

_WORK_FOLDER = "temp/rfm-work"
# Files that must open, whatever their names hold.
_SPEC_PATHS = ("logo_path", "extra_css_path")
_FRONT_MATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.DOTALL)


@dataclasses.dataclass(frozen=True)
class Sources:
    """The files one round is made from; facts.json lies beside the manuscript.

    Attributes:
        manuscript: The polished Markdown.
        original: The Markdown before polishing.
        polish_report: The report of `rfm.py polish`.
    """

    manuscript: Path
    original: Path
    polish_report: Path

    @property
    def facts(self) -> Path:
        return self.manuscript.with_name("facts.json")


@dataclasses.dataclass(frozen=True)
class FormChoice:
    """How one document is dressed.

    Attributes:
        form: The checked form.json, or what stands for it without a company.
        document: What was chosen for this document: {classification, mark_confidential, document_values}.
        spec: The kami-ko form-spec, or None without a company.
        folder: The folder of the form, or None without a company.
        matrix: The PII matrix of the company, which need not exist, or None without a company.
    """

    form: dict[str, Any]
    document: dict[str, Any] = dataclasses.field(default_factory=dict)
    spec: dict[str, Any] | None = None
    folder: Path | None = None
    matrix: Path | None = None

    @property
    def program(self) -> str | None:
        """What the form has to make the document from the manuscript: "writer", "composer" or None."""
        return next((role for role in ("composer", "writer") if role in self.form), None)


def without_company() -> FormChoice:
    """Return the choice of a document that is only polished."""
    return FormChoice({"id": None, "layer": "L0", "outputs": ["html", "pdf", "docx"]})


def choose_form(
    company_dir: Path, form_id: str, *, classification: str, mark_confidential: bool, values: Mapping[str, str]
) -> FormChoice:
    """Check a form of the company and the values of this document.

    Raises:
        ValueError: The form, the values or the classification cannot be applied as given.
        FileNotFoundError: A file the profile or form names is missing.
    """
    spec = form_overlay.build_form_spec(
        company_dir, form_id, classification=classification, mark_confidential=mark_confidential, values=values
    )
    document = {
        "classification": classification,
        "mark_confidential": mark_confidential,
        "document_values": dict(values),
    }
    form = company_forms.load_form(company_dir, form_id)
    return FormChoice(form, document, spec, company_dir / "forms" / form_id, company_dir / "pii_policy.json")


# Build


def build_round(
    project: Path, sources: Sources, choice: FormChoice, export_tools: Mapping[str, Any]
) -> dict[str, Any]:
    """Render a new round and run the draft export check on it.

    Args:
        project: Root of the calling project.
        sources: The files to build from.
        choice: Result of choose_form or without_company.
        export_tools: `export_tools` of the user config.

    Returns:
        {ok, round, check, pii}; round is relative to the project, and pii is null without a company.

    Raises:
        FileNotFoundError: A source or a program is missing.
        ValueError: The PII matrix breaks a rule, the form refuses the manuscript, or the result differs from
            facts.json. When something was replaced, the message names the items.
        kami_ko.KamiKoError: kami-ko cannot render the document.
    """
    for path in (sources.manuscript, sources.original, sources.polish_report, sources.facts):
        if not path.is_file():
            raise FileNotFoundError(f"{path} is missing; nothing was rendered")
    if choice.program is None:
        _refuse_unverifiable_date(sources.manuscript, choice)
    classification = choice.document.get("classification", "internal")
    policy = None
    if choice.matrix is not None and classification != "internal":
        policy = pii_policy.load_policy(choice.matrix)
    program = kami_ko.find_kami_ko(export_tools)

    folder = _new_round_folder(project / _WORK_FOLDER / sources.manuscript.stem)
    _write_records(folder / "rfm", sources, choice)
    found = pii_scan.Findings()
    replacer = None
    if policy and any(pii_policy.action(item, classification) == "block" for item in policy.items):
        replacer = pii_replace.Replacer(policy, classification, program, found)
    try:
        _render(program, folder, sources, choice, replacer)
    except (ValueError, kami_ko.KamiKoError) as exc:
        if not replacer or not replacer.changed:
            raise
        items = ", ".join(replacer.changed)
        reason = pii_replace.readable(str(exc))
        raise ValueError(f"{reason}\nBefore rendering, phrases of these PII items were replaced: {items}") from exc

    pii = None
    if choice.matrix is not None:
        replaced = [{**finding, "replacement": item.replacement} for item, finding in found.listed()]
        pii = _pii_report(folder, choice.form, classification, choice.matrix, policy, replaced)
        if replacer:
            left = [finding for _, finding in replacer.left.listed()]
            pii["not_replaced"] = _with_left(pii["not_replaced"], left, pii["distributable"])
        _write_json(folder / "rfm/pii_report.json", pii)
    check = export_check.run_export_check(folder, final=False, export_tools=export_tools)
    return {"ok": check["ok"], "round": folder.relative_to(project).as_posix(), "check": check, "pii": pii}


def _render(
    program: str, folder: Path, sources: Sources, choice: FormChoice, replacer: pii_replace.Replacer | None
) -> None:
    """Make the document in the folder of the round, from replaced copies when there is a replacer."""
    records = folder / "rfm"
    given, given_choice = sources, choice
    manuscript = sources.manuscript
    if replacer:
        if choice.program:
            given, given_choice = _given_to_program(sources, choice, replacer, records)
        if choice.program != "writer":
            copier = replacer.unrecorded() if choice.program else replacer
            manuscript = copier.copy_manuscript(sources.manuscript, records / "replaced").resolve()
        spec = replacer.data(choice.spec, "form-spec", keep=_SPEC_PATHS)
        _write_json(records / "form-spec.json", spec)

    if choice.program == "composer":
        spec_file = _run_form_program("composer", given, given_choice, records, "spec.json")
        if replacer:
            replacer.replace_composition(spec_file, {given.manuscript.resolve(): manuscript})
        source = _read_json(spec_file).get("source")
        if not isinstance(source, str):
            raise ValueError(f"{spec_file} names no source")
        manuscript = spec_file.parent / source
        command = ["compose", spec_file, folder, "--embed-fonts"]
    else:
        if choice.program == "writer":
            shutil.copyfile(sources.manuscript, records / "manuscript.md")
            manuscript = _write_manuscript(given, given_choice, records)
            if replacer:
                manuscript = replacer.copy_manuscript(manuscript, records / "replaced")
        command = ["report", manuscript, folder, *_report_options(choice, folder)]
    shutil.copyfile(manuscript.with_name("facts.json"), folder / "facts.json")
    kami_ko.run_kami_ko(program, *command)
    _require_ready(folder)


def _given_to_program(
    sources: Sources, choice: FormChoice, replacer: pii_replace.Replacer, records: Path
) -> tuple[Sources, FormChoice]:
    """Return what the writer or composer gets: copies with stand-ins, and the values and form-spec with them."""
    giver = replacer.with_stand_ins()
    # A composer can make the whole document from facts.json, and a writer makes it from the manuscript.
    copy = giver.copy_manuscript(
        sources.manuscript, records / "given", records_facts=choice.program == "composer"
    )
    values = {
        # A value with a target is also in the form-spec, where it is recorded.
        key: giver.text(text, None if "target" in choice.form["values"][key] else "document values", key)
        for key, text in choice.document["document_values"].items()
    }
    document = {**choice.document, "document_values": values}
    spec = giver.unrecorded().data(choice.spec, None, keep=_SPEC_PATHS)
    return dataclasses.replace(sources, manuscript=copy), dataclasses.replace(choice, document=document, spec=spec)


def _pii_report(
    folder: Path,
    form: Mapping[str, Any],
    classification: str,
    matrix: Path,
    policy: pii_policy.Policy | None,
    replaced: list[dict[str, Any]],
    title: str | None = None,
) -> dict[str, Any]:
    """Return the PII report of the finished files in a round and, unless it is None, of the package title."""
    names = [f"report.{output}" for output in form["outputs"]]
    found: dict[str, Any] = {"not_replaced": [], "warnings": [], "not_inspected": []}
    if policy:
        files = [folder / name for name in names]
        found = pii_scan.check_document(files, title, policy, classification, assets=folder / "assets")
    return {
        "classification": classification,
        "policy": {"path": str(matrix.resolve()), "exists": matrix.exists()} if policy else None,
        "replaced": replaced,
        **{key: found[key] for key in ("not_replaced", "warnings", "not_inspected")},
        "distributable": names,
    }


def _with_left(
    found: list[dict[str, Any]], left: list[dict[str, Any]], distributable: list[str]
) -> list[dict[str, Any]]:
    """Return findings together with those that `left` has in sources.

    The check of the finished files cannot find what stays in a source beside a replaced part, so a later check
    has to keep it from the report before. Each location counts once.
    """
    joined = {finding["id"]: finding for finding in found}
    for finding in left:
        places = [place for place in finding["locations"] if place["file"] not in (*distributable, ".")]
        if places:
            old = joined.get(finding["id"], {"count": 0, "locations": []})
            joined[finding["id"]] = {
                **finding,
                "count": old["count"] + len(places),
                "locations": old["locations"] + places,
            }
    return list(joined.values())


def _refuse_unverifiable_date(manuscript: Path, choice: FormChoice) -> None:
    """Refuse a date that kami-ko shows in the HTML but not in the DOCX, because facts.json then matches neither."""
    front = _FRONT_MATTER_RE.match(manuscript.read_text(encoding="utf-8"))
    names = re.findall(r"^(author|date):[ \t]*\S", front[1], re.MULTILINE) if front else []
    if "date" not in names:
        return
    if "author" not in names:
        raise ValueError(f"{manuscript.name} has a date but no author, so the DOCX would lack the date; give both")
    if choice.spec is None:
        raise ValueError(f"{manuscript.name} has a date, which the DOCX shows only with a company form; remove the date")


def _new_round_folder(document: Path) -> Path:
    document.mkdir(parents=True, exist_ok=True)
    number = max((int(path.name) for path in document.iterdir() if path.name.isdecimal()), default=0)
    while True:
        number += 1
        folder = document / f"{number:02}"
        try:
            folder.mkdir()
        except FileExistsError:
            # Another build took this number after the folder was listed.
            continue
        return folder


def _write_records(records: Path, sources: Sources, choice: FormChoice) -> None:
    records.mkdir()
    shutil.copyfile(sources.original, records / "original.md")
    shutil.copyfile(sources.polish_report, records / "polish_report.json")
    _write_json(records / "form.json", {**choice.form, **choice.document})
    if choice.spec is not None:
        _write_json(records / "form-spec.json", choice.spec)
    _write_json(
        records / "sources.json",
        {"manuscript": str(sources.manuscript.resolve()), "original": str(sources.original.resolve())},
    )


def _report_options(choice: FormChoice, folder: Path) -> list[str | Path]:
    options: list[str | Path] = ["--embed-fonts"]
    if choice.spec is not None:
        options += ["--form-spec", folder / "rfm/form-spec.json", "--docx-marks"]
    if choice.form.get("orientation") == "landscape":
        options.append("--docx-landscape")
    return options


def _write_manuscript(sources: Sources, choice: FormChoice, records: Path) -> Path:
    """Run the writer of the form and return the manuscript it made, with facts.json beside it."""
    manuscript = _run_form_program("writer", sources, choice, records, "source.md")
    if not manuscript.with_name("facts.json").exists():
        shutil.copyfile(sources.facts, manuscript.with_name("facts.json"))
    _refuse_unverifiable_date(manuscript, choice)
    return manuscript


def _run_form_program(role: str, sources: Sources, choice: FormChoice, records: Path, result: str) -> Path:
    """Run the writer or composer of the form and return the file it must leave."""
    output = records / "written"
    output.mkdir()
    context = {
        "schema_version": 1,
        "manuscript": str(sources.manuscript.resolve()),
        "facts": str(sources.facts.resolve()),
        "form": choice.form,
        "classification": choice.document["classification"],
        "values": choice.document["document_values"],
        "form_spec": choice.spec,
    }
    _write_json(records / "context.json", context)
    program = choice.folder / choice.form[role]
    command = [sys.executable, "-B", program, records / "context.json", output]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        reason = done.stderr.strip() or f"exit code {done.returncode}"
        raise ValueError(f"The {role} of form {choice.folder.name!r} refused the manuscript: {reason}")
    if not (output / result).is_file():
        raise FileNotFoundError(f"The {role} of form {choice.folder.name!r} wrote no {result}")
    return output / result


def _require_ready(folder: Path) -> None:
    deliver = _read_json(folder / "build.json")["deliver"]
    if deliver["ready"] is not True:
        errors = [f"{item['check']}: {item['detail']}" for item in deliver["checks"] if item["status"] == "ERROR"]
        raise ValueError(f"kami-ko does not release the round {folder}: {'; '.join(errors)}")


# Finalize


def finalize_round(
    project: Path, folder: Path, subject: str, *, with_plain: bool, export_tools: Mapping[str, Any]
) -> dict[str, Any]:
    """Run the final export check and copy the round to a new package in Generation_docs.

    Args:
        project: Root of the calling project.
        folder: Folder of the round. It stays as it is, except for the result of the check.
        subject: Title in the name of the package. What the PII matrix blocks is replaced in it.
        with_plain: Add rfm/plain/, the original manuscript rendered by kami-ko alone.
        export_tools: `export_tools` of the user config.

    Returns:
        {ok, package, check, pii}; package is relative to the project, or None when the check blocks.

    Raises:
        FileNotFoundError: The folder is not a complete round, or a program is missing.
        ValueError: The original manuscript changed after the build, or the PII matrix breaks a rule.
        kami_ko.KamiKoError: kami-ko cannot render the original or make the package.
    """
    original = _unchanged_original(folder) if with_plain else None
    program = kami_ko.find_kami_ko(export_tools)
    kept = _kept_pii_report(folder)
    subject, pii = _with_title(folder, kept, subject, program) if kept else (subject, None)
    check = export_check.run_export_check(folder, final=True, export_tools=export_tools)
    if not check["ok"]:
        return {"ok": False, "package": None, "check": check, "pii": pii}
    if original is None and pii == kept:
        package = _adopt(program, project, folder, subject)
    else:
        with tempfile.TemporaryDirectory(prefix="rfm-finalize-") as work:
            copy = Path(shutil.copytree(folder, Path(work) / "round"))
            if original:
                kami_ko.run_kami_ko(program, "report", original, copy / "rfm/plain")
            if pii:
                _write_json(copy / "rfm/pii_report.json", pii)
            package = _adopt(program, project, copy, subject)
    return {"ok": True, "package": package.relative_to(project).as_posix(), "check": check, "pii": pii}


def _kept_pii_report(folder: Path) -> dict[str, Any] | None:
    """Return the PII report of a round, or None without a company."""
    report = folder / "rfm/pii_report.json"
    if report.is_file():
        return _read_json(report)
    form = folder / "rfm/form.json"
    if form.is_file() and "classification" in _read_json(form):
        raise ValueError(f"{folder} has no rfm/pii_report.json, so nobody looked for private items; build it again")
    return None


def _with_title(folder: Path, kept: dict[str, Any], subject: str, program: str) -> tuple[str, dict[str, Any]]:
    """Return the title without blocked phrases, and the PII report with the title and the files as they are now."""
    if kept["policy"] is None:
        return subject, kept
    matrix, classification = Path(kept["policy"]["path"]), kept["classification"]
    policy = pii_policy.load_policy(matrix)
    found = pii_scan.Findings()
    subject = pii_replace.Replacer(policy, classification, program, found).file_name(subject, "--subject", "title")
    replaced = {finding["id"]: finding for finding in kept["replaced"]}
    for item, finding in found.listed():
        old = replaced.get(item.id, {"count": 0, "locations": []})
        replaced[item.id] = {
            **finding,
            "replacement": item.replacement,
            "count": old["count"] + finding["count"],
            "locations": old["locations"] + finding["locations"],
        }
    form = _read_json(folder / "rfm/form.json")
    pii = _pii_report(folder, form, classification, matrix, policy, list(replaced.values()), subject)
    pii["not_replaced"] = _with_left(pii["not_replaced"], kept["not_replaced"], pii["distributable"])
    return subject, pii


def _unchanged_original(folder: Path) -> Path:
    """Return the original where it was read: the files it refers to lie beside it."""
    records = folder / "rfm"
    if not (records / "sources.json").is_file():
        raise FileNotFoundError(f"{folder} is not a round of rfm.py build: it has no rfm/sources.json")
    original = Path(_read_json(records / "sources.json")["original"])
    if not original.is_file():
        raise FileNotFoundError(f"The original manuscript is missing: {original}")
    if original.read_bytes() != (records / "original.md").read_bytes():
        raise ValueError(f"The original manuscript changed after this round was built: {original}")
    return original


def _adopt(program: str, project: Path, folder: Path, subject: str) -> Path:
    # kami-ko makes Generation_docs in the folder it runs in.
    return Path(kami_ko.run_kami_ko(program, "adopt-package", folder.resolve(), subject, cwd=project)["package_path"])


# Files


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
