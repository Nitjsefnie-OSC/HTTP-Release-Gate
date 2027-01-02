"""A manifest with a real signature, checked by the real GitHub CLI. CI runs this without a network."""

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

from http_release_gate import review as R

ROOT = Path(__file__).resolve().parents[1]
D = ROOT / "examples/policy-review"
RUN, REVISION = "53197699765", "e61dda653c08018852d5d25b69f6b99d49605a44"
FILES = "checkout.ndjson", "checkout.manifest.json", "checkout.sigstore.json", "trusted_root.jsonl", "producer.yml"


@unittest.skipUnless(shutil.which("gh"), "needs the GitHub CLI")
class SignedSampleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        for name in FILES:
            shutil.copy(D / "signed" / name, self.tmp)

    def evaluate(self, *extra, policy="main.json", check="checkout-smoke"):
        evidence, manifest, signature, root, producer = (self.tmp / name for name in FILES)
        command = [D / policy, "--count", 20, "--evidence", evidence, "--manifest", manifest, "--check", check]
        command += ["--attestation", signature, "--trusted-root", root, "--producer", producer, "--json", *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = R.evaluate([*map(str, command)])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def refused(self, text, *extra, **options):
        code, out, err = self.evaluate(*extra, **options)
        self.assertEqual((code, out), (2, ""))
        self.assertIn(text, err)

    def replace(self, name, old, new):
        file = self.tmp / name
        content = file.read_text(encoding="utf-8")
        self.assertIn(old, content)
        file.write_text(content.replace(old, new), encoding="utf-8")

    def test_the_sample_is_accepted_and_the_policy_still_decides(self):
        code, out, err = self.evaluate("--producer-run", RUN, "--producer-revision", REVISION)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["decision"], result["check"]), ("PASS", "checkout-smoke"))
        self.assertEqual(
            result["provenance"],
            {
                "status": "VERIFIED",
                "repository": "Nitjsefnie-OSC/HTTP-Release-Gate",
                "workflow": ".github/workflows/load-test.yml",
                "ref": "refs/heads/main",
                "repository_id": 1516022579,
                "run": RUN,
                "revision": REVISION,
                "not_checked": [],
            },
        )
        strict = self.tmp / "strict.json"
        strict.write_text('{"thresholds": {"http_req_duration": ["p(95)<=0.001"]}}', encoding="utf-8")
        code, out, _ = self.evaluate(policy=strict)
        self.assertEqual((code, json.loads(out)["provenance"]["status"]), (1, "VERIFIED"))

    def test_changed_files(self):
        evidence = self.tmp / "checkout.ndjson"
        changed = evidence.read_bytes() + b"\n"
        evidence.write_bytes(changed)
        self.refused("does not match the manifest")
        # The manifest of the changed evidence is right again, but nobody signed it.
        manifest = json.loads((self.tmp / "checkout.manifest.json").read_text(encoding="utf-8"))
        manifest["sha256"] = hashlib.sha256(changed).hexdigest()
        (self.tmp / "checkout.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.refused("gh did not accept the signature")

    def test_a_changed_signature(self):
        bundle = json.loads((self.tmp / "checkout.sigstore.json").read_text(encoding="utf-8"))
        signature = bundle["dsseEnvelope"]["signatures"][0]
        middle = len(signature["sig"]) // 2
        other = "A" if signature["sig"][middle] != "A" else "B"
        signature["sig"] = signature["sig"][:middle] + other + signature["sig"][middle + 1 :]
        (self.tmp / "checkout.sigstore.json").write_text(json.dumps(bundle), encoding="utf-8")
        self.refused("gh did not accept the signature")

    def test_another_trust_root(self):
        # Without the public Sigstore instance, which signed the sample. What is left is a complete root too.
        roots = (self.tmp / "trusted_root.jsonl").read_text(encoding="utf-8").splitlines()
        others = [root for root in roots if "fulcio.sigstore.dev" not in root]
        self.assertEqual((len(roots), len(others)), (2, 1))
        (self.tmp / "trusted_root.jsonl").write_text(others[0] + "\n", encoding="utf-8")
        self.refused("gh did not accept the signature")

    def test_another_producer(self):
        for old, new in (
            ("Nitjsefnie-OSC/HTTP-Release-Gate", "ppsudipta/HTTP-Release-Gate"),
            ("load-test.yml", "release.yml"),
            ("refs/heads/main", "refs/heads/feature"),
        ):
            with self.subTest(new=new):
                self.replace("producer.yml", old, new)
                self.refused("gh did not accept the signature")
                self.replace("producer.yml", new, old)
        # gh compares the name of a repository, and only this package its ID.
        self.replace("producer.yml", "1516022579", "1516022580")
        self.refused("signed by another repository")

    def test_another_check_run_or_commit(self):
        self.refused("does not match the manifest", check="search-smoke")
        self.refused("signed by another", "--producer-run", RUN[:-1])
        self.refused("signed by another", "--producer-revision", REVISION[::-1])


class SigningWorkflowTests(unittest.TestCase):
    def test_every_job_runs_on_the_branch_of_the_producer_only(self):
        # `branches` does not limit `workflow_dispatch`, which can start the workflow on any branch.
        text = (ROOT / "examples/github-signed-load-test.yml").read_text(encoding="utf-8")
        workflow = yaml.load(text, Loader=yaml.BaseLoader)
        ref = yaml.safe_load((D / "signed/producer.yml").read_text(encoding="utf-8"))["ref"]
        self.assertEqual([f"refs/heads/{branch}" for branch in workflow["on"]["push"]["branches"]], [ref])
        for name, job in workflow["jobs"].items():
            with self.subTest(job=name):
                self.assertEqual(job.get("if"), f"github.ref == '{ref}'")


if __name__ == "__main__":
    unittest.main()
