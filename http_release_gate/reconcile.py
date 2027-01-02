"""Compare native named suite reports offline, without interpreting their policies."""
import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from .artifacts import check_id

LIMIT = 64 * 1024
POSITIONAL = re.compile(r"endpoint-[0-9]+")
COUNTS = ("tests", "failures", "errors", "skipped")
VERDICTS = ("pass", "block")
EXTRA_CASES = ("readiness", "suite-deadline")  # written beside the endpoints


class InvalidReport(ValueError):
    """Diagnostics defined here never include raw report data."""


@dataclass
class Report:
    cases: dict[str, str]
    decision: str
    counts: dict[str, int]


def _read(path):
    with open(path, "rb") as source:
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise InvalidReport("input exceeds 64 KiB")
    return data.decode("utf-8")


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise InvalidReport("duplicate JSON field")
    return data


def _nonfinite(_):
    raise InvalidReport("non-finite JSON number")


def _int(value):
    if len(value) > 64:
        raise InvalidReport("oversize JSON integer")
    return int(value)


def _float(value):
    number = float(value)
    if not math.isfinite(number):
        raise InvalidReport("non-finite JSON number")
    return number


def _identity(value, *, is_endpoint=False):
    try:
        name = check_id(value)
    except ValueError:
        raise InvalidReport("invalid or missing case ID") from None
    if POSITIONAL.fullmatch(name) or is_endpoint and name == "readiness":
        raise InvalidReport("reserved or positional case ID")
    return name


def _counts(statuses):
    counts = Counter(statuses)
    return {"tests": sum(counts.values()), "failures": counts["block"],
            "errors": 0, "skipped": counts["skipped"]}


def read_json(path):
    data = json.loads(_read(path), object_pairs_hook=_unique, parse_constant=_nonfinite,
                      parse_float=_float, parse_int=_int)
    if (type(data) is not dict or set(data) - {"decision", "endpoints", "readiness", "deadline", "enforced"}
            or data.get("decision") not in VERDICTS or type(data.get("endpoints")) is not list
            or not 1 <= len(data["endpoints"]) <= 20
            or "enforced" in data and type(data["enforced"]) is not bool):
        raise InvalidReport("expected native named JSON suite with 1-20 endpoints")

    cases: dict[str, str] = {}
    ready = "skipped"
    if "readiness" in data:
        readiness = data["readiness"]
        if (type(readiness) is not dict or set(readiness) != {"outcome", "attempts", "explanation"}
                or type(readiness["outcome"]) is not str
                or not (readiness["outcome"] in ("ok", "transport_error")
                        or readiness["outcome"] == "deadline_exceeded" and "deadline" in data
                        or re.fullmatch(r"http_[0-9]{3}", readiness["outcome"]))
                or type(readiness["attempts"]) is not int or not 1 <= readiness["attempts"] <= 31
                or type(readiness["explanation"]) is not str):
            raise InvalidReport("invalid JSON readiness")
        ready = readiness["outcome"]
        cases["readiness"] = "pass" if ready == "ok" else "block"

    late = False
    if "deadline" in data:
        deadline = data["deadline"]
        if (type(deadline) is not dict or set(deadline) != {"limit_ms", "outcome", "explanation"}
                or type(deadline["limit_ms"]) is not int or not 1 <= deadline["limit_ms"] <= 3600000
                or deadline["outcome"] not in ("ok", "exceeded") or type(deadline["explanation"]) is not str):
            raise InvalidReport("invalid JSON suite deadline")
        late = deadline["outcome"] == "exceeded"
        cases["suite-deadline"] = "block" if late else "pass"

    failed_readiness = ready not in ("ok", "skipped")
    for row in data["endpoints"]:
        if (type(row) is not dict or row.get("decision") not in VERDICTS
                or row.get("ready") != ready or type(row.get("samples")) is not int
                or not 0 <= row["samples"] <= 100
                or failed_readiness and (row["samples"] != 0 or row["decision"] != "block")
                or "completion" in row and (row["completion"] not in ("partial", "not_started") or not late
                                            or failed_readiness or row["decision"] != "block")
                or not failed_readiness and row["samples"] == 0 and "completion" not in row
                or row.get("completion") == "not_started" and row["samples"] != 0):
            raise InvalidReport("invalid JSON endpoint status or measurement state")
        name = _identity(row.get("name"), is_endpoint=True)
        if name in cases:
            raise InvalidReport(f"duplicate JSON case ID: {name}")
        cases[name] = "skipped" if failed_readiness or row.get("completion") == "not_started" else row["decision"]
    decision = "block" if "block" in cases.values() else "pass"
    if data["decision"] != decision:
        raise InvalidReport("contradictory JSON suite verdict")
    return Report(cases, decision, _counts(cases.values()))


def _xml_whitespace(value):
    return value is None or not value.strip()


def read_junit(path):
    data = _read(path)
    # Native XML is UTF-8. Reject declarations before handing input to ElementTree,
    # including internal DTD subsets and parameter entities. NUL rejects UTF-16/32.
    if "\0" in data or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", data, re.IGNORECASE):
        raise InvalidReport("DTD, entity declarations and non-UTF-8 XML are unsupported")
    declaration = re.match(r"^\ufeff?<\?xml\b[^?]*\?>", data)
    if declaration:
        encoding = re.search(r"encoding\s*=\s*([\'\"])([^\'\"]+)\1", declaration[0])
        if encoding and encoding[2].lower() != "utf-8":
            raise InvalidReport("non-UTF-8 XML is unsupported")
    root = ET.fromstring(data)
    if (root.tag != "testsuite" or root.get("name") != "HTTP Release Gate"
            or set(root.attrib) != {"name", *COUNTS} or not _xml_whitespace(root.text)
            or len(root) > 22):
        raise InvalidReport("expected one native JUnit testsuite with at most 22 cases")
    declared = {}
    for key in COUNTS:
        value = root.get(key, "")
        if not re.fullmatch(r"[0-9]{1,9}", value):
            raise InvalidReport("invalid JUnit counter")
        declared[key] = int(value)

    cases: dict[str, str] = {}
    statuses = []
    duplicates = set()
    endpoint_count = 0
    for case in root:
        if (case.tag != "testcase" or case.get("classname") != "http_release_gate"
                or set(case.attrib) - {"name", "classname", "time"}
                or not _xml_whitespace(case.text) or not _xml_whitespace(case.tail) or len(case) > 1):
            raise InvalidReport("invalid or ambiguous JUnit testcase")
        name = _identity(case.get("name"))
        endpoint_count += name not in EXTRA_CASES
        if endpoint_count > 20:
            raise InvalidReport("more than 20 JUnit endpoint cases")
        status = "pass"
        if len(case):
            result = case[0]
            if (result.tag not in ("failure", "skipped") or len(result)
                    or set(result.attrib) - {"message"} or not _xml_whitespace(result.tail)):
                raise InvalidReport("invalid or ambiguous JUnit case status")
            status = "block" if result.tag == "failure" else "skipped"
        statuses.append(status)
        if name in cases:
            duplicates.add(name)
        else:
            cases[name] = status
    decision = "block" if "block" in statuses else "pass"
    return Report(cases, decision, _counts(statuses)), declared, duplicates


def reconcile(json_report, junit_report, declared, duplicates):
    findings = []
    for name in sorted(duplicates):
        findings.append(f"duplicate JUnit case: {name}")
    for name in sorted(json_report.cases.keys() - junit_report.cases.keys()):
        findings.append(f"missing JUnit case: {name}")
    for name in sorted(junit_report.cases.keys() - json_report.cases.keys()):
        findings.append(f"unexpected JUnit case: {name}")
    for name in sorted((json_report.cases.keys() & junit_report.cases.keys()) - duplicates):
        if json_report.cases[name] != junit_report.cases[name]:
            findings.append(f"status mismatch: {name} (JSON {json_report.cases[name]}, JUnit {junit_report.cases[name]})")
    for key in COUNTS:
        actual = junit_report.counts[key]
        if declared[key] != actual:
            findings.append(f"JUnit declared {key} count mismatch: {declared[key]} != actual {actual}")
        if json_report.counts[key] != actual:
            findings.append(f"{key} count mismatch: JSON {json_report.counts[key]} != JUnit actual {actual}")
    if json_report.decision != junit_report.decision:
        findings.append(f"verdict mismatch: JSON {json_report.decision.upper()}, JUnit {junit_report.decision.upper()}")
    return findings


def main(argv):
    parser = argparse.ArgumentParser(
        prog="http-release-gate reconcile", allow_abbrev=False,
        description="Compare an explicitly named native JSON suite and native JUnit offline. "
                    "Exit 0 means the reports agree (including BLOCK), not that the release passes. "
                    "Exit 1 is a discrepancy; exit 2 is invalid or unsupported input.")
    parser.add_argument("json_report", metavar="JSON")
    parser.add_argument("junit_report", metavar="JUNIT")
    args = parser.parse_args(argv)
    try:
        left = read_json(args.json_report)
        right, declared, duplicates = read_junit(args.junit_report)
    except (OSError, UnicodeError, json.JSONDecodeError, ET.ParseError, RecursionError, OverflowError):
        print("Invalid or unreadable report (native UTF-8 JSON/JUnit, 64 KiB maximum each).", file=sys.stderr)
        return 2
    except InvalidReport as error:
        print(f"Invalid or unsupported report: {error}", file=sys.stderr)
        return 2
    except ValueError:
        print("Invalid report value.", file=sys.stderr)
        return 2
    findings = reconcile(left, right, declared, duplicates)
    if findings:
        print("Reports disagree:")
        for finding in findings:
            print(f"- {finding}")
        return 1
    print(f"Reports agree: {left.decision.upper()} ({left.counts['tests']} testcases).")
    return 0
