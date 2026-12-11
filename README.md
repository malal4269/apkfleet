<p align="center">
  <img src="docs/banner.svg" alt="apkfleet — ordered bulk APK installation over ADB" width="100%">
</p>

# apkfleet

Install an ordered set of APKs onto one or many Android devices over ADB.

Built for provisioning: the same package set onto a stack of identical
handsets, repeatably, with a record of which device got what.

```
$ apkfleet.py --all --jobs 6

[R3CT90XXXXX] R3CT90XXXXX  SM-A546B  / Android 14
[R3CT90XXXXX]   1/12  base-app-release.apk            installed 9.4s
[R3CT90XXXXX]   2/12  extension-core-release.apk      installed 0.6s
...
==============================================================================
RESULT
  R3CT90XXXXX         SM-A546B         12 installed   0 failed   0 missing   OK
  R3CT91YYYYY         SM-A546B         12 installed   0 failed   0 missing   OK

logged to inventory.csv
```

## Why

<p align="center">
  <img src="docs/poster.svg" alt="By hand, 48 packages across 30 handsets means 1,440 confirmation taps. With apkfleet it is one command, six devices at a time, verified on every device. Measured: 56 s for one device, 1.1 min for four in parallel, zero install failures across 14 handsets." width="100%">
</p>


Android will not let an ordinary app install other apps silently. An app can
queue installs, but the system shows a confirmation sheet per APK. Automatic
installation needs root, device-owner/MDM enrollment (which requires a factory
reset), or ADB — which is already privileged. For provisioning a batch of
devices that are otherwise ready to use, ADB is the only practical route, and
that puts the tooling on the workstation rather than on the handset.

There is no zip that "runs automatically" on the device. Android has no
autorun mechanism.

## How it works

<p align="center">
  <img src="docs/architecture.svg" alt="Architecture: the plan is resolved on the workstation, fanned out over ADB to every attached device in parallel, and each device is verified against its own package manager before anything is logged" width="100%">
</p>

The design turns on one decision: **adb reports that a transfer succeeded, which is
not the same claim as the package being installed.** Every stage after the fan-out
exists to close that gap — query the device's own package manager, reconcile against
the plan, and record the result rather than the intent.


## Install

Requires Python 3.9+ and `adb` on your PATH.

```bash
git clone https://github.com/<you>/apkfleet.git
cd apkfleet
./setup.sh              # Debian/Ubuntu: adb, udev rules, androguard venv
```

Or by hand:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`apkfleet.py` re-execs itself under `.venv` automatically, so you always
invoke it as plain `python3 apkfleet.py`.

### On adb

Distribution `adb` packages often lag upstream, which causes strange failures
against current Android releases. Prefer Google's platform-tools:

```bash
mkdir -p ~/android-tools && cd ~/android-tools
curl -fsSLO https://dl.google.com/android/repository/platform-tools-latest-linux.zip
unzip -oq platform-tools-latest-linux.zip
echo 'export PATH="$HOME/android-tools/platform-tools:$PATH"' >> ~/.bashrc
```

On Debian/Ubuntu also install `android-sdk-platform-tools-common`, which ships
the udev rules that let a non-root user talk to an attached device. Without it
every device reports `no permissions`.

## Usage

```bash
apkfleet.py --check              # show the plan, install nothing
apkfleet.py                      # install onto the single attached device
apkfleet.py --all                # every attached device, in parallel
apkfleet.py --all --jobs 10      # ...ten at a time
apkfleet.py --serial R3CT90XXXXX  # one specific device
apkfleet.py /path/to/bundle      # a bundle elsewhere
```

| Flag | Effect |
|---|---|
| `--check` | Print the plan and signature report. Installs nothing. |
| `--all` | Every attached device, in parallel. |
| `--jobs N` | Concurrency (default 6). |
| `--force` | Reinstall packages already present. |
| `--grant` | Grant runtime permissions at install time (`adb install -g`). |
| `--downgrade` | Allow install over a newer version. |
| `--launch` | Launch the first package in the order when finished. |
| `--serial X` | Target one device. |
| `--order F` | Order file (default `order.txt` in the bundle root). |
| `--meta KEY` | Show a manifest `meta-data` value in the plan. Repeatable. |
| `--expect-single-signer` | Fail the check if the set has more than one signing certificate. |
| `--inventory P` | CSV log path (default `inventory.csv` in the bundle root). |
| `--timeout N` | Per-APK timeout in seconds (default 900). |

## Install order

Drop an `order.txt` in the bundle root. One glob per line, applied in
sequence; `#` starts a comment.

```
# Base application first.
base/*.apk

# Then extensions, in a deliberate sequence.
extensions/core-*.apk
extensions/*.apk

# Then everything not already matched.
**/*.apk
```

A file matched by an earlier pattern is never re-added by a later one, so a
catch-all `**/*.apk` at the end safely means "then everything else."

Without an order file, every `.apk` under the root is installed in sorted
order.

**Android does not care about the order of independent package installs.**
Order matters when one package reads another's presence at startup — install
the dependency before the application is first launched, not merely before the
dependent APK. If your packages have no such relationship, ordering is
cosmetic.

## What it does that `adb install` in a loop does not

- **Verifies against the device.** After installing, it asks the device's
  package manager what is actually present, rather than trusting adb's exit
  code. An APK that reports `Success` and is not on the device is reported.
- **Skips what is already there.** A device interrupted halfway resumes
  instead of re-transferring the whole set. `--force` overrides.
- **Runs devices in parallel.** Each `adb -s <serial>` is independent and the
  slow part is per-device package-manager work, so N devices take roughly as
  long as one. Measured on a 48-APK / 794 MB bundle over USB 3: **56 s for one
  device, 1.0 min for three, 1.1 min for four.** Worst-case time on the single
  large APK was 19.9 s at three devices and 20.1 s at four — adding devices is
  close to free until the bus actually saturates. Output is line-locked and
  serial-prefixed.
- **Translates adb's error codes** into what to actually do about them.
- **Logs an inventory.** One CSV row per device per run, appended.
- **Reports signing certificates.** Groups the set by signer so you can see at
  a glance whether it is internally consistent.

## Inventory

`inventory.csv` in the bundle root, appended and never overwritten:

```
timestamp,serial,model,android,build,imei,installed,skipped,failed,missing,seconds,result
```

Grep a serial to answer "has this device been done?".

**`inventory.csv` contains device serial numbers.** It is in `.gitignore` for
that reason. Do not commit it.

## Signing certificates

`--check` groups the set by signing certificate. A mixed set is not inherently
wrong — vendors routinely sign an application with one key and its add-ons
with another. What is worth noticing is an unexpected number of distinct
signers, or a lone APK whose key matches nothing else in the set.

`--expect-single-signer` turns "everything is signed by one key" into an
enforced precondition for bundles where that should hold.

## Known limits

- **One RSA authorization tap per device.** The first time a device sees your
  workstation it shows a fingerprint dialog that a human must accept. This is
  Android's security model; there is no workaround short of device-owner
  enrollment, which requires a factory reset.
- **IMEI and phone number are not readable over adb** on Android 10 and later.
  They require `READ_PRIVILEGED_PHONE_STATE`, which the adb shell user does
  not hold. The legacy property paths are attempted for older devices; the
  column is blank when the OS refuses.
- **Vendor blockers must be disabled by hand.** Samsung's Auto Blocker, on by
  default on recent One UI releases, blocks both sideloaded installs and USB
  commands. So does "Verify apps over USB" in Developer options.
- **First-run wizards and permission prompts are manual.** `--grant` can
  pre-grant runtime permissions declared in the manifest, which removes some
  of this. Test it on one device before relying on it across a fleet.

## Device preparation

Per device, before any install. Order matters — vendor blockers will prevent
the later steps.

1. Samsung: **Settings → Security and privacy → Auto Blocker → OFF**
2. **Settings → About phone → Software information → tap Build number 7×**
3. **Settings → Developer options → USB debugging → ON**
4. **Settings → Developer options → Verify apps over USB → OFF** (if present)
5. **Settings → Developer options → Default USB configuration → File transfer**
   Without this the device reverts to charging-only on every reconnect.
6. Connect by USB, accept the RSA prompt, tick "Always allow from this
   computer." The dialog only appears on an unlocked screen.

Confirm with `adb devices -l`:

| Output | Cause |
|---|---|
| `device` | Ready. |
| `unauthorized` | RSA dialog not accepted. Unlock and look for it. |
| `no permissions` | udev. `sudo udevadm control --reload-rules && sudo udevadm trigger`, replug. |
| *(empty)* | USB debugging off, a vendor blocker, or a **charge-only cable**. |

A cable with no data lines is the most common cause of the empty case and
looks nothing like a cable problem. Swap the cable before changing settings.

Use a **powered USB 3 hub** for batches. Unpowered hubs brown out under charge
draw and drop devices mid-install.

## License

MIT. See [LICENSE](LICENSE).
