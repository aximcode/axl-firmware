/*
 * A host harness for VirtioInputDxe's VirtioTabletHandleEvent, as patched by
 * patches/0019-virtio-tablet-syn.patch. tests/firmware-tests.sh cuts the
 * function out of the patched VirtioTablet.c into VirtioTabletHandleEvent.c
 * and compiles it with this file and stub.h.
 *
 * It feeds the events of QEMU's frames one at a time, as the driver's timer
 * may take them from the ring, and after each says what GetState () would
 * return: "<step>: not ready" or "<step>: x=.. y=.. buttons=..".
 */
#include <stdio.h>

#include "stub.h"

#include "VirtioTabletHandleEvent.c"

static VIRTIO_INPUT_DEV  mDev;

static void
Feed (
  const char  *Step,
  UINT16      Type,
  UINT16      Code,
  UINT32      Value
  )
{
  VIRTIO_INPUT_EVENT  Event = { Type, Code, Value };

  VirtioTabletHandleEvent (&mDev, &Event);
  if (!mDev.AbsPointerReady) {
    printf ("%s: not ready\n", Step);
    return;
  }

  /* GetState (): the state, and Ready cleared. */
  mDev.AbsPointerReady = FALSE;
  printf (
    "%s: x=%llu y=%llu buttons=%u\n",
    Step,
    (unsigned long long)mDev.AbsPointerState.CurrentX,
    (unsigned long long)mDev.AbsPointerState.CurrentY,
    mDev.AbsPointerState.ActiveButtons
    );
}

int
main (
  void
  )
{
  Feed ("move x", EV_ABS, ABS_X, 100);
  Feed ("move y", EV_ABS, ABS_Y, 200);
  Feed ("move syn", EV_SYN, SYN_REPORT, 0);
  Feed ("empty syn", EV_SYN, SYN_REPORT, 0);
  Feed ("press", EV_KEY, BTN_LEFT, KEY_PRESSED);
  Feed ("press syn", EV_SYN, SYN_REPORT, 0);
  Feed ("x alone", EV_ABS, ABS_X, 300);
  Feed ("x alone syn", EV_SYN, SYN_REPORT, 0);
  Feed ("release", EV_KEY, BTN_LEFT, 0);
  Feed ("release syn", EV_SYN, SYN_REPORT, 0);
  return 0;
}
