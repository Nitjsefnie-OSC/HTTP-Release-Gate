"""The layer around the decisions, against a made-up GitHub API on loopback, and the steps of both example workflows."""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import yaml

from tools import policy_approvals as P

ROOT = Path(__file__).resolve().parents[1]
APPROVALS, REQUIRED = (
    yaml.safe_load((ROOT / f"examples/github-policy-{name}.yml").read_text(encoding="utf-8"))
    for name in ("approvals", "required")
)
A, B, C = 11, 12, 13
OLD, HEAD, TIP, FORK = "a" * 40, "b" * 40, "c" * 40, "f" * 40


def policy(**settings):
    return json.dumps({"port": 1, "endpoints": [{"route": "/private", "name": "private-name", **settings}]})


def commit(oid, author, committer=None):
    user = {"databaseId": author}
    return {"commit": {"oid": oid, "author": {"user": user}, "committer": committer and {"user": committer}}}


def comment(identity, author, body, edited=None, kind="User", created="2026-12-29T00:00:00Z"):
    who = author and {"__typename": kind, "login": f"user-{author}", "databaseId": author}
    times = {"createdAt": created, "lastEditedAt": edited}
    return {"fullDatabaseId": str(identity), **times, "body": body, "author": who}


class GitHub(BaseHTTPRequestHandler):
    """Answers the queries of the tool from `state`, two nodes to a page."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.state
        if member := re.fullmatch("/repos/example/shop/collaborators/user-([0-9]+)/permission", self.path):
            user = int(member[1])
            state["members"].append(user)
            answer = {"permission": "write", "user": {"id": user}} | state["access"].get(user, {})
            return self.answer(answer.pop("code", 200), answer)
        state["compared"].append((self.headers["Authorization"], self.path))
        self.answer(state["status"], {"merge_base_commit": {"sha": FORK}})

    def answer(self, status, content):
        body = json.dumps(content).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        state = self.server.state
        call = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        given = call["variables"]
        state["asked"].append((self.headers["Authorization"], given["owner"], given["name"], given.get("number")))
        if "file" in given:
            text = state["files"].get(given["file"])
            blob = {"byteSize": len(text or ""), "isBinary": False, "isTruncated": False, "text": text}
            answer = {"object": None if text is None else blob | state["blob"]}
        elif page := re.search(r"page: (\w+)", call["query"]):
            nodes, start = state[page[1]], int(given["after"] or 0)
            more = {"hasNextPage": start + 2 < len(nodes), "endCursor": str(start + 2)}
            count = len(nodes) + state["missing"]
            answer = {"page": {"totalCount": count, "pageInfo": more, "nodes": nodes[start : start + 2]}}
            answer = {"pullRequest": answer | {"headRefOid": state["moved"] if start else state["head"]}}
        else:
            branch = {"name": "main", "target": {"oid": TIP}}
            answer = {"databaseId": state["repository"], "defaultBranchRef": branch, "pullRequest": state["pull"]}
        self.answer(state["status"], {"data": {"repository": answer}} | state["extra"])


class PolicyApprovals(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), GitHub)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.state = self.server.state = {
            "asked": [],
            "compared": [],
            "members": [],
            "access": {},
            "repository": 1001,
            "status": 200,
            "extra": {},
            "blob": {},
            "missing": 0,
            "moved": HEAD,
            "head": HEAD,
            "pull": {"state": "OPEN", "baseRefName": "main", "headRefOid": HEAD, "author": {"databaseId": C}}
            | {"deleted": {"pageInfo": {"hasNextPage": False}, "nodes": []}},
            "commits": [commit(OLD, C), commit("d" * 40, None), commit(HEAD, C)],
            "comments": [],
            "files": {
                f"{TIP}:gate.yml": policy(**{"max-p99-ms": 400, "max-error-pct": 1}),
                f"{FORK}:gate.yml": policy(**{"max-p99-ms": 400, "max-error-pct": 1}),
                f"{HEAD}:gate.yml": policy(**{"max-error-pct": 5}),
                f"{TIP}:.github/policy-reviewers.yml": f"reviewers:\n  - {A} # alice\n  - {B}\n",
            },
        }
        self.env = {
            "GITHUB_REPOSITORY": "example/shop",
            "GITHUB_TOKEN": "made-up",
            "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}",
            "GITHUB_GRAPHQL_URL": f"http://127.0.0.1:{self.server.server_port}/graphql",
            "PULL_REQUEST": "42",
            "GITHUB_RUN_ID": "4711",
        }

    def run_tool(self, *options):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = P.main([*map(str, options)])
        return code, out.getvalue(), err.getvalue()

    def findings(self):
        """The ID and the state of each row of the published table."""
        code, text, _ = self.run_tool()
        self.assertEqual(code, 0)
        rows = [line.split(" | ") for line in text.splitlines() if line.startswith("| `")]
        return text, [(row[0][3:-1], row[5]) for row in rows]

    def test_decisions_on_several_pages(self):
        text, rows = self.findings()
        self.assertTrue(text.startswith(f"### Policy decisions: pending\n\nFor commit {HEAD}.\n"))
        self.assertEqual([state for _, state in rows], ["PENDING", "PENDING"])
        one, two = [identity for identity, _ in rows]
        self.state["comments"] = [
            comment(8213712664, A, f"/policy approve {one}\nprivate reason"),
            comment(8213712665, C, f"/policy approve {two}"),
            comment(8213712666, None, "a deleted account"),
            comment(8213712667, B, f"/policy approve {two}", "2026-12-30T00:00:00Z"),
            comment(8213712668, 15, f"/policy approve {two}", kind="Bot"),
            comment(8213712669, B, f"/policy reject {two}"),
        ]
        text, rows = self.findings()
        self.assertEqual(rows, [(one, "APPROVED"), (two, "REJECTED")])
        self.assertIn("### Policy decisions: rejected\n", text)
        self.assertIn("| 1 → 1 | error-budget: looser | 1 | 5 | APPROVED | 11 | - |", text)
        self.assertIn("| 1 → 1 | max-p99-ms: removed | 400 | - | REJECTED | - | 12 |", text)
        self.assertIn("Ignored commands: 2 not eligible, 1 edited.", text)
        self.assertNotIn("private", text)
        self.assertEqual({asked[0] for asked in self.state["asked"]}, {"Bearer made-up"})
        self.assertEqual(
            {asked[1:] for asked in self.state["asked"]} - {("example", "shop", None)}, {("example", "shop", 42)}
        )

    def test_each_run_continues_the_record(self):
        one, two = [identity for identity, _ in self.findings()[1]]
        self.state["comments"] = [
            comment(1, A, f"/policy approve {one}\nReason: T-1"),
            comment(2, B, f"/policy reject {two}"),
        ]
        with tempfile.TemporaryDirectory() as work:
            file = Path(work, "record.json")
            code, text, _ = self.run_tool("--record", file)
            self.assertEqual((code, text), (0, self.findings()[0]))
            first = json.loads(file.read_bytes())
            self.assertEqual([entry["run"] for entry in first["entries"]], [4711] * 6)
            self.assertEqual((first["repository_id"], first["pull_request"]), (1001, 42))

            self.state["comments"].pop()
            self.env["GITHUB_RUN_ID"] = "4712"
            code, text, _ = self.run_tool("--record", file)
            self.assertEqual(code, 0)
            self.assertIn("\nRecorded commands that were edited or deleted since: 1. The record has them.\n", text)
            self.assertNotIn("fresh decision", text)  # Nobody had approved the finding.
            made = json.loads(file.read_bytes())
            self.assertEqual(made["entries"][:6], first["entries"])
            self.assertEqual([(row["run"], row["validity"]) for row in made["entries"][6:]], [(4712, "DELETED")])

            # Without a state there is no new record, and an old one that does not fit gives no state.
            for change, saved in (({"status": 502}, made), ({}, made | {"pull_request": 43}), ({}, [])):
                raw = json.dumps(saved).encode()
                file.write_bytes(raw)
                with self.subTest(change), mock.patch.dict(self.state, change):
                    code, text, err = self.run_tool("--record", file)
                    self.assertEqual((code, text, file.read_bytes()), (2, "", raw))
                    self.assertRegex(err, r"\ANo state: .+\n\Z")

    def test_a_missing_record_is_told_from_an_empty_history(self):
        one = self.findings()[1][0][0]
        self.state["comments"] = [comment(1, A, f"/policy approve {one}")]

        def deleted(*authors, more=False):
            nodes = [{"deletedCommentAuthor": who} for who in authors]
            return {"pull": self.state["pull"] | {"deleted": {"pageInfo": {"hasNextPage": more}, "nodes": nodes}}}

        bot, user = {"__typename": "Bot"}, {"__typename": "User"}
        result = "### Policy decisions: pending\n"
        for name, (body, kind, change, history) in {
            "nothing before": ("text", "User", {}, "EMPTY"),
            "a published result": (result, "Bot", {}, "MISSING"),
            "a run without a state": (result.replace("pending", "not possible."), "Bot", {}, "EMPTY"),
            "a person's comment with that title": (result, "User", {}, "EMPTY"),
            "an outsider's comment is gone": ("text", "User", deleted(user | {"databaseId": C}), "EMPTY"),
            "a reviewer's comment is gone": ("text", "User", deleted(user | {"databaseId": B}), "MISSING"),
            "a bot's comment is gone": ("text", "User", deleted(bot), "MISSING"),
            "a comment of a deleted account is gone": ("text", "User", deleted(None), "MISSING"),
            "more than a page is gone": ("text", "User", deleted(more=True), "MISSING"),
        }.items():
            comments = [*self.state["comments"], comment(2, C, body, kind=kind)]
            with (
                self.subTest(name),
                tempfile.TemporaryDirectory() as work,
                mock.patch.dict(self.state, change | {"comments": comments}),
            ):
                file = Path(work, "record.json")
                code, text, _ = self.run_tool("--record", file)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(file.read_bytes())["entries"][0]["history"], history)
                self.assertEqual("An earlier record should exist and was not found." in text, history == "MISSING")
                # An approval from before a gap does not count: nobody can see what was removed.
                self.assertEqual("| APPROVED |" in text, history == "EMPTY")

    def test_the_author_of_an_earlier_commit_does_not_count(self):
        self.state["commits"][0] = commit(OLD, C, {"databaseId": A})
        one = self.findings()[1][0][0]
        self.state["comments"] = [comment(1, A, f"/policy approve {one}")]
        self.assertEqual(self.findings()[1][0], (one, "PENDING"))

    def test_no_finding(self):
        self.state["files"][f"{HEAD}:gate.yml"] = self.state["files"][f"{TIP}:gate.yml"]
        text, rows = self.findings()
        self.assertEqual(rows, [])
        self.assertIn("### Policy decisions: no findings\n", text)
        self.assertNotIn("/policy approve", text)

    def test_a_branch_that_is_behind_undoes_nothing(self):
        files = self.state["files"]
        for old in (policy(**{"max-p99-ms": 900}), None):
            files[f"{FORK}:gate.yml"] = files[f"{HEAD}:gate.yml"] = old
            self.assertEqual(self.findings()[1], [])
        self.assertEqual(
            set(self.state["compared"]),
            {("Bearer made-up", f"/repos/example/shop/compare/{TIP}...{HEAD}?per_page=1&page=2")},
        )

        # Both sides changed the policy: only the change of the pull request is a finding.
        text = "port: 1\nendpoints:\n- max-p99-ms: {}\n  route: /private\n  name: private-name\n  max-error-pct: {}\n"
        for oid, limits in {FORK: (900, 1), TIP: (400, 1), HEAD: (900, 5)}.items():
            files[f"{oid}:gate.yml"] = text.format(*limits)
        text, rows = self.findings()
        self.assertEqual(len(rows), 1)
        self.assertIn("| 1 → 1 | error-budget: looser | 1 | 5 | PENDING |", text)

    def status(self, *options):
        """The lines of the commit status, and the published text. An earlier file is not left behind."""
        with tempfile.TemporaryDirectory() as work:
            code, text, err = self.run_tool("--status", file := Path(work, "status"), *options)
            self.assertEqual(code, 2 if err else 0)
            self.assertEqual(file.exists(), code == 0)
            lines = file.read_text().splitlines() if code == 0 else []
            return dict(line.split("=", 1) for line in lines), text, err

    def test_only_an_approval_of_every_finding_is_a_success(self):
        one, two = [identity for identity, _ in self.findings()[1]]
        first, other = comment(1, A, f"/policy approve {one}"), comment(2, B, f"/policy approve {two}")
        late = "2026-12-30T00:00:00Z"
        for name, comments, state, counts in (
            ("nothing decided", [], "pending", "0 approved, 2 pending, 0 rejected"),
            ("one of two", [first], "pending", "1 approved, 1 pending, 0 rejected"),
            ("one rejected", [first, comment(2, B, f"/policy reject {two}")], "failure", "1 approved, 0 pending, 1 rejected"),
            ("both", [first, other], "success", "2 approved, 0 pending, 0 rejected"),
            ("one revoked", [first, other, comment(3, A, f"/policy revoke {one}")], "pending", "1 approved, 1 pending, 0 rejected"),
            ("its author", [first, comment(2, C, f"/policy approve {two}")], "pending", "1 approved, 1 pending, 0 rejected"),
            ("a bot", [first, comment(2, B, f"/policy approve {two}", kind="Bot")], "pending", "1 approved, 1 pending, 0 rejected"),
            ("an edit", [first, comment(2, B, f"/policy approve {two}", late)], "pending", "1 approved, 1 pending, 0 rejected"),
            ("an ID of no finding", [first, comment(2, B, f"/policy approve {'0' * 32}")], "pending", "1 approved, 1 pending, 0 rejected"),
        ):
            with self.subTest(name), mock.patch.dict(self.state, comments=comments):
                wanted = {"state": state, "sha": HEAD, "description": f"Weakened rules: {counts}"}
                self.assertEqual(self.status()[0], wanted)

        # Approvals end with the commit and with the base policy that they were given for.
        self.state["comments"] = [first, other]
        files, pull = self.state["files"], self.state["pull"]
        new = "e" * 40
        pushed = {"pull": pull | {"headRefOid": new}, "head": new, "moved": new}
        pushed |= {"commits": [*self.state["commits"], commit(new, C)], "files": files | {f"{new}:gate.yml": files[f"{HEAD}:gate.yml"]}}
        with mock.patch.dict(self.state, pushed):
            self.assertEqual(self.status()[0]["state"], "pending")
        tighter = policy(**{"max-p99-ms": 300, "max-error-pct": 1})
        with mock.patch.dict(self.state, files=files | {f"{TIP}:gate.yml": tighter, f"{FORK}:gate.yml": tighter}):
            self.assertEqual(self.status()[0]["state"], "pending")

    def test_a_removed_rejection_waits_for_a_fresh_decision(self):
        one, two = [identity for identity, _ in self.findings()[1]]
        approved = [comment(1, A, f"/policy approve {one}"), comment(2, A, f"/policy approve {two}")]
        rejected, late = comment(3, B, f"/policy reject {two}"), "2026-12-30T00:00:00Z"
        for name, left in {
            "deleted": [],
            "edited to a text": [comment(3, B, "never mind", late)],
            "edited to another command": [comment(3, B, f"/policy reject {'0' * 32}", late)],
            "edited to an approval": [comment(3, B, f"/policy approve {two}", late)],
        }.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as work:
                record, fresh = ("--record", Path(work, "record.json")), comment(4, A, f"/policy approve {two}")
                for run, (comments, state) in enumerate((
                    (approved, "success"),
                    ([*approved, rejected], "failure"),
                    ([*approved, comment(3, B, f"/policy reject {two}\nwith a reason", late)], "failure"),
                    ([*approved, *left], "pending"),
                    ([*approved, *left], "pending"),  # It stays so in later runs.
                    ([*approved, *left, fresh], "success"),
                ), 1):
                    self.env["GITHUB_RUN_ID"], self.state["comments"] = str(run), comments
                    self.assertEqual(self.status(*record)[0]["state"], state)

    def test_a_policy_that_is_not_weaker_is_a_success(self):
        for name, settings in {"unchanged": (400, 1), "stricter": (300, 0)}.items():
            proposed = policy(**dict(zip(("max-p99-ms", "max-error-pct"), settings)))
            with self.subTest(name), mock.patch.dict(self.state["files"], {f"{HEAD}:gate.yml": proposed}):
                wanted = {"state": "success", "sha": HEAD, "description": "No weakened rule in gate.yml"}
                self.assertEqual(self.status()[0], wanted)

    def test_an_approval_waives_no_guardrail(self):
        one, two = [identity for identity, _ in self.findings()[1]]
        self.state["comments"] = [comment(1, A, f"/policy approve {one}"), comment(2, B, f"/policy approve {two}")]
        guardrails = "version: 1\nendpoints:\n  - route: /private\n    max-error-pct: {}\n"
        exceptions = (
            "version: 1\nexceptions:\n  - id: EX-1\n    route: /private\n    check: error-budget\n    allow: 5\n"
            "    reason: private\n    owner: team\n    expires: {}-01-01T00:00:00Z\n"
        )
        rules, excepted = f"{TIP}:guardrails.yml", f"{TIP}:exceptions.yml"
        broken = "guardrails.yml is violated, which no approval changes"
        for name, files, state, text in (
            ("met", {rules: guardrails.format(5)}, "success", "compliant."),
            ("violated", {rules: guardrails.format(1)}, "failure", "violation. No approval changes that."),
            ("excepted", {rules: guardrails.format(1), excepted: exceptions.format(9999)}, "success", "excepted."),
            ("expired", {rules: guardrails.format(1), excepted: exceptions.format(2020)}, "failure", "violation. No"),
            # The pull request brings its own files, which count for nothing.
            ("its own", {rules: guardrails.format(1), f"{HEAD}:guardrails.yml": guardrails.format(9), f"{HEAD}:exceptions.yml": exceptions.format(9999)}, "failure", "violation. No"),
            ("invalid", {rules: "private"}, None, None),
            ("empty", {rules: ""}, None, None),
            ("invalid exceptions", {rules: guardrails.format(5), excepted: "private"}, None, None),
            ("exceptions alone", {excepted: exceptions.format(9999)}, None, None),
        ):
            with self.subTest(name), mock.patch.dict(self.state["files"], files):
                status, published, _ = self.status()
                self.assertEqual(status.get("state"), state)
                if status:
                    self.assertEqual(status["description"] == broken, state == "failure")
                    self.assertIn(f"\nguardrails.yml of the default branch: {text}", published)
                    self.assertNotIn("private", published)
        # An exception covers its own violation alone, and decides no finding.
        both = guardrails.format(1) + "    max-p99-ms: 400\n"
        approved, other = self.state["comments"]
        for name, trusted, comments, state in (
            ("another violation", both, [approved, other], "failure"),
            ("a pending finding", guardrails.format(1), [approved], "pending"),
            ("a rejected finding", guardrails.format(1), [approved, comment(2, B, f"/policy reject {two}")], "failure"),
        ):
            files = {rules: trusted, excepted: exceptions.format(9999)}
            with self.subTest(name), mock.patch.dict(self.state["files"], files), mock.patch.dict(self.state, comments=comments):
                status = self.status()[0]
                self.assertEqual((status["state"], status["description"] == broken), (state, trusted == both))
        # What cannot be compared is no violation, but no result.
        key = {"require-key": "items"}
        files = {
            f"{TIP}:gate.yml": policy(**key),
            f"{FORK}:gate.yml": policy(**key),
            f"{HEAD}:gate.yml": policy(**key, **{"min-items": 1}),
            rules: "version: 1\nendpoints:\n  - route: /private\n    require-key: items\n    expect-type: array\n",
        }
        with mock.patch.dict(self.state["files"], files):
            self.assertEqual(self.status(), ({}, "", "No state: review guardrails cannot compare the files\n"))
        # A violation is a failure also while a finding is pending, and the files are read for a status only.
        self.state["comments"] = []
        with mock.patch.dict(self.state["files"], {rules: guardrails.format(1)}):
            self.assertEqual(self.status()[0]["state"], "failure")
            self.assertNotIn("guardrails", self.findings()[0])

    def test_teams_decide_for_two_repositories_with_one_file(self):
        raw = (ROOT / "examples/policy-review/reviewers.yml").read_text(encoding="utf-8")
        self.state["files"][f"{TIP}:.github/policy-reviewers.yml"] = raw
        shop = [identity for identity, _ in self.findings()[1]]
        self.state["comments"] = [
            comment(1, 11, f"/policy approve {shop[0]}"),
            comment(2, 12, f"/policy approve {shop[1]}"),
            comment(3, 21, f"/policy approve {shop[1]}"),
            comment(4, 14, f"/policy approve {shop[1]}"),  # In no team.
            comment(5, 22, "Looks good"),
            comment(7, None, f"/policy approve {shop[1]}"),
            comment(8, 23, f"/policy approve {shop[1]}", kind="Bot"),
        ]
        text, rows = self.findings()
        self.assertEqual([state for _, state in rows], ["APPROVED", "PENDING"])
        self.assertIn("| APPROVED | 11 | - | payments 1 of 1 |", text)
        self.assertIn("| PENDING | 12, 21 | - | payments 1 of 1, reliability 1 of 2 |", text)
        self.assertIn(f"\nReviewer rules of the default branch: SHA-256 `{hashlib.sha256(raw.encode()).hexdigest()}`.\n", text)
        self.assertEqual(self.state["members"], [11, 12, 21])  # One request for each member who approved.
        self.assertEqual(self.status()[0]["state"], "pending")

        self.state["comments"].append(comment(6, 22, f"/policy approve {shop[1]}"))
        self.assertEqual(self.status()[0]["state"], "success")
        for permission, state in {"admin": "success", "read": "pending", "none": "pending"}.items():
            with self.subTest(permission), mock.patch.dict(self.state, access={22: {"permission": permission}}):
                self.assertEqual(self.status()[0]["state"], state)
        for name, answer in {
            "the login is somebody else's now": {"user": {"id": 99}},
            "an error": {"code": 404},
            "an unknown permission": {"permission": "private"},
            "no permission": {"permission": None},
            "no user": {"user": None},
        }.items():
            with self.subTest(name), mock.patch.dict(self.state, access={22: answer}):
                status, _, err = self.status()
                self.assertEqual(status, {})
                self.assertNotIn("private", err)

        # The other repository has the same file and the same change, and none of these approvals.
        self.state["repository"] = 1002
        text, rows = self.findings()
        self.assertEqual([state for _, state in rows], ["PENDING", "PENDING"])
        self.assertIn("Ignored commands: 5 not eligible, 2 stale or unknown.", text)
        self.assertFalse({identity for identity, _ in rows} & {*shop})
        self.state["repository"] = 1003
        self.assertEqual(self.status()[2], "No state: the reviewer rules do not name this repository\n")

    def test_without_every_fact_there_is_no_state(self):
        pull, files, many = self.state["pull"], self.state["files"], [comment(i, C, "text") for i in range(1, 5)]
        list_of_reviewers = f"{TIP}:.github/policy-reviewers.yml"
        for name, change in {
            "an error of the server": {"status": 502},
            "a partial answer": {"extra": {"errors": [{"message": "private"}]}},
            "a missing comment": {"missing": 1},
            "too many comments": {"comments": many, "missing": 5000},
            "a push while it reads": {"comments": many, "moved": "e" * 40},
            "a merged pull request": {"pull": pull | {"state": "MERGED"}},
            "another target branch": {"pull": pull | {"baseRefName": "release"}},
            "a cut file": {"blob": {"isTruncated": True}},
            "a binary file": {"blob": {"isBinary": True}},
            "a large file": {"blob": {"byteSize": 65537}},
            "no policy in the head commit": {"files": files | {f"{HEAD}:gate.yml": None}},
            "a conflict with the default branch": {"files": files | {f"{FORK}:gate.yml": policy()}},
            "an invalid policy": {"files": files | {f"{HEAD}:gate.yml": "port: private\n"}},
            "no list of reviewers": {"files": files | {list_of_reviewers: None}},
            "an empty list": {"files": files | {list_of_reviewers: "reviewers: []\n"}},
            "a login in the list": {"files": files | {list_of_reviewers: "reviewers: [private]\n"}},
            "another key": {"files": files | {list_of_reviewers: "reviewers: [1]\nteams: [private]\n"}},
        }.items():
            with self.subTest(name), mock.patch.dict(self.state, change):
                status, out, err = self.status()
                self.assertEqual((status, out), ({}, ""))
                self.assertRegex(err, r"\ANo state: .+\n\Z")
                self.assertNotIn("private", err)


@unittest.skipIf(os.name == "nt", "the jobs run on Linux")
class Workflow(unittest.TestCase):
    workflow, events = APPROVALS, ("issue_comment",)

    def run_step(self, job, step, given=(), **commands):
        """Run a step with stand-ins for the programs that it calls."""
        step, = [row["run"] for row in self.workflow["jobs"][job]["steps"] if row.get("name") == step]
        with tempfile.TemporaryDirectory() as work:
            for name, script in commands.items():
                Path(work, name).write_text(f"#!/bin/sh\n{script}\n")
                Path(work, name).chmod(0o755)
            env = {
                "PATH": f"{work}:{os.environ['PATH']}",
                "RUNNER_TEMP": work,
                "GITHUB_OUTPUT": f"{work}/output",
                "GITHUB_STEP_SUMMARY": f"{work}/summary",
                "GITHUB_REPOSITORY": "example/shop",
                "GITHUB_RUN_ID": "7",
                "GITHUB_RUN_ATTEMPT": "3",
                "GITHUB_SERVER_URL": "https://github.example",
                "GITHUB_WORKFLOW_REF": "example/shop/.github/workflows/decide.yml@refs/heads/main",
                "NAME": "policy-decisions-42",
                "PULL_REQUEST": "42",
                "TEXT": "",
            } | self.workflow.get("env", {}) | dict(given)
            run = subprocess.run(
                ["bash", "-e", "-c", step],
                check=False,
                env=env,
                capture_output=True,
                text=True,
            )
            files = [Path(work, name) for name in ("output", "summary")]
            return run.returncode, run.stdout, *[file.read_text() if file.exists() else "" for file in files]

    def test_the_text_goes_to_the_next_job_only_with_a_state(self):
        status = self.workflow is REQUIRED
        decided = f"-m tools.policy_approvals --record policy-decisions.json {'--status status ' * status}\n| a |\n"
        recorded = "-m tools.decision_record policy-decisions.json \n| a |\n"
        show = """echo state=pending > "$RUNNER_TEMP/status"
for option; do printf '%s ' "${option##*/}"; done; printf '\\n| a |\\n'"""
        output = f"text<<END_OF_DECISIONS\n{decided}END_OF_DECISIONS\n" + "state=pending\nattempt=3\n" * status
        self.assertEqual(self.run_step("decide", "Decide", python3=show), (0, "", output, decided + recorded))
        self.assertEqual(self.run_step("decide", "Decide", python3="echo part; exit 2"), (2, "", "", ""))

    @unittest.skipUnless(shutil.which("jq"), "the filters need jq")
    def test_only_a_record_of_this_workflow_is_continued(self):
        def artifact(run, created, head=1001, expired=False):
            owner = {"id": run, "repository_id": 1001, "head_repository_id": head}
            return {"created_at": f"2026-12-{created}T00:00:00Z", "expired": expired, "workflow_run": owner}

        listed = [
            artifact(1, 20),
            artifact(2, 22),
            artifact(3, 23, head=2002),
            artifact(4, 24),
            artifact(5, 25),
            artifact(6, 26, expired=True),
        ]
        ours = ".github/workflows/decide.yml"
        last = self.events[-1]
        runs = {
            1: ("issue_comment", ours),
            2: (last, f"{ours}@refs/heads/main"),
            3: ("pull_request", ours),
            4: ("workflow_dispatch", ours),
            5: ("issue_comment", ".github/workflows/other.yml"),
            6: ("issue_comment", ours),
        }
        # Stands in for `gh`: the last option is the filter of `gh api`, which jq applies here.
        answers = "\n".join(
            f"*/actions/runs/{run}) answer='{json.dumps(dict(zip(('event', 'path'), made)))}' ;;"
            for run, made in runs.items()
        )
        gh = f"""case "$1 $2" in
run*) echo "$@" >> "$RUNNER_TEMP/summary"; exit 0 ;;
*/artifacts*) exit 9 ;; # Without --paginate the later pages are missing.
esac
for option; do last=$option; done
case "$3 $2" in
*"/actions/artifacts?name=policy-decisions-42&per_page=100"*) answer='{{}}' ;;
{answers}
esac
printf '%s' "$answer" | jq -r "$last" """
        for shown, run in ((listed, 2), (listed[:1], 1), (listed[2:], None), ([], None)):
            with self.subTest(run=run):
                script = gh.replace("{}", json.dumps({"artifacts": shown}))
                code, _, _, downloaded = self.run_step("decide", "Get the last record", gh=script)
                self.assertEqual(code, 0)
                self.assertEqual(downloaded[:15].strip(), f"run download {run}" if run else "")
                self.assertIn("--name policy-decisions-42 --dir " if run else "", downloaded)
        self.assertNotEqual(self.run_step("decide", "Get the last record", gh="exit 1")[0], 0)

    def test_the_record_that_was_written_is_kept(self):
        steps = {step.get("name"): step for step in self.workflow["jobs"]["decide"]["steps"]}
        kept, fetched = steps["Keep the record"]["with"], steps["Get the last record"]["env"]["NAME"]
        self.assertEqual(kept["name"], fetched)
        self.assertEqual(kept["path"], "${{ runner.temp }}/policy-decisions.json")
        self.assertEqual(list(steps)[-3:], ["Get the last record", "Decide", "Keep the record"])

    def test_a_missing_state_is_published_too(self):
        show, text = 'printf "%s\\n" "$@"', "### $(touch x) `id`\n@file"
        code, out, *_ = self.run_step("publish", "Publish", {"TEXT": text, "DECIDED": "true"}, gh=show)
        self.assertEqual(code, 0)
        self.assertIn(f"repos/example/shop/issues/42/comments\n-f\nbody={text}\n", out)
        out = self.run_step("publish", "Publish", {"DECIDED": "false"}, gh=show)[1]
        self.assertIn("body=### Policy decisions: not possible. No finding counts as approved.", out)

    def test_only_the_job_without_policies_can_write(self):
        jobs = self.workflow["jobs"]
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(
            jobs["decide"]["permissions"],
            {"actions": "read", "contents": "read", "pull-requests": "read"},
        )
        self.assertEqual(jobs["publish"]["permissions"], {"pull-requests": "write"})

    def test_github_takes_the_file_from_the_default_branch(self):
        self.assertEqual(sorted(self.workflow[True]), sorted(self.events))  # YAML 1.1 reads the key `on` as true.
        first = next(iter(self.workflow["jobs"].values()))
        group = self.workflow["concurrency"]["group"]
        self.assertIn(" ".join(first["if"].split()), " ".join(group.split()))


class RequiredWorkflow(Workflow):
    workflow, events = REQUIRED, ("issue_comment", "pull_request_target")
    # Stands in for `gh`: the head commit for a read, and the fields of anything that is written.
    gh = f"""case "$*" in
"api repos/example/shop/pulls/42 --jq .head.sha") echo {HEAD} ;;
*) printf '%s\\n' "$@" ;;
esac"""

    def written(self, code, out, *_):
        """Where a status goes, and its fields."""
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(lines[:2], ["api", "--silent"])
        return lines[2], dict(line.split("=", 1) for line in lines[3:] if line != "-f")

    def test_a_run_blocks_the_merge_before_it_reads_anything(self):
        path, fields = self.written(*self.run_step("start", "Block the merge until there is a result", gh=self.gh))
        self.assertEqual(path, f"repos/example/shop/statuses/{HEAD}")
        self.assertEqual((fields["context"], fields["state"]), ("policy-decisions", "pending"))
        self.assertEqual(fields["target_url"], "https://github.example/example/shop/actions/runs/7")
        self.assertEqual(self.workflow["jobs"]["decide"]["needs"], "start")
        self.assertNotEqual(self.run_step("start", "Block the merge until there is a result", gh="exit 1")[0], 0)

    def test_the_status_goes_to_the_commit_that_was_judged(self):
        given = {"STATE": "pending", "SHA": OLD, "DESCRIPTION": "$(id) 2 approved", "DECIDED": "true"}
        path, fields = self.written(*self.run_step("publish", "Set the status", given, gh=self.gh))
        self.assertEqual(path, f"repos/example/shop/statuses/{OLD}")
        self.assertEqual((fields["context"], fields["state"]), ("policy-decisions", "pending"))
        self.assertEqual(fields["description"], "$(id) 2 approved")

    @unittest.skipUnless(shutil.which("jq"), "the filters need jq")
    def test_a_slow_run_reports_no_success_over_a_newer_command(self):
        def made(identity, body, updated="2027-01-01T00:00:00Z", kind="User"):
            return {"id": identity, "updated_at": updated, "body": body, "user": {"type": kind}}

        # Stands in for `gh`: the comments of this moment for a read, and the fields of a status.
        gh = f"""case "$*" in
"api --paginate repos/example/shop/issues/42/comments?per_page=100 --jq "*) printf '%s' "$COMMENTS" | jq -r "$5" ;;
{self.gh.split(chr(10), 1)[1]}"""
        before = [made(1, "/policy approve 1"), made(2, "text"), made(3, "/policy revoke 2")]

        def noted(comments):
            code, _, output, _ = self.run_step("decide", "Note the commands", {"COMMENTS": json.dumps(comments)}, gh=gh)
            self.assertEqual(code, 0)
            return output.removeprefix("commands=").removesuffix("\n")

        given = {"STATE": "success", "SHA": OLD, "DESCRIPTION": "2 approved", "DECIDED": "true", "NOTED": noted(before)}
        for name, now, state in (
            ("nothing", before, "success"),
            ("a text", [*before, made(4, "thanks")], "success"),
            ("a result", [*before, made(4, "/policy reject 1", kind="Bot")], "success"),
            ("a rejection", [*before, made(4, "/policy reject 1")], "pending"),
            ("an edit to a rejection", [made(1, "/policy reject 1", "2027-01-01T00:00:09Z"), *before[1:]], "pending"),
            ("an edit to a text", [made(1, "text", "2027-01-01T00:00:09Z"), *before[1:]], "pending"),
            ("a deletion", before[1:], "pending"),
        ):
            with self.subTest(name):
                path, fields = self.written(*self.run_step("publish", "Set the status", given | {"COMMENTS": json.dumps(now)}, gh=gh))
                self.assertEqual((path, fields["state"]), (f"repos/example/shop/statuses/{OLD}", state))
                self.assertEqual(fields["description"] == "2 approved", state == "success")
        # Another state blocks anyway, and without the comments there is no success: the status stays pending.
        for state in ("pending", "failure"):
            out = self.run_step("publish", "Set the status", given | {"STATE": state, "COMMENTS": "[]"}, gh=gh)
            self.assertEqual(self.written(*out)[1]["state"], state)
        code, out, *_ = self.run_step("publish", "Set the status", given | {"COMMENTS": "no JSON"}, gh=gh)
        self.assertEqual((code != 0, out), (True, ""))
        self.assertNotEqual(self.run_step("decide", "Note the commands", gh="exit 1")[0], 0)
        # They are noted before they are read, and two runs for one pull request never overlap.
        names = [step.get("name") for step in self.workflow["jobs"]["decide"]["steps"]]
        self.assertLess(names.index("Note the commands"), names.index("Decide"))
        self.assertNotIn("cancel-in-progress", self.workflow["concurrency"])

    def test_without_a_decision_of_this_attempt_the_status_is_an_error(self):
        # A failed job can have outputs, and so has an earlier attempt when somebody runs the last job alone again.
        for given in ({"STATE": "success", "SHA": OLD, "DESCRIPTION": "2 approved"}, {"STATE": "", "SHA": "", "DESCRIPTION": ""}):
            path, fields = self.written(*self.run_step("publish", "Set the status", given | {"DECIDED": "false"}, gh=self.gh))
            self.assertEqual((path, fields["state"]), (f"repos/example/shop/statuses/{HEAD}", "error"))
            self.assertEqual(fields["description"], "No result. See the log of the run.")
        job = self.workflow["jobs"]["publish"]
        self.assertIn("needs.decide.result == 'success' &&", job["env"]["DECIDED"])
        self.assertIn("needs.decide.outputs.attempt == github.run_attempt", job["env"]["DECIDED"])
        # It runs when one of the jobs before it failed, and a canceled run stays pending.
        self.assertEqual(job["if"], "${{ !cancelled() && needs.start.result != 'skipped' }}")

    def test_only_the_job_without_policies_can_write(self):
        jobs = self.workflow["jobs"]
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual({name for name in jobs if "write" in jobs[name]["permissions"].values()}, {"start", "publish"})
        self.assertEqual(jobs["decide"]["permissions"], APPROVALS["jobs"]["decide"]["permissions"])
        # Only the job that cannot write runs something else than `gh`, and nothing checks out the pull request.
        uses = {name: [step["uses"].split("@")[0] for step in jobs[name]["steps"] if "uses" in step] for name in jobs}
        self.assertEqual((uses["start"], uses["publish"]), ([], []))
        checkout, = [step["with"] for step in jobs["decide"]["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(checkout["repository"], "ppsudipta/HTTP-Release-Gate")


if __name__ == "__main__":
    unittest.main()
