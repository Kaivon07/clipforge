import http.client
import io
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import autopost  # noqa: E402
import dashboard  # noqa: E402
import discovery  # noqa: E402
import highlights  # noqa: E402
import pipeline  # noqa: E402
import render_clip  # noqa: E402
import reranker  # noqa: E402
import scout_trends  # noqa: E402


class _BytesSocket:
    def __init__(self, raw: bytes) -> None:
        self._buf = raw

    def makefile(self, *_args, **_kwargs):
        return io.BytesIO(self._buf)


class ClipForgeTests(unittest.TestCase):
    def test_proportional_word_timing_and_utf8(self) -> None:
        raw = json.dumps({
            "events": [{
                "tStartMs": 1000,
                "dDurationMs": 2000,
                "segs": [{"utf8": "एक दो तीन चार पाँच"}],
            }]
        })
        words = highlights.parse_json3_words(raw)
        self.assertEqual(len(words), 5)
        self.assertGreater(words[-1][0] - words[0][0], 1.2)
        cleaned = render_clip.clean_subtitle_text("क्या बात है {\1c&HFF&}!")
        self.assertIn("क्या बात है", cleaned)
        self.assertNotIn("{", cleaned)

    def test_calibrated_fusion_and_chat_noise(self) -> None:
        fused = highlights.fuse_highlight_signals(
            heatmap_peaks=[{"start_sec": 300, "end_sec": 320, "score": 96.0}],
            chat_peaks=[{"start_sec": 40, "end_sec": 60, "score": 40.0}],
            transcript_peaks=[{"start_sec": 42, "end_sec": 62, "score": 45.0, "snippet": "ok"}],
        )
        self.assertEqual(fused[0]["start_sec"], 300)

        lines = [
            json.dumps({"replayChatItemAction": {"videoOffsetTimeMsec": str(s * 1000), "actions": [{"addChatItemAction": {"item": {"liveChatTextMessageRenderer": {"message": {"runs": [{"text": "hello"}]}}}}}]}})
            for s in range(0, 140, 5)
        ] + [
            json.dumps({"replayChatItemAction": {"videoOffsetTimeMsec": "35000", "actions": [{"addChatItemAction": {"item": {"liveChatTextMessageRenderer": {"message": {"runs": [{"text": "TYPE !giveaway enter to win"}]}}}}}]}})
            for _ in range(10)
        ]
        chat_peaks = highlights.score_live_chat_bursts("\n".join(lines), window_sec=20.0)
        self.assertFalse(any(20 <= p["start_sec"] <= 45 for p in chat_peaks))

    def test_fail_closed_permissions_and_manual_url_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            orig_ap = autopost.BASE_DIR
            orig_p = pipeline.BASE_DIR
            autopost.BASE_DIR = td
            pipeline.BASE_DIR = td
            try:
                # 1. Malformed creators_db.json must fail closed
                (td / "creators_db.json").write_text("{broken json")
                with self.assertRaises(RuntimeError):
                    autopost.check_creator_and_campaign_guardrails({"id": "x1", "creator": "Anyone"}, {"youtube"})

                # 2. REQUIRE_PERMISSION_FLAG=true rejects 'official_feed' without explicit reuse permission
                (td / "creators_db.json").write_text(json.dumps({"creators": {"caseoh": {"creator": "CaseOh", "permission_status": "official_feed"}}}))
                os.environ["REQUIRE_PERMISSION_FLAG"] = "true"
                try:
                    with self.assertRaises(PermissionError):
                        autopost.check_creator_and_campaign_guardrails({"id": "x2", "creator": "CaseOh", "sourcing_type": "official_feed"}, {"youtube"})
                    autopost.check_creator_and_campaign_guardrails({"id": "x3", "creator": "CaseOh", "sourcing_type": "creator_approved"}, {"youtube"})
                finally:
                    os.environ.pop("REQUIRE_PERMISSION_FLAG", None)

                # 3. Manual URL from unverified channel is blocked unless --allow-unverified
                with patch.object(discovery, "run_discovery_cycle", return_value={"youtube": {"candidates": []}, "twitch": {}}), \
                     patch.object(scout_trends, "find_multi_signal_highlights", return_value={"channel": "UnverifiedClipper", "channel_id": "UC_FAKE", "fused_highlights": [{"start_sec": 10, "end_sec": 30, "score": 80}], "signals_available": ["heatmap"]}), \
                     patch.object(scout_trends, "fetch_own_performance_feedback", return_value={"adaptation_playbook": {"eligible_creators_not_in_last_3": []}}):
                    res = pipeline.run_pipeline(video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", execute_render=False)
                    self.assertFalse(res["ok"])
                    self.assertIn("not in verified allowlist", res["error"])
            finally:
                autopost.BASE_DIR = orig_ap
                pipeline.BASE_DIR = orig_p

    def test_netlify_cleanup_on_head_failure(self) -> None:
        cfg = {"netlify_token": "tok", "netlify_site_id": "site", "netlify_base_url": "https://example.netlify.app"}
        with tempfile.NamedTemporaryFile(suffix=".mp4") as tf:
            p = Path(tf.name)
            with patch.object(autopost, "_deploy_netlify_zip", return_value=("dep_123", "https://prev.netlify.app")), \
                 patch.object(autopost.requests, "head", return_value=type("R", (), {"status_code": 404})()), \
                 patch.object(autopost, "cleanup_netlify_media") as mock_clean:
                with self.assertRaises(RuntimeError):
                    autopost.stage_public_mp4_netlify(cfg, p)
                mock_clean.assert_called_once_with(cfg, "dep_123")

    def test_vision_qa_blocks_queue_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            orig_p = pipeline.BASE_DIR
            pipeline.BASE_DIR = td
            (td / "assets").mkdir()
            (td / "assets" / "src_caseoh_stub.mp4").write_bytes(b"00")
            try:
                fake_dl = type("P", (), {"returncode": 0, "stdout": ""})()
                fake_rc = type("P", (), {"returncode": 0, "stdout": json.dumps({"out": str(td / "clips" / "x.mp4"), "verify_frames": ["a.jpg"]})})()
                with patch.object(discovery, "run_discovery_cycle", return_value={"youtube": {"candidates": [{"channel": "CaseOh", "channel_id": "UC1", "url": "https://youtu.be/abc", "title": "t", "video_id": "abc", "is_verified_official": True}]}, "twitch": {}}), \
                     patch.object(discovery, "load_creator_db", return_value={"creators": {"caseoh": {"creator": "CaseOh", "channel_id": "UC1", "permission_status": "official_feed"}}}), \
                     patch.object(scout_trends, "fetch_own_performance_feedback", return_value={"adaptation_playbook": {"eligible_creators_not_in_last_3": ["CaseOh"]}}), \
                     patch.object(scout_trends, "find_multi_signal_highlights", return_value={"channel": "CaseOh", "channel_id": "UC1", "fused_highlights": [{"start_sec": 20, "end_sec": 40, "duration_sec": 20, "score": 90, "snippet": "wow"}], "signals_available": ["heatmap"]}), \
                     patch.object(reranker, "rerank_highlights", return_value={"reranked": False, "selected": {"start_sec": 20, "end_sec": 40, "duration_sec": 20, "score": 90, "snippet": "wow"}}), \
                     patch.object(pipeline.subprocess, "run", side_effect=[fake_dl, fake_rc]), \
                     patch.object(reranker, "check_rendered_keyframes_vision", return_value={"checked": True, "qa_pass": False, "issue": "duplicate facecam"}):
                    # Create dummy downloaded file matching src_caseoh_*
                    with patch.object(Path, "glob", return_value=[td / "assets" / "src_caseoh_stub.mp4"]):
                        res = pipeline.run_pipeline(execute_render=True, auto_queue=True)
                self.assertFalse(res["ok"])
                self.assertTrue(res.get("queue_blocked_by_vision_qa"))
                self.assertFalse((td / "queue.json").exists())
            finally:
                pipeline.BASE_DIR = orig_p

    def test_dashboard_dns_rebinding_and_frame_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            srv = type("S", (), {"server_address": ("127.0.0.1", 8765), "base_dir": base, "csrf_token": secrets.token_urlsafe(32)})()
            c_sock, s_sock = socket.socketpair()
            c_sock.sendall(b"GET / HTTP/1.1\r\nHost: evil.com:8765\r\nConnection: close\r\n\r\n")
            c_sock.shutdown(socket.SHUT_WR)
            th = threading.Thread(target=lambda: (dashboard.DashboardHandler(s_sock, ("127.0.0.1", 50000), srv), s_sock.close()), daemon=True)
            th.start()
            chunks = []
            while True:
                d = c_sock.recv(65536)
                if not d:
                    break
                chunks.append(d)
            c_sock.close()
            th.join(timeout=2)
            resp = http.client.HTTPResponse(_BytesSocket(b"".join(chunks)))
            resp.begin()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            self.assertEqual(resp.status, 403)
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            self.assertIn("frame-ancestors 'none'", hdrs.get("content-security-policy", ""))


if __name__ == "__main__":
    unittest.main()
