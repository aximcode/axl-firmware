/** @file
  ConModes: the text modes of the console output devices, for the ErrOut
  knob's measurement (patch 0021). ConSplitter gives StdErr the modes of
  ErrOut's devices and ConOut those of ConOut's: with the display in ConOut
  and not in ErrOut the two can differ (edk2 2485aee40c's reason for putting
  the display in both).

  Prints, for ConOut (the system table's) and StdErr (the protocol on the
  system table's StandardErrorHandle, ConSplitter's StdErr when the Shell has
  not redirected it):
    conmodes: <name> mode <n> of <max> (<cols>x<rows>); modes <cols>x<rows> ...
**/

#include <Uefi.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiLib.h>
#include <Protocol/SimpleTextOut.h>

/**
  Print one console output device's current mode and every mode it has.

  @param[in] Name  The device's name in the line.
  @param[in] Out   The device, or NULL.
**/
STATIC
VOID
ShowModes (
  IN CONST CHAR16                     *Name,
  IN EFI_SIMPLE_TEXT_OUTPUT_PROTOCOL  *Out
  )
{
  UINTN  Cols;
  UINTN  Rows;
  INT32  Mode;

  if ((Out == NULL) || (Out->Mode == NULL)) {
    Print (L"conmodes: %s none\n", Name);
    return;
  }

  Print (L"conmodes: %s mode %d of %d", Name, Out->Mode->Mode, Out->Mode->MaxMode);
  if (!EFI_ERROR (Out->QueryMode (Out, (UINTN)Out->Mode->Mode, &Cols, &Rows))) {
    Print (L" (%lux%lu)", (UINT64)Cols, (UINT64)Rows);
  }

  Print (L"; modes");
  for (Mode = 0; Mode < Out->Mode->MaxMode; Mode++) {
    if (!EFI_ERROR (Out->QueryMode (Out, (UINTN)Mode, &Cols, &Rows))) {
      Print (L" %lux%lu", (UINT64)Cols, (UINT64)Rows);
    }
  }

  Print (L"\n");
}

/**
  The application's entry point: ConOut's modes, then StdErr's.

  @param[in] ImageHandle  This image.
  @param[in] SystemTable  The system table.

  @retval EFI_SUCCESS  Always.
**/
EFI_STATUS
EFIAPI
ConModesMain (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_SIMPLE_TEXT_OUTPUT_PROTOCOL  *StdErr;

  ShowModes (L"ConOut", SystemTable->ConOut);
  StdErr = NULL;
  if (EFI_ERROR (
        gBS->HandleProtocol (
               SystemTable->StandardErrorHandle,
               &gEfiSimpleTextOutProtocolGuid,
               (VOID **)&StdErr
               )
        ))
  {
    StdErr = NULL;
  }

  ShowModes (L"StdErr", StdErr);
  return EFI_SUCCESS;
}
