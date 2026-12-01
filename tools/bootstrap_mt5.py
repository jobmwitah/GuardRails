#!/usr/bin/env python3
"""Create the pristine MT5 template used by the Linux provisioner.

This is the fresh-machine counterpart of ``create_mt5_template.py``.  It
installs MetaTrader 5 once under the shared Wine prefix, compiles
``EA_Bridge.mq5`` with the terminal's own MetaEditor, strips credentials and
per-account state, and leaves ``/opt/guardrails/mt5/_template`` ready for the
root provisioning watcher.

Run as root after ``guardrails-xvfb`` is active and Wine Staging is installed::

    sudo /opt/guardrails/.venv/bin/python tools/bootstrap_mt5.py

It never touches an existing account tree.  If an MT5 terminal is already
running, the script refuses to continue rather than killing a shared Wine
prefix underneath another account.
"""

from __future__ import annotations

import argparse
import grp
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE = Path("/opt/guardrails")
MT5 = BASE / "mt5"
TEMPLATE = MT5 / "_template"
BOOTSTRAP = MT5 / "_bootstrap"
WINEPREFIX = MT5 / "wineprefix-staging"
WINE = Path("/opt/wine-staging/bin/wine")
WINESERVER = Path("/opt/wine-staging/bin/wineserver")
SETUP_URL = (
    "https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe"
)
CACHE = Path("/var/cache/guardrails/mt5")


def log(message: str) -> None:
    print(f"[mt5-bootstrap] {message}", flush=True)


def die(message: str) -> None:
    print(f"[mt5-bootstrap] ERROR: {message}", file=sys.stderr, flush=True)
    raise SystemExit(2)


def run(cmd: list[str], *, timeout: int = 300, check: bool = False,
        cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        timeout=timeout, check=check,
    )


def guardrails_ids() -> tuple[int, int]:
    return pwd.getpwnam("guardrails").pw_uid, grp.getgrnam("guardrails").gr_gid


def chown_tree(path: Path) -> None:
    uid, gid = guardrails_ids()
    for root, dirs, files in os.walk(path):
        os.chown(root, uid, gid)
        for name in dirs + files:
            try:
                os.chown(Path(root) / name, uid, gid, follow_symlinks=False)
            except FileNotFoundError:
                pass


def app_env(display: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        HOME=str(BASE),
        WINEPREFIX=str(WINEPREFIX),
        WINEDEBUG="-all",
        WINEDLLOVERRIDES="mscoree,mshtml=",
        DISPLAY=display,
        WINEARCH="win64",
    )
    return env


def app_cmd(display: str, *args: str) -> list[str]:
    return ["sudo", "-u", "guardrails", "env", *[
        f"{key}={value}"
        for key, value in app_env(display).items()
        if key in {"HOME", "WINEPREFIX", "WINEDEBUG", "WINEDLLOVERRIDES",
                   "DISPLAY", "WINEARCH"}
    ], *args]


def active_mt5_units() -> list[str]:
    result = run(
        ["systemctl", "list-units", "--type=service", "--state=active",
         "--no-legend", "--no-pager"],
        timeout=30,
    )
    units = []
    for line in result.stdout.splitlines():
        unit = line.split(None, 1)[0] if line.split() else ""
        if unit.startswith("guardrails-mt5@") or unit.startswith(
            "guardrails-mt5-bridge@"
        ):
            units.append(unit)
    return units


def terminal_processes() -> list[str]:
    result = run(["pgrep", "-af", "terminal64.exe"], timeout=30)
    return [line for line in result.stdout.splitlines() if line.strip()]


def ensure_no_live_terminals(force: bool, display: str) -> None:
    units = active_mt5_units()
    if units:
        die(
            "MT5 account units are active (%s). Stop them before rebuilding "
            "the shared template." % ", ".join(units)
        )
    if not force and TEMPLATE.exists():
        log(f"template already exists at {TEMPLATE}; use --force to replace it")
        raise SystemExit(0)

    # No account unit is active, so any remaining terminal belongs to an
    # earlier failed bootstrap or a manual run.  Stop the shared server before
    # installing again; otherwise setup may open a second terminal in the same
    # prefix.
    processes = terminal_processes()
    if processes:
        if not WINESERVER.is_file():
            die(
                "terminal64.exe is running but wineserver is missing; stop "
                "the process manually and retry."
            )
        log("stopping leftover Wine processes from a previous attempt")
        run(app_cmd(display, str(WINESERVER), "-k"), timeout=60)
        time.sleep(2)
        processes = terminal_processes()
        if processes:
            die(
                "terminal64.exe is still running outside systemd; stop it and "
                "retry."
            )


def download_installer(url: str) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    import urllib.request

    target = CACHE / "mt5setup.exe"
    if target.exists() and target.stat().st_size > 1_000_000:
        log(f"using cached installer at {target}")
        return target
    tmp = target.with_suffix(".part")
    log(f"downloading MT5 installer from {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "GuardRails/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, open(
            tmp, "wb"
        ) as handle:
            shutil.copyfileobj(response, handle)
        if tmp.stat().st_size < 1_000_000:
            die("downloaded MT5 installer is unexpectedly small")
        os.replace(tmp, target)
    except Exception as exc:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        die(f"could not download the MT5 installer: {exc}")
    return target


def ensure_prefix(display: str) -> None:
    WINEPREFIX.mkdir(parents=True, exist_ok=True)
    uid, gid = guardrails_ids()
    os.chown(WINEPREFIX, uid, gid)
    os.chmod(WINEPREFIX, 0o700)
    system_reg = WINEPREFIX / "system.reg"
    if system_reg.exists():
        return
    log("initialising the shared Wine prefix")
    result = run(app_cmd(display, str(WINE), "wineboot", "-u"), timeout=180)
    if not system_reg.exists():
        output = (result.stdout + result.stderr).strip()
        die(f"wineboot did not create {system_reg}: {output[-500:]}")


def find_terminal() -> Path | None:
    drive_c = WINEPREFIX / "drive_c"
    if not drive_c.is_dir():
        return None
    candidates = [
        path for path in drive_c.rglob("terminal64.exe")
        if path.is_file() and "_template" not in str(path)
        and "windows" not in str(path).lower()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def copy_terminal(source: Path, display: str) -> Path:
    log(f"killing the installer's terminal process before copying {source}")
    if WINESERVER.exists():
        run(app_cmd(display, str(WINESERVER), "-k"), timeout=60)
    if BOOTSTRAP.exists():
        shutil.rmtree(BOOTSTRAP)
    shutil.copytree(source, BOOTSTRAP, symlinks=True)
    chown_tree(BOOTSTRAP)
    os.chmod(BOOTSTRAP, 0o700)
    return BOOTSTRAP


def compile_ea(instance: Path, display: str) -> None:
    source = BASE / "EA_Bridge.mq5"
    if not source.is_file():
        die(f"EA source is missing at {source}")
    experts = instance / "MQL5" / "Experts"
    experts.mkdir(parents=True, exist_ok=True)
    target = experts / "EA_Bridge.mq5"
    shutil.copy2(source, target)
    uid, gid = guardrails_ids()
    os.chown(target, uid, gid)
    os.chmod(target, 0o600)
    for name in ("EA_Bridge.ex5", "compile.log"):
        (experts / name).unlink(missing_ok=True)

    editor = instance / "MetaEditor64.exe"
    if not editor.is_file():
        die(f"MetaEditor64.exe is missing from {instance}")
    windows_source = "Z:" + str(target).replace("/", "\\")
    windows_log = "Z:" + str(experts / "compile.log").replace("/", "\\")
    log("compiling EA_Bridge.mq5")
    started = time.time()
    result = run(
        app_cmd(
            display, str(WINE), str(editor),
            f"/compile:{windows_source}", f"/log:{windows_log}",
        ),
        timeout=240,
    )
    compiled = experts / "EA_Bridge.ex5"
    if not compiled.is_file():
        detail = (result.stdout + result.stderr).strip()
        die(f"MetaEditor did not produce EA_Bridge.ex5: {detail[-500:]}")
    try:
        if compiled.stat().st_mtime < started - 5:
            log("warning: EA_Bridge.ex5 timestamp is older than this compile")
    except OSError:
        pass

    log_path = experts / "compile.log"
    text = ""
    if log_path.exists():
        raw = log_path.read_bytes()
        text = raw.decode("utf-16", errors="replace") if b"\x00" in raw else raw.decode(
            "utf-8", errors="replace"
        )
        if "0 errors" not in text:
            tail = "\n".join(text.splitlines()[-20:])
            die(f"EA_Bridge compilation reported errors:\n{tail}")
    log("EA_Bridge compiled successfully")


def build_template(instance: Path, display: str) -> None:
    create = BASE / "tools" / "create_mt5_template.py"
    python = BASE / ".venv" / "bin" / "python"
    if not create.is_file() or not python.is_file():
        die("create_mt5_template.py or the venv python is missing")
    next_template = MT5 / "_template.new"
    if next_template.exists():
        shutil.rmtree(next_template)
    log("stripping credentials and building the pristine template")
    result = run(
        [str(python), str(create), "--source", instance.name,
         "--dest", str(next_template)],
        timeout=600,
    )
    if result.returncode != 0:
        detail = (result.stdout + result.stderr).strip()
        die(f"template creation failed: {detail[-800:]}")
    if not (next_template / "terminal64.exe").is_file():
        die("new template has no terminal64.exe")
    if not (next_template / "MQL5" / "Experts" / "EA_Bridge.ex5").is_file():
        die("new template has no EA_Bridge.ex5")

    old_template = MT5 / "_template.old"
    if old_template.exists():
        shutil.rmtree(old_template)
    if TEMPLATE.exists():
        TEMPLATE.rename(old_template)
    try:
        next_template.rename(TEMPLATE)
    except OSError as exc:
        if old_template.exists() and not TEMPLATE.exists():
            old_template.rename(TEMPLATE)
        die(f"could not activate the new template: {exc}")
    if old_template.exists():
        shutil.rmtree(old_template, ignore_errors=True)
    chown_tree(TEMPLATE)
    os.chmod(TEMPLATE, 0o700)
    log(f"template ready at {TEMPLATE}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true",
                        help="replace an existing template")
    parser.add_argument("--display", default=":1")
    parser.add_argument("--setup-url", default=SETUP_URL)
    args = parser.parse_args()

    if sys.platform != "linux" or os.geteuid() != 0:
        die("run as root on the Linux VPS")
    if not WINE.is_file():
        die(f"Wine Staging is not installed at {WINE}")
    version = run([str(WINE), "--version"], timeout=30)
    if "Staging" not in (version.stdout + version.stderr):
        log("warning: this Wine build does not report Staging")

    MT5.mkdir(parents=True, exist_ok=True)
    uid, gid = guardrails_ids()
    os.chown(MT5, uid, gid)
    os.chmod(MT5, 0o700)

    ensure_no_live_terminals(args.force, args.display)
    ensure_prefix(args.display)

    installer = download_installer(args.setup_url)
    log("installing MetaTrader 5 under Wine (this can take a few minutes)")
    result = run(
        app_cmd(args.display, str(WINE), str(installer), "/auto"),
        timeout=900,
    )
    deadline = time.time() + 240
    source = None
    while time.time() < deadline:
        source = find_terminal()
        if source is not None:
            break
        time.sleep(3)
    if source is None:
        detail = (result.stdout + result.stderr).strip()
        die(
            "MT5 setup finished without a terminal64.exe. "
            f"Installer output: {detail[-600:]}"
        )

    instance = copy_terminal(source, args.display)
    compile_ea(instance, args.display)
    build_template(instance, args.display)
    shutil.rmtree(instance, ignore_errors=True)
    log("MT5 bootstrap complete")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
