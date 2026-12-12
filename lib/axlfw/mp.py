"""The MP services boot check: a procedure on an application processor.

tests/mp-probe/ holds a UEFI application, MpProbe.efi (build.sh builds it
for each arch, out of tree), that finds EFI_MP_SERVICES_PROTOCOL and runs a
procedure on an AP with StartupThisAP, first in blocking mode, then in
non-blocking mode (a WaitEvent), printing what each returned and where the
procedure ran. Run from the Shell, so after ReadyToBoot, in a boot with
`-smp 2` (boot.qemu_argv's), on every image set:

- AARCH64 (ArmPsciMpServicesDxe, built with MP_SERVICES_ENABLE from r6):
  with no knob the non-blocking call is refused, EFI_UNSUPPORTED, as the PI
  spec says it must be after ReadyToBoot (the control); with the fw_cfg
  knob KNOB true (patch 0022) it runs, and the WaitEvent is signalled.
- X64 (CpuDxe's MpInitLib): the non-blocking call runs with no knob; that
  driver does not enforce the refusal. Booted once, without the knob.

Both arches: the blocking call must run the procedure on the AP the probe
targeted. A non-blocking Success must also show overlap: the procedure
waits (bounded) for the BSP to say StartupThisAP has returned, so a driver
that ran it to completion before returning prints NO_OVERLAP and fails.

docs/DESIGN.md §4.49.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from axlfw import boot

APP = "MpProbe.efi"
# The QEMU fw_cfg boolean that keeps ArmPsciMpServicesDxe's non-blocking
# mode allowed after ReadyToBoot (patch 0022). Read with QemuFwCfgParseBool,
# as patch 0021's knob: absent, false or unparsable, the spec's refusal.
KNOB = "opt/com.aximcode/MpNonBlockingAfterReadyToBoot"
# Per arch, the boots, each on a vars copy of its own: its name, the knob's
# value (None: not given) and the status the non-blocking StartupThisAP
# must return. AARCH64's boot without the knob is the control.
BOOTS: dict[str, tuple[tuple[str, str | None, str], ...]] = {
    "x64": (("absent", None, "Success"),),
    "aarch64": (("absent", None, "Unsupported"), ("y", "y", "Success")),
}
# How many processors `-smp 2` gives.
PROCESSORS = 2
_PREFIX = "axlfw-mp: "
_HEAD = re.compile(r"processors (\d+) enabled (\d+) bsp (\d+) ap (\d+)")
# A status is PrintLib's %r text, which may hold spaces ("Not Started").
# A non-blocking call that returned Success also says whether its procedure
# was still running when StartupThisAP returned (OVERLAPPED): the procedure
# waits, bounded, for the BSP to say the call has returned, so a driver that
# ran it to completion before returning shows NO_OVERLAP instead.
OVERLAPPED = "overlapped"
NO_OVERLAP = "no-overlap"
_CALL = re.compile(
    rf"(blocking|non-blocking) (.+?)(?: on (\d+|none)(?: ({OVERLAPPED}|{NO_OVERLAP}))?| (no signal within \d+ s))?"
)


@dataclass(frozen=True)
class Call:
    """One StartupThisAP: its status as the Shell's %r prints it, and the
    processor the procedure ran on (None: it did not run; not_waited: no
    signal came, so where it ran was not read; overlap: OVERLAPPED or
    NO_OVERLAP for a non-blocking call, None when not printed)."""

    status: str
    ran_on: int | None
    not_waited: str | None = None
    overlap: str | None = None


@dataclass(frozen=True)
class Probe:
    """What MpProbe.efi printed."""

    processors: int
    enabled: int
    bsp: int
    ap: int
    blocking: Call
    non_blocking: Call


def app(ws: Path, toolchain: str, arch: str) -> Path:
    """Where build.sh's build of MpProbe.efi for arch is."""
    return ws / "Build" / "AxlFwMp" / f"DEBUG_{toolchain}" / arch.upper() / APP


def argv(base: list[str], knob: str | None) -> list[str]:
    """base (qemu_argv's) with the knob set to knob, unless it is None."""
    return base if knob is None else [*base, "-fw_cfg", f"name={KNOB},string={knob}"]


def _call(line: str, kind: str) -> Call:
    m = _CALL.fullmatch(line)
    if not m or m.group(1) != kind:
        msg = f"not a {kind} line: {line!r}"
        raise boot.BootError(msg)
    on = m.group(3)
    if m.group(5) is not None:
        return Call(m.group(2), None, m.group(5))
    if on is None and (kind == "blocking" or m.group(2) == "Success"):
        msg = f"a {kind} line with no processor: {line!r}"
        raise boot.BootError(msg)
    return Call(m.group(2), None if on in (None, "none") else int(on), overlap=m.group(4))


def parse(out: str) -> Probe:
    """MpProbe.efi's output, read strictly. BootError if it found no
    protocol, failed before its calls, or printed anything else."""
    lines = [x[len(_PREFIX) :].rstrip("\r") for x in out.split("\n") if x.startswith(_PREFIX)]
    if lines[-1:] != ["done"]:
        msg = f"{APP} did not finish (no `{_PREFIX}done`): {lines}"
        raise boot.BootError(msg)
    if len(lines) != 4:
        msg = f"{APP} said: {'; '.join(lines[:-1])}"
        raise boot.BootError(msg)
    head = _HEAD.fullmatch(lines[0])
    if not head:
        msg = f"{APP} said: {lines[0]}"
        raise boot.BootError(msg)
    processors, enabled, bsp, ap = (int(x) for x in head.groups())
    return Probe(processors, enabled, bsp, ap, _call(lines[1], "blocking"), _call(lines[2], "non-blocking"))


def probe(g: boot.Guest) -> Probe:
    """Run MpProbe.efi at the Shell's prompt; what it printed."""
    return parse(g.command(f"fs0:\\{APP}"))


def _ran(c: Call, p: Probe) -> str | None:
    """Why c's procedure did not run on the AP the probe targeted; None if
    it did."""
    if c.not_waited is not None:
        return f"returned {c.status}, then {c.not_waited}"
    if c.ran_on is None:
        return f"returned {c.status}, the procedure never ran"
    if c.ran_on == p.bsp:
        return f"returned {c.status}, the procedure ran on the BSP ({p.bsp})"
    if c.ran_on != p.ap:
        return f"returned {c.status}, the procedure ran on {c.ran_on}, not the target AP {p.ap}"
    return None


def problem(p: Probe, non_blocking: str) -> str | None:
    """What is wrong with p, when the non-blocking call must return
    non_blocking; None if nothing."""
    if (p.processors, p.enabled) != (PROCESSORS, PROCESSORS):
        return f"{p.processors} processors, {p.enabled} enabled; -smp {PROCESSORS} gives {PROCESSORS}"
    if p.blocking.status != "Success":
        return f"the blocking StartupThisAP returned {p.blocking.status}"
    why = _ran(p.blocking, p)
    if why is not None:
        return f"the blocking StartupThisAP {why}"
    if p.non_blocking.status != non_blocking:
        return f"the non-blocking StartupThisAP returned {p.non_blocking.status}, not {non_blocking}"
    if non_blocking == "Success":
        why = _ran(p.non_blocking, p)
        if why is not None:
            return f"the non-blocking StartupThisAP {why}"
        if p.non_blocking.overlap is None:
            return "the non-blocking StartupThisAP returned Success with no overlap token: whether it blocked is unknown"
        if p.non_blocking.overlap != OVERLAPPED:
            return (
                "the non-blocking StartupThisAP returned Success only after the procedure had ended"
                f" ({p.non_blocking.overlap}): it blocked"
            )
    return None


def check(s: boot.ImageSet, probe_app: Path, qemu_dir: Path | None, workdir: Path, timeout: float) -> boot.Result:
    """Boot s per BOOTS[s.arch], run MpProbe.efi in each.

    The result's facts: {"mp_startup": {boot: {"blocking": status,
    "non_blocking": status} or None}}, None for a boot that did not read it.
    """
    result = boot.Result()
    facts: dict[str, dict[str, str] | None] = {}
    result.facts["mp_startup"] = facts
    workdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=workdir) as tmp, tempfile.TemporaryDirectory(prefix="axlfw-") as socks:
        t = Path(tmp)
        esp = t / "esp"
        (esp / "EFI" / "BOOT").mkdir(parents=True)
        shutil.copyfile(s.shell, esp / "EFI" / "BOOT" / boot.BOOT_FILE[s.arch])
        shutil.copyfile(probe_app, esp / APP)
        for name, knob, non_blocking in BOOTS[s.arch]:
            facts[name] = None
            vars_copy = t / f"vars-{name}.fd"
            shutil.copyfile(s.vars, vars_copy)
            setting = f"{KNOB} not given" if knob is None else f"{KNOB}={knob}"
            label = f"{s.arch} {s.flavour}: the MP check, {setting}"
            try:
                g = boot.Guest(
                    argv(boot.qemu_argv(qemu_dir, s, vars_copy, esp), knob),
                    workdir,
                    Path(socks),
                    f"{s.arch}-{s.flavour.lower()}-mp-{name}",
                    timeout,
                )
            except boot.BootError as err:
                result.problems.append(f"{label}: {err}")
                continue
            try:
                g.prompt()
                p = probe(g)
            except boot.BootError as err:
                result.problems.append(f"{label}: {err}")
            else:
                facts[name] = {"blocking": p.blocking.status, "non_blocking": p.non_blocking.status}
                why = problem(p, non_blocking)
                if why is not None:
                    result.problems.append(f"{label}: {why}")
            finally:
                g.close()
    return result
