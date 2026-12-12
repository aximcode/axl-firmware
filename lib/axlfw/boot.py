"""The release's boot checks: one image set booted in QEMU, its Shell driven
over the serial console.

Per arch and flavour, seven boots, one more per machine of its arch's
WARM_RESET_MACHINES, on X64 one per ERR_OUT_BOOTS, and on AARCH64 one per
CPU model, each from a FAT disk whose removable path holds the release's
own Shell:

- serial only: the Shell's `mode` list; MP services published (`dh -p
  MpService`, with -smp 2); a variable written (`setvar -nv`),
  a reset (`reset`: a cold one, despite the fact's name
  `nv_after_warm_reset`), the variable read back (`dmpstore`); SMBIOS type 0's BIOS
  version (`smbiosview -t 0`); X64's debugcon output; then `reset -s`;
- std-VGA, a new QEMU on the same vars file: the variable read back after
  a cold start; the `mode` list; the GOP's resolution (a screendump); then
  the Shell's `exit`, which must reach the front page;
- virtio-gpu: the `mode` list;
- bochs-display, without its EDID: the `mode` list, and the GOP
  QemuVideoDxe gives it (its driver managing a device, and a screendump at
  the firmware's default resolution);
- serial only, again: a script that ticks for a minute, broken by a
  serial Ctrl-C (0x03), which must bring the prompt back within
  CTRL_C_BOUND (patch 0004);
- serial only, again: a serial DEL (0x7f) typed at the prompt must erase
  the character before it (VT-UTF8 on both arches); then the ticks script
  paused by a serial Ctrl-S (0x13), which must stop its ticks for
  CTRL_S_QUIET seconds, resumed by a key, then broken by a Ctrl-C (patch
  0007);
- a NIC and virtio-rng, on a CPU with no RNG instruction: `reconnect -r`,
  which must come back with no ASSERT and the network working (patch
  0015).
- per machine (X64 q35 and pc, each with and without the i8042; AARCH64
  virt): `reset -w`, which must restart the firmware into a new Shell
  (patch 0020).
- X64, std-VGA and serial, the fw_cfg knob ERR_OUT_KNOB false, absent,
  true, false again, then (once the guest has written an ErrOut holding the
  display alone) false once more, on one vars file: ErrOut (`dmpstore`) and
  StdErr's devices (`dh -p StdErr`) must hold the display exactly when the
  knob is not false, and the serial port always (patch 0021).

X64 runs under KVM when /dev/kvm is usable, else TCG; AARCH64 under TCG.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from axlfw import vt

NV_GUID = "7f1e3a52-6b0d-4c8e-9a27-5d4b1c3e2f60"
NV_NAME = "AxlFirmwareNvCheck"
GOP_DEFAULT = (1280, 800)
SHAPES = ("serial", "std-vga", "virtio-gpu", "bochs-display")
# AARCH64's CPU for the boots: axlvmpool's default. Each of AARCH64_CPUS must
# reach the Shell too: `max` has FEAT_LPA2, on which edk2 202511 to 202602
# hung after its banner (edk2 issue #11962, fixed by b8df7d9c).
AARCH64_CPU = "cortex-a57"
AARCH64_CPUS = ("max", "cortex-a57", "neoverse-v1")
# std-VGA and bochs-display without their EDID: QemuVideoDxe takes an EDID's
# preferred mode over PcdVideoHorizontalResolution/Vertical (for the whole
# MMIO variant, both devices), and QEMU's default EDID asks 1280x800 too, so
# with it the checks would measure QEMU, not the firmware's default.
_DEVICE = {
    "std-vga": "VGA,edid=off",
    "virtio-gpu": "virtio-gpu-pci",
    "bochs-display": "bochs-display,edid=off",
}
# A serial Ctrl-C (0x03) must stop a running Shell script and bring the
# prompt back within this many seconds. Measured with patch 0004 (AlmaLinux
# 10 x86_64, QEMU 10.0.0): 0.10 s on all four image sets, X64 under KVM and
# AARCH64 under TCG alike; without it the script runs to its end, a minute
# later. 10 s, axl-sdk's bound for the same keystroke, leaves a loaded TCG
# host a hundredfold margin and is still a sixth of the script.
CTRL_C_BOUND = 10.0
# The script the Ctrl-C breaks, on the boot disk: a tick every 0.1 s for at
# least a minute, then "ticks done". The Shell checks for a break between
# a script's lines.
TICKS_SCRIPT = "ticks.nsh"
TICKS = (
    "@echo -off\r\n"
    "for %a run (1 600)\r\n"
    "  echo tick %a\r\n"
    "  stall 100000\r\n"
    "endfor\r\n"
    "echo ticks done\r\n"
)
# `reconnect -r` (every driver stopped, then every controller connected)
# with virtio-rng the only EFI_RNG_PROTOCOL: on a CPU with no RNG
# instruction (AARCH64 cortex-a57, no FEAT_RNG; X64 without RDRAND and
# RDSEED) the network drivers then start before VirtioRngDxe, and before
# patch 0015 a DEBUG image asserted in DxeNetLib. The prompt must come back
# within RECONNECT_BOUND, with no ASSERT on the debug channel, eth0 listed
# again, and a DHCP lease from QEMU's user network (its first, NET_LEASE)
# within DHCP_BOUND, which needs Dhcp4, Udp4, Ip4 and MNP started again.
# A DEBUG image must also show NO_RNG_ERROR: a network driver did start
# without an RNG, so the boot tested the window it is for.
# Measured with patch 0015 (AlmaLinux 10 x86_64, QEMU 10.0.0): DESIGN §4.38
# ("Patch 0015").
RECONNECT_BOUND = 60.0
DHCP_BOUND = 30.0
NET_LEASE = "10.0.2.15"
# DxeNetLib's error when a network driver starts with no EFI_RNG_PROTOCOL.
NO_RNG_ERROR = "Failed to locate EFI_RNG_PROTOCOL"
RECONNECT_AARCH64_CPU = "cortex-a57"
RECONNECT_X64_CPU_FLAGS = ",-rdrand,-rdseed"
_NET = ["-netdev", "user,id=n0", "-device", "virtio-net-pci,netdev=n0,romfile=", "-device", "virtio-rng-pci"]
# `reset -w` (EfiResetWarm) must restart the firmware into a new Shell on
# each of these machines (patch 0020). OVMF's ResetWarm() wrote only the
# keyboard controller's port 0x64, and `i8042=off` removes the controller: the
# vCPU then spun in CpuDeadLoop(), with no reset and no QMP event. q35 and pc
# with the i8042 are the controls (the first choice, as before); AARCH64's
# PSCI reset is checked alike.
WARM_RESET_MACHINES = {"x64": ("q35,i8042=off", "pc,i8042=off", "q35", "pc"), "aarch64": ("virt",)}
# The QEMU fw_cfg boolean that keeps X64's PCI display out of ErrOut (patch
# 0021). OVMF adds the display to ConOut and to ErrOut on every boot (edk2
# 2485aee40c, at the tag); with the knob false it is added to ConOut only,
# and removed from ErrOut, so StdErr is the serial port alone.
ERR_OUT_KNOB = "opt/com.aximcode/ErrOutDisplay"
# The ErrOut boots, in order, all on one vars copy, each with std-VGA and
# the serial port: its name, the knob's value (None: not given), whether
# the display must then be in ErrOut, and whether the boot then writes an
# ErrOut holding the display alone (write_display_only_err_out) for the
# next. The knob false on a new vars file first; then the default (absent)
# and true, which put the display back: the controls; then false again, on
# a vars file that holds the display; then false on a vars file whose ErrOut
# is the display alone, as a guest may write it: OVMF reaches the display
# (Pci 0x2) before the LPC bridge's serial port (Pci 0x1F), so a removal
# made when the display is visited finds nothing else in ErrOut to keep.
ERR_OUT_BOOTS: tuple[tuple[str, str | None, bool, bool], ...] = (
    ("n", "n", False, False),
    ("absent", None, True, False),
    ("y", "y", True, False),
    ("n-after-y", "n", False, True),
    ("n-after-display-only", "n", False, False),
)
# Where the ErrOut boots put std-VGA (q35's first free slot, pinned so the
# display's PCI path is known): its path is ERR_OUT_DISPLAY_PCI, then the
# GOP's AcpiAdr node, or that PCI path bare (GetGopDevicePath's fallback
# when no GOP has bound).
ERR_OUT_DISPLAY_ADDR = "0x2"
ERR_OUT_DISPLAY_PCI = "PciRoot(0x0)/Pci(0x2,0x0)"
# EFI_GLOBAL_VARIABLE, ErrOut's vendor GUID.
_GLOBAL_VARIABLE = "8BE4DF61-93CA-11D2-AA0D-00E098032B8C"
# What the ErrOut boots read: the ErrOut variable (`dmpstore`), and the
# handles ConSplitter's StdErr and ConOut bind (`dh -p`: those ConPlatformDxe
# gave EFI_STANDARD_ERROR_DEVICE_GUID or EFI_CONSOLE_OUT_DEVICE_GUID because
# ErrOut or ConOut named them). Not ErrOutDev: ConPlatformDxe appends every
# text output device to it, whatever ErrOut says. ConsoleOut must hold the
# display and the serial port, or the boot had nothing to test.
ERR_OUT_PROTOCOLS = ("StdErr", "ConsoleOut")
# Device path text for the terminal types' vendor GUIDs edk2 names.
_VENDOR_TEXT = {"AD15A0D6-8BEC-4ACF-A073-D01DE77E2D88": "VenUtf8()"}
_PARITY = "DNEOMS"
_STOP_BITS = ("D", "1", "1.5", "2")
# EFI_MP_SERVICES_PROTOCOL, as the Shell's `dh -p` names it: X64's CpuDxe
# and, from r6, AARCH64's ArmPsciMpServicesDxe publish it when there is more
# than one processor (qemu_argv's -smp 2). Running a procedure on an AP is
# mp.py's check, which needs an application.
MP_PROTOCOL = "MpService"
# The Shell's banner: printed once per start of the Shell, so after
# `reset -w` it shows the firmware started again.
_SHELL_BANNER = re.compile(r"UEFI Interactive Shell v")
# DebugLib's assertion line (DebugAssert): "ASSERT [Module] File(Line): Expr"
# on AARCH64, "ASSERT File(Line): Expr" on X64.
_ASSERT = re.compile(r"^ASSERT (?:\[[^\]\n]+\] )?\S+\(\d+\): .*$", re.MULTILINE)
_ETH0 = re.compile(r"^name\s+: eth0$", re.MULTILINE)
_IPV4 = re.compile(r"^ipv4 address : (\S+)$", re.MULTILINE)
# The longest keep_state waits on one monitor command: a wedged monitor costs
# a boot given up on this much more, then close()'s own wait.
STATE_TIMEOUT = 5.0
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x1b[0-9A-Za-z=>]")
_PROMPT = re.compile(r"(?:Shell|FS\d+:[^>\n]*)> ")
# The Shell's prompt, for the other boot checks (guard.py).
PROMPT = _PROMPT
# The removable media path the Shell is put at on the boot disk.
BOOT_FILE = {"x64": "BOOTX64.EFI", "aarch64": "BOOTAA64.EFI"}
_PPM = re.compile(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s(.*)\Z", re.DOTALL)
_MODE = re.compile(r"Col\s+(\d+)\s+Row\s+(\d+)\s+(\*?)")


class BootError(Exception):
    """A boot did not do what the check needed: said with its transcript."""


def _hmp_reply(raw: str) -> str:
    """An HMP reply without the monitor's echo of the line (the first line,
    drawn with cursor moves), its CRs or the next prompt."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw).replace("\r", "")
    text = text.removesuffix("(qemu) ")
    return text.split("\n", 1)[1] if "\n" in text else ""


class Guest:
    """One QEMU process, its serial console on a pipe, its monitor on a socket."""

    def __init__(self, argv: list[str], workdir: Path, sockdir: Path, name: str, timeout: float) -> None:
        """Start QEMU; its console transcript goes to <workdir>/<name>.log.

        sockdir holds the monitor's socket: a short path, since a socket's
        path is limited to 108 bytes.
        """
        self.name = name
        self.timeout = timeout
        self.monitor_path = sockdir / f"{name}.mon"
        self.stderr_path = workdir / f"{name}.stderr"
        self.log_path = workdir / f"{name}.log"
        self._raw = bytearray()
        self._text = ""
        self._mark = 0
        self._cond = threading.Condition()
        full = [
            *argv,
            "-monitor",
            f"unix:{self.monitor_path},server=on,wait=off",
        ]
        self._stderr = self.stderr_path.open("wb")
        try:
            self.proc = subprocess.Popen(  # noqa: S603 - argv is ours
                full, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr
            )
        except OSError as err:
            self._stderr.close()
            msg = f"{name}: cannot start {argv[0]}: {err.strerror}"
            raise BootError(msg) from err
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        out = self.proc.stdout
        assert out is not None
        with self.log_path.open("wb") as log:
            while chunk := os.read(out.fileno(), 65536):
                log.write(chunk)
                log.flush()
                with self._cond:
                    self._raw += chunk
                    self._text = _ANSI.sub(b"", bytes(self._raw)).replace(b"\r", b"").decode("latin-1")
                    self._cond.notify_all()
        with self._cond:
            self._cond.notify_all()

    def expect(self, pattern: re.Pattern[str], what: str, timeout: float | None = None) -> re.Match[str]:
        """Wait for pattern in the console after the mark; move the mark past it."""
        deadline = time.monotonic() + (timeout or self.timeout)
        with self._cond:
            while True:
                m = pattern.search(self._text, self._mark)
                if m:
                    self._mark = m.end()
                    return m
                left = deadline - time.monotonic()
                if left <= 0 or (self.proc.poll() is not None and not self._reader.is_alive()):
                    tail = self._text[-600:]
                    break
                self._cond.wait(min(left, 0.5))
        # Outside the lock: the reader goes on while the monitor is asked.
        # The record never replaces the BootError, and a QEMU that exits
        # while it is taken is still said.
        if self.proc.poll() is None:
            try:
                tail += f"\n(QEMU's state when it was given up on: {self.keep_state()})"
            except OSError as err:
                tail += f"\n(QEMU's state not kept: {err})"
        if self.proc.poll() is not None:
            err = self.stderr_path.read_text(errors="replace").strip()
            tail += f"\nQEMU exited {self.proc.returncode}: {err}"
        msg = f"{self.name}: no {what} within {timeout or self.timeout:.0f} s; console ends:\n{tail}"
        raise BootError(msg)

    def keep_state(self) -> Path:
        """QEMU's state, from its monitor, kept beside the transcript as
        <name>.monitor: for a guest given up on, to tell where it stopped.

        The vCPUs' registers twice (whether they still move), and each virtio
        queue as QEMU sees it (`info virtio-queue-status`) and as the guest
        left it (the avail and used rings' indices, read from guest memory):
        a request the guest made that QEMU never took shows as an avail index
        past QEMU's last_avail_idx. A monitor that fails, or takes more than
        STATE_TIMEOUT seconds over a command, ends the record, said.
        """
        path = self.log_path.with_suffix(".monitor")
        record: list[str] = []

        def ask(line: str, keep: bool = True) -> str:
            try:
                reply = _hmp_reply(self.monitor(line, STATE_TIMEOUT))
            except BootError as err:
                record.append(f"### {line}\n{err}\n")
                raise
            if keep:
                record.append(f"### {line}\n{reply}")
            return reply

        try:
            ask("info status")
            ask("info registers -a")
            time.sleep(0.5)
            ask("info registers -a")
            for dev in re.findall(r"^(/\S+)", ask("info virtio"), re.MULTILINE):
                m = re.search(r"num_vqs:\s*(\d+)", ask(f"info virtio-status {dev}", keep=False))
                for q in range(int(m.group(1)) if m else 0):
                    queue = ask(f"info virtio-queue-status {dev} {q}")
                    for ring in ("avail", "used"):
                        a = re.search(rf"^\s*{ring}:\s*0x([0-9a-fA-F]+)", queue, re.MULTILINE)
                        if a and int(a.group(1), 16):
                            # The ring's idx, after its 16-bit flags (a
                            # queue the guest never set up is at 0).
                            ask(f"xp /1hx {int(a.group(1), 16) + 2:#x}")
        except BootError:
            pass  # said in the record, by ask
        path.write_text("".join(record))
        return path

    @property
    def mark(self) -> int:
        """Where the next expect starts looking in the console."""
        with self._cond:
            return self._mark

    @property
    def end(self) -> int:
        """The end of the console so far: a position for output()."""
        with self._cond:
            return len(self._text)

    def output(self, start: int, end: int) -> str:
        """The console between two positions (a mark, a match's start)."""
        with self._cond:
            return self._text[start:end]

    def raw(self, start: int = 0) -> bytes:
        """The console's bytes as QEMU wrote them, escapes and all, from start
        (a value of raw_end)."""
        with self._cond:
            return bytes(self._raw[start:])

    @property
    def raw_end(self) -> int:
        """The end of the console's bytes so far: a position for raw()."""
        with self._cond:
            return len(self._raw)

    def send(self, text: str) -> None:
        """Type text on the console."""
        stdin = self.proc.stdin
        assert stdin is not None
        for ch in text.encode():
            stdin.write(bytes([ch]))
            stdin.flush()
            time.sleep(0.005)

    def prompt(self) -> None:
        """Wait for the Shell's prompt, skipping startup.nsh's countdown."""
        m = self.expect(re.compile(r"Press ESC in|" + _PROMPT.pattern), "Shell prompt")
        if m.group(0).startswith("Press"):
            self.send("\x1b")
            self.expect(_PROMPT, "Shell prompt")

    def command(self, line: str) -> str:
        """Run one Shell command; its output, up to the next prompt."""
        self.send(line + "\r")
        start = self.mark
        m = self.expect(_PROMPT, f"prompt after `{line}`")
        out = self.output(start, m.start())
        # Drop the command's own echo.
        return out.split("\n", 1)[1] if "\n" in out else ""

    def monitor(self, line: str, timeout: float = 30) -> str:
        """One HMP command; its reply. A QEMU gone is a BootError."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(str(self.monitor_path))
                reply = b""
                while b"(qemu) " not in reply:
                    chunk = s.recv(4096)
                    if not chunk:
                        msg = f"{self.name}: the monitor closed before its prompt"
                        raise BootError(msg)
                    reply += chunk
                s.sendall(line.encode() + b"\n")
                reply = b""
                while b"(qemu) " not in reply:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    reply += chunk
        except OSError as err:
            msg = f"{self.name}: monitor `{line}`: {err}"
            raise BootError(msg) from err
        return reply.decode("latin-1")

    def screen(self, path: Path) -> tuple[int, int, bool]:
        """The display's size, and whether any pixel is lit, from a screendump.

        A display QEMU blanks (a VGA whose attribute controller was never
        unblanked) dumps all black at its full size: the size alone does not
        show that anything is drawn.
        """
        self.monitor(f"screendump {path}")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            got = parse_ppm(path.read_bytes()) if path.is_file() else None
            if got:
                return got
            time.sleep(0.2)
        msg = f"{self.name}: no complete screendump at {path}"
        raise BootError(msg)

    def wait_exit(self, timeout: float) -> int:
        """Wait for QEMU to exit by itself."""
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            msg = f"{self.name}: QEMU did not exit within {timeout:.0f} s"
            raise BootError(msg) from None

    def close(self) -> None:
        """Stop QEMU if it is still running: asked to quit, else killed.

        Whatever the monitor does, QEMU is reaped and its files closed.
        """
        try:
            if self.proc.poll() is None:
                with contextlib.suppress(BootError, subprocess.TimeoutExpired):
                    self.monitor("quit")
                    self.proc.wait(10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self._reader.join(10)
            for f in (self.proc.stdin, self.proc.stdout):
                if f is not None:
                    with contextlib.suppress(OSError):
                        f.close()
            self._stderr.close()


@dataclass
class ImageSet:
    """One arch and flavour of a release, as unpacked."""

    arch: str
    flavour: str
    code: Path
    vars: Path
    shell: Path
    edk2_tag: str


@dataclass
class Result:
    """What the boots measured, and the problems they found."""

    facts: dict[str, object] = field(default_factory=dict[str, object])
    problems: list[str] = field(default_factory=list[str])


def _kvm() -> bool:
    return os.access("/dev/kvm", os.R_OK | os.W_OK)


def qemu_binary(arch: str) -> str:
    """The QEMU system emulator arch's images boot in."""
    return "qemu-system-x86_64" if arch == "x64" else "qemu-system-aarch64"


def missing_qemu(qemu_dir: Path | None, arches: tuple[str, ...]) -> list[str]:
    """Each QEMU the boots of arches need and cannot find, said."""
    problems: list[str] = []
    for arch in arches:
        binary = qemu_binary(arch)
        if qemu_dir:
            if not os.access(qemu_dir / binary, os.X_OK):
                problems.append(f"{qemu_dir}: no executable {binary} (QEMU_DIR, or --qemu-dir)")
        elif not shutil.which(binary):
            problems.append(f"{binary} not found on PATH (or set QEMU_DIR)")
    return problems


def qemu_argv(qemu_dir: Path | None, s: ImageSet, vars_copy: Path, esp: Path, cpu: str = AARCH64_CPU) -> list[str]:
    """The QEMU command line shared by every boot of s (cpu: AARCH64's)."""
    binary = qemu_binary(s.arch)
    exe = str(qemu_dir / binary) if qemu_dir else (shutil.which(binary) or binary)
    if s.arch == "x64":
        machine = ["-machine", "q35", *(["-accel", "kvm", "-cpu", "host"] if _kvm() else ["-accel", "tcg", "-cpu", "max"])]
    else:
        machine = ["-machine", "virt", "-accel", "tcg", "-cpu", cpu]
    return [
        exe,
        *machine,
        "-m",
        "1024",
        "-smp",
        "2",
        "-nodefaults",
        "-no-user-config",
        "-display",
        "none",
        "-chardev",
        "stdio,id=con,signal=off",
        "-serial",
        "chardev:con",
        "-drive",
        f"if=pflash,format=raw,unit=0,readonly=on,file={s.code}",
        "-drive",
        f"if=pflash,format=raw,unit=1,file={vars_copy}",
        "-drive",
        f"if=none,id=esp,format=raw,readonly=on,file=fat:{esp}",
        "-device",
        "virtio-blk-pci,drive=esp",
    ]


def parse_ppm(data: bytes) -> tuple[int, int, bool] | None:
    """A complete binary PPM's width, height, and whether any pixel is lit."""
    m = _PPM.match(data)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    pixels = m.group(4)
    if len(pixels) < 3 * w * h:
        return None
    return w, h, pixels.strip(b"\0") != b""


def text_modes(out: str) -> dict[str, object]:
    """The `mode` command's list and its current mode."""
    modes = [[int(c), int(r)] for c, r, _ in _MODE.findall(out)]
    current = [[int(c), int(r)] for c, r, star in _MODE.findall(out) if star]
    if not modes or len(current) != 1:
        msg = f"no mode list in:\n{out}"
        raise BootError(msg)
    return {"modes": modes, "current": current[0]}


def hex_bytes(out: str) -> str:
    """The data bytes of a dmpstore dump, as lower-case hex."""
    data = ""
    for line in out.splitlines():
        m = re.match(r"\s*[0-9A-Fa-f]{8}: ([0-9A-Fa-f -]+?)\s*\*", line)
        if m:
            data += re.sub(r"[^0-9A-Fa-f]", "", m.group(1))
    return data.lower()


def ctrl_c_break(g: Guest, bound: float = CTRL_C_BOUND) -> float:
    """Start the ticks script, send a serial Ctrl-C while it runs, and wait
    for the prompt; the seconds it took. BootError if the prompt did not
    come within bound, came because the script ran to its end or because
    the firmware restarted, or the Shell then does not run a command.
    """
    g.send(f"fs0:\\{TICKS_SCRIPT}\r")
    g.expect(re.compile(r"\btick 3\b"), "the ticks script running")
    sent = time.monotonic()
    g.send("\x03")
    start = g.mark
    m = g.expect(_PROMPT, "Shell prompt after a serial Ctrl-C (0x03) to a running script", bound)
    took = time.monotonic() - sent
    between = g.output(start, m.start())
    if "ticks done" in between:
        msg = f"{g.name}: a serial Ctrl-C (0x03) did not stop the script: it ran to its end"
        raise BootError(msg)
    if "Press ESC in" in between or "UEFI Interactive Shell" in between:
        msg = f"{g.name}: the firmware restarted after a serial Ctrl-C (0x03), instead of breaking the script"
        raise BootError(msg)
    if "ctrl-c-ok" not in g.command("echo ctrl-c-ok"):
        msg = f"{g.name}: after a serial Ctrl-C (0x03) the Shell did not run `echo`"
        raise BootError(msg)
    return took


# --- r3 console: the Ctrl-S boot check (patch 0007) -------------------------
# A serial Ctrl-S (0x13) must pause a running script's output, and the next
# key resume it (patch 0007; DESIGN §4.28). The ticks already on their way
# when 0x13 is sent are allowed CTRL_S_SETTLE seconds; then CTRL_S_QUIET
# seconds must pass with no tick (r2, without the patch: 49-50 ticks in 5 s,
# so about 30 in 3 s); then a key must bring the next tick within
# CTRL_S_BOUND, as CTRL_C_BOUND bounds a break.
CTRL_S_SETTLE = 1.0
CTRL_S_QUIET = 3.0
CTRL_S_BOUND = 10.0
CTRL_S_RESUME_KEY = " "
_TICK = re.compile(r"\btick (\d+)\b")


def ctrl_s_pause(
    g: Guest, settle: float = CTRL_S_SETTLE, quiet: float = CTRL_S_QUIET, bound: float = CTRL_S_BOUND
) -> dict[str, int]:
    """Start the ticks script, pause it with a serial Ctrl-S, resume it with
    a key, then break it with a Ctrl-C (as ctrl_c_break checks).

    Returns the last tick before the pause and the first after the key.
    BootError if a tick came in the quiet seconds, the script ended before
    the pause, the next tick did not come within bound of the key, or the
    Ctrl-C did not bring the prompt back.
    """
    g.send(f"fs0:\\{TICKS_SCRIPT}\r")
    script = g.mark
    g.expect(re.compile(r"\btick 3\b"), "the ticks script running")
    g.send("\x13")
    time.sleep(settle)
    held = g.end
    time.sleep(quiet)
    before = g.output(script, held)
    during = g.output(held, g.end)
    if "ticks done" in before:
        msg = f"{g.name}: the script ended before a serial Ctrl-S (0x13) could pause it"
        raise BootError(msg)
    ticks = [int(n) for n in _TICK.findall(during)]
    if ticks or "ticks done" in during:
        what = f"{len(ticks)} ticks (tick {ticks[0]} to tick {ticks[-1]})" if ticks else "its end"
        msg = (
            f"{g.name}: a serial Ctrl-S (0x13) did not pause the script's output:"
            f" {what} in the {quiet:g} s from {settle:g} s after it"
        )
        raise BootError(msg)
    # The last tick of all: a tick's line cut by a read at `held` is whole now.
    paused_after = int(_TICK.findall(g.output(script, g.end))[-1])
    g.send(CTRL_S_RESUME_KEY)
    g.expect(
        re.compile(rf"\btick {paused_after + 1}\b"),
        f"tick {paused_after + 1} after a key, to resume output paused by a serial Ctrl-S (0x13),",
        bound,
    )
    g.send("\x03")
    g.expect(_PROMPT, "Shell prompt after a serial Ctrl-C (0x03) to a resumed script", CTRL_C_BOUND)
    if "ctrl-s-ok" not in g.command("echo ctrl-s-ok"):
        msg = f"{g.name}: after a serial Ctrl-S, a key and a Ctrl-C the Shell did not run `echo`"
        raise BootError(msg)
    return {"paused_after": paused_after, "resumed_with": paused_after + 1}


def del_backspace(g: Guest) -> None:
    """At the prompt, type `echo abX`, DEL (0x7f), `c`: the Shell must print
    abc. A VT-UTF8 (or TTY) terminal reads DEL as Backspace; VT100 as Delete,
    which at the end of the line erases nothing (DESIGN §4.29). BootError if
    it printed anything else.
    """
    got = g.command("echo abX\x7fc").strip()
    if got != "abc":
        msg = f"{g.name}: a serial DEL (0x7f) is not Backspace: `echo abX`, DEL, `c` printed {got!r}, not 'abc'"
        raise BootError(msg)


# The pending-wrap check (patch 0017, DESIGN §4.42): the console's size, and
# the line typed at its bottom row, as axl-sdk's console-visual `echo-long`.
WRAP_COLS, WRAP_LINES = 160, 42
WRAP_TEXT = " ".join(f"w{n:03d}" for n in range(100))


def _wrapped(line: str, cols: int) -> list[str]:
    return [line[i : i + cols].rstrip(" ") for i in range(0, len(line), cols)]


def wrap_scroll(g: Guest) -> tuple[list[str], list[str]]:
    """At the prompt: `mode 160 42`, `cls`, Enter until the prompt is on the
    bottom row, then `echo WRAP_TEXT` typed key by key (an input line four
    rows long, which scrolls as it is typed, the Shell's line editor moving
    the cursor after each key). Returns the last rows of the serial screen
    (lib/axlfw/vt.py, a DEC terminal's pending wrap) and what they must be:
    the input line and the echo's output, each wrapped whole, and the
    prompt. A terminal that is told nothing of a wrap TerminalDxe counted
    is a row behind it, and the rows differ (DESIGN §4.42).
    """
    g.command(f"mode {WRAP_COLS} {WRAP_LINES}")
    prompts = _PROMPT.findall(g.output(0, g.end))
    prompt = prompts[-1] if prompts else "Shell> "
    start = g.raw_end
    g.command("cls")
    for _ in range(WRAP_LINES + 2):
        g.command("")
    line = f"echo {WRAP_TEXT}"
    out = g.command(line)
    if WRAP_TEXT not in out.replace("\n", ""):
        msg = f"{g.name}: `echo` of {len(WRAP_TEXT)} characters printed {out[:200]!r}"
        raise BootError(msg)
    screen = vt.Screen(WRAP_COLS, WRAP_LINES)
    screen.feed(g.raw(start))
    expected = [*_wrapped(prompt + line, WRAP_COLS), *_wrapped(WRAP_TEXT, WRAP_COLS), prompt.rstrip(" ")]
    return screen.rows()[-len(expected) :], expected


def wrap_problem(rows: list[str], expected: list[str]) -> str | None:
    """What differs between wrap_scroll's rows and what they must be: the
    first row that differs, counted from the bottom, or None."""
    for i, (got, want) in enumerate(zip(rows, expected)):
        if got != want:
            return f"the serial screen's row {i - len(expected)} is {got!r}, not {want!r}"
    return None


# --- end of r3 console: the Ctrl-S boot check --------------------------------


def first_assert(text: str) -> str | None:
    """The first DebugLib assertion line in a debug log, if any."""
    m = _ASSERT.search(text.replace("\r", ""))
    return m.group(0) if m else None


def _debug_text(debug_log: Path) -> str:
    return debug_log.read_bytes().decode("latin-1") if debug_log.is_file() else ""


def reconnect_argv(argv: list[str], arch: str, debug_log: Path) -> list[str]:
    """argv for the reconnect boot: a CPU with no RNG instruction, the debug
    channel to debug_log, a NIC on QEMU's user network, and virtio-rng."""
    out = list(argv)
    i = out.index("-cpu") + 1
    if arch == "x64":
        out[i] += RECONNECT_X64_CPU_FLAGS
        debug = ["-debugcon", f"file:{debug_log}", "-global", "isa-debugcon.iobase=0x402"]
    else:
        out[i] = RECONNECT_AARCH64_CPU
        debug = ["-serial", f"file:{debug_log}"]
    return [*out, *debug, *_NET]


def reconnect_network(
    g: Guest, debug_log: Path, debug_flavour: bool, bound: float = RECONNECT_BOUND, dhcp_bound: float = DHCP_BOUND
) -> float:
    """Run `reconnect -r` with eth0 up; the seconds it took. BootError if eth0
    is not listed before it, the prompt does not come back within bound, the
    firmware asserted, a DEBUG image's debug channel does not show a network
    driver started without an RNG during it (DxeNetLib's error: else it
    tested nothing), eth0 is not listed after it, or eth0 gets no DHCP lease
    (NET_LEASE) within dhcp_bound.
    """
    if not _ETH0.search(g.command("ifconfig -l")):
        msg = f"{g.name}: `ifconfig -l` lists no eth0 before `reconnect -r`"
        raise BootError(msg)
    start = len(_debug_text(debug_log))
    g.send("reconnect -r\r")
    sent = time.monotonic()
    try:
        g.expect(_PROMPT, "prompt after `reconnect -r`", bound)
    except BootError as err:
        line = first_assert(_debug_text(debug_log)[start:])
        if line:
            msg = f"{g.name}: the firmware asserted in `reconnect -r`: {line}"
            raise BootError(msg) from err
        raise
    took = time.monotonic() - sent
    debug = _debug_text(debug_log)
    line = first_assert(debug[start:])
    if line:
        msg = f"{g.name}: the firmware asserted in `reconnect -r`: {line}"
        raise BootError(msg)
    if debug_flavour and NO_RNG_ERROR not in debug[start:]:
        msg = (
            f"{g.name}: no {NO_RNG_ERROR!r} on the debug channel in `reconnect -r`: the network stack "
            "never started without an RNG, so it tested nothing"
        )
        raise BootError(msg)
    if not _ETH0.search(g.command("ifconfig -l")):
        msg = f"{g.name}: `ifconfig -l` lists no eth0 after `reconnect -r`"
        raise BootError(msg)
    g.command("ifconfig -s eth0 dhcp")
    deadline = time.monotonic() + dhcp_bound
    while True:
        m = _IPV4.search(g.command("ifconfig -l eth0"))
        addr = m.group(1) if m else "none"
        if addr == NET_LEASE:
            return took
        if time.monotonic() >= deadline:
            msg = (
                f"{g.name}: eth0 has no DHCP lease ({NET_LEASE}) within {dhcp_bound:.0f} s "
                f"after `reconnect -r`: its ipv4 address is {addr}"
            )
            raise BootError(msg)
        time.sleep(0.5)


def machine_argv(argv: list[str], machine: str) -> list[str]:
    """argv (qemu_argv's) with machine as its -machine."""
    out = list(argv)
    out[out.index("-machine") + 1] = machine
    return out


def warm_reset_name(machine: str) -> str:
    """The warm reset boot's name on machine, for its transcript's file."""
    return "warm-reset-" + re.sub(r"[,=]", "-", machine)


def warm_reset(g: Guest, bound: float | None = None) -> float:
    """Run `reset -w` at the prompt; the seconds until the Shell's banner came
    back. BootError if the prompt comes back first (no reset), or no banner
    within bound (the guest's timeout by default), or no prompt after it.
    """
    g.send("reset -w\r")
    sent = time.monotonic()
    m = g.expect(
        re.compile(f"{_SHELL_BANNER.pattern}|{_PROMPT.pattern}"), "Shell banner after `reset -w` (a warm reset)", bound
    )
    if not m.group(0).startswith("UEFI"):
        msg = f"{g.name}: `reset -w` gave the prompt back: the firmware did not reset"
        raise BootError(msg)
    took = time.monotonic() - sent
    g.prompt()
    return took


def _guid(raw: bytes) -> str:
    """An EFI_GUID's bytes as text, upper case."""
    a, b, c = int.from_bytes(raw[0:4], "little"), int.from_bytes(raw[4:6], "little"), int.from_bytes(raw[6:8], "little")
    return f"{a:08X}-{b:04X}-{c:04X}-{raw[8:10].hex().upper()}-{raw[10:16].hex().upper()}"


def _node_text(kind: int, sub: int, data: bytes) -> str:
    """One device path node as edk2's text names it, for the nodes a console
    path holds; any other node as Path(type,subtype,data)."""
    u32 = [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data) - 3, 4)]
    if (kind, sub) == (1, 1) and len(data) == 2:
        return f"Pci({data[1]:#X},{data[0]:#X})".replace("0X", "0x")
    if (kind, sub) == (2, 1) and len(data) == 8:
        hid, uid = u32
        if hid == 0x0A0341D0:
            return f"PciRoot({uid:#x})"
        if hid & 0xFFFF == 0x41D0:
            return f"Acpi(PNP{hid >> 16:04X},{uid:#x})"
    if (kind, sub) == (2, 3) and data and len(data) % 4 == 0:
        return "AcpiAdr(" + ",".join(f"{a:#X}".replace("0X", "0x") for a in u32) + ")"
    if (kind, sub) == (3, 14) and len(data) == 15:
        baud = int.from_bytes(data[4:12], "little")
        bits, parity, stop = data[12], data[13], data[14]
        if parity < len(_PARITY) and stop < len(_STOP_BITS):
            return f"Uart({baud},{bits},{_PARITY[parity]},{_STOP_BITS[stop]})"
    if (kind, sub) == (3, 10) and len(data) == 16:
        guid = _guid(data)
        return _VENDOR_TEXT.get(guid, f"VenMsg({guid})")
    return f"Path({kind:#x},{sub:#x},{data.hex()})"


def device_paths(data: bytes) -> list[str]:
    """A multi-instance device path (a console variable's value), one text
    per instance. BootError if data is not one: a node shorter than its
    header or running past the end, no end node, or bytes after it."""
    return [text for text, _ in device_path_instances(data)]


def device_path_instances(data: bytes) -> list[tuple[str, bytes]]:
    """device_paths, each instance with its bytes (its nodes, no end node)."""
    instances: list[tuple[str, bytes]] = []
    nodes: list[str] = []
    start = 0
    at = 0
    while True:
        if at + 4 > len(data):
            msg = "not a device path: no end node"
            raise BootError(msg)
        kind, sub, size = data[at], data[at + 1], int.from_bytes(data[at + 2 : at + 4], "little")
        if size < 4:
            msg = f"not a device path: a node of {size} bytes at offset {at}"
            raise BootError(msg)
        if at + size > len(data):
            msg = f"not a device path: a node of {size} bytes at offset {at}, past the end ({len(data)} bytes)"
            raise BootError(msg)
        if kind == 0x7F:
            instances.append(("/".join(nodes), data[start:at]))
            nodes = []
            at += size
            start = at
            if sub == 0xFF:
                break
            continue
        nodes.append(_node_text(kind, sub, data[at + 4 : at + size]))
        at += size
    if at != len(data):
        msg = f"not a device path: {len(data) - at} bytes after the end node"
        raise BootError(msg)
    return instances


def err_out_argv(argv: list[str], knob: str | None) -> list[str]:
    """argv (qemu_argv's) with std-VGA at ERR_OUT_DISPLAY_ADDR, and the
    ErrOut knob set to knob unless it is None."""
    extra = ["-device", f"{_DEVICE['std-vga']},addr={ERR_OUT_DISPLAY_ADDR}"]
    if knob is not None:
        extra += ["-fw_cfg", f"name={ERR_OUT_KNOB},string={knob}"]
    return [*argv, *extra]


def dh_handles(out: str) -> list[str]:
    """The handle lines of the Shell's `dh -p <protocol>`, stripped."""
    return [m.group(0).strip() for m in re.finditer(r"^ *[0-9A-F]+: .*$", out, re.MULTILINE)]


def _variable(g: Guest, name: str) -> list[tuple[str, bytes]]:
    """The console variable name's instances (device_path_instances), as
    `dmpstore` prints it. BootError if it is not there or not a device path.
    """
    data = hex_bytes(g.command(f"dmpstore {name}"))
    if not data:
        msg = f"{g.name}: `dmpstore {name}` printed no variable"
        raise BootError(msg)
    try:
        return device_path_instances(bytes.fromhex(data))
    except BootError as err:
        msg = f"{g.name}: {name}: {err}"
        raise BootError(msg) from err


def write_display_only_err_out(g: Guest) -> None:
    """Write ErrOut as the display alone, ConOut's display instance, as a
    guest may (`setvar -nv`), for the next boot. BootError if ConOut holds
    not exactly one display, or ErrOut does not read back as it.
    """
    shown = [(text, raw) for text, raw in _variable(g, "ConOut") if _display(text)]
    if len(shown) != 1:
        msg = f"{g.name}: ConOut holds {len(shown)} displays, not one: no display-only ErrOut to write"
        raise BootError(msg)
    text, raw = shown[0]
    value = (raw + b"\x7f\xff\x04\x00").hex().upper()
    g.command(f"setvar ErrOut -guid {_GLOBAL_VARIABLE} -bs -rt -nv =H{value}")
    got = [t for t, _ in _variable(g, "ErrOut")]
    if got != [text]:
        msg = f"{g.name}: `setvar ErrOut` to the display alone ({text}) read back as {got}"
        raise BootError(msg)


def err_out_consoles(g: Guest) -> dict[str, list[str]]:
    """ErrOut's device path instances, as `dmpstore ErrOut` prints it, and
    the handle lines of `dh -p` for each of ERR_OUT_PROTOCOLS. BootError if
    ErrOut is not there or not a device path, or a protocol is on no handle.
    """
    got = {"ErrOut": [text for text, _ in _variable(g, "ErrOut")]}
    for protocol in ERR_OUT_PROTOCOLS:
        handles = dh_handles(g.command(f"dh -p {protocol}"))
        if not handles:
            msg = f"{g.name}: `dh -p {protocol}` listed no handle"
            raise BootError(msg)
        got[protocol] = handles
    return got


def _display(path: str) -> bool:
    """Whether path (a device path's text, or a `dh` line's shortened one)
    is the display: its PCI path bare or with the GOP's node after it, or a
    GOP's AcpiAdr node."""
    return path == ERR_OUT_DISPLAY_PCI or path.startswith(ERR_OUT_DISPLAY_PCI + "/") or "AcpiAdr(" in path


def _serial(path: str) -> bool:
    return "Uart(" in path


def err_out_problem(consoles: dict[str, list[str]], display: bool) -> str | None:
    """What is wrong with the consoles err_out_consoles read, when the
    display must (display) or must not be in ErrOut; None if nothing.

    ConsoleOut must hold the display and the serial port (else the boot had
    nothing to test); ErrOut and StdErr must hold the serial port, and the
    display exactly when display is true.
    """
    for what, has in (("display", _display), ("serial port", _serial)):
        if not any(has(p) for p in consoles["ConsoleOut"]):
            return f"ConsoleOut (`dh -p ConsoleOut`) holds no {what}: the boot had none to test"
    for name, label in (("ErrOut", "ErrOut"), ("StdErr", "StdErr (`dh -p StdErr`)")):
        paths = consoles[name]
        shown = [p for p in paths if _display(p)]
        if not display and shown:
            return f"{label} holds the display ({', '.join(shown)})"
        if display and not shown:
            return f"{label} holds no display" + ("; the default puts it there" if name == "ErrOut" else "")
        if not any(_serial(p) for p in paths):
            return f"{label} holds no serial port"
    return None


def run(s: ImageSet, qemu_dir: Path | None, workdir: Path, timeout: float) -> Result:
    """Every boot check of s; the transcripts are kept in workdir."""
    workdir.mkdir(parents=True, exist_ok=True)
    result = Result()
    with tempfile.TemporaryDirectory(dir=workdir) as tmp, tempfile.TemporaryDirectory(prefix="axlfw-") as socks:
        t = Path(tmp)
        esp = t / "esp"
        boot = esp / "EFI" / "BOOT"
        boot.mkdir(parents=True)
        shutil.copyfile(s.shell, boot / BOOT_FILE[s.arch])
        (esp / TICKS_SCRIPT).write_bytes(TICKS.encode())
        vars_copy = t / "vars.fd"
        shutil.copyfile(s.vars, vars_copy)
        base = qemu_argv(qemu_dir, s, vars_copy, esp)
        tag = f"{s.arch}-{s.flavour.lower()}"
        token = secrets.token_hex(8)
        modes: dict[str, object] = {}
        result.facts["text_modes"] = modes

        def attempt(name: str, extra: list[str], body: Callable[[Guest], None], argv: list[str] | None = None) -> None:
            try:
                g = Guest([*(argv or base), *extra], workdir, Path(socks), f"{tag}-{name}", timeout)
            except BootError as err:
                result.problems.append(f"{s.arch} {s.flavour}: {err}")
                return
            try:
                body(g)
            except BootError as err:
                result.problems.append(f"{s.arch} {s.flavour}: {err}")
            finally:
                g.close()

        debugcon = workdir / f"{tag}-debugcon.log"
        uart1 = workdir / f"{tag}-uart1.log"
        serial_extra = (
            ["-debugcon", f"file:{debugcon}", "-global", "isa-debugcon.iobase=0x402"]
            if s.arch == "x64"
            else ["-serial", f"file:{uart1}"]
        )

        def serial(g: Guest) -> None:
            g.prompt()
            modes["serial"] = text_modes(g.command("mode"))
            out = g.command("smbiosview -t 0")
            m = re.search(r"BIOS Version:\s*(\S+)", out)
            version = m.group(1) if m else None
            result.facts["smbios_bios_version"] = version
            if version != s.edk2_tag:
                result.problems.append(
                    f"{s.arch} {s.flavour}: SMBIOS type 0 BIOS version {version!r}, not {s.edk2_tag!r}"
                )
            # From r6 both arches (AARCH64's ArmPsciMpServicesDxe, built with
            # MP_SERVICES_ENABLE) publish MP services with -smp 2.
            handles = dh_handles(g.command(f"dh -p {MP_PROTOCOL}"))
            result.facts["mp_services"] = bool(handles)
            if not handles:
                result.problems.append(
                    f"{s.arch} {s.flavour}: `dh -p {MP_PROTOCOL}` listed no handle: no MP services with -smp 2"
                )
            g.command(f"setvar {NV_NAME} -guid {NV_GUID} -nv -bs ={token}")
            g.send("reset\r")
            g.prompt()
            got = hex_bytes(g.command(f"dmpstore {NV_NAME} -guid {NV_GUID}"))
            result.facts["nv_after_warm_reset"] = got == token
            if got != token:
                result.problems.append(
                    f"{s.arch} {s.flavour}: after a warm reset the variable reads {got or 'nothing'}, not {token}"
                )
            g.send("reset -s\r")
            g.wait_exit(timeout)

        attempt("serial", serial_extra, serial)
        # The DEBUG flavour, from what reached its debug channel: X64's
        # verbose output (INFO lines, "Loading driver at ...") on the 0x402
        # port; AARCH64's errors only on the second UART (with no TPM
        # attached, Tcg2's "Not Found" errors are always there) and no INFO
        # line. RELEASE prints nothing on either. GUARDED is a DEBUG build.
        debug = s.flavour in ("DEBUG", "GUARDED")
        log, where = (debugcon, "debugcon 0x402") if s.arch == "x64" else (uart1, "the second UART")
        size = log.stat().st_size if log.is_file() else 0
        text = log.read_bytes().decode("latin-1") if size else ""
        info = text.count("Loading driver at")
        result.facts["debug_output"] = {"where": where, "bytes": size, "info_lines": info}
        if s.flavour == "RELEASE" and size:
            result.problems.append(f"{s.arch} RELEASE: {size} bytes of DEBUG output on {where}")
        elif debug and s.arch == "x64" and not info:
            result.problems.append(f"x64 {s.flavour}: no verbose DEBUG output on {where} ({size} bytes)")
        elif debug and s.arch == "aarch64" and (not size or info):
            result.problems.append(
                f"aarch64 {s.flavour}: {size} bytes on {where}, {info} INFO lines; errors only was expected"
            )

        def std_vga(g: Guest) -> None:
            g.prompt()
            got = hex_bytes(g.command(f"dmpstore {NV_NAME} -guid {NV_GUID}"))
            result.facts["nv_after_cold_start"] = got == token
            if got != token:
                result.problems.append(
                    f"{s.arch} {s.flavour}: after a cold start the variable reads {got or 'nothing'}, not {token}"
                )
            modes["std-vga"] = text_modes(g.command("mode"))
            w, h, lit = g.screen(Path(tmp) / "std-vga.ppm")
            result.facts["gop_std_vga"] = {"size": [w, h], "drawn": lit}
            if (w, h) != GOP_DEFAULT:
                result.problems.append(f"{s.arch} {s.flavour}: std-VGA's GOP is {w}x{h}, not 1280x800")
            if not lit:
                result.problems.append(f"{s.arch} {s.flavour}: std-VGA shows nothing (a {w}x{h} screen, all black)")
            g.send("exit\r")
            g.expect(re.compile(r"Boot Maintenance Manager"), "front page after the Shell's exit")
            result.facts["front_page_after_exit"] = True

        attempt("std-vga", ["-device", _DEVICE["std-vga"]], std_vga)

        def virtio_gpu(g: Guest) -> None:
            g.prompt()
            modes["virtio-gpu"] = text_modes(g.command("mode"))

        attempt("virtio-gpu", ["-device", _DEVICE["virtio-gpu"]], virtio_gpu)

        def bochs(g: Guest) -> None:
            g.prompt()
            modes["bochs-display"] = text_modes(g.command("mode"))
            out = g.command("drivers")
            line = next((x for x in out.splitlines() if "QEMU Video Driver" in x), "")
            fields = line.split()
            # DRV VERSION TYPE CFG DIAG #D #C DRIVER-NAME...: #D, the devices managed.
            devices = int(fields[5]) if len(fields) > 6 and fields[5].isdigit() else 0
            w, h, lit = g.screen(Path(tmp) / "bochs.ppm")
            result.facts["bochs_display"] = {"devices": devices, "size": [w, h], "drawn": lit}
            if devices < 1 or (w, h) != GOP_DEFAULT or not lit:
                result.problems.append(
                    f"{s.arch} {s.flavour}: bochs-display has no working GOP (QemuVideoDxe manages "
                    f"{devices} devices; the display is {w}x{h}, {'drawn' if lit else 'all black'})"
                )

        attempt("bochs-display", ["-device", _DEVICE["bochs-display"]], bochs)

        def ctrl_c(g: Guest) -> None:
            g.prompt()
            ctrl_c_break(g)

        attempt("ctrl-c", [], ctrl_c)

        # --- r3 console: DEL is Backspace (VT-UTF8); Ctrl-S pauses, a key resumes (patch 0007) ---
        # r4: a line wrapped at the bottom row, then a cursor move (patch 0017).
        result.facts["serial_wrap"] = False

        def ctrl_s(g: Guest) -> None:
            g.prompt()
            try:
                del_backspace(g)
            except BootError as err:
                result.problems.append(f"{s.arch} {s.flavour}: {err}")
            try:
                problem = wrap_problem(*wrap_scroll(g))
            except BootError as err:
                problem = str(err)
            result.facts["serial_wrap"] = problem is None
            if problem is not None:
                result.problems.append(f"{s.arch} {s.flavour}: the serial wrap check (patch 0017): {problem}")
            ctrl_s_pause(g)

        attempt("ctrl-s", [], ctrl_s)
        # --- end of r3 console ---

        # The reconnect boot (patch 0015). Its own vars copy: `ifconfig -s eth0 dhcp` keeps the policy in NV.
        net_vars = t / "net-vars.fd"
        shutil.copyfile(s.vars, net_vars)
        net_debug = workdir / f"{tag}-reconnect-debug.log"
        net_debug.unlink(missing_ok=True)

        result.facts["reconnect_network"] = False

        def reconnect(g: Guest) -> None:
            g.prompt()
            # GUARDED is a DEBUG build: its debug channel says the same.
            reconnect_network(g, net_debug, debug)
            result.facts["reconnect_network"] = True

        attempt("reconnect", [], reconnect, reconnect_argv(qemu_argv(qemu_dir, s, net_vars, esp), s.arch, net_debug))

        # r5: `reset -w` on each machine (patch 0020), each boot on a vars copy of its own.
        warm: dict[str, bool] = {}
        result.facts["warm_reset"] = warm
        for machine in WARM_RESET_MACHINES[s.arch]:
            warm[machine] = False
            reset_vars = t / f"{warm_reset_name(machine)}-vars.fd"
            shutil.copyfile(s.vars, reset_vars)

            def warm_reset_boot(g: Guest, machine: str = machine) -> None:
                g.prompt()
                try:
                    warm_reset(g)
                except BootError as err:
                    msg = f"the warm reset check (patch 0020) on -machine {machine}: {err}"
                    raise BootError(msg) from err
                warm[machine] = True

            attempt(
                warm_reset_name(machine),
                [],
                warm_reset_boot,
                machine_argv(qemu_argv(qemu_dir, s, reset_vars, esp), machine),
            )

        # r6 candidate: the display out of ErrOut with the knob false (patch
        # 0021), X64 only; the boots in order, on one vars copy of their own.
        if s.arch == "x64":
            err_out: dict[str, bool | None] = {}
            result.facts["err_out_display"] = err_out
            err_vars = t / "err-out-vars.fd"
            shutil.copyfile(s.vars, err_vars)
            for name, knob, display, write in ERR_OUT_BOOTS:
                err_out[name] = None

                def err_out_boot(
                    g: Guest, name: str = name, knob: str | None = knob, display: bool = display, write: bool = write
                ) -> None:
                    g.prompt()
                    consoles = err_out_consoles(g)
                    err_out[name] = any(_display(p) for p in consoles["ErrOut"])
                    problem = err_out_problem(consoles, display)
                    if problem is not None:
                        setting = f"{ERR_OUT_KNOB} not given" if knob is None else f"{ERR_OUT_KNOB}={knob}"
                        msg = f"the ErrOut check (patch 0021), {setting} (boot {name}): {problem}"
                        raise BootError(msg)
                    if write:
                        write_display_only_err_out(g)

                attempt(f"err-out-{name}", [], err_out_boot, err_out_argv(qemu_argv(qemu_dir, s, err_vars, esp), knob))

        if s.arch == "aarch64":
            cpus: dict[str, bool] = {}
            result.facts["cpu_models_reach_shell"] = cpus
            for cpu in AARCH64_CPUS:
                cpus[cpu] = False

                def reaches_shell(g: Guest, cpu: str = cpu) -> None:
                    try:
                        g.prompt()
                    except BootError as err:
                        msg = f"under -cpu {cpu}: {err}"
                        raise BootError(msg) from err
                    cpus[cpu] = True

                attempt(f"cpu-{cpu}", [], reaches_shell, qemu_argv(qemu_dir, s, vars_copy, esp, cpu))
    for shape in SHAPES:
        if shape not in modes:
            result.problems.append(f"{s.arch} {s.flavour}: no text modes measured for {shape}")
    return result
