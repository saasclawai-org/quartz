"""Quartz WROOM ESP32 app updater (v089.15) - preserves wallet + WiFi.

Put this file NEXT to quartz-app-v08915.bin, then run:  python flash_wroom.py
Follow the on-screen steps: unplug the board, hold BOOT, plug in, release.
Requires: pip install esptool pyserial
"""
import glob
import os
import subprocess
import sys
import time

import serial.tools.list_ports as lp

os.chdir(os.path.dirname(os.path.abspath(__file__)))

BIN = "quartz-app-v08915.bin"
if not os.path.exists(BIN):
    alts = sorted(glob.glob("quartz-app-v08*.bin"))
    if alts:
        BIN = alts[-1]  # newest versioned name

if not os.path.exists(BIN):
    print("ERROR: no quartz-app-v08*.bin found next to flash_wroom.py")
    sys.exit(1)

OFFSET = "0x20000"  # app partition (classic ESP32 layout)
CHIP = "esp32"


def flash(port, before):
    cmd = [sys.executable, "-m", "esptool",
           "--chip", CHIP, "--port", port, "--baud", "460800",
           "--before", before, "--after", "hard_reset",
           "write-flash", OFFSET, BIN]
    print("\n>>> esptool (%s) on %s - writing %s (app only - wallet + WiFi preserved)\n" % (before, port, BIN))
    return subprocess.run(cmd).returncode


baseline = {p.device for p in lp.comports()}
print("Ports now: " + (", ".join(sorted(baseline)) or "none"))
print()
print("1) Unplug the board (if plugged in).")
print("2) HOLD its BOOT button, plug USB back in, keep holding 2s, release.")
print("3) Standby - I detect the port and flash automatically.")
print()
print("Waiting for the board...")

gone = set()
waited = 0.0
while True:
    current = {p.device for p in lp.comports()}
    for p in (baseline - current):
        gone.add(p)
    new = (current - baseline) | (current & gone)
    if new:
        port = sorted(new)[0]
        print("\nDetected %s - flashing %s (~1 min). DO NOT unplug!" % (port, BIN))
        rc = flash(port, "no-reset")
        if rc != 0:
            print("\nNo sync while parked - retrying with auto-reset...")
            rc = flash(port, "default-reset")
        print()
        if rc == 0:
            print("SUCCESS - app updated, wallet + WiFi preserved.")
            print("Replug the board once - it rejoins the network with the new firmware.")
        else:
            print("FAILED (exit %d) - paste the output above back to me." % rc)
        sys.exit(rc)
    time.sleep(0.5)
    waited += 0.5
    if waited % 15 == 0:
        print("  still waiting (%ds)... if the board is already plugged in: "
              "unplug it, then do the BOOT plug-in" % int(waited))
