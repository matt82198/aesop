"""Check Dependabot group titles and update policy in the repo and copyable template."""

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".github" / "dependabot.yml"
TEMPLATE = ROOT / "templates" / "dependabot-standard.yml"


def load_config(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class DependabotConfigTests(unittest.TestCase):
    def test_commit_prefix_does_not_repeat_automatic_scope(self):
        for path in (CONFIG, TEMPLATE):
            for update in load_config(path)["updates"]:
                message = update["commit-message"]
                self.assertFalse(
                    message["prefix"].endswith("(deps)") and message.get("include") == "scope",
                    f"{path.name}: duplicate scope for {update['package-ecosystem']} {update['directory']}",
                )

    def test_group_names_are_unique_across_update_entries(self):
        for path in (CONFIG, TEMPLATE):
            names = []
            for update in load_config(path)["updates"]:
                groups = update["groups"]
                self.assertEqual(len(groups), 1)
                names.extend(groups)
            self.assertCountEqual(names, set(names), path.name)

    def test_repo_and_template_preserve_update_policy(self):
        for path, web_dir, service_dir in (
            (CONFIG, "/ui/web", "/mcp"),
            (TEMPLATE, "/path/to/web-app", "/path/to/service"),
        ):
            config = load_config(path)
            self.assertEqual(config["version"], 2)
            updates = config["updates"]
            self.assertCountEqual(
                [(u["package-ecosystem"], u["directory"]) for u in updates],
                [("npm", "/"), ("npm", web_dir), ("npm", service_dir),
                 ("pip", "/"), ("github-actions", "/")],
            )
            for update in updates:
                self.assertEqual(update["schedule"], {"interval": "weekly"})
                self.assertEqual(update["open-pull-requests-limit"], 5)
                self.assertEqual(update["labels"], ["dependencies"])
                self.assertEqual(list(update["groups"].values()), [{"update-types": ["minor", "patch"]}])
