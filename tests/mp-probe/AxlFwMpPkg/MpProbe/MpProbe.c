/** @file
  The MP services boot check (lib/axlfw/mp.py): from the Shell, so after
  ReadyToBoot, run a procedure on an application processor through
  EFI_MP_SERVICES_PROTOCOL.StartupThisAP, first in blocking mode, then in
  non-blocking mode (a WaitEvent), and print what each returned.

  Its lines, each starting "axlfw-mp: " and each printed whole, by one
  Print, so a DEBUG line emitted during a call cannot split it:
    processors <n> enabled <n> bsp <index> ap <index>
    blocking <status> on <index|none>
    non-blocking <status> [on <index|none> overlapped|no-overlap]
    non-blocking <status> no signal within <s> s
    done
  or, with no protocol, "no MpServices protocol (<status>)" then "done".
  "ap" is the processor both calls target; "on" is the index WhoAmI gave
  the procedure, "none" when it did not run.

  Overlap: in the non-blocking call the procedure spins, bounded (about
  MP_PROBE_OVERLAP_SECONDS, from a loop calibrated on the BSP), until the
  BSP says StartupThisAP has returned. A call that really is non-blocking
  returns while the procedure spins: "overlapped". A driver that ran the
  procedure to completion before returning leaves it to its bound:
  "no-overlap". A refused call (EFI_UNSUPPORTED on ArmPsciMpServicesDxe
  after ReadyToBoot) prints its status alone.

  If the WaitEvent never comes, the AP may still hold the context: the
  probe then says so and exits without closing the event, and the context
  is static, so nothing the AP can reach is freed.
**/

#include <PiDxe.h>
#include <Library/BaseLib.h>
#include <Library/PrintLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include <Protocol/MpService.h>

#define MP_PROBE_NOT_RUN          ((UINTN)-1)
#define MP_PROBE_POLL_US          10000
#define MP_PROBE_SIGNAL_POLLS     3000
#define MP_PROBE_SIGNAL_SECONDS   ((MP_PROBE_POLL_US * MP_PROBE_SIGNAL_POLLS) / 1000000)
#define MP_PROBE_CALIBRATE_100NS  1000000
#define MP_PROBE_CALIBRATIONS_PER_SECOND  10
#define MP_PROBE_OVERLAP_SECONDS  5
#define MP_PROBE_LINE             160

typedef struct {
  EFI_MP_SERVICES_PROTOCOL    *Mp;
  volatile UINTN              RanOn;
  volatile BOOLEAN            Returned;
  volatile BOOLEAN            Overlapped;
  UINTN                       SpinLimit;
} MP_PROBE_CONTEXT;

//
// Static: after a lost WaitEvent the AP may still write it.
//
STATIC MP_PROBE_CONTEXT  mContext;
STATIC volatile BOOLEAN  mCalibrationDone;

STATIC
UINTN
MpProbeSpin (
  IN volatile BOOLEAN  *Flag,
  IN UINTN             Limit
  )
{
  UINTN  Count;

  for (Count = 0; (Count < Limit) && !*Flag; Count++) {
    CpuPause ();
  }

  return Count;
}

STATIC
VOID
EFIAPI
MpProbeCalibrationTimer (
  IN EFI_EVENT  Event,
  IN VOID       *Context
  )
{
  mCalibrationDone = TRUE;
}

/**
  The spin bound for about MP_PROBE_OVERLAP_SECONDS: MpProbeSpin's count in
  a 100 ms timer on the BSP, scaled. 0 if the timer cannot be made.
**/
STATIC
UINTN
MpProbeCalibrate (
  VOID
  )
{
  EFI_EVENT  Timer;
  UINTN      Count;
  UINTN      Scale;

  if (EFI_ERROR (gBS->CreateEvent (EVT_TIMER | EVT_NOTIFY_SIGNAL, TPL_CALLBACK, MpProbeCalibrationTimer, NULL, &Timer))) {
    return 0;
  }

  mCalibrationDone = FALSE;
  if (EFI_ERROR (gBS->SetTimer (Timer, TimerRelative, MP_PROBE_CALIBRATE_100NS))) {
    gBS->CloseEvent (Timer);
    return 0;
  }

  Count = MpProbeSpin (&mCalibrationDone, MAX_UINTN);
  gBS->CloseEvent (Timer);
  Scale = MP_PROBE_CALIBRATIONS_PER_SECOND * MP_PROBE_OVERLAP_SECONDS;
  if (Count == 0) {
    Count = 1;
  }

  return (Count > MAX_UINTN / Scale) ? MAX_UINTN : Count * Scale;
}

STATIC
VOID
EFIAPI
MpProbeProcedure (
  IN OUT VOID  *Buffer
  )
{
  MP_PROBE_CONTEXT  *Context;
  UINTN             Index;

  Context = Buffer;
  Index   = MP_PROBE_NOT_RUN;
  if (EFI_ERROR (Context->Mp->WhoAmI (Context->Mp, &Index))) {
    Index = MP_PROBE_NOT_RUN;
  }

  Context->RanOn = Index;
  if (Context->SpinLimit != 0) {
    MpProbeSpin (&Context->Returned, Context->SpinLimit);
    Context->Overlapped = Context->Returned;
  }
}

/**
  Print one line, prefixed, in a single Print. EFIAPI: edk2's VA_LIST on
  X64 GCC is the Microsoft ABI's, which a variadic function must use too.
**/
STATIC
VOID
EFIAPI
MpProbeSay (
  IN CONST CHAR16  *Format,
  ...
  )
{
  CHAR16   Line[MP_PROBE_LINE];
  VA_LIST  Marker;

  VA_START (Marker, Format);
  UnicodeVSPrint (Line, sizeof (Line), Format, Marker);
  VA_END (Marker);
  Print (L"axlfw-mp: %s\n", Line);
}

/**
  "none" or the index the procedure recorded, in Buffer.
**/
STATIC
CHAR16 *
MpProbeRanOn (
  OUT CHAR16  *Buffer,
  IN  UINTN   Size
  )
{
  if (mContext.RanOn == MP_PROBE_NOT_RUN) {
    UnicodeSPrint (Buffer, Size, L"none");
  } else {
    UnicodeSPrint (Buffer, Size, L"%u", (UINT32)mContext.RanOn);
  }

  return Buffer;
}

EFI_STATUS
EFIAPI
UefiMain (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_STATUS                 Status;
  EFI_MP_SERVICES_PROTOCOL   *Mp;
  UINTN                      Processors;
  UINTN                      Enabled;
  UINTN                      Bsp;
  UINTN                      Ap;
  UINTN                      Poll;
  UINTN                      SpinLimit;
  BOOLEAN                    Signalled;
  EFI_EVENT                  Done;
  EFI_PROCESSOR_INFORMATION  Info;
  CHAR16                     RanOn[24];

  Status = gBS->LocateProtocol (&gEfiMpServiceProtocolGuid, NULL, (VOID **)&Mp);
  if (EFI_ERROR (Status)) {
    MpProbeSay (L"no MpServices protocol (%r)", Status);
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  Processors = 0;
  Enabled    = 0;
  Bsp        = 0;
  Status     = Mp->GetNumberOfProcessors (Mp, &Processors, &Enabled);
  if (!EFI_ERROR (Status)) {
    Status = Mp->WhoAmI (Mp, &Bsp);
  }

  if (EFI_ERROR (Status)) {
    MpProbeSay (L"GetNumberOfProcessors or WhoAmI failed (%r)", Status);
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  //
  // The first enabled processor that is not the BSP.
  //
  for (Ap = 0; Ap < Processors; Ap++) {
    if ((Ap != Bsp) && !EFI_ERROR (Mp->GetProcessorInfo (Mp, Ap, &Info)) &&
        ((Info.StatusFlag & PROCESSOR_ENABLED_BIT) != 0))
    {
      break;
    }
  }

  if (Ap == Processors) {
    MpProbeSay (L"processors %u enabled %u bsp %u", (UINT32)Processors, (UINT32)Enabled, (UINT32)Bsp);
    MpProbeSay (L"no enabled AP");
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  SpinLimit = MpProbeCalibrate ();
  if (SpinLimit == 0) {
    MpProbeSay (L"the calibration timer failed");
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  MpProbeSay (
    L"processors %u enabled %u bsp %u ap %u",
    (UINT32)Processors,
    (UINT32)Enabled,
    (UINT32)Bsp,
    (UINT32)Ap
    );

  mContext.Mp        = Mp;
  mContext.RanOn     = MP_PROBE_NOT_RUN;
  mContext.SpinLimit = 0;
  Status             = Mp->StartupThisAP (Mp, MpProbeProcedure, Ap, NULL, 0, &mContext, NULL);
  MpProbeSay (L"blocking %r on %s", Status, MpProbeRanOn (RanOn, sizeof (RanOn)));

  Status = gBS->CreateEvent (0, TPL_APPLICATION, NULL, NULL, &Done);
  if (EFI_ERROR (Status)) {
    MpProbeSay (L"CreateEvent failed (%r)", Status);
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  mContext.RanOn      = MP_PROBE_NOT_RUN;
  mContext.Returned   = FALSE;
  mContext.Overlapped = FALSE;
  mContext.SpinLimit  = SpinLimit;
  MemoryFence ();
  Status = Mp->StartupThisAP (Mp, MpProbeProcedure, Ap, Done, 0, &mContext, NULL);
  Signalled = FALSE;
  mContext.Returned = TRUE;
  MemoryFence ();
  if (EFI_ERROR (Status)) {
    MpProbeSay (L"non-blocking %r", Status);
    gBS->CloseEvent (Done);
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  //
  // The BSP is free meanwhile; the driver's timer callback signals Done
  // when the AP has finished. Bounded, so a lost signal is said.
  //
  for (Poll = 0; !Signalled && (Poll < MP_PROBE_SIGNAL_POLLS); Poll++) {
    if (gBS->CheckEvent (Done) == EFI_SUCCESS) {
      Signalled = TRUE;
    } else {
      gBS->Stall (MP_PROBE_POLL_US);
    }
  }

  if (!Signalled) {
    //
    // The AP may still hold mContext: leave the event open and exit.
    //
    MpProbeSay (L"non-blocking %r no signal within %u s", Status, (UINT32)MP_PROBE_SIGNAL_SECONDS);
    MpProbeSay (L"done");
    return EFI_SUCCESS;
  }

  MpProbeSay (
    L"non-blocking %r on %s %s",
    Status,
    MpProbeRanOn (RanOn, sizeof (RanOn)),
    mContext.Overlapped ? L"overlapped" : L"no-overlap"
    );
  gBS->CloseEvent (Done);
  MpProbeSay (L"done");
  return EFI_SUCCESS;
}
