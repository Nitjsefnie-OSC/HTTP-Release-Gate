"""One clock bounds readiness and every endpoint of a YAML suite."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from jsonschema import Draft202012Validator

from http_release_gate.cli import main
from http_release_gate.review import native_suite

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "docs/report-v1.schema.json").read_text(encoding="utf-8"))
LIMIT_MS = 700
# Far below timeout-ms, the readiness delay and the retries, so only the deadline can end a run this early.
MARGIN_MS = 5000
ENDPOINTS = ("endpoints:\n  - {route: /private-a, samples: 2, name: first}\n"
             "  - {route: /private-b, samples: 3, name: second}\n"
             "  - {route: /private-c, samples: 1, name: third}\n")
CUT = f"The suite reached its deadline of {LIMIT_MS} ms with 1 of 3 endpoints completed."


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.seen.append(self.path)
        answers = self.server.answers.get(self.path, [200])
        status = answers[min(self.server.seen.count(self.path), len(answers)) - 1]
        if status == "silent":
            self.server.release.wait(30)
            self.close_connection = True
            return
        if status == "slow":
            time.sleep(0.2)
            status = 200
        self.send_response(status)
        if status == "endless":
            return
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


class SuiteDeadlineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config = self.folder / "gate.yml"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.release = threading.Event()
        worker = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)

    def start(self, answers, top=f"suite-deadline-ms: {LIMIT_MS}\n", endpoints=ENDPOINTS):
        self.server.seen, self.server.answers = [], answers
        self.config.write_text(f"port: {self.server.server_port}\ntimeout-ms: 20000\n{top}{endpoints}", encoding="utf-8")

    def gate(self, *args):
        output, errors = StringIO(), StringIO()
        started = time.monotonic()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                code = main(["--config", str(self.config), *args])
            except SystemExit as exc:
                code = exc.code
        self.elapsed_ms = (time.monotonic() - started) * 1000
        self.assertNotIn("private", output.getvalue() + errors.getvalue())
        return code, output.getvalue()

    def assert_cut(self):
        self.assertGreaterEqual(self.elapsed_ms, LIMIT_MS)
        self.assertLess(self.elapsed_ms, LIMIT_MS + MARGIN_MS)
        self.assertFalse([t.name for t in threading.enumerate() if t.name.startswith("gate-worker")])

    def reconciled(self, text, junit):
        saved = self.folder / "native.json"
        saved.write_text(text, encoding="utf-8")
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = main(["reconcile", str(saved), str(junit)])
        self.assertEqual(code, 0, output.getvalue())

    def cases(self, junit):
        root = ET.parse(junit).getroot()
        found = [(case.get("name"), case[0].tag if len(case) else "pass") for case in root]
        counts = [int(root.get(key)) for key in ("tests", "failures", "skipped")]
        tags = [tag for _, tag in found]
        self.assertEqual(counts, [len(found), tags.count("failure"), tags.count("skipped")])
        return found

    def test_slow_readiness_then_a_silent_endpoint(self):
        top = f"suite-deadline-ms: {LIMIT_MS}\nreadiness: {{route: /private-ready}}\n"
        for extra in ((), ("--keep-alive",)):
            with self.subTest(extra=extra):
                self.start({"/private-ready": ["slow"], "/private-b": [200, "silent"]}, top)
                junit = self.folder / f"gate{len(extra)}.xml"
                code, output = self.gate("--format", "json", "--junit", str(junit), *extra)
                self.assertEqual(code, 1, output)
                self.assert_cut()
                self.assertEqual(self.server.seen, ["/private-ready", "/private-a", "/private-a", "/private-b", "/private-b"])
                suite = json.loads(output)
                self.assertEqual(suite["deadline"], {"limit_ms": LIMIT_MS, "outcome": "exceeded", "explanation": CUT})
                first, second, third = suite["endpoints"]
                self.assertEqual((first["decision"], "completion" in first), ("pass", False))
                self.assertEqual((second["decision"], second["completion"], second["samples"], second["requested_samples"]),
                                 ("block", "partial", 1, 3))
                self.assertEqual((second["outcomes"], second["failures"], len(second["durations_ms"])), ({"ok": 1}, [], 1))
                self.assertEqual((third["decision"], third["completion"], third["samples"], third["success_pct"], third["p95_ms"]),
                                 ("block", "not_started", 0, None, None))
                self.assertEqual(self.cases(junit), [("readiness", "pass"), ("suite-deadline", "failure"), ("first", "pass"),
                                                     ("second", "failure"), ("third", "skipped")])
                self.reconciled(output, junit)

    def test_a_trickling_first_endpoint_has_no_samples_but_was_started(self):
        self.start({"/private-a": ["endless"]})
        with patch.object(Handler, "send_response", lambda handler, status: self.trickle(handler)):
            code, output = self.gate("--format", "json-v1")
        self.assertEqual(code, 1, output)
        self.assert_cut()
        report = json.loads(output)
        Draft202012Validator(SCHEMA).validate(report)
        self.assertEqual(report["deadline"], {"limit_ms": LIMIT_MS, "outcome": "exceeded"})
        self.assertEqual([(row["completion"], row["samples"]) for row in report["checks"]],
                         [("partial", 0), ("not_started", 0), ("not_started", 0)])

    def trickle(self, handler):
        handler.close_connection = True
        try:
            handler.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            while not self.server.release.wait(0.05):
                handler.wfile.write(b"a")
        except OSError:
            pass

    def test_readiness_ends_at_the_deadline(self):
        for answers, retries, outcome in ((["silent"], 0, "deadline_exceeded"), ([503], 30, "http_503")):
            with self.subTest(outcome=outcome):
                self.start({"/private-ready": answers}, f"suite-deadline-ms: {LIMIT_MS}\n"
                           f"readiness: {{route: /private-ready, retries: {retries}, delay-ms: 5000}}\n")
                junit = self.folder / f"{outcome}.xml"
                code, output = self.gate("--format", "json", "--junit", str(junit))
                self.assertEqual(code, 1, output)
                self.assert_cut()
                self.assertEqual(self.server.seen, ["/private-ready"])
                suite = json.loads(output)
                self.assertEqual((suite["readiness"]["outcome"], suite["readiness"]["attempts"]), (outcome, 1))
                self.assertEqual(suite["deadline"]["outcome"], "exceeded")
                self.assertEqual([(row["decision"], row["samples"]) for row in suite["endpoints"]], [("block", 0)] * 3)
                self.assertEqual([tag for _, tag in self.cases(junit)], ["failure", "failure", *["skipped"] * 3])
                self.reconciled(output, junit)

    def test_failures_seen_before_the_deadline_are_still_named(self):
        self.start({"/private-a": [503, "silent"]})
        suite = json.loads(self.gate("--format", "json")[1])
        self.assertEqual(suite["endpoints"][0]["outcomes"], {"http_503": 1})
        explanation = suite["endpoints"][0]["explanation"]
        self.assertIn("The suite deadline was reached after 1 of 2 samples, so the statistics are partial.", explanation)
        self.assertIn("1/1 requests: Unexpected HTTP 503.", explanation)

    def test_a_suite_within_its_deadline_only_says_so(self):
        for extra in ((), ("--keep-alive",)):
            self.start({}, "suite-deadline-ms: 60000\n")
            junit = self.folder / f"within{len(extra)}.xml"
            code, output = self.gate("--format", "json", "--junit", str(junit), *extra)
            self.assertEqual(code, 0, output)
            suite = json.loads(output)
            self.assertEqual(suite.pop("deadline"), {"limit_ms": 60000, "outcome": "ok",
                                                     "explanation": "The suite finished within its deadline of 60000 ms."})
            self.assertEqual(self.cases(junit)[0], ("suite-deadline", "pass"))
            self.reconciled(output, junit)
            self.start({}, "")
            plain = json.loads(self.gate("--format", "json", *extra)[1])
            self.assertEqual(set(plain), set(suite))
            self.assertEqual([set(row) for row in plain["endpoints"]], [set(row) for row in suite["endpoints"]])

    def test_every_report_says_why_the_suite_is_blocked(self):
        for style in ("text", "markdown"):
            self.start({"/private-b": ["silent"]})
            page = self.folder / f"{style}.html"
            code, output = self.gate("--format", style, "--html", str(page), "--report-only")
            self.assertEqual(code, 0, output)
            for text in (output, page.read_text(encoding="utf-8")):
                self.assertIn(CUT, text)
                self.assertIn("The suite deadline was reached after 0 of 3 samples", text)
                self.assertIn("Not started: the suite deadline was reached.", text)
        self.start({"/private-b": ["silent"]})
        _, output = self.gate("--format", "prometheus")
        self.assertIn("\nrelease_check_passed 0\n", output)
        self.assertIn('release_check_endpoint_success_ratio{endpoint="3"} NaN', output)

    def test_the_action_summary_names_the_deadline(self):
        self.start({"/private-b": ["silent"]})
        summary = self.folder / "summary.md"
        env = {**os.environ, "CHECK_CONFIG": str(self.config), "GITHUB_OUTPUT": str(self.folder / "output"),
               "GITHUB_STEP_SUMMARY": str(summary)}
        result = subprocess.run([sys.executable, str(ROOT / "tools/action_gate.py")], env=env, capture_output=True,
                                text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(CUT, summary.read_text(encoding="utf-8"))

    def test_reconcile_rejects_a_contradictory_deadline(self):
        self.start({"/private-b": ["silent"]})
        junit, saved = self.folder / "gate.xml", self.folder / "native.json"
        _, output = self.gate("--format", "json", "--junit", str(junit))
        self.reconciled(output, junit)

        def broken(change):
            suite = json.loads(output)
            change(suite)
            saved.write_text(json.dumps(suite), encoding="utf-8")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                return main(["reconcile", str(saved), str(junit)])

        for name, change in {
            "gone": lambda suite: suite.pop("deadline"),
            "kept": lambda suite: suite["deadline"].update(outcome="ok"),
            "passed": lambda suite: suite["endpoints"][1].update(decision="pass"),
            "measured": lambda suite: suite["endpoints"][2].update(samples=1),
            "unexplained": lambda suite: suite["endpoints"][2].pop("completion"),
            "name": lambda suite: suite["endpoints"][0].update(name="suite-deadline"),
        }.items():
            with self.subTest(change=name):
                self.assertEqual(broken(change), 2)
        self.assertEqual(broken(lambda suite: suite["endpoints"][2].update(completion="partial")), 1)

    def test_an_invalid_deadline_exits_2_before_any_request(self):
        for value in ("0", "3600001", "1.5", "true", "'500'"):
            self.start({}, f"suite-deadline-ms: {value}\n")
            with self.subTest(value=value):
                self.assertEqual(self.gate()[0], 2)
                self.assertEqual(self.server.seen, [])

    def test_review_refuses_two_policies_with_different_deadlines(self):
        self.start({})
        other = self.folder / "other.yml"
        other.write_text(self.config.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(len(native_suite(self.config, other)), 3)
        self.start({}, "")
        with self.assertRaises(ValueError):
            native_suite(self.config, other)


if __name__ == "__main__":
    unittest.main()
