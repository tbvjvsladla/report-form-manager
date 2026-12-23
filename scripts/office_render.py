"""Export an Office file to PDF with LibreOffice or with Word and PowerPoint on Windows."""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from xml.sax.saxutils import escape

_OFFICE_MISSING_EXIT = 3
_CLOSE_TIMEOUT_S = 30


class RenderError(RuntimeError):
    """The program could not turn the file into a PDF."""


class OfficeMissingError(RuntimeError):
    """This PC cannot run Word or PowerPoint."""


# LibreOffice


def render_with_libreoffice(program: str, fonts: Path, source: Path, folder: Path, timeout_s: int) -> Path:
    """Export a file to PDF with the fonts of kami-ko and a profile of our own.

    Args:
        program: Path of soffice.
        fonts: Folder of the fonts of kami-ko.
        source: DOCX or PPTX file. LibreOffice opens a copy of it.
        folder: Where the copy and the PDF go.
        timeout_s: Seconds before LibreOffice is stopped.

    Raises:
        RenderError: LibreOffice failed, wrote no PDF or took too long.
    """
    copy = Path(shutil.copy(source, folder))
    cache = _cache_folder()
    with _exclusive(cache / "libreoffice.lock"):
        profile = cache / "libreoffice"
        command = [
            program,
            f"-env:UserInstallation={profile.as_uri()}",
            *("--headless", "--convert-to", "pdf", "--outdir", str(folder), str(copy)),
        ]
        environment = {**os.environ, "FONTCONFIG_FILE": str(_write_fontconfig(cache, fonts))}
        try:
            done = _run(command, timeout_s, environment)
        except subprocess.TimeoutExpired as exc:
            # A stopped LibreOffice can leave a profile that blocks the next start.
            shutil.rmtree(profile, ignore_errors=True)
            raise RenderError(f"LibreOffice did not finish {source.name} in {timeout_s} s") from exc
    pdf = copy.with_suffix(".pdf")
    if done.returncode != 0 or not pdf.is_file():
        raise RenderError(f"LibreOffice cannot open {source.name} (exit code {done.returncode}): {_errors(done)}")
    return pdf


def _write_fontconfig(cache: Path, fonts: Path) -> Path:
    path = cache / "fonts.conf"
    path.write_text(
        '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "fonts.dtd"><fontconfig>'
        '<include ignore_missing="yes">/etc/fonts/fonts.conf</include>'
        f"<dir>{escape(str(fonts))}</dir><cachedir>{escape(str(cache / 'fontconfig'))}</cachedir></fontconfig>",
        encoding="utf-8",
    )
    return path


# Word and PowerPoint

_APPS: dict[str, dict[str, str]] = {
    ".docx": {
        "PROCESS": "WINWORD",
        "CLASS": "Word.Application",
        "DOCUMENTS": "Documents",
        "SETUP": "$app.Visible=$false; $app.DisplayAlerts=0",
        "OPEN": "$app.Documents.Open($source,$false,$true,$false)",
        "EXPORT": "$doc.ExportAsFixedFormat($target,17)",
        "CLOSE": "$doc.Close(0)",
    },
    ".pptx": {
        "PROCESS": "POWERPNT",
        "CLASS": "PowerPoint.Application",
        "DOCUMENTS": "Presentations",
        "SETUP": "$app.DisplayAlerts=1",
        "OPEN": "$app.Presentations.Open($source,-1,0,0)",
        "EXPORT": "$doc.SaveAs($target,32)",
        "CLOSE": "$doc.Close()",
    },
}

# An application that was already running belongs to the user: only our document is closed.
# The PID file names the process we started, so that a timeout stops just that one.
# Wait-Process is not used: it fails when the application quits a moment before the call.
_OFFICE_SCRIPT = """
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$source=@SOURCE@; $target=@TARGET@
if(-not [Type]::GetTypeFromProgID('@CLASS@')) { exit @MISSING@ }
$before=@(Get-Process @PROCESS@ -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$app=$null; $doc=$null; $own=$null
try {
  $app=New-Object -ComObject @CLASS@
  $new=@(Get-CimInstance Win32_Process -Filter "Name='@PROCESS@.EXE'" | Where-Object { $before -notcontains $_.ProcessId -and $_.CommandLine -match 'Embedding' })
  if($new.Count -eq 1) { $own=$new[0].ProcessId; [IO.File]::WriteAllText(@PIDFILE@,"$own") }
  if($own) { @SETUP@ }
  $doc=@OPEN@
  @EXPORT@
} finally {
  if($doc) { @CLOSE@ }
  if($app -and $own -and $app.@DOCUMENTS@.Count -eq 0) {
    $app.Quit()
    foreach($object in $doc,$app) { if($object) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($object) } }
    $doc=$null; $app=$null; [GC]::Collect(); [GC]::WaitForPendingFinalizers()
    $limit=(Get-Date).AddSeconds(@WAIT@)
    while((Get-Process -Id $own -ErrorAction SilentlyContinue) -and (Get-Date) -lt $limit) { Start-Sleep -Milliseconds 200 }
  }
}
# Otherwise the exit code reports that the last Get-Process found no process.
exit 0
"""


def render_with_office(powershell: str, source: Path, folder: Path, timeout_s: int) -> Path:
    """Export a file to PDF with Word or PowerPoint, one at a time.

    Args:
        powershell: Path of the Windows powershell.exe.
        source: DOCX or PPTX file. Office opens a copy in the Windows temporary folder.
        folder: Where the PDF goes.
        timeout_s: Seconds before the application we started is stopped.

    Raises:
        OfficeMissingError: PowerShell does not run or the application is not installed.
        RenderError: Office failed, wrote no PDF or took too long, or a path has no Windows form.
    """
    app = _APPS[source.suffix]
    with _exclusive(_cache_folder() / "office.lock"), _windows_folder(powershell, timeout_s) as windows:
        copy = Path(shutil.copy(source, windows / f"source{source.suffix}"))
        exported = windows / "result.pdf"
        pid_file = windows / "office.pid"
        values = {
            **app,
            "SOURCE": _windows_path(copy),
            "TARGET": _windows_path(exported),
            "PIDFILE": _windows_path(pid_file),
            "MISSING": str(_OFFICE_MISSING_EXIT),
            "WAIT": str(_CLOSE_TIMEOUT_S),
        }
        script = re.sub(r"@([A-Z]+)@", lambda match: values[match[1]], _OFFICE_SCRIPT)
        try:
            done = _run_powershell(powershell, script, timeout_s)
        except subprocess.TimeoutExpired as exc:
            reason = f"{app['CLASS']} did not finish {source.name} in {timeout_s} s"
            if not _stop_own_office(powershell, pid_file, app["PROCESS"]):
                reason += f"; it could not be stopped, so {app['PROCESS']}.EXE may still be running"
            raise RenderError(reason) from exc
        if done.returncode == _OFFICE_MISSING_EXIT:
            raise OfficeMissingError(f"{app['CLASS']} is not installed")
        if done.returncode != 0 or not exported.is_file():
            raise RenderError(
                f"{app['CLASS']} cannot export {source.name} (exit code {done.returncode}): {_errors(done)}"
            )
        return Path(shutil.copyfile(exported, folder / f"{source.stem}.pdf"))


def _run_powershell(powershell: str, script: str, timeout_s: int) -> subprocess.CompletedProcess[bytes]:
    return _run([powershell, "-NoProfile", "-NonInteractive", "-Command", script], timeout_s)


def _stop_own_office(powershell: str, pid_file: Path, process: str) -> bool:
    """Stop the application we started and return whether that worked."""
    pid = pid_file.read_text(encoding="utf-8") if pid_file.is_file() else ""
    if not pid.isdecimal():
        return False
    script = (
        "$ErrorActionPreference='Stop'; "
        f"Get-Process -Id {pid} -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.ProcessName -eq '{process}' }} | Stop-Process -Force; exit 0"
    )
    try:
        return _run_powershell(powershell, script, _CLOSE_TIMEOUT_S).returncode == 0
    except subprocess.TimeoutExpired:
        return False


@contextlib.contextmanager
def _windows_folder(powershell: str, timeout_s: int) -> Iterator[Path]:
    """Yield a new folder in the Windows temporary folder, as a Linux path."""
    try:
        done = _run_powershell(powershell, "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $env:TEMP", timeout_s)
        windows_root = done.stdout.decode("utf-8", errors="replace").strip()
        root = _wslpath("-u", windows_root) if windows_root else ""
    except (OSError, subprocess.SubprocessError) as exc:
        raise OfficeMissingError(f"PowerShell does not run: {exc}") from exc
    if done.returncode != 0 or not root:
        raise OfficeMissingError(f"PowerShell does not name a temporary folder: {_errors(done)}")
    # Office may hold a file briefly after a forced stop; leftovers stay in the temporary folder.
    with tempfile.TemporaryDirectory(prefix="rfm-export-check-", dir=root, ignore_cleanup_errors=True) as folder:
        yield Path(folder)


def _windows_path(path: Path) -> str:
    """Return a quoted PowerShell string; the file itself may not exist yet."""
    try:
        folder = _wslpath("-w", str(path.parent))
    except (OSError, subprocess.SubprocessError) as exc:
        raise RenderError(f"wslpath cannot give the Windows path of {path.parent}: {exc}") from exc
    return "'{}'".format(f"{folder}\\{path.name}".replace("'", "''"))


def _wslpath(option: str, path: str) -> str:
    return subprocess.run(["wslpath", option, path], capture_output=True, text=True, check=True).stdout.strip()


# Processes


def _cache_folder() -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    folder = root / "report-form-manager"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@contextlib.contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    with path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _run(
    command: Sequence[str], timeout_s: int, environment: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run a program and stop it with all its children when the time is over."""
    with subprocess.Popen(
        command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
    ) as process:
        try:
            output, errors = process.communicate(timeout=timeout_s)
        except BaseException:
            os.killpg(process.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(command, process.returncode, output, errors)


def _errors(done: subprocess.CompletedProcess[bytes]) -> str:
    return (done.stderr or done.stdout).decode("utf-8", errors="replace").strip()
