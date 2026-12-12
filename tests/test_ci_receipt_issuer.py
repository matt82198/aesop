"""Exercise the reusable issuer's trust boundary and its actual attestation inputs."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from tools.ci_gate_runability import parse_yaml_line_by_line
from tools.ci_receipt_statement import build_statement


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/attest-receipt.yml"
SHARDS = [f"shard{i}" for i in range(4)]
HEAD_REF = "${{ github.event.pull_request.head.sha || github.sha }}"
BASE_REF = "${{ github.event.pull_request.base.sha || format('refs/heads/{0}', github.event.repository.default_branch) }}"


def block(source, key):
    """Read a unique indentation-delimited mapping or literal block."""
    body, = re.findall(rf"^{re.escape(key)}:(?: \|)?\n((?:(?: +[^\n]*|)\n)*)", source, re.M)
    return textwrap.dedent(body).strip("\n") + "\n"


class ReceiptIssuerTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(WORKFLOW.is_file(), "missing reusable issuer workflow")
        self.source = WORKFLOW.read_text(encoding="utf-8")
        self.jobs = parse_yaml_line_by_line(self.source)
        self.job_text = block(self.source, "jobs")

    def test_trigger_shards_and_permissions(self):
        self.assertEqual(block(self.source, "on").strip(), "workflow_call:")
        self.assertEqual(set(self.jobs), {*SHARDS, "sign"})
        self.assertEqual(block(self.source, "permissions").strip(), "contents: read")
        for i, name in enumerate(SHARDS):
            with self.subTest(job=name):
                job = block(self.job_text, name)
                self.assertNotRegex(job, r"(?m)^(?:permissions|if|continue-on-error):")
                steps = self.jobs[name]["steps"]
                refs = [s.get("checkout_ref") for s in steps if (s["uses"] or "").startswith("actions/checkout@")]
                self.assertEqual(refs, [HEAD_REF])
                self.assertEqual(steps[-1]["run"], f"python tools/ci_shard_runner.py {i} 4")
                self.assertFalse(any(s["if_condition"] or s["continue_on_error"] for s in steps))
        sign = block(self.job_text, "sign")
        self.assertEqual(set(block(sign, "permissions").splitlines()),
                         {"contents: read", "id-token: write", "attestations: write"})
        self.assertIn("needs: [" + ", ".join(SHARDS) + "]", sign.splitlines())

    def test_signing_checkout_and_inputs(self):
        steps = self.jobs["sign"]["steps"]
        self.assertEqual([s["uses"].split("@")[0] for s in steps if s["uses"]],
                         ["actions/checkout", "actions/attest"])
        self.assertEqual(steps[0]["checkout_ref"], BASE_REF)
        self.assertEqual(len(steps), 4)
        sign = block(self.job_text, "sign")
        self.assertEqual(self.jobs["sign"]["if_condition"],
                         "always() && (!github.event.pull_request || "
                         "github.event.pull_request.base.ref == github.event.repository.default_branch)")
        env = block(sign, "env").splitlines()
        self.assertIn("HEAD_SHA: " + HEAD_REF, env)
        fetch = steps[1]["run"].splitlines()
        self.assertEqual(fetch, ['git fetch --no-tags --depth=1 origin "$HEAD_SHA"',
                                 'tree=$(git rev-parse --verify "${HEAD_SHA}^{tree}")',
                                 'echo "TREE_SHA=$tree" >> "$GITHUB_ENV"'])
        results = " ".join("${{ needs." + name + ".result }}" for name in SHARDS)
        self.assertIn("SHARD_RESULTS: " + results, env)

    def test_actions_are_sha_pinned(self):
        actions = re.findall(r"^\s*(?:- )?uses:\s*(.+)$", self.source, re.M)
        self.assertTrue(actions)
        for action in actions:
            self.assertNotIn("@" + "0" * 40, action, "the action needs a real release commit")
            self.assertRegex(action, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40} +# v\d[\w.-]*$")

    def test_attested_predicate_uses_only_job_results(self):
        sign_steps = block(block(self.job_text, "sign"), "steps")
        builder, = re.findall(r"^- id: statement\n((?:  [^\n]*\n|\n)+)", sign_steps, re.M)
        script = block(textwrap.dedent(builder) + "\n", "run")
        inputs = {}
        for line in sign_steps.rsplit("  with:\n", 1)[1].splitlines():
            key, value = line.strip().split(": ", 1)
            inputs[key] = value
        expected_inputs = ("subject-name", "subject-digest", "predicate-type", "predicate")
        self.assertEqual(inputs, {k: "${{ steps.statement.outputs." + k + " }}" for k in expected_inputs})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            shutil.copy(ROOT / "tools/ci_receipt_statement.py", root / "tools")
            head, tree = "1" * 40, "2" * 40
            green = build_statement("owner/repo", head, tree, enumerate([0] * 4))
            (root / "results.json").write_text(json.dumps(green["predicate"]), encoding="utf-8")
            output = root / "output"
            for index, result in [(0, "success")] + [(i, r) for i in range(4)
                                                     for r in ("failure", "skipped", "cancelled")]:
                with self.subTest(index=index, result=result):
                    outcomes = ["success"] * 4
                    outcomes[index] = result
                    output.write_text("", encoding="utf-8")
                    env = dict(os.environ, HEAD_SHA=head, TREE_SHA=tree, GITHUB_REPOSITORY="owner/repo",
                               GITHUB_OUTPUT=str(output), SHARD_RESULTS=" ".join(outcomes))
                    subprocess.run([sys.executable, "-c", script], cwd=root, env=env, check=True,
                                   capture_output=True, encoding="utf-8", errors="replace")
                    fields = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
                    self.assertEqual(fields["subject-name"], green["subject"][0]["name"])
                    self.assertEqual(fields["subject-digest"], "sha256:" + green["subject"][0]["digest"]["sha256"])
                    self.assertEqual(fields["predicate-type"], green["predicateType"])
                    exits = [int(outcome != "success") for outcome in outcomes]
                    expected = build_statement("owner/repo", head, tree, enumerate(exits))
                    self.assertEqual(json.loads(fields["predicate"]), expected["predicate"])
