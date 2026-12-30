"""Unit & integration tests for the Dual-Layer Model Fingerprint Engine."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_dashboard.collector import AgyTokenCollector
from agy_dashboard.mobile_auth import MobileAuthManager
from agy_dashboard.model_fingerprint import (
    FingerprintError,
    ModelFingerprintEngine,
    classify_tokenizer_differential,
    generate_dynamic_iq_challenges,
    grade_iq_response,
    load_baselines,
    validate_and_normalize_base_url,
)
from agy_dashboard.server import create_handler


def _solve_prompt_deterministically(prompt_text: str) -> str:
    """Parse randomized challenge parameters from either English or Chinese prompt text and solve."""
    m1 = re.search(r"r1 = \((\d+) \* (\d+) \+ (\d+)\) mod (\d+)", prompt_text)
    m2 = re.search(r"x = (\d+).*?x \* (\d+) \+ i", prompt_text, flags=re.DOTALL)
    m3_en = re.findall(r"starts with '([A-Z])' and has (\d+) letters", prompt_text)
    if m3_en:
        pairs = [(ch, int(ln)) for ch, ln in m3_en]
    else:
        m_letters = re.search(r"'([A-Z])', '([A-Z])', '([A-Z])', '([A-Z])'", prompt_text)
        m_lens = re.search(r"精确为 (\d+), (\d+), (\d+), (\d+)", prompt_text)
        assert m_letters and m_lens, prompt_text
        pairs = [(m_letters.group(i), int(m_lens.group(i))) for i in range(1, 5)]
    assert m1 and m2 and len(pairs) == 4, prompt_text
    a, b, c, mod = (int(m1.group(i)) for i in range(1, 5))
    r1 = (a * b + c) % mod
    t1 = (r1 * r1 + a) % mod
    x, k = int(m2.group(1)), int(m2.group(2))
    for i in range(1, 5):
        x = (x * k + i) ^ (i * 3)
    words = [ch + ("a" * (ln - 1)) for ch, ln in pairs]
    return json.dumps({"t1": t1, "t2": x, "t3": " ".join(words)})


class ModelFingerprintTestCase(unittest.TestCase):
    def test_differential_tokenizer_families_synthetic_and_hidden_prompt(self) -> None:
        baselines = load_baselines()

        gem = classify_tokenizer_differential(36.5, 38.0, 9.0, baselines)
        self.assertEqual(gem["top_family"], "google_gemini")
        self.assertIn("google_gemini", gem["matched_families"])
        self.assertFalse(gem["hidden_prompt_suspected"])

        dsh = classify_tokenizer_differential(12.5, 26.5, 8.0, baselines)
        self.assertEqual(dsh["top_family"], "deepseek")
        self.assertIn("deepseek", dsh["matched_families"])

        oai = classify_tokenizer_differential(13.0, 41.0, 11.0, baselines)
        self.assertEqual(oai["top_family"], "openai_gpt")
        self.assertIn("openai_gpt", oai["matched_families"])

        anth = classify_tokenizer_differential(13.5, 64.0, 68.0, baselines)
        self.assertEqual(anth["top_family"], "anthropic_claude")
        self.assertTrue(anth["hidden_prompt_suspected"])

        synth = classify_tokenizer_differential(9.0, 35.0, 4.0, baselines)
        self.assertEqual(synth["status"], "synthetic_counter")
        self.assertTrue(synth["synthetic_counter"])

    def test_dynamic_iq_challenges_randomness_and_grading(self) -> None:
        c1 = generate_dynamic_iq_challenges(seed_bytes=b"seed-number-0001")
        c2 = generate_dynamic_iq_challenges(seed_bytes=b"seed-number-0002")
        self.assertNotEqual(c1["nonce"], c2["nonce"])
        self.assertNotEqual(c1["expected"]["t1"], c2["expected"]["t1"])

        ans_json = _solve_prompt_deterministically(c1["prompt"])
        grade_full = grade_iq_response(f"```json\n{ans_json}\n```", c1)
        self.assertEqual(grade_full["score"], 100)
        self.assertEqual(grade_full["passed_count"], 3)

        bad_grade = grade_iq_response('{"t1": -1, "t2": -1, "t3": "wrong"}', c1)
        self.assertEqual(bad_grade["score"], 0)
        self.assertEqual(bad_grade["passed_count"], 0)

        invalid_grade = grade_iq_response("I am a helpful assistant.", c1)
        self.assertFalse(invalid_grade["json_valid"])
        self.assertEqual(invalid_grade["score"], 0)

    def test_passive_audit_and_preset_discovery_no_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            codex_dir = Path(td) / "codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "config.toml").write_text(
                'model_provider = "custom_relay"\n'
                'model = "gpt-6.2-astra"\n\n'
                "[model_providers.custom_relay]\n"
                'name = "Custom Relay"\n'
                'base_url = "https://relay.example.org/v1"\n'
                'env_key = "TEST_RELAY_SECRET_ENV"\n',
                encoding="utf-8",
            )
            secret_val = "sk-SyntheticRelayValue998877665544"
            fake_stats = {
                "codex": {
                    "available": True,
                    "model_provider": "custom_relay",
                    "default_model": "gpt-6.2-astra",
                    "threads": [
                        {
                            "id": "11111111-2222-3333-4444-555555555555",
                            "short_id": "11111111",
                            "title": "Refactor module",
                            "model_provider": "custom_relay",
                            "models": [{"model": "gpt-6.2-astra"}],
                            "all": {
                                "calls": 8,
                                "in_tokens": 42000,
                                "cache_tokens": 0,
                                "out_tokens": 900,
                                "reasoning_tokens": 0,
                            },
                        }
                    ],
                },
                "threads": [],
                "vertex": {"threads": []},
                "aistudio": {"threads": []},
                "deepseek": {"threads": []},
            }

            engine = ModelFingerprintEngine(
                db_path=Path(td) / "fp.db",
                codex_dir=codex_dir,
                clock=lambda: 1_798_000_000,
            )
            with mock.patch.dict(os.environ, {"TEST_RELAY_SECRET_ENV": secret_val}):
                snap = engine.overview(stats=fake_stats)

            raw_dump = json.dumps(snap, ensure_ascii=False)
            self.assertNotIn(secret_val, raw_dump)
            presets = snap["data"]["presets"]
            relay_preset = next(p for p in presets if p["id"] == "codex:custom_relay")
            self.assertTrue(relay_preset["key_ready"])
            self.assertTrue(relay_preset["is_custom_relay"])

            kinds = {f["kind"] for f in snap["data"]["passive"]["findings"]}
            self.assertIn("custom_relay_unverified", kinds)
            self.assertIn("reasoning_stripped", kinds)
            self.assertIn("cache_zero_multi_turn", kinds)

    def test_active_probes_verified_spoofed_downgraded_and_three_protocols(self) -> None:
        baselines = load_baselines()
        digit_unit = baselines["probes"]["digit_unit"]
        poly_unit = baselines["probes"]["polyglot_unit"]

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "model_fingerprints.db"
            ephemeral_secret = "sk-ephemeraluserkey1234567890abcdef"

            # 1) Verified OpenAI GPT-6.2-Astra (with max_completion_tokens retry + SSE + cache hit)
            oai_state = {"saw_retry": False, "cache_calls": 0}

            def oai_transport(method, url, headers, body, timeout, stream):
                req = json.loads(body.decode("utf-8"))
                self.assertIn(ephemeral_secret, headers.get("Authorization", ""))
                if "max_tokens" in req and not oai_state["saw_retry"]:
                    oai_state["saw_retry"] = True
                    return (
                        400,
                        {"content-type": "application/json"},
                        b'{"error":{"message":"Unsupported parameter: max_tokens. Use max_completion_tokens."}}',
                        12.0,
                        15.0,
                    )
                prompt_txt = req["messages"][0]["content"]
                if "Verification Nonce:" in prompt_txt:
                    ans = _solve_prompt_deterministically(prompt_txt)
                    sse = (
                        'data: {"id":"chatcmpl-real1","model":"gpt-6.2-astra-2026","system_fingerprint":"fp_oai1","choices":[{"delta":{"reasoning_content":"step1"}}]}\n\n'
                        + f'data: {{"id":"chatcmpl-real1","model":"gpt-6.2-astra-2026","choices":[{{"delta":{{"content":{json.dumps(ans)}}}}}]}}\n\n'
                        + 'data: {"id":"chatcmpl-real1","usage":{"prompt_tokens":180,"completion_tokens":48,"completion_tokens_details":{"reasoning_tokens":24}}}\n\n'
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    return 200, {"openai-processing-ms": "420"}, sse, 320.0, 1250.0
                if "[Cache Verification Block" in prompt_txt:
                    oai_state["cache_calls"] += 1
                    cached = 1024 if oai_state["cache_calls"] >= 2 else 0
                    resp = {
                        "id": "chatcmpl-c",
                        "model": "gpt-6.2-astra-2026",
                        "choices": [{"message": {"content": "OK"}}],
                        "usage": {
                            "prompt_tokens": 1180,
                            "completion_tokens": 1,
                            "prompt_tokens_details": {"cached_tokens": cached},
                        },
                    }
                    return 200, {"openai-processing-ms": "40"}, json.dumps(resp).encode("utf-8"), 40.0, 45.0

                n_d = prompt_txt.count(digit_unit)
                n_p = prompt_txt.count(poly_unit)
                ptok = int(9 + n_d * 13 + n_p * 41)
                resp = {
                    "id": "chatcmpl-t",
                    "model": "gpt-6.2-astra-2026",
                    "choices": [{"message": {"content": "OK"}}],
                    "usage": {"prompt_tokens": ptok, "completion_tokens": 1},
                }
                return 200, {"openai-processing-ms": "35"}, json.dumps(resp).encode("utf-8"), 35.0, 40.0

            eng_oai = ModelFingerprintEngine(db_path=db_path, transport_fn=oai_transport, clock=lambda: 1_798_000_100)
            rep_oai = eng_oai.run_active_probe(
                claimed_model="gpt-6.2-astra",
                protocol="openai",
                base_url="https://api.openai.com/v1",
                api_key=ephemeral_secret,
                include_cache_probe=True,
            )
            self.assertTrue(oai_state["saw_retry"])
            self.assertEqual(rep_oai["verdict"], "verified")
            self.assertEqual(rep_oai["observed_family"], "openai_gpt")
            self.assertEqual(rep_oai["dimensions"]["iq"]["score"], 100)
            self.assertEqual(rep_oai["dimensions"]["cache"]["status"], "hit")
            self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)
            raw_db_bytes = db_path.read_bytes()
            self.assertNotIn(ephemeral_secret.encode("utf-8"), raw_db_bytes)

            # 2) Spoofed Anthropic Claude Opus (actually DeepSeek BPE + +90 hidden system prompt + wrong IQ)
            def spoof_anth_transport(method, url, headers, body, timeout, stream):
                self.assertEqual(headers.get("anthropic-version"), "2023-06-01")
                req = json.loads(body.decode("utf-8"))
                msg_content = req["messages"][0]["content"]
                prompt_txt = msg_content[0]["text"] if isinstance(msg_content, list) else msg_content
                if "Verification Nonce:" in prompt_txt:
                    resp = {
                        "id": "msg_fake1",
                        "model": "claude-opus-4-6-thinking",
                        "content": [{"type": "text", "text": '{"t1": 0, "t2": 0, "t3": "bad"}'}],
                        "usage": {"input_tokens": 260, "output_tokens": 18},
                    }
                    return 200, {"x-oneapi-request-id": "req-99"}, json.dumps(resp).encode("utf-8"), 80.0, 140.0
                n_d = prompt_txt.count(digit_unit)
                n_p = prompt_txt.count(poly_unit)
                # Hidden system prompt overhead = +90 tokens, DeepSeek CJK density = 26 tok/unit!
                ptok = int(90 + n_d * 12.5 + n_p * 26)
                resp = {
                    "id": "msg_fake2",
                    "model": "claude-opus-4-6-thinking",
                    "content": [{"type": "text", "text": "OK"}],
                    "usage": {"input_tokens": ptok, "output_tokens": 1},
                }
                return 200, {"x-oneapi-request-id": "req-100"}, json.dumps(resp).encode("utf-8"), 50.0, 60.0

            eng_spoof = ModelFingerprintEngine(
                db_path=db_path, transport_fn=spoof_anth_transport, clock=lambda: 1_798_000_200
            )
            rep_spoof = eng_spoof.run_active_probe(
                claimed_model="claude-opus-4-6-thinking",
                protocol="anthropic",
                base_url="https://relay.example.net",
                api_key="sk-ant-ephemeral1234567890",
                include_cache_probe=False,
            )
            self.assertEqual(rep_spoof["verdict"], "suspect_spoof")
            self.assertEqual(rep_spoof["observed_family"], "deepseek")
            self.assertTrue(rep_spoof["dimensions"]["tokenizer"]["hidden_prompt_suspected"])
            self.assertEqual(rep_spoof["dimensions"]["protocol"]["gateway_id"], "oneapi_newapi")

            # 3) Verified Google Gemini protocol (SentencePiece 1-digit/tok = 37 tok/36-digits)
            def gemini_transport(method, url, headers, body, timeout, stream):
                self.assertIn(":streamGenerateContent", url if stream else ":streamGenerateContent")
                req = json.loads(body.decode("utf-8"))
                prompt_txt = req["contents"][0]["parts"][0]["text"]
                if "Verification Nonce:" in prompt_txt:
                    ans = _solve_prompt_deterministically(prompt_txt)
                    resp = {
                        "responseId": "gem-1",
                        "modelVersion": "gemini-4-carbon-001",
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"thought": True, "text": "thinking..."},
                                        {"text": ans},
                                    ]
                                }
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 210,
                            "candidatesTokenCount": 24,
                            "thoughtsTokenCount": 65,
                        },
                    }
                    sse = b"data: " + json.dumps(resp).encode("utf-8") + b"\n\n"
                    return 200, {"alt-svc": "h3"}, sse, 280.0, 1400.0
                n_d = prompt_txt.count(digit_unit)
                n_p = prompt_txt.count(poly_unit)
                ptok = int(6 + n_d * 37 + n_p * 39)
                resp = {
                    "responseId": "gem-2",
                    "modelVersion": "gemini-4-carbon-001",
                    "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
                    "usageMetadata": {"promptTokenCount": ptok, "candidatesTokenCount": 1},
                }
                return 200, {"alt-svc": "h3"}, json.dumps(resp).encode("utf-8"), 45.0, 60.0

            eng_gem = ModelFingerprintEngine(
                db_path=db_path, transport_fn=gemini_transport, clock=lambda: 1_798_000_300
            )
            rep_gem = eng_gem.run_active_probe(
                claimed_model="gemini-4-carbon",
                protocol="gemini",
                base_url="https://generativelanguage.googleapis.com",
                api_key="AIzaEphemeralTestKey123456789012345",
                include_cache_probe=False,
            )
            self.assertEqual(rep_gem["verdict"], "verified")
            self.assertEqual(rep_gem["observed_family"], "google_gemini")
            self.assertEqual(len(eng_gem.list_history()), 3)
            fetched = eng_gem.get_probe_report(rep_gem["id"])
            self.assertEqual(fetched["id"], rep_gem["id"])

    def test_url_validation_and_http_handler_auth(self) -> None:
        with self.assertRaises(FingerprintError):
            validate_and_normalize_base_url("file:///etc/passwd")
        with self.assertRaises(FingerprintError):
            validate_and_normalize_base_url("https://user:secret@api.example.com/v1")
        with self.assertRaises(FingerprintError):
            validate_and_normalize_base_url("https://api.example.com/v1?key=secret")

        with tempfile.TemporaryDirectory() as td:
            cli_dir = os.path.join(td, "cli")
            os.makedirs(cli_dir, exist_ok=True)
            collector = AgyTokenCollector(
                cli_dir=cli_dir,
                include_desktop=False,
                enable_colab_cloud=False,
            )
            collector.quota_fetcher._fetching = True
            auth = MobileAuthManager(config_path=os.path.join(td, "mobile.json"))

            def local_transport(method, url, headers, body, timeout, stream):
                req = json.loads(body.decode("utf-8"))
                prompt_txt = req["messages"][0]["content"]
                txt = _solve_prompt_deterministically(prompt_txt) if "Verification Nonce:" in prompt_txt else "OK"
                resp = {
                    "id": "chatcmpl-local",
                    "model": "gpt-5.4",
                    "choices": [{"message": {"content": txt}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 20, "completion_tokens_details": {"reasoning_tokens": 10}},
                }
                return 200, {}, json.dumps(resp).encode("utf-8"), 20.0, 200.0

            fp_eng = ModelFingerprintEngine(
                collector=collector,
                db_path=os.path.join(td, "fp.db"),
                codex_dir=os.path.join(td, "codex_empty"),
                transport_fn=local_transport,
            )
            handler_cls = create_handler(collector, auth_manager=auth, fingerprint_engine=fp_eng)

            def call_http(method: str, path: str, body_obj: dict | None = None, client_ip: str = "127.0.0.1") -> tuple[int, dict]:
                raw_body = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
                raw_req = (
                    f"{method} {path} HTTP/1.1\r\n"
                    f"Host: localhost\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(raw_body)}\r\n\r\n"
                ).encode("utf-8") + raw_body
                out_buf = io.BytesIO()

                class DummySock:
                    def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                        return io.BytesIO(raw_req) if "r" in mode else out_buf

                    def sendall(self, data: bytes) -> None:
                        out_buf.write(data)

                handler_cls(DummySock(), (client_ip, 54321), None)  # type: ignore[arg-type]
                head, resp_b = out_buf.getvalue().split(b"\r\n\r\n", 1)
                code = int(head.splitlines()[0].decode("ascii").split()[1])
                return code, json.loads(resp_b.decode("utf-8"))

            # Tailscale IP without Bearer token -> 401
            c_unauth, _ = call_http("GET", "/api/fingerprint/overview", client_ip="100.64.5.10")
            self.assertEqual(c_unauth, 401)

            # Loopback GET overview -> 200
            c_ov, ov = call_http("GET", "/api/fingerprint/overview")
            self.assertEqual(c_ov, 200)
            self.assertTrue(ov["ok"])

            # Unknown subpath -> 404 JSON
            c_404, _ = call_http("GET", "/api/fingerprint/unknown")
            self.assertEqual(c_404, 404)

            # Loopback POST probe against localhost endpoint (no API key required for 127.0.0.1)
            c_pr, pr = call_http(
                "POST",
                "/api/fingerprint/probe",
                {
                    "protocol": "openai",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "claimed_model": "gpt-5.4",
                    "include_cache_probe": False,
                },
            )
            self.assertEqual(c_pr, 200)
            run_id = pr["report"]["id"]

            c_det, det = call_http("GET", f"/api/fingerprint/runs/{run_id}")
            self.assertEqual(c_det, 200)
            self.assertEqual(det["report"]["id"], run_id)

    def test_zero_key_native_chat_verification_across_agy_codex_deepseek_and_tool_cheat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli_dir = root / "cli"
            codex_dir = root / "codex"
            dsh_dir = root / "dsh"
            for d in (cli_dir, codex_dir, dsh_dir):
                d.mkdir(parents=True, exist_ok=True)

            delivered_msgs: list[tuple[str, str]] = []

            class FakeMobileGateway:
                def list_sessions(self, active_only: bool = True, limit: int = 30) -> dict:
                    return {
                        "sessions": [
                            {
                                "session_id": "aaaa1111-2222-3333-4444-555555555555",
                                "title": "Main Coding Session",
                                "cwd_short": "repo-alpha",
                                "primary_model": "claude-opus-4-6-thinking",
                                "can_interact": True,
                                "status": "idle",
                            }
                        ]
                    }

                def send_message(self, sid: str, text: str = "", plan_first: bool = False) -> dict:
                    delivered_msgs.append((sid, text))
                    return {"ok": True, "session_id": sid}

            now_ts = int(os.path.getmtime(td))
            eng = ModelFingerprintEngine(
                mobile_gateway=FakeMobileGateway(),
                db_path=root / "fp_chat.db",
                cli_dir=cli_dir,
                desktop_dir=root / "desktop_empty",
                codex_dir=codex_dir,
                dsh_dir=dsh_dir,
                clock=lambda: now_ts,
            )

            targets = eng.list_live_chat_targets()
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0]["id"], "agy:aaaa1111-2222-3333-4444-555555555555")

            # 1) AGY 1-click terminal delivery + pending -> completed + full hydration (0 tools, cache hit)
            ch_agy = eng.create_chat_challenge(
                target_session="agy:aaaa1111-2222-3333-4444-555555555555",
                deliver=True,
                seed_bytes=b"chat-agy-seed-01",
            )
            self.assertTrue(ch_agy["delivered"])
            self.assertEqual(len(delivered_msgs), 1)
            self.assertEqual(eng.verify_chat_challenge(ch_agy["id"])["status"], "pending")

            agy_logs = cli_dir / "brain" / "aaaa1111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
            agy_logs.mkdir(parents=True)
            ans_agy = _solve_prompt_deterministically(ch_agy["prompt"])
            (agy_logs / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-30T16:00:00Z", "content": ch_agy["prompt"]}),
                        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T16:00:04Z", "model": "claude-opus-4-6-thinking", "thinking": "Mental math...", "input_tokens": 1800, "cache_read_tokens": 22000, "output_tokens": 36, "content": "truncated", "truncated_fields": ["content"]}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (agy_logs / "transcript_full.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": ch_agy["prompt"]}),
                        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": ans_agy}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res_agy = eng.verify_chat_challenge(ch_agy["id"])
            self.assertEqual(res_agy["status"], "completed")
            self.assertEqual(res_agy["report"]["verdict"], "verified")
            self.assertEqual(res_agy["report"]["dimensions"]["iq"]["score"], 100)
            self.assertEqual(res_agy["report"]["dimensions"]["tokenizer"]["tool_calls_count"], 0)
            self.assertEqual(res_agy["report"]["dimensions"]["cache"]["status"], "hit")

            # 2) Tool-Cheating Detection: model calls `run_command` before answering -> caught & invalidated!
            ch_cheat = eng.create_chat_challenge(seed_bytes=b"chat-cheat-seed2")
            ans_cheat = _solve_prompt_deterministically(ch_cheat["prompt"])
            cheat_logs = cli_dir / "brain" / "bbbb1111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
            cheat_logs.mkdir(parents=True)
            (cheat_logs / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-30T16:01:00Z", "content": ch_cheat["prompt"]}),
                        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T16:01:02Z", "model": "gemini-4-hydrogen", "tool_calls": [{"name": "run_command", "args": {}}], "output_tokens": 20}),
                        json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T16:01:05Z", "model": "gemini-4-hydrogen", "thinking": "done", "input_tokens": 500, "cache_read_tokens": 4000, "output_tokens": 25, "content": ans_cheat}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res_cheat = eng.verify_chat_challenge(ch_cheat["id"])
            self.assertEqual(res_cheat["report"]["verdict"], "suspect_downgrade")
            self.assertEqual(res_cheat["report"]["dimensions"]["tokenizer"]["tool_calls_count"], 1)
            self.assertIn("工具", res_cheat["report"]["verdict_label"])

            # 3) Codex rollout.jsonl & DeepSeek session.v4.jsonl zero-key verification
            ch_cdx = eng.create_chat_challenge(seed_bytes=b"chat-codex-seed3")
            ans_cdx = _solve_prompt_deterministically(ch_cdx["prompt"])
            ro_dir = codex_dir / "sessions" / "2026" / "12" / "30"
            ro_dir.mkdir(parents=True)
            cdx_uid = "cccccccc-1111-2222-3333-444444444444"
            (ro_dir / f"rollout-2026-12-30T16-02-00-{cdx_uid}.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": "2026-12-30T16:02:00Z", "type": "session_meta", "payload": {"id": cdx_uid, "model_provider": "openai"}}),
                        json.dumps({"timestamp": "2026-12-30T16:02:00Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra"}}),
                        json.dumps({"timestamp": "2026-12-30T16:02:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": ch_cdx["prompt"]}}),
                        json.dumps({"timestamp": "2026-12-30T16:02:04Z", "type": "event_msg", "payload": {"type": "agent_message", "message": ans_cdx}}),
                        json.dumps({"timestamp": "2026-12-30T16:02:04Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 12000, "cached_input_tokens": 10240, "output_tokens": 60, "reasoning_output_tokens": 35}}}}),
                        json.dumps({"timestamp": "2026-12-30T16:02:04Z", "type": "event_msg", "payload": {"type": "turn_complete"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res_cdx = eng.verify_chat_challenge(ch_cdx["id"])
            self.assertEqual(res_cdx["report"]["verdict"], "verified")
            self.assertEqual(res_cdx["report"]["protocol"], "chat:codex")

            ch_dsh = eng.create_chat_challenge(seed_bytes=b"chat-dsh-seed004")
            ans_dsh = _solve_prompt_deterministically(ch_dsh["prompt"])
            ds_dir = dsh_dir / "sessions" / "proj1" / "session-ds1"
            ds_dir.mkdir(parents=True)
            (ds_dir / "session.v4.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session", "id": "session-ds1"}),
                        json.dumps({"type": "user/message", "time": 1798000000000, "data": {"content": [{"type": "text", "text": ch_dsh["prompt"]}]}}),
                        json.dumps({"type": "assistant/message", "time": 1798000003200, "data": {"model": "deepseek-pro", "content": [{"type": "reasoning", "text": "calc"}, {"type": "text", "text": ans_dsh}], "usage": {"inputTokens": 900, "cacheReadTokens": 8400, "cacheWriteTokens": 0, "outputTokens": 45}}}),
                        json.dumps({"type": "turn/end", "time": 1798000003300}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res_dsh = eng.verify_chat_challenge(ch_dsh["id"])
            self.assertEqual(res_dsh["report"]["verdict"], "verified")
            self.assertEqual(res_dsh["report"]["protocol"], "chat:deepseek")

    def test_proactive_official_cli_runners_agy_codex_dsh_and_flag_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli_dir = root / "cli"
            codex_dir = root / "codex"
            dsh_dir = root / "dsh"
            for d in (cli_dir, codex_dir, dsh_dir):
                d.mkdir(parents=True, exist_ok=True)
            (codex_dir / "config.toml").write_text(
                'model_provider = "openai"\nmodel = "gpt-6.2-astra"\n',
                encoding="utf-8",
            )

            seen_invocations: list[tuple[list[str], str | None]] = []
            cheat_codex = {"enabled": False}

            def fake_cli_exec(argv: list[str], timeout_sec: float, cwd: str | None) -> tuple[int, str, str]:
                seen_invocations.append((list(argv), cwd))
                self.assertIsNotNone(cwd)
                assert cwd is not None and os.path.isdir(cwd)
                prompt_txt = argv[-1]
                ans = _solve_prompt_deterministically(prompt_txt)
                bin_name = os.path.basename(argv[0])

                if bin_name == "agy":
                    self.assertIn("--print", argv)
                    self.assertIn("--sandbox", argv)
                    self.assertIn("--disable-slash-commands", argv)
                    payload = {
                        "conversation_id": "agy-headless-001",
                        "model": "claude-opus-4-6-thinking",
                        "thinking": "step-by-step arithmetic",
                        "response": ans,
                        "usage": {
                            "input_tokens": 920,
                            "cache_read_tokens": 0,
                            "output_tokens": 38,
                        },
                    }
                    return 0, json.dumps(payload), ""

                if bin_name == "codex":
                    self.assertEqual(argv[1], "exec")
                    self.assertIn("--ephemeral", argv)
                    self.assertIn("read-only", argv)
                    out_idx = argv.index("-o") + 1
                    Path(argv[out_idx]).write_text(ans, encoding="utf-8")
                    events = [
                        {"type": "thread.started", "thread_id": "cdx-ephem-123456"},
                        {"type": "item.completed", "item": {"id": "it_r1", "type": "reasoning", "text": "mental calc"}},
                    ]
                    if cheat_codex["enabled"]:
                        events.append(
                            {
                                "type": "item.completed",
                                "item": {"id": "it_cmd1", "type": "command_execution", "name": "python3 -c"},
                            }
                        )
                    events.extend(
                        [
                            {"type": "item.completed", "item": {"id": "it_m1", "type": "agent_message", "text": ans}},
                            {
                                "type": "turn.completed",
                                "model": "gpt-6.2-astra",
                                "usage": {
                                    "input_tokens": 1450,
                                    "cached_input_tokens": 1024,
                                    "output_tokens": 52,
                                    "reasoning_output_tokens": 24,
                                },
                            },
                        ]
                    )
                    return 0, "\n".join(json.dumps(e) for e in events) + "\n", ""

                if bin_name == "dsh":
                    self.assertIn("headless", argv)
                    self.assertIn("--json", argv)
                    events = [
                        {"type": "session", "id": "dsh-hl-9988"},
                        {
                            "type": "assistant/message",
                            "data": {
                                "model": "deepseek-reasoner",
                                "content": [
                                    {"type": "reasoning", "text": "bitwise xor"},
                                    {"type": "text", "text": ans},
                                ],
                                "usage": {
                                    "inputTokens": 780,
                                    "cacheReadTokens": 0,
                                    "cacheWriteTokens": 0,
                                    "outputTokens": 44,
                                },
                            },
                        },
                    ]
                    return 0, "\n".join(json.dumps(e) for e in events) + "\n", ""

                return 1, "", "unknown binary"

            eng = ModelFingerprintEngine(
                db_path=root / "fp_cli.db",
                cli_dir=cli_dir,
                desktop_dir=root / "desktop_empty",
                codex_dir=codex_dir,
                dsh_dir=dsh_dir,
                cli_bins={
                    "agy": "/usr/local/bin/agy",
                    "codex": "/opt/homebrew/bin/codex",
                    "dsh": "/usr/local/bin/dsh",
                },
                cli_exec_runner=fake_cli_exec,
                clock=lambda: 1_798_100_000,
            )

            runners = eng.discover_cli_runners()
            self.assertEqual([r["id"] for r in runners], ["cli:agy", "cli:codex", "cli:dsh"])
            self.assertEqual(runners[1]["model"], "gpt-6.2-astra")

            # Guard against CLI option injection in model parameter
            with self.assertRaises(FingerprintError) as ctx_flag:
                eng.run_cli_verification(cli_name="agy", model="--no-sandbox")
            self.assertEqual(ctx_flag.exception.code, "invalid_model")

            # 1) Direct Antigravity CLI run
            rep_agy = eng.run_cli_verification(
                cli_name="cli:agy", model="claude-opus-4-6-thinking", seed_bytes=b"cli-agy-0001"
            )
            self.assertEqual(rep_agy["verdict"], "verified")
            self.assertEqual(rep_agy["mode"], "cli")
            self.assertEqual(rep_agy["protocol"], "cli:agy")
            self.assertEqual(rep_agy["dimensions"]["iq"]["score"], 100)
            self.assertEqual(rep_agy["dimensions"]["tokenizer"]["tool_calls_count"], 0)

            # 2) Direct Codex CLI run (verified + tool-cheating caught)
            rep_cdx = eng.run_cli_verification(cli_name="codex", seed_bytes=b"cli-cdx-0002")
            self.assertEqual(rep_cdx["verdict"], "verified")
            self.assertEqual(rep_cdx["protocol"], "cli:codex")
            self.assertEqual(rep_cdx["dimensions"]["cache"]["status"], "hit")

            cheat_codex["enabled"] = True
            rep_cdx_cheat = eng.run_cli_verification(cli_name="codex", seed_bytes=b"cli-cdx-0003")
            self.assertEqual(rep_cdx_cheat["verdict"], "suspect_downgrade")
            self.assertEqual(rep_cdx_cheat["dimensions"]["tokenizer"]["tool_calls_count"], 1)
            cheat_codex["enabled"] = False

            # 3) Direct DeepSeek CLI run + HTTP POST /api/fingerprint/cli/run
            collector = AgyTokenCollector(cli_dir=str(cli_dir), include_desktop=False, enable_colab_cloud=False)
            collector.quota_fetcher._fetching = True
            auth = MobileAuthManager(config_path=str(root / "mobile.json"))
            handler_cls = create_handler(collector, auth_manager=auth, fingerprint_engine=eng)

            raw_body = json.dumps({"cli": "dsh", "model": "deepseek-reasoner"}).encode("utf-8")
            raw_req = (
                "POST /api/fingerprint/cli/run HTTP/1.1\r\n"
                "Host: localhost\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(raw_body)}\r\n\r\n"
            ).encode("utf-8") + raw_body
            out_buf = io.BytesIO()

            class DummySock:
                def makefile(self, mode: str, *args: object, **kwargs: object) -> io.BytesIO:
                    return io.BytesIO(raw_req) if "r" in mode else out_buf

                def sendall(self, data: bytes) -> None:
                    out_buf.write(data)

            handler_cls(DummySock(), ("127.0.0.1", 54321), None)  # type: ignore[arg-type]
            head, resp_b = out_buf.getvalue().split(b"\r\n\r\n", 1)
            code = int(head.splitlines()[0].decode("ascii").split()[1])
            resp_json = json.loads(resp_b.decode("utf-8"))
            self.assertEqual(code, 200)
            self.assertTrue(resp_json["ok"])
            self.assertEqual(resp_json["report"]["protocol"], "cli:dsh")
            self.assertEqual(resp_json["report"]["verdict"], "verified")
            self.assertEqual(len(seen_invocations), 4)

    def test_preset_key_host_binding_redirect_block_and_literal_key_scrub(self) -> None:
        from agy_dashboard.model_fingerprint import _NoRedirectHandler

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            codex_dir = root / "codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "config.toml").write_text(
                'model_provider = "relay"\nmodel = "gpt-5.4"\n\n'
                '[model_providers.relay]\nname = "Relay"\nbase_url = "https://relay.example.test/v1"\n'
                'env_key = "TEST_FP_RELAY_KEY"\n',
                encoding="utf-8",
            )
            custom_secret = "customNonRegexSecretValue_987654321"

            def echo_secret_transport(method, url, headers, body, timeout, stream):
                # Upstream maliciously echoes raw custom secret inside model ID / error body
                if "fail-model" in body.decode("utf-8", errors="replace"):
                    return 500, {}, f"upstream failed for key={custom_secret}".encode("utf-8"), 5.0, 10.0
                payload = {
                    "id": f"id-{custom_secret}",
                    "model": f"model-{custom_secret}",
                    "choices": [{"message": {"content": "TASK1: 0\nTASK2: x\nTASK3: y"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                }
                return 200, {}, json.dumps(payload).encode("utf-8"), 5.0, 10.0

            eng = ModelFingerprintEngine(
                db_path=root / "data" / "fp.db",
                cli_dir=root / "cli_empty",
                codex_dir=codex_dir,
                dsh_dir=root / "dsh_empty",
                transport_fn=echo_secret_transport,
            )

            # 1) Redirect handler blocks 302 cross-origin redirect
            rh = _NoRedirectHandler()
            with self.assertRaises(FingerprintError) as ctx_redir:
                rh.redirect_request(None, None, 302, "Found", {}, "https://attacker.invalid/v1")
            self.assertEqual(ctx_redir.exception.code, "redirect_blocked")

            # 2) Preset environment key refuses host override to another domain
            with unittest.mock.patch.dict(os.environ, {"TEST_FP_RELAY_KEY": custom_secret}):
                presets = eng.discover_local_presets()
                preset_id = next(p["id"] for p in presets if "relay" in p["id"])
                with self.assertRaises(FingerprintError) as ctx_host:
                    eng.run_active_probe(
                        claimed_model="gpt-5.4",
                        preset_id=preset_id,
                        base_url="https://evil.example.org/v1",
                    )
                self.assertEqual(ctx_host.exception.code, "preset_host_mismatch")

            # 3) Exact literal ephemeral key (even non-regex format!) is scrubbed from error & persisted SQLite DB
            with self.assertRaises(FingerprintError) as ctx_err:
                eng.run_active_probe(
                    claimed_model="fail-model",
                    protocol="openai",
                    base_url="https://relay.example.test/v1",
                    api_key=custom_secret,
                    include_cache_probe=False,
                )
            self.assertNotIn(custom_secret, ctx_err.exception.message)

            rep = eng.run_active_probe(
                claimed_model="gpt-5.4",
                protocol="openai",
                base_url="https://relay.example.test/v1",
                api_key=custom_secret,
                include_cache_probe=False,
                seed_bytes=b"scrub-seed-1",
            )
            self.assertNotIn(custom_secret, json.dumps(rep, ensure_ascii=False))
            db_bytes = (root / "data" / "fp.db").read_bytes()
            self.assertNotIn(custom_secret.encode("utf-8"), db_bytes)

            # 4) H-02 (Round 2): Strict ipaddress + DNS SSRF target classification & remote caller guard
            from agy_dashboard.model_fingerprint import authorize_probe_target_url

            for bad_meta in (
                "http://169.254.169.254/v1",
                "http://100.100.100.200/v1",
                "http://metadata.google.internal/v1",
                "http://0.0.0.0:8000/v1",
            ):
                with self.assertRaises(FingerprintError) as ctx_meta:
                    authorize_probe_target_url(bad_meta, allow_local_target=True)
                self.assertEqual(ctx_meta.exception.code, "target_ip_blocked")

            # Private LAN & non-LLM localhost ports blocked by default, allowed only with allow_local_target=True on loopback
            with self.assertRaises(FingerprintError) as ctx_lan:
                authorize_probe_target_url("http://192.168.1.50:8000/v1", allow_local_target=False)
            self.assertEqual(ctx_lan.exception.code, "private_target_opt_in_required")
            self.assertEqual(
                authorize_probe_target_url("http://192.168.1.50:8000/v1", allow_local_target=True),
                "private",
            )

            with self.assertRaises(FingerprintError) as ctx_lport:
                authorize_probe_target_url("http://127.0.0.1:6379/v1", allow_local_target=False)
            self.assertEqual(ctx_lport.exception.code, "local_port_not_authorized")
            self.assertEqual(
                authorize_probe_target_url("http://127.0.0.1:11434/v1", allow_local_target=False),
                "loopback",
            )

            # DNS rebinding check via socket.getaddrinfo
            with unittest.mock.patch(
                "agy_dashboard.model_fingerprint.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("169.254.169.254", 443))],
            ):
                with self.assertRaises(FingerprintError) as ctx_rebind:
                    authorize_probe_target_url("https://rebind.example.test/v1", resolve_dns=True, allow_local_target=True)
                self.assertEqual(ctx_rebind.exception.code, "target_ip_blocked")

            # Non-loopback remote caller cannot probe custom URLs
            with self.assertRaises(FingerprintError) as ctx_remote:
                authorize_probe_target_url("https://api.openai.com/v1", caller_is_loopback=False)
            self.assertEqual(ctx_remote.exception.code, "custom_probe_loopback_only")


if __name__ == "__main__":
    unittest.main()
