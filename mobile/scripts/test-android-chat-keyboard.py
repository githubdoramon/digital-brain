"""Run with a freshly opened Brain chat and a docked software keyboard on an Android test device."""

import argparse
import re
import subprocess
import time
import xml.etree.ElementTree as ET


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("serial", help="Android test device serial from adb devices")
    serial = parser.parse_args().serial

    def adb(*args):
        return subprocess.check_output(["adb", "-s", serial, *args], text=True, timeout=15)

    def input_bounds():
        dump = adb("exec-out", "uiautomator", "dump", "/dev/tty")
        nodes = ET.fromstring(dump.split("</hierarchy>")[0] + "</hierarchy>").findall(".//node")
        if not any(n.get("content-desc") == "Attach PDF" for n in nodes):
            raise RuntimeError("Open a Digital Brain chat with its composer visible.")
        field, = (n for n in nodes if n.get("class") == "android.widget.EditText")
        return tuple(map(int, re.findall(r"-?\d+", field.attrib["bounds"])))

    def keyboard_top():
        state = adb("shell", "dumpsys", "window")
        source = re.search(r"type=ime frame=\[-?\d+,(-?\d+)\].*? visible=(true|false)", state)
        if not source:
            raise RuntimeError("Android did not report IME window geometry.")
        return int(source[1]) if source[2] == "true" else None

    def wait_for_keyboard(visible):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (keyboard_top() is not None) == visible:
                return
            time.sleep(0.1)
        raise RuntimeError(f"Timed out waiting for keyboard visible={visible}.")

    if keyboard_top() is not None:
        raise RuntimeError("Start with the keyboard closed.")
    baseline = input_bounds()
    density = int(re.findall(r"density: (\d+)", adb("shell", "wm", "density"))[-1]) / 160
    for cycle in range(1, 4):
        left, top, right, bottom = baseline
        adb("shell", "input", "tap", str(left + (right - left) // 8), str((top + bottom) // 2))
        wait_for_keyboard(True)
        try:
            open_bottom = input_bounds()[3]
            gap_dp = (keyboard_top() - open_bottom) / density
            if abs(gap_dp - 8) > 1:
                raise AssertionError(f"Expected 8 dp above keyboard, measured {gap_dp:.1f} dp.")
        finally:
            adb("shell", "input", "keyevent", "BACK")
        wait_for_keyboard(False)
        restored = input_bounds()
        if restored != baseline:
            raise AssertionError(f"Input moved after dismissal: {baseline} -> {restored}")
        print(f"Cycle {cycle}: keyboard gap {gap_dp:.1f} dp, restored input bounds {restored}")


if __name__ == "__main__":
    main()
