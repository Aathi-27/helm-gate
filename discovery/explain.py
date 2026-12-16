"""python -m discovery.explain --requirement <id> --repo ."""

import argparse
import json
import os
import subprocess
import sys

from . import extract


def gate_output(repo):
    """Ask the gate what it found. Read-only: this never changes a verdict."""
    try:
        completed = subprocess.run(
            [sys.executable, os.path.join(repo, "checker", "check.py"), "."],
            capture_output=True, text=True, cwd=repo,
        )
        return completed.stdout.splitlines(), completed.returncode
    except Exception as exc:
        return ["could not run the gate: %s" % exc], None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="discovery.explain")
    parser.add_argument("--requirement", required=True)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--candidates", default="")
    args = parser.parse_args(argv)

    path = args.candidates or os.path.join(args.repo, "candidates.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            candidates = json.load(handle).get("candidates", [])
    else:
        candidates = [c for c in (extract.resolve(args.repo, x) for x in extract.deterministic(args.repo)) if c]

    match = next((c for c in candidates if c["id"] == args.requirement), None)
    lines, code = gate_output(args.repo)
    gate_line = next((l.strip() for l in lines if args.requirement in l), "")

    print("requirement: %s" % args.requirement)
    if match:
        print("expected:    %s" % match["expectation"])
        print("origin:      %s" % match["origin"])
        print("evidence:    %s:%s  %s" % (match["artifact"]["path"], match["artifact"]["line"], match["artifact"]["text"]))
    else:
        print("expected:    no candidate with this id; the gate derived it from the rendered objects")
        print("evidence:    see the gate output below")
    print("found:       %s" % (gate_line or "the gate did not mention this requirement in its output"))
    if code is not None:
        print("gate exit:   %d (0 pass, 1 fail, 2 indeterminate, 3 unauthorised)" % code)
    return 0


if __name__ == "__main__":
    sys.exit(main())
