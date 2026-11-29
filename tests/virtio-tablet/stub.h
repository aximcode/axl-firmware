/*
 * The types and constants VirtioInputDxe's VirtioTabletHandleEvent uses, as
 * OvmfPkg/VirtioInputDxe and MdePkg/Include/Protocol/AbsolutePointer.h
 * define them at the pinned tag, so that the function can be compiled on
 * the host. VIRTIO_INPUT_DEV holds only the fields the function touches
 * (patch 0019's frame fields among them; r3's function leaves them alone).
 */
#ifndef VIRTIO_TABLET_STUB_H
#define VIRTIO_TABLET_STUB_H

#include <stdint.h>
#include <string.h>

#define IN
#define OUT
#define VOID   void
#define TRUE   1
#define FALSE  0
#define CopyMem(Dest, Src, Len)  memcpy ((Dest), (Src), (Len))

typedef unsigned char  BOOLEAN;
typedef uint16_t       UINT16;
typedef uint32_t       UINT32;
typedef uint64_t       UINT64;

typedef struct {
  UINT64    CurrentX;
  UINT64    CurrentY;
  UINT64    CurrentZ;
  UINT32    ActiveButtons;
} EFI_ABSOLUTE_POINTER_STATE;

typedef struct {
  UINT16    Type;
  UINT16    Code;
  UINT32    Value;
} VIRTIO_INPUT_EVENT;

typedef struct {
  EFI_ABSOLUTE_POINTER_STATE    AbsPointerState;
  BOOLEAN                       AbsPointerReady;
  EFI_ABSOLUTE_POINTER_STATE    AbsPointerFrame;
  BOOLEAN                       AbsPointerFrameChanged;
} VIRTIO_INPUT_DEV;

#define EV_SYN      0x00
#define EV_KEY      0x01
#define EV_ABS      0x03
#define SYN_REPORT  0x00
#define BTN_LEFT    0x110
#define BTN_RIGHT   0x111
#define BTN_TOUCH   0x14a
#define ABS_X       0x00
#define ABS_Y       0x01
#define KEY_PRESSED 1

#define EFI_ABSP_TouchActive  0x00000001
#define EFI_ABS_AltActive     0x00000002

#endif
