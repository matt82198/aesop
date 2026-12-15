"""Machine-readable facts for wave integration, repair routing, and Git reports."""
import argparse, json, os, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from receipt_common import judge_shard_count

if __package__:
    from .proc_util import run_shell_bounded
else:
    from proc_util import run_shell_bounded

_SHARD_PYTHON = (
    r"(?:([\"']?)(?:(?:[A-Za-z0-9_.:/\\-]*[/\\])?python(?:3(?:\.\d+)?)?(?:\.exe)?|py)\1"
    r"(?:[ \t]+(?:([\"']?)-(?:3(?:\.\d+)?(?:-\d+)?|[BbEdIiOqSsUuVv]+|--check-hash-based-pycs=[A-Za-z]+)\2|([\"']?)-[WX][A-Za-z0-9_.:=-]+\3|(?:-[WX]|--check-hash-based-pycs)[ \t]+([\"']?)[A-Za-z0-9_.:=-]+\4))*)"
)
# Only recognize a direct runner invocation (optionally quoted tokens, no shell chains/pipes).
SHARD_COMMAND = re.compile(
    _SHARD_PYTHON +
    r"[ \t]+(?:([\"']?)(?:(?:[A-Za-z0-9_.:/\\-]*[/\\])?tools[/\\]ci_shard_runner\.py|-m(?:tools\.)?ci_shard_runner)\5|([\"']?)-m\6[ \t]+([\"']?)tools\.ci_shard_runner\7)"
    r"[ \t]+([\"']?)\d+\8[ \t]+([\"']?)\d+\9(?:[ \t]+(?P<aq>[\"']?)[A-Za-z0-9_.:/\\=-]+(?P=aq))*", re.I
)
# Attached options can put any number of letters before the module name.
SHARD_REF = re.compile(r"ci_shard_runner", re.I)
# Only exempt a complete print of a literal flag. Never skip quoted shell fragments.
_SHARD_PRINT = re.compile(
    rf'''(?:"{re.escape(sys.executable)}"|python3?)[ \t]+-c[ \t]+"print\('-mci_shard_runner [0-9]+ [0-9]+'\)"'''
)
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
def _scrubbed_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
def _req(cond, msg):
    if not cond:
        raise ValueError(msg)
def _check_shard_opts(mode, expected):
    _req(mode in ("unittest", "pytest"), "unknown shard mode")
    _req(expected is None or (type(expected) is int and expected >= 0), "expectedTests must be a nonnegative integer")
def shard_facts(stdout, exit_code, mode, expected=None):
    _check_shard_opts(mode, expected)
    code, reason, record = judge_shard_count(stdout, mode == "pytest")
    if expected is not None and record and record[1] != expected:
        reason, code = "completion record disagrees with collection count", 1
    green = exit_code == 0 and code == 0
    return {"green": green, "passed": record[2] if green else None, "skipped": record[3] if green else None,
            "failed": 0 if green else None, "exitCode": exit_code,
            "reason": f"process exited {exit_code}" if exit_code else reason}
def _ambiguous_shard(command):
    cmd = command.strip()
    return SHARD_REF.search(cmd) is not None and not SHARD_COMMAND.fullmatch(cmd) and not _SHARD_PRINT.fullmatch(cmd)
def run_item_gate(driver, item, cwd):
    command, expected = item["testCmd"], item.get("expectedTests")
    mode = item.get("shardMode", "pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest")
    _req("shardMode" in item or not _ambiguous_shard(command), "ambiguous ci_shard_runner.py invocation requires explicit shardMode")
    _check_shard_opts(mode, expected)
    result = driver.run_command(command, cwd=cwd)
    return result, shard_facts(result.stdout, result.exit_code, mode, expected)
def _traceback_paths(log, node):
    lines = log.splitlines()
    location = r"([A-Za-z0-9_./\\-]+\.py):\d+:"
    # Compact replays contain just an exception location and the FAILED line.
    if len(lines) == 2 and lines[1].startswith("FAILED "):
        frame = re.fullmatch(location + r" [\w.]*(?:Error|Exception)", lines[0])
        return [frame[1]] if frame else []

    # Pytest displays Class.test_name in the heading, preserving the parameter ID.
    name, bracket, params = node.partition("[")
    heading = name.replace("::", ".") + bracket + params
    paths = []
    in_failures = True  # A clipped log can begin at the test heading.
    active = found = False
    for line in lines:
        if line.startswith("FAILED "):
            break
        if line.startswith("==="):
            in_failures = line.strip("= ") == "FAILURES"
            active = False
        if not in_failures:
            continue
        title = re.fullmatch(r"_{2,} (.+?) _{2,}", line)
        if title:
            active = title[1] == heading
            if active and found:
                return []  # Two sections with the same display name are ambiguous.
            found = found or active
        elif line.startswith("---"):
            active = False
        elif active:
            frame = re.match(location + r"(?!\s*[\w.]*Warning\b)", line)
            if frame:
                paths.append(frame[1])
    return paths
def owner_paths(log, items):
    _req(isinstance(items, list), "items must be an array")
    owners = {}
    for item in items:
        _req(isinstance(item, dict) and isinstance(item.get("slug"), str) and item["slug"], "owner item must have nonempty slug")
        owns = item.get("ownsFiles", [])
        _req(isinstance(owns, list) and all(isinstance(p, str) for p in owns), "ownsFiles must be an array of strings")
        for path in owns:
            owners.setdefault(path.replace("\\", "/"), set()).add(item["slug"])
    # Bound attribution to one failing node, the scope proved by the replay.
    nodes = re.findall(r"^FAILED ([^\r\n]+?\.py)::([^\r\n\[]+?(?:\[(?:[^\[\]\r\n]|\[[^\[\]\r\n]*\])*\])?)(?:[ \t]+-[ \t]+[^\r\n]*)?\r?$", log, re.M)
    failed_count = len(re.findall(r"^FAILED(?=\s|$)", log, re.M))
    if len(nodes) != failed_count or len(set(nodes)) != 1:
        return []
    test_path, node = nodes[0]
    paths = [test_path, *_traceback_paths(log, node)]
    hits = [owners.get(path.replace("\\", "/"), set()) for path in paths]
    unique = set().union(*(hit for hit in hits if len(hit) == 1))
    return sorted(unique) if len(unique) == 1 else []
def git_output(repo, *args):
    return subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args], check=True, env=_scrubbed_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20).stdout
def repo_head(repo):
    try:
        value = git_output(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return value if OID.fullmatch(value) else None
def git_facts(repo, base, head):
    _req(OID.fullmatch(head or "") and (base is None or OID.fullmatch(base)), "expected full commit object ID")
    _req(git_output(repo, "cat-file", "-t", head).strip() == b"commit" and git_output(repo, "rev-parse", "--verify", f"{head}^{{commit}}").decode("ascii").strip() == head, "head must identify a commit")
    headers = git_output(repo, "cat-file", "-p", head).partition(b"\n\n")[0]
    parents = re.findall(rb"^parent ([0-9a-f]+)$", headers, re.M)
    if parents:
        names = git_output(repo, "diff", "--no-relative", "--no-renames", "--ignore-submodules=none",
                           "--name-only", "-z", parents[0].decode("ascii"), head)
    else:
        names = git_output(repo, "ls-tree", "--full-tree", "-r", "--name-only", "-z", head)
    count = None
    if base is not None:
        _req(git_output(repo, "cat-file", "-t", base).strip() == b"commit" and git_output(repo, "rev-parse", "--verify", f"{base}^{{commit}}").decode("ascii").strip() == base, "base must identify a commit")
        git_output(repo, "merge-base", "--is-ancestor", base, head)
        commit_range = f"{base}..{head}"
        count = int(git_output(repo, "rev-list", "--count", commit_range))
        if git_output(repo, "rev-parse", "--is-shallow-repository").strip() == b"true":
            # Descendants of base cannot be hidden ancestors of base. For any other
            # commits, check both sides of the range, including the excluded history.
            descendants = int(git_output(repo, "rev-list", "--count", "--ancestry-path", commit_range))
            if descendants != count:
                # Shallow roots retain parent headers in the raw commit.
                roots = git_output(repo, "rev-list", "--max-parents=0", "--format=raw", head)
                _req(not re.search(rb"^parent ", roots, re.M), "incomplete history in requested commit range")
    return {"base": base, "sha": head, "fileCount": names.count(b"\0"),
            "newCommitCount": count, "oneCommit": count == 1 if count is not None else None}
def item_self_check(item, root, run_command=run_shell_bounded):
    _req("workDir" not in item or (isinstance(item["workDir"], str) and item["workDir"].strip()), "item workDir must be a nonempty string")
    (cmd, shard_mode, expected), cwd, files, missing, error = _check_item_shard(item), root / item.get("workDir", "."), item.get("filesWritten"), [], None
    try:
        proc = run_command(cmd, cwd=str(cwd))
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
    sf = shard_facts(proc.stdout, proc.exit_code, shard_mode, expected) if error is None and shard_mode else None
    return {"exitCode": proc.exit_code, "missingFiles": missing, "error": sf["reason"] if sf and not sf["green"] else error}
def self_check_passed(facts):
    return facts["exitCode"] == 0 and not facts["missingFiles"] and facts["error"] is None
def _manifest_owners(manifest):
    _req(isinstance(manifest, dict), "manifest must be a JSON object")
    rows = manifest["owners"] if "owners" in manifest else manifest["items"]
    _req(isinstance(rows, list), "owners must be an array")
    return rows
def _check_shard_cmd(command, shard_mode):
    _req(shard_mode is not None or not _ambiguous_shard(command), "ambiguous ci_shard_runner.py invocation requires explicit integrationShardMode")
def _check_item_shard(item):
    cmd, mode, exp = item["selfCheckCmd"], item.get("shardMode"), item.get("expectedTests")
    _check_shard_opts(mode if "shardMode" in item else "unittest", exp)
    _check_shard_cmd(cmd, mode)
    resolved = (mode or ("pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest")) if (mode is not None or SHARD_COMMAND.fullmatch(cmd.strip())) else None
    _req(exp is None or resolved is not None, "expectedTests requires shardMode or a ci_shard_runner.py command"); return cmd, resolved, exp
def grade_suite(process, command, manifest):
    shard_mode = manifest.get("integrationShardMode") if isinstance(manifest, dict) else None
    _check_shard_cmd(command, shard_mode)
    if shard_mode is not None or SHARD_COMMAND.fullmatch(command.strip()):
        mode = shard_mode if shard_mode is not None else ("pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest")
        suite = shard_facts(process.stdout, process.exit_code, mode)
    else:
        suite = {"green": process.exit_code == 0, "exitCode": process.exit_code, "passed": None, "failed": None}
    if suite["green"]:
        return {**suite, "failingItems": [], "detail": ""}
    output = "\n".join((process.stdout, process.stderr))
    return {**suite, "failingItems": owner_paths(output, _manifest_owners(manifest)), "detail": suite.get("reason") or output[-2000:]}
def batch_self_checks(manifest, bash=None):
    _req(isinstance(manifest, dict), "manifest must be a JSON object")
    _req(bash is None or (isinstance(bash, str) and bash.strip()), "bash must be a nonempty executable path")
    _req("owners" not in manifest or isinstance(manifest["owners"], list), "owners must be an array")
    _req("integrationShardMode" not in manifest or manifest["integrationShardMode"] in ("unittest", "pytest"), "integrationShardMode must be unittest or pytest")
    commands = manifest.get("integrationCmds")
    if "integrationCmds" in manifest:
        _req("integrationCmd" not in manifest and isinstance(commands, list) and commands, "supply one integrationCmd or a nonempty integrationCmds array")
        _req(all(isinstance(cmd, str) and cmd.strip() for cmd in commands), "integrationCmds entries must be nonempty strings")
        _req(isinstance(manifest.get("owners"), list), "integrationCmds requires an owners array")
    _req("integrationCmd" not in manifest or (isinstance(manifest["integrationCmd"], str) and manifest["integrationCmd"].strip()), "integrationCmd must be a nonempty string")
    for cmd in (commands if commands is not None else ([manifest["integrationCmd"]] if "integrationCmd" in manifest else [])):
        _check_shard_cmd(cmd, manifest.get("integrationShardMode"))
    workdir, items = manifest.get("workDir"), manifest.get("items")
    _req(isinstance(workdir, str) and workdir.strip(), "workDir must be a nonempty string")
    _req(isinstance(items, list) and all(isinstance(i, dict) for i in items), "items must be an array of objects")
    _req(items or "integrationCmd" in manifest or commands is not None, "batch manifest has no checks to evaluate")
    root = Path(workdir).resolve(strict=True)
    slugs = [i.get("slug") for i in items]
    _req(not any(not isinstance(s, str) or not s for s in slugs) and len(set(slugs)) == len(items)
         and not any(not isinstance(i.get("selfCheckCmd"), str) or not i["selfCheckCmd"].strip() or ("workDir" in i and (not isinstance(i["workDir"], str) or not i["workDir"].strip())) for i in items),
         "self-checks require unique manifest slugs and nonempty commands")
    for i in items: _check_item_shard(i)
    post = manifest.get("postBuild")
    _req("postBuild" not in manifest or (isinstance(post, dict) and isinstance(post.get("cmd"), str) and post["cmd"].strip()
         and isinstance(post.get("afterItems"), list) and post["afterItems"]
         and not any(not isinstance(s, str) or s not in set(slugs) for s in post["afterItems"])),
         "postBuild requires nonempty cmd and known afterItems slugs")
    clean_env = _scrubbed_env()
    def run(command, cwd, timeout_s=120):
        return run_shell_bounded([bash, "-c", command], cwd=cwd, timeout_s=timeout_s, shell=False, env=clean_env) if bash else run_shell_bounded(command, cwd=cwd, timeout_s=timeout_s, env=clean_env)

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
    for name, opts in [
        ("shard", [("--log", {"required": True, "type": Path}), ("--exit-code", {"required": True, "type": int}),
                   ("--mode", {"choices": ["unittest", "pytest"], "default": "pytest" if "PYTEST_TIMEOUT" in os.environ else "unittest"}), ("--expected", {"type": int})]),
        ("git", [("--repo", {"default": "."}), ("--base", {}), ("--head", {"required": True})]),
        ("owners", [("--log", {"required": True, "type": Path}), ("--manifest", {"required": True, "type": Path})]),
        ("self", [("--manifest", {"required": True, "type": Path}), ("--bash", {}), ("--url-encoded", {"action": "store_true"})]),
    ]:
        p = sub.add_parser(name)
        for flag, kw in opts:
            p.add_argument(flag, **kw)
    args = parser.parse_args()
    try:
        if args.command == "git":
            value = git_facts(args.repo, args.base, args.head)
        elif args.command in ("owners", "self"):
            payload = (sys.stdin.buffer.read().decode("utf-8") if hasattr(sys.stdin, "buffer") else sys.stdin.read()) if str(args.manifest) == "-" else args.manifest.read_text(encoding="utf-8")
            manifest = json.loads(unquote(payload, errors="strict") if args.command == "self" and args.url_encoded else payload)
            value = batch_self_checks(manifest, args.bash) if args.command == "self" else {"failingItems": owner_paths(args.log.read_text(encoding="utf-8", errors="replace"), _manifest_owners(manifest))}
        else:
            value = shard_facts(args.log.read_text(encoding="utf-8", errors="replace"), args.exit_code, args.mode, args.expected)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        print(f"wave check failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(value))
    if args.command == "self":
        suites = [value.get("integration", {}), *value.get("integrations", [])]
        return int(not all(self_check_passed(row) for row in value["checks"].values())
                   or value.get("postBuildExit") not in (None, 0) or any(suite.get("green") is False for suite in suites))
    return 1 if value.get("green") is False else 0
if __name__ == "__main__":
    raise SystemExit(main())
