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

Omit `--evidence` for synthetic examples alone. With `--json`, the optional `observed` field describes the supplied run. The `examples` field holds generated cases, at most one per direction. Each pair in `runs` gives a latency in milliseconds and its repetition count. The first `failed_prefix` requests failed. A restoration is reported only after changing one setting back and rechecking that example. It may leave other cases uncovered.

## Choose the command for the decision

| Command | Exit 0 | Exit 1 | Exit 2 |
| --- | --- | --- | --- |
| `review` compares two policies | No relaxation found | Newly accepted recorded or synthetic case | Invalid or unsupported input |
| `evaluate` applies one policy to saved evidence | PASS | BLOCK | Invalid input or report error |

**Never use a successful review to approve a deployment.** The search tries selected boundary values, slow request counts and failure counts. It can miss cases and cannot prove equivalence. An intentional relaxation may be reasonable. Ask the reviewer to assess the concrete example. Keep the actual tests and release checks.

```sh
http-release-gate evaluate "$d/main.json" --count 20 --evidence "$d/checkout.ndjson" --json --junit result.xml
```

This example prints a JSON decision, creates a JUnit failure and exits 1. Use a fresh output path on each run. Existing files are protected. Use `pr.json` to reproduce PASS. No requests are sent by either command.

## Use your own k6 data

Save [granular JSON](https://grafana.com/docs/k6/latest/results-output/real-time/json/) from an existing trusted run. Compare two JSON files with only a top-level `thresholds` object, like [main.json](../examples/policy-review/main.json). Use the actual effective limits. The CLI never reads JavaScript, resolves overrides or executes a load test.

- Supported global [thresholds](https://grafana.com/docs/k6/latest/using-k6/thresholds/) are `http_req_duration` with `p(95)` and/or `p(99)` in milliseconds, and `http_req_failed` with `rate` as a fraction. Use one string per statistic in an array with `<` or `<=` and a nonnegative decimal, up to six decimal places. Duration caps are at most one hour. Strict comparisons against zero are rejected. An empty thresholds object can model removal in review. Evaluation requires at least one rule.
- The reader accepts uncompressed newline-delimited Metric and Point records, up to 32 MiB total and 64 KiB per line. Policy files are limited to 64 KiB. Supply an independently known count of 1–10,000 HTTP requests, including failures. Each duration needs exactly one failure point with matching timestamp and tags. Duplicate identities, missing declarations, unmatched points and count mismatches are errors. Other metrics do not enter the decision.
- The failure flag comes from k6, including its expected-response configuration. Duration uses k6's recorded time and interpolated percentiles. A local native gate times the work attempt and uses nearest rank. The two measurements are not interchangeable.
- Exclude summary exports, tagged rules, custom metrics and dynamic thresholds. Keep the same request definitions and failure semantics across policies. Use trusted, completed artifacts. A matching count cannot authenticate a run or detect every truncation. Keep raw files private because they can contain URLs and tags.
- In CI, pin the CLI separately from the PR, read the base policy from a trusted revision and pass proposed policy data only. Preserve exit 2 as a failed job. Check the original k6 run status independently.

## Review a native YAML change

```sh
http-release-gate review gate examples/policy-review/base.yml examples/policy-review/change.yml
```

With 19 samples, one failure gives 94.74% success. With 20 samples, it gives 95%. A sample change alone can affect a decision. The search compares prefixes of a shared synthetic sequence, with adverse samples first. Here it also finds a p95 change caused by nearest rank.

Use a single GET endpoint with unchanged port, route and effective timeout. Supported fields are name, route, timeout-ms, samples, min-pct or max-error-pct, max-p95-ms and max-p99-ms. Response assertions and multiple endpoints require manual review. The standalone archive needs PyYAML for this mode.

## Where this fits

Use k6 for traffic scenarios and run thresholds, an API monitor for recurring checks, a specification diff for contract changes and a rollout controller for traffic promotion. HTTP Release Gate can also check a local service directly. Its policy review holds the measurements fixed, changes the rules and tests individual restorations. To compare measurements from two builds under a fixed policy instead, use [compare](usage.md#compare-saved-reports).
