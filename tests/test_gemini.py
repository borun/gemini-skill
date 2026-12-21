"""Offline tests for skills/gemini/scripts/gemini.py.

They run the script as a subprocess against a local fake of the Gemini API, so
they need no API key, no network and cost nothing:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import importlib.util
import datetime as dt
import http.server
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "gemini" / "scripts" / "gemini.py"
BUNDLED_CATALOG = ROOT / "skills" / "gemini" / "catalog.json"
FAKE_AGY = Path(__file__).resolve().parent / "fake_agy.py"
KEY = "dummy-local-test"
MODELS = [
    "gemini-4-carbon", "gemini-4-neon", "gemini-4-argon", "gemini-4-hydrogen",
    "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
    "gemini-3.1-pro-preview", "gemini-3.8-flash-tts",
    "gemini-nano-banana-2.1", "gemini-3-pro-image", "gemini-3-pro-image-preview",
    "gemini-3.1-flash-image", "gemini-3.1-flash-lite-image",
]


class FakeGemini(http.server.BaseHTTPRequestHandler):
    """Answers like the Gemini API: GET /models, POST /models/{m}:countTokens, POST /interactions
    (synchronous or background) and GET /interactions/{id}. Markers in the prompt trigger the cases
    under test: MAKE_INCOMPLETE (output cap used up by thinking), RESET_CONNECTION (the connection
    drops mid-read) and RESET_POLL (the first status check of a background run drops)."""

    models: list[str] = list(MODELS)
    models_down = False
    count_tokens_down = False
    forced_status: int | None = None
    requests: list[dict] = []     # interaction POST bodies
    counts: list[dict] = []       # countTokens bodies
    gets: list[str] = []          # interaction ids polled
    runs: dict = {}               # interaction id -> {"final": response, "polls_left": n, "reset_poll": bool}

    def log_message(self, *args):
        pass

    def finish(self):
        try:
            super().finish()
        except OSError:
            pass  # the connection was reset on purpose

    def reply(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def reset(self) -> None:
        """Start an answer, then drop the connection with a TCP reset, as a proxy timing out would."""
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "5000")
        self.end_headers()
        self.wfile.write(b'{"id": "int_lost", "steps": [')
        self.wfile.flush()
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                   struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0))
        self.connection.close()
        self.close_connection = True

    def authorised(self) -> bool:
        if self.headers.get("x-goog-api-key") == KEY:
            return True
        self.reply(400, {"error": {"code": 400, "message": "API key not valid."}})
        return False

    def do_GET(self):
        if not self.authorised():
            return
        if self.path.startswith("/interactions/"):
            iid = urllib.parse.unquote(self.path.split("/")[2])
            FakeGemini.gets.append(iid)
            run = FakeGemini.runs.get(iid)
            if run is None:
                return self.reply(404, {"error": {"code": 404, "message": f"interaction {iid} not found"}})
            if run.get("reset_poll"):
                run["reset_poll"] = False
                return self.reset()
            if run["polls_left"] > 0:
                run["polls_left"] -= 1
                return self.reply(200, {"id": iid, "status": "in_progress", "model": run["final"]["model"]})
            return self.reply(200, run["final"])
        if FakeGemini.models_down:
            return self.reply(500, {"error": {"code": 500, "message": "internal"}})
        self.reply(200, {"models": [
            {"name": f"models/{m}", "displayName": m, "inputTokenLimit": 1048576,
             "outputTokenLimit": 65536, "thinking": True}
            for m in FakeGemini.models
        ]})

    def answer(self, body: dict) -> dict:
        model = body["model"]
        gen = body.get("generation_config") or {}
        level = gen.get("thinking_level")
        if body.get("continuation_token"):
            return {"id": "int_resumed", "model": model, "status": "completed",
                    "usage": {"total_input_tokens": 225996, "total_output_tokens": 900, "total_thought_tokens": 4000},
                    "steps": [{"type": "thought"}, {"type": "model_output", "content": [
                        {"type": "text", "text": f"resumed answer with room for {gen.get('max_output_tokens')}"}]}]}
        if "MAKE_INCOMPLETE" in json.dumps(body.get("input")):
            return {"id": "int_incomplete", "model": model, "status": "incomplete", "continuation_token": "tok-1",
                    "usage": {"total_input_tokens": 160460, "total_output_tokens": 0, "total_thought_tokens": 65536},
                    "steps": [{"type": "thought"}]}
        if "image" in model or "banana" in model:
            content = [{"type": "image", "mime_type": "image/jpeg",
                        "data": base64.b64encode(b"\xff\xd8\xff\xe0" + b"\0" * 32).decode()}]
        else:
            content = [{"type": "text", "text": f"answer from {model} at {level or 'default'}"}]
        return {"id": "int_123", "model": model, "status": "completed",
                "usage": {"total_input_tokens": 1000, "total_output_tokens": 200, "total_thought_tokens": 800},
                "steps": [{"type": "thought"}, {"type": "model_output", "content": content}]}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith(":countTokens"):
            FakeGemini.counts.append(body)
            if not self.authorised():
                return
            if FakeGemini.count_tokens_down:
                return self.reply(404, {"error": {"code": 404, "message": "not found"}})
            text = body["contents"][0]["parts"][0]["text"]
            return self.reply(200, {"totalTokens": int(len(text) / 3.25)})
        FakeGemini.requests.append(body)
        if not self.authorised():
            return
        if FakeGemini.forced_status:
            return self.reply(FakeGemini.forced_status, {"error": {"message": "quota exceeded"}})
        level = (body.get("generation_config") or {}).get("thinking_level")
        if body["model"] == "gemini-4-carbon" and level == "xhigh":
            return self.reply(400, {"error": {"code": 400, "message":
                              "Thinking level THINKING_LEVEL_XHIGH is not supported for this model."}})
        prompt = json.dumps(body.get("input"))
        if "RESET_CONNECTION" in prompt and not body.get("background"):
            return self.reset()
        final = self.answer(body)
        if body.get("background"):
            iid = f"bg_{len(FakeGemini.runs) + 1}"
            final["id"] = iid
            FakeGemini.runs[iid] = {"final": final, "polls_left": 1, "reset_poll": "RESET_POLL" in prompt}
            return self.reply(200, {"id": iid, "status": "in_progress", "model": body["model"]})
        FakeGemini.runs[final["id"]] = {"final": final, "polls_left": 0}
        self.reply(200, final)


class GeminiScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGemini)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeGemini.models = list(MODELS)
        FakeGemini.models_down = False
        FakeGemini.forced_status = None
        FakeGemini.count_tokens_down = False
        FakeGemini.requests = []
        FakeGemini.counts = []
        FakeGemini.gets = []
        FakeGemini.runs = {}
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("GEMINI_", "GOOGLE_API_KEY", "XDG_"))
        }
        self.env.update({
            "GEMINI_API_BASE": self.base,
            "GEMINI_API_KEY": KEY,
            "GEMINI_USE_KEYCHAIN": "0",
            "GEMINI_POLL_SECONDS": "0.05",
            "GEMINI_AGY": "none",          # a real agy on the machine must not answer; the agy tests use a fake
            "XDG_CONFIG_HOME": str(self.tmp / "config"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_script(self, *args: str, stdin: str | None = None, env: dict | None = None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True,
            text=True, encoding="utf-8", cwd=self.tmp, env={**self.env, **(env or {})},
        )

    def assertOk(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)

    # -- model resolution -------------------------------------------------

    def test_models_lists_newest_stable_versions(self):
        result = self.run_script("models")
        self.assertOk(result)
        self.assertIn("gemini-3.8-flash", result.stdout)        # newest flash, not 3.7
        self.assertIn("gemini-3.5-flash-lite", result.stdout)   # newest lite, not 3.1
        self.assertIn("gemini-3-pro-image ", result.stdout)     # stable, not -preview
        self.assertNotIn("tts", result.stdout)

    def test_builtin_default_is_hydrogen(self):
        result = self.run_script("ask", "hi")
        self.assertOk(result)
        self.assertIn("answer from gemini-4-hydrogen at default", result.stdout)

    def test_config_file_sets_default(self):
        config = self.tmp / "config" / "gemini-skill" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"default_model": "neon-high"}))
        self.assertIn("gemini-4-neon at high", self.run_script("ask", "hi").stdout)
        override = self.run_script("ask", "hi", env={"GEMINI_DEFAULT_MODEL": "carbon"})
        self.assertIn("gemini-4-carbon at default", override.stdout)

    def test_effort_suffix_and_flag(self):
        self.assertIn("gemini-4-neon at high", self.run_script("ask", "x", "-m", "neon-high").stdout)
        self.assertIn("gemini-4-neon at low", self.run_script("ask", "x", "-m", "neon-high", "-t", "low").stdout)
        self.assertIn("gemini-4-neon at medium", self.run_script("ask", "x", "-m", "gemini-4-neon-medium").stdout)

    def test_typo_gets_suggestions(self):
        result = self.run_script("ask", "x", "-m", "noen-high")
        self.assertEqual(result.returncode, 1)
        self.assertIn("neon-high", result.stderr)
        self.assertEqual(FakeGemini.requests, [])               # nothing was sent

    def test_new_release_is_picked_up_and_flagged(self):
        self.assertOk(self.run_script("ask", "x", "-m", "neon"))
        FakeGemini.models.append("gemini-4.1-neon")
        self.assertOk(self.run_script("models", "--refresh"))
        result = self.run_script("ask", "x", "-m", "neon")
        self.assertOk(result)
        self.assertIn("answer from gemini-4.1-neon", result.stdout)
        self.assertIn('"neon" now means gemini-4.1-neon (was gemini-4-neon)', result.stderr)
        self.assertIn("no price for gemini-4.1-neon", result.stderr)

    def test_model_list_outage_uses_cache_then_builtin_names(self):
        self.assertOk(self.run_script("models"))
        FakeGemini.models_down = True
        cached = self.run_script("models", "--refresh")
        self.assertOk(cached)
        self.assertIn("using the copy from", cached.stderr)
        fresh = self.run_script("ask", "x", "-m", "carbon", env={"XDG_CACHE_HOME": str(self.tmp / "empty")})
        self.assertOk(fresh)
        self.assertIn("using built-in model names", fresh.stderr)

    # -- effort learning ----------------------------------------------------

    def test_rejected_effort_is_learned_with_suggestion(self):
        result = self.run_script("ask", "x", "-m", "carbon-xhigh")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Nearest level known to work: high", result.stderr)
        check = self.run_script("check", "carbon-xhigh")
        self.assertIn("rejected: xhigh", check.stdout)
        probe = self.run_script("check", "carbon-xhigh", "--probe")
        self.assertEqual(probe.returncode, 1)
        self.assertIn("REJECTED", probe.stdout)

    # -- money ------------------------------------------------------------------

    def test_cost_guard_needs_yes(self):
        (self.tmp / "big.txt").write_text("a" * 700_000)
        blocked = self.run_script("ask", "summarise", "-f", "big.txt", "-m", "neon")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("--yes", blocked.stderr)
        self.assertEqual(FakeGemini.requests, [])
        self.assertOk(self.run_script("ask", "summarise", "-f", "big.txt", "-m", "neon", "--yes"))

    def test_cost_is_reported(self):
        result = self.run_script("ask", "x", "-m", "neon")
        self.assertIn("cost ≈ $0.02", result.stderr)  # 1000 in * $3 + 1000 out+thought * $15, per 1M

    def test_scheduled_price_change_applies_on_its_date(self):
        spec = importlib.util.spec_from_file_location("gemini_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        catalog = json.loads(BUNDLED_CATALOG.read_text())
        changes = catalog["models"]["gemini-4-carbon"].get("changes") or []
        if not changes:
            self.skipTest("no scheduled change in the catalog")
        change = changes[0]
        day = dt.date.fromisoformat(change["from"])
        store = module.Store.__new__(module.Store)
        store.catalog, store.state, store.dirty = catalog, {}, False
        module.TODAY = day - dt.timedelta(days=1)
        self.assertEqual(module.current_price(store, "gemini-4-carbon")["upcoming"]["from"], change["from"])
        module.TODAY = day
        self.assertEqual(module.current_price(store, "gemini-4-carbon")["input"], change["input"])

    def test_stale_catalog_warns(self):
        stale = json.loads(BUNDLED_CATALOG.read_text())
        stale["verified_on"] = "2000-01-01"
        path = self.tmp / "stale.json"
        path.write_text(json.dumps(stale))
        result = self.run_script("check", "neon", env={"GEMINI_CATALOG": str(path)})
        self.assertIn("refresh the catalog", result.stdout)

    # -- inputs and outputs ---------------------------------------------------

    def test_stdin_as_file_and_continue(self):
        self.assertOk(self.run_script("ask", "review", "-f", "-", "-c", "int_prev", stdin="diff --git a b"))
        body = FakeGemini.requests[-1]
        self.assertIn('<file path="stdin">', body["input"])
        self.assertEqual(body["previous_interaction_id"], "int_prev")

    def test_image_is_saved_as_jpg_without_overwriting(self):
        first = self.run_script("image", "a cat", "-o", "out/cat.png", "--aspect", "16:9")
        self.assertOk(first)
        self.assertTrue(first.stdout.strip().endswith("cat.jpg"))
        second = self.run_script("image", "a cat", "-o", "out/cat.jpg")
        self.assertTrue(second.stdout.strip().endswith("cat-2.jpg"))
        self.assertEqual(FakeGemini.requests[0]["response_format"], {"type": "image", "aspect_ratio": "16:9"})

    def test_quota_errors_explain_billing(self):
        FakeGemini.forced_status = 429
        result = self.run_script("ask", "x", "-m", "neon")
        self.assertEqual(result.returncode, 1)
        self.assertIn("billing-enabled key", result.stderr)

    # -- setup ------------------------------------------------------------------

    def test_missing_key_explains_setup(self):
        env = {k: v for k, v in self.env.items() if k != "GEMINI_API_KEY"}
        result = subprocess.run([sys.executable, str(SCRIPT), "ask", "x"], capture_output=True,
                                text=True, encoding="utf-8", env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("GEMINI_API_KEY", result.stderr)

    def test_doctor(self):
        result = self.run_script("doctor")
        self.assertOk(result)
        self.assertIn("found in $GEMINI_API_KEY", result.stdout)
        self.assertNotIn(KEY, result.stdout)
        self.assertIn("reachable", result.stdout)

    def test_catalog_command_creates_editable_copy(self):
        result = self.run_script("catalog")
        self.assertOk(result)
        path = Path(result.stdout.strip())
        self.assertTrue(path.is_file())
        self.assertTrue(str(path).startswith(str(self.tmp)))
        edited = json.loads(path.read_text())
        edited["verified_on"] = "2999-01-01"
        edited["models"]["gemini-4-neon"]["input"] = 9.0
        path.write_text(json.dumps(edited))
        self.assertIn("$9/$15", self.run_script("check", "neon").stdout)  # the newer user copy wins


    # -- large requests: background runs, dropped connections, incomplete answers (1.1) ----------

    def test_high_effort_runs_in_the_background_and_is_polled(self):
        result = self.run_script("ask", "x", "-m", "neon-high")
        self.assertOk(result)
        self.assertIn("answer from gemini-4-neon at high", result.stdout)
        self.assertTrue(FakeGemini.requests[0].get("background"))
        self.assertEqual(FakeGemini.requests[0]["generation_config"]["max_output_tokens"], 65536)
        self.assertGreaterEqual(len(FakeGemini.gets), 2)        # in_progress, then completed
        self.assertIn("gemini.py fetch bg_1", result.stderr)    # how to get it if interrupted

    def test_small_medium_request_stays_synchronous(self):
        self.assertOk(self.run_script("ask", "x", "-m", "flash"))
        self.assertNotIn("background", FakeGemini.requests[0])
        self.assertEqual(FakeGemini.gets, [])

    def test_dropped_connection_is_one_clear_error(self):
        result = self.run_script("ask", "RESET_CONNECTION", "-m", "flash", "--no-background")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        errors = [line for line in result.stderr.splitlines() if line.startswith("gemini:")]
        self.assertEqual(len(errors), 1, result.stderr)
        self.assertIn("connection to the Gemini API was lost", errors[0])
        self.assertIn("--background", result.stderr)

    def test_background_run_survives_a_dropped_poll(self):
        result = self.run_script("ask", "RESET_POLL", "-m", "neon-high")
        self.assertOk(result)
        self.assertIn("answer from gemini-4-neon", result.stdout)
        self.assertIn("trying again (1/5)", result.stderr)

    def test_fetch_gets_a_finished_run(self):
        self.assertOk(self.run_script("ask", "x", "-m", "neon-high"))
        fetched = self.run_script("fetch", "bg_1")
        self.assertOk(fetched)
        self.assertIn("answer from gemini-4-neon", fetched.stdout)
        self.assertIn("cost ≈", fetched.stderr)
        missing = self.run_script("fetch", "nope")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("404", missing.stderr)
        self.assertNotIn("gemini.py fetch nope", missing.stderr)  # no point suggesting it again

    def test_incomplete_answer_shows_cost_id_and_cause(self):
        result = self.run_script("ask", "MAKE_INCOMPLETE", "-m", "neon", "--yes")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        for expected in ("status=incomplete", "thought=65536", "cost ≈ $1.46", "interaction_id=bg_1",
                         "used its whole output budget thinking (65,536 tokens", "gemini.py resume bg_1",
                         "lower the effort"):
            self.assertIn(expected, result.stderr)

    def test_continue_incomplete_resumes_with_more_room(self):
        result = self.run_script("ask", "MAKE_INCOMPLETE", "-m", "neon", "--continue-incomplete", "--yes")
        self.assertOk(result)
        self.assertIn("resumed answer with room for 131072", result.stdout)
        hop = FakeGemini.requests[-1]
        self.assertEqual(hop["continuation_token"], "tok-1")
        self.assertEqual(hop["previous_interaction_id"], "bg_1")
        self.assertTrue(hop["background"])
        self.assertNotIn("input", hop)                          # the API keeps it; it is not re-sent

    def test_resuming_is_cost_guarded(self):
        result = self.run_script("ask", "MAKE_INCOMPLETE", "-m", "neon", "--continue-incomplete")
        # The first call is small in the estimate, so it runs; the resume (225,996 tokens again) is stopped.
        self.assertEqual(result.returncode, 1)
        self.assertIn("cost ≈ $1.46", result.stderr)              # what the first call cost is still shown
        self.assertIn("not resumed", result.stderr)
        self.assertIn("gemini.py resume bg_1 --yes", result.stderr)
        self.assertFalse(any(r.get("continuation_token") for r in FakeGemini.requests))

    def test_resume_command(self):
        self.assertEqual(self.run_script("ask", "MAKE_INCOMPLETE", "-m", "neon", "--no-background").returncode, 1)
        result = self.run_script("resume", "int_incomplete", "--yes")
        self.assertOk(result)
        self.assertIn("resumed answer", result.stdout)
        self.assertEqual(self.run_script("resume", "int_123").returncode, 1)   # nothing to resume

    def test_large_code_input_is_counted_and_warned_about(self):
        line = "-    if (cfg[i] != prev) { return apply(cfg, i + 1); }  // retry; see #42\n"
        (self.tmp / "big.diff").write_text(line * (500_000 // len(line)))
        result = self.run_script("ask", "review", "-f", "big.diff", "-m", "neon-high")
        self.assertEqual(result.returncode, 1)                  # over the cost guard
        self.assertEqual(FakeGemini.requests, [])               # nothing was sent for an answer
        counted = int(len(FakeGemini.counts[0]["contents"][0]["parts"][0]["text"]) / 3.25)
        self.assertIn(f"~{counted:,} input tokens (counted)", result.stderr)
        self.assertIn("may use all of it before any answer", result.stderr)   # shown before the guard stops
        self.assertIn("--yes", result.stderr)

    def test_code_estimate_without_the_count_endpoint(self):
        FakeGemini.count_tokens_down = True
        spec = importlib.util.spec_from_file_location("gemini_estimate", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        line = "+        resp = api_request(\"POST\", f\"/interactions/{iid}\", body, timeout)  # 1.1\n"
        code = line * 6000
        real = len(code) / 3.245                                 # measured: 520,703 bytes -> 160,460 tokens
        self.assertLess(abs(module.estimate_tokens(code) - real) / real, 0.10)
        prose = "The quick brown fox jumps over the lazy dog, then rests in the shade. " * 3000
        self.assertLess(abs(module.estimate_tokens(prose) - len(prose) / 4.0) / (len(prose) / 4.0), 0.10)

    def test_max_output_above_the_sync_cap_needs_background(self):
        result = self.run_script("ask", "x", "-m", "flash", "--max-output", "100000", "--no-background")
        self.assertEqual(result.returncode, 1)
        self.assertIn("needs background mode", result.stderr)
        self.assertOk(self.run_script("ask", "x", "-m", "flash", "--max-output", "100000"))
        self.assertTrue(FakeGemini.requests[-1]["background"])
        self.assertEqual(FakeGemini.requests[-1]["generation_config"]["max_output_tokens"], 100000)

    def test_old_cost_guard_setting_still_works(self):
        (self.tmp / "big.txt").write_text("word " * 60_000)
        blocked = self.run_script("ask", "x", "-f", "big.txt", "-m", "neon", env={"GEMINI_MAX_INPUT_COST": "0.01"})
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("$0.01 guard", blocked.stderr)

    # -- the agy route (a fake Antigravity CLI) ------------------------------

    def agy(self, *args: str, stdin: str | None = None, env: dict | None = None):
        return self.run_script(*args, stdin=stdin, env={
            "GEMINI_AGY": str(FAKE_AGY), "FAKE_AGY_LOG": str(self.tmp / "agy-log.jsonl"), **(env or {})})

    def agy_calls(self, everything: bool = False) -> list[dict]:
        log = self.tmp / "agy-log.jsonl"
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return calls if everything else [c for c in calls if any(a.startswith("--print=") for a in c["args"])]

    @staticmethod
    def prompt_arg(call: dict) -> str:
        return next(a for a in call["args"] if a.startswith("--print="))

    @classmethod
    def prompt_of(cls, call: dict) -> str:
        """The whole question, whether it was on the command line or in a file (long ones; all on Windows)."""
        pointer = re.match(r"--print=Your full instructions are in (.+?)\. Read that file", cls.prompt_arg(call))
        return Path(pointer.group(1)).read_text(encoding="utf-8") if pointer else cls.prompt_arg(call)

    @staticmethod
    def allowed(call: dict) -> list[str]:
        """The read rules, less the one for the question's own file."""
        return [r for r in call["settings"]["permissions"]["allow"] if not r.endswith("request.md)")]

    def test_agy_is_used_when_installed_and_runs_read_only(self):
        source = self.tmp / "app.py"
        source.write_text("print('hi')\n")
        result = self.agy("ask", "Review this", "-f", "app.py", "-m", "neon")
        self.assertOk(result)
        self.assertIn("agy answer from gemini-4-neon-high", result.stdout)     # neon defaults to high
        self.assertIn("quota left: weekly 100%, 5-hour 100%", result.stderr)
        self.assertIn("no API charge", result.stderr)
        self.assertRegex(result.stderr, r"conversation_id=[0-9a-f-]{36}")
        self.assertEqual(FakeGemini.requests, [])                              # nothing went to the paid API
        (call,) = self.agy_calls()
        settings = call["settings"]
        self.assertEqual(settings["agentMode"], "")                            # not the headless auto mode
        for rule in ("write_file(*)", "command(*)", "unsandboxed(*)", "read_url(*)", "execute_url(*)", "mcp(*)"):
            self.assertIn(rule, settings["permissions"]["deny"])
        self.assertEqual(self.allowed(call), [f"read_file({source.resolve()})"])
        self.assertIn(str(source.resolve()), self.prompt_of(call))
        self.assertIn("Review this", self.prompt_of(call))
        self.assertIn("--disable-slash-commands", call["args"])
        self.assertNotIn("--dangerously-skip-permissions", call["args"])
        self.assertEqual(Path(call["cwd"]).resolve(), (self.tmp / "cache" / "gemini-skill" / "agy" / "workspace").resolve())

    @unittest.skipIf(sys.platform == "win32", "a script named agy on PATH needs a .cmd wrapper on Windows")
    def test_agy_is_found_on_path(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        launcher = bin_dir / "agy"
        launcher.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{FAKE_AGY}' \"$@\"\n")
        launcher.chmod(0o755)
        env = {k: v for k, v in self.env.items() if k != "GEMINI_AGY"}
        env.update({"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    "FAKE_AGY_LOG": str(self.tmp / "agy-log.jsonl")})
        result = subprocess.run([sys.executable, str(SCRIPT), "ask", "hi"], capture_output=True, text=True,
                                encoding="utf-8", cwd=self.tmp, env=env)
        self.assertOk(result)
        self.assertIn("agy answer from gemini-4-hydrogen-high", result.stdout)
        self.assertEqual(FakeGemini.requests, [])

    def test_agy_none_turns_the_route_off(self):
        result = self.run_script("ask", "hi", env={"GEMINI_AGY": "none"})
        self.assertOk(result)
        self.assertIn("answer from gemini-4-hydrogen at default", result.stdout)
        self.assertNotIn("doesn't exist", result.stderr)

    def test_agy_stdin_goes_to_a_readable_file(self):
        diff = "diff --git a/x.py b/x.py\n+new line\n"
        self.assertOk(self.agy("ask", "Review this diff", "-f", "-", stdin=diff))
        (call,) = self.agy_calls()
        (rule,) = self.allowed(call)
        path = Path(rule[len("read_file("):-1])
        self.assertEqual(path.name, "stdin.diff")
        self.assertEqual(path.read_text(encoding="utf-8"), diff)
        self.assertIn("piped in on stdin", self.prompt_of(call))

    def test_via_api_skips_agy(self):
        result = self.agy("ask", "hi", "--via", "api")
        self.assertOk(result)
        self.assertIn("answer from gemini-4-hydrogen", result.stdout)
        self.assertEqual(self.agy_calls(everything=True), [])

    def test_agy_models_and_effort_are_checked_before_sending(self):
        self.assertIn("gemini-4-carbon-medium", self.agy("ask", "x", "-m", "carbon", "-t", "medium").stdout)
        xhigh = self.agy("ask", "x", "-m", "carbon-xhigh")
        self.assertEqual(xhigh.returncode, 1)
        self.assertIn("Nearest: high", xhigh.stderr)
        flash = self.agy("ask", "x", "-m", "flash")
        self.assertEqual(flash.returncode, 1)
        self.assertIn("--via api", flash.stderr)
        claude = self.agy("ask", "x", "-m", "claude-opus-5-5-high")
        self.assertEqual(claude.returncode, 1)
        self.assertIn("isn't a Gemini model", claude.stderr)
        self.assertIn("neon-high", self.agy("ask", "x", "-m", "noen-high").stderr)
        self.assertEqual(len(self.agy_calls()), 1)                             # only the carbon-medium question
        self.assertEqual(FakeGemini.requests, [])

    def test_agy_used_up_quota_stops_before_sending(self):
        result = self.agy("ask", "x", env={"FAKE_AGY_QUOTA": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("quota in Antigravity is used up", result.stderr)
        self.assertIn("--via api", result.stderr)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(FakeGemini.requests, [])

    def test_agy_failure_never_falls_back_to_the_paid_api(self):
        result = self.agy("ask", "AGY_QUOTA_HIT")
        self.assertEqual(result.returncode, 1)
        self.assertIn("usage limit", result.stderr)
        self.assertIn("only with the user's OK", result.stderr)
        self.assertEqual(FakeGemini.requests, [])

    def test_agy_signed_out_explains_login(self):
        result = self.agy("ask", "x", env={"FAKE_AGY_SIGNED_OUT": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("agy login", result.stderr)
        self.assertEqual(self.agy_calls(), [])

    def test_agy_blocked_read_is_explained(self):
        result = self.agy("ask", "AGY_OUTSIDE_READ")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Gemini tried to open something it wasn't given", result.stderr)
        self.assertIn("--repo", result.stderr)

    def test_agy_notice_before_the_json_is_skipped(self):
        result = self.agy("ask", "AGY_NOTICE")
        self.assertOk(result)
        self.assertIn("agy answer from", result.stdout)

    def test_agy_soft_denied_action_is_reported(self):
        result = self.agy("ask", "AGY_SHELL")
        self.assertOk(result)
        self.assertIn("Gemini tried a blocked action", result.stderr)

    def test_agy_repo_blocks_secrets_dependencies_and_git(self):
        repo = self.tmp / "proj"
        for folder in ("src", ".git", "node_modules/pkg", "deploy/.ssh"):
            (repo / folder).mkdir(parents=True)
        for name, text in (("src/app.py", "x = 1\n"), (".env", "TOKEN=1\n"), ("src/server.pem", "k"),
                           (".env.example", "TOKEN=\n"), ("deploy/.ssh/id_ed25519", "k")):
            (repo / name).write_text(text)
        result = self.agy("ask", "Review", "--repo", str(repo))
        self.assertOk(result)
        (call,) = self.agy_calls()
        allow, deny = self.allowed(call), call["settings"]["permissions"]["deny"]
        root = repo.resolve()
        self.assertEqual(allow, [f"read_file({root})"])
        for blocked in (root / ".env", root / "src" / "server.pem", root / ".git", root / "node_modules",
                        root / "deploy" / ".ssh"):
            self.assertIn(f"read_file({blocked})", deny)
        self.assertNotIn(f"read_file({root / '.env.example'})", deny)
        self.assertIn("You may also open other files under", self.prompt_of(call))
        self.assertIn("5 blocked", result.stderr)

    def test_agy_repo_refuses_the_home_folder_and_above(self):
        for folder in (Path.home(), Path.home().parent):
            result = self.agy("ask", "x", "--repo", str(folder))
            self.assertEqual(result.returncode, 1)
            self.assertIn("too broad", result.stderr)
        self.assertEqual(self.agy_calls(), [])

    def test_agy_repo_refuses_secret_folders(self):
        keys = self.tmp / ".ssh" / "keys"
        keys.mkdir(parents=True)
        result = self.agy("ask", "x", "--repo", str(keys))
        self.assertEqual(result.returncode, 1)
        self.assertIn("inside .ssh", result.stderr)

    @unittest.skipIf(sys.platform == "win32", "symlinks need extra rights on Windows")
    def test_agy_repo_blocks_symlinks_and_any_case_of_skipped_folders(self):
        repo = self.tmp / "proj"
        (repo / ".Git").mkdir(parents=True)
        outside = self.tmp / "secret.txt"
        outside.write_text("k")
        (repo / "notes.txt").symlink_to(outside)
        (repo / "linked").symlink_to(self.tmp, target_is_directory=True)
        self.assertOk(self.agy("ask", "x", "--repo", str(repo)))
        deny = self.agy_calls()[0]["settings"]["permissions"]["deny"]
        root = repo.resolve()
        for blocked in (root / "notes.txt", root / "linked", root / ".Git"):
            self.assertIn(f"read_file({blocked})", deny)

    def test_agy_repo_refuses_unsafe_rule_characters_in_a_blocked_path(self):
        route = self.tmp / "proj" / "app" / "[id]"
        route.mkdir(parents=True)
        (route / ".env").write_text("TOKEN=1\n")
        result = self.agy("ask", "x", "--repo", str(self.tmp / "proj"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("can't safely block", result.stderr)
        self.assertEqual(self.agy_calls(), [])

    def test_agy_follow_up_screens_the_repo_again(self):
        repo = self.tmp / "proj"
        repo.mkdir()
        (repo / "app.py").write_text("x = 1\n")
        first = self.agy("ask", "Review", "--repo", str(repo))
        self.assertOk(first)
        (repo / ".env").write_text("TOKEN=1\n")                  # a secret appears after the first turn
        cid = re.search(r"conversation_id=(\S+)", first.stderr).group(1)
        self.assertOk(self.agy("ask", "More", "-c", cid))
        perms = self.agy_calls()[-1]["settings"]["permissions"]
        self.assertIn(f"read_file({repo.resolve()})", perms["allow"])
        self.assertIn(f"read_file({repo.resolve() / '.env'})", perms["deny"])

    def test_agy_version_pin_and_nearest_level(self):
        pinned = self.agy("ask", "x", "-m", "gemini-3-neon-high")
        self.assertEqual(pinned.returncode, 1)
        self.assertIn("doesn't offer version 3 of neon", pinned.stderr)
        self.assertIn("gemini-4-neon-low", self.agy("ask", "x", "-m", "gemini-4-neon", "-t", "low").stdout)
        below = self.agy("ask", "x", "-m", "neon-minimal")
        self.assertEqual(below.returncode, 1)
        self.assertIn("Nearest: low", below.stderr)

    def test_agy_conversation_never_goes_to_the_api(self):
        cid = "6bc74ab1-a07c-44c6-9785-d383ffc17f50"
        forced = self.agy("ask", "more", "-c", cid, "--via", "api")
        self.assertEqual(forced.returncode, 1)
        self.assertIn("is an agy conversation", forced.stderr)
        missing = self.run_script("ask", "more", "-c", cid)        # GEMINI_AGY=none: agy unavailable
        self.assertEqual(missing.returncode, 1)
        self.assertIn("agy isn't available", missing.stderr)
        self.assertEqual(FakeGemini.requests, [])

    @unittest.skipIf(sys.platform == "win32", "relative paths across drives")
    def test_agy_relative_path_works_from_another_folder(self):
        relative = os.path.relpath(FAKE_AGY, self.tmp.resolve())    # macOS: /var is a link to /private/var
        result = self.agy("ask", "x", env={"GEMINI_AGY": relative})
        self.assertOk(result)
        self.assertIn("agy answer from", result.stdout)

    def test_agy_working_folder_stays_empty(self):
        self.assertOk(self.agy("ask", "Review", "-f", "-", stdin="diff --git a/x b/x\n"))
        workspace = self.tmp / "cache" / "gemini-skill" / "agy" / "workspace"
        self.assertEqual(list(workspace.iterdir()), [])

    # -- usage safeguards ------------------------------------------------------

    def learn_quota(self, runs: int = 3) -> dict:
        """Run agy `runs` times; each run uses ~100k tokens and 2 points of the 5-hour window (1 weekly)."""
        env = {"FAKE_AGY_STATE": str(self.tmp / "quota.json"), "FAKE_AGY_DROP": "2", "FAKE_AGY_INPUT": "100000"}
        for _ in range(runs):
            self.assertOk(self.agy("ask", "x", env=env))
        return env

    def state(self) -> dict:
        return json.loads((self.tmp / "cache" / "gemini-skill" / "state.json").read_text(encoding="utf-8"))

    def test_agy_quota_use_is_measured_learned_and_estimated(self):
        env = {"FAKE_AGY_STATE": str(self.tmp / "quota.json"), "FAKE_AGY_DROP": "2", "FAKE_AGY_INPUT": "100000"}
        first = self.agy("ask", "x", env=env)
        self.assertOk(first)
        self.assertIn("learned after a few runs (0 measured so far)", first.stderr)
        self.assertIn("quota after: weekly 100% → 99%, 5-hour 100% → 98%", first.stderr)
        self.learn_quota(runs=2)
        estimate = self.agy("ask", "x", "--estimate", env=env)
        self.assertOk(estimate)
        self.assertIn("≈ 2.0% of the 5-hour quota", estimate.stdout)
        self.assertIn("1.0% of the weekly quota", estimate.stdout)
        self.assertIn("within the limits: OK to send", estimate.stdout)
        self.assertEqual(len(self.agy_calls()), 3)                 # the estimate sent nothing
        self.assertEqual(FakeGemini.requests, [])

    def test_agy_late_reported_quota_use_is_credited_to_the_run(self):
        env = {"FAKE_AGY_STATE": str(self.tmp / "quota.json"), "FAKE_AGY_DROP": "2", "FAKE_AGY_INPUT": "100000",
               "FAKE_AGY_LAG": "1"}
        first = self.agy("ask", "x", env=env)
        self.assertIn("quota after: weekly 100% → 100%, 5-hour 100% → 100%", first.stderr)   # not reported yet
        self.assertOk(self.agy("ask", "x", env=env))                     # its quota read shows the drop
        samples = self.state()["agy_usage"]["samples"]
        self.assertEqual(samples[0]["drops"], {"5-hour": 2.0, "weekly": 1.0})

    def test_agy_per_request_limit_needs_the_users_ok(self):
        env = self.learn_quota()
        stopped = self.agy("ask", "x", env={**env, "GEMINI_MAX_QUOTA": "1"})
        self.assertEqual(stopped.returncode, 1)
        self.assertIn("over the 1% per-request limit", stopped.stderr)
        self.assertIn("rerun with --yes", stopped.stderr)
        self.assertEqual(len(self.agy_calls()), 3)
        self.assertOk(self.agy("ask", "x", "--yes", env={**env, "GEMINI_MAX_QUOTA": "1"}))

    def test_agy_request_that_may_use_up_the_quota_waits(self):
        env = self.learn_quota()
        (self.tmp / "quota.json").write_text("[1.5, 40]")          # 1.5% of the 5-hour window left
        stopped = self.agy("ask", "x", env=env)
        self.assertEqual(stopped.returncode, 1)
        self.assertIn("may use up your 5-hour quota", stopped.stderr)
        self.assertIn("running low: 1.5% left", stopped.stderr)
        self.assertEqual(len(self.agy_calls()), 3)

    def test_agy_low_quota_warns_before_and_after(self):
        result = self.agy("ask", "x", env={"FAKE_AGY_QUOTA": "15"})
        self.assertOk(result)
        self.assertEqual(result.stderr.count("5-hour quota is running low: 15% left"), 2)   # before and after
        quiet = self.agy("ask", "x", env={"FAKE_AGY_QUOTA": "15", "GEMINI_QUOTA_WARN": "10"})
        self.assertNotIn("running low", quiet.stderr)

    def test_confirm_always_waits_for_the_users_ok_on_both_routes(self):
        always = {"GEMINI_CONFIRM": "always"}
        agy = self.agy("ask", "x", env=always)
        self.assertEqual(agy.returncode, 1)
        self.assertIn("confirm is set to always", agy.stderr)
        api = self.agy("ask", "x", "--via", "api", env=always)
        self.assertEqual(api.returncode, 1)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(FakeGemini.requests, [])
        self.assertOk(self.agy("ask", "x", "--yes", env=always))
        self.assertOk(self.agy("ask", "x", "--via", "api", "--yes", env=always))

    def test_api_estimate_sends_nothing(self):
        result = self.run_script("ask", "x", "-m", "neon", "--estimate")
        self.assertOk(result)
        self.assertIn("estimate: ≈ $0.02 on gemini-4-neon, billed to the API key; this month ≈ $0", result.stdout)
        self.assertIn("within the limits: OK to send", result.stdout)
        self.assertEqual(FakeGemini.requests, [])
        (self.tmp / "big.txt").write_text("a" * 700_000)
        over = self.run_script("ask", "x", "-f", "big.txt", "-m", "neon", "--estimate")
        self.assertOk(over)
        self.assertIn("needs the user's OK first: the estimated cost", over.stdout)
        self.assertEqual(FakeGemini.requests, [])

    def test_api_spend_is_tallied_once_and_the_budget_guards_it(self):
        for _ in range(2):
            self.assertOk(self.run_script("ask", "x", "-m", "neon"))   # $0.018 each
        month = dt.date.today().strftime("%Y-%m")
        self.assertAlmostEqual(self.state()["api_spend"]["months"][month], 0.036)
        self.assertOk(self.run_script("fetch", "bg_1"))                # already counted: not added again
        self.assertAlmostEqual(self.state()["api_spend"]["months"][month], 0.036)
        sent = len(FakeGemini.requests)
        over = self.run_script("ask", "x", "-m", "neon", env={"GEMINI_MONTHLY_BUDGET": "0.05"})
        self.assertEqual(over.returncode, 1)
        self.assertIn("past the $0.05 budget", over.stderr)
        self.assertEqual(len(FakeGemini.requests), sent)
        near = self.run_script("ask", "x", "-m", "neon", env={"GEMINI_MONTHLY_BUDGET": "0.06"})
        self.assertOk(near)
        self.assertIn("90% of the $0.06 budget", near.stderr)       # $0.054 spent after this request

    def test_doctor_shows_limits_and_spend(self):
        doctor = self.agy("doctor", env={"GEMINI_MONTHLY_BUDGET": "10"})
        self.assertIn("API $0.50 a request, $10 a month", doctor.stdout)
        self.assertIn("agy 5% of a quota window a request, warn under 20% left", doctor.stdout)
        self.assertIn("confirm over-limit", doctor.stdout)
        self.assertIn("this month ≈ $0 of the $10 budget", doctor.stdout)

    def test_doctor_follows_the_configured_route(self):
        broken = self.run_script("doctor", env={"GEMINI_VIA": "agy"})   # agy unavailable, API fine
        self.assertEqual(broken.returncode, 1)
        self.assertIn("NOT FOUND", broken.stdout)
        not_runnable = self.tmp / "agy-not-runnable"
        not_runnable.write_text("not a program")
        result = self.run_script("doctor", env={"GEMINI_AGY": str(not_runnable)})
        self.assertIn("could not run it", result.stdout)
        self.assertIn("api ", result.stdout)                            # the report still finished

    def test_agy_follow_up_keeps_earlier_files_readable(self):
        source = self.tmp / "a.py"
        source.write_text("a = 1\n")
        first = self.agy("ask", "Review", "-f", "a.py")
        self.assertOk(first)
        cid = re.search(r"conversation_id=(\S+)", first.stderr).group(1)
        self.assertOk(self.agy("ask", "And the edge cases?", "-c", cid))
        call = self.agy_calls()[-1]
        self.assertEqual(call["args"][call["args"].index("--conversation") + 1], cid)
        self.assertIn(f"read_file({source.resolve()})", call["settings"]["permissions"]["allow"])

    def test_api_conversation_ids_stay_on_the_api(self):
        result = self.agy("ask", "more", "-c", "int_123")
        self.assertOk(result)
        self.assertEqual(self.agy_calls(), [])
        self.assertEqual(FakeGemini.requests[-1]["previous_interaction_id"], "int_123")
        fetch = self.agy("fetch", "6bc74ab1-a07c-44c6-9785-d383ffc17f50")
        self.assertEqual(fetch.returncode, 1)
        self.assertIn("agy conversation id", fetch.stderr)

    def test_agy_question_in_a_file_works_like_one_on_the_command_line(self):
        # The path every question takes on Windows, tested on every platform.
        in_file = {"GEMINI_AGY_PROMPT_FILE": "1"}
        source = self.tmp / "app.py"
        source.write_text("x = 1\n")
        result = self.agy("ask", "Review this", "-f", "app.py", env=in_file)
        self.assertOk(result)
        call = self.agy_calls()[-1]
        self.assertIn("Your full instructions are in", self.prompt_arg(call))
        self.assertIn("Review this", self.prompt_of(call))
        self.assertIn(str(source.resolve()), self.prompt_of(call))
        self.assertEqual(self.allowed(call), [f"read_file({source.resolve()})"])
        self.assertEqual(len(call["settings"]["permissions"]["allow"]), 2)       # plus the question's file
        self.assertEqual(self.agy("ask", "AGY_QUOTA_HIT", env=in_file).returncode, 1)
        self.assertIn("Gemini tried a blocked action", self.agy("ask", "AGY_SHELL", env=in_file).stderr)

    def test_agy_long_question_goes_in_a_file(self):
        self.assertOk(self.agy("ask", "Q" * 9000))
        (call,) = self.agy_calls()
        self.assertLess(len(self.prompt_arg(call)), 500)
        (rule,) = call["settings"]["permissions"]["allow"]
        request = Path(rule[len("read_file("):-1])
        self.assertEqual(request.name, "request.md")
        self.assertIn("Q" * 9000, request.read_text(encoding="utf-8"))

    def test_agy_api_only_options_are_ignored_with_a_note(self):
        result = self.agy("ask", "x", "--max-output", "1000")
        self.assertOk(result)
        self.assertIn("--max-output applies to the API route only", result.stderr)

    def test_agy_models_check_and_doctor(self):
        models = self.agy("models")
        self.assertOk(models)
        self.assertIn("gemini-4-neon", models.stdout)
        self.assertIn("high*", models.stdout)
        self.assertNotIn("claude", models.stdout)
        self.assertNotIn("orchestrator", models.stdout)
        self.assertIn("Through the Gemini API", models.stdout)     # a key is set, so both routes are listed
        check = self.agy("check", "neon-xhigh")
        self.assertOk(check)
        self.assertIn("gemini-4-neon-xhigh", check.stdout)
        doctor = self.agy("doctor")
        self.assertOk(doctor)
        self.assertIn("1.5.30", doctor.stdout)
        self.assertIn("auto → agy", doctor.stdout)
        self.assertIn("quota left", doctor.stdout)

    def test_doctor_without_a_key_is_fine_when_agy_works(self):
        doctor = self.agy("doctor", env={"GEMINI_API_KEY": ""})
        self.assertOk(doctor)
        self.assertIn("needed only for images", doctor.stdout)

    def test_images_still_use_the_api(self):
        self.assertOk(self.agy("image", "a cat", "-o", "cat"))
        self.assertEqual(self.agy_calls(everything=True), [])
        self.assertEqual(len(FakeGemini.requests), 1)


if __name__ == "__main__":
    unittest.main()
