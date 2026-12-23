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
      rfm/export_check.json     and what else export_check.py leaves

    PROJECT/Generation_docs/kami-ko_<time>_<title>/    a copy of the last round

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

_WORK_FOLDER = "temp/rfm-work"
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
    """

    form: dict[str, Any]
    document: dict[str, Any] = dataclasses.field(default_factory=dict)
    spec: dict[str, Any] | None = None
    folder: Path | None = None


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
    return FormChoice(form, document, spec, company_dir / "forms" / form_id)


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
        {ok, round, check}; round is relative to the project.

    Raises:
        FileNotFoundError: A source or a program is missing.
        ValueError: The form refuses the manuscript, or the result differs from facts.json.
        kami_ko.KamiKoError: kami-ko cannot render the document.
    """
    for path in (sources.manuscript, sources.original, sources.polish_report, sources.facts):
        if not path.is_file():
            raise FileNotFoundError(f"{path} is missing; nothing was rendered")
    if not {"writer", "composer"} & choice.form.keys():
        _refuse_unverifiable_date(sources.manuscript, choice)
    program = kami_ko.find_kami_ko(export_tools)

    folder = _new_round_folder(project / _WORK_FOLDER / sources.manuscript.stem)
    _write_records(folder / "rfm", sources, choice)
    if "composer" in choice.form:
        spec_file = _run_form_program("composer", sources, choice, folder / "rfm", "spec.json")
        source = _read_json(spec_file).get("source")
        if not isinstance(source, str):
            raise ValueError(f"{spec_file} names no source")
        manuscript = spec_file.parent / source
        command = ["compose", spec_file, folder, "--embed-fonts"]
    else:
        manuscript = sources.manuscript
        if "writer" in choice.form:
            manuscript = _write_manuscript(sources, choice, folder / "rfm")
        command = ["report", manuscript, folder, *_report_options(choice, folder)]
    shutil.copyfile(manuscript.with_name("facts.json"), folder / "facts.json")
    kami_ko.run_kami_ko(program, *command)
    _require_ready(folder)
    check = export_check.run_export_check(folder, final=False, export_tools=export_tools)
    return {"ok": check["ok"], "round": folder.relative_to(project).as_posix(), "check": check}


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
    shutil.copyfile(sources.manuscript, records / "manuscript.md")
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
        subject: Title in the name of the package.
        with_plain: Add rfm/plain/, the original manuscript rendered by kami-ko alone.
        export_tools: `export_tools` of the user config.

    Returns:
        {ok, package, check}; package is relative to the project, or None when the check blocks.

    Raises:
        FileNotFoundError: The folder is not a complete round, or a program is missing.
        ValueError: The original manuscript changed after the build.
        kami_ko.KamiKoError: kami-ko cannot render the original or make the package.
    """
    original = _unchanged_original(folder) if with_plain else None
    check = export_check.run_export_check(folder, final=True, export_tools=export_tools)
    if not check["ok"]:
        return {"ok": False, "package": None, "check": check}
    program = kami_ko.find_kami_ko(export_tools)
    if original is None:
        package = _adopt(program, project, folder, subject)
    else:
        with tempfile.TemporaryDirectory(prefix="rfm-finalize-") as work:
            copy = Path(shutil.copytree(folder, Path(work) / "round"))
            kami_ko.run_kami_ko(program, "report", original, copy / "rfm/plain")
            package = _adopt(program, project, copy, subject)
    return {"ok": True, "package": package.relative_to(project).as_posix(), "check": check}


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
