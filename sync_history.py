#!/usr/bin/env python3
"""This script allows easy syncing of the smoke tests' GitHub artifacts to another place

GitHub deletes artifacts after 90 days. This script looks at every artifact GitHub still has and
copies the ones the destination doesn't have yet. I.e. it is idempotent, and future runs can heal
previous runs that may have failed.

The script arranges the smoke tests in this layout:
    night=<YYYY-MM-DD>/suite=<slug>/<event>-<run_id>-<attempt_no>.json         CTRF report
    night=<YYYY-MM-DD>/suite=<slug>/<event>-<run_id>-<attempt_no>.log.gz       tempest.log
    night=<YYYY-MM-DD>/suite=<slug>/<event>-<run_id>-<attempt_no>.subunit.gz   subunit stream (.stestr/0)

night is the UTC date the run was created. When a run is re-run, a second attempt is created, and
its files go in the same night folder as the first attempt's.

Usage:
    python3 -I sync_history.py --repo ChameleonCloud/tempest_smoke_tests --dest s3://smoke-test-results
    python3 -I sync_history.py --repo ChameleonCloud/tempest_smoke_tests --dest ./history --dry-run

The script needs the gh CLI setup with access to the provided repo. In the S3 case, it also needs the
AWS CLI v2 setup locally. It also needs AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY set as environment
variables to authenticate with S3.
"""

import argparse
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MB = 1024 * 1024


@dataclass(frozen=True)
class Kind:
    suffix: str  # artifact name suffix
    ext: str  # file extension in the bucket
    content_type: str
    member: str | None  # file inside the artifact zip; None means "the only file"
    max_size: int  # refuse anything bigger, uncompressed


KINDS = {
    "ctrf": Kind("-ctrf-report", "json", "application/json", "ctrf-report.json", 16 * MB),
    "log": Kind("-tempest.log", "log.gz", "application/gzip", "tempest.log", 64 * MB),
    "subunit": Kind("-subunit", "subunit.gz", "application/gzip", None, 64 * MB),
}
EXT_TO_KIND = {k.ext: name for name, k in KINDS.items()}

KEY_RE = re.compile(
    r"^night=(\d{4}-\d\d-\d\d)/suite=([a-z0-9_]+)/"
    r"([a-z_]+)-(\d+)-(\d+)\.(json|log\.gz|subunit\.gz)$"
)
SLUG_RE = re.compile(r"^[a-z0-9_]+$")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
# Only results from the smoke test workflows themselves.
RUN_PATH_RE = re.compile(r"^\.github/workflows/(run_tests|test_[a-z0-9_]+)\.ya?ml$")
EVENTS = {"schedule", "workflow_dispatch"}


class GhError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def warn(message):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning::{escaped}", flush=True)
    else:
        print(f"warning: {message}", file=sys.stderr, flush=True)


def gh_download(*args, timeout=120, retries=2) -> bytes:
    """Run `gh api` and return its output as bytes. Raises GhError with the HTTP status if there
    is one.

    Server errors (5xx) are retried after a short wait.
    """
    for attempt in range(retries + 1):
        proc = subprocess.run(["gh", "api", *args], capture_output=True, timeout=timeout)
        if proc.returncode == 0:
            return proc.stdout
        err = proc.stderr.decode(errors="replace").strip()
        m = re.search(r"HTTP (\d{3})", err)
        status = int(m.group(1)) if m else None
        if status is None or status < 500 or attempt == retries:
            raise GhError(err or f"gh api {args[0]} failed", status)
        time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable: the last attempt returns or raises")


def gh_api(*args, timeout=120) -> str:
    return gh_download(*args, timeout=timeout).decode()


def slug(artifact_name, suffix):
    name = artifact_name[: -len(suffix)]
    s = name.lower().replace(" image tests", "_images").replace("@", "_")
    return s if SLUG_RE.fullmatch(s) else None


def night_from_iso(timestamp):
    return datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").date().isoformat()


def attempt_of(starts, created):
    """The attempt an artifact came from: the latest one that started before it was uploaded."""
    return max((n for n, start in enumerate(starts, 1) if start <= created), default=1)


def key_for(night, suite, event, run_id, attempt, kind):
    key = f"night={night}/suite={suite}/{event}-{run_id}-{attempt}.{KINDS[kind].ext}"
    if not KEY_RE.fullmatch(key):
        raise ValueError(f"bad key {key!r}")
    return key


def strip_ctrf(raw):
    """Keep only the test results; drop what the GitHub reporter adds."""
    results = json.loads(raw)["results"]
    if not isinstance(results, dict) or not isinstance(results.get("summary"), dict):
        raise ValueError("no results.summary")
    if not isinstance(results.get("tests"), list):
        raise ValueError("no results.tests")
    for test in results["tests"]:
        if not isinstance(test, dict) or not isinstance(test.get("name"), str):
            raise ValueError("malformed test entry")
        test.pop("insights", None)
    kept = {k: results[k] for k in ("tool", "summary", "tests", "environment") if k in results}
    return json.dumps({"results": kept}).encode()


def read_member(blob, kind):
    if not blob.startswith(b"PK\x03\x04"):
        raise ValueError("not a zip file")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        names = [i.filename for i in infos]
        member = KINDS[kind].member
        if member is not None and member in names:
            info = infos[names.index(member)]
        elif len(infos) == 1:
            info = infos[0]
        else:
            raise ValueError(f"unexpected zip contents {names[:5]}")
        if info.file_size > KINDS[kind].max_size:
            raise ValueError(f"{info.filename} is {info.file_size} bytes")
        return z.read(info)


# --- destinations -------------------------------------------------------------------------------


class LocalDest:
    def __init__(self, path):
        self.root = Path(path)

    def __str__(self):
        return str(self.root)

    def keys(self):
        if not self.root.is_dir():
            return []
        return [p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()]

    def put(self, staging, kinds):
        for src in sorted(staging.rglob("*")):
            dst = self.root / src.relative_to(staging)
            if src.is_file() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)


class S3Dest:
    def __init__(self, url):
        bucket, _, prefix = url[len("s3://") :].partition("/")
        if not bucket:
            raise SystemExit(f"error: no bucket in {url}")
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""

    def __str__(self):
        return f"s3://{self.bucket}/{self.prefix}"

    def keys(self):
        cmd = ["aws", "s3api", "list-objects-v2", "--bucket", self.bucket, "--output", "json"]
        if self.prefix:
            cmd += ["--prefix", self.prefix]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            raise SystemExit(f"error: listing {self} failed: {proc.stderr.strip()}")
        keys = [obj["Key"] for obj in (json.loads(proc.stdout or "{}").get("Contents") or [])]
        return [k[len(self.prefix) :] for k in keys if k.startswith(self.prefix)]

    def put(self, staging, kinds):
        for kind in kinds:
            k = KINDS[kind]
            cmd = ["aws", "s3", "cp", str(staging), str(self), "--recursive", "--only-show-errors",
                   "--exclude", "*", "--include", f"*.{k.ext}", "--content-type", k.content_type]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
            if proc.returncode != 0:
                raise SystemExit(f"error: uploading {kind} files failed: {proc.stderr.strip()}")


# --- GitHub ---------------------------------------------------------------------------------------


def list_artifacts(repo):
    """{(suite, run_id, kind): [(artifact_id, created_at), ...]}, one entry per attempt."""
    jq = (".artifacts[] | [.id, .name, .expired, .created_at, .workflow_run.id,"
          " .workflow_run.head_branch, .workflow_run.repository_id,"
          " .workflow_run.head_repository_id] | @json")
    out = gh_api("--paginate", f"repos/{repo}/actions/artifacts?per_page=100", "--jq", jq, timeout=600)
    found = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        art_id, name, expired, created, run_id, branch, repo_id, head_repo_id = json.loads(line)

        if expired or not run_id or branch != "main" or repo_id != head_repo_id:
            continue
        for kind, k in KINDS.items():
            if name.endswith(k.suffix):
                suite = slug(name, k.suffix)
                if suite is None:
                    warn(f"skipping artifact {art_id}: can't make a suite name from {name!r}")
                    break
                found.setdefault((suite, run_id, kind), []).append((art_id, created))
                break
    for arts in found.values():
        arts.sort()
    return found


class Runs:
    """Cached workflow run lookups."""

    def __init__(self, repo):
        self.repo = repo
        self.cache = {}

    def get(self, run_id):
        """{'event', 'night', 'starts'} for a smoke test run on main, or None for anything else.

        starts holds each attempt's start time, first attempt first.
        """
        if run_id not in self.cache:
            self.cache[run_id] = self._lookup(run_id)
        return self.cache[run_id]

    def _lookup(self, run_id):
        jq = ("[.path, .event, .created_at, .run_attempt, .head_branch, .repository.id,"
              " .head_repository.id] | @json")
        try:
            out = gh_api(f"repos/{self.repo}/actions/runs/{run_id}", "--jq", jq)
        except GhError as e:
            if e.status in (404, 410):
                return None
            raise
        path, event, created, attempts, branch, repo_id, head_repo_id = json.loads(out)
        if not RUN_PATH_RE.fullmatch(path or "") or event not in EVENTS:
            return None
        if branch != "main" or repo_id != head_repo_id:
            return None
        starts = [created]
        if attempts and attempts > 1:
            starts = [
                gh_api(f"repos/{self.repo}/actions/runs/{run_id}/attempts/{n}",
                       "--jq", ".run_started_at").strip()
                for n in range(1, attempts + 1)
            ]
        # A re-run keeps the run's created_at, so every attempt shares the first attempt's night.
        return {"event": event, "night": night_from_iso(created), "starts": starts}


def rate_remaining(repo):
    # (limit, remaining) GitHub API requests this hour, from a real response's headers.
    out = gh_api("-i", f"repos/{repo}/actions/artifacts?per_page=1")

    headers = {}
    for line in out.splitlines()[1:]:
        if not line.strip():
            break
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    try:
        return int(headers["x-ratelimit-limit"]), int(headers["x-ratelimit-remaining"])
    except (KeyError, ValueError):
        return None, None


# --- main -----------------------------------------------------------------------------------------


def parse_args(argv):
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--repo", required=True, help="OWNER/REPO")
    p.add_argument("--dest", required=True, help="s3://BUCKET[/PREFIX] or a local folder")
    p.add_argument("--dry-run", action="store_true", help="list what's missing; download nothing")
    p.add_argument("--max-downloads", type=int, default=400, help="stop after this many (default 400)")
    p.add_argument("--min-remaining", type=int, default=300,
                   help="stop when fewer GitHub API requests than this are left (default 300)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if not REPO_RE.fullmatch(args.repo):
        raise SystemExit(f"error: --repo must be OWNER/REPO, got {args.repo!r}")

    if args.dest.startswith("s3://"):
        if not (os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY")):
            warn("AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY not set; nothing synced")
            return 0
        if not shutil.which("aws"):
            raise SystemExit("error: the AWS CLI (aws) isn't installed")
        dest = S3Dest(args.dest)
    else:
        dest = LocalDest(args.dest)

    limit, remaining = rate_remaining(args.repo)
    print(f"GitHub API: {remaining} of {limit} requests left this hour")

    # What the destination already has: (suite, run_id, kind) -> attempts.
    have = {}
    for key in dest.keys():
        m = KEY_RE.fullmatch(key)
        if m:
            _night, suite, _event, run_id, attempt, ext = m.groups()
            have.setdefault((suite, int(run_id), EXT_TO_KIND[ext]), set()).add(int(attempt))

    # Telling which attempt made an artifact takes a run lookup, so compare counts first and only
    # look up runs with more artifacts on GitHub than files here. (This misses a re-run only if
    # the sync stays broken until the first attempt's artifacts expire.)
    artifacts = list_artifacts(args.repo)
    missing = sorted((g for g, arts in artifacts.items() if len(have.get(g, ())) < len(arts)),
                     key=lambda g: artifacts[g][0])
    n_have = sum(len(a) for a in have.values())
    n_github = sum(len(a) for a in artifacts.values())
    n_missing = sum(len(artifacts[g]) - len(have.get(g, ())) for g in missing)
    print(f"{dest}: {n_have} files already there; GitHub has {n_github} artifacts, "
          f"{n_missing} not synced yet")

    runs = Runs(args.repo)
    counts = {kind: {"synced": 0, "skipped": 0, "left": 0} for kind in KINDS}
    downloads = 0
    low = remaining is not None and remaining < args.min_remaining
    stopped = f"only {remaining} GitHub API requests left" if low else None
    checked_at = 0

    def out_of_budget():
        nonlocal stopped, checked_at, remaining
        if args.dry_run or stopped:
            return stopped
        if downloads >= args.max_downloads:
            stopped = f"reached --max-downloads {args.max_downloads}"
        elif downloads - checked_at >= 25:
            checked_at = downloads
            _, remaining = rate_remaining(args.repo)
            if remaining is not None and remaining < args.min_remaining:
                stopped = f"only {remaining} GitHub API requests left"
        return stopped

    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        for group in missing:
            suite, run_id, kind = group
            synced = have.setdefault(group, set())
            todo = len(artifacts[group]) - len(synced)
            # Check the budget before anything that costs a request, including the run lookup.
            if out_of_budget():
                counts[kind]["left"] += todo
                continue
            try:
                run = runs.get(run_id)
            except GhError as e:  # not cached, so a later item or the next sync tries again
                warn(f"looking up run {run_id} failed: {e}")
                counts[kind]["left"] += todo
                continue
            if run is None:
                counts[kind]["skipped"] += todo
                continue

            for art_id, created in artifacts[group]:
                attempt = attempt_of(run["starts"], created)
                if attempt in synced:
                    continue
                synced.add(attempt)
                if args.dry_run:
                    counts[kind]["synced"] += 1
                    continue
                if out_of_budget():
                    counts[kind]["left"] += 1
                    continue

                downloads += 1
                where = f"artifact {art_id} ({suite}, run {run_id}, attempt {attempt}, {kind})"
                try:
                    blob = gh_download(f"repos/{args.repo}/actions/artifacts/{art_id}/zip",
                                       timeout=300)
                    data = read_member(blob, kind)
                    data = strip_ctrf(data) if kind == "ctrf" else gzip.compress(data, mtime=0)
                    key = key_for(run["night"], suite, run["event"], run_id, attempt, kind)
                except GhError as e:
                    if e.status != 410:  # 410: expired since we listed it
                        warn(f"{where}: download failed: {e}")
                    counts[kind]["skipped"] += 1
                    continue
                except (ValueError, KeyError, TypeError, zipfile.BadZipFile) as e:
                    warn(f"{where}: unusable: {e}")
                    counts[kind]["skipped"] += 1
                    continue

                path = staging / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                counts[kind]["synced"] += 1

        if not args.dry_run:
            kinds = [k for k in KINDS if counts[k]["synced"]]
            if kinds:
                dest.put(staging, kinds)

    report(dest, counts, downloads, stopped, args.dry_run)
    limit, remaining = rate_remaining(args.repo)
    print(f"GitHub API: {remaining} of {limit} requests left this hour")
    return 0


def report(dest, counts, downloads, stopped, dry_run):
    verb = "would sync" if dry_run else "synced"
    lines = [f"{verb} to {dest}:"]
    for kind, c in counts.items():
        lines.append(f"  {kind:8} {verb} {c['synced']}, skipped {c['skipped']}, left for later {c['left']}")
    if not dry_run:
        lines.append(f"  {downloads} downloads")
    if stopped:
        lines.append(f"  stopped early: {stopped}; the next run continues")
    print("\n".join(lines))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(f"### Smoke test history: {verb} to `{dest}`\n\n")
            f.write(f"| Type | {verb.capitalize()} | Skipped | Left for later |\n|---|---|---|---|\n")
            for kind, c in counts.items():
                f.write(f"| {kind} | {c['synced']} | {c['skipped']} | {c['left']} |\n")
            if stopped:
                f.write(f"\nStopped early: {stopped}. The next run continues.\n")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GhError as e:
        sys.exit(f"error: {e}")
