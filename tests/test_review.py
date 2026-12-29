import contextlib
import io
import json
import tempfile
import unittest
from itertools import product
from pathlib import Path

from http_release_gate import review as R

D = Path(__file__).resolve().parents[1] / "examples" / "policy-review"
MEASURED = D / "checkout.ndjson"


def rules(name):
    return R.k6(R.read_config(D / (name + ".json")), 20)


def duration(*strings):
    return R.k6({"thresholds": {R.DURATION: list(strings)}}, 20)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.old = rules("main")
        self.new = rules("pr")
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.tmp = Path(self.work.name) / "evidence"

    def test_recorded(self):
        result = R.review(self.old, self.new, MEASURED)
        self.assertEqual(result["review"], "REVIEW")
        o = result["observed"]
        self.assertEqual(o["change"], "NEWLY_ACCEPTED")
        self.assertEqual(o["base"]["violated"], ["p(99)<=400 ms"])
        self.assertAlmostEqual(o["base"]["p95_ms"], 151.8050374)
        self.assertAlmostEqual(o["base"]["p99_ms"], 751.04874908)
        self.assertEqual(o["base"]["failures"], 0)

    def test_reverse_and_forward_examples(self):
        result = R.review(self.old, self.new)
        self.assertNotIn("observed", result)
        self.assertEqual(set(result["examples"]), {"NEWLY_ACCEPTED", "NEWLY_BLOCKED"})
        for change, row in result["examples"].items():
            data = [x for x, count in row["runs"] for _ in range(count)]
            self.assertEqual(len(data), 20)
            self.assertEqual(R.pair(self.old, self.new, data, row["failed_prefix"])["change"], change)

    def test_control(self):
        result = R.review(self.old, rules("keep-p99"), MEASURED)
        self.assertEqual(result["review"], "NO_RELAXATION_FOUND")
        self.assertEqual(result["observed"]["proposed"]["decision"], "BLOCK")

    def test_restoration(self):
        obs = R.review(self.old, self.new, MEASURED)["observed"]
        self.assertEqual(obs["single_restorations_that_block_this_example"], ["p(99)<=400 ms"])
        alt = R.review(self.old, rules("keep-p99"), MEASURED)["observed"]
        self.assertEqual(alt["single_restorations_that_block_this_example"], [])

    def test_one_count_change(self):
        examples = R.review(R.Policy("hrg", 19, (), 95), R.Policy("hrg", 20, (), 95))["examples"]
        self.assertEqual(examples["NEWLY_ACCEPTED"]["single_restorations_that_block_this_example"], ["samples 19"])

    def test_fewer_samples_hide_a_late_failure(self):
        old, new = R.Policy("hrg", 20, (), 100), R.Policy("hrg", 19, (), 100)
        result = R.review(old, new)
        self.assertEqual(result["review"], "REVIEW")
        row = result["examples"]["NEWLY_ACCEPTED"]
        self.assertEqual((row["base"]["failures"], row["proposed"]["failures"]), (1, 0))
        self.assertEqual(row["single_restorations_that_block_this_example"], ["samples 20"])
        self.assertEqual((row["failed_ranges"], row["failed_prefix"]), ([[20, 20]], 0))
        self.assertEqual(row["sequence"], "20 × 100 ms, last 1 failed")
        for control in (old, R.Policy("hrg", 21, (), 100)):
            self.assertEqual(R.review(old, control)["review"], "NO_RELAXATION_FOUND")

    def test_fewer_samples_hide_a_late_slow_response(self):
        p99 = (R.Rule("p(99)", "<=", 200),)
        old, new = R.Policy("hrg", 20, p99, 0), R.Policy("hrg", 19, p99, 0)
        row = R.pair(old, new, [100] * 19 + [500], 0)
        self.assertEqual(row["change"], "NEWLY_ACCEPTED")
        self.assertEqual(row["single_restorations_that_block_this_example"], ["samples 20"])
        result = R.review(old, new)
        self.assertEqual(result["review"], "REVIEW")
        row = result["examples"]["NEWLY_ACCEPTED"]
        self.assertEqual(row["runs"], [[100, 19], [201, 1]])
        self.assertEqual(row["failed_ranges"], [])
        self.assertEqual(row["single_restorations_that_block_this_example"], ["samples 20"])
        for control in (old, R.Policy("hrg", 20, (R.Rule("p(99)", "<=", 150),), 0), R.Policy("hrg", 21, p99, 0)):
            self.assertEqual(R.review(old, control)["review"], "NO_RELAXATION_FOUND")

    def test_finds_every_change_of_a_success_limit(self):
        # Every order of up to five failures, counted here without the search and its verdict.
        for a, b, x, y in product(range(1, 6), range(1, 6), (0, 50, 80, 100), (0, 50, 80, 100)):
            expected = set()
            for failed in product((0, 1), repeat=max(a, b)):
                was, now = (100 * (n - sum(failed[:n])) >= limit * n for n, limit in ((a, x), (b, y)))
                if was != now:
                    expected.add("NEWLY_ACCEPTED" if now else "NEWLY_BLOCKED")
            with self.subTest(samples=(a, b), limits=(x, y)):
                examples = R.review(R.Policy("hrg", a, (), x), R.Policy("hrg", b, (), y))["examples"]
                self.assertEqual(set(examples), expected)

    def test_exit_status_of_a_sample_reduction(self):
        base, head = self.tmp.with_suffix(".base.yml"), self.tmp.with_suffix(".head.yml")
        for path, samples in ((base, 20), (head, 19)):
            path.write_text(f"port: 8001\nendpoints:\n - route: /checkout\n   samples: {samples}\n   min-pct: 100\n")
        for policies, code in (((base, head), 1), ((base, base), 0)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(R.main(["gate", *map(str, policies)]), code)
            self.assertEqual("last 1 failed" in out.getvalue(), bool(code))

    def test_same(self):
        self.assertEqual(R.review(self.new, self.new)["examples"], {})

    def test_comparison_boundaries(self):
        a, b = duration("p(95)<200"), duration("p(95)<=200")
        self.assertEqual(R.pair(a, b, [200] * 20, 0)["change"], "NEWLY_ACCEPTED")
        self.assertIn("NEWLY_ACCEPTED", R.review(a, b)["examples"])

    def test_rate_equality(self):
        a, b = [R.k6({"thresholds": {R.FAILED: [q]}}, 20) for q in ("rate<0.05", "rate<=0.05")]
        self.assertEqual(R.pair(a, b, [1] * 20, 1)["change"], "NEWLY_ACCEPTED")
        self.assertEqual(R.review(a, b)["examples"]["NEWLY_ACCEPTED"]["failed_prefix"], 1)

    def test_percentiles_differ(self):
        vals = [100] * 19 + [900]
        self.assertEqual(R.percentile(vals, 95, "hrg"), 100)
        self.assertAlmostEqual(R.percentile(vals, 95, "k6"), 140)

    def test_incomplete_duplicate_or_oversize(self):
        lines = MEASURED.read_bytes().splitlines(keepends=True)
        for raw in [
            b"".join(lines[:-1]),
            b"".join(lines + [lines[1]]),
            b" " * 65537,
            b"".join(lines[:-2] + [lines[1], lines[-1]]),
            b"".join(lines) + b'{"type":',
        ]:
            self.tmp.write_bytes(raw)
            with self.assertRaises(ValueError):
                R.observations(self.tmp, 20)

    def test_point_pair_consistency(self):
        self.tmp.write_text(MEASURED.read_text().replace('"tags":{}', '"tags":{"private":"HIDDEN"}', 1))
        with self.assertRaises(ValueError):
            R.observations(self.tmp, 20)

    def test_cleans_errors(self):
        self.tmp.write_text('{"sensitive":"HIDDEN","sensitive":"HIDDEN"}')
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), self.assertRaises(SystemExit) as ex:
            R.main(
                [
                    "k6",
                    str(D / "main.json"),
                    str(D / "pr.json"),
                    "--count",
                    "20",
                    "--evidence",
                    str(self.tmp),
                ]
            )
        self.assertEqual(ex.exception.code, 2)
        self.assertNotIn("HIDDEN", buf.getvalue())

    def test_no_tag_values_in_report(self):
        self.tmp.write_text(MEASURED.read_text().replace('"tags":{}', '"tags":{"url":"HIDDEN"}'))
        self.assertNotIn("HIDDEN", json.dumps(R.review(self.old, self.new, self.tmp)))

    def test_strict_numbers_and_scope(self):
        for expr in ["p(90)<500", "p(95)>3", "p(95)<NaN", "avg<100", "rate<1"]:
            with self.assertRaises(ValueError):
                duration(expr)
        for content in [b'{"x":NaN}', b'{"x":1e999}', b'{"x":1,"x":2}']:
            with self.assertRaises(ValueError):
                R.decode(content)
        for cfg in [{"thresholds": {"checks": ["rate>0.95"]}}, {"thresholds": {}, "stages": []}]:
            with self.assertRaises(ValueError):
                R.k6(cfg, 20)

    def test_exit_status(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(R.main(["demo"]), 1)
            self.assertEqual(R.main(["k6", str(D / "main.json"), str(D / "keep-p99.json"), "--count", "20"]), 0)

    def test_input_count(self):
        for n in (0, 10001, 1.5, True):
            with self.assertRaises(ValueError):
                R.k6({"thresholds": {}}, n)
        with self.assertRaises(ValueError):
            R.observations(MEASURED, 21)

    def test_evaluate_with_junit(self):
        import xml.etree.ElementTree as ET

        from http_release_gate.cli import main

        self.tmp.write_text(MEASURED.read_text().replace('"tags":{}', '"tags":{"url":"HIDDEN"}'))
        for name, code in (("main", 1), ("pr", 0)):
            path = self.tmp.with_suffix(f".{name}.xml")
            args = [
                "evaluate",
                str(D / (name + ".json")),
                "--count",
                "20",
                "--evidence",
                str(self.tmp),
                "--json",
                "--junit",
                str(path),
            ]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(main(args), code)
            self.assertNotIn("HIDDEN", buf.getvalue() + path.read_text())
            self.assertEqual(json.loads(buf.getvalue())["decision"], "BLOCK" if code else "PASS")
            self.assertEqual(len(ET.parse(path).findall("testcase/failure")), code)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)

    def test_invalid_evaluation(self):
        self.tmp.write_text('{"thresholds":{}}')
        for policy, n in ((self.tmp, 20), (D / "main.json", 19), (D / "main.json", 21)):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                R.evaluate([str(policy), "--count", str(n), "--evidence", str(MEASURED)])
            self.assertEqual(exc.exception.code, 2)

    def test_native_policy(self):
        base, head = R.native_pair(D / "base.yml", D / "change.yml")
        self.assertEqual(R.review(base, head)["review"], "REVIEW")
        self.tmp.write_text("port: 8001\nendpoints:\n - route: /checkout\n   max-error-pct: 10\n   max-p99-ms: 400\n")
        old, new = R.native_pair(self.tmp, D / "change.yml")
        self.assertEqual(R.pair(old, new, [100] * 19 + [900], 0)["change"], "NEWLY_ACCEPTED")
        self.assertEqual(R.pair(old, new, [100] * 20, 2)["change"], "NEWLY_BLOCKED")
        self.tmp.write_text(self.tmp.read_text().replace("/checkout", "/other"))
        with self.assertRaises(ValueError):
            R.native_pair(self.tmp, D / "change.yml")
