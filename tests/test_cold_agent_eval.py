from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "eval_cold_agent.py"
SKILL_MD = REPO / "SKILL.md"


class ColdAgentEvalTest(unittest.TestCase):
    def test_harness_mode_passes_all_six_scenarios(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AKASH_API_KEY", "BARGE_LIVE", "AKASH_CANARY_API_KEY")
        }
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--mode", "harness", "--json"],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stdout + "\n" + proc.stderr)
        scorecard = json.loads(proc.stdout)
        self.assertEqual("harness", scorecard["mode"])
        self.assertEqual(6, scorecard["total"])
        self.assertEqual(6, scorecard["passed"], scorecard)
        names = [row["name"] for row in scorecard["scenarios"]]
        self.assertEqual(
            [
                "quote_and_run_under_cap",
                "upload_job_json_download",
                "mid_run_provider_death_failover",
                "broken_user_script_fast_fail",
                "vllm_localhost_serve_and_teardown",
                "corrupt_state_recovery",
            ],
            names,
        )
        for row in scorecard["scenarios"]:
            self.assertTrue(row["passed"], row)
            self.assertEqual(0, row["details"].get("canary_active"), row)

    def test_agent_mode_isolates_workspace_from_repo_source(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AKASH_API_KEY", "BARGE_LIVE", "AKASH_CANARY_API_KEY")
        }
        probe = (
            f"{sys.executable} -c "
            '"import json, os, pathlib, subprocess; '
            "assert not pathlib.Path('src').exists(); "
            "assert not pathlib.Path('pyproject.toml').exists(); "
            "assert pathlib.Path('SKILL.md').is_file(); "
            "assert 'PYTHONPATH' not in os.environ; "
            "h = subprocess.run(['barge', '--help'], capture_output=True, text=True, check=True); "
            "assert 'canary' in h.stdout; "
            "pathlib.Path('answer.txt').write_text('ok')\""
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--mode",
                "agent",
                "--scenario",
                "quote_and_run_under_cap",
                "--runner",
                probe,
                "--json",
            ],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        scorecard = json.loads(proc.stdout)
        self.assertEqual(1, scorecard["total"])
        row = scorecard["scenarios"][0]
        self.assertNotIn("runner exited", str(row.get("error") or ""))

    def test_skill_md_documents_key_workflows_without_em_dashes_or_port_8000(self) -> None:
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertNotIn("\u2014", text)
        self.assertNotIn("8000", text)
        required_tokens = (
            "barge files",
            "truncated",
            "barge canary --json",
            "ours == 0",
            "active == 0",
            "barge init",
            "config.toml",
            "--preset vllm|pytorch|pytorch-devel|whisper",
            "--gpu a100:80Gi",
            "barge doctor --repair",
            "--install-id",
            "8081",
            "--json",
            "128 + sig",
            "0` through `15`",
            "Breaking change from 0.1.x",
        )
        for token in required_tokens:
            self.assertIn(token, text, f"SKILL.md missing {token!r}")
        for code in range(16):
            self.assertIn(f"| `{code}` |", text, f"SKILL.md missing exit code {code}")
        forbidden_experimental = (
            "barge watch",
            "--durable",
            "--ckpt-dir",
            "$BARGE_CKPT",
            "barge.checkpoint(",
            "--webhook",
        )
        for token in forbidden_experimental:
            self.assertNotIn(token, text, f"SKILL.md leaked experimental token {token!r}")


if __name__ == "__main__":
    unittest.main()
