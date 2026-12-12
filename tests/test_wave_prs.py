"""Fleet PR board & multi-repo wave failure API tests (Top 10 Item 2 Slice 1)."""
import http.client, importlib.util, json, os, shutil, subprocess, sys, tempfile, threading, unittest
from pathlib import Path

UI_PATH = Path(__file__).resolve().parent.parent / "ui"
SERVE_PATH = UI_PATH / "serve.py"
ENV_KEYS = ("AESOP_ROOT", "AESOP_STATE_ROOT", "AESOP_TRANSCRIPTS_ROOT", "AESOP_PR_BOARD_FILE", "AESOP_FLEET_REPOS", "AESOP_GH_BIN", "AESOP_UI_COLLECT_INTERVAL", "AESOP_DEMO", "CLAUDE_CONFIG_DIR", "PORT")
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
if a[:2] == ["run", "list"]:
    if "--json" in a:
        fields = [f.strip() for f in a[a.index("--json") + 1].split(",") if f.strip()]
        valid = {"databaseId", "name", "status", "conclusion", "url", "headBranch", "headSha", "event", "displayTitle"}
        bad = [f for f in fields if f not in valid]
        if bad: sys.stderr.write(f'Unknown JSON field: "{bad[0]}"\\n'); sys.exit(1)
    e = s.get("run_list", {}).get(f"{r}:{a[a.index('--branch') + 1]}", [])
    if isinstance(e, dict) and e.get("error"): sys.stderr.write(e["error"] + "\\n"); sys.exit(1)
    sys.stdout.write(json.dumps(e)); sys.exit(0)
if a[:2] == ["run", "view"]:
    e = s.get("run_view", {}).get(f"{r}:{a[2]}", {"jobs": []})
    if isinstance(e, dict) and e.get("error"): sys.stderr.write(e["error"] + "\\n"); sys.exit(1)
    sys.stdout.write(json.dumps(e)); sys.exit(0)
if a[:1] == ["api"]:
    t = s.get("api", {}).get(a[1], ""); sys.exit(1) if not t else (sys.stdout.write(t), sys.exit(0))
sys.exit(1)"""


class FleetWaveApiCase(unittest.TestCase):
    def setUp(self):
        self.fixture_root = Path(tempfile.mkdtemp(prefix="aesop-fleet-pr-api-"))
        self.addCleanup(shutil.rmtree, self.fixture_root, True)
        for sub in ("state", "transcripts"): (self.fixture_root / sub).mkdir(parents=True)
        saved_env = {k: os.environ.get(k) for k in (*ENV_KEYS, "FAKE_GH_SPEC")}
        def _restore_env():
            for k, v in saved_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.addCleanup(_restore_env)
        for k in ("AESOP_PR_BOARD_FILE", "AESOP_FLEET_REPOS", "AESOP_DEMO"): os.environ.pop(k, None)
        os.environ.update({"AESOP_ROOT": str(self.fixture_root), "AESOP_STATE_ROOT": str(self.fixture_root / "state"), "AESOP_TRANSCRIPTS_ROOT": str(self.fixture_root / "transcripts"), "AESOP_UI_COLLECT_INTERVAL": "0.5", "AESOP_GH_BIN": "/nonexistent/gh"})
        self.fake_gh_py, self.fake_gh_spec = self.fixture_root / "fake_gh.py", self.fixture_root / "gh_spec.json"
        self.fake_gh_py.write_text(FAKE_GH, encoding="utf-8"); os.environ["FAKE_GH_SPEC"] = str(self.fake_gh_spec)
        if str(UI_PATH) not in sys.path: sys.path.insert(0, str(UI_PATH))
        self._stop_active_server = None
        self._reload_server()

    def _reload_server(self):
        if self._stop_active_server is not None:
            self._stop_active_server()
            self._stop_active_server = None
        spec = importlib.util.spec_from_file_location(f"serve_prs_{os.urandom(4).hex()}", SERVE_PATH)
        self.serve = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.serve)
        self.addCleanup(self.serve._collector_stop_event.set)
        import handler, wave_failure, wave_prs
        wave_prs._cache.update({"expires": 0.0, "payload": None}); wave_failure._cache.clear()
        self.httpd = handler.QuietThreadingHTTPServer(("127.0.0.1", 0), self.serve.DashboardHandler)
        self.httpd.daemon_threads, self.port = True, self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True); self.server_thread.start()
        stopped = [False]
        httpd, thread = self.httpd, self.server_thread
        def _stop_server():
            if not stopped[0]:
                stopped[0] = True
                httpd.shutdown(); httpd.server_close(); thread.join(timeout=3)
        self._stop_active_server = _stop_server
        self.addCleanup(_stop_server)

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
        self.fake_gh_spec.write_text(json.dumps({"pr_view": {"matt82198/claude-scripts#42": {"headRefName": "feat/s42"}, "matt82198/aesop#42": {"headRefName": "feat/a42"}}, "run_list": {"matt82198/claude-scripts:feat/s42": [{"databaseId": 901, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u"}], "matt82198/aesop:feat/a42": [{"databaseId": 902, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u"}]}, "run_view": {"matt82198/claude-scripts:901": {"jobs": [{"databaseId": 7001, "name": "pytest", "status": "completed", "conclusion": "failure", "url": "u1"}]}, "matt82198/aesop:902": {"jobs": [{"databaseId": 7002, "name": "shard", "status": "completed", "conclusion": "failure", "url": "u2"}]}}, "api": {"repos/matt82198/claude-scripts/actions/jobs/7001/logs": "FAIL scripts_suite\n", "repos/matt82198/aesop/actions/jobs/7002/logs": "FAIL aesop_suite\n"}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        _, body_a = self._get_json("/api/wave/failure?pr=42&repo=matt82198/claude-scripts")
        _, body_b = self._get_json("/api/wave/failure?pr=42&repo=matt82198/aesop")
        self.assertEqual((body_a["available"], body_a.get("repo"), body_a["branch"]), (True, "matt82198/claude-scripts", "feat/s42"))
        self.assertEqual((body_b["available"], body_b.get("repo"), body_b["branch"]), (True, "matt82198/aesop", "feat/a42"))
        self.assertIn("scripts_suite", body_a["jobs"][0]["log_excerpt"] or "")
        self.assertIn("aesop_suite", body_b["jobs"][0]["log_excerpt"] or "")
        for bad in ("../../evil", "--help", "noslash"): self.assertEqual(self._get_json(f"/api/wave/failure?pr=42&repo={bad}")[0], 400, bad)

    def test_wave_failure_requests_database_id_and_normalizes_ids(self):
        self.fake_gh_spec.write_text(json.dumps({
            "pr_view": {"matt82198/aesop#77": {"headRefName": "feat/dbid"}},
            "run_list": {"matt82198/aesop:feat/dbid": [{"databaseId": 9901, "name": "CI", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/9901"}]},
            "run_view": {"matt82198/aesop:9901": {"jobs": [{"databaseId": 8801, "name": "unit", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/9901/job/8801"}]}},
            "api": {"repos/matt82198/aesop/actions/jobs/8801/logs": "FAIL dbid_log_line\n"},
        }), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/failure?pr=77&repo=matt82198/aesop")
        self.assertEqual((st, body["available"], body["error"]), (200, True, None))
        self.assertIsNotNone(body["latest_run"])
        self.assertEqual(body["latest_run"]["id"], "9901")
        self.assertEqual(len(body["jobs"]), 1)
        self.assertEqual(body["jobs"][0]["id"], 8801)
        self.assertIn("dbid_log_line", body["jobs"][0]["log_excerpt"] or "")

    def test_wave_failure_run_command_failure_reports_unavailable(self):
        self.fake_gh_spec.write_text(json.dumps({
            "pr_view": {"matt82198/aesop#78": {"headRefName": "feat/err"}, "matt82198/aesop#79": {"headRefName": "feat/viewerr"}, "matt82198/aesop#80": {"headRefName": "feat/noruns"}},
            "run_list": {
                "matt82198/aesop:feat/err": {"error": "HTTP 500: GitHub API failed"},
                "matt82198/aesop:feat/viewerr": [{"databaseId": 9902, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u"}],
                "matt82198/aesop:feat/noruns": [],
            },
            "run_view": {"matt82198/aesop:9902": {"error": "HTTP 503: run view unavailable"}},
        }), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st1, b1 = self._get_json("/api/wave/failure?pr=78&repo=matt82198/aesop")
        self.assertEqual((st1, b1["available"], b1["latest_run"], b1["jobs"]), (200, False, None, []))
        self.assertIn("HTTP 500", b1["error"] or "")
        st2, b2 = self._get_json("/api/wave/failure?pr=79&repo=matt82198/aesop")
        self.assertEqual((st2, b2["available"], b2["jobs"]), (200, False, []))
        self.assertIn("HTTP 503", b2["error"] or "")
        st3, b3 = self._get_json("/api/wave/failure?pr=80&repo=matt82198/aesop")
        self.assertEqual((st3, b3["available"], b3["error"], b3["latest_run"], b3["jobs"]), (200, True, None, None, []))

    def test_fallback_pr_mergeable_unknown_not_ready_to_land(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["matt82198/aesop"]}), encoding="utf-8")
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"matt82198/aesop": [
            {"number": 101, "title": "unknown mergeability", "headRefName": "feat/u", "headRefOid": "1111111111111111111111111111111111111111", "mergeable": "UNKNOWN", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/101", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
            {"number": 102, "title": "known mergeable", "headRefName": "feat/m", "headRefOid": "2222222222222222222222222222222222222222", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/102", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
        ]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"]), (200, True))
        by_num = {p["number"]: p for p in body["prs"]}
        self.assertNotEqual(by_num[101]["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(by_num[101]["next_action"], "land")
        self.assertEqual((by_num[102]["lifecycle_state"], by_num[102]["next_action"]), ("READY_TO_LAND", "land"))

    def test_fallback_pr_keeps_review_decision_and_leaves_acr_verdict_unknown(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["matt82198/aesop"]}), encoding="utf-8")
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"matt82198/aesop": [
            {"number": 201, "title": "gh approved", "headRefName": "feat/a", "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/201", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
            {"number": 202, "title": "gh changes", "headRefName": "feat/c", "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/202", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "CHANGES_REQUESTED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
        ]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"]), (200, True))
        by_num = {p["number"]: p for p in body["prs"]}
        self.assertEqual(by_num[201]["review_decision"], "APPROVED")
        self.assertIsNone(by_num[201]["acr_verdict"])
        self.assertEqual(by_num[202]["review_decision"], "CHANGES_REQUESTED")
        self.assertIsNone(by_num[202]["acr_verdict"])

    def test_pr_board_reevaluates_default_candidates_when_local_board_appears(self):
        claude_dir = self.fixture_root / "claude_home"
        (claude_dir / "state").mkdir(parents=True)
        claude_board = claude_dir / "state" / "pr-board.json"
        claude_board.write_text(json.dumps([{"repo": "matt82198/aesop", "pr": 301, "head_sha": "3010301030103010301030103010301030103010", "lifecycle_state": "INTAKE", "owner": "orchestrator", "next_action": "seat"}]), encoding="utf-8")
        os.environ.pop("AESOP_STATE_ROOT", None)
        os.environ["CLAUDE_CONFIG_DIR"] = str(claude_dir)
        self._reload_server()
        st1, b1 = self._get_json("/api/wave/prs")
        self.assertEqual((st1, b1["available"], [p["number"] for p in b1["prs"]]), (200, True, [301]))
        local_board = self.fixture_root / "state" / "pr-board.json"
        local_board.write_text(json.dumps([{"repo": "matt82198/aesop", "pr": 302, "head_sha": "3020302030203020302030203020302030203020", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land"}]), encoding="utf-8")
        st2, b2 = self._get_json("/api/wave/prs")
        self.assertEqual((st2, b2["available"], [p["number"] for p in b2["prs"]]), (200, True, [302]))

    def test_blank_repo_query_param_returns_400(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        bp.write_text(json.dumps([{"repo": "matt82198/aesop", "pr": 401, "head_sha": "4010401040104010401040104010401040104010", "lifecycle_state": "INTAKE", "owner": "orchestrator", "next_action": "seat"}]), encoding="utf-8")
        self.serve.config.reload()
        self.assertEqual(self._get_json("/api/wave/prs?repo=")[0], 400)
        self.assertEqual(self._get_json("/api/wave/failure?pr=42&repo=")[0], 400)

    def test_local_fallback_attaches_repo_slug_to_prs_and_branches_before_filtering(self):
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        for args in (
            ["git", "init", "-b", "main"],
            ["git", "remote", "add", "origin", "https://github.com/matt82198/local-demo.git"],
            ["git", "commit", "--allow-empty", "-m", "init"],
            ["git", "branch", "feat/unopened"],
        ):
            proc = subprocess.run(args, cwd=str(self.fixture_root), env=git_env, capture_output=True, encoding="utf-8", errors="replace", timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"__local__": [
            {"number": 501, "title": "local pr", "headRefName": "feat/opened", "headRefOid": "5010501050105010501050105010501050105010", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/local-demo/pull/501", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "", "statusCheckRollup": []},
        ]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"], body["source"], body["repos"]), (200, True, "gh-local", ["matt82198/local-demo"]))
        self.assertEqual({(p.get("repo"), p["branch"], p["has_pr"]) for p in body["prs"]}, {("matt82198/local-demo", "feat/opened", True), ("matt82198/local-demo", "feat/unopened", False)})
        st_f, filt = self._get_json("/api/wave/prs?repo=matt82198/local-demo")
        self.assertEqual((st_f, {(p.get("repo"), p["branch"]) for p in filt["prs"]}), (200, {("matt82198/local-demo", "feat/opened"), ("matt82198/local-demo", "feat/unopened")}))
        st_o, other = self._get_json("/api/wave/prs?repo=matt82198/other-repo")
        self.assertEqual((st_o, other["prs"], other["repos"]), (200, [], ["matt82198/local-demo"]))


class TestFleetWaveApiCaseCleanup(unittest.TestCase):
    def test_setup_failure_cleans_up_temp_dir_and_env(self):
        before_root = os.environ.get("AESOP_ROOT")
        before_spec = os.environ.get("FAKE_GH_SPEC")

        class _BrokenSetupCase(FleetWaveApiCase):
            def _reload_server(self):
                raise RuntimeError("simulated bind failure")

            def runTest(self):
                pass

        case = _BrokenSetupCase()
        result = unittest.TestResult()
        case.run(result)
        leaked_root = getattr(case, "fixture_root", None)
        after_root = os.environ.get("AESOP_ROOT")
        after_spec = os.environ.get("FAKE_GH_SPEC")
        if leaked_root and leaked_root.exists():
            self.addCleanup(shutil.rmtree, leaked_root, True)
        if before_root is None:
            self.addCleanup(os.environ.pop, "AESOP_ROOT", None)
        else:
            self.addCleanup(os.environ.__setitem__, "AESOP_ROOT", before_root)
        if before_spec is None:
            self.addCleanup(os.environ.pop, "FAKE_GH_SPEC", None)
        else:
            self.addCleanup(os.environ.__setitem__, "FAKE_GH_SPEC", before_spec)

        self.assertEqual(len(result.errors), 1)
        self.assertIsNotNone(leaked_root)
        self.assertFalse(leaked_root.exists(), "fixture_root leaked after setUp failure")
        self.assertEqual(after_root, before_root, "AESOP_ROOT leaked after setUp failure")
        self.assertEqual(after_spec, before_spec, "FAKE_GH_SPEC leaked after setUp failure")


if __name__ == "__main__":
    unittest.main()
