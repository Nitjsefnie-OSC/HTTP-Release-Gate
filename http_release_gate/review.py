"""Compare two release policies offline and show examples of changed decisions."""

import argparse
import io
import json
import math
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from http.client import HTTPResponse
from itertools import groupby
from pathlib import Path
from xml.etree import ElementTree as ET

DURATION, FAILED = "http_req_duration", "http_req_failed"
POINTS = {DURATION: "trend", FAILED: "rate"}
MAX_MS = 3600000


def require(ok):
    if not ok:
        raise ValueError("invalid or unsupported input")


def unique(pairs):
    d = dict(pairs)
    require(len(d) == len(pairs))
    return d


def reject(_):
    raise ValueError("non-finite number")


def number(token):
    x = float(token)
    require(math.isfinite(x))
    return x


def decode(raw):
    v = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject, parse_float=number)
    require(type(v) is dict)
    return v


def read_config(path):
    with open(path, "rb") as f:
        raw = f.read(65537)
    require(len(raw) <= 65536)
    return decode(raw)


@dataclass(frozen=True)
class Rule:
    metric: str
    op: str
    cap: float

    def fails(self, x):
        return x > self.cap if self.op == "<=" else x >= self.cap

    def label(self):
        return f"{self.metric}{self.op}{self.cap:.13g}" + ("" if self.metric == "rate" else " ms")


@dataclass(frozen=True)
class Policy:
    engine: str
    count: int
    rules: tuple
    minimum: int | None = None
    checks: dict | None = None


# The response checks of a native policy: the setting, and what a policy without it wants.
CHECKS = {"expect-status": (200,), "expect-content-type": None, "require-header": None, "require-key": None}


def k6(config, count):
    """A whitelist of static global thresholds. Do not guess the effective JS options."""
    require(type(count) is int and 1 <= count <= 10000)
    require(set(config) == {"thresholds"})
    ts = config["thresholds"]
    require(type(ts) is dict and set(ts) <= set(POINTS))
    rules = {}
    for key, items in ts.items():
        require(type(items) is list and 1 <= len(items) <= 2)
        for expr in items:
            require(type(expr) is str and len(expr) <= 64)
            match = re.fullmatch(r"(p\(95\)|p\(99\)|rate)\s*(<=|<)\s*([0-9]{1,7}(?:\.[0-9]{1,6})?)", expr.strip())
            require(match)
            metric, op, token = match.groups()
            require((metric == "rate") == (key == FAILED) and metric not in rules)
            cap = float(token)
            require(0 <= cap <= (1 if metric == "rate" else MAX_MS))
            require(cap > 0 or op == "<=")
            rules[metric] = Rule(metric, op, cap)
    return Policy("k6", count, tuple(rules.values()))


def native_pair(base, head):
    # Use the native YAML parser, then narrow the scope to one GET with the response checks in CHECKS.
    from http_release_gate.suite import parse_policy, read_yaml

    def load(path):
        data = read_yaml(str(path))
        port, endpoints = parse_policy(data)
        require(len(endpoints) == 1)
        require(
            set(data["endpoints"][0])
            <= {
                "route",
                "name",
                "min-pct",
                "samples",
                "timeout-ms",
                "max-p95-ms",
                "max-p99-ms",
                "max-error-pct",
                *CHECKS,
            }
        )
        ep = endpoints[0]
        rules = () if ep.budget is None else (Rule("p(95)", "<=", ep.budget),)
        if ep.max_p99_ms is not None:
            rules += (Rule("p(99)", "<=", ep.max_p99_ms),)
        if ep.max_error_bps is not None:
            rules += (Rule("rate", "<=", ep.max_error_bps / 10000),)
        minimum = ep.minimum if ep.max_error_bps is None else None
        checks = dict(zip(CHECKS, (ep.expected_statuses, ep.content_type, ep.required_header, ep.key)))
        return (port, ep.route, ep.timeout), Policy("hrg", ep.samples, rules, minimum, checks)

    a, before = load(base)
    b, after = load(head)
    require(a == b)

    # Express both success limits as rates when switching between budget formats.
    def rate_policy(p):
        if p.minimum is None:
            return p
        rule = Rule("rate", "<=", (100 - p.minimum) / 100)
        return replace(p, rules=p.rules + (rule,), minimum=None)

    if before.minimum is None or after.minimum is None:
        return rate_policy(before), rate_policy(after)
    return before, after


def observations(path, n):
    """Consume a bounded set of matching k6 HTTP points. Never print raw evidence."""
    metrics, points = set(), {key: {} for key in POINTS}
    size = 0
    with open(path, "rb") as f:
        while True:
            line = f.readline(65537)
            if not line:
                break
            size += len(line)
            require(len(line) <= 65536 and size <= 32 * 1024**2)
            obj = decode(line)
            kind, key, data = obj["type"], obj["metric"], obj["data"]
            require(type(key) is str and key and type(data) is dict and kind in {"Metric", "Point"})
            if key not in POINTS:
                continue  # e.g. http_req_sending, iterations
            if kind == "Metric":
                require(key not in metrics and data["name"] == key and data["type"] == POINTS[key])
                metrics.add(key)
                continue
            require(key in metrics and len(points[key]) < n)
            val, stamp, tags = data["value"], data["time"], data["tags"]
            require(type(val) in (int, float) and math.isfinite(val))
            require(val in (0, 1) if key == FAILED else 0 <= val <= MAX_MS)
            require(
                type(stamp) is str
                and re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
                    stamp,
                )
            )
            datetime.fromisoformat(
                re.sub(
                    r"\.([0-9]{1,9})",
                    lambda m: "." + (m[1] + "000000")[:6],
                    stamp.replace("Z", "+00:00"),
                )
            )
            require(type(tags) is dict and all(type(v) is str for v in tags.values()))
            identity = (stamp, tuple(sorted(tags.items())))
            require(identity not in points[key])
            points[key][identity] = val
    require(len(points[DURATION]) == n and points[DURATION].keys() == points[FAILED].keys())
    return list(points[DURATION].values()), int(sum(points[FAILED].values()))


def percentile(values, rank, engine):
    # values are sorted. HRG: nearest rank. k6 TrendSink.P: linear interpolation.
    if engine == "hrg":
        return values[(rank * len(values) - 1) // 100]
    i = rank / 100 * (len(values) - 1)
    a = math.floor(i)
    return values[a] + (values[math.ceil(i)] - values[a]) * (i - a)


def verdict(policy, values, bad):
    require(len(values) == policy.count and 0 <= bad <= policy.count)
    metrics = {
        "p(95)": percentile(values, 95, policy.engine),
        "p(99)": percentile(values, 99, policy.engine),
        "rate": bad / policy.count,
    }
    reasons = [r.label() for r in policy.rules if r.fails(metrics[r.metric])]
    if policy.minimum is not None and 100 * (policy.count - bad) < policy.minimum * policy.count:
        reasons.append(f"min-pct {policy.minimum}")
    return {
        "decision": "BLOCK" if reasons else "PASS",
        "violated": reasons,
        "count": policy.count,
        "failures": bad,
        "p95_ms": metrics["p(95)"],
        "p99_ms": metrics["p(99)"],
    }


def pair(before, after, values, bad, late=False):
    # A synthetic sample-count change uses prefixes of the same ordered stream.
    # The first `bad` responses fail, or the last ones when `late`. For measured k6 data the two counts are equal.
    def run(p):
        failed = max(0, bad - (len(values) - p.count)) if late else min(bad, p.count)
        return verdict(p, sorted(values[: p.count]), failed)

    old, new = run(before), run(after)
    flip = {("BLOCK", "PASS"): "NEWLY_ACCEPTED", ("PASS", "BLOCK"): "NEWLY_BLOCKED"}
    isolated = []
    # Re-test with one base condition at a time. Keep every other PR setting.
    if old["decision"] == "BLOCK" and new["decision"] == "PASS":
        for r in before.rules:
            other = tuple(t for t in after.rules if t.metric != r.metric)
            if run(replace(after, rules=other + (r,)))["decision"] == "BLOCK":
                isolated.append(r.label())
        if before.minimum is not None and run(replace(after, minimum=before.minimum))["decision"] == "BLOCK":
            isolated.append(f"min-pct {before.minimum}")
        if before.count != after.count and run(replace(after, count=before.count))["decision"] == "BLOCK":
            isolated.append(f"samples {before.count}")
    return {
        "single_restorations_that_block_this_example": isolated,
        "change": flip.get((old["decision"], new["decision"]), "SAME_DECISION"),
        "base": old,
        "proposed": new,
    }


def synthetic(before, after):
    """Find concrete, verified examples. No proof of equivalence on a miss."""
    yield from ordered(before, after, late=False)
    # The shorter of two prefixes holds the most adverse samples when they come first, and the fewest when they come last.
    if before.count != after.count:
        yield from ordered(before, after, late=True)


def ordered(before, after, late):
    """Sequences with the slow or failed samples together, at the start or at the end."""
    n = max(before.count, after.count)

    def place(slow, fast):
        return fast + slow if late else slow + fast

    policies = (before, after)
    # Look on both sides of each budget boundary using one group of slow responses.
    counts = {1, n}
    errors = {0, 1, n}
    for p in policies:
        if p.minimum is not None:
            errors.add((100 - p.minimum) * p.count // 100 + 1)
        for r in p.rules:
            if r.metric == "rate":
                edge = math.floor(p.count * r.cap)
                errors.update((edge, edge + 1))
            else:
                rank = 95 if r.metric == "p(95)" else 99
                start = (rank * p.count - 1) // 100 if p.engine == "hrg" else math.ceil(rank / 100 * (p.count - 1))
                counts.update((p.count - start, p.count - start + 1))
    for slow in sorted(k for k in counts if k <= n):
        for fast in (100, 0):
            candidates = set()
            for p in policies:
                unit = sorted(place([1] * slow, [0] * (n - slow))[: p.count])
                for r in p.rules:
                    if r.metric == "rate":
                        continue
                    weight = percentile(unit, 95 if r.metric == "p(95)" else 99, p.engine)
                    if weight > 0 and r.cap >= fast:
                        at = fast + (r.cap - fast) / weight
                        candidates.update((math.floor(at) + 1, at, at + 0.001, at - 0.001))
            for high in sorted(
                (x for x in candidates if fast < x <= MAX_MS),
                key=lambda x: (not float(x).is_integer(), x),
            ):
                rest = [f"{n - slow} × {fast} ms"] if slow < n else []
                label = ", ".join(place([f"{slow} × {high:.12g} ms"], rest))
                yield place([high] * slow, [fast] * (n - slow)), 0, late, label
    for bad in sorted(k for k in errors if 0 < k <= n):
        for ms in (100, 0):
            yield [ms] * n, bad, late, f"{n} × {ms} ms, {'last' if late else 'first'} {bad} failed"


class Canned:
    """A connection that answers with bytes from memory. It never opens a socket."""

    def __init__(self, status, headers, body):
        head = f"HTTP/1.1 {status} Synthetic\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.raw = f"{head}\r\n{body}".encode("ascii")

    def request(self, *_, **__):
        pass

    def makefile(self, _):
        return io.BytesIO(self.raw)

    def getresponse(self):
        response = HTTPResponse(self)
        response.begin()
        return response

    def close(self):
        pass


def outcome(checks, response):
    """What the live check calls this response."""
    from http_release_gate.cli import probe
    from http_release_gate.request import Request

    statuses, media, header, key = (checks[name] for name in CHECKS)
    request = Request(expected_statuses=statuses, content_type=media, required_header=header)
    return probe(0, "/", key, request=request, connection=Canned(*response))


def near_misses(strict, loose, setting):
    """Responses with all that `loose` wants, and all that `strict` wants but for one setting."""
    wants = [loose, {**strict, setting: loose[setting]}]
    old, new = strict["expect-status"], loose["expect-status"]
    # Another status is the miss itself. For another setting, take a status that suits both where there is one.
    statuses = set(new) - set(old) if setting == "expect-status" else set(new) & set(old) or set(new)
    headers = {w["require-header"]: "synthetic" for w in wants if w["require-header"]}
    media = next((w["expect-content-type"] for w in wants if w["expect-content-type"]), None)
    if media is None and setting == "expect-content-type":
        media = "text/plain" if strict[setting] != "text/plain" else "text/html"
    if media:
        headers = {k: v for k, v in headers.items() if k.lower() != "content-type"} | {"Content-Type": media}
    body = {}
    for key in (w["require-key"] for w in wants if w["require-key"]):
        node = body
        for part in key.split("."):
            node = node.setdefault(part, {})
    # A status without a body would miss a required key too, so it comes last.
    for status in sorted(statuses, key=lambda code: (code < 200 or code in (204, 304), code)):
        yield status, headers, json.dumps(body)


def response_examples(before, after):
    """One verified response for each check that differs and direction. Every request gets that response."""

    def run(policy, response):
        result = outcome(policy.checks, response)
        # At 0 ms no latency limit adds a reason of its own.
        return {"outcome": result} | verdict(policy, [0] * policy.count, 0 if result == "ok" else policy.count)

    for setting in CHECKS:
        if before.checks[setting] == after.checks[setting]:
            continue
        for change, strict, loose in (("NEWLY_ACCEPTED", before, after), ("NEWLY_BLOCKED", after, before)):
            for response in near_misses(strict.checks, loose.checks, setting):
                if run(strict, response)["decision"] == "PASS" or run(loose, response)["decision"] == "BLOCK":
                    continue
                restored = [
                    name
                    for name in CHECKS
                    if change == "NEWLY_ACCEPTED"
                    and run(replace(after, checks={**after.checks, name: before.checks[name]}), response)["decision"]
                    == "BLOCK"
                ]
                yield {
                    "check": setting,
                    "status": response[0],
                    "single_restorations_that_block_this_example": restored,
                    "change": change,
                    "base": run(before, response),
                    "proposed": run(after, response),
                }
                break


def review(before, after, evidence=None):
    require(before.engine == after.engine)
    results = {"engine": before.engine, "examples": {}}
    if evidence is not None:
        require(before.engine == "k6" and before.count == after.count)
        results["observed"] = pair(before, after, *observations(evidence, before.count))
    for values, bad, late, label in synthetic(before, after):
        row = pair(before, after, values, bad, late)
        change = row["change"]
        if change != "SAME_DECISION" and change not in results["examples"]:
            row["sequence"] = label
            row["runs"] = [[value, len(list(items))] for value, items in groupby(values)]
            n = len(values)
            row["failed_prefix"] = 0 if late and bad < n else bad
            row["failed_ranges"] = [[n - bad + 1, n] if late else [1, bad]] if bad else []
            results["examples"][change] = row
            if len(results["examples"]) == 2:
                break
    responses = list(response_examples(before, after)) if before.checks else []
    if responses:
        results["response_examples"] = responses
    flag = (
        "NEWLY_ACCEPTED" in results["examples"]
        or results.get("observed", {}).get("change") == "NEWLY_ACCEPTED"
        or any(row["change"] == "NEWLY_ACCEPTED" for row in responses)
    )
    results["review"] = "REVIEW" if flag else "NO_RELAXATION_FOUND"
    return results


def show(record):
    for key in ("base", "proposed"):
        row = record[key]
        why = ", ".join(row["violated"]) or "none"
        if "outcome" in row:
            why += f" | response: {row['outcome']}"
        print(
            f"  {key:8} {row['decision']:5} | {row['failures']}/{row['count']} failures | "
            f"p95 {row['p95_ms']:.6g} ms | p99 {row['p99_ms']:.6g} ms | violated: {why}"
        )

    for setting in record["single_restorations_that_block_this_example"]:
        print(f"  Restore only {setting} → BLOCK for this example.")


INVALID = (ValueError, TypeError, OSError, KeyError, IndexError, OverflowError, RecursionError)


def evaluate(argv):
    """Return a release decision only for actual evidence and a nonempty policy."""
    p = argparse.ArgumentParser(prog="http-release-gate evaluate", description=__doc__, allow_abbrev=False)
    p.description = "Apply one static k6 threshold policy to recorded measurements."
    p.add_argument("policy", type=Path)
    p.add_argument("--count", type=int, required=True)
    p.add_argument("--evidence", type=Path, required=True)
    p.add_argument("--junit", type=Path, help="Create a new JUnit XML report")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        policy = k6(read_config(args.policy), args.count)
        require(policy.rules)
        values, bad = observations(args.evidence, args.count)
        result = verdict(policy, sorted(values), bad)
        blocked = result["decision"] == "BLOCK"
        result["failure_rate"] = bad / policy.count
        if args.junit:
            suite = ET.Element("testsuite", name="k6", tests="1", failures=str(int(blocked)))
            case = ET.SubElement(suite, "testcase", name="Recorded HTTP thresholds")
            if blocked:
                ET.SubElement(case, "failure", message=", ".join(result["violated"]))
            with args.junit.open("xb") as output:
                ET.ElementTree(suite).write(output, encoding="utf-8", xml_declaration=True)
    except INVALID:
        p.error("invalid policy, incomplete evidence or unavailable JUnit destination")
    if args.json:
        print(json.dumps(result, allow_nan=False))
    else:
        print(
            result["decision"],
            "|",
            policy.count,
            "recorded requests |",
            bad,
            "failures | violated:",
            ", ".join(result["violated"]) or "none",
        )
    return int(blocked)


def main(argv=None):
    p = argparse.ArgumentParser(prog="http-release-gate review", description=__doc__, allow_abbrev=False)
    p.add_argument("mode", choices=["demo", "k6", "gate"])
    p.add_argument("policies", nargs="*", type=Path)
    p.add_argument("--count", type=int, help="Expected k6 HTTP sample count (1..10000)")
    p.add_argument("--evidence", type=Path, help="k6 granular JSON output, one complete run")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        if args.mode == "demo":
            require(not args.policies and args.evidence is None and args.count is None)
            old = k6({"thresholds": {DURATION: ["p(95)<=250", "p(99)<=400"], FAILED: ["rate<0.05"]}}, 20)
            new = k6({"thresholds": {DURATION: ["p(95)<=200"], FAILED: ["rate<0.05"]}}, 20)
        elif len(args.policies) != 2:
            p.error("supply base and proposed policy files")
        elif args.mode == "gate":
            require(args.evidence is None and args.count is None)
            old, new = native_pair(*args.policies)
        else:
            old, new = [k6(read_config(file), args.count) for file in args.policies]
        result = review(old, new, args.evidence)
    except ImportError:
        p.error("gate mode needs the HTTP Release Gate package with YAML support")
    except INVALID:
        p.error("unsupported policy or invalid/incomplete evidence; review manually (see README)")
    if args.json:
        print(json.dumps(result, allow_nan=False, indent=2))
    else:
        print(result["review"] + " | " + result["engine"] + " | policy review only")
        if "observed" in result:
            print("Recorded data | " + result["observed"]["change"])
            show(result["observed"])
        for change, row in result["examples"].items():
            print("Synthetic example | " + change + " | " + row["sequence"])
            show(row)
        for row in result.get("response_examples", []):
            print(
                f"Synthetic response | {row['change']} | {row['check']} | every request gets the same HTTP {row['status']}"
            )
            show(row)
        print("A bounded search can miss cases. Keep your actual test and deployment checks.")
    return int(result["review"] == "REVIEW")


if __name__ == "__main__":
    sys.exit(main())
