# Reproduce a JUnit testcase identity collision

HTTP Release Gate's native JUnit output is an artifact; the release decision and CLI exit code remain authoritative. Two different endpoints with the same explicit `name` can produce the same `(classname, name)` testcase identity, even when their HTTP outcomes differ. A downstream report consumer that relies on these identities could conflate their results. Prefer distinct endpoint names when exporting JUnit.

This local synthetic comparison runs the actual gate and its native offline `reconcile` command against a temporary loopback service. It returns 200 for `/healthy` and 503 for `/failure`. It can also run an independent offline checker, [JUnit Collision Check](https://github.com/sunxiuguo/junit-collision-check/tree/129ea0954d80b022182406b49dab8d87c79f3a6a), when explicitly requested. No hosted CI, real customer data, external HTTP calls or production service is involved, and no production dependency is added. The demo does not fetch code or install packages.

## Run the native comparison

From a reviewed HTTP Release Gate checkout containing this updated example and `reconcile` (native gate/reconciliation baseline `248e84a1325e45a95eeb39c9774ac49f70245e73`; tested with Linux CPython 3.12.16 / PyYAML 6.0.3):

```sh
python examples/junit-identity-check/demo.py
```

PyYAML must already be installed; see [setup](../../CONTRIBUTING.md). The server binds only `127.0.0.1` on an OS-assigned port. Each gate run produces native named JSON and JUnit in a fresh temporary directory. The demo passes those exact files to `reconcile`, checks the decisions and exit codes, and verifies that neither saved report changes.

```text
duplicate: gate=1 (block), reconcile=2 (duplicate JSON case ID)
distinct: gate=1 (block), reconcile=0 (agree on BLOCK)
```

Duplicate endpoint names are permitted by the gate in this example, so it still correctly reports one passing and one blocked endpoint. Native reconciliation rejects the ambiguous JSON identity (exit 2); it cannot safely match two checks with the same name. Renaming only the failed endpoint to `check-fail` gives both reports distinct identities. They agree on BLOCK, so reconciliation exits 0 while the gate still exits 1. Reconciliation does not decide whether the release passes. See [the reconciliation reference](../../docs/usage.md#reconcile-two-reports-offline) for supported inputs and discrepancy exit 1, including a missing failing testcase.

## Optional independent comparison

For the additional independent checker, use Python 3.12 or newer with Expat >= 2.6. Review the independent checker source before running it. Pin its exact commit, rather than a moving branch:

```sh
# In a separate temporary working directory, clone and inspect the checker.
git clone https://github.com/sunxiuguo/junit-collision-check.git
cd junit-collision-check
git checkout 129ea0954d80b022182406b49dab8d87c79f3a6a
# Review the checkout, then switch back to the HTTP Release Gate checkout:
cd /absolute/path/to/HTTP-Release-Gate
python examples/junit-identity-check/demo.py --checker /absolute/path/to/junit-collision-check
```

The gate's PyYAML dependency must already be installed in the Python environment; see [setup](../../CONTRIBUTING.md). The optional checker requires a clean checkout at the pinned commit. The demo cleans up its temporary YAML, JSON and XML on exit. Neither the gate, native reconciliation nor the checker is replaced by a mock.

## Expected additional result

```text
duplicate: gate=1 (block), identity=1 (issues), unique=1, collisions=1
distinct: gate=1 (block), identity=0 (clean), unique=2, collisions=0
```

In addition to the native comparison lines above, the independent checker prints these two lines (one after each native line). In the first run both endpoint names are `check` and the native XML contains a passed and a failed testcase with identical identities. The checker reports `CONFLICTING_OUTCOMES` and one potential hidden-failure group. In the second run only the failed endpoint name is changed to `check-fail`; the native XML has two distinct identities, and the checker reports no collision. It does not change either XML file.

**The gate exits 1 in both cases. A clean identity check does not mean a passing release gate.** The demo itself exits 0 only when all expected observations hold; a mismatch exits nonzero. The independent checker does not reconcile JSON/XML completeness; native reconciliation is a separate existing command. Neither changes endpoint validation or the release decision. It is a local synthetic reproduction contributed in [#166](https://github.com/ppsudipta/HTTP-Release-Gate/issues/166), not a deployment, endorsement or actual downstream adoption claim.
