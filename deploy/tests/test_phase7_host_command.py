import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


class Phase7HostCommandTests(unittest.TestCase):
    def test_python36_command_round_trip(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "accept-phase7.py"
        command = runpy.run_path(str(script))["command"]
        run = subprocess.run

        def run_on_host(*args, **kwargs):
            # Python 3.6 forwards these later conveniences to Popen and fails.
            self.assertFalse({"text", "capture_output"}.intersection(kwargs))
            return run(*args, **kwargs)

        with patch.object(subprocess, "run", run_on_host):
            echo = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
            self.assertEqual(command(echo, "验收\n"), "验收")
            with self.assertRaises(RuntimeError) as error:
                command([sys.executable, "-c", "import sys; sys.exit('private diagnostic')"])
            self.assertNotIn("private diagnostic", str(error.exception))
