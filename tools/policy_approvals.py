"""Report which findings of a changed gate.yml the reviewers of a pull request approved or rejected (#172).

Run it from a trusted workflow of the default branch, as examples/github-policy-approvals.yml does, with
GITHUB_REPOSITORY, GITHUB_TOKEN and PULL_REQUEST in the environment. It reads the pull request, both policies and
the list of reviewers through GitHub's API, never from a checkout, and prints Markdown. The rules are in
finding_decisions.py. With `--record FILE` and GITHUB_RUN_ID it also continues the record in that file, or starts one
when there is no file: see decision_record.py. With `--status FILE` it writes the commit status for a required check
(#174) and holds the policy to guardrails.yml too. The list of reviewers can have teams and the number of approvals that
each finding needs (#175): see reviewer_rules.py. Exit 0 means that the state was worked out, whatever it is; exit 2 that
there is none.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from http_release_gate.suite import read_yaml
from tools import decision_record, reviewer_rules
from tools.finding_decisions import COMMAND, MAX_COMMENTS, MAX_POLICY, decide, require

POLICY, REVIEWERS = "gate.yml", ".github/policy-reviewers.yml"
GUARDRAILS, EXCEPTIONS = "guardrails.yml", "exceptions.yml"
STATES = {"NO_FINDINGS": "success", "ALL_APPROVED": "success", "PENDING": "pending", "REJECTED": "failure"}
TITLE = "### Policy decisions: "
PULL = """query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) {
  databaseId defaultBranchRef { name target { oid } }
  pullRequest(number: $number) { state baseRefName headRefOid
    author { ... on User { databaseId } ... on Bot { databaseId } }
    deleted: timelineItems(first: 100, itemTypes: COMMENT_DELETED_EVENT) { pageInfo { hasNextPage } nodes {
      ... on CommentDeletedEvent { deletedCommentAuthor { __typename ... on User { databaseId } } } } } } } }"""
FILE = """query($owner: String!, $name: String!, $file: String!) { repository(owner: $owner, name: $name) {
  object(expression: $file) { ... on Blob { byteSize isBinary isTruncated text } } } }"""
PAGE = """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { headRefOid
    page: NODES { totalCount pageInfo { hasNextPage endCursor } nodes { FIELDS } } } } }"""
COMMITS = PAGE.replace("NODES", "commits(first: 100, after: $after)").replace(
    "FIELDS", "commit { oid author { user { databaseId } } committer { user { databaseId } } }"
)
# The ID of a comment no longer fits the 32 bits of `databaseId`.
COMMENTS = PAGE.replace("NODES", "comments(first: 100, after: $after)").replace(
    "FIELDS",
    "fullDatabaseId createdAt lastEditedAt body "
    "author { __typename login ... on User { databaseId } ... on Bot { databaseId } }",
)


def fetch(url, data=None):
    """One request to GitHub's API."""
    headers = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=30) as response:
        return json.load(response)


def ask(query, **variables):
    """One request to the GraphQL API. A partial answer has `errors` and counts as none."""
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    answer = fetch(
        os.environ.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql"),
        json.dumps({"query": query, "variables": {"owner": owner, "name": name, **variables}}).encode(),
    )
    require("errors" not in answer, "GitHub's API gave an error")
    return answer["data"]["repository"]


def pages(query, number, head, limit):
    """Every node of a connection, all read at the same head commit."""
    found, after = [], None
    while True:
        pull = ask(query, number=number, after=after)["pullRequest"]
        require(pull["headRefOid"] == head, "the pull request got a new commit while it was read")
        page = pull["page"]
        found += page["nodes"]
        require(page["totalCount"] <= limit, f"more than {limit} commits or comments")
        if not page["pageInfo"]["hasNextPage"]:
            require(len(found) == page["totalCount"], "the commits or comments changed while they were read")
            return found
        after = page["pageInfo"]["endCursor"]


def content(commit, path, required=True):
    """The bytes of a file at a commit, read as data. None for one that is not there and not required."""
    blob = ask(FILE, file=f"{commit}:{path}")["object"]
    if blob is None and not required:
        return None
    require(blob and blob.get("text") is not None, f"no text file {path} in the commit")
    require(not blob["isBinary"] and not blob["isTruncated"], f"{path} is not complete")
    require(blob["byteSize"] <= MAX_POLICY, f"{path} has more than {MAX_POLICY} bytes")
    return blob["text"].encode()


def rest(path):
    """What the REST API says about the repository."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    return fetch(f"{api}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}")


def merged(tip, head, base):
    """The policy that a merge leaves: a branch that is behind does not undo what the default branch changed since."""
    # The second page leaves out the list of changed files.
    compared = rest(f"compare/{tip}...{head}?per_page=1&page=2")
    common = content(compared["merge_base_commit"]["sha"], POLICY, required=False) or b""
    # A branch from before the first policy has none.
    proposed = content(head, POLICY, required=bool(common)) or b""
    with tempfile.TemporaryDirectory() as work:
        paths = [Path(work, name) for name in ("base", "common", "proposed")]
        for path, policy in zip(paths, (base, common, proposed), strict=True):
            path.write_bytes(policy)
        run = subprocess.run(
            ["git", "merge-file", "-p", *map(str, paths)],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    require(run.returncode == 0, f"{POLICY} has a conflict with the default branch")
    return run.stdout


def account(actor):
    return actor and actor.get("databaseId")


def report(mode, files, *options):
    """The versioned report of `review` on these files. An option that names one of them gets its path."""
    with tempfile.TemporaryDirectory() as work:
        for name, text in files.items():
            Path(work, name).write_bytes(text)
        given = [str(Path(work, option)) if option in files else option for option in options]
        run = subprocess.run(
            [sys.executable, "-m", "http_release_gate.cli", "review", mode, *given, "--format", "json-v1"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
    require(run.returncode in (0, 1), f"review {mode} cannot compare the files")
    return run.stdout


def review(base, proposed):
    """The report of `review gate` on two policies. Its bytes are a part of each finding's ID, so names are fixed."""
    return report("gate", {"base.yml": base, "proposed.yml": proposed}, "base.yml", "proposed.yml")


def hold(tip, proposed):
    """The verdict of `review guardrails` with the files of the default branch, or None when it has no guardrails."""
    trusted, exceptions = (content(tip, name, required=False) for name in (GUARDRAILS, EXCEPTIONS))
    if trusted is None:
        require(exceptions is None, f"{EXCEPTIONS} needs {GUARDRAILS}")
        return None
    files, options = {GUARDRAILS: trusted, POLICY: proposed}, [GUARDRAILS, POLICY]
    if exceptions is not None:
        files[EXCEPTIONS] = exceptions
        options += ["--exceptions", EXCEPTIONS]
    return json.loads(report("guardrails", files, *options))["review"]


def reviewers(raw, repository_id):
    """The numeric user IDs of all reviewers, and the rules of their teams when the file has some."""
    with tempfile.TemporaryDirectory() as work:
        Path(work, "reviewers.yml").write_bytes(raw)
        listed = read_yaml(Path(work, "reviewers.yml"))
    if type(listed) is dict and "version" in listed:
        teams = reviewer_rules.read(listed, raw, repository_id)
        return sorted({member for members in teams["members"].values() for member in members}), teams
    require(type(listed) is dict and set(listed) == {"reviewers"}, "the list of reviewers needs the key reviewers")
    require(type(listed["reviewers"]) is list and listed["reviewers"], "the list of reviewers is empty")
    return listed["reviewers"], None


def without_access(comments, listed):
    """The reviewers who approved something and can no longer write to the repository. One request for each of them."""
    logins, found = {}, []
    for comment in comments:
        author = comment["author"] or {}
        command = COMMAND.fullmatch(comment["body"].split("\n", 1)[0].removesuffix("\r"))
        if command and command[1] == "approve" and author.get("__typename") == "User" and account(author) in listed:
            logins[account(author)] = author["login"]
    for user, login in logins.items():
        answer = rest(f"collaborators/{urllib.parse.quote(login, safe='')}/permission")
        # A login can change hands.
        require(answer["user"]["id"] == user, "GitHub's API answered about another account")
        require(answer["permission"] in ("admin", "write", "read", "none"), "GitHub's API gave an unknown permission")
        if answer["permission"] not in ("admin", "write"):
            found.append(user)
    return found


def collect(number, guarded=False):
    """What `judge` needs to know about one pull request, from GitHub's API, how a first record of it starts, and what
    the guardrails say when that is asked for."""
    repository = ask(PULL, number=number)
    pull, default = repository["pullRequest"], repository["defaultBranchRef"]
    require(pull["state"] == "OPEN", "the pull request is not open")
    require(pull["baseRefName"] == default["name"], "the pull request does not go into the default branch")
    head, tip = pull["headRefOid"], default["target"]["oid"]
    base = content(tip, POLICY)
    proposed = merged(tip, head, base)
    commits = [node["commit"] for node in pages(COMMITS, number, head, 10000)]
    comments = pages(COMMENTS, number, head, MAX_COMMENTS)
    listed, teams = reviewers(content(tip, REVIEWERS), repository["databaseId"])
    if teams is not None:
        teams["no_access"] = without_access(comments, listed)
    facts = {
        "repository_id": repository["databaseId"],
        "pull_request": {"number": number, "head_sha": head, "author_id": account(pull["author"])},
        "commits": [
            {"sha": commit["oid"]}
            | {f"{who}_id": account(commit[who] and commit[who]["user"]) for who in ("author", "committer")}
            for commit in commits
        ],
        "base_policy": base,
        "report": review(base, proposed),
        "reviewers": listed,
        "teams": teams,
        "comments": [
            {
                "id": int(comment["fullDatabaseId"]),
                "author_id": account(comment["author"]),
                "author_type": comment["author"] and comment["author"]["__typename"],
                "created_at": comment["createdAt"],
                "last_edited_at": comment["lastEditedAt"],
                "body": comment["body"],
            }
            for comment in comments
        ],
    }
    # A result that an earlier run published, or a comment that could have been one or a decision and that somebody else
    # deleted: GitHub has no event for a comment that its own author deletes.
    texts = [row["body"] for row in facts["comments"] if row["author_type"] == "Bot"]
    published = any(text.startswith(TITLE) and not text.startswith(f"{TITLE}not possible") for text in texts)
    gone = [row["deletedCommentAuthor"] for row in pull["deleted"]["nodes"]]
    removed = pull["deleted"]["pageInfo"]["hasNextPage"] or any(
        who is None or who["__typename"] != "User" or account(who) in facts["reviewers"] for who in gone
    )
    return facts, "MISSING" if published or removed else "EMPTY", hold(tip, proposed) if guarded else None


def value(limit):
    return "-" if limit is None else ", ".join(map(str, limit)) if isinstance(limit, list) else str(limit)


def markdown(result, notes=()):
    """IDs, positions, names of rules and teams, limits, states and user IDs. No route, endpoint name or comment."""
    lines = [f"{TITLE}{result['result'].replace('_', ' ').lower()}", ""]
    lines += [f"For commit {result['head_sha']}.", ""]
    if result["findings"]:
        teams = ["Teams"] if "needs" in result["findings"][0] else []
        head = ["Finding", "Endpoint", "Rule", "Base", "Proposed", "State", "Approved by", "Rejected by", *teams]
        lines += [f"| {' | '.join(head)} |", f"|{' --- |' * len(head)}"]
        for finding in result["findings"]:
            sides = [str(finding[side] or "-") for side in ("base_position", "proposed_position")]
            people = [", ".join(map(str, finding[who])) or "-" for who in ("approved_by", "rejected_by")]
            rule = f"{finding['check'] or 'endpoint'}: {finding['result'].replace('_', ' ').lower()}"
            limits = [value(finding["base"]), value(finding["proposed"])]
            counts = [f"{row['team']} {row['approved']} of {row['needed']}" for row in finding.get("needs", ())]
            needs = [", ".join(counts)] if counts else []
            cells = [f"`{finding['id']}`", " → ".join(sides), rule, *limits, finding["state"], *people, *needs]
            lines.append(f"| {' | '.join(cells)} |")
        lines += ["", "To decide, a reviewer writes a comment whose first line is `/policy approve ID`,"]
        lines += ["`/policy reject ID` or `/policy revoke ID`. A new commit asks again.", ""]
    ignored = [f"{count} {reason.replace('_', ' ')}" for reason, count in result["ignored"].items() if count]
    if ignored:
        lines += [f"Ignored commands: {', '.join(ignored)}.", ""]
    for note in notes:
        lines += [note, ""]
    return "\n".join([*lines, "This approves no deployment."])


def status(result, guardrails):
    """The commit status as lines for GITHUB_OUTPUT. Only counts and fixed words."""
    count = [finding["state"] for finding in result["findings"]].count
    text = ", ".join(f"{count(state)} {state.lower()}" for state in ("APPROVED", "PENDING", "REJECTED"))
    text = f"Weakened rules: {text}" if result["findings"] else f"No weakened rule in {POLICY}"
    state = STATES[result["result"]]
    if guardrails not in (None, "COMPLIANT", "EXCEPTED"):
        state, text = "failure", f"{GUARDRAILS} is violated, which no approval changes"
    return f"state={state}\nsha={result['head_sha']}\ndescription={text}\n"


def main(argv):
    parser = argparse.ArgumentParser(prog="policy_approvals", allow_abbrev=False)
    parser.add_argument("--record", type=Path, help="The record of this pull request, made if there is none")
    parser.add_argument("--status", type=Path, help="Write the commit status of a required check to this file")
    args = parser.parse_args(argv)
    notes = []
    try:
        facts, start, guardrails = collect(int(os.environ["PULL_REQUEST"]), args.status is not None)
        if args.record is None:
            result = decide(**facts)
        else:
            saved = decision_record.load(args.record) if args.record.exists() else None
            result, made = decision_record.record(int(os.environ["GITHUB_RUN_ID"]), saved, start, **facts)
            args.record.write_bytes(decision_record.dump(made))
            notes += decision_record.notes(made)
        if facts["teams"] is not None:
            notes.append(f"Reviewer rules of the default branch: SHA-256 `{facts['teams']['sha256']}`.")
        if guardrails is not None:
            changed = " No approval changes that." if guardrails == "VIOLATION" else ""
            notes.append(f"{GUARDRAILS} of the default branch: {guardrails.lower()}.{changed}")
        if args.status is not None:
            args.status.write_text(status(result, guardrails), encoding="utf-8")
    except (ValueError, KeyError, TypeError, OSError, RecursionError, subprocess.SubprocessError) as problem:
        # Only our own messages: another one can quote a policy or an answer of the API.
        reason = str(problem) if type(problem) is ValueError else type(problem).__name__
        print(f"No state: {reason}", file=sys.stderr)
        return 2
    print(markdown(result, notes))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
