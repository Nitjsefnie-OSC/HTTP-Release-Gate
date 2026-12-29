"""Compare two release policies offline and show examples of changed decisions."""

import argparse
import hashlib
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
MAX_EVIDENCE = 32 * 1024**2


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


# One for all lines: `json.loads` would build a new one for each.
DECODER = json.JSONDecoder(object_pairs_hook=unique, parse_constant=reject, parse_float=number)


def decode(raw):
    v = DECODER.decode(raw.decode("utf-8"))
    require(type(v) is dict)
    return v


def read_config(path):
    with open(path, "rb") as f:
        raw = f.read(65537)
    require(len(raw) <= 65536)
    return decode(raw)


class Mismatch(ValueError):
    pass


def read_manifest(path, check, count):
    """What a trusted job says about one evidence file. It detects a mix-up and authenticates nothing by itself."""
    with open(path, "rb") as f:
        raw = f.read(4097)
    require(len(raw) <= 4096)
    m = decode(raw)
    require(set(m) == {"version", "check", "count", "sha256"})
    require(type(m["version"]) is int and m["version"] == 1 and type(m["count"]) is int)
    require(type(m["check"]) is str and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", m["check"]))
    require(type(m["sha256"]) is str and re.fullmatch(r"[0-9a-f]{64}", m["sha256"]))
    if (m["check"], m["count"]) != (check, count):
        raise Mismatch
    return m


@dataclass(frozen=True)
class Rule:
    metric: str
    op: str
    cap: float
    group: int | None = None  # its place among the groups of the run, None for all requests

    def fails(self, x):
        return x > self.cap if self.op == "<=" else x >= self.cap

    def label(self):
        where = "" if self.group is None else f"group {self.group}: "
        return f"{where}{self.metric}{self.op}{self.cap:.13g}" + ("" if self.metric == "rate" else " ms")


@dataclass(frozen=True)
class Policy:
    engine: str
    count: int
    rules: tuple
    minimum: int | None = None
    checks: dict | None = None
    groups: tuple = ()  # the number of requests of each group


# The response checks of a native policy: the setting, and what a policy without it wants.
CHECKS = {"expect-status": (200,), "expect-content-type": None, "require-header": None, "require-key": None}


NAME = r"[A-Za-z0-9._-]{1,64}"


def named_groups(options, count):
    """The groups of --group NAME=COUNT, in the order given. A report has their numbers, never a name."""
    groups = {}
    for option in options or ():
        match = re.fullmatch(rf"({NAME})=([0-9]{{1,5}})", option)
        require(match and match[1] not in groups and int(match[2]) > 0)
        groups[match[1]] = int(match[2])
    require(len(groups) <= 10 and (not groups or sum(groups.values()) <= count))
    return groups


def k6(config, count, groups=None):
    """A whitelist of static thresholds, for all requests or one group. Do not guess the effective JS options."""
    groups = groups or {}
    require(type(count) is int and 1 <= count <= 10000)
    require(set(config) == {"thresholds"})
    ts = config["thresholds"]
    require(type(ts) is dict)
    rules = {}
    for selector, items in ts.items():
        match = re.fullmatch(rf"({'|'.join(POINTS)})(?:\{{name:({NAME})\}})?", selector)
        require(match and (match[2] is None or match[2] in groups))
        key, group = match[1], None if match[2] is None else list(groups).index(match[2]) + 1
        require(type(items) is list and 1 <= len(items) <= 2)
        for expr in items:
            require(type(expr) is str and len(expr) <= 64)
            match = re.fullmatch(r"(p\(95\)|p\(99\)|rate)\s*(<=|<)\s*([0-9]{1,7}(?:\.[0-9]{1,6})?)", expr.strip())
            require(match)
            metric, op, token = match.groups()
            require((metric == "rate") == (key == FAILED) and (metric, group) not in rules)
            cap = float(token)
            require(0 <= cap <= (1 if metric == "rate" else MAX_MS))
            require(cap > 0 or op == "<=")
            rules[metric, group] = Rule(metric, op, cap, group)
    return Policy("k6", count, tuple(rules.values()), groups=tuple(groups.values()))


def load_native(path):
    """The port, the endpoints and their policies. Every endpoint has to be in the supported subset."""
    # Use the native YAML parser, then narrow the scope to GETs with the response checks in CHECKS.
    from http_release_gate.suite import parse_policy, read_yaml

    data = read_yaml(str(path))
    port, endpoints = parse_policy(data)
    policies = []
    for row, ep in zip(data["endpoints"], endpoints):
        require(
            set(row)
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
        rules = () if ep.budget is None else (Rule("p(95)", "<=", ep.budget),)
        if ep.max_p99_ms is not None:
            rules += (Rule("p(99)", "<=", ep.max_p99_ms),)
        if ep.max_error_bps is not None:
            rules += (Rule("rate", "<=", ep.max_error_bps / 10000),)
        minimum = ep.minimum if ep.max_error_bps is None else None
        checks = dict(zip(CHECKS, (ep.expected_statuses, ep.content_type, ep.required_header, ep.key)))
        policies.append(Policy("hrg", ep.samples, rules, minimum, checks))
    return port, endpoints, policies


def same_form(before, after):
    # Express both success limits as rates when switching between budget formats.
    def rate_policy(p):
        if p.minimum is None:
            return p
        rule = Rule("rate", "<=", (100 - p.minimum) / 100)
        return replace(p, rules=p.rules + (rule,), minimum=None)

    if before.minimum is None or after.minimum is None:
        return rate_policy(before), rate_policy(after)
    return before, after


def native_suite(base, head):
    """Match the endpoints of two files: each one's position and name, and its two policies when both files have it."""
    (port, old, before), (other, new, after) = load_native(base), load_native(head)
    routes = [[ep.route for ep in side] for side in (old, new)]
    # Two files with one endpoint each are about that endpoint, so another route is no removal here.
    require(port == other and (len(old) + len(new) > 2 or routes[0] == routes[1]))

    def index(side):
        # The route is the identity. Where a file has it more than once, the name tells the entries apart.
        repeated = {ep.route for ep in side if any(r.count(ep.route) > 1 for r in routes)}
        found = {(ep.route, ep.name if ep.route in repeated else None): i for i, ep in enumerate(side)}
        require(len(found) == len(side))
        return found

    a, b, matches = index(old), index(new), []
    for key in [*a, *(key for key in b if key not in a)]:
        i, j = a.get(key), b.get(key)
        entry = {"base": None if i is None else i + 1, "proposed": None if j is None else j + 1}
        name = new[j].name if i is None else old[i].name
        if name is not None:
            entry["name"] = name
        if i is None or j is None:
            matches.append((entry, None))
        else:
            require(old[i].timeout == new[j].timeout)
            matches.append((entry, same_form(before[i], after[j])))
    return matches


def verified(f, manifest):
    """The whole file from memory, once its bytes match. The bytes that are parsed are the bytes that were hashed."""
    raw = f.read(MAX_EVIDENCE + 1)
    require(len(raw) <= MAX_EVIDENCE)
    if hashlib.sha256(raw).hexdigest() != manifest["sha256"]:
        raise Mismatch
    return io.BytesIO(raw)


def observations(path, n, manifest=None, groups=None):
    """Consume a bounded set of matching k6 HTTP points. Never print raw evidence.

    Returns the durations and the number of failures: of all requests, then the same for each of `groups`.
    """
    metrics, points = set(), {key: {} for key in POINTS}
    size, known = 0, {}
    with open(path, "rb") as f:
        if manifest is not None:
            f = verified(f, manifest)
        while True:
            line = f.readline(65537)
            if not line:
                break
            size += len(line)
            require(len(line) <= 65536 and size <= MAX_EVIDENCE)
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
            # Most points of a run have the same tags: keep each distinct set once.
            labels = tuple(sorted(tags.items()))
            identity = (stamp, known.setdefault(labels, labels))
            require(identity not in points[key])
            points[key][identity] = val
    require(len(points[DURATION]) == n and points[DURATION].keys() == points[FAILED].keys())
    parts = []
    for name, expected in (groups or {}).items():
        members = [identity for identity in points[DURATION] if ("name", name) in identity[1]]
        require(len(members) == expected)
        parts.append(([points[DURATION][i] for i in members], int(sum(points[FAILED][i] for i in members))))
    return list(points[DURATION].values()), int(sum(points[FAILED].values())), parts


def percentile(values, rank, engine):
    # values are sorted. HRG: nearest rank. k6 TrendSink.P: linear interpolation.
    if engine == "hrg":
        return values[(rank * len(values) - 1) // 100]
    i = rank / 100 * (len(values) - 1)
    a = math.floor(i)
    return values[a] + (values[math.ceil(i)] - values[a]) * (i - a)


def statistics(policy, values, bad):
    return {
        "p(95)": percentile(values, 95, policy.engine),
        "p(99)": percentile(values, 99, policy.engine),
        "rate": bad / len(values),
    }


def verdict(policy, values, bad, groups=()):
    """`values` are sorted. `groups` has the values and the failures of each group, which `values` and `bad` include."""
    require(len(values) == policy.count and 0 <= bad <= policy.count)
    require(tuple(len(part) for part, _ in groups) == policy.groups)
    metrics = {None: statistics(policy, values, bad)}
    for i, (part, failed) in enumerate(groups, 1):
        metrics[i] = statistics(policy, sorted(part), failed)
    reasons = [r.label() for r in policy.rules if r.fails(metrics[r.group][r.metric])]
    if policy.minimum is not None and 100 * (policy.count - bad) < policy.minimum * policy.count:
        reasons.append(f"min-pct {policy.minimum}")
    rows = [
        {"count": count, "failures": failed, "p95_ms": m["p(95)"], "p99_ms": m["p(99)"]}
        for m, count, failed in zip(
            metrics.values(), (policy.count, *policy.groups), (bad, *(failed for _, failed in groups))
        )
    ]
    result = {"decision": "BLOCK" if reasons else "PASS", "violated": reasons} | rows[0]
    return result | {"groups": rows[1:]} if groups else result


def pair(before, after, values, bad, late=False, groups=()):
    # A synthetic sample-count change uses prefixes of the same ordered stream.
    # The first `bad` responses fail, or the last ones when `late`. For measured k6 data the two counts are equal.
    def run(p):
        failed = max(0, bad - (len(values) - p.count)) if late else min(bad, p.count)
        return verdict(p, sorted(values[: p.count]), failed, groups)

    old, new = run(before), run(after)
    flip = {("BLOCK", "PASS"): "NEWLY_ACCEPTED", ("PASS", "BLOCK"): "NEWLY_BLOCKED"}
    isolated = []
    # Re-test with one base condition at a time. Keep every other PR setting.
    if old["decision"] == "BLOCK" and new["decision"] == "PASS":
        for r in before.rules:
            other = tuple(t for t in after.rules if (t.metric, t.group) != (r.metric, r.group))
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


def grouped(before, after):
    """Whole runs of policies with groups: the values and the number of failures of each group, then of the other requests.

    In each part the failed or slow requests come first.
    """
    sizes = (*before.groups, before.count - sum(before.groups))

    def limits(policy, group, count):
        # The search looks only at the limits. It counts the requests of this group alone.
        return Policy("k6", count, tuple(r for r in policy.rules if r.group == group))

    for i, size in enumerate(sizes[:-1]):
        for values, bad, _, _ in ordered(limits(before, i + 1, size), limits(after, i + 1, size), late=False):
            for ms in (100, 0):
                yield [(values, bad) if j == i else ([ms] * n, 0) for j, n in enumerate(sizes)]
    every = [(i, k) for i, n in enumerate(sizes) for k in range(n)]
    # Limits of all requests: fill the parts one after the other from each in turn, then all of them evenly.
    orders = [every[start:] + every[:start] for start in (every.index((i, 0)) for i, n in enumerate(sizes) if n)]
    orders.append(sorted(every, key=lambda place: (place[1], place[0])))
    for values, bad, _, _ in ordered(limits(before, None, before.count), limits(after, None, before.count), late=False):
        for order in orders:
            parts = [[] for _ in sizes]
            for (i, _), value in zip(order, values):
                parts[i].append(value)
            failed = [i for i, _ in order[:bad]]
            yield [(part, failed.count(i)) for i, part in enumerate(parts)]


def group_examples(before, after):
    """At most one example for each direction, as `examples` has them. The requests are in the order of the groups."""
    found = {}
    for parts in grouped(before, after):
        values = [value for part, _ in parts for value in part]
        row = pair(before, after, values, sum(bad for _, bad in parts), groups=parts[:-1])
        if row["change"] == "SAME_DECISION" or row["change"] in found:
            continue
        labels, ranges, start = [], [], 1
        for i, (part, bad) in enumerate(parts, 1):
            if part:
                runs = ", ".join(f"{len(list(items))} × {value:.12g} ms" for value, items in groupby(part))
                where = "others" if i == len(parts) else f"group {i}"
                labels.append(f"{where}: {runs}" + (f", first {bad} failed" if bad else ""))
            if bad:
                ranges.append([start, start + bad - 1])
            start += len(part)
        row["sequence"] = "; ".join(labels)
        row["runs"] = [[value, len(list(items))] for value, items in groupby(values)]
        row["failed_prefix"] = ranges[0][1] if ranges and ranges[0][0] == 1 else 0
        row["failed_ranges"] = ranges
        found[row["change"]] = row
        if len(found) == 2:
            break
    return found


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


def review(before, after, evidence=None, manifest=None, groups=None):
    require(before.engine == after.engine and before.groups == after.groups)
    results = {"engine": before.engine, "examples": {}}
    if evidence is not None:
        require(before.engine == "k6" and before.count == after.count)
        if manifest is not None:
            results["check"] = manifest["check"]
        values, bad, parts = observations(evidence, before.count, manifest, groups)
        results["observed"] = pair(before, after, values, bad, groups=parts)
    if before.groups:
        results["examples"] = group_examples(before, after)
    for values, bad, late, label in () if before.groups else synthetic(before, after):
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


def review_suite(matches):
    """Review each endpoint by itself. The proposed policy accepts anything at one that it no longer checks."""
    if len(matches) == 1:
        return review(*matches[0][1])
    endpoints = []
    for entry, policies in matches:
        if policies is None:
            result = {"match": "ADDED"} if entry["base"] is None else {"match": "REMOVED", "review": "REVIEW"}
        else:
            result = {"match": "MATCHED"} | review(*policies)
            del result["engine"]
        endpoints.append(entry | result)
    flag = any(row.get("review") == "REVIEW" for row in endpoints)
    return {"engine": "hrg", "endpoints": endpoints, "review": "REVIEW" if flag else "NO_RELAXATION_FOUND"}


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

    for i, row in enumerate(record["base"].get("groups", []), 1):
        print(f"  group {i}: {row['failures']}/{row['count']} failures | p95 {row['p95_ms']:.6g} ms | p99 {row['p99_ms']:.6g} ms")
    for setting in record["single_restorations_that_block_this_example"]:
        print(f"  Restore only {setting} → BLOCK for this example.")


def show_result(result):
    if "observed" in result:
        check = f" | {result['check']}" if "check" in result else ""
        print("Recorded data | " + result["observed"]["change"] + check)
        show(result["observed"])
    for change, row in result["examples"].items():
        print("Synthetic example | " + change + " | " + row["sequence"])
        show(row)
    for row in result.get("response_examples", []):
        print(
            f"Synthetic response | {row['change']} | {row['check']} | every request gets the same HTTP {row['status']}"
        )
        show(row)


def endpoint_title(row, name):
    if row["base"] is None:
        return f"Endpoint {row['proposed']}{name} of the proposed policy"
    moved = "" if row["proposed"] in (None, row["base"]) else f", {row['proposed']} of the proposed one"
    return f"Endpoint {row['base']}{name} of the base policy{moved}"


def show_endpoint(row):
    title = "\n" + endpoint_title(row, f" ({row['name']})" if "name" in row else "")
    if row["match"] == "ADDED":
        print(f"{title} | ADDED | nothing to compare it with")
    elif row["match"] == "REMOVED":
        print(f"{title} | REMOVED | the proposed policy does not check it")
    else:
        print(f"{title} | {row['review']}")
        show_result(row)


def code(text):
    return "`" + text.replace("`", "'") + "`"


def markdown_cases(result):
    """One table with the recorded run and the made-up cases, each in rows of its own, and what a restoration does."""
    from http_release_gate.report import markdown_table

    cases = [("Recorded run", "", result["observed"])] if "observed" in result else []
    cases += [("Synthetic example", f" ({row['sequence']})", row) for row in result["examples"].values()]
    cases += [
        ("Synthetic response", f" ({row['check']}, HTTP {row['status']} for every request)", row)
        for row in result.get("response_examples", [])
    ]
    rows, restored = [], []
    for kind, detail, record in cases:
        label = f"**{kind}**: {record['change'].replace('_', ' ').lower()}{detail}"
        for key in ("base", "proposed"):
            row = record[key]
            why = ", ".join(row["violated"]) or "none"
            if "outcome" in row:
                why += f" (response: {row['outcome']})"
            failures = f"{row['failures']}/{row['count']}"
            times = [f"{row[name]:.6g} ms" for name in ("p95_ms", "p99_ms")]
            rows.append([label if key == "base" else "", key, row["decision"], failures, *times, why])
        for i, row in enumerate(record["base"].get("groups", []), 1):
            times = [f"{row[name]:.6g} ms" for name in ("p95_ms", "p99_ms")]
            rows.append(["", f"group {i}", "", f"{row['failures']}/{row['count']}", *times, ""])
        if record["change"] == "NEWLY_ACCEPTED":
            settings = record["single_restorations_that_block_this_example"]
            what = " or only ".join(map(code, settings))
            restored.append(
                f"- {kind}{detail}: "
                + (f"restoring only {what} blocks it." if what else "no single setting blocks it.")
            )
    if not rows:
        return []
    table = markdown_table(["Case", "Policy", "Decision", "Failures", "p95", "p99", "Violated"], rows)
    return [table, "\n".join(restored)] if restored else [table]


def markdown(result):
    """A summary for a CI job page. The only text from a file is an endpoint's name, a limit and the name of a check."""
    found = result["review"] == "REVIEW"
    parts = [
        "### Policy review: " + ("REVIEW" if found else "no relaxation found"),
        "The proposed policy accepts something that the base policy blocks."
        if found
        else "The bounded search found nothing that only the proposed policy accepts.",
    ]
    if "check" in result:
        parts.append(f"The recorded run is the one of the check {code(result['check'])}.")
    elif "observed" not in result:
        parts.append("No recorded run was compared. Every case here is made up.")
    if "endpoints" in result:
        others = []
        for row in result["endpoints"]:
            title = endpoint_title(row, " " + code(row["name"]) if "name" in row else "")
            if row["match"] == "ADDED":
                others.append(f"- {title}: added, nothing to compare it with.")
            elif row["match"] == "REMOVED":
                parts += [f"#### {title}", "Removed: the proposed policy does not check it."]
            elif row["review"] == "REVIEW":
                parts += [f"#### {title}", *markdown_cases(row)]
            else:
                others.append(f"- {title}: no relaxation found.")
        if others:
            parts += ["#### Other endpoints", "\n".join(others)]
    else:
        parts += markdown_cases(result)
    parts.append("A bounded search can miss cases. This summary never approves a deployment.")
    return "\n\n".join(parts)


def case(row):
    return {
        "change": row["change"],
        "base": {"groups": []} | row["base"],
        "proposed": {"groups": []} | row["proposed"],
        "restorations": row["single_restorations_that_block_this_example"],
    }


def finding(row):
    """One endpoint of the versioned report. Every field is always there."""
    recorded = {"check": row.get("check")} | case(row["observed"]) if "observed" in row else None
    synthetic = [
        {
            "kind": "sequence",
            "runs": [{"latency_ms": value, "requests": count} for value, count in example["runs"]],
            "failed_ranges": [{"first": first, "last": last} for first, last in example["failed_ranges"]],
        }
        | case(example)
        for example in row.get("examples", {}).values()
    ]
    synthetic += [
        {"kind": "response", "setting": example["check"], "status": example["status"]} | case(example)
        for example in row.get("response_examples", [])
    ]
    return {
        "match": row["match"],
        "base_position": row["base"],
        "proposed_position": row["proposed"],
        "name": row.get("name"),
        "review": row.get("review"),
        "recorded": recorded,
        "synthetic": synthetic,
    }


def versioned(result, entry):
    """The report that docs/policy-review-v1.schema.json describes. `entry` places a pair without a list of endpoints."""
    return {
        "schema_version": 1,
        "engine": result["engine"],
        "review": result["review"],
        "authorizes_deployment": False,
        "findings": [
            finding(row) for row in result.get("endpoints") or [{"match": "MATCHED"} | entry | result]
        ],
    }


MISMATCH = "the evidence, the check or the count does not match the manifest; no rule was applied"
INVALID = (ValueError, TypeError, OSError, KeyError, IndexError, OverflowError, RecursionError)


def manifest_options(parser):
    parser.add_argument(
        "--manifest", type=Path, help="JSON manifest of the evidence, from a trusted job (needs --check)"
    )
    parser.add_argument("--check", metavar="ID", help="The check that the manifest has to name")


def group_option(parser):
    parser.add_argument(
        "--group",
        action="append",
        metavar="NAME=COUNT",
        help="A group that a threshold selects by its tag, such as http_req_duration{name:NAME}, and its number of "
        "requests (repeatable)",
    )


def expected_manifest(args):
    require((args.manifest is None) == (args.check is None))
    if args.manifest is None:
        return None
    require(args.evidence is not None)
    return read_manifest(args.manifest, args.check, args.count)


def evaluate(argv):
    """Return a release decision only for actual evidence and a nonempty policy."""
    p = argparse.ArgumentParser(prog="http-release-gate evaluate", description=__doc__, allow_abbrev=False)
    p.description = "Apply one static k6 threshold policy to recorded measurements."
    p.add_argument("policy", type=Path)
    p.add_argument("--count", type=int, required=True)
    p.add_argument("--evidence", type=Path, required=True)
    group_option(p)
    manifest_options(p)
    p.add_argument("--junit", type=Path, help="Create a new JUnit XML report")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        groups = named_groups(args.group, args.count)
        policy = k6(read_config(args.policy), args.count, groups)
        require(policy.rules)
        manifest = expected_manifest(args)
        values, bad, parts = observations(args.evidence, args.count, manifest, groups)
        result = verdict(policy, sorted(values), bad, parts)
        blocked = result["decision"] == "BLOCK"
        result["failure_rate"] = bad / policy.count
        if manifest is not None:
            result["check"] = manifest["check"]
        if args.junit:
            suite = ET.Element("testsuite", name="k6", tests="1", failures=str(int(blocked)))
            case = ET.SubElement(suite, "testcase", name="Recorded HTTP thresholds")
            if blocked:
                ET.SubElement(case, "failure", message=", ".join(result["violated"]))
            with args.junit.open("xb") as output:
                ET.ElementTree(suite).write(output, encoding="utf-8", xml_declaration=True)
    except Mismatch:
        p.error(MISMATCH)
    except INVALID:
        p.error("invalid policy or manifest, incomplete evidence or unavailable JUnit destination")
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
    group_option(p)
    manifest_options(p)
    output = p.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--markdown", action="store_true", help="Print a summary for a CI job page")
    output.add_argument("--format", choices=["json-v1"], help="Print the versioned JSON report")
    args = p.parse_args(argv)
    entry = {"base": 1, "proposed": 1}
    try:
        manifest = expected_manifest(args)
        require(args.mode == "k6" or not args.group)
        groups = None
        if args.mode == "demo":
            require(not args.policies and args.evidence is None and args.count is None)
            old = k6({"thresholds": {DURATION: ["p(95)<=250", "p(99)<=400"], FAILED: ["rate<0.05"]}}, 20)
            new = k6({"thresholds": {DURATION: ["p(95)<=200"], FAILED: ["rate<0.05"]}}, 20)
        elif len(args.policies) != 2:
            p.error("supply base and proposed policy files")
        elif args.mode == "gate":
            require(args.evidence is None and args.count is None)
            matches = native_suite(*args.policies)
            entry, result = matches[0][0], review_suite(matches)
        else:
            groups = named_groups(args.group, args.count)
            old, new = [k6(read_config(file), args.count, groups) for file in args.policies]
        if args.mode != "gate":
            result = review(old, new, args.evidence, manifest, groups)
    except ImportError:
        p.error("gate mode needs the HTTP Release Gate package with YAML support")
    except Mismatch:
        p.error(MISMATCH)
    except INVALID:
        p.error("unsupported policy, invalid manifest or invalid/incomplete evidence; review manually (see README)")
    if args.json:
        print(json.dumps(result, allow_nan=False, indent=2))
    elif args.format:
        print(json.dumps(versioned(result, entry), allow_nan=False, indent=2))
    elif args.markdown:
        print(markdown(result))
    else:
        print(result["review"] + " | " + result["engine"] + " | policy review only")
        if "endpoints" in result:
            for row in result["endpoints"]:
                show_endpoint(row)
            print()
        else:
            show_result(result)
        print("A bounded search can miss cases. Keep your actual test and deployment checks.")
    return int(result["review"] == "REVIEW")


if __name__ == "__main__":
    sys.exit(main())
