"""Ask Groq what to do when a migration step breaks.

The plan itself is built by the tool. This call is only for a failure, and a
missing or rejected key leaves the original error in place.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


def troubleshoot(stage: str, error: str, company: str = "", region: str = "") -> str:
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key or not error.strip():
        return ""
    model = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b").strip() or "openai/gpt-oss-20b"
    prompt = (
        "A step in an on-premises to AWS server migration failed. "
        "In three short sentences, say what broke and the single next thing to try. "
        "Do not invent resource IDs.\n"
        f"Client: {company}\nRegion: {region}\nStage: {stage}\nError: {error}"
    )
    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [{"role": "user", "content": prompt}],
    }
    request = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "Migrate/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode("utf-8"))
        content = body["choices"][0]["message"].get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
        text = str(content).strip()
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError, TypeError):
        return ""
    return text[:800]
