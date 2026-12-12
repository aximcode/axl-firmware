"""Reproducers of r3's patches 0011 (VirtioFsDxe), 0012 (LocalApic EOI)
and 0013 (TcpDxe), and r4's 0018 (MnpDxe), and the text modes behind patch
0021 (the ErrOut knob), run by hand against any image (DESIGN §4.30-4.32,
§4.43, §4.48).
vfs and tcp are the release's own boot checks (lib/axlfw/netfs.py,
DESIGN §4.38), run here on one image with the evidence of a failure.

    python3 -I tests/repro/repro.py <vfs|tcp|idle|burst|modes> <x64|aarch64> <code.fd> <vars.fd>
        --shell Shell_<ARCH>.efi --apps <dir from build-apps.sh> --out <dir>
        [--qemu-dir DIR] [--virtiofsd PATH] [--cpu MODEL] [--no-server] [--seconds N]
        [--rounds N] [--knob VALUE]

Each boots the image on the boot checks' QEMU command line
(lib/axlfw/boot.py) with the Shell on a FAT boot disk, and prints one
verdict line:

- vfs: a virtio-fs share (virtiofsd) holding VfsRace.efi and race.txt;
  VfsRace runs from the share, reading race.txt in the foreground and from
  a TPL_CALLBACK timer at once. PASS: `vfsrace: PASS` within BOUND.
  Without patch 0011 the guest hangs in VirtioFsDxe.
- tcp: a user-mode NIC with a host forward to guest port 5555 and a
  virtio-rng; TcpHold.efi, a resident server, accepts a host connection
  and holds it; then `reconnect -r`. GREEN: the prompt back within BOUND,
  TcpHold's two sockets (listener and accepted) gone, and the network
  usable again (TcpHold loaded again accepts). Without patch 0013 the
  reconnect never returns. --no-server is the control: the same boot and
  reconnect with no server.
- burst: the tcp boot with a UDP forward too; TcpHold holds a connection,
  and --rounds times (3 s apart) netfs.RX_BURST_FRAMES datagrams go to a
  guest port nothing listens on, then 6 bytes for TcpHold: the seconds
  from that send to TcpHold's `received 6 bytes` (netfs.rx_burst).
  Without patch 0018 the guest takes one frame per 10 ms tick.
- idle: KVM's exit counters (HMP `info stats vcpu`) over --seconds of an
  idle Shell, per second; patch 0012 lowers them.
- modes: std-VGA and the serial port, with the fw_cfg knob
  boot.ERR_OUT_KNOB set to --knob (not given without it); ConModes.efi
  prints ConOut's and StdErr's text modes, and the boot's ErrOut instances
  and the handles StdErr and ConsoleOut bind are printed
  (boot.err_out_consoles), then
  ConModes runs again after `mode 80 25`. A measurement, with no verdict.

On a failure, QEMU's registers, 40 samples of the PC and (X64) the frame
chain go to <out>/<name>.*; the X64 debug log (debugcon) or AARCH64's
second UART is <out>/<name>.debugcon or .uart1.
"""

from __future__ import annotations

import argparse
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from axlfw import boot, netfs  # noqa: E402

BOUND = netfs.BOUND
hmp_reply = boot._hmp_reply  # pyright: ignore[reportPrivateUsage]


def say(msg: str) -> None:
    """One line of the run's record."""
    print(msg, flush=True)


def evidence(g: boot.Guest, out: Path, name: str, arch: str) -> None:
    """Where a failed guest is: registers, PC samples, the frame chain."""
    if g.proc.poll() is not None:
        return
    samples: list[str] = []
    for _ in range(40):
        m = re.search(r"(?:RIP|PC)=\s*([0-9a-f]+)", g.monitor("info registers", timeout=5))
        if m:
            samples.append(m.group(1))
        time.sleep(0.05)
    (out / f"{name}.samples").write_text("\n".join(samples) + "\n")
    regs = g.monitor("info registers", timeout=5)
    (out / f"{name}.regs").write_text(regs)
    rip = re.search(r"(?:RIP|PC)=\s*([0-9a-f]+)", regs)
    rbp = re.search(r"RBP=([0-9a-f]+)", regs)
    say(f"{name}: at failure PC {rip.group(1) if rip else 'unknown'}; evidence in {out}/{name}.*")
    if arch != "x64" or not rbp:
        return
    frames = [rip.group(1)] if rip else []
    fp = int(rbp.group(1), 16)
    for _ in range(16):
        words = re.findall(r"0x([0-9a-f]{16})", hmp_reply(g.monitor(f"xp /2gx {fp:#x}", timeout=5)))
        if len(words) < 2 or int(words[0], 16) <= fp:
            break
        frames.append(words[1])
        fp = int(words[0], 16)
    (out / f"{name}.frames").write_text("\n".join(frames) + "\n")


def vcpu_stats(g: boot.Guest) -> dict[str, dict[str, int]]:
    """KVM's cumulative per-vCPU counters, per CPU."""
    stats: dict[str, dict[str, int]] = {}
    for cpu in ("0", "1"):
        g.monitor(f"cpu {cpu}", timeout=5)
        r = hmp_reply(g.monitor("info stats vcpu", timeout=5))
        stats[cpu] = {k: int(v) for k, v in re.findall(r"^\s*(\w+) \(cumulative\): (\d+)", r, re.M)}
    return stats


def run_idle(g: boot.Guest, name: str, seconds: float) -> int:
    """Exits per second of an idle Shell, per vCPU, after 10 s to settle."""
    time.sleep(10)
    a = vcpu_stats(g)
    t0 = time.monotonic()
    time.sleep(seconds)
    b = vcpu_stats(g)
    dt = time.monotonic() - t0
    keys = ("exits", "halt_exits", "io_exits", "mmio_exits", "irq_exits")
    for cpu, before in a.items():
        rates = {k: round((b[cpu][k] - before[k]) / dt, 1) for k in keys if k in before}
        say(f"{name}: vcpu{cpu} per second over {dt:.1f} s: {rates}")
    return 0


def run_vfs(g: boot.Guest, name: str) -> int:
    """VfsRace from the share, then reconnect -r; 0 on PASS."""
    try:
        line, took = netfs.vfs_race(g)
    except boot.BootError as err:
        say(f"{name}: RED {str(err).splitlines()[0]}")
        return 1
    say(f"{name}: {line} after {took:.1f} s; after reconnect -r the share lists race.txt again")
    return 0


def run_tcp(g: boot.Guest, name: str, port: int, server: bool) -> int:
    """reconnect -r with an accepted connection held; 0 on GREEN."""
    if not server:
        g.command("ifconfig -s eth0 static 10.0.2.15 255.255.255.0 10.0.2.2")
        took = netfs.reconnect(g)
        say(f"{name}: CONTROL reconnect -r with no server: " + ("hung" if took is None else f"{took:.1f} s"))
        return 1 if took is None else 0
    try:
        took, before = netfs.tcp_reconnect(g, port)
    except boot.BootError as err:
        say(f"{name}: RED {str(err).splitlines()[0]}")
        return 1
    say(f"{name}: GREEN reconnect -r {took:.1f} s; sockets {before} before, none after; a new server accepted")
    return 0


def run_burst(g: boot.Guest, name: str, port: int, udp_port: int, rounds: int) -> int:
    """The receive burst, rounds times; 0 when every round is within the bound."""
    netfs.load_tcphold(g)
    worst = 0.0
    with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
        client.sendall(b"hello\n")
        g.expect(re.compile(r"tcphold: received 6 bytes"), "TcpHold receiving 6 bytes", 30)
        for n in range(rounds):
            time.sleep(3)
            took = netfs.rx_burst(g, client, udp_port)
            worst = max(worst, took)
            say(f"{name}: round {n}: 6 bytes behind {netfs.RX_BURST_FRAMES} datagrams in {took:.3f} s")
    verdict = "GREEN" if worst <= netfs.RX_BURST_BOUND else "RED"
    say(f"{name}: {verdict} worst {worst:.3f} s (bound {netfs.RX_BURST_BOUND} s)")
    return 0 if verdict == "GREEN" else 1


CON_MODES_APP = "ConModes.efi"
_CON_MODES = re.compile(r"conmodes: StdErr [^\n]*\n")


def run_modes(g: boot.Guest, name: str) -> int:
    """ConOut's and StdErr's text modes, and the consoles; then again after
    `mode 80 25`. 0 unless the Shell fails."""
    for var, paths in boot.err_out_consoles(g).items():
        say(f"{name}: {var}: {' | '.join(paths)}")
    for when in ("at the prompt", "after `mode 80 25`"):
        if when != "at the prompt":
            g.command("mode 80 25")
        g.send(f"fs0:\\{CON_MODES_APP}\r")
        start = g.mark
        g.expect(_CON_MODES, f"{CON_MODES_APP}'s StdErr line")
        for line in g.output(start, g.mark).splitlines():
            if line.startswith("conmodes: "):
                say(f"{name}: {when}: {line[len('conmodes: '):]}")
        g.expect(boot.PROMPT, f"prompt after {CON_MODES_APP}")
    return 0


def main() -> int:
    """Parse the arguments, boot, run the mode."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("vfs", "tcp", "idle", "burst", "modes"))
    ap.add_argument("arch", choices=("x64", "aarch64"))
    ap.add_argument("code", type=Path)
    ap.add_argument("vars", type=Path)
    ap.add_argument("--shell", type=Path, required=True)
    ap.add_argument("--apps", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--qemu-dir", type=Path)
    ap.add_argument("--virtiofsd", type=Path, default=netfs.virtiofsd())
    ap.add_argument("--cpu", default=boot.AARCH64_CPU, help="AARCH64's CPU model")
    ap.add_argument("--no-server", action="store_true")
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--knob", help=f"modes: {boot.ERR_OUT_KNOB}'s value (not given without it)")
    a = ap.parse_args()
    mode: str = a.mode
    arch: str = a.arch
    out: Path = a.out
    apps: Path = a.apps
    name: str = a.name or f"{arch}-{mode}"
    out.mkdir(parents=True, exist_ok=True)
    s = boot.ImageSet(arch, "DEBUG", a.code, a.vars, a.shell, "edk2-stable202611")
    with tempfile.TemporaryDirectory(dir=out) as tmp, tempfile.TemporaryDirectory(prefix="axlfw-r-") as socks:
        t = Path(tmp)
        esp, vars_copy = netfs.esp_with(s, t, [apps / netfs.TCP_APP, *([apps / CON_MODES_APP] if mode == "modes" else [])])
        fsd: subprocess.Popen[bytes] | None = None
        port = netfs.free_port()
        udp_port = netfs.free_udp_port()
        if mode == "vfs":
            if a.virtiofsd is None:
                say(f"{name}: SETUP no virtiofsd (--virtiofsd, {netfs.VIRTIOFSD_ENV}, PATH or /usr/libexec)")
                return 2
            share = t / "share"
            share.mkdir()
            shutil.copyfile(apps / netfs.VFS_APP, share / netfs.VFS_APP)
            (share / netfs.RACE_FILE).write_bytes(netfs.RACE_BYTES)
            sock = Path(socks) / "fs.sock"
            try:
                fsd = netfs.start_virtiofsd(a.virtiofsd, share, sock, out / f"{name}.virtiofsd.log")
            except boot.BootError as err:
                say(f"{name}: SETUP {err}")
                return 2
            argv = netfs.vfs_argv(a.qemu_dir, s, vars_copy, esp, sock)
        elif mode in ("tcp", "burst"):
            argv = netfs.tcp_argv(a.qemu_dir, s, vars_copy, esp, port, a.cpu, udp_port)
        elif mode == "modes":
            knob: str | None = a.knob
            argv = boot.err_out_argv(boot.qemu_argv(a.qemu_dir, s, vars_copy, esp, a.cpu), knob)
        else:
            argv = boot.qemu_argv(a.qemu_dir, s, vars_copy, esp, a.cpu)
        if arch == "x64":
            argv += ["-debugcon", f"file:{out / (name + '.debugcon')}", "-global", "isa-debugcon.iobase=0x402"]
        else:
            argv += ["-serial", f"file:{out / (name + '.uart1')}"]
        g = boot.Guest(argv, out, Path(socks), name, BOUND * 3)
        rc = 1
        try:
            g.prompt()
            if mode == "vfs":
                rc = run_vfs(g, name)
            elif mode == "tcp":
                rc = run_tcp(g, name, port, not a.no_server)
            elif mode == "burst":
                rc = run_burst(g, name, port, udp_port, a.rounds)
            elif mode == "modes":
                rc = run_modes(g, name)
            else:
                rc = run_idle(g, name, a.seconds)
        except boot.BootError as err:
            say(f"{name}: BOOTERROR {err}")
        finally:
            if rc != 0:
                evidence(g, out, name, arch)
            g.close()
            if fsd:
                netfs.stop(fsd)
    return rc


if __name__ == "__main__":
    sys.exit(main())
