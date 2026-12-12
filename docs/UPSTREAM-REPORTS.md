# Upstream reports: drafts

Drafts of the reports DESIGN §5 item 15 asks for, for the owner to send to
edk2 (GitHub issues on tianocore/edk2, or patches to the list). Nothing here
has been sent. Each names the tag it was read at; re-read it at upstream's
master before sending, since master moves.

Two kinds:

- **Patches this repository carries** (0015-0019, and 0020, in
  r5): the report and the patch
  are ready; the patch is `patches/<name>` less its axl-firmware trailer.
- Not here: 0021 (the ErrOut knob, an r6 candidate, DESIGN §4.48) is a
  setting in this repository's own fw_cfg namespace, not a defect fix, and
  upstream's default is the behaviour it keeps; no report is drafted.
- Not here either: 0022 (the non-blocking knob for ArmPsciMpServicesDxe,
  an r6 candidate, DESIGN §4.49) departs from the PI spec on request, in
  this repository's fw_cfg namespace; upstream's refusal is what the spec
  asks, so no report is drafted.
- **Defects left alone** (DESIGN §4.40: real firmware has them too, so
  consumers keep their workarounds): reports only. Their descriptions come
  from axl-sdk's census for r3 (its file and line references are axl-sdk's)
  and were not all re-read here; each says which were.

## Patches

### NetworkPkg/DxeNetLib: an ASSERT when no EFI_RNG_PROTOCOL is found (patch 0015)

At edk2-stable202611. `PseudoRandom()` (DxeNetLib.c) ASSERTs when
`gBS->LocateProtocol (&gEfiRngProtocolGuid, ...)` fails. Since the
PixieFail fixes (CVE-2023-45237) the network drivers draw their
randomness there. On a platform whose only RNG is a driver the network
stack's own lifecycle can stop, the RNG is not there for a moment:
ArmVirtQemu under `-cpu cortex-a57` (no FEAT_RNG), with `virtio-rng-pci`
the only RNG, and the Shell's `reconnect -r`. The reconnect disconnects
every controller, virtio-rng among them, then connects them again in
handle order; Ip4Dxe starts before VirtioRngDxe and its configuration
asks for a random number: `ASSERT [Ip4Dxe] DxeNetLib.c(944)`. RELEASE
builds return the error, and the drivers start again later in the same
reconnect. Reproduced on QEMU 10.0.0, `-M virt -cpu cortex-a57 -device
virtio-rng-pci -device virtio-net-pci`, `reconnect -r` at the Shell.

Proposed fix: return the error with a DEBUG_ERROR line instead of the
ASSERT (the callers already handle the failure); patch 0015.

### MdeModulePkg/PcdDxe: memory allocated and freed under mPcdDatabaseLock (patch 0016)

At edk2-stable202611. `GetWorker()` calls `GetHiiVariable()` (which
allocates) and `FreePool()` with `mPcdDatabaseLock` held; `SetWorker()`
likewise around `SetHiiVariable()`; the callback register and unregister
workers allocate and free an entry under it. With the UEFI heap guard
(`PcdHeapGuardPropertyMask` BIT0|BIT1, pool and page types covering the
allocation), an allocation or free sets or clears guard pages through
`SetMemoryAttributes()`; on X64 OVMF that reaches CpuDxe's
`GetPageTableEntry()`, which reads the dynamic
`PcdPteMemoryEncryptionAddressOrMask`: PcdDxe again, on the lock it
holds: `ASSERT UefiLib.c(435): Lock->Lock == EfiLockReleased`. Seen as
OVMF X64 DEBUG with the heap guard and a TPM (`-device tpm-tis`) never
reaching BDS: Tcg2ConfigDxe's `InitializeTcg2VersionInfo()` reads the
DynamicHii `PcdTcgPhysicalPresenceInterfaceVer`. The frame chain is in
axl-firmware's DESIGN §5 item 14.

Proposed fix: patch 0016 (the variable calls made under a lock of their
own, `mPcdHiiVariableLock`, with `mPcdDatabaseLock` released; the
callback entries allocated and freed outside the lock).

### MdeModulePkg/TerminalDxe: a DEC terminal's deferred wrap is not followed (patch 0017)

At edk2-stable202611. A DEC VT, and every terminal emulating one (xterm,
VTE, xterm.js, PuTTY), defers its wrap: a character written to the last
column leaves the cursor there, and the line wraps (at the bottom row,
the screen scrolls) only when the next printable character comes; a CR,
LF or cursor move clears the wrap instead. `TerminalConOutOutputString()`
counts the wrap at once (GraphicsConsole scrolls at once). When the
output that follows a full line at the bottom row is a cursor move, as
the Shell's line editor sends after each key, the driver has counted a
scroll the terminal never made, and the serial screen is a row behind
from then on. Seen: a 504-character `echo` typed at the bottom of a
160x42 console leaves the serial terminal with a row holding the line's
end followed by words from its middle, everything below a row off; the
GOP console is right. Only TtyTerm is synchronized, by a CR LF after
every last column.

Proposed fix (patch 0017): for the DEC types (VT100, VT100+, VT-UTF8,
VT400, XtermR6, Linux), note the wrap the terminal has not taken and
write CR LF before the next output that is not a printable character.
Text that wraps keeps its bytes; CR LF is added only where the terminal
would diverge. (Upstream's TtyTerm approach, a CR LF after every last
column, would also work but puts a line break into every long line of a
serial log.)

### NetworkPkg/MnpDxe: the poll timer takes one frame per 10 ms (patch 0018)

At edk2-stable202611 (MnpIo.c unchanged since 2021). `MnpSystemPoll()`,
run every `MNP_SYS_POLL_INTERVAL` (10 ms), calls `MnpReceivePacket()`
once, which takes one frame from the SNP. A stack nobody polls (an idle
Shell, a resident service waiting for a connection) takes at most 100
frames a second; a burst waits in the NIC's ring and the host's queue
behind it, and every frame for the guest waits behind it. Measured
under QEMU 10.0.0 with virtio-net: 99.3-100.0 frames a second while a
backlog drained; a datagram burst delays a TCP segment by seconds.

Proposed fix (patch 0018): loop `MnpReceivePacket()` until it fails or a
budget (64) is reached, then dispatch the DPCs once.

### OvmfPkg/VirtioInputDxe: a tablet's frame is published event by event (patch 0019)

At edk2-stable202611. `VirtioTabletHandleEvent()` writes each EV_ABS and
EV_KEY event straight into the state `GetState()` returns and sets it
ready, and `VirtioInputGetDeviceData()` ignores EV_SYN. QEMU sends a
move as ABS_X, ABS_Y, SYN_REPORT and puts them on the ring one used
entry each, so a `GetState()` between them returns X moved and Y not:
a point the pointer never was at.

Proposed fix (patch 0019): gather a frame in a state of its own and
publish it at its SYN_REPORT.

### OvmfPkg/ResetSystemLib: ResetWarm() hangs on a machine without the i8042 (patch 0020)

At edk2-stable202611 (ResetSystemLib.c unchanged on master as of
2026-11-28, `cd6f706710`; searching tianocore/edk2's issues and pull
requests, and the web, for it found no report). `ResetWarm()` writes
0xFE to the keyboard controller's port 0x64 and calls `CpuDeadLoop()`.
QEMU's `-machine q35,i8042=off` and `-machine pc,i8042=off` have no
keyboard controller (QEMU 10.0.0, `hw/i386/pc.c`, `pc_superio_init`):
the write goes nowhere and every EfiResetWarm hangs, one vCPU at 100%,
no reset and no QMP event. `ResetCold()` is not affected: it writes
0xCF9 first (`cb7b12ee3`, 2013), the keyboard controller second.
Reproduced on QEMU 10.0.0 with OVMF X64 DEBUG and RELEASE: the Shell's
`reset -w` hangs on both machines without the i8042 (the vCPU's RIP the
same across samples, not halted), and returns to the Shell in about 1 s
with it; `reset` (cold) works on all.

Proposed fix (patch 0020): keep the keyboard controller first, so
nothing changes where it exists; after the 50 us `ResetCold()` already
waits, write RCPU (BIT2) to the reset control register at 0xCF9 with
SRST clear, the soft reset, matching the keyboard controller's pulse.
QEMU's PIIX3/PIIX4 (`hw/isa/piix.c`, `rcr_write`) and ICH9
(`hw/isa/lpc_ich9.c`, `ich9_rst_cnt_write`) both reset on any write with
RCPU set, the same `qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET)`
as the keyboard controller. SeaBIOS's `tryReboot()` falls back the same
way (the i8042, then `pci_reboot()` at 0xCF9). A reviewer may prefer
0xCF9 alone (QEMU has decoded it since 2013, and ResetCold relies on it)
or RCPU|SRST, as Linux's `reboot=p` writes for a warm reboot; on QEMU
all three reset the same way.

## Defects left alone (reports only)

### MdeModulePkg/ConSplitterDxe: key notifies left on a removed ConIn device

`ConSplitterTextInExDeleteDevice()` does not unregister the key notifies
ConSplitter registered on the device it drops. After a console
take-over evicts the keyboard (or TerminalDxe's ConIn) and the Shell
exits, the Shell's notifies stay on the evicted device, and the next
matching key calls freed code (a page fault). Fix: unregister them on
DeleteDevice. (axl-sdk: src/util/axl-console-device.c,
`forget_split_notifies`, required on edk2-stable202611; not re-read
here.)

### MdeModulePkg/ConSplitterDxe: the console mode reset when a ConOut device joins

A mode set (`mode C R`) before a device joins ConOut does not survive the
join: ConSplitter re-chooses the mode from what its devices share
(axl-firmware CONSUMERS.md, "The console size"). Expected: keep the
current mode when the new device has it. (axl-sdk; not re-read here.)

### MdeModulePkg/ConSplitterDxe: an ASSERT when a device with no 80x25 mode is added

`ConSplitterTextOutAddDevice()` / `ConsplitterSetConsoleOutMode()` call
`SetMode()` unconditionally; a member with no 80x25 mode makes the
fallback fail and `ASSERT (!EFI_ERROR (Status))` follows (a dead loop on
DEBUG, a wedge on RELEASE). Fix: tolerate the failure or pick a mode the
member has. (axl-sdk: ConSplitter.c:2977-2983 at its reading.)

### NetworkPkg/TcpDxe: Cancel of a Transmit being processed breaks the socket

`Cancel()` on a Transmit token TcpDxe is already sending unlinks and
frees the token while its data stays queued: `LinkedList.c(594)` ASSERT
on DEBUG. (axl-sdk: include/axl/axl-tcp.h; not re-read here.)

### NetworkPkg/MnpDxe: EFI_OUT_OF_RESOURCES from SNP Transmit is not retried

A frame the SNP refuses with EFI_OUT_OF_RESOURCES (its transmit ring
full) is dropped, and TCP recovers only at its retransmission timeout.
(axl-sdk: include/axl/axl-tcp.h; not re-read here.)

### ShellPkg: Execute()'s StatusCode in nested mode for a command that never ran

In the default nested mode `EfiShellExecute()` runs `Shell.efi -exit
<cmd>` and `StatusCode` is that Shell's exit code; every cannot-run path
(an unknown command, a missing .efi, two redirections) calls
`SetLastError (SHELL_NOT_FOUND)` without writing the command status, so
`StatusCode` is EFI_SUCCESS. (axl-sdk:
docs/AXL-Test-Guest-Pool-Design.md, read against master 2025-11.)

### ShellPkg: ConsoleLogger caches the screen's rows at Shell start

`ConsoleLogger` reads RowsPerScreen when the Shell starts and again only
on a SetMode through `gST->ConOut`; after a geometry change by another
path it ASSERTs or loops on scroll (ConsoleLogger.c:489 at axl-sdk's
reading). Fix: read the mode where it is used.

### ShellPkg: RestoreStdInStdOutStdErr frees a ConOut it did not allocate

When `gST->ConOut` was replaced while a command ran, the restore's
`CloseSimpleTextOutOnFile()` frees it (ConsoleWrappers.c:521-522 at
axl-sdk's reading): a Pool.c ASSERT. Fix: free only what it allocated.
