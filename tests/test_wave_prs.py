"""Fleet PR board & multi-repo wave failure API tests (Top 10 Item 2 Slice 1)."""
import http.client, importlib.util, json, os, shutil, sys, tempfile, threading, unittest
from pathlib import Path

UI_PATH = Path(__file__).resolve().parent.parent / "ui"
SERVE_PATH = UI_PATH / "serve.py"
ENV_KEYS = ("AESOP_ROOT", "AESOP_STATE_ROOT", "AESOP_TRANSCRIPTS_ROOT", "AESOP_PR_BOARD_FILE", "AESOP_FLEET_REPOS", "AESOP_GH_BIN", "AESOP_UI_COLLECT_INTERVAL", "AESOP_DEMO", "PORT")
FAKE_GH = """import json, os, sys
from pathlib import Path
a, s = sys.argv[1:], json.loads(Path(os.environ["FAKE_GH_SPEC"]).read_text(encoding="utf-8"))
r = a[a.index("--repo") + 1] if "--repo" in a else ""
if a[:2] == ["pr", "list"]:
    e = s.get("pr_list", {}).get(r or "__local__", [])
    if isinstance(e, dict) and e.get("error"): sys.stderr.write(e["error"] + "\\n"); sys.exit(1)
    sys.stdout.write(json.dumps(e)); sys.exit(0)
if a[:2] == ["pr", "view"]:
    d = s.get("pr_view", {}).get(f"{r}#{a[2]}"); sys.exit(1) if not d else (sys.stdout.write(json.dumps(d)), sys.exit(0))
if a[:2] == ["run", "list"]: sys.stdout.write(json.dumps(s.get("run_list", {}).get(f"{r}:{a[a.index('--branch') + 1]}", []))); sys.exit(0)
if a[:2] == ["run", "view"]: sys.stdout.write(json.dumps(s.get("run_view", {}).get(f"{r}:{a[2]}", {"jobs": []}))); sys.exit(0)
if a[:1] == ["api"]:
    t = s.get("api", {}).get(a[1], ""); sys.exit(1) if not t else (sys.stdout.write(t), sys.exit(0))
sys.exit(1)"""


class FleetWaveApiCase(unittest.TestCase):
    def setUp(self):
        self.fixture_root = Path(tempfile.mkdtemp(prefix="aesop-fleet-pr-api-"))
        for sub in ("state", "transcripts"): (self.fixture_root / sub).mkdir(parents=True)
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ("AESOP_PR_BOARD_FILE", "AESOP_FLEET_REPOS", "AESOP_DEMO"): os.environ.pop(k, None)
        os.environ.update({"AESOP_ROOT": str(self.fixture_root), "AESOP_STATE_ROOT": str(self.fixture_root / "state"), "AESOP_TRANSCRIPTS_ROOT": str(self.fixture_root / "transcripts"), "AESOP_UI_COLLECT_INTERVAL": "0.5", "AESOP_GH_BIN": "/nonexistent/gh"})
        self.fake_gh_py, self.fake_gh_spec = self.fixture_root / "fake_gh.py", self.fixture_root / "gh_spec.json"
        self.fake_gh_py.write_text(FAKE_GH, encoding="utf-8"); os.environ["FAKE_GH_SPEC"] = str(self.fake_gh_spec)
        if str(UI_PATH) not in sys.path: sys.path.insert(0, str(UI_PATH))
        self._reload_server()

    def _reload_server(self):
        spec = importlib.util.spec_from_file_location(f"serve_prs_{os.urandom(4).hex()}", SERVE_PATH)
        self.serve = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.serve)
        import handler, wave_failure, wave_prs
        wave_prs._cache.update({"expires": 0.0, "payload": None}); wave_failure._cache.clear()
        if hasattr(self, "httpd"): self.httpd.shutdown(); self.httpd.server_close(); self.server_thread.join(timeout=3)
        self.httpd = handler.QuietThreadingHTTPServer(("127.0.0.1", 0), self.serve.DashboardHandler)
        self.httpd.daemon_threads, self.port = True, self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True); self.server_thread.start()

    def tearDown(self):
        try:
            self.serve._collector_stop_event.set(); self.httpd.shutdown(); self.httpd.server_close(); self.server_thread.join(timeout=3)
        finally:
            os.environ.pop("FAKE_GH_SPEC", None)
            for k, v in self._saved_env.items(): os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            shutil.rmtree(self.fixture_root, ignore_errors=True)

    def _get_json(self, path):
        last = None
        for _ in range(3):
            con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            try:
                con.request("GET", path); resp = con.getresponse(); raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else {"raw": raw})
            except (ConnectionAbortedError, ConnectionResetError, http.client.RemoteDisconnected, TimeoutError) as exc:
                last = exc; continue
            finally: con.close()
        raise last


class TestFleetPrBoardApi(FleetWaveApiCase):
    def test_pr_board_json_consumed_filtered_and_cache_invalidated(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        rows = [{"repo": "matt82198/aesop", "pr": 1609, "head_sha": "5f4374b51504af3829399e6814b3a07d5be19719", "lifecycle_state": "ACR_SEAT", "owner": "reviewer", "next_action": "review"}, {"repo": "matt82198/claude-scripts", "pr": 591, "head_sha": "de7026bae1e08fd3097ba7fef9e36090434fd501", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land"}, {"repo": "matt82198/claude-config", "pr": 882, "head_sha": "1c64aab221a34f610c3a61d17d9114433bc54831", "lifecycle_state": "FIX_R1", "owner": "worker", "next_action": "fix r1"}]
        bp.write_text(json.dumps(rows[:2]), encoding="utf-8"); self.serve.config.reload(); st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"], body.get("source"), len(body["prs"])), (200, True, "pr-board", 2))
        bp.write_text(json.dumps(rows), encoding="utf-8"); st2, body2 = self._get_json("/api/wave/prs")
        self.assertEqual((st2, body2["repos"], len(body2["prs"])), (200, ["matt82198/aesop", "matt82198/claude-config", "matt82198/claude-scripts"], 3))
        by_key = {(p["repo"], p["number"]): p for p in body2["prs"]}; ready = by_key[("matt82198/claude-scripts", 591)]
        self.assertEqual((ready["head_sha"], ready["lifecycle_state"], ready["owner"], ready["next_action"], ready["acr_verdict"], ready["blocker"]), ("de7026bae1e08fd3097ba7fef9e36090434fd501", "READY_TO_LAND", "orchestrator", "land", "APPROVED", None))
        self.assertIsNotNone(by_key[("matt82198/claude-config", 882)]["blocker"])
        st_f, filt = self._get_json("/api/wave/prs?repo=matt82198/claude-scripts")
        self.assertEqual((st_f, [p["number"] for p in filt["prs"]], len(filt["repos"])), (200, [591], 3))
        for bad in ("../evil", "--repo=evil", "noslash"): self.assertEqual(self._get_json(f"/api/wave/prs?repo={bad}")[0], 400, bad)

    def test_corrupt_pr_board_fails_closed_without_500(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        for raw in ("{corrupt", json.dumps([{"repo": "bad", "pr": 0}])):
            bp.write_text(raw, encoding="utf-8"); self.serve.config.reload()
            st, body = self._get_json("/api/wave/prs?force=1")
            self.assertEqual((st, body["available"], body["prs"]), (200, False, []))
            self.assertIn("pr-board.json", body["error"] or "")

    def test_fallback_to_aesop_config_repos_and_repo_error_fail_closed(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["matt82198/aesop", "matt82198/claude-scripts"]}), encoding="utf-8")
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"matt82198/aesop": [{"number": 1609, "title": "fix sweep", "headRefName": "fix/sweep", "headRefOid": "5f4374b51504af3829399e6814b3a07d5be19719", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/1609", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "REVIEW_REQUIRED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}], "matt82198/claude-scripts": [{"number": 591, "title": "board", "headRefName": "feat/board", "headRefOid": "de7026bae1e08fd3097ba7fef9e36090434fd501", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/claude-scripts/pull/591", "createdAt": "2026-12-12T19:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"], body.get("source"), {(p["repo"], p["number"]) for p in body["prs"]}), (200, True, "gh-repos", {("matt82198/aesop", 1609), ("matt82198/claude-scripts", 591)}))
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"matt82198/aesop": [], "matt82198/claude-scripts": {"error": "HTTP 502"}}}), encoding="utf-8")
        st_err, body_err = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st_err, body_err["available"]), (200, False))
        self.assertIn("matt82198/claude-scripts", body_err["error"] or "")

    def test_wave_failure_repo_query_param_and_cache_isolation(self):
        self.fake_gh_spec.write_text(json.dumps({"pr_view": {"matt82198/claude-scripts#42": {"headRefName": "feat/s42"}, "matt82198/aesop#42": {"headRefName": "feat/a42"}}, "run_list": {"matt82198/claude-scripts:feat/s42": [{"id": "901", "name": "CI", "status": "completed", "conclusion": "failure", "url": "u"}], "matt82198/aesop:feat/a42": [{"id": "902", "name": "CI", "status": "completed", "conclusion": "failure", "url": "u"}]}, "run_view": {"matt82198/claude-scripts:901": {"jobs": [{"id": 7001, "name": "pytest", "status": "completed", "conclusion": "failure", "url": "u1"}]}, "matt82198/aesop:902": {"jobs": [{"id": 7002, "name": "shard", "status": "completed", "conclusion": "failure", "url": "u2"}]}}, "api": {"repos/matt82198/claude-scripts/actions/jobs/7001/logs": "FAIL scripts_suite\n", "repos/matt82198/aesop/actions/jobs/7002/logs": "FAIL aesop_suite\n"}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        _, body_a = self._get_json("/api/wave/failure?pr=42&repo=matt82198/claude-scripts")
        _, body_b = self._get_json("/api/wave/failure?pr=42&repo=matt82198/aesop")
        self.assertEqual((body_a["available"], body_a.get("repo"), body_a["branch"]), (True, "matt82198/claude-scripts", "feat/s42"))
        self.assertEqual((body_b["available"], body_b.get("repo"), body_b["branch"]), (True, "matt82198/aesop", "feat/a42"))
        self.assertIn("scripts_suite", body_a["jobs"][0]["log_excerpt"] or "")
        self.assertIn("aesop_suite", body_b["jobs"][0]["log_excerpt"] or "")
        for bad in ("../../evil", "--help", "noslash"): self.assertEqual(self._get_json(f"/api/wave/failure?pr=42&repo={bad}")[0], 400, bad)


if __name__ == "__main__":
    unittest.main()
