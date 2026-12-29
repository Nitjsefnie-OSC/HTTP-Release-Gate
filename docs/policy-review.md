# Would the new policy let a blocked build pass?

A checkout team lowers its p95 limit from 250 ms to 200 ms. The same edit drops the p99 limit of 400 ms. Which requests can slip through? Try the built-in example offline with Python 3.10+.

```sh
python -m pip install http-release-gate==1.1.0
http-release-gate review demo
```

The demo deliberately exits **1**. One slow response at 471 ms alongside 19 at 100 ms produces a k6 p95 of 118.55 ms and p99 of 400.51 ms. Only the old policy blocks it. A second example with two responses at 201 ms and 18 at 100 ms goes the other way. The policy became stricter in one respect and weaker in another.

## Replay the same measurements

Run these commands separately from the repository root. The [fixture](../examples/policy-review/) contains a controlled local k6 run with one delayed checkout among 20 requests. Only the relevant metric declarations and points are retained. Tags are stripped.

```sh
d=examples/policy-review
http-release-gate review k6 "$d/main.json" "$d/pr.json" --count 20 --evidence "$d/checkout.ndjson"
```

| Policy | p95 measured | p99 measured | Failed requests | Decision |
| --- | ---: | ---: | ---: | --- |
| Original | 151.81 ms | 751.05 ms | 0/20 | BLOCK on p99 |
| Proposed | 151.81 ms | 751.05 ms | 0/20 | PASS |
| Proposed with just p99 restored | 151.81 ms | 751.05 ms | 0/20 | BLOCK on p99 |

Test that last row yourself. This review exits 0 even though both release decisions are BLOCK.

```sh
http-release-gate review k6 "$d/main.json" "$d/keep-p99.json" --count 20 --evidence "$d/checkout.ndjson"
```

Omit `--evidence` for synthetic examples alone. With `--json`, the optional `observed` field describes the supplied run. The `examples` field holds generated cases, at most one per direction. Each pair in `runs` gives a latency in milliseconds and its repetition count, in the order of the requests. Each pair in `failed_ranges` gives the first and the last request of a run of failures, counted from 1: `[[20, 20]]` when only the twentieth failed, `[]` when none did. `failed_prefix` counts only the failures at the start of the sequence, so it is 0 when the failures come last. A restoration is reported only after changing one setting back and rechecking that example. It may leave other cases uncovered.

## Choose the command for the decision

| Command | Exit 0 | Exit 1 | Exit 2 |
| --- | --- | --- | --- |
| `review` compares two policies | No relaxation found | Newly accepted recorded or synthetic case | Invalid or unsupported input |
| `evaluate` applies one policy to saved evidence | PASS | BLOCK | Invalid input or report error |

**Never use a successful review to approve a deployment.** The search tries selected boundary values, slow request counts and failure counts. It can miss cases and cannot prove equivalence. An intentional relaxation may be reasonable. Ask the reviewer to assess the concrete example, using the [reviewer checklist](#reviewer-checklist-for-an-intentional-relaxation) below. Keep the actual tests and release checks.

```sh
http-release-gate evaluate "$d/main.json" --count 20 --evidence "$d/checkout.ndjson" --json --junit result.xml
```

This example prints a JSON decision, creates a JUnit failure and exits 1. Use a fresh output path on each run. Existing files are protected. Use `pr.json` to reproduce PASS. No requests are sent by either command.

## Reviewer checklist for an intentional relaxation

Not every weakened policy is accidental. Suppose the checkout team above meant to drop the p99 limit: p95 tightens from 250 ms to 200 ms, and `p(99)<=400` is removed on purpose because a rare slow tail is now acceptable. The same synthetic fixture shows what that decision buys and what it gives up. Run each command separately from the repository root:

```sh
d=examples/policy-review
http-release-gate review k6 "$d/main.json" "$d/pr.json" --count 20 --evidence "$d/checkout.ndjson"
# exit 1: NEWLY_ACCEPTED — recorded run BLOCK under the old policy, PASS under the proposed one
http-release-gate evaluate "$d/main.json" --count 20 --evidence "$d/checkout.ndjson"
# exit 1: BLOCK, violated p(99)<=400 ms
http-release-gate evaluate "$d/pr.json" --count 20 --evidence "$d/checkout.ndjson"
# exit 0: PASS
http-release-gate review k6 "$d/main.json" "$d/keep-p99.json" --count 20 --evidence "$d/checkout.ndjson"
# exit 0: NO_RELAXATION_FOUND — restoring only p(99)<=400 makes both policies BLOCK again
```

The last command is the control: it reproduces the suggested restoration (keep the tighter p95, put the p99 limit back) and shows the recorded run blocks again. If the relaxation is intentional, that difference is the decision to approve — not a defect to fix quietly.

Before approving an intentional relaxation, ask for:

- [ ] **Use-case justification.** Why is the weaker rule acceptable now? Name the traffic, users or failure mode it stops protecting, in the PR description — "the gate was flaky" is not a justification.
- [ ] **Reproducible measurements.** The `review` output (or saved JSON) for the old and proposed policies, plus the recorded evidence it replayed, so anyone can rerun the commands above and get the same exit codes.
- [ ] **Compatibility.** What else reads this policy — other jobs, dashboards, alerts, a shared baseline? A relaxation that also changes what a downstream check enforces needs those owners in the review.
- [ ] **Explicit human approval of the rule change itself.** A named reviewer approving the weaker rule, recorded separately from approving the code that carries it.

Keep the three decisions separate. `review` compares two policies and reports whether the proposed one newly accepts a recorded or synthetic case (exit 1) or no relaxation was found in its bounded search (exit 0). `evaluate` applies one policy to saved evidence and returns PASS or BLOCK for that run. The actual deployment gate — live checks, tests and release approval — is a third thing, and neither command replaces it. In particular, **no-relaxation-found (review exit 0) is never automatic release approval**: the search can miss cases, and a policy that did not weaken can still be the wrong policy for the release.

## Use your own k6 data

Save [granular JSON](https://grafana.com/docs/k6/latest/results-output/real-time/json/) from an existing trusted run. Compare two JSON files with only a top-level `thresholds` object, like [main.json](../examples/policy-review/main.json). Use the actual effective limits. The CLI never reads JavaScript, resolves overrides or executes a load test.

- Supported global [thresholds](https://grafana.com/docs/k6/latest/using-k6/thresholds/) are `http_req_duration` with `p(95)` and/or `p(99)` in milliseconds, and `http_req_failed` with `rate` as a fraction. Use one string per statistic in an array with `<` or `<=` and a nonnegative decimal, up to six decimal places. Duration caps are at most one hour. Strict comparisons against zero are rejected. An empty thresholds object can model removal in review. Evaluation requires at least one rule.
- The reader accepts uncompressed newline-delimited Metric and Point records, up to 32 MiB total and 64 KiB per line. Policy files are limited to 64 KiB. Supply an independently known count of 1–10,000 HTTP requests, including failures. Each duration needs exactly one failure point with matching timestamp and tags. Duplicate identities, missing declarations, unmatched points and count mismatches are errors. Other metrics do not enter the decision.
- A run at these limits (10,000 samples, nine tags on each point, 29.6 MiB) was read in 0.55 s with 3 MiB of memory for the data, and evaluated in under 1 ms: median of nine trials, CPython 3.13.18 on Linux x86_64. Memory grows with the number of different tag sets, to 18 MiB when every request has its own. Repeat it from a source checkout with `python tools/benchmark_evidence.py`.
- The failure flag comes from k6, including its expected-response configuration. Duration uses k6's recorded time and interpolated percentiles. A local native gate times the work attempt and uses nearest rank. The two measurements are not interchangeable.
- One tag can select the requests of a threshold: see [thresholds for one group of requests](#thresholds-for-one-group-of-requests).
- Exclude summary exports, other tagged rules, custom metrics and dynamic thresholds. Keep the same request definitions and failure semantics across policies. Use trusted, completed artifacts. A matching count cannot authenticate a run or detect every truncation. Keep raw files private because they can contain URLs and tags.
- In CI, pin the CLI separately from the PR, read the base policy from a trusted revision and pass proposed policy data only. Preserve exit 2 as a failed job. Check the original k6 run status independently.

### Thresholds for one group of requests

A slow checkout can disappear in the p95 of all requests. This [k6 run](../examples/policy-review/groups.ndjson) has 20 fast requests of `search` and 20 of `checkout`, two of which take 500 ms. The base policy limits the checkout, the proposed one drops the selector:

```sh
http-release-gate review k6 "$d/groups-main.json" "$d/groups-pr.json" --count 40 --group checkout=20 --evidence "$d/groups.ndjson"
```

```text
REVIEW | k6 | policy review only
Recorded data | NEWLY_ACCEPTED
  base     BLOCK | 0/40 failures | p95 120.784 ms | p99 500.566 ms | violated: group 1: p(95)<=250 ms
  proposed PASS  | 0/40 failures | p95 120.784 ms | p99 500.566 ms | violated: none
  group 1: 0/20 failures | p95 500.541 ms | p99 500.575 ms
  Restore only group 1: p(95)<=250 ms → BLOCK for this example.
...
```

k6 v2.4.0 wrote the run and came to the same percentiles and verdicts.

- **Selector:** `http_req_duration{name:checkout}` and `http_req_failed{name:checkout}`, with up to 64 letters, digits, `.`, `_` and `-` as the value. Set that name in the k6 script with the [`name` tag](https://grafana.com/docs/k6/latest/using-k6/http-requests/#url-grouping). Another tag, several tags, spaces and URLs exit 2, and so do other kinds of metric. Review those by hand.
- **`--group NAME=COUNT`** gives the number of requests of that group that the test was meant to send, for up to 10 groups. `--count` stays the total. A policy that selects a group without this option, a missing group or another number of requests exits 2. k6 itself passes a threshold that matched no request.
- **A request with another name** belongs to no group. It counts for the thresholds without a selector alone, as does each request of a group too.
- **One decision for the whole run:** a policy blocks when any of its thresholds fails. Synthetic cases describe the whole run, so a removed limit of a group is no finding where another limit still blocks the same case.
- **A report never has the name of a group.** `group 1` is the first `--group` option. With `--json`, each decision has the measurements of the groups in `groups`, and the requests in `runs` are in the order of the groups, with those of no group last.
- The limits for the file, a line and the number of requests are the same, and they bound the memory as before. `evaluate` takes the same options.

### Tie the evidence to its run

A complete file of the wrong run has the right number of requests too. With `--manifest` and `--check`, `review k6` and `evaluate` first compare the evidence with a small manifest:

```sh
http-release-gate evaluate "$d/main.json" --count 20 --evidence "$d/checkout.ndjson" --manifest "$d/checkout.manifest.json" --check checkout-smoke
```

```json
{
  "version": 1,
  "check": "checkout-smoke",
  "count": 20,
  "sha256": "6ed3c119490988b4dbb25085cb7044b0361915431b93bb69c627b5383b7c094c"
}
```

- All four fields are required and there are no others. `check` is a name that you choose for the check: up to 64 letters, digits, `.`, `_` and `-`. Do not build it from a URL, a credential or a tag. `count` is the number of requests that the test was meant to send, not one counted in the file. `sha256` is the hash of the exact evidence file in lowercase. The manifest is limited to 4 KiB.
- The name has to equal `--check`, the count `--count`, and the hash that of the bytes that are parsed. No rule is applied before that. A mismatch, another version or an invalid manifest exits 2. With `--json`, the result names the `check`.
- **A checksum detects a mix-up. It does not prove who made the manifest.** Anyone who can replace both files can make them match. Write the manifest in the trusted job that ran k6, once that job has completed, and let the consuming job take it from there: from an artifact of that run, looked up by its run ID, or from an output of a job it `needs`. Never take it from the pull request, and never make it in the job that reads the evidence. The value of `--check` belongs in the trusted workflow, not in the artifact.

The job that ran k6 can write it with:

```sh
printf '{"version": 1, "check": "checkout-smoke", "count": 20, "sha256": "%s"}\n' "$(sha256sum checkout.ndjson | cut -d ' ' -f 1)" > checkout.manifest.json
```

Without these two options nothing changes.

## Review a native YAML change

```sh
http-release-gate review gate examples/policy-review/base.yml examples/policy-review/change.yml
```

With 19 samples, one failure gives 94.74% success. With 20 samples, it gives 95%. A sample change alone can affect a decision. The search compares prefixes of a shared synthetic sequence. It places the adverse samples first and, when the sample counts differ, also last: with `min-pct: 100`, going from 20 samples to 19 hides a failure of the twentieth request. Here it also finds a p95 change caused by nearest rank.

Use GET endpoints with unchanged port, routes and effective timeouts. Supported fields are name, route, timeout-ms, samples, min-pct or max-error-pct, max-p95-ms and max-p99-ms, and the response checks below. The other response checks require manual review and exit 2. For more than one endpoint, see [policies with several endpoints](#policies-with-several-endpoints). The standalone archive needs PyYAML for this mode.

### Response checks

Removing one line can let a login page pass as a healthy API. Here the proposed policy no longer has `require-key: status`:

```sh
http-release-gate review gate examples/policy-review/with-key.yml examples/policy-review/without-key.yml
```

```text
REVIEW | hrg | policy review only
Synthetic response | NEWLY_ACCEPTED | require-key | every request gets the same HTTP 200
  base     BLOCK | 20/20 failures | p95 0 ms | p99 0 ms | violated: min-pct 95 | response: missing_key
  proposed PASS  | 0/20 failures | p95 0 ms | p99 0 ms | violated: none | response: ok
  Restore only require-key → BLOCK for this example.
```

- Supported checks are `expect-status`, `expect-content-type`, `require-header` and `require-key`. `expect-json`, `expect-type`, `min-items` and `max-items` are not, even where both policies have them.
- For each check that differs, the review makes up a response that satisfies the new policy and, where it can, everything of the old one but this check. A stricter policy gets the opposite case, `NEWLY_BLOCKED`, which does not change the exit code.
- The classifier of the live check reads that response from memory. Nothing is sent or received, and no saved response is accepted as input.
- With `--json`, the cases are in `response_examples`, which is absent when there are none. An entry gives the name of the `check`, the `status` code and the `outcome` under each policy. It never holds a header, a key or a body.
- Every request of a case gets the same response at 0 ms. It shows what the check no longer stops, not how many such responses a success limit tolerates.

### Policies with several endpoints

Each endpoint is reviewed by itself, so a stricter one never hides a weaker one:

```sh
http-release-gate review gate examples/policy-review/suite.yml examples/policy-review/suite-change.yml
```

```text
REVIEW | hrg | policy review only

Endpoint 1 (checkout) of the base policy, 2 of the proposed one | REVIEW
Synthetic example | NEWLY_ACCEPTED | 1 × 401 ms, 19 × 100 ms
  base     BLOCK | 0/20 failures | p95 100 ms | p99 401 ms | violated: p(99)<=400 ms
  proposed PASS  | 0/20 failures | p95 100 ms | p99 401 ms | violated: none
  Restore only p(99)<=400 ms → BLOCK for this example.
...
Endpoint 2 of the base policy, 1 of the proposed one | NO_RELAXATION_FOUND

Endpoint 3 (search) of the base policy | REMOVED | the proposed policy does not check it

Endpoint 3 of the proposed policy | ADDED | nothing to compare it with
```

- The route identifies an endpoint, in any order. When a policy checks a route more than once, the `name` tells the entries of that route apart. Two entries with the same route and name, or both without a name, exit 2.
- The result is `REVIEW` when it is for one endpoint, or when an endpoint was removed: the proposed policy accepts anything there. An added endpoint is listed as not compared and does not change the exit code.
- A changed route is one removed endpoint and one added. When both policies have a single endpoint, a changed route still exits 2.
- A changed port, a changed timeout of a matched endpoint or an unsupported field in any endpoint exits 2 for the whole policy. There is no partial report.
- With `--json`, the results are in `endpoints` instead of `examples` and `response_examples` at the top level. An entry has the positions `base` and `proposed`, counted from 1 or `null`, the `name` if there is one, and `match`: `MATCHED`, `REMOVED` or `ADDED`. A matched one also has its own `review` and examples. A route is never printed. Two policies with one endpoint each keep the format above.

## Show the result on a CI job page

`--markdown` prints the same result as a summary for a job page, in place of `--json`:

```sh
http-release-gate review k6 "$d/main.json" "$d/pr.json" --count 20 --evidence "$d/checkout.ndjson" --markdown
```

> ### Policy review: REVIEW
>
> The proposed policy accepts something that the base policy blocks.
>
> | Case | Policy | Decision | Failures | p95 | p99 | Violated |
> | --- | --- | --- | --- | --- | --- | --- |
> | **Recorded run**: newly accepted | base | BLOCK | 0/20 | 151.805 ms | 751.049 ms | p(99)<=400 ms |
> |  | proposed | PASS | 0/20 | 151.805 ms | 751.049 ms | none |
> | **Synthetic example**: newly accepted (1 × 471 ms, 19 × 100 ms) | base | BLOCK | 0/20 | 118.55 ms | 400.51 ms | p(99)<=400 ms |
> |  | proposed | PASS | 0/20 | 118.55 ms | 400.51 ms | none |
> | **Synthetic example**: newly blocked (2 × 201 ms, 18 × 100 ms) | base | PASS | 0/20 | 201 ms | 201 ms | none |
> |  | proposed | BLOCK | 0/20 | 201 ms | 201 ms | p(95)<=200 ms |
>
> - Recorded run: restoring only `p(99)<=400 ms` blocks it.
> - Synthetic example (1 × 471 ms, 19 × 100 ms): restoring only `p(99)<=400 ms` blocks it.
>
> A bounded search can miss cases. This summary never approves a deployment.

- A recorded run and made-up cases never share a row. The recorded run is listed even when both policies decide the same, so a synthetic finding beside it stays visible. Without `--evidence` the summary says that no recorded run was compared.
- With several endpoints, those that need a review come first with a table each. The others get one line.
- The exit codes are the same. After exit 2 nothing is printed to standard output.
- The summary holds measurements, limits, the names of response checks, the name of a manifest's check and the `name` of an endpoint, each name in a code span. It never holds a route, a header, a key, a tag or a path.

[This workflow](../examples/github-policy-review.yml) reviews a change of `gate.yml` in a pull request, with read access to the repository only. It takes the base policy from the base commit and both files as data. A finding ends with exit 1, so the check is red until a reviewer has looked at it: do not make it a required one if an intentional relaxation may merge. On `pull_request`, GitHub takes the workflow file from the pull request too, so have changes of `.github/workflows` approved with [CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners).

## Read the result in another tool

`--format json-v1` prints the same result in a versioned form, in place of `--json`. The [v1 JSON Schema](policy-review-v1.schema.json) describes every field. It always has the same shape, for `k6` and `gate`, with one endpoint or several:

```sh
http-release-gate review k6 "$d/main.json" "$d/pr.json" --count 20 --evidence "$d/checkout.ndjson" --format json-v1
```

The [output of this command](../examples/policy-review/review-v1.json) and that of a [review with several endpoints](../examples/policy-review/suite-review-v1.json) are in the repository. Shortened, with `base` and `proposed` left empty:

```json
{
  "schema_version": 1,
  "engine": "k6",
  "review": "REVIEW",
  "authorizes_deployment": false,
  "findings": [
    {
      "match": "MATCHED",
      "base_position": 1,
      "proposed_position": 1,
      "name": null,
      "review": "REVIEW",
      "recorded": {"check": null, "change": "NEWLY_ACCEPTED", "base": {}, "proposed": {}, "restorations": ["p(99)<=400 ms"]},
      "synthetic": [{"kind": "sequence", "change": "NEWLY_ACCEPTED", "restorations": ["p(99)<=400 ms"]}]
    }
  ]
}
```

- **`findings`** has one entry for each endpoint, in the order of the base policy with added endpoints last. A pair of k6 policies has exactly one entry.
- **`recorded`** is the supplied run under both policies, also when they decide the same. It is `null` without `--evidence`.
- **`synthetic`** holds made-up cases that the policies decide differently. A `sequence` gives the requests in order and which of them fail. A `response` names the check that differs. The list is `[]` when the bounded search found nothing.
- **`restorations`** are settings that were put back alone and tested again: each blocks that case.
- **`groups`** in a decision has the measurements of each [k6 group](#thresholds-for-one-group-of-requests), and is `[]` without groups.
- **Units:** names that end in `_ms` are milliseconds. A limit is text with its unit, such as `p(99)<=400 ms`. `rate` is a fraction of the requests and `min-pct` a percentage.
- **A removed or added endpoint** is not compared, so it has no cases. Its missing position is `null`, and so is the `review` of an added one.
- **`authorizes_deployment` is always `false`.** `NO_RELAXATION_FOUND` means that a bounded search found nothing. Never use it to approve a release.
- The report holds limits, measurements, setting names, status codes, the `name` of an endpoint and the name of a manifest's check. It never holds a route, a URL, a tag, a header, a key, a body or a path. The exit codes are the same, and after exit 2 nothing is printed to standard output.

**Compatibility.** Within version 1, a release may add fields, and new values of `kind`, `setting` and `outcome`: ignore the ones that you do not know. Removing or renaming a field, or changing its meaning or unit, makes a version 2 with a format name of its own. The schema refuses fields that it does not list, so validate a report with the schema of the release that wrote it. `--json` keeps its format and has no version.

## Where this fits

Use k6 for traffic scenarios and run thresholds, an API monitor for recurring checks, a specification diff for contract changes and a rollout controller for traffic promotion. HTTP Release Gate can also check a local service directly. Its policy review holds the measurements fixed, changes the rules and tests individual restorations. To compare measurements from two builds under a fixed policy instead, use [compare](usage.md#compare-saved-reports).
