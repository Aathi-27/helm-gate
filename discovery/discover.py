"""python -m discovery.discover --repo . --out candidates.json"""

import argparse
import json
import sys

from . import extract, model, sources


def build_context(repo, limit=120):
    chunks = []
    for path in sources.iter_files(repo):
        try:
            text = "\n".join(sources.read_lines(path))
        except Exception:
            continue
        chunks.append("### %s\n%s" % (path.replace(repo, "").lstrip("/"), text[:4000]))
        if len(chunks) >= limit:
            break
    return "\n\n".join(chunks)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="discovery.discover")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--out", default="candidates.json")
    args = parser.parse_args(argv)

    raw = extract.deterministic(args.repo)
    if model.available():
        raw += model.propose(build_context(args.repo))
        mode = "model+deterministic"
    else:
        mode = "deterministic (no OPENAI_BASE_URL/OPENAI_API_KEY/MODEL set)"

    kept, dropped = [], []
    for candidate in raw:
        if candidate.get("templated"):
            dropped.append({
                "id": candidate.get("id"),
                "reason": "the cited value is a template expression, so there is no literal to check",
                "artifact": candidate.get("artifact"),
            })
            continue
        resolved = extract.resolve(args.repo, candidate)
        if resolved:
            kept.append(resolved)
        else:
            dropped.append({
                "id": candidate.get("id"),
                "reason": "citation does not resolve to an existing file and line",
                "artifact": candidate.get("artifact"),
            })

    seen, unique = set(), []
    for candidate in kept:
        if candidate["id"] in seen:
            continue
        seen.add(candidate["id"])
        unique.append(candidate)

    payload = {
        "mode": mode,
        "repo": args.repo,
        "candidates": unique,
        "dropped": dropped,
        "note": "candidates only: nothing here can change a pass or fail result, the gate in checker/ decides",
    }
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    print("mode: %s" % mode)
    print("kept %d candidate(s), dropped %d" % (len(unique), len(dropped)))
    for item in dropped:
        print("  dropped %s: %s" % (item["id"], item["reason"]), file=sys.stderr)
    for item in unique:
        print("  %-40s %-8s %s:%s" % (item["id"], item["origin"], item["artifact"]["path"], item["artifact"]["line"]))
    print("wrote %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
