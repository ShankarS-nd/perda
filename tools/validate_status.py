#!/usr/bin/env python3
"""Plain-English status of a validate job's device run, read from the framework's own print log.

Usage:  python3 tools/validate_status.py <path-to-print-log> [testcase_order ...]

`testcase_order` (optional) is the -t list the run was started with, e.g. TC_5968 TC_5965 TC_5966
TC_5964 TC_5967, so completed-but-unlisted testcases can be told apart from the one still running.
If omitted, the tool infers order from the log itself (less reliable for the very first testcase).
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

STATUS_DOC = re.compile(r"status_document \{(.*)\}$")
STEP_LINE = re.compile(r"__________(\S+) started__________")
FILE_NAME = re.compile(r"'file_name': '([^']+)'")
TEST_ID = re.compile(r"'TestId': '([^']+)'")
TIME_TAKEN = re.compile(r"'time_taken': '([^']+)'")
TEST_STATUS = re.compile(r"'test_status': '([^']+)'")


def tc_name(file_name: str) -> str:
    m = re.match(r"(TC_\d+)", file_name)
    return m.group(1) if m else file_name


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    log = Path(sys.argv[1])
    order = sys.argv[2:]
    text = log.read_text(errors="replace")

    completed: list[dict[str, str]] = []
    for line in text.splitlines():
        if "status_document {" not in line or "status_document.get" in line:
            continue
        fn = FILE_NAME.search(line)
        if not fn:
            continue
        completed.append({
            "tc": tc_name(fn.group(1)),
            "status": (TEST_STATUS.search(line) or [None, "?"]).group(1) if TEST_STATUS.search(line) else "?",
            "time": (TIME_TAKEN.search(line) or [None, "?"]).group(1) if TIME_TAKEN.search(line) else "?",
        })

    done_names = [c["tc"] for c in completed]
    remaining = [t for t in order if t not in done_names] if order else []
    current = remaining[0] if remaining else "(next testcase)"

    last_step = None
    for m in STEP_LINE.finditer(text):
        last_step = m.group(1)

    print(f"{len(completed)} testcase(s) finished" + (f" of {len(order)}" if order else "") + ":")
    for c in completed:
        mark = "PASS" if c["status"] == "Pass" else "FAIL" if c["status"] == "Fail" else c["status"]
        print(f"  {c['tc']}: {mark}  ({c['time']})")

    if remaining or not order:
        if last_step:
            print(f"\nNow running: {current}  ->  currently at {last_step}")
        else:
            print(f"\nNow running: {current}  ->  just starting")
        if len(remaining) > 1:
            print(f"Still to come after this: {', '.join(remaining[1:])}")
    else:
        print("\nAll testcases finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
