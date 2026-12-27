"""Measure a worker wave, two refinements and two advisory reviews on a small text task.

PURPOSE: this artifact exists to measure quality gained per refinement without gating the wave; status: real
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def obj(**fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


TEXT = {"type": "string"}
FINDING = obj(file_path=TEXT, line={"type": "integer", "minimum": 1},
              severity={"type": "string", "enum": ["P0", "P1", "P2"]},
              title=TEXT, message=TEXT, evidence_line=TEXT)
REVIEW = obj(architecture=TEXT, design=TEXT, adversarial=TEXT,
             findings={"type": "array", "items": FINDING})


def ollama(model, instruction, data, schema):
    payload = dict(model=model, stream=False, format=schema, think=False,
                   options={"temperature": 0, "num_ctx": 16384},
                   messages=[{"role": "system", "content": instruction + " Return JSON matching " +
                              json.dumps(schema)},
                             {"role": "user", "content": json.dumps(data, ensure_ascii=False)}])
    request = urllib.request.Request("http://127.0.0.1:11434/api/chat", json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=300) as response:
        result = json.load(response)
    if result.get("done_reason") == "length":
        raise ValueError("Truncated model output")
    return (json.loads(result["message"]["content"]), result["prompt_eval_count"], result["eval_count"])


def generate(model, instruction, data, schema):
    if not model.startswith("codex:"):
        return ollama(model, instruction, data, schema)
    model_id = model.removeprefix("codex:")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", model_id):
        raise ValueError("Invalid Codex model ID")
    with tempfile.TemporaryDirectory() as tmp:
        save(Path(tmp) / "schema.json", schema)
        cmd = [shutil.which("codex.cmd") or "codex", "exec", "--ephemeral", "--json",
               "--skip-git-repo-check", "--sandbox", "read-only", "--disable", "shell_tool",
               "--disable", "apps", "--disable", "multi_agent", "-m", model_id,
               "--output-schema", "schema.json", "-o", "answer.json", "-"]
        prompt = instruction + " Use only the supplied data, no tools or delegation.\n" + json.dumps(data)
        proc = subprocess.run(cmd, cwd=tmp, input=prompt, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=300)
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        if proc.returncode or not events or events[-1].get("type") != "turn.completed":
            raise RuntimeError(f"Codex call failed: {events[-1:] or proc.stderr[-300:]}")
        usage = events[-1]["usage"]
        answer = json.loads((Path(tmp) / "answer.json").read_bytes())
        return answer, usage["input_tokens"], usage["output_tokens"]


def snapshot(out, name, files, seed):
    folder = out / name
    folder.mkdir()
    chunks = []
    for path, text in files.items():
        dest = folder / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(text.encode())
        if seed[path] != text:
            chunks.append(f"diff --git a/{path} b/{path}\n")
            for line in difflib.unified_diff(seed[path].splitlines(True), text.splitlines(True),
                                             "a/" + path, "b/" + path):
                chunks.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    diff = "".join(chunks)
    (out / (name + ".diff")).write_bytes(diff.encode())
    return diff


def verify(out, name, seat, head):
    """Attach this round only. ACR runs offline with no additional model seats."""
    cmd = ["aesop-review", "pr-check", "--review-model", "none", "--json",
           "--repo-root", str(out / name), "--diff-file", str(out / (name + ".diff")),
           "--head-sha", head, f"--{seat}-file", str(out / (seat + ".json")),
           "--ledger", str(out / "outcomes.jsonl")]
    try:
        run = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        report = json.loads(run.stdout)
        save(out / (name + "-acr.json"), report)
        if not isinstance(report, dict) or (report.get("verdict") == "APPROVED" and run.returncode):
            return "ERROR"
        if run.returncode in (0, 1) and report.get("verdict") in (
                "APPROVED", "ESCALATE_HUMAN", "CHANGES_REQUESTED", "REJECTED_DETERMINISTIC"):
            return report["verdict"]
        return "ERROR"
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        save(out / (name + "-acr.json"), {"error": str(exc)})
        return "ERROR"


def release_status(release):
    """Read public distribution metadata once. A mismatch informs planning, never starts a publish."""
    if not release:
        return {}
    repo = release["repository"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("Expected owner/repo")
    package = urllib.parse.quote(release["package"], safe="@")
    status = {}
    for channel, url, field in (
        ("github", f"https://api.github.com/repos/{repo}/releases/latest", "tag_name"),
        ("npm", f"https://registry.npmjs.org/{package}/latest", "version"),
    ):
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                version = json.load(response)[field].removeprefix("v")
            status[channel] = {"version": version, "current": version == release["version"]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            status[channel] = {"version": None, "current": None}
    return status


def run_wave(spec_path, out, planner, worker, reviewer, ask=generate, check=verify):
    start = time.monotonic()
    original = spec_path.read_bytes()
    spec = json.loads(original)
    for field in ("goal", "product", "marketing", "sales", "github", "npm", "requirements", "files"):
        if not spec.get(field):
            raise ValueError(f"Missing {field}")
    seed = {}
    for name, source in spec["files"].items():
        if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) and not part.endswith(".")
                   for part in name.split("/")):
            raise ValueError(f"Unsafe output path: {name}")
        seed[name] = (spec_path.parent / source).read_bytes().decode("utf-8")
    out = out.resolve()
    out.mkdir(parents=True)
    (out / "spec.json").write_bytes(original)
    release = release_status(spec.get("release"))
    calls = []

    def call(role, model, instruction, data, schema):
        begin = time.monotonic()
        if spec_path.read_bytes() != original:
            raise ValueError("Spec changed during the run. Start a fresh experiment.")
        if role != "blind":
            data = {"spec": spec, "distribution": release, **data}
        reply, inputs, outputs = ask(model, instruction, data, schema)
        calls.append(dict(role=role, model=model, input_tokens=inputs, output_tokens=outputs,
                          seconds=round(time.monotonic() - begin, 3)))
        return reply

    def propose(lens):
        return call(lens, planner, f"Plan the smallest solution from the {lens} perspective. "
                    "Respect Product, Marketing, Sales and the GitHub/npm release commitments. "
                    "Identify conflicts and alternatives.", {"files": seed}, obj(proposal=TEXT))

    with ThreadPoolExecutor(max_workers=2) as pool:
        proposals = list(pool.map(propose, ("customer", "architecture")))
    plan = call("converge", planner, "Reconcile both plans against every original requirement ID. "
                "Preserve the goal. For each impossible requirement record why and the best alternative "
                "as a proposal. Never silently change the spec.",
                {"files": seed, "proposals": proposals},
                obj(steps=obj(**{key: TEXT for key in spec["requirements"]}),
                    exceptions={"type": "array", "items": obj(id=TEXT, reason=TEXT, alternative=TEXT)}))
    if plan["steps"].keys() != spec["requirements"].keys():
        raise ValueError("Incomplete requirement mapping")
    save(out / "planning.json", {"proposals": proposals, "plan": plan, "distribution": release})

    def build(path):
        result = call("worker:" + path, worker, "Implement the agreed plan for your assigned file only. "
                      "Return complete file contents without fences. Keep unrelated behavior intact.",
                      {"plan": plan, "files": seed, "assigned": path}, obj(content=TEXT))
        return path, result["content"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        files = dict(pool.map(build, seed))
    snapshot(out, "raw", files, seed)

    def stage(name, **details):
        return dict(stage=name, seconds=round(time.monotonic() - start, 3),
                    tokens=sum(c["input_tokens"] + c["output_tokens"] for c in calls), **details)

    stages = [stage("raw")]
    feedback = None
    for number, seat in enumerate(("blind", "context"), 1):
        name = f"round-{number}"
        refined = call(name, worker, "Refine architecture and design. Resolve concrete defects and "
                       "prior feedback where justified. Avoid unnecessary changes. Return complete files.",
                       {"files": files, "plan": plan, "previous_review": feedback},
                       obj(architecture=TEXT, design=TEXT, files=obj(**{p: TEXT for p in seed})))
        if refined["files"].keys() != seed.keys():
            raise ValueError("Refinement did not return the assigned files")
        changed = [path for path in files if files[path] != refined["files"][path]]
        files = refined.pop("files")
        save(out / (name + "-refinement.json"), refined)
        diff = snapshot(out, name, files, seed)
        evidence = {"diff": diff}
        if seat == "context":
            evidence.update(files=files, plan=plan, previous_review=feedback)
        feedback = call(seat, reviewer, "Review architecture and design adversarially. Try to break the "
                        "change with concrete counterexamples. Report only supported defects with exact "
                        "new-side line numbers and evidence_line. Use [] if none.", evidence, REVIEW)
        head = digest(json.dumps(files, sort_keys=True).encode())
        save(out / (seat + ".json"), dict(schema_version=1, seat=seat, model_id=reviewer,
             head_sha=head, diff_sha256=digest(diff.encode()),
             **{key: feedback[key] for key in REVIEW["properties"]}))
        verdict = check(out, name, seat, head)
        stages.append(stage(name, changed=changed, review=seat, acr=verdict,
                           approved=verdict == "APPROVED" if verdict != "ERROR" else None,
                           findings=len(feedback["findings"])))
    summary = dict(spec_sha256=digest(original), stages=stages, calls=calls,
                   distribution=release, tokens=stages[-1]["tokens"])
    save(out / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("spec", type=Path)
    parser.add_argument("out", type=Path, help="new output directory")
    parser.add_argument("--planner", required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--reviewer", help="defaults to planner")
    args = parser.parse_args()
    print(json.dumps(run_wave(args.spec, args.out, args.planner, args.worker,
                              args.reviewer or args.planner), indent=2))
