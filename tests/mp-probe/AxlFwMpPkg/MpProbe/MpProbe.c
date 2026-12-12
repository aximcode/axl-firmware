/** @file
  The MP services boot check (lib/axlfw/mp.py): from the Shell, so after
  ReadyToBoot, run a procedure on an application processor through
  EFI_MP_SERVICES_PROTOCOL.StartupThisAP, first in blocking mode, then in
  non-blocking mode (a WaitEvent), and print what each returned.

  Its lines, each starting MP_PROBE_PREFIX:
    processors <n> enabled <n> bsp <index>
    blocking <status> on <index|none>
    non-blocking <status> [on <index|none>]
    non-blocking <status> no signal within <s> s
    done
  or, with no protocol, "no MpServices protocol (<status>)" then "done".
  "on" is the processor index WhoAmI gave the procedure, "none" when it did
  not run; the BSP's index there would mean it ran on the BSP. A
  non-blocking call that is refused (EFI_UNSUPPORTED on ArmPsciMpServicesDxe
  after ReadyToBoot) prints its status alone.
**/

#include <PiDxe.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include <Protocol/MpService.h>

#define MP_PROBE_NOT_RUN        ((UINTN)-1)
#define MP_PROBE_POLL_US        10000
#define MP_PROBE_SIGNAL_POLLS   3000
#define MP_PROBE_SIGNAL_SECONDS ((MP_PROBE_POLL_US * MP_PROBE_SIGNAL_POLLS) / 1000000)

typedef struct {
  EFI_MP_SERVICES_PROTOCOL    *Mp;
  volatile UINTN              RanOn;
} MP_PROBE_CONTEXT;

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
}

/**
  Print " on <index>" or " on none" for what the procedure recorded.
**/
STATIC
VOID
MpProbePrintRanOn (
  IN MP_PROBE_CONTEXT  *Context
  )
{
  if (Context->RanOn == MP_PROBE_NOT_RUN) {
    Print (L" on none\n");
  } else {
    Print (L" on %u\n", (UINT32)Context->RanOn);
  }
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
  EFI_EVENT                  Done;
  MP_PROBE_CONTEXT           Context;
  EFI_PROCESSOR_INFORMATION  Info;

  Status = gBS->LocateProtocol (&gEfiMpServiceProtocolGuid, NULL, (VOID **)&Mp);
  if (EFI_ERROR (Status)) {
    Print (L"axlfw-mp: no MpServices protocol (%r)\n", Status);
    Print (L"axlfw-mp: done\n");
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
    Print (L"axlfw-mp: GetNumberOfProcessors or WhoAmI failed (%r)\n", Status);
    Print (L"axlfw-mp: done\n");
    return EFI_SUCCESS;
  }

  Print (L"axlfw-mp: processors %u enabled %u bsp %u\n", (UINT32)Processors, (UINT32)Enabled, (UINT32)Bsp);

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
    Print (L"axlfw-mp: no enabled AP\n");
    Print (L"axlfw-mp: done\n");
    return EFI_SUCCESS;
  }

  Context.Mp    = Mp;
  Context.RanOn = MP_PROBE_NOT_RUN;
  Status        = Mp->StartupThisAP (Mp, MpProbeProcedure, Ap, NULL, 0, &Context, NULL);
  Print (L"axlfw-mp: blocking %r", Status);
  MpProbePrintRanOn (&Context);

  Status = gBS->CreateEvent (0, TPL_APPLICATION, NULL, NULL, &Done);
  if (EFI_ERROR (Status)) {
    Print (L"axlfw-mp: CreateEvent failed (%r)\n", Status);
    Print (L"axlfw-mp: done\n");
    return EFI_SUCCESS;
  }

  Context.RanOn = MP_PROBE_NOT_RUN;
  Status        = Mp->StartupThisAP (Mp, MpProbeProcedure, Ap, Done, 0, &Context, NULL);
  if (EFI_ERROR (Status)) {
    Print (L"axlfw-mp: non-blocking %r\n", Status);
  } else {
    //
    // The BSP is free meanwhile; the driver's timer callback signals Done
    // when the AP has finished. Bounded, so a lost signal is said.
    //
    for (Poll = 0; Poll < MP_PROBE_SIGNAL_POLLS; Poll++) {
      if (gBS->CheckEvent (Done) == EFI_SUCCESS) {
        break;
      }

      gBS->Stall (MP_PROBE_POLL_US);
    }

    if (Poll == MP_PROBE_SIGNAL_POLLS) {
      Print (L"axlfw-mp: non-blocking %r no signal within %u s\n", Status, (UINT32)MP_PROBE_SIGNAL_SECONDS);
    } else {
      Print (L"axlfw-mp: non-blocking %r", Status);
      MpProbePrintRanOn (&Context);
    }
  }

  gBS->CloseEvent (Done);
  Print (L"axlfw-mp: done\n");
  return EFI_SUCCESS;
}
