"""Teams that decide on findings, for two made-up repositories: payments 11 to 13, reliability 21 to 23, outsider 14."""

import copy
import unittest

import yaml
from jsonschema import Draft202012Validator
from test_decision_record import SCHEMA, edit, entries, look, say, worth
from test_finding_decisions import FACTS, HEAD, OLD, ONE, ROOT, TWO, approve, ids, policy, reject, report, revoke

from http_release_gate.environments import CHECKS
from tools import decision_record as Q
from tools import finding_decisions as F
from tools import reviewer_rules as T

RAW = (ROOT / "examples/policy-review/reviewers.yml").read_bytes()
LISTED = yaml.safe_load(RAW)
C = FACTS["pull_request"]["author_id"]
PENDING, APPROVED, REJECTED = "PENDING", "APPROVED", "REJECTED"


def facts(listed=LISTED, repository=1001, no_access=(), **changes):
    """Finding 1 is a looser error budget, finding 2 a removed p99 limit."""
    teams = T.read(listed, RAW, repository) | {"no_access": [*no_access]}
    people = sorted({member for members in teams["members"].values() for member in members})
    return FACTS | {"repository_id": repository, "reviewers": people, "teams": teams} | changes


def changed(change):
    listed = copy.deepcopy(LISTED)
    change(listed)
    return listed


def states(*bodies, **given):
    found = F.decide(**facts(**given), comments=say(*bodies))["findings"]
    return [row["state"] for row in found]


def counts(*bodies, **given):
    found = F.decide(**facts(**given), comments=say(*bodies))["findings"]
    return [{row["team"]: (row["approved"], row["needed"]) for row in finding["needs"]} for finding in found]


class ReviewerRules(unittest.TestCase):
    def test_each_finding_needs_what_every_rule_about_it_asks_for(self):
        self.assertEqual(counts(), [{"payments": (0, 1)}, {"payments": (0, 1), "reliability": (0, 2)}])
        given = [(11, approve(ONE)), (11, approve(TWO)), (21, approve(TWO))]
        self.assertEqual(states(*given), [APPROVED, PENDING])
        self.assertEqual(counts(*given)[1], {"payments": (1, 1), "reliability": (1, 2)})
        self.assertEqual(states(*given, (21, approve(TWO))), [APPROVED, PENDING])  # Nobody counts twice.
        self.assertEqual(states(*given, (22, approve(TWO))), [APPROVED, APPROVED])
        self.assertEqual(states(*given[2:], (22, approve(TWO)), (23, approve(TWO))), [PENDING, PENDING])

    def test_a_later_rule_never_asks_for_less(self):
        rules = [{"checks": "all", "needs": {"payments": 2}}, {"checks": ["error-budget"], "needs": {"payments": 1}}]
        for order in (rules, rules[::-1]):
            needs = T.read(changed(lambda r, order=order: r["repositories"][0].update(rules=order)), RAW, 1001)["needs"]
            self.assertEqual(needs["error-budget"], {"payments": 2})

    def test_who_cannot_approve(self):
        both = [(11, approve(TWO)), (21, approve(TWO)), (22, approve(TWO))]
        self.assertEqual(states(*both), [PENDING, APPROVED])
        commits = [{"sha": OLD, "author_id": 22, "committer_id": C}, FACTS["commits"][1]]
        left = changed(lambda r: r["teams"]["reliability"].remove(22))
        for name, given in {
            "wrote a commit": {"commits": commits},
            "opened it": {"pull_request": FACTS["pull_request"] | {"author_id": 22}},
            "left the team": {"listed": left},
            "cannot write any more": {"no_access": [22]},
        }.items():
            with self.subTest(name):
                self.assertEqual(states(*both, **given), [PENDING, PENDING])
                self.assertEqual(counts(*both, **given)[1]["reliability"], (1, 2))
        # Another team and an outsider.
        for user in (21, 14):
            result = F.decide(**facts(), comments=say((user, approve(ONE))))
            self.assertEqual((result["findings"][0]["approved_by"], result["ignored"]["not_eligible"]), ([], 1))

    def test_any_team_of_the_repository_can_block(self):
        given = [(11, approve(ONE)), (21, reject(ONE))]
        self.assertEqual(states(*given), [REJECTED, PENDING])
        self.assertEqual(states(*given, no_access=[21]), [REJECTED, PENDING])
        # It cannot approve this finding, so only a revocation takes the rejection back.
        self.assertEqual(states(*given, (21, approve(ONE))), [REJECTED, PENDING])
        self.assertEqual(states(*given, (21, revoke(ONE))), [APPROVED, PENDING])
        self.assertEqual(states(given[0], (14, reject(ONE))), [APPROVED, PENDING])
        # Payments has no rule in the other repository.
        other = ids(repository_id=1002)[0]
        self.assertEqual(states((21, approve(other)), (11, reject(other)), repository=1002), [APPROVED, PENDING])

    def test_an_approval_counts_in_one_repository_alone(self):
        given = [(11, approve(ONE)), (21, approve(ONE))]
        self.assertEqual(states(*given), [APPROVED, PENDING])
        self.assertEqual(states(*given, repository=1002), [PENDING, PENDING])

    def test_a_removed_endpoint_has_rules_too(self):
        base = policy({"route": "/b"}, {"route": "/c"}, **{"max-p95-ms": 200})
        proposed = policy({"route": "/b"}, **{"max-p95-ms": 300})
        given = {"base_policy": base, "report": report(base, proposed)}
        self.assertEqual(counts(**given), [{"payments": (0, 1), "reliability": (0, 2)}, {"payments": (0, 1)}])

    def test_a_finding_without_a_rule_has_no_state(self):
        listed = changed(lambda r: r["repositories"][0]["rules"].pop(0))
        with self.assertRaisesRegex(ValueError, "no rule says which team"):
            states(listed=listed)
        given = {"base_policy": FACTS["base_policy"], "report": report(FACTS["base_policy"], policy(**{"max-error-pct": 1}))}
        self.assertEqual(states(listed=listed, **given), [PENDING])

    def test_every_weakened_check_can_be_named(self):
        for name in [*CHECKS, "removed-endpoint"]:
            listed = changed(lambda r, name=name: r["repositories"][0]["rules"][1].update(checks=[name]))
            with self.subTest(name):
                if name == "route":  # Another route is a removed endpoint.
                    self.assertRaises(ValueError, T.read, listed, RAW, 1001)
                else:
                    self.assertEqual(sum(len(given) == 2 for given in T.read(listed, RAW, 1001)["needs"].values()), 1)

    def test_an_error_anywhere_is_one_for_every_repository(self):
        first, second = (lambda r: r["repositories"][0]), (lambda r: r["repositories"][1])
        for name, change in {
            "another version": lambda r: r.update(version=2),
            "a boolean version": lambda r: r.update(version=True),
            "another platform": lambda r: r.update(platform="gitlab"),
            "no platform": lambda r: r.pop("platform"),
            "the list beside it": lambda r: r.update(reviewers=[11]),
            "no teams": lambda r: r.update(teams={}),
            "an empty team": lambda r: r["teams"].update(other=[]),
            "a login": lambda r: r["teams"].update(other=["alice"]),
            "a member twice": lambda r: r["teams"]["payments"].append(11),
            "a name with markup": lambda r: r["teams"].update({"a|b": [1]}),
            "no repositories": lambda r: r.update(repositories=[]),
            "a repository twice": lambda r: second(r).update(id=1001),
            "a repository by name": lambda r: second(r).update(id="example/shop"),
            "no rules": lambda r: second(r).update(rules=[]),
            "another key": lambda r: second(r).update(owner=11),
            "an unknown team": lambda r: r["teams"].pop("reliability"),
            "an unknown check": lambda r: first(r)["rules"][1].update(checks=["p99"]),
            "a check twice": lambda r: first(r)["rules"][1].update(checks=["samples", "samples"]),
            "no checks": lambda r: first(r)["rules"][1].update(checks=[]),
            "no approval": lambda r: second(r)["rules"][0].update(needs={"reliability": 0}),
            "a boolean": lambda r: second(r)["rules"][0].update(needs={"reliability": True}),
            "more than the team has": lambda r: second(r)["rules"][0].update(needs={"reliability": 4}),
            "nobody": lambda r: second(r)["rules"][0].update(needs={}),
            "one person in two teams of a finding": lambda r: r["teams"]["reliability"].append(11),
        }.items():
            for repository in (1001, 1002):
                with self.subTest(name, repository=repository), self.assertRaises(ValueError):
                    T.read(changed(change), RAW, repository)
        self.assertRaisesRegex(ValueError, "do not name this repository", T.read, LISTED, RAW, 1003)
        # Somebody can be in two teams that decide on different findings.
        apart = changed(lambda r: r["teams"]["reliability"].append(11))
        apart["repositories"][0]["rules"] = [
            {"checks": ["error-budget"], "needs": {"payments": 1}},
            {"checks": ["max-p99-ms"], "needs": {"reliability": 1}},
        ]
        self.assertEqual(states((11, approve(ONE)), (11, approve(TWO)), listed=apart), [APPROVED, APPROVED])

    def test_there_is_no_limit_of_the_product(self):
        listed = changed(lambda r: r["teams"].update(payments=list(range(1000, 3000))))
        listed["repositories"] += [{"id": i, "rules": LISTED["repositories"][1]["rules"]} for i in range(5000, 6000)]
        self.assertEqual(len(T.read(listed, RAW, 1001)["members"]["payments"]), 2000)


class TeamsInTheRecord(unittest.TestCase):
    def look(self, comments, saved=None, run=7, **given):
        result, made = look(comments, saved, run, **{k: v for k, v in facts(**given).items() if k not in FACTS or v != FACTS[k]})
        Draft202012Validator(SCHEMA).validate(made)
        self.assertEqual(made["entries"][: len(saved["entries"]) if saved else 0], saved["entries"] if saved else [])
        Q.history(made)
        return result, made

    def test_it_names_the_rules_that_counted(self):
        comments = say((11, approve(ONE)))
        plain = look(comments)[1]
        self.assertEqual(entries(plain, "RULES"), [])
        made = self.look(comments, plain, 8)[1]
        digest = F.hashlib.sha256(RAW).hexdigest()
        self.assertEqual([row["reviewers_sha256"] for row in entries(made, "RULES")], [digest])
        self.assertEqual(Q.dump(self.look(comments, made, 9)[1]), Q.dump(made))
        back = look(comments, made, 9)[1]
        self.assertEqual([row["reviewers_sha256"] for row in entries(back, "RULES")], [digest, None])

    def test_a_change_of_a_team_ends_an_approval_from_the_next_run_on(self):
        comments = say((11, approve(ONE)), (12, approve(TWO)), (21, approve(TWO)), (22, approve(TWO)))
        result, first = self.look(comments)
        self.assertEqual((result["result"], HEAD), ("ALL_APPROVED", result["head_sha"]))
        result, made = self.look(comments, first, 8, listed=changed(lambda r: r["teams"]["reliability"].remove(22)))
        self.assertEqual(result["result"], PENDING)
        self.assertEqual(worth(made)[104], ["COUNTS", "NOT_ELIGIBLE"])
        result, made = self.look(comments, made, 9, no_access=[11])
        self.assertEqual([row["state"] for row in result["findings"]], [PENDING, APPROVED])
        self.assertEqual(worth(made)[101], ["COUNTS", "NOT_ELIGIBLE"])

    def test_a_removed_rejection_asks_every_team_again(self):
        comments = say((11, approve(TWO)), (21, approve(TWO)), (22, approve(TWO)), (12, reject(TWO)))
        first = self.look(comments)[1]
        for name, left in {"deleted": comments[:3], "edited": edit(comments, 3, approve(TWO))}.items():
            with self.subTest(name):
                result, _ = self.look(left, first, 8)
                self.assertEqual([row["approved"] for row in result["findings"][1]["needs"]], [0, 0])


if __name__ == "__main__":
    unittest.main()
