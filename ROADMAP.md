# HTTP Release Gate 1.x roadmap

Our goal is to help reviewers catch release policy changes that silently weaken a check. Keep the measurements fixed, show when the decision changes and verify a proposed correction. Keep live checks small enough to run in CI.

## What to try in 1.1

Use the [checkout walkthrough](docs/policy-review.md) to reproduce a blocked run that passes after a p99 rule disappears. Restore just that rule to verify the cause. Compare a native sample-count change, or evaluate saved k6 data with JSON and JUnit ([#60](https://github.com/ppsudipta/HTTP-Release-Gate/issues/60)).

## Next priorities

1. [Show the evidence in CI](https://github.com/ppsudipta/HTTP-Release-Gate/issues/121). Separate recorded decisions from synthetic examples, even when they disagree.
2. [Catch removed JSON requirements](https://github.com/ppsudipta/HTTP-Release-Gate/issues/122). Reproduce a false pass using a generated HTTP 200 response and the actual response checker.
3. [Review per-route k6 budgets](https://github.com/ppsudipta/HTTP-Release-Gate/issues/123). Demonstrate a checkout failure hidden by an aggregate and compare the result with k6.

Each addition needs a reproducible decision change, an unchanged or stricter control, invalid-input tests and a documented limit. Track how often reviewers can reproduce the finding and report missed cases using sanitized examples.

We defer fixed-rate scheduling, ramp stages and weighted traffic generation (#52, #53 and #58). Use k6 for those workloads and bring the resulting evidence into the review.

## Engineering principles

- **Performance first:** keep startup, policy validation, request dispatch and report generation efficient. Measure improvements rather than relying on speed claims.
- **Predictable decisions:** preserve pass, block and invalid-configuration semantics. Make every decision explainable, with reproducible measurements and explicit limits.
- **Security by design:** keep credentials and sensitive response data out of reports, validate inputs, bound resource use and preserve verified TLS. Respect the local-service and read-only safety boundaries of the existing design.
- **Developer experience:** make the first check simple and advanced policies approachable. Keep the core lightweight and integrations optional.
- **Compatibility:** protect established CLI, Action, policy and reporting contracts; document intentional changes and migration paths.
- **Community:** welcome focused tests, documentation, integrations, performance investigations and new ideas. Give contributors credit and discuss substantial changes before implementation.

## Development priorities

These engineering priorities support the 1.x work. Their order can change as contributors share results.

### Reliable foundations

- Strengthen automated regression tests, cross-platform checks and maintainability.
- Improve policy validation and editor support, including clear configuration errors.
- Strengthen versioned report compatibility and prevent accidental comparison of unrelated checks.
- Advance dependency hygiene, reproducible builds, release provenance and verifiable software inventories.

Related issues: [#70](https://github.com/ppsudipta/HTTP-Release-Gate/issues/70), [#81](https://github.com/ppsudipta/HTTP-Release-Gate/issues/81), [#96](https://github.com/ppsudipta/HTTP-Release-Gate/issues/96), [#102](https://github.com/ppsudipta/HTTP-Release-Gate/issues/102).

### Fast and efficient validation

- Establish reproducible benchmarks for startup, offline validation, controlled request execution, resource use and report generation.
- Optimize verified bottlenecks while preserving exact request budgets, safe concurrency, timeout behavior and deterministic reporting.
- Explore suite-wide readiness, per-endpoint error and latency budgets, warm-up handling and latency breakdowns.
- Track performance regressions and publish benchmark methodology alongside recorded results.

Related issues: [#46](https://github.com/ppsudipta/HTTP-Release-Gate/issues/46), [#55](https://github.com/ppsudipta/HTTP-Release-Gate/issues/55), [#57](https://github.com/ppsudipta/HTTP-Release-Gate/issues/57), [#99](https://github.com/ppsudipta/HTTP-Release-Gate/issues/99), [#100](https://github.com/ppsudipta/HTTP-Release-Gate/issues/100). See the [performance engineering approach](docs/performance.md).

### Integrations and developer workflows

- Improve policy setup, safe local imports, CI reporting and examples.
- Expand practical GitHub Actions, GitLab CI, Jenkins, Docker and Kubernetes workflows while keeping permissions minimal.
- Make existing release evidence easier to consume through standard machine-readable reports and observability integrations.
- Extend offline evaluation only when supported semantics can be checked against the source tool.

Related issues: [#32](https://github.com/ppsudipta/HTTP-Release-Gate/issues/32), [#33](https://github.com/ppsudipta/HTTP-Release-Gate/issues/33), [#41](https://github.com/ppsudipta/HTTP-Release-Gate/issues/41), [#47](https://github.com/ppsudipta/HTTP-Release-Gate/issues/47), [#60](https://github.com/ppsudipta/HTTP-Release-Gate/issues/60), [#104](https://github.com/ppsudipta/HTTP-Release-Gate/issues/104).

### Release criteria for 1.x

- Required regression, integration and release verification checks pass for the supported environments.
- Security review and dependency checks find no unresolved critical issues in the release scope.
- Release artifacts are reproducible where supported, with integrity verification and documented installation/upgrade paths.
- Performance benchmarks are reproducible, with measured overhead and documented resource limits.
- Compatibility and any intentional breaking changes are clearly documented.
- Representative CI/CD scenarios demonstrate reliable pass, block and invalid-configuration behavior.
- Documentation, examples and troubleshooting guidance match the shipped interfaces.

HTTP Release Gate focuses on the release decision; the CI/CD platform remains responsible for deployment and rollback. Dedicated performance and load-testing tools remain complementary.

## Help shape the roadmap

Start with [good first issues](https://github.com/ppsudipta/HTTP-Release-Gate/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22) or [help wanted issues](https://github.com/ppsudipta/HTTP-Release-Gate/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22help%20wanted%22). Comment before beginning a task so contributors can coordinate. For a larger feature, open a discussion in an issue with the use case, proposed behavior and one design trade-off.

A focused regression test, a reproducible benchmark or a verified integration example can be just as valuable as a new feature. See [CONTRIBUTING.md](CONTRIBUTING.md) for the contribution workflow. Current functionality is documented in the [CLI and YAML reference](docs/usage.md).
