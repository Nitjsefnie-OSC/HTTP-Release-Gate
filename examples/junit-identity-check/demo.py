"""Exercise report identity separately from the HTTP release decision."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree

CHECKER_COMMIT = "129ea0954d80b022182406b49dab8d87c79f3a6a"
ROOT = Path(__file__).resolve().parents[2]


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response({"/healthy": 200, "/failure": 503}.get(self.path, 404))
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_):
        pass


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_json(root: Path, module: str, *args: str):
    result = subprocess.run(
        [sys.executable, "-B", "-m", module, *args], check=False, cwd=root,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    require(not result.stderr, f"{module} wrote unexpected stderr: {result.stderr.strip()}")
    return result.returncode, json.loads(result.stdout)


def check_checkout(checker: Path):
    head = subprocess.run(
        ["git", "-C", str(checker), "rev-parse", "HEAD"], capture_output=True,
        text=True, encoding="utf-8", check=True, timeout=10,
    ).stdout.strip()
    require(head == CHECKER_COMMIT, f"Use the documented checker commit {CHECKER_COMMIT}")
    status = subprocess.run(
        ["git", "-C", str(checker), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
    ).stdout
    require(not status, "Use a clean, reviewed checker checkout")


def reconcile_reports(native: Path, xml: Path, duplicate: bool):
    raw_json, raw_xml = native.read_bytes(), xml.read_bytes()
    result = subprocess.run(
        [sys.executable, "-B", "-m", "http_release_gate", "reconcile", str(native), str(xml)],
        check=False, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    if duplicate:
        require(result.returncode == 2 and not result.stdout and "duplicate JSON case ID: check" in result.stderr,
                "Expected native reconciliation to reject an ambiguous JSON identity")
        label = "duplicate JSON case ID"
    else:
        require(result.returncode == 0 and not result.stderr and "Reports agree: BLOCK (2 testcases)." in result.stdout,
                "Expected native reports to agree on BLOCK")
        label = "agree on BLOCK"
    require(native.read_bytes() == raw_json and xml.read_bytes() == raw_xml, "Reconciliation modified a report")
    return result.returncode, label


def compare(server: ThreadingHTTPServer, work: Path, checker: Path | None):
    for label, second, expected in (("duplicate", "check", 1), ("distinct", "check-fail", 0)):
        policy = work / f"{label}.yml"
        xml = work / f"{label}.xml"
        native = work / f"{label}.json"
        policy.write_text(
            f"port: {server.server_port}\nendpoints:\n"
            "  - {name: check, route: /healthy, samples: 1, min-pct: 100}\n"
            f"  - {{name: {second}, route: /failure, samples: 1, min-pct: 100}}\n", encoding="utf-8",
        )
        gate_result = subprocess.run(
            [sys.executable, "-B", "-m", "http_release_gate", "--config", str(policy),
             "--format", "json", "--junit", str(xml)],
            check=False, cwd=ROOT, capture_output=True, timeout=30,
        )
        require(not gate_result.stderr, "Gate wrote unexpected stderr")
        gate_exit, gate = gate_result.returncode, json.loads(gate_result.stdout)
        native.write_bytes(gate_result.stdout)
        require(gate_exit == 1 and gate["decision"] == "block", "Expected the real 503 to block promotion")
        require([item["decision"] for item in gate["endpoints"]] == ["pass", "block"],
                "Expected one passing and one blocked endpoint")
        raw = xml.read_bytes()
        cases = ElementTree.fromstring(raw).findall("testcase")
        require([(c.get("classname"), c.get("name")) for c in cases] ==
                [("http_release_gate", "check"), ("http_release_gate", second)], "Unexpected native XML identity")
        require(cases[0].find("failure") is None and cases[1].find("failure") is not None,
                "Unexpected native XML outcomes")
        reconcile_exit, reconcile_label = reconcile_reports(native, xml, bool(expected))
        print(f"{label}: gate={gate_exit} ({gate['decision']}), reconcile={reconcile_exit} ({reconcile_label})")
        if checker is None:
            continue

        check_exit, report = run_json(checker, "junit_collision_check", "--format", "json", str(xml))
        require(check_exit == expected and report["status"] == ("issues" if expected else "clean"),
                "Unexpected report-identity checker result")
        summary = report["summary"]
        require(summary["unique_identities"] == 2 - expected and summary["collision_groups"] == expected and
                summary["potential_hidden_failure_groups"] == expected, "Unexpected identity counts")
        require(len(report["collisions"]) == expected, "Unexpected collision list")
        if expected:
            collision = report["collisions"][0]
            require(collision["code"] == "CONFLICTING_OUTCOMES" and collision["potential_hidden_failure"] is True,
                    "Expected a potential hidden-failure group")
        require(xml.read_bytes() == raw, "Checker modified XML")
        print(f"{label}: gate={gate_exit} ({gate['decision']}), identity={check_exit} ({report['status']}), "
              f"unique={summary['unique_identities']}, collisions={summary['collision_groups']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checker", type=Path, help="Optional clean, reviewed JUnit Collision Check checkout")
    args = parser.parse_args()
    checker = args.checker.resolve() if args.checker else None
    try:
        if checker is not None:
            check_checkout(checker)
        with tempfile.TemporaryDirectory(prefix="hrg-junit-identity-") as work, \
                ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                compare(server, Path(work), checker)
            finally:
                server.shutdown()
                thread.join()
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"Demo failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
