"""Fleet PR board & multi-repo wave failure API tests (Top 10 Item 2 Slice 1)."""
import http.client, importlib.util, json, os, shutil, stat, subprocess, sys, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

UI_PATH = Path(__file__).resolve().parent.parent / "ui"
SERVE_PATH = UI_PATH / "serve.py"
ENV_KEYS = ("AESOP_ROOT", "AESOP_STATE_ROOT", "AESOP_TRANSCRIPTS_ROOT", "AESOP_PR_BOARD_FILE", "AESOP_FLEET_REPOS", "AESOP_GH_BIN", "AESOP_UI_COLLECT_INTERVAL", "AESOP_DEMO", "CLAUDE_CONFIG_DIR", "PORT")
GIT_REPO_ENV_VARS = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX", "GIT_SUPER_PREFIX", "GIT_NAMESPACE",
})


def _handle_remove_readonly(func, path, exc):
    # onerror supplies exc_info, while onexc supplies the exception itself.
    error = exc[1] if isinstance(exc, tuple) else exc
    if isinstance(error, PermissionError) and func in (os.unlink, os.rmdir):
        try:
            os.chmod(path, stat.S_IRWXU)
            func(path)
            return
        except OSError as retry_error:
            error = retry_error
    # fd-based rmtree catches OSError here and can mask it with a parent error.
    raise RuntimeError(f"Failed to remove {path}: {error}") from error


def _rmtree_strict(path):
    if not Path(path).exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_remove_readonly)
    else:
        shutil.rmtree(path, onerror=_handle_remove_readonly)


FAKE_GH = """import json, os, sys
from pathlib import Path
a, s = sys.argv[1:], json.loads(Path(os.environ["FAKE_GH_SPEC"]).read_text(encoding="utf-8"))
r = a[a.index("--repo") + 1] if "--repo" in a else ""
if a[:2] == ["pr", "list"]:
    fields = None
    if "--json" in a:
        fields = [f.strip() for f in a[a.index("--json") + 1].split(",") if f.strip()]
    e = s.get("pr_list", {}).get(r or "__local__", [])
    if isinstance(e, dict) and e.get("error"): sys.stderr.write(e["error"] + "\\n"); sys.exit(1)
    if fields is not None and isinstance(e, list):
        e = [{k: v for k, v in item.items() if k in fields} if isinstance(item, dict) else item for item in e]
    sys.stdout.write(json.dumps(e)); sys.exit(0)
if a[:2] == ["pr", "view"]:
    d = s.get("pr_view", {}).get(f"{r}#{a[2]}")
    if not d: sys.exit(1)
    if "--json" in a and isinstance(d, dict):
        fields = [f.strip() for f in a[a.index("--json") + 1].split(",") if f.strip()]
        d = {k: v for k, v in d.items() if k in fields}
    sys.stdout.write(json.dumps(d)); sys.exit(0)
if a[:2] == ["run", "list"]:
    if "--json" not in a:
        fields = []
    else:
        idx = a.index("--json")
        if idx + 1 >= len(a): sys.stderr.write("missing --json fields\\n"); sys.exit(1)
        fields = [f.strip() for f in a[idx + 1].split(",") if f.strip()]
        valid = {"databaseId", "name", "status", "conclusion", "url", "headBranch", "headSha", "event", "displayTitle"}
        bad = [f for f in fields if f not in valid]
        if bad: sys.stderr.write(f'Unknown JSON field: "{bad[0]}"\\n'); sys.exit(1)
    e = s.get("run_list", {}).get(f"{r}:{a[a.index('--branch') + 1]}", [])
    if isinstance(e, dict) and e.get("error"): sys.stderr.write(e["error"] + "\\n"); sys.exit(1)
    if isinstance(e, list):
        e = [{k: v for k, v in item.items() if k in fields} if isinstance(item, dict) else item for item in e]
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
        self.addCleanup(_rmtree_strict, self.fixture_root)
        for sub in ("state", "transcripts"): (self.fixture_root / sub).mkdir(parents=True)
        saved_env = {k: os.environ.get(k) for k in (*ENV_KEYS, "FAKE_GH_SPEC")}
        def _restore_env():
            for k, v in saved_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            cfg = sys.modules.get("config")
            if cfg is not None and hasattr(cfg, "reload"):
                cfg.reload()
            wp = sys.modules.get("wave_prs")
            if wp is not None and hasattr(wp, "_cache"):
                wp._cache.update({"expires": 0.0, "payload": None})
            wf = sys.modules.get("wave_failure")
            if wf is not None and hasattr(wf, "_cache"):
                wf._cache.clear()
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

    def _fixture_git_env(self):
        env = {k: v for k, v in os.environ.items() if k not in GIT_REPO_ENV_VARS}
        env.update({"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"})
        return env

    def _init_fixture_git_repo(self, origin_url, branches=()):
        git_env = self._fixture_git_env()
        cmds = [
            ["git", "init", "-b", "main"],
            ["git", "remote", "add", "origin", origin_url],
            ["git", "commit", "--allow-empty", "-m", "init"],
            *([["git", "branch", b] for b in branches]),
        ]
        for args in cmds:
            proc = subprocess.run(args, cwd=str(self.fixture_root), env=git_env, capture_output=True, encoding="utf-8", errors="replace", timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)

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
        rows = [{"repo": "matt82198/aesop", "pr": 1609, "head_sha": "5f4374b51504af3829399e6814b3a07d5be19719", "lifecycle_state": "ACR_SEAT", "owner": "reviewer", "next_action": "review"}, {"repo": "matt82198/claude-scripts", "pr": 591, "head_sha": "de7026bae1e08fd3097ba7fef9e36090434fd501", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "ci": "passing", "acr_verdict": "APPROVED"}, {"repo": "matt82198/claude-config", "pr": 882, "head_sha": "1c64aab221a34f610c3a61d17d9114433bc54831", "lifecycle_state": "FIX_R1", "owner": "worker", "next_action": "fix r1"}]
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
        self.fake_gh_spec.write_text(json.dumps({"pr_view": {"matt82198/claude-scripts#42": {"headRefName": "feat/s42", "headRefOid": "a" * 40}, "matt82198/aesop#42": {"headRefName": "feat/a42", "headRefOid": "b" * 40}}, "run_list": {"matt82198/claude-scripts:feat/s42": [{"databaseId": 901, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u", "headSha": "a" * 40}], "matt82198/aesop:feat/a42": [{"databaseId": 902, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u", "headSha": "b" * 40}]}, "run_view": {"matt82198/claude-scripts:901": {"jobs": [{"databaseId": 7001, "name": "pytest", "status": "completed", "conclusion": "failure", "url": "u1"}]}, "matt82198/aesop:902": {"jobs": [{"databaseId": 7002, "name": "shard", "status": "completed", "conclusion": "failure", "url": "u2"}]}}, "api": {"repos/matt82198/claude-scripts/actions/jobs/7001/logs": "FAIL scripts_suite\n", "repos/matt82198/aesop/actions/jobs/7002/logs": "FAIL aesop_suite\n"}}), encoding="utf-8")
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
            "pr_view": {"matt82198/aesop#77": {"headRefName": "feat/dbid", "headRefOid": "c" * 40}},
            "run_list": {"matt82198/aesop:feat/dbid": [{"databaseId": 9901, "name": "CI", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/9901", "headSha": "c" * 40}]},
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
            "pr_view": {"matt82198/aesop#78": {"headRefName": "feat/err", "headRefOid": "d" * 40}, "matt82198/aesop#79": {"headRefName": "feat/viewerr", "headRefOid": "e" * 40}, "matt82198/aesop#80": {"headRefName": "feat/noruns", "headRefOid": "f" * 40}},
            "run_list": {
                "matt82198/aesop:feat/err": {"error": "HTTP 500: GitHub API failed"},
                "matt82198/aesop:feat/viewerr": [{"databaseId": 9902, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u", "headSha": "e" * 40}],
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
            {"number": 101, "title": "unknown mergeability", "headRefName": "feat/u", "headRefOid": "1111111111111111111111111111111111111111", "mergeable": "UNKNOWN", "mergeStateStatus": "CLEAN", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/101", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
            {"number": 102, "title": "known mergeable", "headRefName": "feat/m", "headRefOid": "2222222222222222222222222222222222222222", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/102", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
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
        self._init_fixture_git_repo("https://github.com/matt82198/local-demo.git", branches=("feat/unopened",))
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

    def test_fixture_git_commands_ignore_caller_git_env(self):
        canary_dir = Path(tempfile.mkdtemp(prefix="aesop-canary-git-"))
        self.addCleanup(_rmtree_strict, canary_dir)
        clean_env = {k: v for k, v in os.environ.items() if k not in GIT_REPO_ENV_VARS}
        clean_env.update({"GIT_AUTHOR_NAME": "Canary", "GIT_AUTHOR_EMAIL": "canary@example.com", "GIT_COMMITTER_NAME": "Canary", "GIT_COMMITTER_EMAIL": "canary@example.com"})
        for args in (["git", "init", "-b", "main"], ["git", "commit", "--allow-empty", "-m", "canary"]):
            proc = subprocess.run(args, cwd=str(canary_dir), env=clean_env, capture_output=True, encoding="utf-8", errors="replace", timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        poison_keys = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
        saved_git = {k: os.environ.get(k) for k in poison_keys}
        def _restore_git():
            for k, v in saved_git.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.addCleanup(_restore_git)
        os.environ["GIT_DIR"] = str(canary_dir / ".git")
        os.environ["GIT_WORK_TREE"] = str(canary_dir)
        os.environ["GIT_INDEX_FILE"] = str(canary_dir / ".git" / "index")
        self._init_fixture_git_repo("https://github.com/matt82198/local-demo.git", branches=("feat/unopened",))
        self.assertTrue((self.fixture_root / ".git").is_dir(), "fixture git init was redirected by caller GIT_DIR")
        canary_remote = subprocess.run(["git", "remote"], cwd=str(canary_dir), env=clean_env, capture_output=True, encoding="utf-8", errors="replace", timeout=15)
        self.assertEqual(canary_remote.stdout.strip(), "", "caller canary repo was mutated by fixture git remote add")
        canary_branch = subprocess.run(["git", "branch", "--list", "feat/unopened"], cwd=str(canary_dir), env=clean_env, capture_output=True, encoding="utf-8", errors="replace", timeout=15)
        self.assertEqual(canary_branch.stdout.strip(), "", "caller canary repo was mutated by fixture git branch")

    def test_ready_to_land_preserves_none_and_unknown_ci_without_rollup(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        rows = [
            {"repo": "matt82198/aesop", "pr": 601, "head_sha": "6010601060106010601060106010601060106010", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "ci": "none"},
            {"repo": "matt82198/aesop", "pr": 602, "head_sha": "6020602060206020602060206020602060206020", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "ci": "unknown"},
            {"repo": "matt82198/aesop", "pr": 603, "head_sha": "6030603060306030603060306030603060306030", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land"},
            {"repo": "matt82198/aesop", "pr": 604, "head_sha": "6040604060406040604060406040604060406040", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "ci": "passing"},
            {"repo": "matt82198/aesop", "pr": 605, "head_sha": "6050605060506050605060506050605060506050", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
        ]
        bp.write_text(json.dumps(rows), encoding="utf-8"); self.serve.config.reload()
        st, body = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st, body["available"]), (200, True))
        by_num = {p["number"]: p for p in body["prs"]}
        self.assertEqual(by_num[601]["ci"], "none")
        self.assertEqual(by_num[602]["ci"], "unknown")
        self.assertNotEqual(by_num[602]["ci"], by_num[601]["ci"])
        self.assertEqual(by_num[603]["ci"], "none")
        self.assertEqual(by_num[604]["ci"], "passing")
        self.assertEqual(by_num[605]["ci"], "passing")

    def test_local_fallback_fork_origin_uses_pr_url_slug_and_origin_for_branches(self):
        self._init_fixture_git_repo("https://github.com/forkuser/aesop.git", branches=("feat/local-only",))
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"__local__": [
            {"number": 701, "title": "upstream pr", "headRefName": "feat/upstream-pr", "headRefOid": "7010701070107010701070107010701070107010", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/upstreamorg/aesop/pull/701", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
        ]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"], body["source"], body["repos"]), (200, True, "gh-local", ["forkuser/aesop", "upstreamorg/aesop"]))
        self.assertEqual({(p.get("repo"), p["branch"], p["has_pr"]) for p in body["prs"]}, {("upstreamorg/aesop", "feat/upstream-pr", True), ("forkuser/aesop", "feat/local-only", False)})
        st_up, up = self._get_json("/api/wave/prs?repo=upstreamorg/aesop")
        self.assertEqual((st_up, [(p["repo"], p["number"]) for p in up["prs"]]), (200, [("upstreamorg/aesop", 701)]))
        st_fk, fk = self._get_json("/api/wave/prs?repo=forkuser/aesop")
        self.assertEqual((st_fk, [(p["repo"], p["branch"], p["has_pr"]) for p in fk["prs"]]), (200, [("forkuser/aesop", "feat/local-only", False)]))

    def test_fake_gh_run_list_projects_requested_json_fields(self):
        self.fake_gh_spec.write_text(json.dumps({
            "run_list": {"matt82198/aesop:feat/proj": [{"databaseId": 9901, "name": "CI", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/9901"}]},
        }), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(self.fake_gh_py), "run", "list", "--branch", "feat/proj", "--limit", "1", "--json", "name,status", "--repo", "matt82198/aesop"],
            cwd=str(self.fixture_root), capture_output=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = json.loads(proc.stdout)
        self.assertEqual(rows, [{"name": "CI", "status": "completed"}])
        proc_no_json = subprocess.run(
            [sys.executable, str(self.fake_gh_py), "run", "list", "--branch", "feat/proj", "--limit", "1", "--repo", "matt82198/aesop"],
            cwd=str(self.fixture_root), capture_output=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc_no_json.returncode, 0, proc_no_json.stderr)
        self.assertEqual(json.loads(proc_no_json.stdout), [{}])

    def test_repo_filtered_request_keeps_healthy_repo_rows_when_other_repo_fails(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["matt82198/aesop", "matt82198/claude-scripts"]}), encoding="utf-8")
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {
            "matt82198/aesop": [{"number": 1609, "title": "fix sweep", "headRefName": "fix/sweep", "headRefOid": "5f4374b51504af3829399e6814b3a07d5be19719", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/aesop/pull/1609", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}],
            "matt82198/claude-scripts": {"error": "HTTP 502"},
        }}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st_ok, body_ok = self._get_json("/api/wave/prs?repo=matt82198/aesop")
        self.assertEqual((st_ok, body_ok["available"], body_ok["error"], [p["number"] for p in body_ok["prs"]]), (200, True, None, [1609]))
        st_bad, body_bad = self._get_json("/api/wave/prs?repo=matt82198/claude-scripts")
        self.assertEqual((st_bad, body_bad["available"], body_bad["prs"]), (200, False, []))
        self.assertIn("HTTP 502", body_bad["error"] or "")
        st_all, body_all = self._get_json("/api/wave/prs")
        self.assertEqual((st_all, body_all["available"], [p["number"] for p in body_all["prs"]], body_all["repos"]), (200, False, [1609], ["matt82198/aesop"]))
        self.assertIn("matt82198/claude-scripts", body_all["error"] or "")
        self.assertIn("matt82198/claude-scripts", body_all.get("repo_errors") or {})
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {
            "matt82198/aesop": {"error": "HTTP 503"},
            "matt82198/claude-scripts": [{"number": 591, "title": "board", "headRefName": "feat/board", "headRefOid": "de7026bae1e08fd3097ba7fef9e36090434fd501", "mergeable": "MERGEABLE", "isDraft": False, "url": "https://github.com/matt82198/claude-scripts/pull/591", "createdAt": "2026-12-12T19:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}],
        }}), encoding="utf-8")
        st_second, body_second = self._get_json("/api/wave/prs?repo=matt82198/claude-scripts&force=1")
        self.assertEqual((st_second, body_second["available"], body_second["error"], [p["number"] for p in body_second["prs"]]), (200, True, None, [591]))

    def test_cache_ttl_starts_after_collection_finishes(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["matt82198/aesop"]}), encoding="utf-8")
        self.serve.config.reload()
        import wave_prs
        wave_prs._cache.update({"expires": 0.0, "payload": None})
        clock = [1000.0]
        calls = [0]
        def _fake_time():
            return clock[0]
        def _slow_collect(slug=""):
            calls[0] += 1
            clock[0] += 7.0
            return True, None, [{"repo": slug, "number": 801, "title": "slow", "branch": "feat/slow", "head_sha": "8" * 40, "url": "https://github.com/matt82198/aesop/pull/801", "ci": "passing", "mergeable": "MERGEABLE", "is_draft": False, "review_decision": "APPROVED", "created_at": "", "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "acr_verdict": None, "blocker": None, "has_pr": True}]
        with mock.patch.object(wave_prs.time, "time", side_effect=_fake_time), mock.patch.object(wave_prs, "_collect_prs", side_effect=_slow_collect):
            first = wave_prs.get_wave_prs(force=True)
            clock[0] += 2.0
            second = wave_prs.get_wave_prs()
            self.assertEqual((first["available"], second["available"], calls[0]), (True, True, 1))
            clock[0] += wave_prs._CACHE_TTL_SECONDS
            third = wave_prs.get_wave_prs()
        self.assertEqual((third["available"], calls[0]), (True, 2))

    def _collect_single_approved_pr(self, merge_state_status, *, include_field=True, number=900):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["acme/widgets"]}), encoding="utf-8")
        pr_item = {
            "number": number,
            "title": f"pr {number}",
            "headRefName": f"feat/pr-{number}",
            "headRefOid": "a" * 40,
            "mergeable": "MERGEABLE",
            "isDraft": False,
            "url": f"https://github.com/acme/widgets/pull/{number}",
            "createdAt": "2026-12-12T20:00:00Z",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        if include_field:
            pr_item["mergeStateStatus"] = merge_state_status
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"acme/widgets": [pr_item]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        st, body = self._get_json("/api/wave/prs")
        self.assertEqual((st, body["available"], len(body["prs"])), (200, True, 1))
        return body["prs"][0]

    def test_merge_state_clean_is_ready_to_land(self):
        row = self._collect_single_approved_pr("CLEAN", number=901)
        self.assertEqual(row.get("merge_state_status"), "CLEAN")
        self.assertEqual((row["lifecycle_state"], row["next_action"], row["blocker"]), ("READY_TO_LAND", "land", None))

    def test_merge_state_has_hooks_is_ready_to_land(self):
        row = self._collect_single_approved_pr("HAS_HOOKS", number=902)
        self.assertEqual(row.get("merge_state_status"), "HAS_HOOKS")
        self.assertEqual((row["lifecycle_state"], row["next_action"], row["blocker"]), ("READY_TO_LAND", "land", None))

    def test_merge_state_behind_not_ready_to_land(self):
        row = self._collect_single_approved_pr("BEHIND", number=903)
        self.assertEqual(row["lifecycle_state"], "BEHIND")
        self.assertNotEqual(row["next_action"], "land")
        self.assertEqual(row["next_action"], "update branch")
        self.assertEqual(row["blocker"], "Behind base branch")

    def test_merge_state_blocked_not_ready_to_land(self):
        row = self._collect_single_approved_pr("BLOCKED", number=904)
        self.assertEqual(row["lifecycle_state"], "BLOCKED")
        self.assertNotEqual(row["next_action"], "land")
        self.assertEqual(row["next_action"], "unblock")
        self.assertEqual(row["blocker"], "Blocked by branch protection")

    def test_merge_state_dirty_not_ready_to_land(self):
        row = self._collect_single_approved_pr("DIRTY", number=905)
        self.assertEqual(row["lifecycle_state"], "DIRTY")
        self.assertNotEqual(row["next_action"], "land")
        self.assertEqual(row["next_action"], "resolve conflicts")
        self.assertEqual(row["blocker"], "Merge conflict")

    def test_merge_state_draft_not_ready_to_land(self):
        row = self._collect_single_approved_pr("DRAFT", number=906)
        self.assertEqual(row["lifecycle_state"], "DRAFT")
        self.assertNotEqual(row["next_action"], "land")
        self.assertEqual(row["next_action"], "mark ready")
        self.assertEqual(row["blocker"], "Draft — not ready for review")

    def test_merge_state_unstable_not_ready_to_land(self):
        row = self._collect_single_approved_pr("UNSTABLE", number=907)
        self.assertEqual(row["lifecycle_state"], "UNSTABLE")
        self.assertNotEqual(row["next_action"], "land")
        self.assertEqual(row["next_action"], "fix checks")
        self.assertEqual(row["blocker"], "Checks unstable")

    def test_merge_state_unknown_not_ready_to_land(self):
        row = self._collect_single_approved_pr("UNKNOWN", number=908)
        self.assertEqual(row["lifecycle_state"], "UNKNOWN")
        self.assertNotEqual(row["next_action"], "land")
        self.assertEqual(row["blocker"], "Merge state unknown")

    def test_merge_state_missing_and_unrecognized_not_ready_to_land(self):
        missing = self._collect_single_approved_pr(None, include_field=False, number=909)
        self.assertNotEqual(missing["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(missing["next_action"], "land")
        self.assertEqual(missing["lifecycle_state"], "UNKNOWN")
        self.assertEqual(missing["blocker"], "Merge state unknown")
        future = self._collect_single_approved_pr("FUTURE_STATUS", number=910)
        self.assertNotEqual(future["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(future["next_action"], "land")
        self.assertEqual(future["lifecycle_state"], "UNKNOWN")
        self.assertEqual(future["blocker"], "Merge state unknown")

    def test_parse_remote_slug_ssh_with_port(self):
        import wave_prs
        self.assertEqual(wave_prs._parse_github_repo_slug("ssh://git@github.com:22/acme/widgets.git"), "acme/widgets")
        self._init_fixture_git_repo("ssh://git@github.com:22/acme/widgets.git", branches=("feat/port-remote",))
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"__local__": []}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        st, body = self._get_json("/api/wave/prs?repo=acme/widgets")
        self.assertEqual((st, body["available"], body["repos"]), (200, True, ["acme/widgets"]))
        self.assertEqual([(p["repo"], p["branch"]) for p in body["prs"]], [("acme/widgets", "feat/port-remote")])

    def test_parse_remote_slug_ssh_without_port(self):
        import wave_prs
        self.assertEqual(wave_prs._parse_github_repo_slug("ssh://git@github.com/acme/widgets.git"), "acme/widgets")
        self.assertEqual(wave_prs._parse_github_repo_slug("ssh://git@github.com/acme/widgets"), "acme/widgets")

    def test_parse_remote_slug_https(self):
        import wave_prs
        self.assertEqual(wave_prs._parse_github_repo_slug("https://github.com/acme/widgets.git"), "acme/widgets")
        self.assertEqual(wave_prs._parse_github_repo_slug("https://github.com/acme/widgets"), "acme/widgets")
        self.assertEqual(wave_prs._parse_github_repo_slug("https://github.com/acme/widgets/pull/42"), "acme/widgets")

    def test_parse_remote_slug_scp_form(self):
        import wave_prs
        self.assertEqual(wave_prs._parse_github_repo_slug("git@github.com:acme/widgets.git"), "acme/widgets")
        self.assertEqual(wave_prs._parse_github_repo_slug("git@github.com:acme/widgets"), "acme/widgets")

    def test_parse_remote_slug_rejects_non_github_and_malformed(self):
        import wave_prs
        for bad in (
            "https://evil-github.com/acme/widgets.git",
            "https://github.com.evil.com/acme/widgets.git",
            "git@evil-github.com:acme/widgets.git",
            "ssh://git@evil.example/github.com/acme/widgets.git",
            "ssh://git@github.com:notaport/acme/widgets.git",
            "https://github.com/onlyowner",
        ):
            self.assertEqual(wave_prs._parse_github_repo_slug(bad), "", bad)

    def _assert_malformed_rollup_unavailable(self, rollup_value):
        import wave_prs
        bp = self.fixture_root / "state" / "pr-board.json"
        row = {
            "repo": "acme/widgets",
            "pr": 950,
            "head_sha": "d" * 40,
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "statusCheckRollup": rollup_value,
        }
        bp.write_text(json.dumps([row]), encoding="utf-8")
        self.serve.config.reload()
        direct = wave_prs.get_wave_prs(force=True)
        self.assertEqual((direct["available"], direct["prs"]), (False, []), repr(rollup_value))
        self.assertIn("pr-board.json", direct["error"] or "", repr(rollup_value))
        st, body = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st, body["available"], body["prs"]), (200, False, []), repr(rollup_value))
        self.assertIn("pr-board.json", body["error"] or "", repr(rollup_value))

        # Also verify the GitHub collector path rejects the same malformed rollup.
        bp.unlink()
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["acme/widgets"]}), encoding="utf-8")
        gh_item = {
            "number": 950,
            "title": "malformed rollup",
            "headRefName": "feat/malformed-rollup",
            "headRefOid": "d" * 40,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "url": "https://github.com/acme/widgets/pull/950",
            "createdAt": "2026-12-12T20:00:00Z",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": rollup_value,
        }
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"acme/widgets": [gh_item]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        gh_direct = wave_prs.get_wave_prs(force=True)
        self.assertEqual((gh_direct["available"], gh_direct["source"], gh_direct["prs"]), (False, "gh-repos", []), repr(rollup_value))
        self.assertIn("Could not parse gh output", gh_direct["error"] or "", repr(rollup_value))
        st_gh, body_gh = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st_gh, body_gh["available"], body_gh["source"], body_gh["prs"]), (200, False, "gh-repos", []), repr(rollup_value))
        self.assertIn("Could not parse gh output", body_gh["error"] or "", repr(rollup_value))

    def test_malformed_status_check_rollup_null_entry_returns_unavailable(self):
        self._assert_malformed_rollup_unavailable([None])

    def test_malformed_status_check_rollup_string_entry_returns_unavailable(self):
        self._assert_malformed_rollup_unavailable(["SUCCESS"])

    def test_malformed_status_check_rollup_non_list_returns_unavailable(self):
        for bad_rollup in ("passing", 123, {}, {"status": "COMPLETED"}, None):
            self._assert_malformed_rollup_unavailable(bad_rollup)

    def test_pr_board_merge_state_blocker_matches_github_collector(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        cases = (
            ("BLOCKED", "Blocked by branch protection", 960, 961),
            ("BEHIND", "Behind base branch", 963, 964),
            ("DIRTY", "Merge conflict", 965, 966),
        )
        for merge_state, expected_blocker, camel_num, snake_num in cases:
            if bp.exists():
                bp.unlink()
            gh_row = self._collect_single_approved_pr(merge_state, number=camel_num)
            self.assertEqual(gh_row["blocker"], expected_blocker, merge_state)
            rows = [
                {
                    "repo": "acme/widgets",
                    "pr": camel_num,
                    "head_sha": "a" * 40,
                    "lifecycle_state": "READY_TO_LAND",
                    "owner": "orchestrator",
                    "next_action": "land",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": merge_state,
                    "isDraft": False,
                    "reviewDecision": "APPROVED",
                    "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                },
                {
                    "repo": "acme/widgets",
                    "pr": snake_num,
                    "head_sha": "b" * 40,
                    "lifecycle_state": "READY_TO_LAND",
                    "owner": "orchestrator",
                    "next_action": "land",
                    "mergeable": "MERGEABLE",
                    "merge_state_status": merge_state,
                    "is_draft": False,
                    "review_decision": "APPROVED",
                    "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                },
            ]
            bp.write_text(json.dumps(rows), encoding="utf-8")
            self.serve.config.reload()
            st, body = self._get_json("/api/wave/prs?force=1")
            self.assertEqual((st, body["available"], body.get("source")), (200, True, "pr-board"), merge_state)
            by_num = {p["number"]: p for p in body["prs"]}
            for num in (camel_num, snake_num):
                self.assertEqual(by_num[num]["blocker"], gh_row["blocker"], (merge_state, num))
                self.assertEqual(by_num[num]["lifecycle_state"], gh_row["lifecycle_state"], (merge_state, num))
                self.assertEqual(by_num[num]["next_action"], gh_row["next_action"], (merge_state, num))

    def test_no_review_blocker_matches_between_pr_board_and_github_collector(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["acme/widgets"]}), encoding="utf-8")
        pr_item = {
            "number": 962,
            "title": "clean passing unreviewed",
            "headRefName": "feat/pr-962",
            "headRefOid": "a" * 40,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "url": "https://github.com/acme/widgets/pull/962",
            "createdAt": "2026-12-12T20:00:00Z",
            "reviewDecision": "",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"acme/widgets": [pr_item]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        st_gh, body_gh = self._get_json("/api/wave/prs")
        self.assertEqual((st_gh, body_gh["available"], body_gh.get("source"), len(body_gh["prs"])), (200, True, "gh-repos", 1))
        gh_row = body_gh["prs"][0]

        board_row = {
            "repo": "acme/widgets",
            "pr": 962,
            "head_sha": "a" * 40,
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "reviewDecision": "",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        board_out = self._read_single_pr_board_rows([board_row])[962]
        self.assertEqual(board_out["blocker"], "Awaiting review seat")
        self.assertEqual(gh_row["blocker"], board_out["blocker"])
        self.assertEqual((gh_row["lifecycle_state"], gh_row["next_action"]), (board_out["lifecycle_state"], board_out["next_action"]))

    def test_demo_mode_invalid_repo_matches_live_mode_error(self):
        import wave_prs
        for bad in ("invalid", "", "../evil"):
            os.environ.pop("AESOP_DEMO", None)
            live = wave_prs.get_wave_prs(repo=bad)
            os.environ["AESOP_DEMO"] = "1"
            demo_resp = wave_prs.get_wave_prs(repo=bad)
            keys = ("available", "error", "source", "repos", "prs")
            self.assertEqual(
                {k: demo_resp.get(k) for k in keys},
                {k: live.get(k) for k in keys},
                bad,
            )
            self.assertFalse(demo_resp["available"], bad)
            self.assertEqual(demo_resp["source"], "invalid", bad)
        demo_all = wave_prs.get_wave_prs()
        self.assertTrue(demo_all["available"])
        self.assertTrue(len(demo_all["prs"]) > 0)

    def _collect_single_approved_pr_with_rollup(self, rollup, number):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["acme/widgets"]}), encoding="utf-8")
        pr_item = {
            "number": number,
            "title": f"pr {number}",
            "headRefName": f"feat/pr-{number}",
            "headRefOid": "c" * 40,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "url": f"https://github.com/acme/widgets/pull/{number}",
            "createdAt": "2026-12-12T20:00:00Z",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": rollup,
        }
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"acme/widgets": [pr_item]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        return self._get_json("/api/wave/prs")

    def test_rollup_empty_object_never_passes_or_lands(self):
        import wave_prs
        self.assertNotEqual(wave_prs._rollup_ci([{}]), "passing")
        st, body = self._collect_single_approved_pr_with_rollup([{}], number=970)
        self.assertEqual(st, 200)
        if body["available"]:
            self.assertEqual(len(body["prs"]), 1)
            row = body["prs"][0]
            self.assertEqual(row["ci"], "unknown")
            self.assertNotEqual(row["lifecycle_state"], "READY_TO_LAND")
            self.assertNotEqual(row["next_action"], "land")
            self.assertIsNotNone(row["blocker"])

    def test_rollup_name_only_entry_never_passes_or_lands(self):
        import wave_prs
        rollup = [{"name": "pytest"}]
        self.assertNotEqual(wave_prs._rollup_ci(rollup), "passing")
        st, body = self._collect_single_approved_pr_with_rollup(rollup, number=971)
        self.assertEqual(st, 200)
        if body["available"]:
            self.assertEqual(len(body["prs"]), 1)
            row = body["prs"][0]
            self.assertEqual(row["ci"], "unknown")
            self.assertNotEqual(row["lifecycle_state"], "READY_TO_LAND")
            self.assertNotEqual(row["next_action"], "land")
            self.assertIsNotNone(row["blocker"])

    def test_rollup_pass_mixed_with_empty_object_never_passes_or_lands(self):
        import wave_prs
        rollup = [{"status": "COMPLETED", "conclusion": "SUCCESS"}, {}]
        self.assertNotEqual(wave_prs._rollup_ci(rollup), "passing")
        st, body = self._collect_single_approved_pr_with_rollup(rollup, number=972)
        self.assertEqual(st, 200)
        if body["available"]:
            self.assertEqual(len(body["prs"]), 1)
            row = body["prs"][0]
            self.assertEqual(row["ci"], "unknown")
            self.assertNotEqual(row["lifecycle_state"], "READY_TO_LAND")
            self.assertNotEqual(row["next_action"], "land")
            self.assertIsNotNone(row["blocker"])

    def test_pr_board_contradictory_failing_ci_never_yields_ready_to_land(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        row = {
            "repo": "acme/widgets",
            "pr": 973,
            "head_sha": "d" * 40,
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "ci": "failing",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "reviewDecision": "APPROVED",
        }
        bp.write_text(json.dumps([row]), encoding="utf-8")
        self.serve.config.reload()
        st, body = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st, body["available"], body.get("source")), (200, True, "pr-board"))
        self.assertEqual(len(body["prs"]), 1)
        out = body["prs"][0]
        self.assertEqual(out["ci"], "failing")
        self.assertEqual(out["blocker"], "CI failing")
        self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(out["next_action"], "land")
        self.assertEqual((out["lifecycle_state"], out["next_action"]), ("UNSTABLE", "fix checks"))

    def test_pr_board_contradictory_explicit_blockers_suppress_land(self):
        bp = self.fixture_root / "state" / "pr-board.json"
        base = {
            "repo": "acme/widgets",
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "reviewDecision": "APPROVED",
            "ci": "passing",
        }
        rows = [
            {**base, "pr": 974, "head_sha": "1" * 40, "is_draft": True},
            {**base, "pr": 975, "head_sha": "2" * 40, "mergeable": "CONFLICTING"},
            {**base, "pr": 976, "head_sha": "3" * 40, "mergeStateStatus": "BLOCKED"},
            {**base, "pr": 977, "head_sha": "4" * 40, "ci": "pending"},
            {**base, "pr": 978, "head_sha": "5" * 40, "review_decision": "CHANGES_REQUESTED"},
            {**base, "pr": 979, "head_sha": "6" * 40, "ci": "none"},
            {**{k: v for k, v in base.items() if k != "ci"}, "pr": 980, "head_sha": "7" * 40, "statusCheckRollup": [{}]},
            {**base, "pr": 994, "head_sha": "8" * 40, "blocker": "Manual hold pending release"},
        ]
        bp.write_text(json.dumps(rows), encoding="utf-8")
        self.serve.config.reload()
        st, body = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st, body["available"], body.get("source")), (200, True, "pr-board"))
        by_num = {p["number"]: p for p in body["prs"]}
        self.assertEqual(set(by_num.keys()), {974, 975, 976, 977, 978, 979, 980, 994})
        for num, out in by_num.items():
            self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND", num)
            self.assertNotEqual(out["next_action"], "land", num)
            self.assertIsNotNone(out["blocker"], num)
        self.assertEqual(by_num[994]["blocker"], "Manual hold pending release")

    def _read_single_pr_board_rows(self, rows):
        bp = self.fixture_root / "state" / "pr-board.json"
        bp.write_text(json.dumps(rows), encoding="utf-8")
        self.serve.config.reload()
        st, body = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st, body["available"], body.get("source")), (200, True, "pr-board"))
        return {p["number"]: p for p in body["prs"]}

    def test_pr_board_p1_adverse_acr_verdict_without_review_decision_never_lands(self):
        row = {
            "repo": "acme/widgets",
            "pr": 981,
            "head_sha": "8" * 40,
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "ci": "passing",
            "acr_verdict": "CHANGES_REQUESTED",
        }
        out = self._read_single_pr_board_rows([row])[981]
        self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(out["next_action"], "land")
        self.assertEqual((out["lifecycle_state"], out["next_action"]), ("FIX_R1", "fix r1"))
        self.assertEqual(out["acr_verdict"], "CHANGES_REQUESTED")
        self.assertIsNotNone(out["blocker"])

    def test_pr_board_adverse_acr_verdict_with_approved_review_decision_never_lands(self):
        base = {
            "repo": "acme/widgets",
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "ci": "passing",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "review_decision": "APPROVED",
        }
        rows = [
            {**base, "pr": 982, "head_sha": "9" * 40, "acr_verdict": "CHANGES_REQUESTED"},
            {**base, "pr": 983, "head_sha": "a" * 40, "acr_verdict": "ESCALATE_HUMAN"},
            {**base, "pr": 984, "head_sha": "b" * 40, "acr_verdict": "PENDING"},
        ]
        by_num = self._read_single_pr_board_rows(rows)
        for num, expected_state in ((982, "FIX_R1"), (983, "HELD_MATT"), (984, "ACR_SEAT")):
            out = by_num[num]
            self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND", num)
            self.assertNotEqual(out["next_action"], "land", num)
            self.assertEqual(out["lifecycle_state"], expected_state, num)
            self.assertIsNotNone(out["blocker"], num)

    def test_pr_board_changes_requested_review_decision_with_approved_acr_verdict_never_lands(self):
        row = {
            "repo": "acme/widgets",
            "pr": 985,
            "head_sha": "c" * 40,
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "ci": "passing",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
            "review_decision": "CHANGES_REQUESTED",
            "acr_verdict": "APPROVED",
        }
        out = self._read_single_pr_board_rows([row])[985]
        self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(out["next_action"], "land")
        self.assertEqual((out["lifecycle_state"], out["next_action"]), ("FIX_R1", "fix r1"))
        self.assertIsNotNone(out["blocker"])

    def test_pr_board_both_review_fields_absent_never_lands(self):
        row = {
            "repo": "acme/widgets",
            "pr": 986,
            "head_sha": "d" * 40,
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "ci": "passing",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
        }
        out = self._read_single_pr_board_rows([row])[986]
        self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(out["next_action"], "land")
        self.assertEqual((out["lifecycle_state"], out["next_action"]), ("INTAKE", "seat"))
        self.assertIsNone(out["acr_verdict"])
        self.assertIsNotNone(out["blocker"])

    def test_pr_board_unrecognized_acr_verdict_never_lands(self):
        base = {
            "repo": "acme/widgets",
            "lifecycle_state": "READY_TO_LAND",
            "owner": "orchestrator",
            "next_action": "land",
            "ci": "passing",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "isDraft": False,
        }
        rows = [
            {**base, "pr": 987, "head_sha": "e" * 40, "acr_verdict": "MAYBE_LATER"},
            {**base, "pr": 988, "head_sha": "f" * 40, "review_decision": "APPROVED", "acr_verdict": "NEEDS_DISCUSSION"},
        ]
        by_num = self._read_single_pr_board_rows(rows)
        for num in (987, 988):
            out = by_num[num]
            self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND", num)
            self.assertNotEqual(out["next_action"], "land", num)
            self.assertEqual((out["lifecycle_state"], out["next_action"]), ("UNKNOWN", "recheck"), num)
            self.assertIsNotNone(out["blocker"], num)

    def test_pr_board_missing_ci_or_unknown_mergeable_never_lands(self):
        rows = [
            {
                "repo": "acme/widgets",
                "pr": 989,
                "head_sha": "1" * 40,
                "lifecycle_state": "READY_TO_LAND",
                "owner": "orchestrator",
                "next_action": "land",
                "review_decision": "APPROVED",
                "acr_verdict": "APPROVED",
            },
            {
                "repo": "acme/widgets",
                "pr": 990,
                "head_sha": "2" * 40,
                "lifecycle_state": "READY_TO_LAND",
                "owner": "orchestrator",
                "next_action": "land",
                "ci": "passing",
                "mergeable": "UNKNOWN",
                "review_decision": "APPROVED",
                "acr_verdict": "APPROVED",
            },
        ]
        by_num = self._read_single_pr_board_rows(rows)
        for num in (989, 990):
            out = by_num[num]
            self.assertNotEqual(out["lifecycle_state"], "READY_TO_LAND", num)
            self.assertNotEqual(out["next_action"], "land", num)
            self.assertIsNotNone(out["blocker"], num)

    def test_pr_board_fully_agreeing_row_remains_ready_to_land(self):
        rows = [
            {
                "repo": "acme/widgets",
                "pr": 991,
                "head_sha": "3" * 40,
                "lifecycle_state": "READY_TO_LAND",
                "owner": "orchestrator",
                "next_action": "land",
                "ci": "passing",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "isDraft": False,
                "review_decision": "APPROVED",
                "acr_verdict": "APPROVED",
            },
            {
                "repo": "acme/widgets",
                "pr": 992,
                "head_sha": "4" * 40,
                "lifecycle_state": "READY_TO_LAND",
                "owner": "orchestrator",
                "next_action": "land",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "acr_verdict": "APPROVED",
            },
            {
                "repo": "acme/widgets",
                "pr": 993,
                "head_sha": "5" * 40,
                "lifecycle_state": "READY_TO_LAND",
                "owner": "orchestrator",
                "next_action": "land",
                "ci": "passing",
                "mergeable": "MERGEABLE",
                "merge_state_status": "HAS_HOOKS",
                "review_decision": "APPROVED",
            },
        ]
        by_num = self._read_single_pr_board_rows(rows)
        for num in (991, 992, 993):
            out = by_num[num]
            self.assertEqual(
                (out["lifecycle_state"], out["owner"], out["next_action"], out["acr_verdict"], out["blocker"]),
                ("READY_TO_LAND", "orchestrator", "land", "APPROVED", None),
                num,
            )

    def test_wave_failure_selects_run_matching_pr_head_sha_on_same_branch(self):
        fork_sha = "1" * 40
        base_main_sha = "2" * 40
        self.fake_gh_spec.write_text(json.dumps({
            "pr_view": {
                "matt82198/aesop#91": {"headRefName": "main", "headRefOid": fork_sha},
            },
            "run_list": {
                "matt82198/aesop:main": [
                    {"databaseId": 5002, "name": "CI", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/5002", "headSha": base_main_sha},
                    {"databaseId": 5001, "name": "CI", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/5001", "headSha": fork_sha},
                ],
            },
            "run_view": {
                "matt82198/aesop:5002": {"jobs": [{"databaseId": 8002, "name": "base-job", "status": "completed", "conclusion": "failure", "url": "u2"}]},
                "matt82198/aesop:5001": {"jobs": [{"databaseId": 8001, "name": "fork-job", "status": "completed", "conclusion": "failure", "url": "u1"}]},
            },
            "api": {
                "repos/matt82198/aesop/actions/jobs/8002/logs": "FAIL base_main_other_commit\n",
                "repos/matt82198/aesop/actions/jobs/8001/logs": "FAIL fork_pr_matching_sha\n",
            },
        }), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        st, body = self._get_json("/api/wave/failure?pr=91&repo=matt82198/aesop")
        self.assertEqual((st, body["available"], body["error"]), (200, True, None))
        self.assertIsNotNone(body["latest_run"])
        self.assertEqual(body["latest_run"]["id"], "5001")
        self.assertEqual([j["id"] for j in body["jobs"]], [8001])
        self.assertIn("fork_pr_matching_sha", body["jobs"][0]["log_excerpt"] or "")
        self.assertNotIn("base_main_other_commit", body["jobs"][0]["log_excerpt"] or "")

    def test_wave_failure_returns_empty_when_no_run_matches_pr_head_sha(self):
        fork_sha = "3" * 40
        base_main_sha = "2" * 40
        self.fake_gh_spec.write_text(json.dumps({
            "pr_view": {
                "matt82198/aesop#92": {"headRefName": "main", "headRefOid": fork_sha},
            },
            "run_list": {
                "matt82198/aesop:main": [
                    {"databaseId": 5002, "name": "CI", "status": "completed", "conclusion": "failure", "url": "https://github.com/matt82198/aesop/actions/runs/5002", "headSha": base_main_sha},
                ],
            },
            "run_view": {
                "matt82198/aesop:5002": {"jobs": [{"databaseId": 8002, "name": "base-job", "status": "completed", "conclusion": "failure", "url": "u2"}]},
            },
            "api": {
                "repos/matt82198/aesop/actions/jobs/8002/logs": "FAIL base_main_other_commit\n",
            },
        }), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py)
        self._reload_server()
        st, body = self._get_json("/api/wave/failure?pr=92&repo=matt82198/aesop")
        self.assertEqual((st, body["available"], body["error"]), (200, True, None))
        self.assertIsNone(body["latest_run"])
        self.assertEqual(body["jobs"], [])

    def test_basename_py_wrapper_resolved_on_path_for_prs_and_failure(self):
        bin_dir = Path(tempfile.mkdtemp(prefix="aesop-gh-path-"))
        self.addCleanup(_rmtree_strict, bin_dir)
        wrap = bin_dir / "gh_path_wrap.py"
        wrap.write_text(FAKE_GH, encoding="utf-8")
        wrap.chmod(0o755)
        sha = "9" * 40
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["acme/widgets"]}), encoding="utf-8")
        self.fake_gh_spec.write_text(json.dumps({
            "pr_list": {"acme/widgets": [{"number": 12, "title": "path wrap", "headRefName": "feat/path", "headRefOid": sha, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "isDraft": False, "url": "https://github.com/acme/widgets/pull/12", "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}]},
            "pr_view": {"acme/widgets#12": {"headRefName": "feat/path", "headRefOid": sha}},
            "run_list": {"acme/widgets:feat/path": [{"databaseId": 321, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u", "headSha": sha}]},
            "run_view": {"acme/widgets:321": {"jobs": [{"databaseId": 654, "name": "unit", "status": "completed", "conclusion": "failure", "url": "u"}]}},
            "api": {"repos/acme/widgets/actions/jobs/654/logs": "FAIL path_resolved_ok\n"},
        }), encoding="utf-8")
        old_path = os.environ.get("PATH", "")
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        os.environ["AESOP_GH_BIN"] = "gh_path_wrap.py"
        self._reload_server()
        st_p, bp = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st_p, bp["available"], [p["number"] for p in bp["prs"]]), (200, True, [12]))
        st_f, bf = self._get_json("/api/wave/failure?pr=12&repo=acme/widgets")
        self.assertEqual((st_f, bf["available"]), (200, True))
        self.assertIn("path_resolved_ok", bf["jobs"][0]["log_excerpt"] or "")

    def test_wave_failure_strips_caller_git_env_for_gh_and_evicts_expired_cache(self):
        self._init_fixture_git_repo("ssh://git@github.com:22/acme/dotted.io.git")
        env_Probe = self.fixture_root / "gh_env_probe.py"
        env_Probe.write_text("import json, os, sys\nif any(k in os.environ for k in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')): sys.stderr.write('leaked GIT_DIR into gh\\n'); sys.exit(1)\n" + FAKE_GH, encoding="utf-8")
        sha = "7" * 40
        self.fake_gh_spec.write_text(json.dumps({"pr_view": {"#55": {"headRefName": "feat/env", "headRefOid": sha}}, "run_list": {":feat/env": [{"databaseId": 710, "name": "CI", "status": "completed", "conclusion": "failure", "url": "u", "headSha": sha}]}, "run_view": {":710": {"jobs": [{"databaseId": 711, "name": "lint", "status": "completed", "conclusion": "failure", "url": "u"}]}}, "api": {"repos/acme/dotted.io/actions/jobs/711/logs": "FAIL clean_git_env_log\n"}}), encoding="utf-8")
        saved = {k: os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()])
        os.environ.update({"GIT_DIR": "/tmp/wrong/.git", "GIT_WORK_TREE": "/tmp/wrong", "GIT_INDEX_FILE": "/tmp/wrong/index", "AESOP_GH_BIN": str(env_Probe)})
        self._reload_server()
        st, body = self._get_json("/api/wave/failure?pr=55")
        self.assertEqual((st, body["available"]), (200, True), body.get("error"))
        self.assertIn("clean_git_env_log", body["jobs"][0]["log_excerpt"] or "")
        import wave_failure
        wave_failure._cache.clear()
        exp = wave_failure.time.time() + 60.0
        for idx in range(140):
            wave_failure._cache[("cap", f"acme/r{idx}", idx, "gh")] = (exp, {"available": True})
        wave_failure.get_wave_failure(55, force=True, repo="acme/dotted.io")
        self.assertEqual((len(wave_failure._cache), sum(1 for k in wave_failure._cache if k[0] == "cap")), (128, 127))

    def test_audit9_no_checks_all_skipped_and_stale_checks_never_report_ready(self):
        (self.fixture_root / "aesop.config.json").write_text(json.dumps({"repos": ["acme/widgets"]}), encoding="utf-8")
        base = {"headRefOid": "a" * 40, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "isDraft": False, "createdAt": "2026-12-12T20:00:00Z", "reviewDecision": "APPROVED"}
        self.fake_gh_spec.write_text(json.dumps({"pr_list": {"acme/widgets": [
            {**base, "number": 1101, "title": "no checks", "headRefName": "feat/nochecks", "url": "https://github.com/acme/widgets/pull/1101", "statusCheckRollup": []},
            {**base, "number": 1102, "title": "all skipped", "headRefName": "feat/skipped", "url": "https://github.com/acme/widgets/pull/1102", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SKIPPED"}, {"status": "COMPLETED", "conclusion": "NEUTRAL"}]},
            {**base, "number": 1103, "title": "stale check", "headRefName": "feat/stale", "url": "https://github.com/acme/widgets/pull/1103", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "STALE"}]},
            {**base, "number": 1104, "title": "unknown merge", "headRefName": "feat/unk", "mergeable": "UNKNOWN", "url": "https://github.com/acme/widgets/pull/1104", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]},
            {**base, "number": 1105, "title": "real pass + skip", "headRefName": "feat/ok", "url": "https://github.com/acme/widgets/pull/1105", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}, {"status": "COMPLETED", "conclusion": "SKIPPED"}]},
        ]}}), encoding="utf-8")
        os.environ["AESOP_GH_BIN"] = str(self.fake_gh_py); self._reload_server()
        st, body = self._get_json("/api/wave/prs?force=1")
        self.assertEqual((st, body["available"]), (200, True))
        self.assertIsInstance(body.get("evidence_age_seconds"), int)
        by_num = {p["number"]: p for p in body["prs"]}
        self.assertEqual((by_num[1101]["ci"], by_num[1101]["readiness_state"], by_num[1101]["blocker"]), ("none", "no_checks", "No checks reported"))
        self.assertEqual((by_num[1102]["ci"], by_num[1102]["readiness_state"], by_num[1102]["blocker"]), ("none", "no_checks", "No checks reported"))
        self.assertEqual((by_num[1103]["ci"], by_num[1103]["readiness_state"], by_num[1103]["blocker"]), ("stale", "stale", "CI checks stale"))
        self.assertEqual((by_num[1104]["readiness_state"], by_num[1104]["blocker"]), ("unknown", "Mergeability unknown"))
        for n in (1101, 1102, 1103, 1104):
            self.assertNotEqual(by_num[n]["lifecycle_state"], "READY_TO_LAND", n)
            self.assertIsNotNone(by_num[n]["blocker"], n)
        self.assertEqual((by_num[1105]["ci"], by_num[1105]["readiness_state"], by_num[1105]["lifecycle_state"], by_num[1105]["blocker"]), ("passing", "ready", "READY_TO_LAND", None))
        self.assertIsInstance(by_num[1105]["evidence_age_seconds"], int)

    def test_audit9_pr_board_exempt_stale_head_verdict_and_evidence_age(self):
        sha = "c" * 40
        other_sha = "d" * 40
        rows = [
            {"repo": "acme/widgets", "pr": 1201, "head_sha": sha, "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "checks_exempt": True, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "acr_verdict": "APPROVED", "evidence_at": "2026-12-13T15:00:00Z"},
            {"repo": "acme/widgets", "pr": 1202, "head_sha": sha, "lifecycle_state": "INTAKE", "owner": "orchestrator", "next_action": "seat", "checks_exempt": True, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
            {"repo": "acme/widgets", "pr": 1203, "head_sha": sha, "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "ci": "passing", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "acr_verdict": "APPROVED", "head_verdict": {"head_sha": other_sha, "overall": "MERGEABLE", "failing_parts": []}},
            {"repo": "acme/widgets", "pr": 1204, "head_sha": sha, "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "ci": "passing", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "acr_verdict": "APPROVED", "head_verdict": {"head_sha": sha, "overall": "NOT_MERGEABLE", "failing_parts": ["receipt"]}},
        ]
        by_num = self._read_single_pr_board_rows(rows)
        self.assertEqual((by_num[1201]["ci"], by_num[1201]["readiness_state"], by_num[1201]["lifecycle_state"], by_num[1201]["blocker"]), ("exempt", "ready", "READY_TO_LAND", None))
        self.assertIsInstance(by_num[1201]["evidence_age_seconds"], int)
        self.assertEqual((by_num[1202]["ci"], by_num[1202]["readiness_state"], by_num[1202]["blocker"]), ("exempt", "awaiting_review", "Awaiting review seat"))
        self.assertEqual(by_num[1203]["readiness_state"], "stale")
        self.assertNotEqual(by_num[1203]["lifecycle_state"], "READY_TO_LAND")
        self.assertIsNotNone(by_num[1203]["blocker"])
        self.assertNotEqual(by_num[1204]["lifecycle_state"], "READY_TO_LAND")
        self.assertIn("receipt", by_num[1204]["blocker"] or "")

    def test_seat_1624_r1_p1_and_p2_regressions(self):
        import wave_failure, wave_prs
        sha = "e" * 40
        base = {"repo": "acme/widgets", "head_sha": sha, "lifecycle_state": "READY_TO_LAND", "owner": "orchestrator", "next_action": "land", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "acr_verdict": "APPROVED"}
        by_num = self._read_single_pr_board_rows([
            {**base, "pr": 1301, "checks_exempt": "false"},
            {**base, "pr": 1302, "ci": "passing", "head_verdict": {"head_sha": sha, "overall": "MERGEABLE", "failing_parts": ["receipt"]}},
            {**base, "pr": 1303, "checks_exempt": True, "ci": "none", "statusCheckRollup": []},
            {**base, "pr": 1305, "ci": "passing", "mergeStateStatus": "BLOCKED", "eligible_to_land": False},
        ])
        self.assertEqual((by_num[1301]["ci"], by_num[1301]["readiness_state"]), ("none", "no_checks"))
        self.assertNotEqual(by_num[1301]["lifecycle_state"], "READY_TO_LAND")
        self.assertNotEqual(by_num[1302]["lifecycle_state"], "READY_TO_LAND")
        self.assertIn("receipt", by_num[1302]["blocker"] or "")
        self.assertEqual((by_num[1303]["ci"], by_num[1303]["lifecycle_state"], by_num[1303]["blocker"]), ("exempt", "READY_TO_LAND", None))
        self.assertEqual((by_num[1305]["lifecycle_state"], by_num[1305]["next_action"]), ("BLOCKED", "unblock"))
        bp = self.fixture_root / "state" / "pr-board.json"
        for bad_row in ({**base, "pr": 1304, "ci": "passing", "head_verdict": {"head_sha": sha, "overall": "NOT_MERGEABLE", "failing_parts": 7}}, {**base, "pr": 1306, "checks_exempt": True, "eligible_to_land": "false"}):
            bp.write_text(json.dumps([bad_row]), encoding="utf-8"); self.serve.config.reload()
            self.assertEqual([(wave_prs.get_wave_prs(force=True))["available"]], [False])
        c_pass, c_fail = {"status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": "2026-12-12T10:00:00Z"}, {"status": "COMPLETED", "conclusion": "FAILURE", "completedAt": "2026-12-12T11:00:00Z"}
        for rollup in ([c_pass, c_fail], [c_fail, c_pass]):
            with mock.patch.object(wave_prs, "_run", return_value=(True, json.dumps([{"number": 9, "headRefOid": sha, "statusCheckRollup": rollup}]), "")):
                ok, _, rows = wave_prs._collect_prs("acme/widgets")
            self.assertEqual((ok, rows[0]["ci"], rows[0]["evidence_at"]), (True, "failing", "2026-12-12T11:00:00Z"))
        acquires, real_lock = [], wave_failure._cache_lock
        class _SpyLock:
            def __enter__(self): acquires.append(1); return real_lock.__enter__()
            def __exit__(self, *a): return real_lock.__exit__(*a)
        with mock.patch.object(wave_failure, "_cache_lock", _SpyLock()), mock.patch.object(wave_failure, "_get_failure_details", return_value=(True, None, None, [])):
            wave_failure.get_wave_failure(9, force=True, repo="acme/widgets"); after_miss = len(acquires)
            wave_failure.get_wave_failure(9, force=False, repo="acme/widgets")
        with mock.patch.object(wave_prs.shutil, "which", return_value=os.path.join("tools", "rel_gh.py")):
            resolved = wave_prs._resolve_gh_script("rel_gh.py")
        self.assertEqual((os.path.isabs(resolved), after_miss, len(acquires)), (True, 2, 3))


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
            self.addCleanup(_rmtree_strict, leaked_root)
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

    def test_cleanup_removes_readonly_files_without_suppressing_errors(self):
        class _ReadOnlyCase(FleetWaveApiCase):
            def runTest(self):
                obj = self.fixture_root / ".git" / "objects" / "ro_obj"
                obj.parent.mkdir(parents=True, exist_ok=True)
                obj.write_bytes(b"packed-object")
                os.chmod(obj, stat.S_IREAD)

        case = _ReadOnlyCase()
        result = unittest.TestResult()
        case.run(result)
        leaked_root = getattr(case, "fixture_root", None)
        if leaked_root and leaked_root.exists():
            self.addCleanup(_rmtree_strict, leaked_root)
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertIsNotNone(leaked_root)
        self.assertFalse(leaked_root.exists(), "fixture_root with read-only file was left behind after cleanup")

        class _LockedFileCase(FleetWaveApiCase):
            def runTest(self):
                locked = self.fixture_root / "locked_obj"
                locked.write_bytes(b"locked")

        locked_case = _LockedFileCase()
        locked_result = unittest.TestResult()
        real_unlink = os.unlink

        def _fail_unlink(target, *args, **kwargs):
            if Path(target).name == "locked_obj":
                raise PermissionError("unrecoverable delete failure")
            return real_unlink(target, *args, **kwargs)

        with mock.patch("os.unlink", side_effect=_fail_unlink):
            locked_case.run(locked_result)
        locked_root = getattr(locked_case, "fixture_root", None)
        if locked_root and locked_root.exists():
            self.addCleanup(_rmtree_strict, locked_root)
        self.assertEqual(len(locked_result.errors), 1, "unrecoverable deletion error was swallowed during cleanup")
        self.assertIn("unrecoverable delete failure", locked_result.errors[0][1])

    def test_cleanup_restores_shared_config_computed_paths(self):
        if str(UI_PATH) not in sys.path:
            sys.path.insert(0, str(UI_PATH))
        import config
        config.reload()
        before = (config.AESOP_ROOT, config.STATE_DIR, config.PR_BOARD_FILE)

        class _NoopCase(FleetWaveApiCase):
            def runTest(self):
                pass

        case = _NoopCase()
        result = unittest.TestResult()
        case.run(result)
        after = (config.AESOP_ROOT, config.STATE_DIR, config.PR_BOARD_FILE)
        config.reload()
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertEqual(after, before, "shared config computed paths retained deleted fixture paths after cleanup")


if __name__ == "__main__":
    unittest.main()
