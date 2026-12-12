"""Assemble a release from a finished build, and re-check an unpacked one.

The release (docs/DESIGN.md §4.15 for the walker that checks it, and
docs/RELEASE-FORMAT.md for the consumers' contract):

    axl-firmware-<release>/
      x64/{code.fd,vars.fd,Shell_X64.efi}              DEBUG, the default
      aarch64/{code.fd,vars.fd,Shell_AARCH64.efi}      DEBUG
      release/x64/...  release/aarch64/...             RELEASE
      guarded/x64/...  guarded/aarch64/...             GUARDED (no descriptor)
      descriptors/10-axl-firmware-<release>-<arch>.json          DEBUG
      descriptors/20-axl-firmware-<release>-release-<arch>.json  RELEASE
      manifest.json  LICENSES/  patches/

Descriptors in the tarball name their images relative to that directory;
the install makes them absolute. GUARDED, DEBUG with the heap guard, has
none, so no descriptor search can pick it (DESIGN §4.34).
"""

from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from axlfw import boot, checks, fv, guard, install, isa, mp, netfs, tpm, volinfo, licenses as lic_mod

FORMAT = 2
AARCH64_FLASH = 64 * 1024 * 1024
FLAGS_FROM = (
    "QEMU v10.0.0 roms/edk2-build.config, plus edk2-stable202408's front page "
    "(PcdBootManagerMenuFile, PcdSetupConOut*, PcdSetupVideo*)"
)


@dataclass(frozen=True)
class Image:
    """One arch and flavour: where its build is, and where it goes."""

    arch: str
    flavour: str

    @property
    def dir(self) -> str:
        """Its directory in the release."""
        return self.arch if self.flavour == "DEBUG" else f"{self.flavour.lower()}/{self.arch}"

    @property
    def target(self) -> str:
        """Its edk2 build target: GUARDED is a DEBUG build."""
        return checks.target(self.flavour)

    @property
    def described(self) -> bool:
        """Whether it has a QEMU firmware descriptor: GUARDED has none."""
        return self.flavour != "GUARDED"

    @property
    def shell(self) -> str:
        """The Shell's file name."""
        return Path(self.files["shell"]).name

    @property
    def files(self) -> dict[str, str]:
        """Its code, vars and Shell, relative to the release: the manifest's paths."""
        return install.image_files(self.dir)

    @property
    def machine(self) -> str:
        """QEMU's machine type."""
        return "q35" if self.arch == "x64" else "virt"

    @property
    def platform(self) -> str:
        """The DSC it is built from."""
        return "OvmfPkg/OvmfPkgX64.dsc" if self.arch == "x64" else "ArmVirtPkg/ArmVirtQemu.dsc"

    @property
    def name(self) -> str:
        """Its name on build.sh's command line (`--only`): arch:FLAVOUR."""
        return f"{self.arch}:{self.flavour}"

    def workspace(self, ws: Path) -> Path:
        """Its edk2 workspace, one per set (build.sh): ws/sets/<arch>-<flavour>,
        with a Conf and a Build of its own, so that sets build at once, and
        GUARDED's DEBUG build apart from DEBUG's (a DSC's OUTPUT_DIRECTORY
        cannot be set from the command line). DESIGN §4.47."""
        return ws / "sets" / f"{self.arch}-{self.flavour.lower()}"

    def build(self, ws: Path, toolchain: str) -> Path:
        """Its edk2 build directory."""
        out = "OvmfX64" if self.arch == "x64" else "ArmVirtQemu-AArch64"
        return self.workspace(ws) / "Build" / out / f"{self.target}_{toolchain}"

    def descriptor(self, release: str) -> str:
        """Its QEMU firmware descriptor's file name: DEBUG first by name.

        Only for an image that has one (described)."""
        if not self.described:
            msg = f"{self.dir}: no descriptor"
            raise ValueError(msg)
        return install.descriptor_name(self.dir, release)

    def report(self, ws: Path) -> Path:
        """edk2's build report of its build (build.sh: -y, -Y LIBRARY -Y FLASH)."""
        return ws / f"report-{lic_mod.EDK2_ARCH[self.arch]}-{self.flavour}.txt"


IMAGES = tuple(Image(a, f) for f in checks.FLAVOURS for a in checks.ARCHES)
# The images with a descriptor: every one but GUARDED.
DESCRIBED = tuple(img for img in IMAGES if img.described)
# Per arch, the image a consumer ships to real hardware: the Shell and
# firmware deployed onto physical machines, where a DEBUG build's ASSERT can
# halt the box. Each must be its arch's RELEASE image (check_hardware_images;
# DESIGN §4.27). default_flavour, what QEMU guests boot, stays DEBUG.
HARDWARE_IMAGES = {"x64": "release/x64", "aarch64": "release/aarch64"}


def apps_workspace(ws: Path) -> Path:
    """The boot checks' guest applications' edk2 workspace (build.sh)."""
    return ws / "apps"


def select(names: list[str]) -> tuple[Image, ...]:
    """The image sets named (`--only`'s arch:FLAVOUR), in IMAGES' order.

    ValueError for a name that is no set, or none named.
    """
    by_name = {img.name: img for img in IMAGES}
    unknown = [n for n in names if n not in by_name]
    if unknown or not names:
        msg = f"--only: {', '.join(repr(n) for n in unknown) or 'no set'}: the sets are {', '.join(by_name)}"
        raise ValueError(msg)
    return tuple(img for img in IMAGES if img.name in names)


def check_hardware_images(value: object, images: dict[str, object]) -> list[str]:
    """The manifest's hardware_images against its images: one per arch, RELEASE.

    value is the field as the manifest holds it (None when absent); images
    the manifest's images, each an object with its arch and flavour. Every
    entry must name one of images, of the entry's own arch, whose flavour is
    RELEASE; and there is one entry per arch.
    """
    if value is None:
        return ["manifest: no hardware_images"]
    hardware = install.json_object(value)
    if hardware is None:
        return [f"hardware_images: {value!r} is not an object"]
    problems: list[str] = []
    if sorted(hardware) != sorted(checks.ARCHES):
        problems.append(f"hardware_images: arches {sorted(hardware)}, not {sorted(checks.ARCHES)}")
    for arch, d in hardware.items():
        entry = install.json_object(images.get(d)) if isinstance(d, str) else None
        if entry is None:
            problems.append(f"hardware_images.{arch}: {d!r} is not an image of the release")
        elif entry.get("arch") != arch:
            problems.append(f"hardware_images.{arch}: {d!r} is an image of arch {entry.get('arch')!r}")
        elif entry.get("flavour") != "RELEASE":
            problems.append(f"hardware_images.{arch}: {d!r} is of flavour {entry.get('flavour')!r}, not RELEASE")
    return problems


def sha256(path: Path) -> str:
    """The file's sha256, hex."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def file_entry(root: Path, rel: str) -> dict[str, object]:
    """A file's manifest entry: path, size, sha256."""
    p = root / rel
    return {"path": rel, "size": p.stat().st_size, "sha256": sha256(p)}


def features(img: Image) -> list[str]:
    """The descriptor's features: only what the build has (install.features)."""
    return install.features(img.dir)


def descriptor(img: Image, release: str, tag: str, commit: str, root: str) -> dict[str, object]:
    """The QEMU firmware descriptor of img (install.descriptor)."""
    return install.descriptor(img.dir, release, tag, commit, root)


def _json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def package_roots(ws: Path, src: Path) -> list[Path]:
    """The package roots in PACKAGES_PATH order: the patched overlay, then the source."""
    return [ws / "overlay", src]


def stage_images(ws: Path, toolchain: str, stage: Path, images: tuple[Image, ...] = IMAGES) -> list[str]:
    """Copy each image set into stage; pad AARCH64's to its 64 MiB banks."""
    problems: list[str] = []
    for img in images:
        b = img.build(ws, toolchain)
        d = stage / img.dir
        d.mkdir(parents=True)
        arch_dir = "X64" if img.arch == "x64" else "AARCH64"
        code, vars_ = ("OVMF_CODE.fd", "OVMF_VARS.fd") if img.arch == "x64" else ("QEMU_EFI.fd", "QEMU_VARS.fd")
        shutil.copyfile(b / "FV" / code, d / "code.fd")
        shutil.copyfile(b / "FV" / vars_, d / "vars.fd")
        shutil.copyfile(b / arch_dir / "Shell.efi", d / img.shell)
        if img.arch == "aarch64":
            # QEMU's pad1/pad2: a virt machine's pflash banks are 64 MiB; an
            # image larger than that is refused, not cut.
            for f in (d / "code.fd", d / "vars.fd"):
                size = f.stat().st_size
                if size > AARCH64_FLASH:
                    problems.append(f"{f}: {size} bytes, larger than its 64 MiB flash bank")
                    continue
                with f.open("r+b") as fh:
                    fh.truncate(AARCH64_FLASH)
    return problems


# Licence files a submodule may name otherwise than LICENSE*, COPYING*,
# NOTICE* or LICENCE*: a dual-licensed part's (libfdt's two are named for
# their licences).
LICENSE_FILES = {sub: tuple(choice) for sub, choice in lic_mod.DUAL.items()}


def licenses(src: Path, ws: Path, stage: Path) -> tuple[list[str], list[str]]:
    """edk2's licence, and each bundled third-party part's that the build used.

    A submodule counts as built in when a module's makefile (GNUmakefile,
    with GCC) names a path in it. Returns the files copied, relative to
    stage, and the problems: a built-in part with no licence file found.
    """
    out = stage / "LICENSES"
    out.mkdir()
    shutil.copyfile(src / "License.txt", out / "edk2-License.txt")
    copied = ["LICENSES/edk2-License.txt"]
    problems: list[str] = []
    # Every build's makefiles: the sets' and the guest applications'.
    builds = [img.workspace(ws) / "Build" for img in IMAGES] + [apps_workspace(ws) / "Build"]
    makefiles = [p.read_text(errors="replace") for b in builds for p in b.rglob("GNUmakefile")]
    if not makefiles:
        return copied, [f"{ws}: no module GNUmakefile in any build, so the parts built in are unknown"]
    for sub in submodule_paths(src):
        if not any(f"{sub}/" in m for m in makefiles):
            continue
        names = sorted(
            p
            for p in (src / sub).iterdir()
            if p.is_file()
            and (
                p.name.upper().startswith(("LICENSE", "COPYING", "NOTICE", "LICENCE"))
                or p.name in LICENSE_FILES.get(sub, ())
            )
        )
        if not names:
            problems.append(f"{src / sub}: built in, but no licence file found")
            continue
        dest = out / sub.replace("/", "_")
        dest.mkdir()
        for p in names:
            shutil.copyfile(p, dest / p.name)
            copied.append(f"LICENSES/{dest.name}/{p.name}")
    return copied, problems


def submodule_paths(src: Path) -> list[str]:
    """The submodules' paths in the edk2 tree, from its .gitmodules, sorted."""
    gitmodules = (src / ".gitmodules").read_text()
    return sorted(
        line.split("=", 1)[1].strip()
        for line in gitmodules.splitlines()
        if re.match(r"^\s*path\s*=", line)
    )


def image_licenses(
    ws: Path, src: Path, toolchain: str, top: list[str], stage: Path
) -> tuple[dict[str, list[dict[str, object]]], list[str]]:
    """Each image's licence list, from its build report, and checked.

    The list names the files, among top, of the parts its code FD's modules
    compile from their INFs' [Sources] and their libraries' (the report's
    route, lic_mod.image_parts). The check holds it against the parts the
    build's objects were compiled from (lic_mod.compiled_parts, another
    route), so a part the derivation misses is a failure.
    """
    roots = package_roots(ws, src)
    subs = submodule_paths(src)
    out: dict[str, list[dict[str, object]]] = {}
    problems: list[str] = []
    for img in IMAGES:
        path = img.report(ws)
        try:
            report = lic_mod.parse_report(path.read_text(errors="replace"))
        except (OSError, lic_mod.ReportError) as err:
            problems.append(f"{img.dir}: the build report {path}: {err}")
            continue
        fd, arch = lic_mod.CODE_FD[img.arch], lic_mod.EDK2_ARCH[img.arch]
        parts, more = lic_mod.image_parts(report, fd, roots, subs, arch)
        compiled, also = lic_mod.compiled_parts(report, fd, img.build(ws, toolchain) / arch, roots, subs)
        problems += [f"{img.dir}: {x}" for x in more + also]
        listed = lic_mod.image_licenses(parts, top)
        problems += [f"{img.dir}: {x}" for x in lic_mod.missing_texts(parts, top)]
        problems += lic_mod.check_image_licenses(img.dir, listed, top, stage, compiled)
        out[img.dir] = listed
    return out, problems


# The symbols a debugger needs first: the DXE core, BDS and the Shell.
SYMBOLS_REQUIRED = ("DxeCore.debug", "BdsDxe.debug", "Shell.debug")


def check_symbols(dest: Path) -> list[str]:
    """An arch's symbols: the core modules' ELF .debug files and FV maps."""
    problems: list[str] = []
    for name in SYMBOLS_REQUIRED:
        f = dest / name
        if not f.is_file():
            problems.append(f"{dest}: no {name}")
        elif f.read_bytes()[:4] != b"\x7fELF":
            problems.append(f"{f}: not an ELF file")
    if not list((dest / "FV").glob("*.Fv.map")):
        problems.append(f"{dest}/FV: no firmware-volume maps")
    return problems


def static_checks(stage: Path, images: tuple[Image, ...] = IMAGES) -> tuple[dict[str, dict[str, object]], list[str]]:
    """The image and Shell checks of every image set in stage."""
    verified: dict[str, dict[str, object]] = {}
    problems: list[str] = []
    for img in images:
        d = stage / img.dir
        problems += checks.check_image(img.arch, d / "code.fd")
        problems += checks.check_shell(img.arch, d / img.shell)
        verified[img.dir] = {
            "by": "uefi_firmware 1.17 (lib/axlfw/fv.py)",
            "drivers": [{"name": x.name, "guid": x.guid} for x in checks.drivers(img.arch)],
            "absent": [{"name": x.name, "guid": x.guid} for x in checks.ABSENT],
        }
    return verified, problems


def volinfo_checks(ws: Path, toolchain: str, stage: Path, images: tuple[Image, ...] = IMAGES) -> list[str]:
    """Each code image read a second way, by the build's VolInfo: the same files.

    VolInfo is the workspace's own (BaseTools/BinWrappers/PosixLike, never
    a host copy), given the GuidedSectionTools.txt its image's build wrote;
    its set of FFS file GUIDs must equal the FV walker's (DESIGN §4.23).
    """
    bin_dir = ws / "BaseTools" / "BinWrappers" / "PosixLike"
    problems: list[str] = []
    for img in images:
        code = stage / img.dir / "code.fd"
        tools = img.build(ws, toolchain) / "FV" / "GuidedSectionTools.txt"
        try:
            walker = fv.image_guids(code)
            second = volinfo.image_guids(code, tools, bin_dir)
        except (OSError, fv.NotAnImageError, volinfo.VolInfoError) as err:
            problems.append(f"{img.dir}: the VolInfo cross-check: {err}")
            continue
        problems += volinfo.compare(code, walker, second)
    return problems


def isa_checks(
    ws: Path, src: Path, toolchain: str, images: tuple[Image, ...] = IMAGES
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Every X64 module in each X64 code FD built for baseline x86-64 (isa.py).

    The modules are those of the FD's volumes in the build's report; each
    is held to the pinned -march in its makefiles and to baseline
    instructions in its code (DESIGN §4.24). Returns the counts scanned
    per image and the problems.
    """
    roots = package_roots(ws, src)
    counts: dict[str, dict[str, int]] = {}
    problems: list[str] = []
    for img in images:
        if img.arch != "x64":
            continue
        path = img.report(ws)
        try:
            report = lic_mod.parse_report(path.read_text(errors="replace"))
        except (OSError, lic_mod.ReportError) as err:
            problems.append(f"{img.dir}: the build report {path}: {err}")
            continue
        arch_build = img.build(ws, toolchain) / lic_mod.EDK2_ARCH[img.arch]
        counts[img.dir], more = isa.check_baseline(report, lic_mod.CODE_FD[img.arch], arch_build, roots)
        problems += [f"{img.dir}: {x}" for x in more]
    return counts, problems


def _setting(name: str, default: str, kind: type[int] | type[float], what: str) -> int | float | str:
    """A positive number from the environment, or what is wrong with it."""
    value = os.environ.get(name, default)
    try:
        number = kind(value)
    except ValueError:
        number = 0
    return number if number > 0 and math.isfinite(number) else f"{name}={value!r}: not a positive {what}"


# The boot checks' guest applications, each built by build.sh for every
# arch (its guest_apps loop): name, then what needs it and where the build
# puts it.
APPS: dict[str, tuple[str, Callable[[Path, str, str], Path]]] = {
    guard.APP: ("the guard check", guard.app),
    tpm.APP: ("the TPM check", tpm.app),
    netfs.TCP_APP: ("the TCP reconnect check", netfs.tcp_app),
    netfs.VFS_APP: ("the virtio-fs check", netfs.vfs_app),
    mp.APP: ("the MP check", mp.app),
}


def guest_apps(ws: Path, toolchain: str, arches: tuple[str, ...] = checks.ARCHES) -> dict[str, dict[str, Path]]:
    """Where the build put each of APPS, per arch (those of arches)."""
    apps = apps_workspace(ws)
    return {name: {arch: locate(apps, toolchain, arch) for arch in arches} for name, (_, locate) in APPS.items()}


def arches_of(images: tuple[Image, ...]) -> tuple[str, ...]:
    """The arches of images, in checks.ARCHES' order."""
    return tuple(a for a in checks.ARCHES if any(img.arch == a for img in images))


def boot_checks(
    root: Path,
    tag: str,
    qemu_dir: Path | None,
    logs: Path,
    apps: dict[str, dict[str, Path]] | None = None,
    images: tuple[Image, ...] = IMAGES,
) -> tuple[dict[str, dict[str, object]], list[str]]:
    """Every image set's boot checks, AXLFW_BOOT_JOBS (default 2) at a time.

    Each set also boots with a TPM (tpm.check). apps, the guest
    applications (guest_apps: name, then arch), as the build has them;
    `build.sh check`, on a packed release, has none. With guard.APP, each
    DEBUG and GUARDED set also runs guard.check; with tpm.APP, the TPM boot
    also reads the PCRs; with netfs.TCP_APP and VFS_APP, each DEBUG and
    RELEASE set also runs netfs.check_tcp and, where virtiofsd is found
    (netfs.virtiofsd), netfs.check_vfs: without one, the virtio-fs
    check is skipped, said on stderr, unless AXLFW_REQUIRE_VIRTIOFS=1 makes
    that a problem. With mp.APP, each set also runs mp.check. A bad setting, a QEMU or swtpm not found, or an
    application missing is a problem before any boot. images, the sets to
    boot (all, but for `build.sh build --only`), and their arches' QEMU and
    applications.
    """
    jobs = _setting("AXLFW_BOOT_JOBS", "2", int, "whole number")
    timeout = _setting("AXLFW_BOOT_TIMEOUT", "180", float, "number of seconds")
    problems = [x for x in (jobs, timeout) if isinstance(x, str)]
    arches = arches_of(images)
    problems += boot.missing_qemu(qemu_dir, arches)
    problems += tpm.missing_swtpm()
    given = apps or {}
    for name, per in given.items():
        problems += [f"no {name} for {arch}, for {APPS[name][0]}" for arch in arches if arch not in per]
        problems += [f"{p}: no {name} for {APPS[name][0]}" for p in per.values() if not p.is_file()]
    problems += netfs.required_problems(netfs.VFS_APP in given)
    fsd = netfs.virtiofsd() if netfs.VFS_APP in given else None
    if netfs.VFS_APP in given:
        problems += netfs.virtiofsd_problems(fsd)
    if problems:
        return {}, problems
    assert not isinstance(jobs, str) and not isinstance(timeout, str)  # noqa: S101 - refused above
    if netfs.VFS_APP in given and fsd is None:
        print(
            f"SKIP: the virtio-fs boot check (patch 0011): no virtiofsd ({netfs.VIRTIOFSD_ENV}, PATH or"
            f" /usr/libexec/virtiofsd); {netfs.REQUIRE_ENV}=1 makes this a failure",
            file=sys.stderr,
            flush=True,
        )
    facts: dict[str, dict[str, object]] = {}

    def one(img: Image) -> boot.Result:
        d = root / img.dir
        s = boot.ImageSet(img.arch, img.flavour, d / "code.fd", d / "vars.fd", d / img.shell, tag)
        r = boot.run(s, qemu_dir, logs, timeout)
        if guard.APP in given and img.flavour in guard.FLAVOURS:
            g = guard.check(s, given[guard.APP][img.arch], qemu_dir, logs, timeout)
            r.facts.update(g.facts)
            r.problems += g.problems
        t = tpm.check(s, given.get(tpm.APP, {}).get(img.arch), qemu_dir, logs, timeout)
        r.facts.update(t.facts)
        r.problems += t.problems
        if img.flavour in netfs.FLAVOURS and netfs.TCP_APP in given:
            n = netfs.check_tcp(s, given[netfs.TCP_APP][img.arch], qemu_dir, logs, timeout)
            r.facts.update(n.facts)
            r.problems += n.problems
        if img.flavour in netfs.FLAVOURS and netfs.VFS_APP in given:
            if fsd is None:
                r.facts["vfs_race"] = "skipped"
            else:
                v = netfs.check_vfs(s, given[netfs.VFS_APP][img.arch], fsd, qemu_dir, logs, timeout)
                r.facts.update(v.facts)
                r.problems += v.problems
        if mp.APP in given:
            m = mp.check(s, given[mp.APP][img.arch], qemu_dir, logs, timeout)
            r.facts.update(m.facts)
            r.problems += m.problems
        return r

    with concurrent.futures.ThreadPoolExecutor(max_workers=int(jobs)) as pool:
        results = list(pool.map(one, images))
    for img, r in zip(images, results):
        facts[img.dir] = r.facts
        problems += r.problems
    return facts, problems


def _tar(out: Path, root: Path, prefix: str, epoch: int) -> None:
    """A reproducible tar.xz of root's files under prefix/."""
    with tarfile.open(out, "w:xz", preset=9) as tar:
        names = sorted(p for p in root.rglob("*"))
        for p in [root, *names]:
            rel = p.relative_to(root).as_posix()
            info = tar.gettarinfo(str(p), arcname=prefix if rel == "." else f"{prefix}/{rel}")
            info.mtime = epoch
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o755 if p.is_dir() else 0o644
            if p.is_file():
                with p.open("rb") as f:
                    tar.addfile(info, f)
            else:
                tar.addfile(info)


@dataclass
class Checked:
    """What the checks of a finished build found: its stage and facts."""

    stage: Path
    verified: dict[str, dict[str, object]]
    debug: dict[str, dict[str, object]]
    measured: dict[str, dict[str, object]]


def stage_and_check(a: AssembleArgs, images: tuple[Image, ...], every: bool) -> Checked | None:
    """Stage images and run every check on them, static then booted; None,
    the problems said, if any failed. every, a release's build (all of
    IMAGES): every patched file must also be compiled by some build; else
    (`--only`, some sets) that check cannot run. hardware_images reads no
    build, so it runs either way."""
    if a.stage.exists():
        shutil.rmtree(a.stage)
    stage = a.stage / (f"axl-firmware-{a.release}" if every else DEV_STAGE)
    stage.mkdir(parents=True)
    problems = stage_images(a.ws, a.toolchain, stage, images)
    verified, more = static_checks(stage, images)
    problems += more
    problems += volinfo_checks(a.ws, a.toolchain, stage, images)
    scanned, more = isa_checks(a.ws, a.src, a.toolchain, images)
    problems += more
    problems += check_hardware_images(
        HARDWARE_IMAGES, {img.dir: {"arch": img.arch, "flavour": img.flavour} for img in IMAGES}
    )
    debug: dict[str, dict[str, object]] = {}
    for img in images:
        facts, more = checks.build_facts(img.build(a.ws, a.toolchain), img.arch, img.flavour)
        debug[img.dir] = facts
        problems += more
    # --- r3 console: each patch applied, and compiled from the patched copy ---
    problems += checks.check_patches(
        a.patches,
        checks.REQUIRED_PATCHES,
        a.ws,
        a.src,
        [img.build(a.ws, a.toolchain) / lic_mod.EDK2_ARCH[img.arch] for img in images],
        every,
    )
    # --- end of r3 console ---
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
        return None
    print(
        "+ static checks passed: drivers, absent files, VolInfo agrees with the FV walker, Shells, AutoGen,"
        " X64 baseline instructions",
        flush=True,
    )
    for d, c in scanned.items():
        print(
            f"+ {d}: baseline x86-64 in {c['modules']} modules ({c['functions']} functions,"
            f" {c['instructions']} instructions; {c['libraries']} libraries' flags;"
            f" {c['without_code']} without compiled code)",
            flush=True,
        )
    apps = guest_apps(a.ws, a.toolchain, arches_of(images))
    measured, problems = boot_checks(stage, a.tag, a.qemu_dir, a.stage / "boot-logs", apps, images)
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
        if measured:
            print(f"(console transcripts in {a.stage / 'boot-logs'})", file=sys.stderr)
        return None
    print("+ boot checks passed", flush=True)
    return Checked(stage, verified, debug, measured)


# `build.sh build --only`'s stage directory: no release's name.
DEV_STAGE = "DEVELOPMENT-BUILD-NOT-A-RELEASE"


def dev_banner(images: tuple[Image, ...], passed: bool) -> str:
    """What `build.sh build --only` says at its end: loudly, not a release."""
    rule = "=" * 72
    verdict = "its checks passed" if passed else "its checks FAILED"
    return (
        f"{rule}\n"
        f"DEVELOPMENT BUILD (--only {','.join(img.name for img in images)}): NOT A RELEASE.\n"
        f"Only these sets were built and checked, and {verdict}; the check across sets\n"
        "(every patched file compiled by some build) did not run. Nothing was packed:\n"
        "dist/ holds no release, and none may be made from this build.\n"
        f"{rule}"
    )


def assemble(a: AssembleArgs) -> int:
    """Stage, check, measure, describe and pack a finished build; with
    a.only (`build.sh build --only`), stage and check those sets, and never
    pack."""
    if a.only:
        done = stage_and_check(a, a.only, every=False)
        print(dev_banner(a.only, done is not None), file=sys.stderr, flush=True)
        return 0 if done else 1
    done = stage_and_check(a, IMAGES, every=True)
    if done is None:
        return 1
    rel = a.release
    stage, verified, debug, measured = done.stage, done.verified, done.debug, done.measured

    (stage / "patches").mkdir()
    for p in a.patches:
        shutil.copyfile(p, stage / "patches" / p.name)
    lic, problems = licenses(a.src, a.ws, stage)
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
        return 1
    per_image, problems = image_licenses(a.ws, a.src, a.toolchain, lic, stage)
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
        return 1
    print("+ licence lists derived from the build reports and checked", flush=True)
    (stage / "descriptors").mkdir()
    for img in DESCRIBED:
        _json(stage / "descriptors" / img.descriptor(rel), descriptor(img, rel, a.tag, a.commit, ""))
    images: dict[str, object] = {}
    for img in IMAGES:
        d = img.dir
        dbg = debug[d]
        if img.target == "DEBUG":
            dbg["output"] = (
                "debugcon I/O port 0x402" if img.arch == "x64" else "the second PL011 UART, when QEMU has one"
            )
        if img.flavour == "DEBUG":
            dbg["descriptor_feature"] = "verbose-dynamic" if img.arch == "x64" else "verbose-static"
        m = measured[d]
        images[d] = {
            "arch": img.arch,
            "flavour": img.flavour,
            "machine": img.machine,
            "platform": img.platform,
            "defines": a.defines[img.arch].split(),
            "pcds": [
                f"PcdFirmwareVersionString=L{a.tag}\\0",
                f"PcdFirmwareReleaseDateString=L{a.release_date}\\0",
                *a.pcds[img.arch].split(),
                *(a.pcds.get("guarded", "").split() if img.flavour == "GUARDED" else []),
            ],
            **{key: file_entry(stage, rel_path) for key, rel_path in img.files.items()},
            "descriptor": f"descriptors/{img.descriptor(rel)}" if img.described else None,
            "debug": dbg,
            "secure_boot": False,
            "verified": verified[d],
            "measured": m,
            "licenses": per_image[d],
        }
    epoch = int(datetime.datetime.strptime(a.release_date, "%m/%d/%Y").replace(tzinfo=datetime.timezone.utc).timestamp())
    symbols: dict[str, str] = {}
    a.dist.mkdir(parents=True, exist_ok=True)
    for old in [*a.dist.glob("axl-firmware-*"), a.dist / "SHA256SUMS"]:
        old.unlink(missing_ok=True)
    for arch in checks.ARCHES:
        img = Image(arch, "DEBUG")
        b = img.build(a.ws, a.toolchain)
        sroot = a.stage / f"symbols-{arch}"
        dest = sroot / arch
        (dest / "FV").mkdir(parents=True)
        for f in sorted((b / arch.upper()).glob("*.debug")):
            shutil.copyfile(f, dest / f.name)
        for f in sorted((b / "FV").glob("*.Fv.map")):
            shutil.copyfile(f, dest / "FV" / f.name)
        problems = check_symbols(dest)
        if problems:
            print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
            return 1
        name = f"axl-firmware-{rel}-symbols-{arch}.tar.xz"
        _tar(a.dist / name, sroot, f"axl-firmware-{rel}-symbols-{arch}", epoch)
        symbols[arch] = name
    manifest: dict[str, object] = {
        "format": FORMAT,
        "release": rel,
        "edk2": {
            "tag": a.tag,
            "commit": a.commit,
            "url": a.url,
            "fixes": a.fixes,
            "patches": [{"name": p.name, "sha256": sha256(p)} for p in a.patches],
        },
        "flags_from": FLAGS_FROM,
        "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "built_by": {"how": a.built_by, "axl_firmware_commit": a.repo_commit, "uncommitted_changes": a.repo_dirty},
        "toolchain": a.toolchain,
        "compilers": a.compilers,
        "default_flavour": "DEBUG",
        "hardware_images": dict(HARDWARE_IMAGES),
        "images": images,
        "descriptors": [f"descriptors/{img.descriptor(rel)}" for img in DESCRIBED],
        "symbols": symbols,
        "licenses": lic,
    }
    _json(stage / "manifest.json", manifest)
    main = f"axl-firmware-{rel}.tar.xz"
    _tar(a.dist / main, stage, f"axl-firmware-{rel}", epoch)
    sums = "".join(f"{sha256(a.dist / n)}  {n}\n" for n in sorted([main, *symbols.values()]))
    (a.dist / "SHA256SUMS").write_text(sums)
    print(sums, end="")
    print(f"+ packed {a.dist}")
    return 0


@dataclass
class AssembleArgs:
    """assemble's inputs, from build.sh."""

    ws: Path
    src: Path
    dist: Path
    stage: Path
    release: str
    tag: str
    commit: str
    url: str
    fixes: list[str]
    toolchain: str
    release_date: str
    compilers: dict[str, str]
    defines: dict[str, str]
    pcds: dict[str, str]
    patches: list[Path]
    repo_commit: str
    repo_dirty: int
    built_by: str
    qemu_dir: Path | None
    # `build.sh build --only`: these sets only, checked, never packed.
    only: tuple[Image, ...] = ()


class ManifestError(Exception):
    """A manifest lacks a field, or has one of the wrong type."""


def _field(manifest: dict[str, object], dotted: str) -> object:
    """manifest's field at the dotted path; a ManifestError if there is none."""
    value: object = manifest
    for key in dotted.split("."):
        parent = install.json_object(value)
        value = parent.get(key) if parent is not None else None
    if value is None:
        msg = f"no {dotted}"
        raise ManifestError(msg)
    return value


def _text(manifest: dict[str, object], dotted: str) -> str:
    """manifest's string at the dotted path."""
    value = _field(manifest, dotted)
    if not isinstance(value, str):
        msg = f"{dotted} is {value!r}, not a string"
        raise ManifestError(msg)
    return value


def check(release_dir: Path, qemu_dir: Path | None, logs: Path) -> int:
    """Re-check an unpacked release: its files, images, descriptors and boots.

    Each image file must be where its set's directory says, and every set
    there. The measured text modes must equal the manifest's.
    """
    mpath = release_dir / "manifest.json"
    try:
        manifest = install.json_object(json.loads(mpath.read_text()))
        if manifest is None:
            msg = "not a JSON object"
            raise ManifestError(msg)
        rel = _text(manifest, "release")
        tag = _text(manifest, "edk2.tag")
        commit = _text(manifest, "edk2.commit")
        images = install.json_object(_field(manifest, "images"))
        if images is None:
            msg = f"images is {manifest['images']!r}, not an object"
            raise ManifestError(msg)
    except (OSError, ValueError, ManifestError) as err:
        print(f"FAIL: {mpath}: {err}", file=sys.stderr)
        return 1
    problems: list[str] = []
    top_raw = manifest.get("licenses")
    top_list = cast("list[object]", top_raw) if isinstance(top_raw, list) else []
    top = [x for x in top_list if isinstance(x, str)]
    if not top or len(top) != len(top_list):
        problems.append(f"manifest licenses {top_raw!r}: not a list of paths")
    if manifest.get("format") != FORMAT:
        problems.append(f"manifest format {manifest.get('format')!r}, not {FORMAT}")
    if sorted(images) != sorted(img.dir for img in IMAGES):
        problems.append(f"manifest images {sorted(images)}, not {sorted(img.dir for img in IMAGES)}")
    problems += check_hardware_images(manifest.get("hardware_images"), images)
    # --- r3 console: every required patch listed as applied ---
    edk2 = install.json_object(manifest.get("edk2")) or {}
    listed = edk2.get("patches")
    entries = [install.json_object(x) for x in cast("list[object]", listed)] if isinstance(listed, list) else []
    names = [x.get("name") for x in entries if x is not None]
    missing = checks.missing_patches([n for n in names if isinstance(n, str)], checks.REQUIRED_PATCHES)
    problems += [f"manifest edk2.patches: {x}" for x in missing]
    # --- end of r3 console ---
    for img in IMAGES:
        if img.dir not in images:
            continue  # said above
        entry = install.json_object(images[img.dir])
        if entry is None:
            problems.append(f"{img.dir}: the manifest's entry is {images[img.dir]!r}, not an object")
            continue
        for key, want in img.files.items():
            f = install.json_object(entry.get(key)) or {}
            got = f.get("path")
            if got != want:
                problems.append(f"{img.dir}: the manifest's {key} is {got!r}, not {want!r}")
                continue
            path = release_dir / want
            if not path.is_file() or path.stat().st_size != f.get("size") or sha256(path) != f.get("sha256"):
                problems.append(f"{path}: not the manifest's {key} (size or sha256)")
        if entry.get("flavour") != img.flavour or entry.get("arch") != img.arch:
            problems.append(f"{img.dir}: the manifest says {entry.get('arch')} {entry.get('flavour')}")
        if img.described:
            name = release_dir / "descriptors" / img.descriptor(rel)
            try:
                got = json.loads(name.read_text())
            except (OSError, ValueError) as err:
                problems.append(f"{name}: {err}")
            else:
                if got != descriptor(img, rel, tag, commit, ""):
                    problems.append(f"{name}: not the descriptor of {img.dir}")
        elif entry.get("descriptor") is not None:
            problems.append(f"{img.dir}: the manifest names a descriptor, {entry.get('descriptor')!r}; it has none")
        problems += lic_mod.check_image_licenses(img.dir, entry.get("licenses"), top, release_dir, None)
        problems += checks.check_image(img.arch, release_dir / img.dir / "code.fd")
        problems += checks.check_shell(img.arch, release_dir / img.dir / img.shell)
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
        return 1
    measured, problems = boot_checks(release_dir, tag, qemu_dir, logs)
    for img in IMAGES:
        if img.dir not in measured:
            continue  # the boots did not run: said
        recorded = install.json_object((install.json_object(images[img.dir]) or {}).get("measured")) or {}
        want = recorded.get("text_modes")
        got = measured[img.dir].get("text_modes")
        if got != want:
            problems.append(f"{img.dir}: text modes measured {json.dumps(got)}, the manifest says {json.dumps(want)}")
    if problems:
        print("\n".join(f"FAIL: {p}" for p in problems), file=sys.stderr)
        if measured:
            print(f"(console transcripts in {logs})", file=sys.stderr)
        return 1
    print(f"{release_dir}: every check passed")
    return 0

