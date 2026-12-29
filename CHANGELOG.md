# Changelog

Notable changes to HTTP Release Gate.

## [Unreleased]

- Add opt-in `--warm-up N` for a single GET check: send up to 20 requests after readiness and before the samples. Their outcomes and durations are reported apart and never enter the success rate, p95 or p99. A failed warm-up blocks with `warm_up_failed` and skips the samples.
- Add opt-in `--deadline-ms` for a single GET route: end each attempt after this many milliseconds in total, however often a slow response sends a few bytes. An expired attempt is `deadline_exceeded`, counts with its full duration and is not retried.
- Export Prometheus metrics for a YAML suite with `--config gate.yml --format prometheus`: the overall decision, and the decision, success rate and p95 of each endpoint by its position in the policy. The metrics of a single check are unchanged.
- Add opt-in `--stop-when-impossible`: stop scheduling samples once `--min-pct` is mathematically unreachable, drain in-flight attempts, and report requested/completed/skipped counts with partial statistics. Not available with p95, p99, error-budget or baseline checks.
- Add a [JSON Schema for `gate.yml`](docs/usage.md#editor-completion-and-validation) so editors can suggest keys and flag mistakes. Tests hold it to the parser.
- Add `--markdown` to `review`: a summary for a CI job page that keeps the recorded run and synthetic cases apart, with an [example workflow](examples/github-policy-review.yml) for pull requests. See [the result on a job page](docs/policy-review.md#show-the-result-on-a-ci-job-page).
- Add `--format json-v1` to `review`: a versioned report with a [JSON Schema](docs/policy-review-v1.schema.json) and separate `recorded` and `synthetic` fields. `--json` is unchanged. See [read the result in another tool](docs/policy-review.md#read-the-result-in-another-tool).
- Find sample-count changes in `review` that hide a late failure or a late slow response: when the two counts differ, the search also places the adverse samples last. JSON examples have a new `failed_ranges` field with the position of each failure. See [how to read an example](docs/policy-review.md#replay-the-same-measurements).
- Review and evaluate k6 thresholds for one group of requests, such as `http_req_duration{name:checkout}`, with the expected number of requests in `--group checkout=20`. JSON has the measurements of each group in `groups`, and no report has its name. See [thresholds for one group of requests](docs/policy-review.md#thresholds-for-one-group-of-requests).
- Review `expect-status`, `expect-content-type`, `require-header` and `require-key` in `review gate`: a weakened check gets a synthetic response that only the old policy blocks, read by the same classifier as a live check. JSON has a new `response_examples` list. See [response checks](docs/policy-review.md#response-checks).
- Add opt-in `--manifest FILE --check ID` to `review k6` and `evaluate`: the evidence has to match the check, the request count and the SHA-256 of a small JSON manifest before any rule is applied. A mismatch exits 2. See [tie the evidence to its run](docs/policy-review.md#tie-the-evidence-to-its-run).
- Read saved k6 evidence in less memory: a run at the limits (10,000 samples, 30 MiB) took 33 MiB on top of the program and now takes 3, in about three quarters of the time. Decisions, limits and accepted files stay the same. `tools/benchmark_evidence.py` repeats the measurement.
- Review policies with several endpoints in `review gate`: endpoints are matched by route, each is reviewed by itself, and a removed one asks for review. JSON has an `endpoints` list for them; two policies with one endpoint each keep their output. See [policies with several endpoints](docs/policy-review.md#policies-with-several-endpoints).
- Add a [GitLab merge request job](examples/README.md#review-a-policy-change-in-a-gitlab-merge-request) that reviews a change of `gate.yml` offline against the commit of the target branch. A finding is a warning; an invalid policy fails the job.

## [1.1.0] - 2026-12-29

- Review two supported release policies offline and show reproducible cases that change the decision. Test individual restorations and separate generated examples from recorded k6 measurements.
- Apply global k6 thresholds to saved granular JSON with an expected request count, optional JSON output and JUnit. See [examples and limits](docs/policy-review.md).
- Include native p99 and error budgets, bounded concurrency and validation improvements from the 1.x development branch. Existing live checks keep their exit codes.

## [1.0.0] - 2026-12-28

- Generate a policy from prompts, explicit options or a local OpenAPI 3.x file. Check the policy offline with `--validate-config`.
- Verify response media types and header presence. Limit p95 increases when comparing live builds.
- Export versioned JSON summaries and compare saved measurements offline. Existing JSON consumers can keep using `--format json`.
- Run both passing and blocked checks in the Docker Compose example.

- Try a policy with `--report-only` or the Action's `enforce: 'false'`. A block warns and exits 0. Invalid settings and report errors still fail.
- Check JSON array lengths with `min-items` and `max-items` in the CLI, YAML and Action. Thanks to @Djekia for [#86](https://github.com/ppsudipta/HTTP-Release-Gate/pull/86).
- Set bounded GET concurrency, p99 limits and fractional error budgets in the CLI and Action.
- Configure expected status, keep-alive and readiness retries directly in the Action. Non-default readiness retry settings now require two-route mode.
- See failed request counts, observed array lengths and troubleshooting suggestions without recording response bodies.

## [0.7.1] - 2026-12-28

### Changed
- PyPI preview is hosted directly.

## [0.7.0] - 2026-12-28

### Added
- Response shape drift checks: `--save-shape`, `--check-shape` and `--ignore-field`, also available in the Action.
- HEAD probes.
- Markdown reports with `--format markdown`.
- Nested JSON keys, expected status codes, keep-alive and readiness retries.
- Suite HTML reports and names.
- Friendlier connection errors, a starter config, a troubleshooting guide and a FastAPI example.

## [0.6.0] - 2026-12-27

### Added
- Multi-endpoint YAML policies, typed JSON assertions and JUnit reports.
- Laravel API example.

### Fixed
- Required-key checks reject non-standard JSON constants.

## [0.5.1] - 2026-12-27

### Changed
- Updated the GitHub Actions examples and installation links.

## [0.5.0] - 2026-12-27

### Added
- One-route checks, HTTPS and JSON POST.
- Node.js example of a release blocked by latency.

## [0.4.1] - 2026-12-27

### Changed
- Action named and its inputs documented.
- Verified against a Kubernetes pod.

## [0.4.0] - 2026-12-27

### Added
- p95 latency gate.

## [0.3.0] - 2026-12-27

### Added
- Build comparisons, a portable download and a CI Action.

## [0.2.0] - 2026-12-27

### Added
- Local HTTP smoke test for CI.

## [0.1.0] - 2026-12-19

### Added
- First release: architecture, decision records and dependency checks.

[1.0.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v1.0.0
[0.7.1]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.7.1
[0.7.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.7.0
[0.6.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.6.0
[0.5.1]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.5.1
[0.5.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.5.0
[0.4.1]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.4.1
[0.4.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.4.0
[0.3.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.3.0
[0.2.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.2.0
[0.1.0]: https://github.com/ppsudipta/HTTP-Release-Gate/releases/tag/v0.1.0
