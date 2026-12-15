#!/usr/bin/env python3
"""Deploy the Premium Flats static site to Vercel via the connector API.

No browser, no manual drag. Flow:
  1. Read the file tree of the current production deployment
     (list_deployment_files) and strip the ``src/.vercel/output/static/``
     prefix to map remote paths to local paths.
  2. SHA1 every local file under SITE_DIR and diff against the remote tree.
  3. Upload (upload_file) ONLY new or changed files.
  4. Create a production deployment (create_deployment) referencing ALL
     local files as {file, sha, size}.
  5. Poll get_deployment until the deployment is READY (timeout 5 min).
  6. Verify the live site: the home page must contain the new tide
     markers and no longer contain the previous day's markers; the guide
     page must contain the "Atualizado em" date.

Safety:
  - Nothing is uploaded and no deployment is created if any changed file
    cannot be sent through the connector CLI (see MAX_ARG_BYTES).
  - If there are no changes, the script exits 0 without deploying.
  - The script never deletes files, never touches other projects and never
    changes the site content; it only publishes what is already in SITE_DIR.

Usage:
    python3 deploy-site.py            # full deploy (diff, upload, create, verify)
    python3 deploy-site.py --check-only   # only print the diff, change nothing

Exit codes: 0 ok / nothing to do, 1 error, 2 blocked (a file is too large
for the connector CLI argument limit), 3 deploy did not become READY,
4 live verification failed.
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

VERCEL_BIN = "/opt/hatch/bin/vercel"
SITE_DIR = os.path.expanduser("~/workspace/vercel-deploy/site")
PROJECT_ID = "prj_p12Ouk5yE3i7HW1diyfDpTVsKakR"
PROJECT_NAME = "flats-porto-de-galinhas"
TEAM_ID = "team_lheVEKFU5zX8jyCahYLFQgXn"
SITE_URL = "https://flats-porto-de-galinhas.vercel.app"

# Linux MAX_ARG_STRLEN is 131072 bytes for a single argv string; the
# connector CLI takes the tool arguments as one --arguments-json argv value,
# so any upload payload must stay below it (with a safety margin).
MAX_ARG_BYTES = 130_000

REMOTE_PREFIX = "src/.vercel/output/static/"

# Markers that prove the live site serves the current local files.
# (Update these when the tide table changes; they are only used for the
# post-deploy live check, never to modify the site.)
HOME_MUST_CONTAIN = ["Pacote fechado de Réveillon", "13h51"]
HOME_MUST_NOT_CONTAIN = ["Janeiro — sob consulta"]
GUIDE_MUST_CONTAIN = ["Atualizado em 15/12/2026"]

POLL_TIMEOUT_S = 300
POLL_INTERVAL_S = 10
VERIFY_ATTEMPTS = 6
VERIFY_INTERVAL_S = 20


def log(msg):
    print(f"[deploy-site] {msg}", flush=True)


def call_vercel(tool, args, timeout=120):
    """Run one connector tool and return the parsed inner result dict."""
    payload = json.dumps(args)
    if len(payload.encode("utf-8")) > MAX_ARG_BYTES:
        raise ValueError(
            f"arguments for tool {tool} would be {len(payload.encode('utf-8'))} bytes, "
            f"over the {MAX_ARG_BYTES} byte CLI argument limit"
        )
    proc = subprocess.run(
        [VERCEL_BIN, "call-tool", "--name", tool,
         "--arguments-json", payload],
        capture_output=True, text=True, timeout=timeout,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"vercel {tool} failed (rc={proc.returncode}): {out} {err}")
    try:
        outer = json.loads(out)
        text = outer["content"][0]["text"]
        inner = json.loads(text)
    except (KeyError, ValueError, IndexError) as exc:
        raise RuntimeError(f"vercel {tool} returned unparseable output: {out[:500]}") from exc
    if isinstance(inner, dict) and "error" in inner:
        raise RuntimeError(f"vercel {tool} returned an error: {inner['error']}")
    return inner.get("result", inner)


def get_latest_production_deployment_id():
    project = call_vercel("get_project", {"idOrName": PROJECT_ID, "teamId": TEAM_ID})
    latest = project.get("latestDeployment") or {}
    if latest.get("id"):
        return latest["id"]
    deployments = call_vercel("list_deployments", {
        "projectId": PROJECT_ID, "teamId": TEAM_ID,
        "target": "production", "state": "READY", "limit": 1,
    })
    items = (deployments.get("deployments") or {}).get("deployments") or []
    if not items:
        raise RuntimeError("no READY production deployment found for the project")
    return items[0]["id"]


def list_remote_files(deployment_id):
    res = call_vercel("list_deployment_files",
                      {"id": deployment_id, "teamId": TEAM_ID})
    files = res.get("files", [])
    context = res.get("context", {})
    remote = {}
    for entry in files:
        path = entry.get("path", "")
        if path.startswith(REMOTE_PREFIX):
            remote[path[len(REMOTE_PREFIX):]] = entry.get("uid", "")
        # Other entries (e.g. src/.vercel/output/config.json) are build
        # output artifacts, not site files; ignore them.
    truncated = bool(context.get("truncated")) or bool(
        context.get("omittedFiles")) or bool(context.get("incompleteDirectories"))
    return remote, truncated


def local_files():
    result = {}
    for root, _dirs, names in os.walk(SITE_DIR):
        for name in names:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, SITE_DIR).replace(os.sep, "/")
            with open(full, "rb") as fh:
                data = fh.read()
            result[rel] = {
                "sha": hashlib.sha1(data).hexdigest(),
                "size": len(data),
            }
    return result


def upload_file(rel, sha, size):
    with open(os.path.join(SITE_DIR, rel), "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")
    args = {
        "requestBody": b64,
        "xVercelDigest": sha,
        "contentLength": size,
        "teamId": TEAM_ID,
    }
    # Pre-flight: refuse to even attempt the call if the argv would not fit.
    payload_len = len(json.dumps(args).encode("utf-8"))
    if payload_len > MAX_ARG_BYTES:
        raise ValueError(
            f"file {rel} ({size} bytes) needs a {payload_len} byte upload "
            f"payload, over the {MAX_ARG_BYTES} byte CLI argument limit"
        )
    res = call_vercel("upload_file", args, timeout=180)
    log(f"uploaded {rel} ({size} bytes, sha {sha[:8]})")
    return res


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def verify_live():
    """Return (ok, details). Retries while the edge may still serve the old copy."""
    details = {}
    for attempt in range(1, VERIFY_ATTEMPTS + 1):
        try:
            status, home = fetch(SITE_URL + "/")
            details["home_status"] = status
            details["home_has_new"] = all(m in home for m in HOME_MUST_CONTAIN)
            details["home_has_old"] = any(m in home for m in HOME_MUST_NOT_CONTAIN)
            if details["home_has_new"] and not details["home_has_old"]:
                try:
                    gstatus, guide = fetch(SITE_URL + "/guia/")
                    details["guide_status"] = gstatus
                    details["guide_has_date"] = all(m in guide for m in GUIDE_MUST_CONTAIN)
                except Exception as exc:  # noqa: BLE001 - report, keep retrying
                    details["guide_error"] = str(exc)
                    details["guide_has_date"] = False
                if details.get("guide_has_date"):
                    details["attempt"] = attempt
                    return True, details
        except Exception as exc:  # noqa: BLE001 - report, keep retrying
            details["fetch_error"] = str(exc)
        log(f"live verification attempt {attempt}/{VERIFY_ATTEMPTS} not yet matching; retrying...")
        if attempt < VERIFY_ATTEMPTS:
            time.sleep(VERIFY_INTERVAL_S)
    details["attempt"] = VERIFY_ATTEMPTS
    return False, details


def main():
    check_only = "--check-only" in sys.argv
    log(f"site dir: {SITE_DIR}")

    deploy_id = get_latest_production_deployment_id()
    log(f"current production deployment: {deploy_id}")
    remote, truncated = list_remote_files(deploy_id)
    log(f"remote tree: {len(remote)} files (truncated={truncated})")
    local = local_files()
    log(f"local files: {len(local)}")

    changed = []
    for rel, info in sorted(local.items()):
        if truncated and rel not in remote:
            # Tree was partial: an unlisted file may still exist remotely;
            # uploading it again is safe, so treat it as changed.
            changed.append(rel)
        elif rel not in remote or remote[rel] != info["sha"]:
            changed.append(rel)
    removed = sorted(set(remote) - set(local))
    if removed:
        log(f"files present remotely but not locally (will be dropped): {removed}")

    summary = {
        "current_production_deployment": deploy_id,
        "local_files": len(local),
        "remote_files": len(remote),
        "changed": changed,
        "removed": removed,
    }
    if not changed:
        summary["action"] = "nothing to deploy"
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    log(f"changed files ({len(changed)}): {changed}")
    if check_only:
        summary["action"] = "check-only"
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    # Pre-flight: make sure every changed file can be uploaded through the
    # connector CLI before uploading anything (no partial state).
    blocked = []
    for rel in changed:
        info = local[rel]
        with open(os.path.join(SITE_DIR, rel), "rb") as fh:
            b64_len = len(base64.b64encode(fh.read()))
        est = b64_len + 200  # JSON wrapper overhead (requestBody, digest, sizes)
        if est > MAX_ARG_BYTES:
            blocked.append({
                "file": rel, "size": info["size"],
                "base64_chars": b64_len, "limit": MAX_ARG_BYTES,
            })
    if blocked:
        summary["action"] = "blocked"
        summary["blocked_files"] = blocked
        summary["error"] = (
            "The connector CLI takes tool arguments as a single command-line "
            "argument (Linux MAX_ARG_STRLEN is 131072 bytes), so a file whose "
            "base64 upload payload exceeds the limit cannot be uploaded with "
            "upload_file. No file was uploaded and no deployment was created."
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 2

    for rel in changed:
        info = local[rel]
        upload_file(rel, info["sha"], info["size"])

    files = [{"file": rel, "sha": info["sha"], "size": info["size"]}
             for rel, info in sorted(local.items())]
    res = call_vercel("create_deployment", {
        "requestBody": {
            "name": PROJECT_NAME,
            "project": PROJECT_ID,
            "target": "production",
            "files": files,
        },
        "teamId": TEAM_ID,
    }, timeout=120)
    new_id = res.get("id")
    new_url = res.get("url")
    summary["new_deployment_id"] = new_id
    summary["new_deployment_url"] = new_url
    log(f"deployment created: {new_id} ({new_url})")
    if not new_id:
        summary["action"] = "create_deployment returned no id"
        summary["raw"] = res
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 1

    deadline = time.time() + POLL_TIMEOUT_S
    state = None
    while time.time() < deadline:
        dep = call_vercel("get_deployment", {"idOrUrl": new_id, "teamId": TEAM_ID})
        state = dep.get("readyState") or dep.get("state")
        log(f"deployment {new_id} state: {state}")
        if state in ("READY", "ERROR", "CANCELED"):
            break
        time.sleep(POLL_INTERVAL_S)
    summary["final_state"] = state
    if state != "READY":
        summary["action"] = "deployment did not become READY"
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 3

    ok, details = verify_live()
    summary["verification"] = details
    if not ok:
        summary["action"] = "live verification failed"
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 4

    summary["action"] = "deployed and verified live"
    summary["live_url"] = SITE_URL
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
