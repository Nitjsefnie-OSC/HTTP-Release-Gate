"""Which teams decide on the findings of a repository, and how many of each (#175).

One file can name many repositories, each by its numeric ID. Every one of them keeps a copy on its default branch and
reads only that. See docs/policy-review.md#let-teams-decide.
"""

import hashlib
import re

from http_release_gate.environments import CHECKS
from http_release_gate.review import NAME
from tools.finding_decisions import number, require

REMOVED = "removed-endpoint"
# A weakened rule as judge() names it, by the name in the file. Another route is another endpoint, never a weakened rule.
KINDS = {name: name for name in CHECKS if name != "route"} | {REMOVED: None}


def mapping(value, *keys):
    require(type(value) is dict and set(value) == set(keys), f"the reviewer rules need exactly the keys {', '.join(keys)}")
    return [value[key] for key in keys]


def filled(value, kind):
    require(type(value) is kind and value, "the reviewer rules have an empty or misplaced field")
    return value


def distinct(values):
    require(len(set(values)) == len(values), "the reviewer rules name something twice")
    return values


def read_teams(teams):
    for name, members in filled(teams, dict).items():
        require(re.fullmatch(NAME, name), "the name of a team needs 1 to 64 letters, digits, dots, hyphens or underscores")
        distinct([number(member) for member in filled(members, list)])
    return teams


def read_rules(rules, teams):
    """How many members of which teams each kind of finding needs. Every rule that names a kind adds to it."""
    needs = {}
    for rule in filled(rules, list):
        checks, asked = mapping(rule, "checks", "needs")
        if checks != "all":
            for name in distinct(filled(checks, list)):
                require(type(name) is str and name in KINDS, "a reviewer rule has an unknown check")
        for team, count in filled(asked, dict).items():
            require(team in teams, "a reviewer rule needs an unknown team")
            possible = type(count) is int and 1 <= count <= len(teams[team])
            require(possible, "a reviewer rule needs from 1 approval to as many as its team has members")
            for name in KINDS if checks == "all" else checks:
                given = needs.setdefault(KINDS[name], {})
                given[team] = max(count, given.get(team, 0))
    for given in needs.values():
        # Otherwise one person could be two teams.
        people = [member for team in given for member in teams[team]]
        require(len(set(people)) == len(people), "one finding needs two teams that share a member")
    return needs


def read(listed, raw, repository_id):
    """The rules for one repository. An error anywhere in the file is one for all, so that no copy of it works by luck.

    members  the numeric user IDs of each team that a rule of this repository names
    needs    the number of approvals by team, for each weakened check and for None, a removed endpoint
    sha256   digest of the file
    """
    version, platform, teams, repositories = mapping(listed, "version", "platform", "teams", "repositories")
    require(type(version) is int and version == 1, "the reviewer rules need version 1")
    require(platform == "github", "the reviewer rules are not for the platform github")
    teams, found = read_teams(teams), {}
    for entry in filled(repositories, list):
        identity, rules = mapping(entry, "id", "rules")
        require(number(identity) not in found, "the reviewer rules name a repository twice")
        found[identity] = read_rules(rules, teams)
    require(repository_id in found, "the reviewer rules do not name this repository")
    needs = found[repository_id]
    return {
        "members": {name: teams[name] for name in teams if any(name in given for given in needs.values())},
        "needs": needs,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
