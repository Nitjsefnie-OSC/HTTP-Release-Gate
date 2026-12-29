"""Local-only policy generation. Nothing in an imported spec becomes executable code."""
import argparse
import re
import sys
from pathlib import Path

from .suite import load_policy, parse_policy, read_yaml

_WORKFLOW = """name: HTTP release checks
on: [pull_request, workflow_dispatch]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7
        with:
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7
        with:
          python-version: '3.12'
      - run: python -m pip install http-release-gate==1.1.0
      - run: http-release-gate --validate-config gate.yml
      # Add a script that starts your local test API and waits until it is ready.
      - name: Start API
        if: hashFiles('.github/scripts/start-api.sh') != ''
        run: bash .github/scripts/start-api.sh
      - name: Preview release policy
        if: hashFiles('.github/scripts/start-api.sh') != ''
        uses: ppsudipta/HTTP-Release-Gate@v1.1.0
        with:
          config: gate.yml
          enforce: 'false'
      - name: Explain validation-only run
        if: hashFiles('.github/scripts/start-api.sh') == ''
        run: echo "::notice::Policy validated. Add .github/scripts/start-api.sh to run live checks."
"""


def import_routes(filename, include_tag=None):
    if include_tag is not None and not include_tag.strip():
        raise ValueError("include-tag must not be empty")
    spec = read_yaml(filename, limit=2**20, openapi=True)
    if (not isinstance(spec, dict) or not re.fullmatch(r"3\.\d+\.\d+[-+\w.]*", str(spec.get("openapi")))
            or not isinstance(spec.get("paths"), dict)):
        raise ValueError("expected a local OpenAPI 3.x document with paths")
    rows = []
    skipped = 0
    for route, item in spec["paths"].items():
        get = item.get("get") if isinstance(item, dict) else None
        if (not isinstance(get, dict) or "$ref" in item or "$ref" in get
                or not re.fullmatch(r"/[A-Za-z0-9._~/+-]*", route) or "//" in route
                or any(part in {".", ".."} for part in route.split("/"))
                or item.get("parameters") or get.get("parameters") or "requestBody" in get
                or get.get("security", spec.get("security", [])) != []):
            skipped += 1
            continue
        if include_tag is not None:
            tags = get.get("tags")
            if not isinstance(tags, list) or include_tag not in tags:
                skipped += 1
                continue
        responses = get.get("responses")
        codes = sorted(int(k) for k in responses if re.fullmatch("2[0-9]{2}", k)) if isinstance(responses, dict) else []
        if not 1 <= len(codes) <= 10:
            skipped += 1
            continue
        row = {"route": route, "expect-status": codes[0] if len(codes) == 1 else codes}
        if all(isinstance(responses[str(k)], dict)
               and isinstance(responses[str(k)].get("content"), dict)
               and list(responses[str(k)]["content"]) == ["application/json"] for k in codes):
            row["expect-content-type"] = "application/json"
        rows.append(row)
        if len(rows) > 20:
            raise ValueError("more than 20 eligible routes, trim the local specification")
    if not rows:
        raise ValueError("no eligible public GET routes with concrete 2xx responses")
    print(f"Included {len(rows)} GET routes. Skipped {skipped} paths. Review before running.")
    return rows


def generate(argv):
    parser = argparse.ArgumentParser(prog="http-release-gate init", allow_abbrev=False,
                                     description="Create a local YAML policy without making requests.")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--ready", help="optional separate health route")
    parser.add_argument("--route", help="GET route, defaults to /products")
    parser.add_argument("--require-key")
    parser.add_argument("--max-p95-ms", type=int)
    parser.add_argument("--from-openapi", metavar="FILE")
    parser.add_argument("--include-tag", metavar="TAG", help="import GET operations with this exact tag")
    parser.add_argument("--output", default="gate.yml")
    parser.add_argument("--github-actions", action="store_true", help="also create a workflow for gate.yml")
    args = parser.parse_args(argv)
    if not argv and sys.stdin.isatty():
        try:
            args.port = int(input("Application port [8001] ").strip() or "8001")
            args.ready = input("Health route [skip] ").strip() or None
            args.route = input("API route [/products] ").strip() or "/products"
            args.require_key = input("Required JSON key [skip] ").strip() or None
            limit = input("Maximum p95 in ms [skip] ").strip()
            args.max_p95_ms = int(limit) if limit else None
            args.github_actions = input("Generate GitHub Actions workflow? [y/N] ").strip().lower() in ("y", "yes")
        except (ValueError, EOFError):
            parser.error("expected a complete setup with integer port and latency")
    if args.github_actions and args.output != "gate.yml":
        parser.error("--github-actions uses gate.yml in the current directory")
    if args.include_tag is not None and args.from_openapi is None:
        parser.error("--include-tag requires --from-openapi")
    if args.from_openapi is not None and any(x is not None for x in (args.route, args.ready, args.require_key)):
        parser.error("choose --from-openapi or explicit route settings")
    try:
        import yaml
    except ImportError:
        parser.error("install PyYAML to create policies")
    try:
        if args.from_openapi is not None:
            rows = import_routes(args.from_openapi, include_tag=args.include_tag)
        else:
            rows = [{"route": args.route if args.route is not None else "/products", "expect-status": 200}]
            if args.require_key is not None:
                rows[0]["require-key"] = args.require_key
        for row in rows:
            row.update({"samples": 5, "min-pct": 100})
            if args.max_p95_ms is not None:
                row["max-p95-ms"] = args.max_p95_ms
        if args.ready is not None:
            rows.insert(0, {"name": "health", "route": args.ready, "samples": 1, "min-pct": 100})
        config = {"port": args.port, "endpoints": rows}
        parse_policy(config)
        data = yaml.safe_dump(config, sort_keys=False, allow_unicode=False)
        if len(data.encode()) > 65536:
            raise ValueError("generated policy exceeds 64 KiB")
        files = {Path(args.output): data}
        if args.github_actions:
            files[Path(".github/workflows/http-release-gate.yml")] = _WORKFLOW
        if any(path.exists() or path.is_symlink() for path in files):
            raise ValueError("output exists, choose a new location")
        created = []
        try:
            for path, content in files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8", newline="\n") as stream:
                    created.append(path)
                    stream.write(content)
            load_policy(args.output)
        except (OSError, ValueError):
            for path in created:
                path.unlink(missing_ok=True)
            raise
    except ValueError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("cannot create setup files, check the destination")
    print(f"Created {args.output}. Checks configured: {len(rows)}. Review the routes before sending traffic.")
    if args.github_actions:
        print("Created .github/workflows/http-release-gate.yml. Add .github/scripts/start-api.sh for live checks.")
    return 0


def validate(argv):
    parser = argparse.ArgumentParser(prog="http-release-gate", allow_abbrev=False)
    parser.add_argument("--validate-config", metavar="YAML", required=True)
    args = parser.parse_args(argv)
    try:
        _, endpoints = load_policy(args.validate_config)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Valid policy. Endpoints: {len(endpoints)}. No requests sent.")
    return 0
