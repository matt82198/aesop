"""Offline checks of the quality wave. No model or network required."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from subprocess import CompletedProcess

from bench import quality_wave as wave


class QualityWaveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.spec = base / "task.json"
        self.out = base / "trial"
        spec = json.loads(Path(wave.__file__).with_suffix(".json").read_bytes())
        spec["files"] = {"a.py": "seed", "b.py": "seed"}
        (base / "seed").write_bytes(b"original\n")
        wave.save(self.spec, spec)
        self.requests = []
        self.checked = []

    def ask(self, model, prompt, data, schema):
        self.requests.append((model, data))
        fields = schema["properties"]
        if "proposal" in fields:
            result = {"proposal": "proposed"}
        elif "steps" in fields:
            result = {"steps": {"R1": "one", "R2": "two"}, "exceptions": []}
        elif "content" in fields:
            result = {"content": data["assigned"] + "\n"}
        elif "files" in fields:
            result = dict(architecture="ok", design="ok",
                          files={name: text + "change\n" for name, text in data["files"].items()})
        else:
            result = dict(architecture="risk", design="risk", adversarial="counterexample", findings=[])
        return result, 10, 3

    def check(self, out, name, seat, head):
        review = json.loads((out / (seat + ".json")).read_bytes())
        self.assertEqual(head, review["head_sha"])
        self.assertEqual(wave.digest((out / (name + ".diff")).read_bytes()), review["diff_sha256"])
        self.checked.append(seat)
        return "CHANGES_REQUESTED"

    def trial(self, ask=None):
        return wave.run_wave(self.spec, self.out, "high", "cheap", "critic", ask or self.ask, self.check)

    def test_two_reviews_even_on_rejection_with_separate_snapshots(self):
        summary = self.trial()
        self.assertEqual(["blind", "context"], self.checked)
        self.assertEqual(9 * 13, summary["tokens"])
        self.assertEqual([65, 91, 117], [s["tokens"] for s in summary["stages"]])
        self.assertEqual([False, False], [s["approved"] for s in summary["stages"][1:]])
        for index, stage in enumerate(("raw", "round-1", "round-2")):
            for path in ("a.py", "b.py"):
                self.assertEqual((path + "\n" + "change\n" * index).encode(),
                                 (self.out / stage / path).read_bytes())
        blind, context = [data for model, data in self.requests if model == "critic"]
        self.assertEqual({"diff"}, set(blind))
        self.assertEqual("counterexample", self.requests[-2][1]["previous_review"]["adversarial"])
        self.assertEqual(json.loads(self.spec.read_bytes()), context["spec"])
        self.assertIn("plan", context)
        self.assertIn("files", context)
        self.assertEqual(3, sum(model == "high" for model, _ in self.requests))

    def test_stale_spec_cannot_mix_revisions(self):
        def change_spec(model, prompt, data, schema):
            if "proposals" in data:
                self.spec.write_bytes(self.spec.read_bytes() + b" ")
            return self.ask(model, prompt, data, schema)

        with self.assertRaisesRegex(ValueError, "Spec changed"):
            self.trial(change_spec)
        self.assertFalse(self.checked)

    def test_no_model_review_inside_acr_and_no_approval_on_error(self):
        with patch.object(wave.subprocess, "run") as run:
            run.return_value = CompletedProcess([], 1, '{"verdict":"ESCALATE_HUMAN"}')
            self.assertEqual("ESCALATE_HUMAN", wave.verify(self.spec.parent, "a", "blind", "sha"))
            cmd = run.call_args.args[0]
            self.assertEqual("none", cmd[cmd.index("--review-model") + 1])
            self.assertIn("--blind-file", cmd)
            run.side_effect = FileNotFoundError()
            self.assertEqual("ERROR", wave.verify(self.spec.parent, "b", "context", "sha"))

    def test_distribution_tracks_stale_unavailable_and_current_versions(self):
        release = dict(repository="example/demo", package="@example/demo", version="2.0.0")
        with patch.object(wave.urllib.request, "urlopen") as fetch:
            fetch.side_effect = [io.BytesIO(b'{"tag_name":"v2.0.0"}'),
                                 io.BytesIO(b'{"version":"1.0.0"}'), OSError(), OSError()]
            result = wave.release_status(release)
            self.assertTrue(result["github"]["current"])
            self.assertFalse(result["npm"]["current"])
            self.assertIsNone(wave.release_status(release)["github"]["current"])

    def test_missing_requirement_cannot_be_silently_dropped(self):
        def lose_requirement(*args):
            reply, inputs, outputs = self.ask(*args)
            if "steps" in reply:
                del reply["steps"]["R2"]
            return reply, inputs, outputs

        with self.assertRaisesRegex(ValueError, "Incomplete requirement"):
            self.trial(lose_requirement)
        self.assertFalse(self.checked)
