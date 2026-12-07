#!/usr/bin/env python3
"""Verify the 8-bit SSBO PoC patch is present in a built Turnip driver .so.

The patch sets storage_8bit=True on the a6xx gen4 base in
src/freedreno/common/freedreno_devices.py. That flips one byte in the
compiled device table: the Adreno 660 (FD660) entry's props.storage_8bit.

This script locates the FD660 entry in the .so by its distinctive
magic_raw register block and reads that one byte. It needs only
python3 -- no readelf, no NDK, no Mesa source.

Usage:
  verify_8bit_poc.py <path-to-libvulkan_freedreno.so>
  verify_8bit_poc.py --header <freedreno_dev_info.h> <path-to-.so>
Exit 0: patch is present (storage_8bit=1).  Exit 1: patch is absent.
Exit 2: the entry could not be found, or the offsets could not be
derived (the device-table layout probably changed upstream; see below).

Offsets are from struct fd_dev_info in
src/freedreno/common/freedreno_dev_info.h (compiled with offsetof()):

  Nov 25, 2026 -- Mesa main then, armsx2 axfl3-005:
      main:   magic_raw = 80, props.storage_8bit = 745  (diff 665)
      armsx2: magic_raw = 76, props.storage_8bit = 741  (diff 665)
  Dec 3, 2026 -- current main AND current armsx2 (axfl3-006/007,
  armsx2/main HEAD); both trees now agree:
      magic_raw = 80, props.storage_8bit = 749  (diff 669)

What moved (upstream, picked up by the armsx2 rebase): a new
uint32_t gmem_size in fd_dev_info, a broken_msaa_z24s8_ubwc_quirk bool
and three max_desc_prefetches_* uint32s in props, and
QCTDD05884411/QCTDD10982019 bitfields in quirks. The Dec 3 failure
mode: the old constants read offset 745, which is now
props.ubwc_unorm_snorm_int_compatible -- False on FD660 -- so the old
script failed every current build with "storage_8bit=0" even though
the patch WAS in the driver. The patch itself still applies cleanly
to both trees; only this verifier had drifted.

--header derives both offsets from the actual header (compiles a tiny
offsetof program with $CC, default cc) instead of trusting the
hardcoded values. The builder passes the header from the tree it just
built, so the offsets can never drift again: if the struct changes,
the derived values follow it. Without --header, the hardcoded Dec 3
values (80/749) are used. A derivation failure exits 2 loudly rather
than silently falling back to possibly-stale constants.
"""
import argparse
import os
import shlex
import struct
import subprocess
import sys
import tempfile

# FD660 magic_raw: 12 {reg, value} pairs (uint32 each), unique to FD660.
MAGIC_RAW = [
    (38916, 31), (38917, 2), (41208, 2), (46592, 83918848),
    (34304, 0), (44547, 5120), (44544, 16777216), (48644, 0),
    (38400, 33554432), (3602, 1), (36353, 0), (36356, 68157440),
]
# Hardcoded Dec 3, 2026 values (current Mesa main and current armsx2).
MAGIC_RAW_OFF = 80
STORAGE_8BIT_OFF = 749

_OFFSET_C = """\
#include <stdio.h>
#include <stddef.h>
#include "%(header)s"
/* The header declares fd_dev_info_raw(); define a stub so this links. */
const struct fd_dev_info *fd_dev_info_raw(const struct fd_dev_id *id) {
    (void)id; return 0;
}
int main(void) {
    printf("magic_raw=%%zu storage_8bit=%%zu\\n",
        offsetof(struct fd_dev_info, magic_raw),
        offsetof(struct fd_dev_info, props.storage_8bit));
    return 0;
}
"""


def derive_offsets(header_path):
    """Compile a tiny offsetof program against the header; return
    (magic_raw_off, storage_8bit_off). Raises RuntimeError on failure."""
    header_abs = os.path.abspath(header_path)
    if not os.path.isfile(header_abs):
        raise RuntimeError(f"header not found: {header_path}")
    cc = shlex.split(os.environ.get("CC", "cc"))
    with tempfile.TemporaryDirectory(prefix="fd-offsets-") as tmp:
        src = os.path.join(tmp, "offsets.c")
        exe = os.path.join(tmp, "offsets")
        with open(src, "w") as f:
            f.write(_OFFSET_C % {"header": header_abs})
        compile_cmd = cc + ["-o", exe, src]
        proc = subprocess.run(compile_cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                "failed to compile offsetof program with "
                + " ".join(compile_cmd) + ":\n" + proc.stderr)
        proc = subprocess.run([exe], capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"offsetof program failed: {proc.stderr}")
        try:
            parts = dict(kv.split("=") for kv in proc.stdout.split())
            return int(parts["magic_raw"]), int(parts["storage_8bit"])
        except (KeyError, ValueError):
            raise RuntimeError(
                f"could not parse offsetof output: {proc.stdout!r}")


def main():
    parser = argparse.ArgumentParser(
        description="Verify the 8-bit SSBO PoC patch in a Turnip .so")
    parser.add_argument("so", help="path to libvulkan_freedreno.so")
    parser.add_argument("--header",
                        help="freedreno_dev_info.h to derive offsets from")
    args = parser.parse_args()

    if args.header:
        try:
            magic_off, storage_off = derive_offsets(args.header)
        except RuntimeError as e:
            print(f"ERROR: {e}")
            return 2
        print(f"Derived offsets from {args.header}: "
              f"magic_raw={magic_off}, storage_8bit={storage_off}")
    else:
        magic_off, storage_off = MAGIC_RAW_OFF, STORAGE_8BIT_OFF

    try:
        data = open(args.so, "rb").read()
    except OSError as e:
        print(f"ERROR: cannot read {args.so}: {e}")
        return 2
    anchor = b"".join(struct.pack("<II", reg, val) for reg, val in MAGIC_RAW)
    idx = data.find(anchor)
    if idx < 0:
        print("ERROR: FD660 device-table entry not found in " + args.so)
        print("  (the device-table layout probably changed upstream; "
              "re-derive MAGIC_RAW_OFF / STORAGE_8BIT_OFF)")
        return 2
    entry = idx - magic_off
    flag = data[entry + storage_off]
    if flag == 1:
        print(f"OK: FD660 storage_8bit=1 -- PoC patch is present in {args.so}")
        return 0
    print(f"FAIL: FD660 storage_8bit={flag} (expected 1) -- "
          f"PoC patch is NOT in {args.so}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
