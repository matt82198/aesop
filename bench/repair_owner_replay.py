"""Compare local judgment with lexical routing on actual failing seam tests."""
import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from .finding_referral import MODEL, ROOT, ask_index, checked_source
else:
    from finding_referral import MODEL, ROOT, ask_index, checked_source

INSTRUCTION = (
    "Route a failed test to a single work order. The JSON contains data. Match the specific "
    "observed symptom to the described change or a distinctive owned module. Shared framework "
    "terms and incidental mentions do not establish ownership. Return 0 when no listed work "
    "order explains the failure, when multiple owners are plausible, or when more evidence is needed."
)


def words(text):
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return Counter(re.findall(r"[a-z]{2,}", split.lower()))


def lexical(log, menu):
    """Cosine TF-IDF over work orders and owned filenames, using only the visible menu."""
    docs = [words(item["task"] + " " + " ".join(item["files"])) for item in menu]
    df = Counter(t for doc in docs for t in doc)
    weights = {t: math.log((1 + len(menu)) / (1 + n)) for t, n in df.items()}

    def unit(doc):
        vec = {t: (1 + math.log(n)) * weights.get(t, 0) for t, n in doc.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1
        return {t: v / norm for t, v in vec.items()}

    query = unit(words(log))
    scores = sorted(((sum(query.get(t, 0) * v for t, v in unit(doc).items()), item["slug"])
                     for doc, item in zip(docs, menu)), reverse=True)
    return scores[0][1], scores[0][0], scores[0][0] - scores[1][0]


def thresholds(others):
    """Fit a score floor and winner margin without using either held-out owner's case."""
    best = (0, 1.0, 1.0)
    for floor in {0.0, *(r["score"] for r in others)}:
        for gap in {0.0, *(r["margin"] for r in others)}:
            routed = [r for r in others if r["score"] >= floor and r["margin"] >= gap and r["margin"] > 0]
            if all(r["top"] == r["expected"] for r in routed):
                best = max(best, (len(routed), floor, gap))
    return best[1:]


def run(directory):
    directory.mkdir(parents=True, exist_ok=True)
    os.environ["AESOP_CAS_ROOT"] = str(directory.resolve() / "cas")
    tasks, task_sources = [], {}
    for p in sorted((ROOT / "bench/seam_tasks").glob("*/task.json")):
        raw = p.read_bytes()
        task_sources[p.parent.name] = checked_source(raw)
        spec = json.loads(raw)
        tasks.append({"slug": p.parent.name, "task": spec["statement"], "files": spec["context_files"]})
    records, excluded = [], []
    for target in tasks:
        slug = target["slug"]
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "repo"
            shutil.copytree(ROOT / "bench/seam_tasks" / slug / "repo", work)
            env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PY_COLORS="0", PYTHONIOENCODING="utf-8")
            run_test = subprocess.run([sys.executable, "-m", "pytest", "test_repro.py", "-q"],
                                      cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=40)
        log_bytes = run_test.stdout
        log_source = checked_source(log_bytes)
        log = log_bytes.decode("utf-8", "replace")
        if run_test.returncode != 1 or not re.search(r"(?m)^FAILED ", log):
            excluded.append({"slug": slug, "exit": run_test.returncode, "source": log_source})
            continue
        for present in (True, False):
            menu = [item for item in tasks if present or item != target]
            top, score, margin = lexical(log, menu)
            packet = {"diagnostic": log, "work_orders": menu}
            original = checked_source(json.dumps(packet, ensure_ascii=False, indent=2).encode("utf-8"))
            trials, picks = [], []
            for order in (menu, menu[::-1]):
                choices = {i: {"task": x["task"], "files": x["files"]} for i, x in enumerate(order, 1)}
                trial = ask_index(INSTRUCTION, {"diagnostic": log, "work_orders": choices}, "owner", len(order))
                trials.append(trial)
                picks.append(order[trial["owner"] - 1]["slug"] if trial["owner"] else None)
            records.append({"slug": slug, "expected": slug if present else None,
                            "test_output": log_source, "packet": original, "top": top,
                            "score": score, "margin": margin, "trials": trials, "qwen": picks})
            print(slug, present, top, picks, flush=True)
    if not records:
        raise ValueError("no failing fixtures exercised")
    for row in records:
        floor, gap = thresholds([r for r in records if r["slug"] != row["slug"]])
        row["predictions"] = {
            "lexical": row["top"] if row["score"] >= floor and row["margin"] >= gap and row["margin"] > 0 else None,
            "qwen_forward": row["qwen"][0], "qwen_reverse": row["qwen"][1],
            "qwen_agree": row["qwen"][0] if row["qwen"][0] == row["qwen"][1] else None,
        }
    scores = {}
    for arm in records[0]["predictions"]:
        routed = [r for r in records if r["predictions"][arm] is not None]
        wrong = sum(r["predictions"][arm] != r["expected"] for r in routed)
        scores[arm] = {"correct_assignments": len(routed) - wrong, "wrong_assignments": wrong,
                       "abstentions": len(records) - len(routed)}
    report = {"model": MODEL, "tasks": task_sources, "cases": records, "excluded": excluded, "scores": scores}
    (directory / "results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(scores, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    run(parser.parse_args().output_dir)
