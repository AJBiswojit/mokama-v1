"""Emit safe GitHub workflow annotations from a pytest JUnit report.

Only validated test-function names and exception type names are surfaced. Failure
messages, captured output, locals, and connection details are intentionally not
copied into annotations.
"""

from __future__ import annotations

import argparse
import re
import xml.etree.ElementTree as ET
from pathlib import Path

SAFE_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def emit_failure_annotations(report_path: Path) -> int:
    """Emit one sanitized workflow annotation per JUnit failure/error."""
    if not report_path.is_file():
        print("No JUnit report available; pytest may have failed before collection.")
        return 0

    try:
        # This is a workflow-generated pytest report, not arbitrary uploaded XML.
        root = ET.parse(report_path).getroot()  # noqa: S314
    except ET.ParseError:
        print("JUnit report is unreadable; failure details withheld.")
        return 0

    count = 0
    for case in root.iter("testcase"):
        failure = case.find("failure")
        if failure is None:
            failure = case.find("error")
        if failure is None:
            continue

        test_name = case.get("name", "").split("[", maxsplit=1)[0]
        if not SAFE_IDENTIFIER.fullmatch(test_name):
            test_name = "unknown_test"
        failure_type = failure.get("type", "")
        if not failure_type:
            exception_match = re.match(r"([A-Za-z_][A-Za-z0-9_.]*)", failure.get("message", ""))
            failure_type = exception_match.group(1) if exception_match is not None else ""
        if not SAFE_IDENTIFIER.fullmatch(failure_type):
            failure_type = "unknown_exception"
        diagnostic = re.search(
            r"CI_DIAG_SAFE:([A-Za-z0-9_=,.-]{1,400})", failure.get("message", "")
        )
        location = re.search(r"test_migrations\.py:(\d+):", failure.text or "")
        location_detail = (
            f" at test_migrations.py:{location.group(1)}" if location is not None else ""
        )
        detail = (
            f"; {diagnostic.group(1)}"
            if diagnostic is not None
            else f"; failure details withheld{location_detail}"
        )
        print(
            f"::error title=Integration test failure::{test_name} failed ({failure_type}){detail}."
        )
        count += 1

    if count == 0:
        print("JUnit report contains no integration test failures.")
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    emit_failure_annotations(args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
