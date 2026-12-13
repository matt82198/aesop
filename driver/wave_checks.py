"""Machine-readable facts for wave integration, repair routing, and Git reports."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
from receipt_common import judge_shard_count

if __package__:
    from .proc_util import run_shell_bounded
else:
    from proc_util import run_shell_bounded

# Only recognize a direct runner invocation. Shell pipelines and wrappers have
# their own exit semantics and require an explicit shardMode on the item.
SHARD_COMMAND = re.compile(
    r"(?:python(?:3(?:\.\d+)?)?|py(?: -3)?)\s+(?:\./)?tools/ci_shard_runner\.py"
    r"\s+\d+\s+\d+(?:\s+[A-Za-z0-9_./=-]+)*"
)
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_SCRUBBED_GIT_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
})


def shard_facts(stdout, exit_code, mode, expected=None):
    if mode not in ("unittest", "pytest"):
        raise ValueError("unknown shard mode")
    if expected is not None and (type(expected) is not int or expected < 0):
        raise ValueError("expectedTests must be a nonnegative integer")
    code, reason, record = judge_shard_count(stdout, mode == "pytest")
    if expected is not None and record and record[1] != expected:
        reason = "completion record disagrees with collection count"
        code = 1
    green = exit_code == 0 and code == 0
    return {"green": green, "passed": record[2] if green else None,
            "skipped": record[3] if green else None, "failed": 0 if green else None,
            "exitCode": exit_code, "reason": (f"process exited {exit_code}" if exit_code else reason)}


def run_item_gate(driver, item, cwd):
    command = item["testCmd"]
    result = driver.run_command(command, cwd=cwd)
    if "shardMode" not in item and not SHARD_COMMAND.fullmatch(command.strip()):
        return result, None
    mode = item.get("shardMode", "pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest")
    facts = shard_facts(result.stdout, result.exit_code, mode, item.get("expectedTests"))
    return result, facts


def owner_paths(log, items):
    owners = {}
    for item in items:
        for path in item.get("ownsFiles", []):
            owners.setdefault(path.replace("\\", "/"), set()).add(item["slug"])
    # Bound attribution to one failing node, the scope proved by the replay.
    nodes = re.findall(r"^FAILED ([^\r\n]+?\.py)::([^\s]+)", log, re.M)
    if len(set(nodes)) != 1:
        return []
    paths = [nodes[0][0], *re.findall(r"^([A-Za-z0-9_./\\-]+\.py):\d+:", log, re.M)]
    hits = [owners.get(path.replace("\\", "/"), set()) for path in paths]
    unique = set().union(*(hit for hit in hits if len(hit) == 1))
    return sorted(unique) if len(unique) == 1 else []


def git_output(repo, *args):
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_GIT_ENV}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20).stdout


def repo_head(repo):
    try:
        value = git_output(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return value if OID.fullmatch(value) else None


def git_facts(repo, base, head):
    if not OID.fullmatch(head or "") or (base is not None and not OID.fullmatch(base)):
        raise ValueError("expected full commit object ID")
    if git_output(repo, "cat-file", "-t", head).strip() != b"commit":
        raise ValueError("head must identify a commit")
    headers = git_output(repo, "cat-file", "-p", head).partition(b"\n\n")[0]
    parents = re.findall(rb"^parent ([0-9a-f]+)$", headers, re.M)
    if parents:
        names = git_output(repo, "diff", "--no-renames", "--name-only", "-z", parents[0].decode("ascii"), head)
    else:
        names = git_output(repo, "ls-tree", "-r", "--name-only", "-z", head)
    count = None
    if base is not None:
        git_output(repo, "merge-base", "--is-ancestor", base, head)
        count = int(git_output(repo, "rev-list", "--count", f"{base}..{head}"))
    return {"base": base, "sha": head, "fileCount": names.count(b"\0"),
            "newCommitCount": count, "oneCommit": count == 1 if count is not None else None}


def item_self_check(item, root, run_command=run_shell_bounded):
    """Execute the manifest command and verify the build report against the write root."""
    cwd = root / item.get("workDir", ".")
    files = item.get("filesWritten")
    missing = []
    error = None
    try:
        code = run_command(item["selfCheckCmd"], cwd=str(cwd)).exit_code
    except (OSError, subprocess.SubprocessError) as exc:
        return {"exitCode": None, "missingFiles": [], "error": str(exc)}
    if not isinstance(files, list) or not all(isinstance(f, str) and f for f in files):
        error = "invalid filesWritten report"
    else:
        for name in files:
            try:
                path = (root / name).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    missing.append(name)
            except (OSError, ValueError, RuntimeError):
                missing.append(name)
    return {"exitCode": code, "missingFiles": missing, "error": error}


def self_check_passed(facts):
    return facts["exitCode"] == 0 and not facts["missingFiles"] and facts["error"] is None


def _manifest_owners(manifest):
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    rows = manifest["owners"] if "owners" in manifest else manifest["items"]
    if not isinstance(rows, list):
        raise ValueError("owners must be an array")
    return rows


def grade_suite(process, command, manifest):
    """Grade one command independently of other commands in the batch."""
    if SHARD_COMMAND.fullmatch(command.strip()):
        suite = shard_facts(process.stdout, process.exit_code, "pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest")
    else:
        suite = {"green": process.exit_code == 0, "exitCode": process.exit_code, "passed": None, "failed": None}
    if suite["green"]:
        return {**suite, "failingItems": [], "detail": ""}
    output = "\n".join((process.stdout, process.stderr))
    return {**suite, "failingItems": owner_paths(output, _manifest_owners(manifest)), "detail": suite.get("reason") or output[-2000:]}


def batch_self_checks(manifest, bash=None):
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    if "owners" in manifest and not isinstance(manifest["owners"], list):
        raise ValueError("owners must be an array")
    commands = manifest.get("integrationCmds")
    if "integrationCmds" in manifest:
        if "integrationCmd" in manifest or not isinstance(commands, list) or not commands:
            raise ValueError("supply one integrationCmd or a nonempty integrationCmds array")
        if not all(isinstance(cmd, str) and cmd.strip() for cmd in commands):
            raise ValueError("integrationCmds entries must be nonempty strings")
        if not isinstance(manifest.get("owners"), list):
            raise ValueError("integrationCmds requires an owners array")
    if "integrationCmd" in manifest and (not isinstance(manifest["integrationCmd"], str) or not manifest["integrationCmd"].strip()):
        raise ValueError("integrationCmd must be a nonempty string")
    root = Path(manifest["workDir"]).resolve(strict=True)
    items = manifest["items"]
    slugs = [item["slug"] for item in items]
    if (not all(isinstance(s, str) and s for s in slugs) or len(set(slugs)) != len(items)
            or not all(isinstance(i["selfCheckCmd"], str) and i["selfCheckCmd"].strip() for i in items)):
        raise ValueError("self-checks require unique manifest slugs and nonempty commands")
    post = manifest.get("postBuild")
    if "postBuild" in manifest and (not isinstance(post, dict) or not isinstance(post.get("cmd"), str) or not post["cmd"].strip()
            or not isinstance(post.get("afterItems"), list) or not post["afterItems"]
            or any(not isinstance(s, str) or s not in set(slugs) for s in post["afterItems"])):
        raise ValueError("postBuild requires nonempty cmd and known afterItems slugs")
    def run(command, cwd, timeout_s=120):
        return run_shell_bounded([bash, "-c", command] if bash else command, cwd=cwd, timeout_s=timeout_s)

    with ThreadPoolExecutor() as pool:
        futures = {item["slug"]: pool.submit(item_self_check, item, root, run) for item in items}
        checks = {slug: {"slug": slug, **future.result()} for slug, future in futures.items()}
    post_exit = run(post["cmd"], cwd=str(root), timeout_s=900).exit_code if (post and all(self_check_passed(checks[s]) for s in post["afterItems"])) else None
    result = {"checks": checks, "postBuildExit": post_exit}

    def run_suite(command):
        return grade_suite(run(command, cwd=str(root), timeout_s=900), command, manifest)

    if commands is not None:
        first = [run_suite(commands[0])]
        with ThreadPoolExecutor() as pool:
            suites = first + list(pool.map(run_suite, commands[len(first):]))
        result["integrations"] = [{"index": i, "command": commands[i], **s} for i, s in enumerate(suites)]
    elif "integrationCmd" in manifest:
        result["integration"] = run_suite(manifest["integrationCmd"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    shard = sub.add_parser("shard")
    shard.add_argument("--log", required=True, type=Path)
    shard.add_argument("--exit-code", required=True, type=int)
    shard.add_argument("--mode", choices=["unittest", "pytest"],
                       default="pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest")
    shard.add_argument("--expected", type=int)
    git = sub.add_parser("git")
    git.add_argument("--repo", default=".")
    git.add_argument("--base")
    git.add_argument("--head", required=True)
    owners = sub.add_parser("owners")
    owners.add_argument("--log", required=True, type=Path)
    owners.add_argument("--manifest", required=True, type=Path)
    checks = sub.add_parser("self")
    checks.add_argument("--manifest", required=True, type=Path)
    checks.add_argument("--bash", help="use the invoking Workflow Bash executable")
    checks.add_argument("--url-encoded", action="store_true", help="input is percent-encoded UTF-8 JSON")
    args = parser.parse_args()
    try:
        if args.command == "git":
            value = git_facts(args.repo, args.base, args.head)
        elif args.command in ("owners", "self"):
            payload = (sys.stdin.buffer.read().decode("utf-8") if hasattr(sys.stdin, "buffer") else sys.stdin.read()) if str(args.manifest) == "-" else args.manifest.read_text(encoding="utf-8")
            if args.command == "self" and args.url_encoded:
                payload = unquote(payload, errors="strict")
            manifest = json.loads(payload)
            if args.command == "self":
                value = batch_self_checks(manifest, args.bash)
            else:
                value = {"failingItems": owner_paths(args.log.read_text(encoding="utf-8", errors="replace"), _manifest_owners(manifest))}
        else:
            value = shard_facts(args.log.read_text(encoding="utf-8", errors="replace"), args.exit_code, args.mode, args.expected)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        print(f"wave check failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(value))
    if args.command == "self":
        suites = [value.get("integration", {}), *value.get("integrations", [])]
        return int(not all(self_check_passed(row) for row in value["checks"].values())
                   or value.get("postBuildExit") not in (None, 0)
                   or any(suite.get("green") is False for suite in suites))
    return 1 if value.get("green") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
