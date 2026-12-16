"""The model, when there is one. It proposes; it never decides anything."""

import json
import os
import urllib.request

PROMPT = """You are reading a Helm chart repository. Propose candidate obligations an application
must satisfy to be considered ready. Reply with JSON: a list of objects with the keys id, subject,
expectation, path, line, machine_checkable, origin.

Rules: every object must cite a path and a line that exist in the files below. origin is one of
derived (implied by what the chart renders), declared (written down by a person), ambiguous.
Do not invent paths. Reply with JSON only.
"""


def settings():
    return {
        "base_url": os.environ.get("OPENAI_BASE_URL", "").rstrip("/"),
        "api_key": os.environ.get("OPENAI_API_KEY", ""),
        "model": os.environ.get("MODEL", ""),
    }


def available():
    cfg = settings()
    return bool(cfg["base_url"] and cfg["api_key"] and cfg["model"])


def propose(context, timeout=60):
    """Ask the model for candidates. Returns [] when it is not configured or fails."""
    if not available():
        return []
    cfg = settings()
    payload = json.dumps({
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": context},
        ],
        "temperature": 0,
    }).encode()
    request = urllib.request.Request(
        cfg["base_url"] + "/chat/completions",
        data=payload,
        headers={"Authorization": "Bearer " + cfg["api_key"], "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode())
        content = body["choices"][0]["message"]["content"]
        content = content.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
        proposed = json.loads(content)
        out = []
        for item in proposed if isinstance(proposed, list) else []:
            out.append({
                "id": str(item.get("id", "")).strip(),
                "subject": item.get("subject", ""),
                "expectation": item.get("expectation", ""),
                "artifact": {"path": item.get("path", ""), "line": int(item.get("line", 0) or 0)},
                "token": item.get("token"),
                "machine_checkable": bool(item.get("machine_checkable", True)),
                "origin": item.get("origin", "ambiguous"),
                "proposed_by": "model",
            })
        return out
    except Exception as exc:  # a model that fails proposes nothing; it never blocks discovery
        print("model unavailable for this run: %s" % exc, file=__import__("sys").stderr)
        return []
