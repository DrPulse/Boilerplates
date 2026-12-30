#!/usr/bin/env python3
"""Lean Renovate major docker-compose.yml analyzer and publisher."""

from __future__ import annotations

import difflib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

CONTEXT_FILE = Path("/tmp/major-context.json")
REPORT_FILE = Path("/tmp/major-report.json")
COMMENT_MARKER = "<!-- renovate-major-analyzer -->"
SUGGESTION_MARKER = "<!-- renovate-major-suggestion -->"

SYSTEM_PROMPT = """\
You analyze major Docker image updates in docker-compose.yml files.
Rules:
1. Check only breaking changes affecting docker-compose.yml (image, environment, command, entrypoint,
   ports, volume targets, healthcheck, depends_on, user, networks). Ignore mounted app config files
   and do not write database or backup runbooks.
2. Check every release between old_tag and new_tag.
3. Start from the pre-fetched OCI metadata diff and GitHub releases. Call tools only if notes are
   missing, truncated, or point to an external site, changelog, or wiki (fetch raw wiki pages via
   https://raw.githubusercontent.com/wiki/{owner}/{repo}/{Page}.md).
4. Never invent breaking changes. Every item needs a direct source URL and a short quote or concrete fact.
5. Propose edits only for docker-compose.yml files in this PR, keeping the Renovate-bumped image tag.
6. If a breaking change cannot be fixed safely in docker-compose.yml, report the warning without guessing a diff.
7. If no breaking changes affect these files, report has_breaking_changes=false and list checked sources.
"""

TOOLS_SPEC = [
    {
        "functionDeclarations": [
            {
                "name": "github_read",
                "description": "Read a file or list a directory in a public GitHub repo (owner/name).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "repo": {"type": "STRING"},
                        "path": {"type": "STRING"},
                        "ref": {"type": "STRING"},
                    },
                    "required": ["repo"],
                },
            },
            {
                "name": "fetch_url",
                "description": "Fetch a public HTTP/HTTPS docs, changelog, or raw wiki page as plain text.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"url": {"type": "STRING"}},
                    "required": ["url"],
                },
            },
            {
                "name": "web_search",
                "description": "Search DuckDuckGo for migration guides or external release notes.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"query": {"type": "STRING"}},
                    "required": ["query"],
                },
            },
        ]
    }
]

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "has_breaking_changes": {"type": "BOOLEAN"},
        "summary": {"type": "STRING"},
        "checked_sources": {"type": "ARRAY", "items": {"type": "STRING"}},
        "breaking_changes": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "service": {"type": "STRING"},
                    "image": {"type": "STRING"},
                    "summary": {"type": "STRING"},
                    "quote": {"type": "STRING"},
                    "source_url": {"type": "STRING"},
                },
                "required": ["service", "image", "summary", "quote", "source_url"],
            },
        },
        "proposed_edits": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "file_path": {"type": "STRING"},
                    "rationale": {"type": "STRING"},
                    "proposed_content": {"type": "STRING"},
                },
                "required": ["file_path", "rationale", "proposed_content"],
            },
        },
    },
    "required": ["has_breaking_changes", "summary", "checked_sources", "breaking_changes", "proposed_edits"],
}


# --- Core helpers ---


def run(cmd: list[str], stdin: str | None = None, timeout: int = 30, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout, env=env, check=False)


def gh_api(endpoint: str, method: str = "GET", payload: Any = None, paginate: bool = False, raw: bool = False) -> Any:
    cmd = ["gh", "api", "-X", method, endpoint]
    if paginate:
        cmd.extend(["--paginate", "--slurp"])
    if raw:
        cmd.extend(["-H", "Accept: application/vnd.github.raw+json"])
    if payload is not None:
        cmd.extend(["--input", "-"])
    proc = run(cmd, stdin=json.dumps(payload) if payload is not None else None)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api {endpoint} failed")
    if raw:
        return proc.stdout
    if not proc.stdout.strip():
        return None
    data = json.loads(proc.stdout)
    if paginate and isinstance(data, list):
        return [item for page in data for item in (page if isinstance(page, list) else [page])]
    return data


def load_yaml(text: str) -> Any:
    proc = run(["yq", "-o=json", "-"], stdin=text, timeout=15)
    return json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else None


def semver(tag: str) -> tuple[int, int, int] | None:
    m = re.match(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?", tag.strip())
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)) if m else None


def split_image(ref: str) -> tuple[str, str]:
    clean = ref.split("@", 1)[0].strip()
    return tuple(clean.rsplit(":", 1)) if clean.rfind(":") > clean.rfind("/") else (clean, "")


def github_repo_from(url: str) -> str:
    m = re.search(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", url or "")
    return m.group(1).removesuffix(".git") if m else ""


def parse_renovate_rows(body: str) -> list[dict[str, str]]:
    rows = []
    for line in (body or "").splitlines():
        if not line.strip().startswith("|") or ("→" not in line and "->" not in line):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        ver = re.search(r"`([^`]+)`\s*(?:→|->)\s*`([^`]+)`", line)
        if not ver or len(cells) < 2:
            continue
        pkg = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cells[0]).split()[0].strip("`")
        urls = re.findall(r"\((https?://[^)]+)\)", cells[0])
        source = next((u for u in urls if "github.com/" in u), urls[0] if urls else "")
        upd = next((c.lower() for c in cells[1:] if c.lower() in {"major", "minor", "patch", "digest"}), "")
        rows.append({"package": pkg, "source_url": source, "update_type": upd, "old": ver.group(1), "new": ver.group(2)})
    return rows


def set_output(name: str, value: str) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


# --- Preflight stage (zero pip installs) ---


def cmd_preflight() -> None:
    repo = os.environ["REPO"]
    pr_num = int(os.environ["PR_NUMBER"])
    pr = gh_api(f"repos/{repo}/pulls/{pr_num}")

    if ((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo:
        print("Skipping fork PR.")
        return set_output("has_major", "false")

    files = [f for f in gh_api(f"repos/{repo}/pulls/{pr_num}/files", paginate=True) if Path(f["filename"]).name == "docker-compose.yml"]
    if not files:
        print("No docker-compose.yml changes.")
        return set_output("has_major", "false")

    rows = parse_renovate_rows(pr.get("body") or "")
    base_sha, head_sha = pr["base"]["sha"], pr["head"]["sha"]
    targets, head_contents, patches = [], {}, {}

    for f in files:
        path = f["filename"]
        patches[path] = f.get("patch") or ""
        head_text = gh_api(f"repos/{repo}/contents/{path}?ref={head_sha}", raw=True)
        head_contents[path] = head_text
        if f.get("status") == "added":
            continue

        base_doc = load_yaml(gh_api(f"repos/{repo}/contents/{path}?ref={base_sha}", raw=True)) or {}
        head_doc = load_yaml(head_text) or {}
        base_svcs, head_svcs = base_doc.get("services") or {}, head_doc.get("services") or {}

        for svc, h_cfg in head_svcs.items():
            b_cfg = base_svcs.get(svc)
            if not isinstance(b_cfg, dict) or not isinstance(h_cfg, dict):
                continue
            old_img, new_img = str(b_cfg.get("image") or "").strip(), str(h_cfg.get("image") or "").strip()
            old_repo, old_tag = split_image(old_img)
            new_repo, new_tag = split_image(new_img)
            if not old_tag or not new_tag or old_repo != new_repo or old_tag == new_tag:
                continue

            row = next(
                (r for r in rows if r["package"].lower().endswith(new_repo.lower().split("/")[-1]) or (r["old"] == old_tag and r["new"] == new_tag)),
                {},
            )
            ov, nv = semver(old_tag), semver(new_tag)
            if row.get("update_type") != "major" and not (ov and nv and nv[0] > ov[0]):
                continue

            src = row.get("source_url", "")
            targets.append({
                "file_path": path,
                "service_name": svc,
                "image_repo": new_repo,
                "old_image": old_img,
                "new_image": new_img,
                "old_tag": old_tag,
                "new_tag": new_tag,
                "source_url": src,
                "github_repo": github_repo_from(src),
            })

    if not targets:
        print("No major Compose bumps found.")
        return set_output("has_major", "false")

    CONTEXT_FILE.write_text(json.dumps({
        "pr_number": pr_num,
        "pr_title": pr["title"],
        "pr_body": (pr.get("body") or "")[:4000],
        "pr_url": pr["html_url"],
        "head_sha": head_sha,
        "targets": targets,
        "head_contents": head_contents,
        "patches": patches,
    }), encoding="utf-8")
    set_output("has_major", "true")


# --- Enrichment and research tools ---


def oci_config(image: str) -> dict[str, Any]:
    if "$" in image:
        return {}
    proc = run(["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"], timeout=25)
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    data = json.loads(proc.stdout)
    if "config" in data:
        return data["config"] or {}
    plat = data.get("linux/amd64") or next((v for v in data.values() if isinstance(v, dict) and "config" in v), {})
    return plat.get("config") or {}


def diff_oci(old_cfg: dict[str, Any], new_cfg: dict[str, Any]) -> dict[str, Any]:
    if not old_cfg or not new_cfg:
        return {"status": "unavailable"}
    to_env = lambda lst: dict(item.split("=", 1) if "=" in item else (item, "") for item in (lst or []))
    oe, ne = to_env(old_cfg.get("Env")), to_env(new_cfg.get("Env"))
    op, np = set((old_cfg.get("ExposedPorts") or {})), set((new_cfg.get("ExposedPorts") or {}))
    ov, nv = set((old_cfg.get("Volumes") or {})), set((new_cfg.get("Volumes") or {}))
    labels = new_cfg.get("Labels") or {}
    diff: dict[str, Any] = {
        "status": "ok",
        "added_env": {k: ne[k] for k in sorted(ne.keys() - oe.keys())},
        "removed_env": sorted(oe.keys() - ne.keys()),
        "changed_env": {k: {"old": oe[k], "new": ne[k]} for k in sorted(oe.keys() & ne.keys()) if oe[k] != ne[k]},
        "added_ports": sorted(np - op),
        "removed_ports": sorted(op - np),
        "added_volumes": sorted(nv - ov),
        "removed_volumes": sorted(ov - nv),
        "oci_links": {k: labels[k] for k in ("org.opencontainers.image.source", "org.opencontainers.image.documentation", "org.opencontainers.image.url") if k in labels},
    }
    for key in ("Entrypoint", "Cmd", "User", "WorkingDir"):
        if old_cfg.get(key) != new_cfg.get(key):
            diff[key.lower()] = {"old": old_cfg.get(key), "new": new_cfg.get(key)}
    return diff


def prefetch_releases(gh_repo: str, old_tag: str, new_tag: str) -> list[dict[str, str]]:
    if not gh_repo:
        return []
    ov, nv = semver(old_tag), semver(new_tag)
    if not (ov and nv):
        return []
    found = []
    for page in range(1, 4):
        try:
            batch = gh_api(f"repos/{gh_repo}/releases?per_page=100&page={page}") or []
        except RuntimeError:
            break
        for rel in batch:
            rv = semver(str(rel.get("tag_name") or ""))
            if not rel.get("draft") and rv and ov < rv <= nv:
                found.append((rv, {
                    "tag": rel["tag_name"],
                    "url": rel.get("html_url", ""),
                    "body": str(rel.get("body") or "").strip()[:3000],
                }))
        if len(batch) < 100:
            break
    found.sort(key=lambda x: x[0])
    releases = [r for _, r in found]
    if len(releases) <= 12:
        return releases
    majors = [r for r in releases if (v := semver(r["tag"])) and v[1] == 0 and v[2] == 0]
    tail = [r for r in releases[-6:] if r not in majors]
    return (majors + tail)[:12]


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.skip, self.parts = 0, []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "noscript", "svg", "nav", "footer"):
            self.skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg", "nav", "footer") and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip and (txt := data.strip()):
            self.parts.append(txt)


def assert_public_url(url: str) -> None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Only public http/https URLs are allowed.")
    for info in socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80)):
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("Blocked non-public address.")


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        assert_public_url(urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def tool_github_read(repo: str, path: str = "", ref: str = "") -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return "Error: repo must be owner/name."
    ep = f"repos/{repo}/contents/{path.lstrip('/')}" if path else f"repos/{repo}/contents"
    if ref:
        ep += f"?ref={ref}"
    try:
        out = gh_api(ep, raw=True)
    except RuntimeError as exc:
        return f"Error: {exc}"
    try:
        entries = json.loads(out)
        if isinstance(entries, list):
            return "\n".join(f"{e.get('type')}: {e.get('path')}" for e in entries[:80])
    except json.JSONDecodeError:
        pass
    return out[:12000]


def tool_fetch_url(url: str) -> str:
    try:
        assert_public_url(url)
        opener = urllib.request.build_opener(SafeRedirect)
        req = urllib.request.Request(url, headers={"User-Agent": "homelab-renovate/1.0"})
        with opener.open(req, timeout=20) as resp:
            ctype = resp.headers.get("Content-Type", "").lower()
            text = resp.read(250_000).decode("utf-8", errors="replace")
    except Exception as exc:
        return f"Error: {exc}"
    if "html" in ctype:
        parser = TextExtractor()
        parser.feed(text)
        text = "\n".join(parser.parts)
    return text[:12000]


def tool_web_search(query: str) -> str:
    try:
        from ddgs import DDGS
        results = DDGS().text(query, max_results=5)
    except Exception as exc:
        return f"Search error: {exc}"
    return "\n".join(f"- {r.get('title')}\n  URL: {r.get('href')}\n  {r.get('body')}" for r in results)[:12000] or "No results."


TOOLS = {"github_read": tool_github_read, "fetch_url": tool_fetch_url, "web_search": tool_web_search}


# --- Gemini REST client and validation ---


def call_gemini(model: str, api_key: str, body: dict[str, Any]) -> dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    data = json.dumps(body).encode("utf-8")
    for attempt in range(2):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "x-goog-api-key": api_key})
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            if exc.code in (500, 502, 503, 504) and attempt == 0:
                time.sleep(5)
                continue
            raise RuntimeError(f"HTTP {exc.code}: {err_body}") from None
    raise RuntimeError("Gemini request failed.")


def run_agent(model: str, ctx: dict[str, Any]) -> dict[str, Any]:
    api_key = os.environ["GEMINI_API_KEY"].strip()
    prompt = "Analyze these major Docker Compose updates.\n\n" + json.dumps({
        "pr_title": ctx["pr_title"],
        "renovate_body": ctx["pr_body"],
        "targets": ctx["targets"],
        "compose_files": ctx["head_contents"],
    }, indent=2)

    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": prompt}]}]
    base_req = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "generationConfig": {"temperature": 0.1, "thinkingConfig": {"thinkingLevel": "MEDIUM"}},
    }

    for _ in range(6):
        resp = call_gemini(model, api_key, {**base_req, "tools": TOOLS_SPEC, "contents": contents})
        content = (resp.get("candidates") or [{}])[0].get("content") or {}
        if content:
            contents.append(content)
        calls = [p["functionCall"] for p in content.get("parts") or [] if "functionCall" in p]
        if not calls:
            break
        parts = []
        for fc in calls:
            fn = TOOLS.get(fc["name"])
            out = fn(**(fc.get("args") or {})) if fn else f"Unknown tool: {fc['name']}"
            parts.append({"functionResponse": {"name": fc["name"], "response": {"result": str(out)}}})
        contents.append({"role": "user", "parts": parts})

    contents.append({"role": "user", "parts": [{"text": "Output the final JSON report strictly matching the schema."}]})
    final_req = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.0,
            "thinkingConfig": {"thinkingLevel": "MEDIUM"},
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        },
    }
    final = call_gemini(model, api_key, final_req)
    text = "".join(p.get("text", "") for p in (final["candidates"][0]["content"]["parts"]))
    return json.loads(text)


def validate_compose(file_path: str, content: str, targets: list[dict[str, Any]]) -> str:
    doc = load_yaml(content)
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        return "Invalid YAML or missing top-level 'services' key."
    for t in targets:
        if t["file_path"] == file_path:
            svc = doc["services"].get(t["service_name"])
            if not isinstance(svc, dict) or str(svc.get("image") or "").strip() == t["old_image"]:
                return f"Service '{t['service_name']}' missing or reverted to old image."

    with tempfile.TemporaryDirectory(prefix="compose-") as tmp:
        root = Path(tmp).resolve()
        compose = (root / "a/b/c/repo" / file_path).resolve()
        if not compose.is_relative_to(root):
            return "Unsafe compose path."
        compose.parent.mkdir(parents=True, exist_ok=True)
        compose.write_text(content, encoding="utf-8")

        for svc in doc["services"].values():
            if not isinstance(svc, dict):
                continue
            raw = svc.get("env_file") or []
            for entry in ([raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []):
                rel = entry.get("path") if isinstance(entry, dict) else entry
                if isinstance(rel, str) and "$" not in rel:
                    p = (compose.parent / rel).resolve()
                    if p.is_relative_to(root) and not p.exists():
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text("", encoding="utf-8")

        # Minimal env prevents GEMINI_API_KEY / GH_TOKEN from leaking via compose interpolation errors.
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        for var in re.findall(r"\$\{([A-Za-z_]\w*):?\?[^}]*\}", content):
            env[var] = "placeholder"

        proc = run(["docker", "compose", "--project-directory", str(compose.parent), "-f", str(compose), "config", "--quiet"], timeout=25, env=env)
        return "" if proc.returncode == 0 else (proc.stderr or proc.stdout).strip()[:800]


def pr_right_lines(patch: str) -> set[int]:
    lines, cur = set(), 0
    for line in patch.splitlines():
        if line.startswith("@@") and (m := re.search(r"\+(\d+)", line)):
            cur = int(m.group(1))
        elif line.startswith("+") and not line.startswith("+++"):
            lines.add(cur); cur += 1
        elif line.startswith(" "):
            lines.add(cur); cur += 1
    return lines


def inline_suggestions(path: str, head: str, proposed: str, valid: set[int], rationale: str) -> list[dict[str, Any]]:
    hl, pl = head.splitlines(), proposed.splitlines()
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, hl, pl).get_opcodes():
        if tag in ("replace", "delete") and set(range(i1 + 1, i2 + 1)).issubset(valid):
            out.append({"path": path, "start_line": i1 + 1, "line": i2, "suggestion": "\n".join(pl[j1:j2]), "rationale": rationale})
        elif tag == "insert" and hl:
            anchor = i1 if i1 > 0 else 1
            if anchor in valid:
                body = ([hl[anchor - 1]] + pl[j1:j2]) if i1 > 0 else (pl[j1:j2] + [hl[0]])
                out.append({"path": path, "start_line": anchor, "line": anchor, "suggestion": "\n".join(body), "rationale": rationale})
    return out


def cmd_analyze() -> None:
    ctx = json.loads(CONTEXT_FILE.read_text(encoding="utf-8"))
    model = os.environ.get("GEMINI_MODEL", "gemini-helium").strip() or "gemini-helium"

    for t in ctx["targets"]:
        t["oci_diff"] = diff_oci(oci_config(t["old_image"]), oci_config(t["new_image"]))
        if not t["github_repo"]:
            for link in (t["oci_diff"].get("oci_links") or {}).values():
                if gh_repo := github_repo_from(str(link)):
                    t["github_repo"], t["source_url"] = gh_repo, t["source_url"] or str(link)
                    break
        t["releases"] = prefetch_releases(t["github_repo"], t["old_tag"], t["new_tag"])

    report: dict[str, Any] = {
        **{k: ctx[k] for k in ("pr_number", "pr_title", "pr_url", "head_sha", "targets")},
        "model": model, "status": "no_breaking_changes", "summary": "",
        "checked_sources": [], "breaking_changes": [], "validated_edits": [],
        "rejected_edits": [], "inline_suggestions": [], "error_message": "",
    }

    try:
        res = run_agent(model, ctx)
    except Exception as exc:
        report["status"], report["error_message"] = "api_error", str(exc)[:500]
        REPORT_FILE.write_text(json.dumps(report), encoding="utf-8")
        return

    report["summary"] = res.get("summary", "")
    report["checked_sources"] = list(dict.fromkeys(res.get("checked_sources") or []))
    report["breaking_changes"] = res.get("breaking_changes") or []

    for edit in res.get("proposed_edits") or []:
        path, prop, why = edit["file_path"], edit["proposed_content"], edit["rationale"]
        head = ctx["head_contents"].get(path)
        if not head or head.strip() == prop.strip():
            continue
        if err := validate_compose(path, prop, ctx["targets"]):
            report["rejected_edits"].append({"file_path": path, "error": err})
            continue
        sugs = inline_suggestions(path, head, prop, pr_right_lines(ctx["patches"].get(path, "")), why)
        report["inline_suggestions"].extend(sugs)
        report["validated_edits"].append({
            "file_path": path,
            "rationale": why,
            "unified_diff": "".join(difflib.unified_diff(head.splitlines(True), prop.splitlines(True), f"a/{path}", f"b/{path}")),
            "inline_count": len(sugs),
        })

    if res.get("has_breaking_changes") or report["breaking_changes"] or report["validated_edits"]:
        report["status"] = "breaking_changes_found"
    REPORT_FILE.write_text(json.dumps(report), encoding="utf-8")


# --- Publish stage (separate write-scoped job) ---


def safe_link(label: str, url: str) -> str:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    return f" ([{label}]({url.replace(')', '%29').replace(' ', '%20')}))"


def oci_notes(target: dict[str, Any]) -> list[str]:
    oci = target.get("oci_diff") or {}
    if oci.get("status") != "ok":
        return []
    notes = []
    if oci.get("removed_env"):
        notes.append("removed env: " + ", ".join(f"`{k}`" for k in oci["removed_env"][:6]))
    if oci.get("added_env"):
        notes.append("added env: " + ", ".join(f"`{k}`" for k in list(oci["added_env"])[:6]))
    if oci.get("removed_ports") or oci.get("added_ports"):
        notes.append(f"ports -{oci.get('removed_ports')} +{oci.get('added_ports')}")
    for k in ("entrypoint", "cmd", "user"):
        if k in oci:
            notes.append(f"{k}: `{oci[k]['old']}` → `{oci[k]['new']}`")
    return notes


def build_comment(r: dict[str, Any]) -> str:
    st, targets = r["status"], r["targets"]
    out = [COMMENT_MARKER]

    if st == "api_error":
        out += [
            "### Major update analysis failed (Gemini API error)", "",
            "Comment `/analyze-major` to retry once quota or service recovers.", "",
            f"Error: `{r['error_message']}`", "", "#### Pre-fetched context",
        ]
        for t in targets:
            out.append(f"- **{t['service_name']}** (`{t['file_path']}`): `{t['image_repo']}` `{t['old_tag']}` → `{t['new_tag']}`{safe_link('upstream', t.get('source_url', ''))}")
            out.extend(f"  - OCI diff: {n}" for n in oci_notes(t))
            rels = [f"[{x['tag']}]({x['url']})" for x in (t.get("releases") or [])[:6] if x.get("url")]
            if rels:
                out.append("  - Releases: " + ", ".join(rels))
        return "\n".join(out)[:62000]

    if st == "no_breaking_changes":
        out += ["### Major update analysis: no Compose breaking changes found", "", r["summary"], "", "#### Checked updates"]
        out.extend(f"- **{t['service_name']}** (`{t['file_path']}`): `{t['image_repo']}` `{t['old_tag']}` → `{t['new_tag']}`" for t in targets)
        valid_src = [s for s in r["checked_sources"] if s.startswith(("http://", "https://"))][:10]
        if valid_src:
            out += ["", "#### Sources checked"] + [f"- {s}" for s in valid_src]
        out += ["", f"<sub>Model: `{r['model']}`. Comment `/analyze-major` to re-run.</sub>"]
        return "\n".join(out)[:62000]

    out += ["### Major update analysis: breaking changes detected", "", r["summary"], ""]
    if r["breaking_changes"]:
        out.append("#### Breaking changes")
        for b in r["breaking_changes"]:
            out.append(f"- **{b['service']}** (`{b['image']}`): {b['summary']}{safe_link('source', b.get('source_url', ''))}")
            if b.get("quote"):
                out.append(f"  > {b['quote']}")
        out.append("")

    if r["validated_edits"]:
        out += ["#### Validated `docker-compose.yml` changes", "Validated with `docker compose config`. Apply with `git apply` or copy the changed lines."]
        for e in r["validated_edits"]:
            note = f" ({e['inline_count']} inline suggestion(s) posted on diff lines.)" if e["inline_count"] else ""
            out += ["", f"**{e['file_path']}**. {e['rationale']}{note}", "", "```diff", e["unified_diff"].rstrip("\n"), "```"]
        out.append("")

    for rej in r["rejected_edits"]:
        out += [
            f"#### Automatic diff dropped for `{rej['file_path']}`",
            "Failed `docker compose config` validation. Review the breaking-change warnings above manually.",
            f"<details><summary>Validation error</summary>\n\n```text\n{rej['error']}\n```\n</details>", "",
        ]

    out.append(f"<sub>Model: `{r['model']}`. Comment `/analyze-major` to re-run.</sub>")
    return "\n".join(out)[:62000]


def send_discord(r: dict[str, Any]) -> None:
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook or r["status"] == "no_breaking_changes":
        return

    svcs = ", ".join(t["service_name"] for t in r["targets"]) or "Compose"
    if r["status"] == "breaking_changes_found":
        title, color = f"Breaking changes found: {svcs}", 16753920
        lines = [f"**PR**: [{r['pr_title']}]({r['pr_url']})", "", r["summary"], ""]
        lines.extend(f"- **{b['service']}**: {b['summary']}{safe_link('source', b.get('source_url', ''))}" for b in r["breaking_changes"][:5])
        if r["validated_edits"]:
            lines += ["", f"Validated Compose diff posted on PR ({len(r['validated_edits'])} file(s))."]
        elif r["rejected_edits"]:
            lines += ["", "Proposed automatic diff failed validation; review PR warnings."]
    else:
        title, color = f"Major analysis failed (Gemini API): {svcs}", 16776960
        lines = [
            f"**PR**: [{r['pr_title']}]({r['pr_url']})", "",
            f"Gemini API error: `{r['error_message'][:220]}`",
            "Comment `/analyze-major` on the PR to retry.", "", "**Current context**",
        ]
        for t in r["targets"][:5]:
            lines.append(f"- **{t['service_name']}**: `{t['old_tag']}` → `{t['new_tag']}`{safe_link('upstream', t.get('source_url', ''))}")
            lines.extend(f"  - OCI: {n}" for n in oci_notes(t)[:3])
            if (rels := t.get("releases")) and rels[-1].get("url"):
                lines.append(f"  - Latest release: [{rels[-1]['tag']}]({rels[-1]['url']})")

    payload = {"embeds": [{"title": title[:256], "description": "\n".join(lines)[:3900], "color": color}]}
    req = urllib.request.Request(webhook, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "User-Agent": "homelab-renovate/1.0"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except urllib.error.URLError as exc:
        print(f"Warning: Discord post failed: {exc}", file=sys.stderr)


def cmd_publish() -> None:
    repo = os.environ["REPO"]
    r = json.loads(REPORT_FILE.read_text(encoding="utf-8"))
    pr_num = r["pr_number"]

    body = build_comment(r)
    comments = gh_api(f"repos/{repo}/issues/{pr_num}/comments?per_page=100", paginate=True) or []
    existing = next((c["id"] for c in comments if COMMENT_MARKER in str(c.get("body") or "")), None)
    if existing:
        gh_api(f"repos/{repo}/issues/comments/{existing}", method="PATCH", payload={"body": body})
    else:
        gh_api(f"repos/{repo}/issues/{pr_num}/comments", method="POST", payload={"body": body})

    if r["status"] == "breaking_changes_found" and r["inline_suggestions"]:
        prev = gh_api(f"repos/{repo}/pulls/{pr_num}/comments?per_page=100", paginate=True) or []
        seen = {(c.get("path"), c.get("line"), str(c.get("body") or "").strip()) for c in prev if SUGGESTION_MARKER in str(c.get("body") or "")}
        review_comments = []
        for s in r["inline_suggestions"]:
            s_body = f"{SUGGESTION_MARKER}\n{s['rationale']}\n\n```suggestion\n{s['suggestion']}\n```".strip()
            if (s["path"], s["line"], s_body) in seen:
                continue
            item: dict[str, Any] = {"path": s["path"], "line": s["line"], "side": "RIGHT", "body": s_body}
            if s["start_line"] < s["line"]:
                item["start_line"], item["start_side"] = s["start_line"], "RIGHT"
            review_comments.append(item)
        if review_comments:
            try:
                gh_api(f"repos/{repo}/pulls/{pr_num}/reviews", method="POST", payload={"commit_id": r["head_sha"], "event": "COMMENT", "comments": review_comments})
            except RuntimeError as exc:
                print(f"Warning: inline suggestions skipped: {exc}", file=sys.stderr)

    send_discord(r)
    if r["status"] == "api_error":
        print(f"Gemini API failed: {r['error_message']}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    {"preflight": cmd_preflight, "analyze": cmd_analyze, "publish": cmd_publish}[sys.argv[1]]()