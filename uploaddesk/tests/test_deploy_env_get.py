"""deploy/lib.sh env_get must return "" for a key that is not in the env file.

lib.sh runs with ``set -euo pipefail``: a bare ``grep`` that finds nothing failed the whole
pipeline, so ``token="$(env_get AXONDESK_INTEGRITY_TOKEN)"`` ended add-uploaddesk.sh silently
right after "Recording ... in deploy/.env.production" on its first run (17 Dec 2026).
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from django.test import SimpleTestCase

LIB = Path(__file__).resolve().parents[2] / "deploy" / "lib.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "bash is not installed")
class EnvGetTests(SimpleTestCase):
    def run_bash(self, env_text: str, script: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / "env"
            env_file.write_text(env_text, encoding="utf-8")
            return subprocess.run(
                [BASH, "-c", f'source "{LIB.as_posix()}"; {script}'],
                env={"PATH": "/usr/bin:/bin", "EXAMDESK_ENV_FILE": env_file.as_posix(),
                     "EXAMDESK_BACKUP_DIR": folder, "HOME": folder},
                capture_output=True, text=True, timeout=30,
            )

    def test_missing_key_is_empty_not_an_error(self):
        result = self.run_bash("EXAMDESK_DOMAIN=examdesk.example\n", 'v="$(env_get MISSING)"; echo "value=[$v] after"')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("value=[] after", result.stdout)

    def test_present_key_last_value_wins(self):
        result = self.run_bash("A=1\nA=2=x\n", 'echo "[$(env_get A)]"')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("[2=x]", result.stdout)
