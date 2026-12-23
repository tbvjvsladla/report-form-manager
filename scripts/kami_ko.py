"""Find and run the kami-ko program that renders the documents."""
from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SIBLING = Path(__file__).resolve().parents[2] / "kami-ko"


class KamiKoError(RuntimeError):
    """kami-ko refused a command; the message holds its reason."""


def find_kami_ko(export_tools: Mapping[str, Any]) -> str:
    """Return the program `export_tools.kami_ko` names, else the one beside this skill, else on PATH.

    Raises:
        FileNotFoundError: There is no such program.
    """
    setting = export_tools.get("kami_ko")
    if setting is not None:
        program = shutil.which(str(setting))
        if program is None:
            raise FileNotFoundError(f"export_tools.kami_ko is not a program: {setting}")
        return program
    program = shutil.which(_SIBLING / "target/release/kami-ko") or shutil.which("kami-ko")
    if program is None:
        raise FileNotFoundError(
            f"kami-ko is neither built in {_SIBLING} nor on PATH; name it in export_tools.kami_ko of the user config"
        )
    return program


def run_kami_ko(program: str, *args: str | Path, cwd: Path | None = None) -> dict[str, Any]:
    """Run one command and return the JSON object it prints.

    Raises:
        KamiKoError: The command failed.
    """
    done = subprocess.run([program, *args], cwd=cwd, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise KamiKoError(f"kami-ko {args[0]} failed (exit code {done.returncode}): {done.stderr.strip()}")
    return json.loads(done.stdout)


def fonts_folder(export_tools: Mapping[str, Any]) -> Path:
    """Return the folder of the fonts that kami-ko draws with.

    Raises:
        FileNotFoundError: kami-ko or its fonts are missing.
        KamiKoError: kami-ko does not run.
    """
    skill = _SIBLING
    if export_tools.get("kami_ko") is not None or not skill.is_dir():
        skill = Path(run_kami_ko(find_kami_ko(export_tools), "doctor")["skill"])
    fonts = skill / "assets/fonts"
    if not fonts.is_dir():
        raise FileNotFoundError(f"The fonts of kami-ko are missing: {fonts}")
    return fonts
