"""Отрисовка слайда установленным PowerPoint на Windows, с откатом на встроенный просмотр."""
from __future__ import annotations

import base64
import functools
import os
import subprocess
import tempfile
import threading
from pathlib import Path

_LOCK = threading.Lock()
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$existing = [bool](Get-Process -Name POWERPNT -ErrorAction SilentlyContinue)
$app = $deck = $null
try {
    $app = New-Object -ComObject PowerPoint.Application
    $security = $app.AutomationSecurity
    try {
        $app.AutomationSecurity = 3
        $deck = $app.Presentations.Open($env:MO_PREVIEW_PPT_FILE, -1, -1, 0)
    } finally { $app.AutomationSecurity = $security }
    $total = [int]$deck.Slides.Count
    if ($total -lt 1) { exit 1 }
    $page = [Math]::Max(1, [Math]::Min([int]$env:MO_PREVIEW_PPT_PAGE, $total))
    $width = [double]$deck.PageSetup.SlideWidth
    $height = [double]$deck.PageSetup.SlideHeight
    $scale = 1920.0 / [Math]::Max($width, $height)
    $deck.Slides.Item($page).Export($env:MO_PREVIEW_PPT_PNG, 'PNG', [int]($width * $scale), [int]($height * $scale))
    [Console]::WriteLine("$page $total")
} finally {
    if ($deck) { $deck.Close() }
    if ($app -and -not $existing -and $app.Presentations.Count -eq 0) { $app.Quit() }
}
"""


@functools.cache
def _available():
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"PowerPoint.Application\CLSID"):
            return True
    except OSError:
        return False


@functools.lru_cache(maxsize=8)
def _export(path: Path, modified: int, size: int, number: int):
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    with tempfile.TemporaryDirectory(prefix="moodle-slide-", ignore_cleanup_errors=True) as directory:
        image = Path(directory) / "slide.png"
        env = {**os.environ, "MO_PREVIEW_PPT_FILE": str(path.resolve()), "MO_PREVIEW_PPT_PNG": str(image),
               "MO_PREVIEW_PPT_PAGE": str(max(1, min(number, 2**31 - 1)))}
        command = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
        result = subprocess.run([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", command],
                                env=env, capture_output=True, timeout=12, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        page, total = map(int, result.stdout.strip().splitlines()[-1].split())
        png = image.read_bytes()
        if not 1 <= page <= total or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("PowerPoint did not export a slide")
        return png, page, total


def render(path: Path, number: int):
    if not _available():
        return None
    try:
        stat = path.stat()
        with _LOCK:
            return _export(path, stat.st_mtime_ns, stat.st_size, number)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
