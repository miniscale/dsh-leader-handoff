"""Apply a consecutive, conflict-free upstream prefix in an isolated clone.

Only this trusted script (never upstream code) runs in the write-token job.
The user's installed plugin checkout is never reset, checked out, or cleaned.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

STATE = ".upstream-sync.json"
UPSTREAM = "BlueOcean3214/dsh-handoff-session"
MANAGED = {"index.js", "client.js", "README.md", "icon.svg", "screenshots.json",
           "locale/en.json", "locale/zh.json"}
IGNORED = {"selftest.mjs", "client-selftest.mjs", "package-lock.json", "pnpm-lock.yaml"}


def git(repo, *args, data=None, check=True):
    command = ["git", "-c", "core.hooksPath=" + str(Path(repo) / ".no-hooks")]
    if os.environ.get("GH_TOKEN"):
        command += ["-c", "credential.helper=", "-c",
                    "credential.https://github.com.helper=!gh auth git-credential"]
    result = subprocess.run(command + list(args), cwd=repo, input=data,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=120)
    if check and result.returncode:
        raise RuntimeError("git " + args[0] + ": " + result.stderr.decode("utf-8", "replace")[-2000:])
    return result


def text(repo, *args):
    return git(repo, *args).stdout.decode("utf-8").strip()


def read_state(repo, revision=None):
    data = (git(repo, "show", revision + ":" + STATE).stdout if revision
            else (Path(repo) / STATE).read_bytes())
    state = json.loads(data)
    if (state.get("repository") != UPSTREAM or state.get("branch") != "main"
            or not re.fullmatch(r"[0-9a-f]{40}", state.get("commit", ""))):
        raise ValueError("Invalid upstream configuration")
    return state


def managed(path):
    return path in MANAGED or bool(re.fullmatch(r"assets/screenshots/[A-Za-z0-9_-][A-Za-z0-9_.-]*\.png", path))


def policy(repo, parent, commit, paths):
    selected, ignored, blocked = [], [], []
    for path in paths:
        if managed(path):
            selected.append(path)
        elif path in IGNORED or path.startswith(("docs/", "market/")):
            ignored.append(path)
        elif path == "package.json":
            try:
                old = json.loads(git(repo, "show", parent + ":package.json").stdout)
                new = json.loads(git(repo, "show", commit + ":package.json").stdout)
                old.pop("version", None)
                new.pop("version", None)
                (ignored if old == new else blocked).append(path)
            except (ValueError, RuntimeError):
                blocked.append(path)
        else:
            # Workflows, dependencies, patch configuration and unknown paths need review.
            blocked.append(path)
    return selected, ignored, blocked


def check_modes(repo, revision, paths):
    for path in paths:
        row = text(repo, "ls-tree", revision, "--", path)
        if row and not row.startswith("100644 blob "):
            raise ValueError("Unsafe file mode: " + path)


def prepare(source, output, upstream_url=None, target="main"):
    source, output = Path(source).resolve(), Path(output).resolve()
    state = read_state(source)
    if output.exists():
        raise ValueError("Output directory must not already exist")
    if text(source, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Commit tracked local changes before synchronizing")
    output.mkdir(parents=True)
    candidate = output / "candidate"
    # Set this before the initial checkout. Otherwise Windows may materialize
    # CRLF files that fail the --index precondition even for clean patches.
    git(source, "clone", "--quiet", "--config", "core.autocrlf=false", "--no-hardlinks", str(source), str(candidate))
    git(candidate, "config", "user.name", "upstream-sync[bot]")
    git(candidate, "config", "user.email", "upstream-sync@users.noreply.github.com")
    git(candidate, "config", "commit.gpgsign", "false")
    git(candidate, "checkout", "-b", "sync-candidate")
    base = text(candidate, "rev-parse", "HEAD")
    git(candidate, "fetch", "--no-tags", upstream_url or "https://github.com/" + UPSTREAM + ".git", target)
    tip = text(candidate, "rev-parse", "FETCH_HEAD")
    report = {"base": base, "tip": tip, "cursor": state["commit"], "applied": [], "blocked": None}
    if git(candidate, "merge-base", "--is-ancestor", state["commit"], tip, check=False).returncode:
        report["blocked"] = {"commit": tip, "reason": "Upstream history diverged; review the baseline"}
        commits = []
    else:
        commits = text(candidate, "rev-list", "--reverse", "--first-parent", state["commit"] + ".." + tip).splitlines()
        # A baseline on a merged side branch is not a first-parent checkpoint.
        if commits and text(candidate, "show", "-s", "--format=%P", commits[0]).split()[:1] != [state["commit"]]:
            report["blocked"] = {"commit": tip, "reason": "Baseline is not on the first-parent chain"}
            commits = []
    for commit in commits:
        parent = text(candidate, "rev-parse", commit + "^1")
        paths = git(candidate, "diff", "--name-only", "--no-renames", "-z", parent, commit).stdout.decode("utf-8").rstrip("\0").split("\0")
        paths = [p for p in paths if p]
        selected, ignored, blocked = policy(candidate, parent, commit, paths)
        if blocked:
            report["blocked"] = {"commit": commit, "reason": "Protected or unknown paths need review", "paths": blocked}
            break
        try:
            check_modes(candidate, commit, selected)
            patch = git(candidate, "diff", "--binary", "--full-index", "--no-renames", parent, commit, "--", *selected).stdout if selected else b""
            applied = git(candidate, "apply", "--3way", "--index", "--whitespace=nowarn", data=patch, check=False) if patch else None
            if applied and applied.returncode:
                # Only reset our newly-created, owned candidate, never source.
                if candidate.parent != output or candidate == source:
                    raise ValueError("Unexpected candidate directory")
                git(candidate, "reset", "--hard", "HEAD")
                report["blocked"] = {"commit": commit, "reason": "Three-way application failed", "paths": selected,
                                     "detail": applied.stderr.decode("utf-8", "replace")[-1000:]}
                break
        except ValueError as error:
            report["blocked"] = {"commit": commit, "reason": str(error)}
            break
        state["commit"] = commit
        (candidate / STATE).write_bytes((json.dumps(state, indent=2) + "\n").encode("utf-8"))
        git(candidate, "add", "--", STATE)
        subject = text(candidate, "show", "-s", "--format=%s", commit)
        git(candidate, "commit", "--quiet", "-m", "sync: " + subject,
            "-m", "Upstream-Commit: " + commit)
        report["applied"].append({"commit": commit, "subject": subject, "ignored": ignored})
        report["cursor"] = commit
    report["head"] = text(candidate, "rev-parse", "HEAD")
    report["tree"] = text(candidate, "rev-parse", "HEAD^{tree}")
    report["status"] = "blocked" if report["blocked"] else "updated" if report["applied"] else "unchanged"
    if report["applied"]:
        git(candidate, "bundle", "create", str(output / "candidate.bundle"), "refs/heads/sync-candidate", "^" + base)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def publish(source, artifact):
    source, artifact = Path(source).resolve(), Path(artifact).resolve()
    report = json.loads((artifact / "report.json").read_text(encoding="utf-8"))
    for field in ("base", "head", "tip", "cursor", "tree"):
        if not re.fullmatch(r"[0-9a-f]{40}", report.get(field, "")):
            raise ValueError("Invalid report field: " + field)
    if report["head"] == report["base"]:
        return report
    if text(source, "rev-parse", "HEAD") != report["base"]:
        raise ValueError("The tested base is no longer checked out")
    git(source, "fetch", "--no-tags", "origin", "main")
    if text(source, "rev-parse", "FETCH_HEAD") != report["base"]:
        raise ValueError("main advanced during testing; next run must rebuild without force-pushing")
    bundle = artifact / "candidate.bundle"
    git(source, "bundle", "verify", str(bundle))
    git(source, "fetch", "--no-tags", str(bundle), "refs/heads/sync-candidate")
    head = text(source, "rev-parse", "FETCH_HEAD")
    if head != report["head"] or text(source, "rev-parse", head + "^{tree}") != report["tree"]:
        raise ValueError("Artifact does not match tested tree")
    git(source, "merge-base", "--is-ancestor", report["base"], head)
    paths = git(source, "diff", "--name-only", "--no-renames", "-z", report["base"], head).stdout.decode("utf-8").rstrip("\0").split("\0")
    if any(p != STATE and not managed(p) for p in paths):
        raise ValueError("Artifact contains protected paths")
    check_modes(source, head, paths)
    old, new = read_state(source), read_state(source, head)
    old["commit"] = report["cursor"]
    if new != old:
        raise ValueError("Artifact changed upstream policy")
    # Normal fast-forward push: a concurrent main update is rejected by Git.
    git(source, "push", "origin", head + ":refs/heads/main")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["prepare", "publish"])
    parser.add_argument("--source", default=".")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    report = (prepare(args.source, args.output) if args.operation == "prepare"
              else publish(args.source, args.output))
    print(json.dumps(report, ensure_ascii=True))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("## Upstream sync\n\n```json\n" + json.dumps(report, indent=2, ensure_ascii=True) + "\n```\n")
    if args.operation == "publish" and report["blocked"]:
        raise SystemExit("Stopped at the first blocked commit; see the run summary")


if __name__ == "__main__":
    main()
