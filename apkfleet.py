#!/usr/bin/env python3
"""
apkfleet - install a set of APKs onto one or many Android devices over ADB.

Built for provisioning: the same ordered set of packages onto a stack of
identical handsets, repeatably, with a record of which device got what.

    apkfleet.py --check              show the plan, install nothing
    apkfleet.py                      install onto the single attached device
    apkfleet.py --all                every attached device, in parallel
    apkfleet.py --all --jobs 10      ...ten at a time
    apkfleet.py --serial R3CT90XXXXX  one specific device
    apkfleet.py --all --force        reinstall packages already present
    apkfleet.py --all --grant        grant runtime permissions at install time

Install order comes from `order.txt` in the bundle root - one glob per line,
applied in sequence. Without it, every .apk under the root is installed in
sorted order. See examples/order.txt.

Re-running is safe: a package already present on the device is skipped, so a
device interrupted halfway resumes rather than re-transferring everything.

Requires: adb on PATH, and androguard for package names and signature
inspection (pip install androguard). Without androguard the tool still
installs, but loses skip-if-present and the signature report.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

__version__ = "1.0.0"

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# androguard may live in a virtualenv beside this script. If the current
# interpreter cannot see it, re-exec under that venv's python.
#
# NOTE: a venv's bin/python is a SYMLINK to the base interpreter, so comparing
# resolved paths against sys.executable wrongly reports "already in the venv".
# An environment sentinel is the reliable guard against an exec loop.
# ---------------------------------------------------------------------------
try:
    from loguru import logger          # androguard logs through loguru
    logger.remove()
except Exception:
    pass

try:
    from androguard.core.apk import APK                   # androguard 4.x
except ImportError:
    try:
        from androguard.core.bytecodes.apk import APK     # androguard 3.x
    except ImportError:
        _venvs = [HERE / ".venv" / "bin" / "python",
                  HERE / "venv" / "bin" / "python",
                  Path.home() / ".venvs" / "apkfleet" / "bin" / "python"]
        _py = next((p for p in _venvs if p.exists()), None)
        if _py and not os.environ.get("APKFLEET_REEXEC"):
            os.execve(str(_py),
                      [str(_py), str(Path(__file__).resolve())] + sys.argv[1:],
                      {**os.environ, "APKFLEET_REEXEC": "1"})
        APK = None


# -------------------------------------------------------------------- output

class C:
    on = sys.stdout.isatty()
    GREEN = "\033[32m" if on else ""
    RED = "\033[31m" if on else ""
    YELLOW = "\033[33m" if on else ""
    DIM = "\033[2m" if on else ""
    BOLD = "\033[1m" if on else ""
    OFF = "\033[0m" if on else ""


_print_lock = threading.Lock()


def say(msg: str) -> None:
    """Thread-safe print. Parallel device threads would otherwise interleave."""
    with _print_lock:
        print(msg, flush=True)


def die(msg: str) -> None:
    print(f"\n{C.RED}{msg}{C.OFF}\n", file=sys.stderr)
    sys.exit(1)


def run(cmd: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# --------------------------------------------------------------------- model

@dataclass
class Apk:
    path: Path
    package: str = ""
    version: str = ""
    sig: str = ""
    meta: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def mb(self) -> float:
        return self.path.stat().st_size / 1_048_576


# ------------------------------------------------------------- install order

ORDER_FILE = "order.txt"


def ordered_apks(root: Path, order_file: Path | None = None) -> list[Path]:
    """
    Resolve install order.

    With an order file: each non-comment line is a glob relative to the bundle
    root, applied in sequence. A file matched by an earlier pattern is not
    re-added by a later one, so a catch-all `**/*.apk` at the end is a safe way
    to say "then everything else".

    Without one: every .apk under the root, sorted.
    """
    of = order_file or (root / ORDER_FILE)
    if of.is_file():
        order: list[Path] = []
        seen: set[Path] = set()
        for line in of.read_text().splitlines():
            pattern = line.split("#", 1)[0].strip()
            if not pattern:
                continue
            for p in sorted(root.glob(pattern)):
                if p.is_file() and p.suffix.lower() == ".apk" and p not in seen:
                    seen.add(p)
                    order.append(p)
        if order:
            return order
        say(f"{C.YELLOW}! {of} matched no APKs - falling back to sorted order{C.OFF}")

    found = sorted(p for p in root.rglob("*.apk") if p.is_file())
    if not found:
        die(f"No .apk files found under {root}")
    return found


# ------------------------------------------------------------ apk inspection

def cert_sha256(a) -> str:
    """SHA-256 of the signing certificate, whichever scheme signed the APK."""
    for meth in ("get_certificates_der_v3", "get_certificates_der_v2", "get_certificates_der"):
        fn = getattr(a, meth, None)
        if fn is None:
            continue
        try:
            ders = fn()
        except Exception:
            continue
        if ders:
            return hashlib.sha256(ders[0]).hexdigest()
    try:
        certs = a.get_certificates()
        if certs:
            return hashlib.sha256(certs[0].dump()).hexdigest()
    except Exception:
        pass
    return ""


ANDROID_NS = "{http://schemas.android.com/apk/res/android}"


def inspect(apk: Apk, meta_keys: list[str]) -> None:
    if APK is None:
        return
    try:
        a = APK(str(apk.path))
    except Exception as exc:
        apk.warnings.append(f"unreadable: {exc}")
        return
    apk.package = a.get_package() or ""
    apk.version = a.get_androidversion_name() or ""
    apk.sig = cert_sha256(a)
    if not meta_keys:
        return
    try:
        for el in a.get_android_manifest_xml().iter("meta-data"):
            name = el.get(ANDROID_NS + "name")
            if name in meta_keys:
                apk.meta[name] = el.get(ANDROID_NS + "value") or ""
    except Exception:
        pass


def signature_report(apks: list[Apk]) -> list[str]:
    """
    Group APKs by signing certificate.

    A mixed set is not inherently wrong - vendors routinely sign an application
    with one key and its add-ons with another. What is worth noticing is an
    unexpected number of distinct signers, or a single stray APK whose key
    matches nothing else in the set. Report; do not editorialize.
    """
    groups: dict[str, list[Apk]] = {}
    for a in apks:
        if a.sig:
            groups.setdefault(a.sig, []).append(a)
    if not groups:
        return []

    lines = [f"{len(groups)} distinct signing certificate(s):"]
    for sig, members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"  {sig[:16]}...  {len(members):>3} APK(s)")
        if len(members) == 1:
            lines.append(f"       only: {members[0].path.name}")
    return lines


# ------------------------------------------------------------------- devices

def list_devices() -> list[tuple[str, str]]:
    out = run(["adb", "devices"], timeout=30).stdout.splitlines()[1:]
    return [(p[0], p[1]) for p in (l.split() for l in out) if len(p) >= 2]


def pick_devices(args) -> list[str]:
    devices = list_devices()
    ready = [s for s, st in devices if st == "device"]

    for s, st in devices:
        if st != "device":
            say(f"{C.YELLOW}! {s} is '{st}' - skipped{C.OFF}")

    if args.serial:
        if args.serial not in ready:
            die(f"{args.serial} is not ready. adb sees: {devices or 'nothing'}")
        return [args.serial]
    if not ready:
        die("No device is ready.\n"
            "  Settings > About phone > tap Build number 7x\n"
            "  Settings > Developer options > USB debugging ON\n"
            "  Samsung: Settings > Security and privacy > Auto Blocker OFF\n"
            "  Accept the RSA prompt on the device, then: adb devices")
    if len(ready) > 1 and not args.all:
        die("More than one device attached. Use --all, or --serial:\n  " + "\n  ".join(ready))
    return ready


def device_facts(serial: str) -> dict:
    """
    Identify a device for the inventory log.

    serial / model / android / build are reliable.

    IMEI and phone number are NOT readable over adb on Android 10 and later:
    they require READ_PRIVILEGED_PHONE_STATE, which the adb shell user does
    not hold. The legacy paths are attempted for older devices; a blank column
    means the OS refused, not that this tool failed.
    """
    def prop(n: str) -> str:
        v = run(["adb", "-s", serial, "shell", "getprop", n], timeout=30).stdout.strip()
        return "" if v.lower() in ("", "unknown", "null") else v

    facts = {
        "serial": serial,
        "model": prop("ro.product.model"),
        "android": prop("ro.build.version.release"),
        "build": prop("ro.build.display.id") or prop("ro.build.id"),
        "imei": "",
    }
    for key in ("ril.serialnumber", "ro.ril.oem.imei", "persist.radio.imei", "gsm.imei"):
        if v := prop(key):
            facts["imei"] = v
            break
    return facts


def label(f: dict) -> str:
    return f"{f['serial']}  {f['model'] or '?'} / Android {f['android'] or '?'}"


def installed_packages(serial: str) -> set[str]:
    out = run(["adb", "-s", serial, "shell", "pm", "list", "packages"], timeout=120).stdout
    return {l.strip().removeprefix("package:") for l in out.splitlines() if l.strip()}


# ---------------------------------------------------------------- inventory

INVENTORY_FIELDS = ["timestamp", "serial", "model", "android", "build", "imei",
                    "installed", "skipped", "failed", "missing", "seconds", "result"]


def append_inventory(path: Path, row: dict) -> None:
    """Append one row, writing the header only if the file is new."""
    new = not path.exists()
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=INVENTORY_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


# ---------------------------------------------------------------- installing

HINTS = {
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE":
        "already installed with a different signing key - remove it: adb -s {s} uninstall {pkg}",
    "INSTALL_FAILED_VERSION_DOWNGRADE":
        "installed version is newer - rerun with --downgrade",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE":
        "not enough free space on the device",
    "INSTALL_FAILED_NO_MATCHING_ABIS":
        "APK does not support this device's CPU architecture",
    "INSTALL_PARSE_FAILED":
        "APK is corrupt or not a valid package",
    "INSTALL_FAILED_OLDER_SDK":
        "APK needs a newer Android version than this device runs",
    "INSTALL_FAILED_USER_RESTRICTED":
        "blocked by device policy - check 'Install unknown apps', and on Samsung, Auto Blocker",
    "INSTALL_FAILED_VERIFICATION_FAILURE":
        "Play Protect or a vendor blocker intercepted it - disable Verify apps over USB "
        "in Developer options (Samsung: also Auto Blocker)",
    "INSTALL_FAILED_TEST_ONLY":
        "APK is marked test-only - needs: adb install -t",
}


def explain(blob: str, apk: Apk, serial: str) -> str:
    for key, hint in HINTS.items():
        if key in blob:
            return hint.format(pkg=apk.package or "<package>", s=serial)
    return ""


def install_one(serial: str, apk: Apk, args) -> tuple[bool, str]:
    flags = ["-r"]
    if args.downgrade:
        flags.append("-d")
    if args.grant:
        flags.append("-g")
    base = ["adb", "-s", serial, "install"]

    # Retry ladder: drop flags only when adb rejects one as unknown.
    for extra in (flags + ["--no-incremental"], flags, ["-r"]):
        try:
            proc = run(base + extra + [str(apk.path)], timeout=args.timeout)
        except subprocess.TimeoutExpired:
            return False, f"timed out after {args.timeout}s"
        blob = (proc.stdout + proc.stderr).strip()
        if proc.returncode == 0 and "Success" in blob:
            return True, "Success"
        if "nknown option" not in blob:
            return False, blob.replace("\n", " ")[:300] or "adb install failed"
    return False, "adb install failed"


def do_device(serial: str, apks: list[Apk], args) -> dict:
    tag = f"{C.BOLD}[{serial}]{C.OFF}"
    facts = device_facts(serial)
    say(f"\n{tag} {label(facts)}")

    present = set() if args.force else installed_packages(serial)
    ok = failed = skipped = 0
    started = time.time()

    for i, apk in enumerate(apks, 1):
        n = f"{i:>3}/{len(apks)}"
        if apk.package and apk.package in present:
            skipped += 1
            say(f"{tag} {n} {apk.path.name[:56]:<56} {C.DIM}already present{C.OFF}")
            continue

        t0 = time.time()
        good, detail = install_one(serial, apk, args)
        dt = time.time() - t0

        if good:
            ok += 1
            say(f"{tag} {n} {apk.path.name[:56]:<56} {C.GREEN}installed{C.OFF} {dt:.1f}s")
        else:
            failed += 1
            say(f"{tag} {n} {apk.path.name[:56]:<56} {C.RED}FAILED{C.OFF}")
            say(f"{tag}      {C.DIM}{detail}{C.OFF}")
            if hint := explain(detail, apk, serial):
                say(f"{tag}      {C.YELLOW}-> {hint}{C.OFF}")

    # Confirm against the device's package manager rather than adb's exit code.
    final = installed_packages(serial)
    ghosts = [a for a in apks if a.package and a.package not in final]
    for a in ghosts:
        say(f"{tag} {C.YELLOW}! {a.package} is not on the device despite install{C.OFF}")

    secs = time.time() - started
    say(f"{tag} {C.BOLD}{ok} installed, {skipped} already present, "
        f"{failed} failed, {len(ghosts)} missing{C.OFF}  ({secs / 60:.1f} min)")

    if args.launch and not failed and apks[0].package:
        run(["adb", "-s", serial, "shell", "monkey", "-p", apks[0].package,
             "-c", "android.intent.category.LAUNCHER", "1"], timeout=60)
        say(f"{tag} launched {apks[0].package}")

    facts.update({
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "installed": ok, "skipped": skipped,
        "failed": failed, "missing": len(ghosts),
        "seconds": round(secs, 1),
        "result": "OK" if not (failed or ghosts) else "PROBLEMS",
    })
    return facts


# --------------------------------------------------------------------- main

def main() -> int:
    p = argparse.ArgumentParser(
        prog="apkfleet",
        description="Install an ordered set of APKs onto one or many Android devices over ADB.")
    p.add_argument("root", nargs="?", type=Path, default=Path.cwd(),
                   help="bundle root holding the APKs (default: current directory)")
    p.add_argument("--order", type=Path, help=f"order file (default: {ORDER_FILE} in the root)")
    p.add_argument("--check", action="store_true", help="show the plan, install nothing")
    p.add_argument("--serial", help="target one device by serial")
    p.add_argument("--all", action="store_true", help="install onto every attached device")
    p.add_argument("--jobs", type=int, default=6, help="devices in parallel (default 6)")
    p.add_argument("--force", action="store_true", help="reinstall packages already present")
    p.add_argument("--grant", action="store_true", help="grant runtime permissions at install time")
    p.add_argument("--downgrade", action="store_true", help="allow install over a newer version")
    p.add_argument("--launch", action="store_true", help="launch the first package when finished")
    p.add_argument("--meta", action="append", default=[], metavar="KEY",
                   help="manifest meta-data key to display (repeatable)")
    p.add_argument("--expect-single-signer", action="store_true",
                   help="fail the check if the set has more than one signing certificate")
    p.add_argument("--timeout", type=int, default=900, help="per-APK timeout, seconds")
    p.add_argument("--inventory", type=Path, default=Path("inventory.csv"),
                   help="CSV log of every device loaded (default: inventory.csv in the root)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args()

    root = args.root.expanduser().resolve()
    if not root.is_dir():
        die(f"Not a directory: {root}")

    apks = [Apk(path=q) for q in ordered_apks(root, args.order)]

    if APK is None:
        say(f"{C.YELLOW}! androguard not available - no package names, so no "
            f"skip-if-present and no signature report (pip install androguard){C.OFF}")
    else:
        say(f"{C.DIM}reading {len(apks)} manifests...{C.OFF}")
        for a in apks:
            inspect(a, args.meta)

    total_mb = sum(a.mb for a in apks)
    say(f"\n{C.BOLD}{root}{C.OFF}   {len(apks)} APKs   {total_mb:.0f} MB per device\n")
    for i, a in enumerate(apks, 1):
        extra = "  ".join(f"{k}={v}" for k, v in a.meta.items())
        say(f"{i:>3}. {a.path.name}")
        say(f"     {C.DIM}{a.package or '?':<44} {a.version or '?':<12} "
            f"{a.mb:>7.1f} MB  {extra}{C.OFF}")
        for w in a.warnings:
            say(f"     {C.YELLOW}! {w}{C.OFF}")

    report = signature_report(apks)
    if report:
        say("")
        for line in report:
            say(f"{C.DIM}{line}{C.OFF}")
        distinct = int(report[0].split()[0])
        if args.expect_single_signer and distinct > 1:
            die(f"--expect-single-signer: found {distinct} signing certificates")

    if args.check:
        say(f"\n{C.DIM}--check: nothing installed.{C.OFF}\n")
        return 0

    devices = pick_devices(args)
    say(f"\n{C.BOLD}Installing onto {len(devices)} device(s), "
        f"{min(args.jobs, len(devices))} at a time{C.OFF}")

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(lambda s: do_device(s, apks, args), devices))

    inventory = args.inventory if args.inventory.is_absolute() else root / args.inventory
    say(f"\n{C.BOLD}{'=' * 78}\nRESULT{C.OFF}")
    bad = 0
    for f in results:
        state = f"{C.GREEN}OK{C.OFF}" if f["result"] == "OK" else f"{C.RED}PROBLEMS{C.OFF}"
        say(f"  {f['serial']:<18} {f['model']:<14} {f['installed']:>3} installed  "
            f"{f['failed']:>2} failed  {f['missing']:>2} missing   {state}")
        bad += f["failed"] + f["missing"]
        try:
            append_inventory(inventory, f)
        except OSError as exc:
            say(f"{C.YELLOW}! could not write {inventory}: {exc}{C.OFF}")

    say(f"\n{C.DIM}logged to {inventory}{C.OFF}\n")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)
