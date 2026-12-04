#!/usr/bin/env python3
"""
Thurayya Studio — Shared Hybrid Free AI Code Quality Reviewer for GitHub Actions.

Provider priority (automatic fallback on missing key or rate-limit/error):
  1. Google Gemini API free tier (GEMINI_API_KEY)
  2. OpenRouter free models router (OPENROUTER_API_KEY -> openrouter/free + live :free discovery)
  3. Groq free tier (GROQ_API_KEY -> llama-3.3-70b-versatile / llama-3.1-8b-instant)
  4. Generic OpenAI-compatible endpoint (AI_API_BASE_URL + AI_API_KEY + AI_MODEL)

Note: GitHub Models (models.github.ai / models.inference.ai.azure.com) was retired on
July 30, 2026 and is no longer called.

Also runs deterministic Unity checks (missing .meta files, missing script GUIDs
in prefabs/scenes, banned Find* calls, new static singletons, sprite import rules).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd()).resolve()
RUBRIC_PATH = TOOL_DIR / "rubric.md"
STICKY_MARKER = "<!-- ai-code-quality-report -->"

CODE_EXTENSIONS = {".cs", ".shader", ".cginc", ".hlsl"}
UNITY_YAML_EXTENSIONS = {".prefab", ".unity", ".asset", ".controller", ".anim"}
META_EXTENSION = ".meta"


def run_git(args: list[str]) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def load_event_payload() -> dict[str, Any]:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if event_path and Path(event_path).is_file():
        return json.loads(Path(event_path).read_text(encoding="utf-8"))
    return {}


def is_inside_tool_dir(path: Path) -> bool:
    try:
        path.resolve().relative_to(TOOL_DIR)
        return True
    except ValueError:
        return False


def collect_target_files_and_diff(event: dict[str, Any]) -> tuple[str, list[str], str]:
    """
    Returns (scope_description, changed_paths, diff_text).
    """
    target_path = os.environ.get("TARGET_PATH", "").strip()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")

    if target_path:
        resolved = (REPO_ROOT / target_path).resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"TARGET_PATH does not exist: {target_path}")

        files: list[Path] = []
        if resolved.is_file():
            files = [resolved]
        else:
            for p in sorted(resolved.rglob("*")):
                if is_inside_tool_dir(p):
                    continue
                if p.is_file() and (
                    p.suffix.lower() in CODE_EXTENSIONS
                    or p.suffix.lower() in UNITY_YAML_EXTENSIONS
                    or p.suffix.lower() == META_EXTENSION
                ):
                    files.append(p)

        rel_paths = [p.relative_to(REPO_ROOT).as_posix() for p in files]
        chunks: list[str] = []
        for p in files:
            rel = p.relative_to(REPO_ROOT).as_posix()
            if p.suffix.lower() in CODE_EXTENSIONS:
                content = p.read_text(encoding="utf-8", errors="replace")
                numbered = "\n".join(
                    f"{i + 1}: {line}" for i, line in enumerate(content.splitlines())
                )
                chunks.append(f"=== FILE: {rel} ===\n{numbered}\n")
        return f"Manual audit of `{target_path}` ({len(rel_paths)} files)", rel_paths, "\n".join(chunks)

    if event_name == "pull_request" and "pull_request" in event:
        base_sha = event["pull_request"]["base"]["sha"]
        head_sha = event["pull_request"]["head"]["sha"]
        diff_range = f"{base_sha}...{head_sha}"
        scope = f"Pull Request #{event['pull_request']['number']} (`{base_sha[:7]}..{head_sha[:7]}`)"
    else:
        diff_range = "HEAD~1...HEAD"
        scope = "Latest commit (`HEAD~1..HEAD`)"

    try:
        names_raw = run_git(["diff", "--name-only", "--diff-filter=ACMR", diff_range])
    except RuntimeError:
        names_raw = run_git(["show", "--pretty=", "--name-only", "HEAD"])
        diff_range = "HEAD"

    changed_paths = [line.strip() for line in names_raw.splitlines() if line.strip()]

    code_files = [p for p in changed_paths if Path(p).suffix.lower() in CODE_EXTENSIONS]
    yaml_files = [p for p in changed_paths if Path(p).suffix.lower() in UNITY_YAML_EXTENSIONS]

    diff_parts: list[str] = []
    if code_files:
        cmd = (
            ["show", "--unified=3", "HEAD", "--", *code_files]
            if diff_range == "HEAD"
            else ["diff", "--unified=3", diff_range, "--", *code_files]
        )
        diff_parts.append(run_git(cmd))

    if yaml_files:
        cmd = (
            ["show", "--unified=1", "HEAD", "--", *yaml_files]
            if diff_range == "HEAD"
            else ["diff", "--unified=1", diff_range, "--", *yaml_files]
        )
        yaml_diff = run_git(cmd)
        if len(yaml_diff) > 12000:
            yaml_diff = yaml_diff[:12000] + "\n... [Unity YAML diff truncated for token budget] ..."
        diff_parts.append(yaml_diff)

    return scope, changed_paths, "\n".join(diff_parts).strip()


def run_deterministic_unity_checks(changed_paths: list[str], diff_text: str) -> list[dict[str, str]]:
    """
    Fast, 100% deterministic Unity asset & architecture checks.
    """
    findings: list[dict[str, str]] = []

    for rel in changed_paths:
        full_path = REPO_ROOT / rel
        if not full_path.exists():
            continue

        # 1. Missing .meta file for files inside Assets/
        if rel.startswith("Assets/") and not rel.endswith(".meta"):
            meta_path = Path(str(full_path) + ".meta")
            if not meta_path.exists():
                findings.append(
                    {
                        "severity": "🔴 Critical",
                        "name": "Missing Unity .meta File",
                        "category": "Unity Prefab & Scene / Asset Integrity",
                        "location": rel,
                        "why": "Assets without a committed `.meta` file get a brand-new GUID on every machine, breaking scene/prefab references across the team.",
                        "fix": f"Open Unity so it generates `{rel}.meta` (or commit the existing `.meta` file alongside `{rel}`).",
                    }
                )

        # 2. Missing script reference in Prefab / Scene / Asset YAML
        if full_path.suffix.lower() in UNITY_YAML_EXTENSIONS:
            text = full_path.read_text(encoding="utf-8", errors="replace")
            if "m_Script: {fileID: 0}" in text:
                findings.append(
                    {
                        "severity": "🔴 Critical",
                        "name": "Missing Script Reference in Unity Asset",
                        "category": "Unity Prefab & Scene",
                        "location": rel,
                        "why": "Found `m_Script: {fileID: 0}`, which indicates a missing/broken MonoBehaviour script reference.",
                        "fix": "Open the prefab/scene in Unity, locate the component showing 'Missing (Mono Script)', and re-assign or remove it.",
                    }
                )

        # 3. Pixel-art sprite import settings (.meta), excluding third-party plugin packages
        is_third_party = rel.startswith(("Assets/Plugins/", "Assets/com.diversion.vcs/", "Assets/TextMesh Pro/"))
        if rel.startswith("Assets/") and rel.endswith(".meta") and not is_third_party:
            text = full_path.read_text(encoding="utf-8", errors="replace")
            if "TextureImporter:" in text and "spriteMode:" in text:
                ppu_match = re.search(r"spritePixelsToUnits:\s*(\d+(?:\.\d+)?)", text)
                filter_match = re.search(r"filterMode:\s*(\d+)", text)
                bad_parts: list[str] = []
                if ppu_match and float(ppu_match.group(1)) != 32.0:
                    bad_parts.append(f"`spritePixelsToUnits` is `{ppu_match.group(1)}` (expected `32`)")
                if filter_match and filter_match.group(1) != "0":
                    bad_parts.append(f"`filterMode` is `{filter_match.group(1)}` (expected `0` = Point)")
                if bad_parts:
                    findings.append(
                        {
                            "severity": "🟡 Medium",
                            "name": "Pixel Art Sprite Import Settings Mismatch",
                            "category": "Unity Prefab & Scene / Pixel Art Rules",
                            "location": rel,
                            "why": "; ".join(bad_parts) + ".",
                            "fix": "In Unity Texture Import Settings, set **Pixels Per Unit = 32**, **Filter Mode = Point (no filter)**, and **Generate Mip Maps = Off**.",
                        }
                    )

    # 4. Added lines in C# diff: banned Find* and new static singletons
    current_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        if not current_file.endswith(".cs"):
            continue
        is_editor = "/Editor/" in current_file or "/Tools/" in current_file
        added = line[1:]

        if not is_editor and re.search(r"\bFind(?:First|Any)?Objects?(?:ByType|OfType)\b", added):
            findings.append(
                {
                    "severity": "🟠 High",
                    "name": "Banned Runtime Scene Scan (Find* API)",
                    "category": "Project Architecture / Unity C# Pattern",
                    "location": current_file,
                    "why": "`FindObjectOfType`/`FindFirstObjectByType` performs an expensive scene scan and creates hidden coupling in runtime code.",
                    "fix": "Inject the dependency explicitly via `[SerializeField]` (or your repository's composition root / service locator pattern defined in `ARCHITECTURE.md`).",
                }
            )

        if re.search(r"\bpublic\s+static\s+[A-Za-z0-9_<>,\s]+\s+Instance\b", added):
            findings.append(
                {
                    "severity": "🟠 High",
                    "name": "New Static Singleton Pattern",
                    "category": "Project Architecture / Design Patterns",
                    "location": current_file,
                    "why": "New `public static X Instance` singletons introduce global mutable state and tight coupling.",
                    "fix": "Inject the reference explicitly via `[SerializeField]` or wire it from the scene composition root per `ARCHITECTURE.md`.",
                }
            )

    return findings


def http_post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int = 90) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                raise RuntimeError(f"HTTP {status} empty body from {url}")
            try:
                return json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"HTTP {status} non-JSON from {url}: {raw[:300]}") from exc
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} from {url}: {err_body[:300]}") from exc


def load_repo_guidelines(max_chars: int = 6000) -> str:
    """
    Loads optional repo-private ARCHITECTURE.md / AGENTS.md at runtime
    inside the target repository's own Actions runner.
    """
    sections: list[str] = []
    remaining = max_chars
    for filename in ("ARCHITECTURE.md", "AGENTS.md"):
        doc_path = REPO_ROOT / filename
        if doc_path.is_file() and remaining > 200:
            text = doc_path.read_text(encoding="utf-8", errors="replace").strip()
            if len(text) > remaining:
                text = text[:remaining] + "\n... [truncated]"
            sections.append(f"### Repo Guideline: {filename}\n{text}")
            remaining -= len(text)
    return "\n\n".join(sections)


def build_user_prompt(scope: str, changed_paths: list[str], diff_text: str, prechecks: list[dict[str, str]], max_diff_chars: int, repo_guidelines: str = "") -> str:
    trimmed_diff = diff_text
    if len(trimmed_diff) > max_diff_chars:
        trimmed_diff = (
            trimmed_diff[:max_diff_chars]
            + f"\n\n... [Diff truncated at {max_diff_chars} chars to fit model context] ..."
        )

    precheck_block = "None."
    if prechecks:
        precheck_block = "\n".join(
            f"- {f['severity']} **{f['name']}** (`{f['location']}`): {f['why']}"
            for f in prechecks
        )

    file_list = "\n".join(f"- `{p}`" for p in changed_paths[:60])
    if len(changed_paths) > 60:
        file_list += f"\n- ... and {len(changed_paths) - 60} more files"

    guideline_block = f"\nRepository-Specific Architecture Rules:\n{repo_guidelines}\n" if repo_guidelines else ""

    return (
        f"Review Scope: {scope}\n\n"
        f"Changed Files:\n{file_list}\n"
        f"{guideline_block}\n"
        f"Deterministic Unity Pre-Checks Already Detected (include or expand on these if relevant, do not duplicate unnecessarily):\n"
        f"{precheck_block}\n\n"
        f"Code / Asset Diff:\n```diff\n{trimmed_diff}\n```\n\n"
        "Provide your structured AI Code Quality review following the exact format in the rubric."
    )


def call_gemini(system_prompt: str, user_prompt: str, api_key: str) -> tuple[str, str]:
    configured = os.environ.get("GEMINI_MODEL", "").strip()
    candidate_models = [configured] if configured else ["gemini-2.5-flash", "gemini-2.5-flash-lite"]

    attempt_errors: list[str] = []
    for model in candidate_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096},
        }
        try:
            resp = http_post_json(url, {"Content-Type": "application/json"}, payload)
            candidates = resp.get("candidates", [])
            if not candidates:
                raise RuntimeError(f"{model}: returned no candidates")
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts).strip()
            if not text:
                raise RuntimeError(f"{model}: returned empty response text")
            return f"Google Gemini (`{model}`)", text
        except Exception as exc:
            attempt_errors.append(str(exc))

    raise RuntimeError(" | ".join(attempt_errors))


def discover_openrouter_free_models(limit: int = 5) -> list[str]:
    """
    Dynamically queries OpenRouter's catalog for currently available :free models
    so the workflow never breaks when OpenRouter rotates free model slugs.
    """
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"User-Agent": "thurayya-ai-code-quality"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace")).get("data", [])
    except Exception:
        return []

    free_models: list[tuple[int, str]] = []
    for item in data:
        model_id = item.get("id") or ""
        pricing = item.get("pricing") or {}
        is_free = model_id.endswith(":free") or (
            str(pricing.get("prompt", "")) in ("0", "0.0")
            and str(pricing.get("completion", "")) in ("0", "0.0")
        )
        if not is_free or not model_id or model_id == "openrouter/free":
            continue
        ctx = int(item.get("context_length") or 0)
        free_models.append((ctx, model_id))

    # Prefer largest context window free models (best for Unity diffs + rubric)
    free_models.sort(key=lambda pair: pair[0], reverse=True)
    return [mid for _, mid in free_models[:limit]]


def call_openrouter(system_prompt: str, user_prompt: str, api_key: str) -> tuple[str, str]:
    configured = os.environ.get("OPENROUTER_MODEL", "").strip()
    if configured:
        candidate_models = [configured]
    else:
        candidate_models = ["openrouter/free", *discover_openrouter_free_models(limit=5)]

    repo_slug = os.environ.get("GITHUB_REPOSITORY", "Thurayya-Studio/thurayya-ai-code-quality")
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": f"https://github.com/{repo_slug}",
        "X-Title": "Thurayya AI Code Quality",
    }

    attempt_errors: list[str] = []
    tried_resolved: set[str] = set()
    for model in candidate_models:
        if model in tried_resolved:
            continue
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 8192,
            "reasoning": {"effort": "low"},
        }
        try:
            resp = http_post_json(url, headers, payload)
            used_model = resp.get("model", model)
            tried_resolved.add(used_model)
            choices = resp.get("choices", [])
            if not choices:
                raise RuntimeError(f"{used_model}: no choices returned")
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or "").strip()
            if not text:
                finish = choices[0].get("finish_reason", "unknown")
                raise RuntimeError(f"{used_model}: empty content (finish_reason={finish})")
            return f"OpenRouter (`{used_model}`)", text
        except Exception as exc:
            attempt_errors.append(str(exc))

    raise RuntimeError(" | ".join(attempt_errors))


def call_groq(system_prompt: str, user_prompt: str, api_key: str) -> tuple[str, str]:
    configured = os.environ.get("GROQ_MODEL", "").strip()
    candidate_models = [configured] if configured else ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "thurayya-ai-code-quality",
    }

    attempt_errors: list[str] = []
    for model in candidate_models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 4096,
        }
        try:
            resp = http_post_json(url, headers, payload)
            choices = resp.get("choices", [])
            if not choices:
                raise RuntimeError(f"{model}: no choices returned")
            text = (choices[0].get("message", {}).get("content") or "").strip()
            if not text:
                raise RuntimeError(f"{model}: empty message content")
            return f"Groq (`{model}`)", text
        except Exception as exc:
            attempt_errors.append(str(exc))

    raise RuntimeError(" | ".join(attempt_errors))


def call_openai_compatible(
    system_prompt: str,
    user_prompt: str,
    base_url: str,
    api_key: str,
    model: str,
) -> tuple[str, str]:
    trimmed = base_url.rstrip("/")
    url = trimmed if trimmed.endswith("/chat/completions") else f"{trimmed}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "thurayya-ai-code-quality",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 4096,
    }
    resp = http_post_json(url, headers, payload)
    choices = resp.get("choices", [])
    if not choices:
        raise RuntimeError(f"{model}: no choices returned from {url}")
    text = (choices[0].get("message", {}).get("content") or "").strip()
    if not text:
        raise RuntimeError(f"{model}: empty message content from {url}")
    return f"OpenAI-Compatible (`{model}`)", text


def run_hybrid_ai(
    system_prompt: str,
    scope: str,
    changed_paths: list[str],
    diff_text: str,
    prechecks: list[dict[str, str]],
) -> tuple[str, str, list[str]]:
    errors: list[str] = []
    attempted_any = False

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        attempted_any = True
        try:
            guidelines = load_repo_guidelines(max_chars=8000)
            prompt = build_user_prompt(scope, changed_paths, diff_text, prechecks, max_diff_chars=80000, repo_guidelines=guidelines)
            provider, text = call_gemini(system_prompt, prompt, gemini_key)
            return provider, text, errors
        except Exception as exc:
            errors.append(f"Gemini failed: {exc}")

    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if openrouter_key:
        attempted_any = True
        try:
            guidelines = load_repo_guidelines(max_chars=5000)
            prompt = build_user_prompt(scope, changed_paths, diff_text, prechecks, max_diff_chars=48000, repo_guidelines=guidelines)
            provider, text = call_openrouter(system_prompt, prompt, openrouter_key)
            return provider, text, errors
        except Exception as exc:
            errors.append(f"OpenRouter failed: {exc}")

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    if groq_key:
        attempted_any = True
        try:
            guidelines = load_repo_guidelines(max_chars=4000)
            prompt = build_user_prompt(scope, changed_paths, diff_text, prechecks, max_diff_chars=24000, repo_guidelines=guidelines)
            provider, text = call_groq(system_prompt, prompt, groq_key)
            return provider, text, errors
        except Exception as exc:
            errors.append(f"Groq failed: {exc}")

    compat_url = os.environ.get("AI_API_BASE_URL", "").strip()
    compat_key = os.environ.get("AI_API_KEY", "").strip()
    compat_model = os.environ.get("AI_MODEL", "").strip()
    if compat_url and compat_key and compat_model:
        attempted_any = True
        try:
            guidelines = load_repo_guidelines(max_chars=5000)
            prompt = build_user_prompt(scope, changed_paths, diff_text, prechecks, max_diff_chars=40000, repo_guidelines=guidelines)
            provider, text = call_openai_compatible(system_prompt, prompt, compat_url, compat_key, compat_model)
            return provider, text, errors
        except Exception as exc:
            errors.append(f"OpenAI-compatible endpoint failed: {exc}")

    if not attempted_any:
        return (
            "Deterministic Checks Only (no AI API key configured)",
            "",
            [
                "No AI provider secret is configured on this repository. "
                "GitHub Models (models.github.ai) was retired on July 30, 2026. "
                "Add a free GEMINI_API_KEY, OPENROUTER_API_KEY, or GROQ_API_KEY "
                "(or AI_API_BASE_URL + AI_API_KEY + AI_MODEL) in Repository Settings -> Secrets and variables -> Actions."
            ],
        )

    return "Deterministic Checks Only (AI providers failed)", "", errors


def format_report(
    scope: str,
    provider: str,
    ai_markdown: str,
    prechecks: list[dict[str, str]],
    provider_errors: list[str],
) -> str:
    repo_name = os.environ.get("GITHUB_REPOSITORY", REPO_ROOT.name)
    lines: list[str] = [
        STICKY_MARKER,
        f"## AI Code Quality Report — {repo_name}",
        "",
        f"- **Scope**: {scope}",
        f"- **AI Engine**: {provider}",
        "",
    ]

    if prechecks:
        lines.append("### Automated Unity Asset & Rule Pre-Checks")
        lines.append("")
        for item in prechecks:
            lines.append(f"#### {item['severity']} {item['name']}")
            lines.append(f"- **Category**: {item['category']}")
            lines.append(f"- **Location**: `{item['location']}`")
            lines.append(f"- **Why**: {item['why']}")
            lines.append(f"- **Suggested Fix**: {item['fix']}")
            lines.append("")

    if ai_markdown:
        lines.append("### AI Deep Review")
        lines.append("")
        lines.append(ai_markdown)
        lines.append("")
    elif not prechecks:
        lines.append("No deterministic Unity issues were detected, and no AI review text was returned.")
        lines.append("")

    if provider_errors:
        lines.append("<details><summary>Provider fallback notes</summary>")
        lines.append("")
        for err in provider_errors:
            lines.append(f"- `{err}`")
        lines.append("</details>")

    return "\n".join(lines).strip() + "\n"


def post_or_update_pr_comment(event: dict[str, Any], body: str) -> None:
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    pr_number = event.get("pull_request", {}).get("number")
    if not (token and repo and pr_number):
        return

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }

    comments_url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments?per_page=100"
    req = urllib.request.Request(comments_url, headers=headers, method="GET")
    existing_comment_id = None
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            comments = json.loads(resp.read().decode("utf-8"))
        for comment in comments:
            if STICKY_MARKER in (comment.get("body") or ""):
                existing_comment_id = comment["id"]
                break
    except Exception as exc:
        print(f"Warning: could not list PR comments: {exc}", file=sys.stderr)

    if existing_comment_id:
        patch_url = f"https://api.github.com/repos/{repo}/issues/comments/{existing_comment_id}"
        patch_req = urllib.request.Request(
            patch_url,
            data=json.dumps({"body": body}).encode("utf-8"),
            headers=headers,
            method="PATCH",
        )
        with urllib.request.urlopen(patch_req, timeout=30):
            print(f"Updated PR comment #{existing_comment_id}")
    else:
        post_url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments"
        http_post_json(post_url, headers, {"body": body}, timeout=30)
        print(f"Created PR comment on PR #{pr_number}")


def main() -> int:
    event = load_event_payload()
    scope, changed_paths, diff_text = collect_target_files_and_diff(event)

    if not changed_paths:
        print("No changed files detected. Skipping AI Code Quality review.")
        return 0

    prechecks = run_deterministic_unity_checks(changed_paths, diff_text)

    if not diff_text and not prechecks:
        print("No C#, shader, or Unity YAML diffs to review.")
        return 0

    system_prompt = RUBRIC_PATH.read_text(encoding="utf-8")
    provider, ai_markdown, provider_errors = run_hybrid_ai(
        system_prompt=system_prompt,
        scope=scope,
        changed_paths=changed_paths,
        diff_text=diff_text or "(Only non-code asset/meta files changed)",
        prechecks=prechecks,
    )

    report = format_report(scope, provider, ai_markdown, prechecks, provider_errors)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(report)
    else:
        print(report)

    try:
        post_or_update_pr_comment(event, report)
    except urllib.error.HTTPError as exc:
        print(f"Warning: could not post PR comment ({exc.code}): {exc.read().decode('utf-8', 'replace')}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
