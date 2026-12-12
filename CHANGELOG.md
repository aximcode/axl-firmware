# Changelog

Each release is `<edk2 tag>-r<N>`; its section here is its release notes.

## edk2-stable202611-r6

Two patches (0021, 0022), each an fw_cfg knob that is off unless a guest
asks for it, and EFI_MP_SERVICES_PROTOCOL on AARCH64. Without the knobs a
guest boots as on r5, apart from AARCH64's MP services with `-smp 2` or
more. The image sets and their layout, the release format and the install
are as in r5, with three more `measured` facts; AARCH64's manifest
`defines` gain `MP_SERVICES_ENABLE=TRUE`. Built and published by CI from
the tag.

- **`0021-err-out-display-knob.patch`**: on X64, QEMU's
  `-fw_cfg name=opt/com.aximcode/ErrOutDisplay,string=n` keeps the PCI
  display out of ErrOut, so StdErr is the serial port alone and errors stay
  off the screen. Since edk2-stable202611 OVMF adds the display to ErrOut as
  well as ConOut on every boot (edk2 `2485aee40c`), which stays the default:
  without the knob, or with it true, nothing changes. With it false the
  display is also removed from an ErrOut a default boot or the guest
  wrote, one holding the display alone included. The cost:
  StdErr then runs at the serial port's mode (240x56) while ConOut runs at
  the mode the display and serial share (160x42). A new boot check on every
  X64 set (`measured.err_out_display`: five boots with the knob `n`, absent,
  `y`, `n` again, then `n` after the guest wrote ErrOut as the display
  alone, reading ErrOut and the handles StdErr binds). AARCH64
  is unchanged and has no such knob.
- **`tests/repro`** gains ConModes.efi and `repro.py modes`, which print
  ConOut's and StdErr's text modes.
- **AARCH64 has EFI_MP_SERVICES_PROTOCOL** (asked for by uwt,
  2026-12-11): ArmVirtQemu is built with `-D MP_SERVICES_ENABLE=TRUE`,
  upstream's switch (edk2 #13395, in 202611, default off), which adds
  `ArmPkg/Drivers/ArmPsciMpServicesDxe` (PSCI through QEMU `virt`). With
  `-smp 2` or more a guest finds the protocol and can run procedures on
  the APs; with one processor it finds none, as before. X64 is unchanged.
  A new check on every set: `measured.mp_services` (`dh -p MpService` in
  the serial boot, both arches).
- **`0022-mp-non-blocking-knob.patch`** (uwt; the owner's decision
  2026-12-12, default off): on AARCH64, QEMU's
  `-fw_cfg name=opt/com.aximcode/MpNonBlockingAfterReadyToBoot,string=y`
  keeps ArmPsciMpServicesDxe's non-blocking mode allowed after
  ReadyToBoot, so a Shell application can run work on an AP with a
  non-blocking `StartupThisAP`/`StartupAllAPs` (a WaitEvent) while the BSP
  goes on. Without the knob, or with it false, those calls return
  EFI_UNSUPPORTED after ReadyToBoot, as the PI spec says they must and as
  upstream has it. X64's MpInitLib allows them without any knob. A new
  boot check on every set (`measured.mp_startup`, MpProbe.efi from
  `tests/mp-probe/`): blocking and non-blocking `StartupThisAP` from the
  Shell with `-smp 2`, AARCH64 without and with the knob, X64 without.
  The probe targets one AP and requires each procedure to have run there;
  a non-blocking call passes only when its procedure was still running
  after `StartupThisAP` returned (`overlapped`), so a call that blocked
  until the procedure ended fails the check (`no-overlap`).
- **The manifest** gains `measured.err_out_display` (X64),
  `measured.mp_services` and `measured.mp_startup`, added fields, as
  `docs/RELEASE-FORMAT.md` allows; nothing else in the format changes.
- **Consumers:** axl-sdk's MP tests and its X64-only unit-mp gates assume
  AARCH64 has no MP services; its AARCH64 `-smp 4` run of
  `test-task-pool-mp-qemu.sh` stops printing SKIP and runs (CONSUMERS.md).

## edk2-stable202611-r5

One more patch (0020) with a check of its own, and a faster build. The
image sets and their layout, the release format and the install are as in
r4, with one more `measured` fact. Built and published by CI from the tag with gcc 15.2.0
(r4 was a local build with gcc 14.4.1 and aarch64-linux-gnu-gcc 14.1.1),
so every code image and embedded Shell differs from r4's in its bytes on
both arches; the vars templates are byte-identical. A consumer found no
difference in behaviour.

- **`0020-warm-reset-cf9.patch`**: on X64 with no i8042 (`-machine
  ...,i8042=off`, axl-sdk's `--no-ps2`, which CONSUMERS.md recommends) a
  warm reset (`EfiResetWarm`: the Shell's `reset -w`, or an OS's warm
  reboot through the runtime services) hung: OVMF's `ResetWarm` wrote only the keyboard
  controller's port 0x64, which that machine lacks, and the vCPU spun.
  It now writes 0x64 first as before (nothing changes where an i8042 is),
  waits 50 us, then writes the reset control register 0xCF9 with RCPU: the
  register `ResetCold` already writes first, and the one SeaBIOS and Linux
  fall back to after the keyboard controller. A new boot check
  on every image set (`measured.warm_reset`, one bool per `-machine`: X64
  `q35,i8042=off`, `pc,i8042=off`, `q35`, `pc`; AARCH64 `virt`): on r4 both
  `i8042=off` machines hung on DEBUG, RELEASE and GUARDED; on r5 all 15
  boots come back. Cold `reset` and the UEFI watchdog were never affected.
  A consumer that reset cold to avoid this on r4 (CONSUMERS.md, "A warm
  reset with `-machine i8042=off` needs r5") can drop that workaround.
  Upstream has no fix or report; a draft is in `docs/UPSTREAM-REPORTS.md`.
- **The manifest** gains `measured.warm_reset`, an added field, as
  `docs/RELEASE-FORMAT.md` allows; nothing else in the format changes.
- **Build (no effect on what the images do):** `build.sh build --only
  <set>[,<set>]` builds and checks the named image sets for development
  and never packs a release; each set builds in an edk2 workspace of its
  own, `min(JOBS/2, sets)` of them at once, two jobs each in a full build.
  A full build on a 12-CPU host took 892 s at `JOBS=4` (1056 s one set at a
  time) and 715 s with every CPU (953 s one set at a time); X64 outputs are byte-identical to a
  one-at-a-time build (DESIGN §4.47). The build paths inside DEBUG
  images' debug strings now name the per-set workspace. `build.sh build`
  needs bash 5.1 or later; `install`, `check` and `fetch` do not.

## edk2-stable202611-r4

*A local build.* r4's assets were built on AlmaLinux 10 x86_64 (gcc 14.4.1,
aarch64-linux-gnu-gcc 14.1.1; the manifest's `built_by.how` is `local`, from
`f090f09`) and published by hand, not by CI as r1-r3 were (GitHub's
runner, gcc 15.2.0). Every `build.sh` check passed on it, the X64 baseline
instruction check among them, and a consumer booted its RELEASE X64 under
TCG's `-cpu qemu64`. CI's own build of the tag (run 46342570065) passed
every check too; only its publish step failed, the release already
existing. The published tarball is kept so that pins of its sha256 hold.

Three more patches (0017-0019), each with a check of its own; the
images, the release format and the install are as in r3, with two more
`measured` facts.

- **`0017-terminal-pending-wrap.patch`**: on a DEC-style serial terminal
  (VT100, VT100+, VT-UTF8, VT400, XtermR6, Linux) a line that filled the
  bottom row and was followed by a cursor move (the Shell's line editor,
  after each key) left the serial screen a row behind the firmware's, and
  later lines overwrote earlier ones (axl-sdk's console-visual
  `info/echo-long`). TerminalDxe now writes CR LF before such a move, so
  the terminal wraps where the firmware counted. Text that wraps is the
  same bytes as before. A new boot check on all six image sets
  (`measured.serial_wrap`).
- **`0018-mnp-rx-budget.patch`**: an idle network stack took one frame a
  10 ms tick, 100 a second, so a burst delayed every later frame by
  seconds. MnpDxe now takes up to 64 a tick. A new check in the TCP boot:
  6 bytes behind 150 datagrams arrive within 0.2 s (`measured.rx_burst`;
  r3 1.19 s, r4 0.01 s). Network timing changes: re-run a network suite
  before pinning r4.
  - *Consumers' tests that relied on the old drain pace.* axl-sdk's full
    run on r4 (both arches) found two, each failing on r4 and passing on
    r3, the firmware working as designed: `ssh-admission`'s
    tx-backpressure case asserted a pause that came only because the
    guest drained one frame per 10 ms (its header says it relies on that
    pace; the server was correct, all 8000 replies, its queue bounded);
    `http-throughput`'s "chunk raised/lowered mid-send" case, whose 1 MiB
    GET now finishes before the mid-send change (the body's md5 right).
    axl-sdk is making both independent of the firmware; r4 is not to be
    pinned before it has.
- **`0019-virtio-tablet-syn.patch`**: a virtio tablet's state (X, Y, the
  buttons) is published whole at the end of each frame (SYN_REPORT), so
  `GetState()` never returns X moved and Y not yet. A new host-compiled
  check of the handler in `tests/firmware-tests.sh`.
- Verified by axl-sdk on r4, both arches: its unit, lint, gate, image
  and loop suites all green; integration X64 394 passed, AARCH64 170, the
  failures being the two above, one that fails on r3 alike, and two that
  passed alone (load); the stale-words defect fixed (console-visual's 152
  captures, none unclassified, as on r3). axlvmpool's current work (a
  virtio-serial driver, memfd RAM, a TPM class, a second virtio-fs share)
  needs no firmware change.
- Upstream report drafts for 0015-0019 and the defects real firmware
  keeps: `docs/UPSTREAM-REPORTS.md`.

## edk2-stable202611-r3

Eleven more patches (0006-0016): console and input fixes (the PS/2
mouse, serial Ctrl-S, wide characters on VT100, the Shell's delete of an
absent file, the virtio mouse's wheel), driver fixes (virtio-fs from a
timer, `reconnect -r` with a TCP connection held or with only
virtio-rng, a cheaper APIC EOI, PcdDxe's lock under the heap guard), an
AARCH64 TPM, and a second serial port on AARCH64 (0005). A third image set per arch, GUARDED (the heap guard, no
descriptor); a manifest field naming the images for real hardware;
AARCH64's serial console VT-UTF8; new boot checks (Ctrl-S, TPM, guard,
reconnect, TCP and virtio-fs); and an installer conformance fixture.
Text modes, the X64 GOP (1280x800), SMBIOS and the descriptors' numbering
are as in r2.

- **`0005-pci-serial.patch`**: ArmVirtQemu now builds PciSioSerialDxe,
  so an AARCH64 guest given a PCI 16550 UART (QEMU's `-device
  pci-serial,chardev=...`) gets a second EFI_SERIAL_IO beside the
  PL011's, as X64 guests already did. The console stays on the PL011:
  the new port is a console only when a ConIn, ConOut or ErrOut variable
  names it. X64 is built as in r2 (the patch touches only ArmVirtPkg).
  The driver check now requires PciSioSerialDxe on both arches.
  ArmVirtQemu's BDS now connects the port even when QEMU gives a boot
  order (a `bootindex`), so it has its EFI_SERIAL_IO without a `connect -r`.
- **Console and input fixes** (r3 console):
  - `0006-ps2-mouse-sio.patch`: X64's PS/2 mouse works: SioBusDxe gains a
    PNP0F13 child (the HID QEMU's DSDT gives it), so Ps2MouseDxe binds
    (`Acpi(PNP0F13,0x0)`); QEMU sends it
    events while no USB or virtio mouse is its active one.
  - `0007-shell-ctrl-s.patch`: a serial Ctrl-S (0x13) pauses the Shell's
    output, and the next key resumes it, as a keyboard's Ctrl-S does (in
    `edit` and `hexedit` too, and for a terminal's XOFF). A new boot
    check, `ctrl-s`, on all four image sets.
  - `0008-terminal-widechar.patch`: on a VT100 (or PC-ANSI, TTY ...)
    terminal, a character beyond ASCII is written as `?`, not as its low
    byte (U+0141 was `A`, U+010D a carriage return).
  - `0009-shell-delete-absent.patch`: the Shell's `DeleteFileByName` of a
    file that does not exist returns `EFI_NOT_FOUND`, where it created
    the file, deleted it and returned success (a virtiofs host saw both).
  - `0010-virtio-mouse-wheel.patch`: `virtio-mouse-pci`'s wheel reaches
    `RelativeMovementZ`, and its `ResolutionZ` is 8.
  - **AARCH64's serial console is VT-UTF8**, as X64's: DEL (0x7f) is
    Backspace (on r2 it was Delete, so `abX`, DEL, `c` gave `abXc`), and
    box drawing goes out as UTF-8. The measured text modes are unchanged.
    The boot check now types a DEL at the prompt on all four image sets.
  - A new static check: every patch the release requires was applied,
    the patched copy is the source with the patches applied, and its C
    was compiled from that copy (`build.sh check`: each is listed in `edk2.patches`).
- **`hardware_images`** in `manifest.json`: per arch, the image to ship
  to real hardware, where a DEBUG build's ASSERT can halt the machine:
  `{"x64": "release/x64", "aarch64": "release/aarch64"}`. Checked: a
  release whose entry names a missing image, another arch's, or one not
  RELEASE is not packed. `default_flavour` stays `DEBUG`, and the
  manifest stays format 2: no existing field was removed or reshaped
  (`edk2.patches` lists every patch, and AARCH64's `verified.drivers`
  PciSioSerialDxe).
- **`0011-virtiofs-tpl.patch`**: VirtioFsDxe serializes its file
  protocols at TPL_CALLBACK, as FAT does. A timer or event callback that
  read a virtio-fs file while the Shell (or anything at a lower TPL) was
  in a file call on the same kind of volume could hang the guest or
  overwrite the other call's request; now one call waits for the other.
  A caller above TPL_CALLBACK, outside the UEFI spec, now ASSERTs on
  DEBUG, as it does with FAT.
- **`0012-localapic-eoi.patch`**: each local APIC register access, the
  timer's EOI on every tick among them, reads the APIC base MSR once,
  not twice. An idle X64 guest under KVM exits about 420 times a second
  fewer (about 1,340 to 910 on an Intel host). Behaviour is unchanged,
  TDX included.
- **`0013-tcp-clone-child.patch`**: a Shell `reconnect -r`, or a NIC
  disconnect, while a resident server holds an accepted TCP connection
  returns, where it hung forever; the accepted connection is destroyed
  with its listener (its pending tokens complete with an error, and the
  peer is not told). A listener at its backlog no longer leaks a
  reference that caused the same hang.
- **The guarded image** (`guarded/x64`, `guarded/aarch64`): the DEBUG
  build with edk2's UEFI page and pool guards (`PcdHeapGuardPropertyMask`
  0x03, pool and page types 0x1E), so a write past a pool buffer or a page
  allocation faults at the write. It has no QEMU descriptor, so no
  descriptor search picks it: select it by path, by the manifest's
  `images["guarded/<arch>"]` (`flavour` `GUARDED`), or by axlvmpool's
  `config.toml` pin (docs/CONSUMERS.md). Checked: its three PCDs, and a
  boot in which a one-byte pool overrun faults on GUARDED and passes on
  DEBUG. Slower and larger than DEBUG (docs/DESIGN.md §4.34).
- **install.py**: checks every image set a manifest lists, requiring the
  four (an install from an r2 checkout refuses r3); refuses a duplicate
  member, a member over 128 MiB and a release over 1 GiB before writing
  anything; and says a truncated or uncompressed tarball is one, where it
  raised before. `tests/conformance/` is the installer conformance
  fixture other installers vendor.
- The driver check also requires VirtioInputDxe and RamDiskDxe on both
  arches (both were in every r1 and r2 image). docs/CONSUMERS.md: an
  absolute pointer is `-device virtio-tablet-pci` (`usb-tablet` gives
  none), and networking needs an RNG (RDRAND, `-cpu max`, or
  `-device virtio-rng-pci`).
- **`0014-aarch64-tpm-pei-map.patch`**: an AARCH64 guest with a TPM
  (`-device tpm-tis-device`, swtpm over `-tpmdev emulator`) no longer
  dies in PEI. r2 stopped after its banner with "Synchronous Exception"
  (a translation fault at 0x0c000000, the TPM, in Tcg2ConfigPei's first
  read of it): since edk2's 158c1b614, PEI maps only the console UART and
  fw_cfg, the cause patch 0003 fixed for the second PL011. The patch maps
  the TPM's region, found in the device tree, as the UART's is mapped.
  Without a TPM nothing changes; X64 is built as in r2.
- **A TPM boot check** on every image set: a boot with swtpm attached
  must reach the Shell, and read PCRs 0-7 through the Tcg2 protocol. The
  build and CI now need swtpm. `measured.tpm` in the manifest records it.
  PCRs 0-7 were measured stable across warm and cold reboots of an
  unchanged guest on both arches.
- **`0015-reconnect-rng.patch`**: the Shell's `reconnect -r` no longer
  stops a DEBUG image with `ASSERT [Ip4Dxe] DxeNetLib.c(944)` when a NIC
  is present and virtio-rng is the only RNG (AARCH64 under `-cpu
  cortex-a57`, X64 without RDRAND). DxeNetLib now returns its
  documented EFI_NOT_FOUND without asserting, and the network drivers
  start again later in the same reconnect, as RELEASE images already
  did; RELEASE code is unchanged. A new boot check, `reconnect`, runs
  `reconnect -r` on all four image sets and requires a DHCP lease after
  it (`reconnect_network` in each image's `measured`).
- **`0016-pcd-lock-hii.patch`**: PcdDxe no longer allocates or frees
  memory while holding its database lock (reading or writing a
  DynamicHii PCD's variable, registering or removing a set callback).
  With the heap guard an allocation calls the CPU driver, which on X64
  reads a dynamic PCD: the GUARDED X64 image ASSERTed and never booted
  with a TPM attached. Other images behave as before.
- **TCP and virtio-fs boot checks** on the DEBUG and RELEASE sets:
  `reconnect -r` while a resident server holds an accepted TCP connection
  must return (patch 0013), and a virtio-fs file read from a timer beside
  the Shell's must neither hang nor corrupt (patch 0011). The virtio-fs
  one needs virtiofsd: skipped, said, without it, unless
  `AXLFW_REQUIRE_VIRTIOFS=1`; CI installs it and requires it.
  `measured.tcp_reconnect` and `measured.vfs_race` record them.
- Each new tag re-checks every patch against upstream.

## edk2-stable202611-r2

Two fixes for r1: a serial Ctrl-C reached the UEFI Shell no more, and
r1's X64 images need an x86-64-v3 CPU. Everything else is as in r1.

- **r1's X64 images need an x86-64-v3 CPU** (Haswell or later, or a TCG
  CPU model with BMI1, BMI2, MOVBE and LZCNT, such as `-cpu max`). They
  were built on GitHub's Ubuntu 26.04 runner, whose gcc defaults to
  x86-64-v3, and edk2's X64 flags name no `-march`: SEC, PEI, DXE and the
  Shell hold about two thousand BMI1, BMI2, MOVBE and LZCNT instructions,
  and on an older CPU, or under TCG with `-cpu qemu64` or `Nehalem`, r1
  stops at once on "X64 Exception Type - 06(#UD - Invalid Opcode)". Under
  KVM on a v3 host, as in r1's own checks, it boots. AARCH64 is not
  affected.
- **X64 is now built for baseline x86-64**: `-march=x86-64` on edk2's X64
  C flags, in the build's own `tools_def.txt` (no edk2 file changes).
  A new check, before packing, holds every X64 module of each image (SEC,
  PEI, DXE, the Shell) to it twice: its makefiles compile with
  `-march=x86-64`, and its code, disassembled, holds no instruction of
  x86-64-v2, -v3 or -v4 (CMPXCHG16B, LAHF/SAHF, POPCNT, SSE3, SSSE3,
  SSE4.1/4.2, BMI1, BMI2, LZCNT, MOVBE, AVX, AVX2, FMA, F16C, AVX-512),
  nor of AES-NI, PCLMULQDQ, SHA, ADX, GFNI or RDSEED.
  It fails on a build without the pin.
- **CI's boots on epoll, not io_uring.** An intermittent virtio-gpu boot
  hang on CI points, by the state QEMU was left in, to the runner's QEMU
  (Ubuntu's 10.2.1), whose io_uring main loop can lose a wakeup (fixed
  upstream in QEMU 10.2.2, 961fcc0f22 and 2ae361ef1d), not to the
  firmware. CI now
  sets `kernel.io_uring_disabled=2` before the boots and states the
  setting and QEMU's version in its log. A consumer that boots on
  Ubuntu 26.04's QEMU 10.2.1 with io_uring allowed may meet the same hang,
  with any firmware.

- **The regression.** On r1, both arches and both flavours, a Ctrl-C typed on
  the serial console (0x03) did not stop a running Shell command or script:
  the prompt came back only when it ended. edk2-stable202602 broke within a
  fraction of a second. The cause is upstream `184fb6b1035e`
  ("MdeModulePkg/TerminalDxe: Fix handling of shift state in
  notifications", issue #12281, first in edk2-stable202608): TerminalDxe now
  fires a key notification only when the registration's shift state equals
  the key's. The Shell registers its break (0x03) and pause (0x13) with
  Control held, and a terminal sends those characters with no shift state,
  so none matched. Upstream accepted that shift-state notifications never
  fire over a serial line; no upstream fix exists for the Shell's.
- **`0004-terminal-control-keys.patch`**, in TerminalDxe's
  `IsKeyRegistered`: a key with no shift state that is a control character
  0x01-0x1A (Ctrl+A to Ctrl+Z, as a terminal sends them) matches a
  registration whose shift state is only Control (left, right or both),
  except Backspace, Tab, LF and CR (0x08, 0x09, 0x0A, 0x0D): a terminal
  sends those for keys of their own, and plain typing with Enter must
  not fire a Ctrl+M registration. Every other case keeps #12281's exact
  match, so RCtrl+n still does not fire on a plain 'n'. It serves every
  registrant of a Ctrl key, not only the Shell. The owner decided
  (2026-11-25) to carry it here, with no upstream report; each new tag
  re-checks it. A host test compiles the patched function and checks the
  exact set of characters it matches.
- **A new boot check**, on every image set: a Shell script ticking for a
  minute, broken by a serial 0x03, must bring the prompt back within 10 s
  (0.10 s measured), with no restart, and the Shell must then run a
  command. It fails on r1.
- **Ctrl-S over serial still does not pause output**, and it did not on
  edk2-stable202602 either: the Shell's notification function acts on a
  pause only for 's' with Control held, never for 0x13. The patch delivers
  0x13 to it; the Shell ignores it.
- **A licence list per image** (`images.<dir>.licenses` in the
  manifest): the licence texts that image needs, each `{path, chosen}`,
  so a consumer that vendors some images copies only theirs. edk2's
  licence always; then every third-party part compiled into a module of
  the image, derived from edk2's build report and checked against the
  objects the build compiled. X64: edk2 and OpenSSL. AARCH64: edk2,
  OpenSSL, libfdt (BSD-2-Clause chosen, GPL not) and libtl (MIT chosen,
  GPL-2.0-or-later not). The manifest stays format 2.
- **A second reading of every image.** Before packing, edk2's own VolInfo
  (from the build) lists each code image's files again, and the set must
  equal the FV walker's (uefi_firmware): two independent parsers agree.
  150 files on X64, 123 on AARCH64.
- Each new tag re-checks all four patches against upstream.

## edk2-stable202611-r1

The first release.

- edk2 `edk2-stable202611` (`556dcfb466e9f05affeaff881d738807f8156d3c`), with
  the VirtioRng fix `8ba02634` and the LPA2 fix `b8df7d9c`: AARCH64 boots under
  `-cpu max` (202511 to 202602 hung there after the banner, edk2 issue #11962).
- X64 (OvmfPkgX64, q35) and AARCH64 (ArmVirtQemu, virt), each DEBUG (the
  default; QEMU's bundled debug flavour) and RELEASE, with QEMU v10.0.0's build
  flags.
- Patches: `0001-pointer-drivers.patch` (UsbMouseDxe and
  UsbMouseAbsolutePointerDxe on both arches, Ps2MouseDxe on X64);
  `0002-bochs-display-video.patch` (QemuVideoDxe for `bochs-display` on
  AARCH64).
- `0003-map-debug-uart.patch`: AARCH64 DEBUG with a second UART (its debug
  output) boots again; upstream 202611 faulted in PEI (`158c1b614`, FAR
  0x9040030). Carried here, not reported upstream.
- Each new tag re-checks all three patches against upstream and drops any
  upstream has fixed.
- The front page after the Shell's `exit` (`PcdBootManagerMenuFile` = UiApp).
- The firmware version (SMBIOS type 0's BIOS version) is `edk2-stable202611`.
- Text modes measured per arch and display, in the manifest.
- DEBUG symbols per arch in separate tarballs.
