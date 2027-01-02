"""Native offline report reconciliation, with no public endpoints."""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from xml.etree import ElementTree as ET

from http_release_gate.cli import main
from http_release_gate.suite import write_junit


def row(name, decision="pass", ready="skipped"):
    return {"name": name, "decision": decision, "ready": ready,
            "samples": 1 if ready in ("ok", "skipped") else 0,
            "durations_ms": [1] if ready in ("ok", "skipped") else [],
            "explanation": "fictional", "outcomes": {}}


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.native = self.folder / "native.json"
        self.junit = self.folder / "native.xml"

    def reports(self, rows, readiness=None, decision="block", enforced=True):
        suite = {"decision": decision, "endpoints": rows}
        if not enforced:
            suite["enforced"] = False
        if readiness is not None:
            suite["readiness"] = readiness
        self.native.write_text(json.dumps(suite), encoding="utf-8")
        self.junit.unlink(missing_ok=True)
        write_junit(self.junit, rows, readiness)

    def mutate_xml(self, change):
        root = ET.parse(self.junit).getroot()
        change(root)
        ET.ElementTree(root).write(self.junit, encoding="utf-8")

    def invoke(self, code, *wanted):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                result = main(["reconcile", str(self.native), str(self.junit)])
            except SystemExit as exc:
                result = exc.code
        self.assertEqual(result, code, out.getvalue() + err.getvalue())
        for word in wanted:
            self.assertIn(word, out.getvalue() + err.getvalue())
        self.assertNotIn("private-secret-marker", out.getvalue() + err.getvalue())
        return out.getvalue()

    def test_reordered_block_and_missing_failure(self):
        self.reports([row("fictional-good"), row("fictional-bad", "block")], enforced=False)
        def reorder(root):
            children = list(root)
            unique = {c.get("name"): c for c in children}
            root[:] = [unique["fictional-bad"], unique["fictional-good"]]
        self.mutate_xml(reorder)
        self.invoke(0, "BLOCK", "agree")
        self.mutate_xml(lambda r: r.remove(r[0]))
        self.invoke(1, "missing", "fictional-bad", "count", "verdict")

    def test_pass_and_status_contradiction(self):
        self.reports([row("a")], decision="pass")
        self.invoke(0, "PASS")
        self.mutate_xml(lambda r: ET.SubElement(r[0], "failure", message="private-secret-marker"))
        self.invoke(1, "status", "a", "count", "verdict")

    def test_duplicate_junit_and_duplicate_json(self):
        self.reports([row("a"), row("b", "block")])
        self.mutate_xml(lambda r: r[1].set("name", "a"))
        self.invoke(1, "duplicate", "missing", "b")
        self.reports([row("a"), row("a", "block")])
        self.invoke(2, "duplicate")

    def test_readiness(self):
        for ready in ("ok", "http_503"):
            with self.subTest(ready=ready):
                decision = "pass" if ready == "ok" else "block"
                self.reports([row("a", decision, ready), row("b", decision, ready)],
                             {"outcome": ready, "attempts": 1, "explanation": "fixture"}, decision)
                self.invoke(0, decision.upper())
                self.mutate_xml(lambda r: r.remove(r[2]))
                self.invoke(1, "missing", "b", "count")

    def test_invalid_json_and_xml(self):
        for value in ('{"decision":"pass","decision":"block","endpoints":[]}', '[]', 'NaN', '['):
            self.reports([row("a")], decision="pass")
            self.native.write_text(value, encoding="utf-8")
            self.invoke(2)
        for value in ("<testsuite>", "<!DOCTYPE testsuite [<!ENTITY x 'private-secret-marker'>]><testsuite/>",
                      "<testsuites/>", "<testsuite><testcase><testcase/></testcase></testsuite>"):
            self.reports([row("a")], decision="pass")
            self.junit.write_text(value, encoding="utf-8")
            self.invoke(2)

    def test_invalid_ids(self):
        for name in ("readiness", "endpoint-1", "private-secret-marker !", None, "x" * 65):
            with self.subTest(name=name):
                self.reports([row(name)], decision="pass")
                self.invoke(2)

    def test_size_and_case_limit(self):
        self.reports([row("a")], decision="pass")
        data = self.native.read_bytes()
        self.native.write_bytes(data + b" " * (65536 - len(data)))
        self.invoke(0)
        self.native.write_bytes(data + b" " * (65537 - len(data)))
        self.invoke(2)
        self.reports([row(f"case-{i}") for i in range(20)], decision="pass")
        self.invoke(0)
        self.reports([row(f"case-{i}") for i in range(21)], decision="pass")
        self.invoke(2)

    def test_ambiguous_structure(self):
        self.reports([row("a", "block")])
        self.mutate_xml(lambda r: ET.SubElement(r[0], "skipped"))
        self.invoke(2)
        self.reports([row("a", "block")])
        data = json.loads(self.native.read_text())
        data["decision"] = "pass"
        self.native.write_text(json.dumps(data))
        self.invoke(2)

    def test_live_native_suite_and_readiness_failure(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(503 if self.path in ("/bad", "/not-ready") else 200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, args=(0.05,))
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        config = self.folder / "suite.yml"
        for readiness in ("", "readiness: {route: /good}\n", "readiness: {route: /not-ready}\n"):
            config.write_text(f"port: {server.server_port}\n{readiness}endpoints:\n"
                              "  - {name: good, route: /good, samples: 1}\n"
                              "  - {name: bad, route: /bad, samples: 1}\n", encoding="utf-8")
            self.junit.unlink(missing_ok=True)
            output = StringIO()
            with redirect_stdout(output), redirect_stderr(StringIO()):
                code = main(["--config", str(config), "--format", "json", "--junit", str(self.junit), "--report-only"])
            self.assertEqual(code, 0)  # Report-only does not turn a block into a pass.
            self.native.write_text(output.getvalue(), encoding="utf-8")
            self.mutate_xml(lambda root: root.__setitem__(slice(None), list(reversed(root))))
            self.invoke(0, "BLOCK")
            self.mutate_xml(lambda root: root.remove(root[0]))
            self.invoke(1, "missing", "count")

    def test_live_identity_collision_demo(self):
        root = Path(__file__).resolve().parents[1]
        demo = root / "examples" / "junit-identity-check" / "demo.py"
        result = subprocess.run(
            [sys.executable, "-B", str(demo)], cwd=root, check=False,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.splitlines(), [
            "duplicate: gate=1 (block), reconcile=2 (duplicate JSON case ID)",
            "distinct: gate=1 (block), reconcile=0 (agree on BLOCK)",
        ])

    def test_xml_bounds_and_encoding(self):
        self.reports([row("a")], decision="pass")
        data = self.junit.read_bytes()
        self.junit.write_bytes(data + b" " * (65536 - len(data)))
        self.invoke(0)
        self.junit.write_bytes(data + b" " * (65537 - len(data)))
        self.invoke(2)
        self.junit.write_bytes(data.decode("utf-8").encode("utf-16"))
        self.invoke(2)
        self.reports([row(f"case-{i}", ready="ok") for i in range(20)],
                     {"outcome": "ok", "attempts": 1, "explanation": "synthetic"}, "pass")
        self.invoke(0, "21 testcases")

    def test_untrusted_details_are_not_printed(self):
        self.reports([row("safe")], decision="pass")
        self.mutate_xml(lambda r: r[0].set("name", "private-secret-marker !"))
        self.invoke(2)
        self.reports([row("safe")], decision="pass")
        self.native.write_text('{"private-secret-marker": 1e10000}')
        self.invoke(2)
        self.native.write_text('{"private-secret-marker": ' + '9' * 100 + '}')
        self.invoke(2)
