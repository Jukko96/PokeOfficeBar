"""Register this app to run when the current Windows user signs in."""

import os
import sys
import winreg
from pathlib import Path
from shutil import copyfile
from subprocess import list2cmdline
from tempfile import NamedTemporaryFile

from . import __version__
from .persistence import atomic_json, read_json
from .updates import ASSET_NAME, version_tuple

STARTUP_ARGUMENT = "--startup"
STARTUP_HANDOFF_ARGUMENT = "--startup-handoff"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "PokeOfficeBar"


def local_app_data() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")


def managed_executable() -> Path:
    return local_app_data() / "Programs" / VALUE_NAME / ASSET_NAME


def _installed_state(executable: Path, version: str) -> dict:
    stat = executable.stat()
    return {"version": version, "size": stat.st_size, "modified": stat.st_mtime_ns}


def _managed_copy(source: Path) -> Path:
    target = managed_executable()
    marker = target.with_name("installed.json")
    try:
        installed = read_json(marker)
    except (OSError, ValueError):
        installed = None
    if source == target.resolve():
        state = _installed_state(target, __version__)
        if installed != state:
            atomic_json(marker, state)
        return target

    if target.is_file():
        prior = installed.get("version") if isinstance(installed, dict) else None
        recorded = version_tuple(prior) if isinstance(prior, str) else None
        current = version_tuple(__version__)
        # Reuse a newer build or one whose version has yet to be recorded after updating.
        if (recorded is None or current is None or installed != _installed_state(target, prior)
                or recorded >= current):
            return target

    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, prefix="install-", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        copyfile(source, temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    atomic_json(marker, _installed_state(target, __version__))
    return target


def _command(executable: Path | None) -> str:
    if executable is not None:
        args = [str(executable), STARTUP_ARGUMENT]
    else:
        executable = Path(sys.executable)
        windowless = executable.with_name("pythonw.exe")
        python = windowless if windowless.is_file() else executable
        launcher = Path(__file__).resolve().parent.parent / "run.pyw"
        args = [str(python), str(launcher), STARTUP_ARGUMENT]
    command = list2cmdline(args)
    if len(command.encode("utf-16-le")) // 2 > 260:
        raise OSError("Windows startup command exceeds the 260-character Run limit")
    return command


def set_startup(enabled: bool, *, register: bool = True) -> Path | None:
    if not enabled:
        if not register:
            return None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            pass
        return None

    executable = _managed_copy(Path(sys.executable).resolve()) if getattr(sys, "frozen", False) else None
    if not register:
        return executable
    desired = (_command(executable), winreg.REG_SZ)
    access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access) as key:
        try:
            existing = winreg.QueryValueEx(key, VALUE_NAME)
        except FileNotFoundError:
            existing = None
        if existing != desired:
            winreg.SetValueEx(key, VALUE_NAME, 0, desired[1], desired[0])
    return executable
