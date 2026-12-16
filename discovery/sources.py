"""Read the repository artifacts a candidate can be cited from."""

import os

TEXT_SUFFIXES = (".yaml", ".yml", ".json", ".md", ".py", ".mjs", ".js", ".sh", ".toml")


def iter_files(repo, subdirs=("templates", "charts", "tests", ".github", "checker", "argocd")):
    for sub in subdirs:
        base = os.path.join(repo, sub)
        for root, _dirs, files in os.walk(base):
            if ".git" in root:
                continue
            for name in sorted(files):
                if name.endswith(TEXT_SUFFIXES):
                    yield os.path.join(root, name)
    for name in ("README.md", "values.yaml", "Chart.yaml"):
        path = os.path.join(repo, name)
        if os.path.exists(path):
            yield path


def read_lines(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read().splitlines()


def citation(repo, path, line_number, token):
    """A citation is only real if the file exists, the line exists, and it contains the token."""
    full = path if os.path.isabs(path) else os.path.join(repo, path)
    if not os.path.exists(full):
        return None
    lines = read_lines(full)
    if line_number < 1 or line_number > len(lines):
        return None
    text = lines[line_number - 1]
    if token and token not in text:
        return None
    return {"path": os.path.relpath(full, repo), "line": line_number, "text": text.strip()}
