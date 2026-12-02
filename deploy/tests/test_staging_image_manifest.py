import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy-staging.sh"
SHA = "a" * 40
DIGESTS = ["sha256:" + digit * 64 for digit in "123"]
SERVICES = ("API", "CONSOLE", "ASTRBOT_RUNTIME")
RELEASE = "".join(f"SUPERNOVA_{s}_IMAGE=macbook201808/supernova@{d}\n"
                  for s, d in zip(SERVICES, DIGESTS))
UPLOAD = f"SHA={SHA}\n" + "".join(f"{s}_DIGEST={d}\n"
                                   for s, d in zip(("API", "CONSOLE", "ASTRBOT"), DIGESTS))


class StagingImageManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shutil.copy(SCRIPT, self.root / SCRIPT.name)
        self.settings = self.root / ".env"
        self.settings.write_text("TEST_ONLY=1\n")
        self.upload = self.root / f"phase7-images-{SHA}.txt"
        self.release = self.root / "releases" / f"{SHA}.env"
        self.calls = self.root / "docker.calls"
        docker = self.root / "docker"
        docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> docker.calls\nexit 73\n')
        docker.chmod(0o700)

    def deploy(self, *args):
        self.calls.unlink(missing_ok=True)
        return subprocess.run([f"./{SCRIPT.name}", SHA, *args], cwd=self.root,
                              env={**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}"},
                              capture_output=True, text=True, timeout=10)

    def check_accepted(self, *args):
        run = self.deploy(*args)
        self.assertEqual(run.returncode, 73, run.stdout + run.stderr)
        invocation = self.calls.read_text()
        self.assertIn(f"--env-file releases/{SHA}.env", invocation)
        self.assertTrue(invocation.endswith(" config --quiet\n"))
        self.assertEqual(self.release.read_text(), RELEASE)

    def test_single_sha_and_retry_without_upload(self):
        self.upload.write_text(UPLOAD)
        self.check_accepted()
        self.upload.unlink()
        self.check_accepted()

    def test_four_argument_entry(self):
        self.check_accepted(*DIGESTS)

    def test_invalid_or_conflicting_input_preserves_host_state(self):
        for label, content, existing in [
            ("wrong SHA", UPLOAD.replace(SHA, "b" * 40), None),
            ("wrong digest", UPLOAD.replace(DIGESTS[0], "sha256:abc"), None),
            ("conflicting release", UPLOAD.replace(DIGESTS[0], DIGESTS[2]), RELEASE),
        ]:
            with self.subTest(label):
                self.upload.write_text(content)
                if existing:
                    self.release.parent.mkdir(exist_ok=True)
                    self.release.write_text(existing)
                self.assertNotEqual(self.deploy().returncode, 0)
                self.assertFalse(self.calls.exists())
                self.assertEqual(self.release.read_text() if self.release.exists() else None, existing)
                self.assertEqual(self.settings.read_text(), "TEST_ONLY=1\n")
