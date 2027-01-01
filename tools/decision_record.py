"""Keep a record of who decided what on the findings of a policy review, and when (#173).

`record` is a pure function like `judge`, whose facts it takes: it adds to the last record what is new and changes no
entry. The author, the time and the edits of a command are those of GitHub's API. Nothing here proves that a saved
record is whole: whoever can replace the file can replace the history. It approves no deployment.

Run `python3 -m tools.decision_record FILE` to check a saved record and print it as Markdown.
"""

import json
import re
import sys
from itertools import groupby
from pathlib import Path

from http_release_gate.report import markdown_table
from http_release_gate.review import code
from tools.finding_decisions import finding_id, judge, number, require

MAX_RECORD = 8 * 1024**2
PLACE = ("repository_id", "pull_request")
ROUND = ("head_sha", "base_policy_sha256", "report_sha256")
RULE = ("finding", "id", "base_position", "proposed_position", "check", "result", "base", "proposed")
VALIDITY = {
    "COUNTS": "counts",
    "ENDED": "ended by a later command",
    "INVALIDATED": "invalidated by a new commit or policy",
    "EDITED": "edited",
    "DELETED": "deleted",
    "NEEDS_RENEWAL": "needs a fresh decision",
    "NOT_ELIGIBLE": "author may no longer decide",
    "UNKNOWN_FINDING": "no such finding",
}
HISTORY = {
    "EMPTY": "Nothing points to an earlier record. A comment that its own author deleted before leaves no trace.",
    "MISSING": "An earlier record should exist and was not found. What was decided or removed before can be missing.",
}
LIMITATIONS = {
    "OBSERVED_BY_RUNS": "A change is recorded by the next run, and one between two runs can be missed.",
    "REASONS_NOT_VERIFIED": "A reason is the reviewer's own text. Nothing checked it.",
    "NOT_TAMPER_PROOF": "Whoever can delete or replace the stored file can end or change the history.",
    "NO_DEPLOYMENT_DECISION": "An accepted finding approves no release test and no deployment.",
}
REASON = re.compile(r"Reason: ([\w .,:;()/#'-]{1,200})")


def supplied(body):
    """The reason on the second line. Left out when it has other characters, or a word as long as a key or token."""
    line = [*body.split("\n"), ""][1].removesuffix("\r")
    given = REASON.fullmatch(line)
    if given and given[1].isprintable() and max(map(len, given[1].split(" "))) <= 24:
        return {"verified": False, "reason": given[1].strip() or None, "omitted": False}
    return {"verified": False, "reason": None, "omitted": line.startswith("Reason:")}


def outdated(entries):
    """Approvals from before a rejection or revocation was removed. Only a new comment can approve the finding again.

    The same holds for every approval that was there when a record started without the one before it.
    """
    said, worth, approvals, found = {}, {}, {}, set()
    for _, run in groupby(entries, key=lambda entry: entry["run"]):
        removed, missing = [], False
        for entry in run:
            key = entry.get("comment_id")
            old = said.get(key)
            if entry["type"] == "START":
                missing = entry["history"] == "MISSING"
            # An edit made it another command, or it is gone.
            gone = entry["type"] == "COMMAND" or entry.get("validity") in ("EDITED", "DELETED")
            if gone and worth.get(key) in ("COUNTS", "INVALIDATED") and old["action"] != "approve":
                removed.append(old)
            if entry["type"] == "COMMAND":
                said[key] = entry
                worth.pop(key, None)
                if entry["action"] == "approve":
                    approvals[key] = entry
            elif entry["type"] == "VALIDITY":
                worth[key] = entry["validity"]
        for key, entry in approvals.items():
            about = [row for row in removed if row["finding_id"] == entry["finding_id"]]
            if missing or any(row["action"] == "reject" or row["actor_id"] == entry["actor_id"] for row in about):
                found.add(key)
    return found


def history(saved):
    """The last entry of each kind in a record, the commands and the validity by comment, and every finding ID."""
    commands, validity, known, latest, rules = {}, {}, set(), None, None
    require(saved["schema_version"] == 1 and saved["kind"] == "policy-decisions", "this is no record of decisions")
    for position, entry in enumerate(saved["entries"], 1):
        require(entry["entry"] == position and number(entry["run"]), "the entries of the record are not complete")
        require((entry["type"] == "START") == (position == 1), "the record has no start")
        if position == 1:
            require(entry["history"] in HISTORY, "the record has an unknown start")
        elif entry["type"] == "FINDINGS":
            latest = [entry[name] for name in ROUND]
            binding = {"version": 1} | {name: saved[name] for name in PLACE} | {name: entry[name] for name in ROUND}
            for row in entry["findings"]:
                require(
                    row["id"] == finding_id(binding, row["finding"]),
                    "a finding in the record has the ID of another one",
                )
                known.add(row["id"])
        elif entry["type"] == "RULES":
            rules = entry["reviewers_sha256"]
        elif entry["type"] == "COMMAND":
            commands[number(entry["comment_id"])] = entry
        else:
            require(entry["type"] == "VALIDITY" and entry["validity"] in VALIDITY, "the record has an unknown entry")
            require(entry["comment_id"] in commands, "the record has the validity of no command")
            validity[entry["comment_id"]] = entry
    require(set(commands) == set(validity), "the record has a command without its validity")
    return commands, validity, known, latest, rules


def record(run, saved=None, start="EMPTY", **facts):
    """The decisions, and the record with every entry of the last one before the new ones.

    A removed rejection or revocation never brings an earlier approval back, which `decide` cannot see.

    run      numeric ID of the workflow run that looks
    saved    the last record of this pull request
    start    without one: EMPTY when it is known that there was none, else MISSING
    facts    those of `judge`; each comment also has "created_at"
    """
    result, binding, found = judge(**facts)
    place = {name: binding[name] for name in PLACE}
    if saved is None:
        first = {"entry": 1, "run": number(run), "type": "START", "history": start}
        saved = {"schema_version": 1, "kind": "policy-decisions", "entries": [first]} | place
    require(all(saved[name] == place[name] for name in place), "the record is about another pull request")
    commands, validity, known, latest, rules = history(saved)
    entries = list(saved["entries"])

    def add(kind, **values):
        entries.append({"entry": len(entries) + 1, "run": number(run), "type": kind} | values)
        return entries[-1]

    if latest != [binding[name] for name in ROUND]:
        rows = [{name: row[name] for name in RULE} for row in result["findings"]]
        add("FINDINGS", **{name: binding[name] for name in ROUND}, findings=rows)
    digest = facts["teams"]["sha256"] if facts.get("teams") else None
    if digest != rules:
        add("RULES", reviewers_sha256=digest)
    comments = {comment["id"]: comment for comment in facts["comments"]}
    found = {command["comment_id"]: command for command in found}
    kept = []
    for key in sorted(set(commands) | set(found)):
        comment, command, old = comments.get(key), found.get(key), commands.get(key)
        if old is None and command["validity"] == "NOT_ELIGIBLE":
            continue  # Anybody can write a command. Only those of reviewers are kept.
        if old and comment:
            # The author is missing when the account was deleted.
            same = comment["author_id"] in (None, old["actor_id"]) and comment["created_at"] == old["created_at"]
            require(same, "a comment in the record has another author or time than GitHub says")
        if command and (old is None or any(command[name] != old[name] for name in ("action", "finding_id"))):
            facts_of = {name: command[name] for name in ("comment_id", "action", "finding_id")}
            actor = command["actor_id"] if old is None else old["actor_id"]
            times = {"created_at": comment["created_at"], "edited_at": comment["last_edited_at"]}
            add("COMMAND", **facts_of, actor_id=actor, **times, supplied=supplied(comment["body"]))
        kept.append(key)

    def worth(key):
        comment, command = comments.get(key), found.get(key)
        now = {"validity": command["validity"], "ended_by": command["ended_by"]} if command else {"validity": "EDITED"}
        if comment is None:
            now = {"validity": "DELETED"}
        elif now["validity"] == "STALE_OR_UNKNOWN":
            now = {"validity": "INVALIDATED" if command["finding_id"] in known else "UNKNOWN_FINDING"}
            if now["validity"] == "INVALIDATED" and key in validity and validity[key]["validity"] == "ENDED":
                # It was worth nothing before, and a reader wants to see the revocation.
                now = {"validity": "ENDED", "ended_by": validity[key]["ended_by"]}
        return {"ended_by": None, "edited_at": comment and comment["last_edited_at"]} | now

    def changes():
        for key in kept:
            now = worth(key)
            if key not in validity or any(validity[key][name] != now[name] for name in now):
                yield {"type": "VALIDITY", "comment_id": key} | now

    old = outdated([*entries, *({"run": run} | change for change in changes())])
    old = {key for key in old if key in found and found[key]["validity"] == "COUNTS"}
    if old:
        result, _, found = judge(**facts, outdated=old)
        found = {command["comment_id"]: command for command in found}
    for change in list(changes()):
        add(change.pop("type"), **change)
    made = {
        "schema_version": 1,
        "kind": "policy-decisions",
        "authorizes_deployment": False,
        **place,
        "current": {name: result[name] for name in ("head_sha", "result")}
        | {
            "findings": [
                {name: row[name] for name in ("finding", "id", "state", "approved_by", "rejected_by")}
                for row in result["findings"]
            ]
        },
        "entries": entries,
        "limitations": list(LIMITATIONS),
    }
    require(len(dump(made)) <= MAX_RECORD, f"the record has more than {MAX_RECORD} bytes")
    return result, made


def dump(made):
    return (json.dumps(made, allow_nan=False, indent=1) + "\n").encode()


def load(path):
    with open(path, "rb") as f:
        raw = f.read(MAX_RECORD + 1)
    require(len(raw) <= MAX_RECORD, f"the record has more than {MAX_RECORD} bytes")
    saved = json.loads(raw)
    history(saved)
    return saved


def notes(made):
    """What a reader of the result has to know from the record."""
    commands, validity, *_ = history(made)
    gone = sum(entry["validity"] == "DELETED" or entry["edited_at"] is not None for entry in validity.values())
    open_ones = {row["id"] for row in made["current"]["findings"] if row["state"] == "PENDING"}
    old = {commands[key]["finding_id"] for key, entry in validity.items() if entry["validity"] == "NEEDS_RENEWAL"}
    renew = len(old & open_ones)
    found = [HISTORY["MISSING"]] if made["entries"][0]["history"] == "MISSING" else []
    if gone:
        found.append(f"Recorded commands that were edited or deleted since: {gone}. The record has them.")
    if renew:
        why = "a rejection or revocation was removed, or an earlier record is missing"
        found.append(
            f"Findings whose approval needs a fresh decision: {renew}, because {why}. A new comment can approve."
        )
    return found


def markdown(made):
    """Who decided what, when, and what it is worth now: one row for each command, an edited one again."""
    rules, rows = {}, []
    validity = history(made)[1]
    last = {entry["comment_id"]: entry["entry"] for entry in made["entries"] if entry["type"] == "COMMAND"}
    for entry in made["entries"]:
        if entry["type"] == "FINDINGS":
            for row in entry["findings"]:
                where = row["base_position"] or row["proposed_position"]
                rules[row["id"]] = f"{row['check'] or 'endpoint'} of endpoint {where} at {entry['head_sha'][:12]}"
        elif entry["type"] == "COMMAND":
            now = validity[entry["comment_id"]]
            worth = VALIDITY[now["validity"] if last[entry["comment_id"]] == entry["entry"] else "EDITED"]
            reason = entry["supplied"]["reason"]
            rule = rules.get(entry["finding_id"], "unknown")
            when = entry["edited_at"] or entry["created_at"]
            who = str(entry["actor_id"])
            rows.append(
                [when, who, entry["action"], rule, str(entry["comment_id"]), worth, code(reason) if reason else "-"]
            )
    head = ["Time", "User", "Decision", "Rule", "Comment", "Now", "Reason, not verified"]
    title = f"### Decisions on policy findings in pull request {made['pull_request']}"
    table = markdown_table(head, rows) if rows else "No reviewer has decided anything yet."
    limits = [HISTORY[made["entries"][0]["history"]], *LIMITATIONS.values()]
    return "\n\n".join([title, table, "\n".join(f"- {text}" for text in limits)])


def main(argv):
    if len(argv) != 1:
        print("usage: python3 -m tools.decision_record FILE", file=sys.stderr)
        return 2
    try:
        text = markdown(load(Path(argv[0])))
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as problem:
        reason = str(problem) if type(problem) is ValueError else type(problem).__name__
        print(f"No valid record: {reason}", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
