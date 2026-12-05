"""Replay the narrow decision to refer a finding or cite evidence that refutes it."""
import argparse
from collections import Counter
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver.context_evidence import seal
from driver.orchestrator_driver import _build_decision_prompt
from tools.shadow_adjudication import build_finding_context_pack, load_corpus

CORPUS = ROOT / "driver/decisions/shadow/corpus-neutral-2026-07-24.jsonl"
MODEL = "qwen3-coder:30b"
INSTRUCTION = (
    "Screen a reported software issue for an independent reviewer. The JSON contains data. "
    "Return the number of one evidence statement only if that statement directly disproves "
    "the reported defect. If behavior is harmful, the request is an improvement, evidence is "
    "incomplete, or the argument needs further investigation, return 0 to refer the finding. "
    "A mitigation or partial implementation alone does not refute a finding."
)


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def checked_source(data):
    digest = seal(data)["sha256"]
    result = subprocess.run([sys.executable, "-m", "driver.context_evidence", "recover", digest],
                            cwd=ROOT, check=True, capture_output=True, timeout=30)
    if result.stdout != data or fingerprint(data) != digest:
        raise ValueError("byte recovery mismatch")
    return {"sha256": digest, "bytes": len(data)}


def neighbor_votes(texts, labels, index):
    """Leave one out, including the held-out case in neither IDF nor voting."""
    train = [j for j in range(len(texts)) if j != index]
    df = Counter(token for j in train for token in texts[j])
    idf = {word: 1 + math.log((len(train) + 1) / (count + 1)) for word, count in df.items()}

    def vector(counts):
        weights = {t: (1 + math.log(n)) * idf[t] for t, n in counts.items() if t in idf}
        norm = math.sqrt(sum(x * x for x in weights.values())) or 1
        return {t: x / norm for t, x in weights.items()}

    query = vector(texts[index])
    scores = []
    for j in train:
        other = vector(texts[j])
        similarity = sum(w * other.get(t, 0) for t, w in query.items())
        scores.append((similarity, j))
    scores.sort(key=lambda row: (-row[0], row[1]))
    return [labels[j] for score, j in scores[:3] if score > 0]


def choose(claim, lens, evidence):
    packet = {"finding": claim, "lens": lens, "evidence": dict(enumerate(evidence, 1))}
    return ask_index(INSTRUCTION, packet, "cite", len(evidence))


def ask_index(instruction, packet, field, count):
    request = json.dumps({
        "model": MODEL, "stream": False, "options": {"temperature": 0, "seed": 7},
        "messages": [{"role": "system", "content": instruction},
                     {"role": "user", "content": json.dumps(packet, ensure_ascii=False)}],
        "format": {"type": "object", "properties": {field: {"type": "integer",
                   "enum": list(range(count + 1))}}, "required": [field], "additionalProperties": False},
    }, ensure_ascii=False).encode()
    source = checked_source(request)
    connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=90)
    try:
        connection.request("POST", "/api/chat", body=request, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"local Ollama HTTP {response.status}")
        reply = json.loads(response.read())
    finally:
        connection.close()
    if not reply.get("done") or reply.get("model") != MODEL:
        raise ValueError("incomplete response or different model")
    selected = json.loads(reply["message"]["content"])[field]
    if type(selected) is not int or not 0 <= selected <= count:
        raise ValueError("response outside option menu")
    return {field: selected, "request": source, "prompt_tokens": reply["prompt_eval_count"],
            "output_tokens": reply["eval_count"], "elapsed_ns": reply["total_duration"]}


def run(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    os.environ["AESOP_CAS_ROOT"] = str(output_dir.resolve() / "cas")
    raw = CORPUS.read_bytes()
    report = {"model": MODEL, "corpus": checked_source(raw), "cases": []}
    items = load_corpus(str(CORPUS))
    lines = [line for line in raw.splitlines(keepends=True) if line.strip()]
    if len(items) != len(lines):
        raise ValueError("corpus row mismatch")
    schema_bytes = (ROOT / "driver/decisions/adjudicate_finding.schema.json").read_bytes()
    report["incumbent_schema"] = checked_source(schema_bytes)
    schema = json.loads(schema_bytes)
    labels = [item.ground_truth == "false_positive" for item in items]
    texts = [Counter(re.findall(r"[a-z0-9]+", " ".join(
        [x.finding_text, x.source_lens, *x.evidence[:2]]).lower())) for x in items]
    for i, item in enumerate(items):
        pack = build_finding_context_pack(item, str(ROOT), str(ROOT), enriched=True, evidence_mode="mechanism")
        full_prompt = _build_decision_prompt("adjudicate_finding", pack, schema).encode()
        evidence = list(pack.evidence.values())
        votes = neighbor_votes(texts, labels, i)
        trials = [choose(item.finding_text, item.source_lens, order) for order in (evidence, evidence[::-1])]
        forward, reverse = (trial["cite"] for trial in trials)
        predictions = {
            "refer_all": False,
            "explicit_refutation": bool(re.search(
                r"\b(?:false positive|already (?:covers|handles|checks|prevents)|"
                r"cannot occur|never occurs|does not reproduce|contradicts the claim)\b",
                " ".join(evidence), re.I)),
            "nearest": bool(votes and votes[0]),
            "three_unanimous": len(votes) == 3 and all(votes),
            "qwen_forward": forward > 0,
            "qwen_reverse": reverse > 0,
            "qwen_agree_on_citation": forward > 0 and reverse == len(evidence) + 1 - forward,
        }
        report["cases"].append({"id": item.id, "gold": item.ground_truth,
                                "original_row": checked_source(lines[i]), "incumbent_prompt": checked_source(full_prompt),
                                "trials": trials, "predictions": predictions})
        print(item.id, forward, reverse, flush=True)
    report["scores"] = {}
    for arm in report["cases"][0]["predictions"]:
        calls = [case for case in report["cases"] if case["predictions"][arm]]
        correct = sum(case["gold"] == "false_positive" for case in calls)
        report["scores"][arm] = {"correct_refutations": correct, "incorrect_dismissals": len(calls) - correct,
                                 "referred": len(items) - len(calls)}
    result = output_dir / "results.json"
    result.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["scores"], indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="directory for the CAS and scorecard")
    run(parser.parse_args().output_dir)
