"""Packaging and native process smoke checks, no remote provider calls."""
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from bridge_mcp.runner import ROOT, VENDOR, invoke, worker_env
from scripts import install_macos_cli as installer


class PortabilityTests(unittest.TestCase):
    def test_registry_is_valid_and_pins_one_dot_model(self):
        with patch.object(sys, "path", [str(VENDOR), *sys.path]):
            import model_registry
            data = json.loads((VENDOR / "model-registry.json").read_text(encoding="utf8"))
            model_registry.validate_registry(data)
        self.assertEqual([m["id"] for m in data["models"] if m["provider"] == "dot"],
                         ["gpt-6.2-astra"])

    def test_minimal_gui_path(self):
        with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, {"PATH": "/usr/bin"}):
            env = worker_env("dot_astra", ROOT)
            self.assertIn("/opt/homebrew/bin", env["PATH"].split(os.pathsep))
            self.assertIn("/bin", env["PATH"].split(os.pathsep))

    def test_archive_hash_and_single_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            file = base / "cli.zip"
            with zipfile.ZipFile(file, "w") as z:
                z.writestr("opencode", "fixture")
                z.writestr("../stray", "ignore")
            target = base / "cli"
            with self.assertRaises(RuntimeError):
                installer.unpack(file, target)
            self.assertFalse(target.exists())
            with patch.object(installer, "SHA256", hashlib.sha256(file.read_bytes()).hexdigest()):
                installer.unpack(file, target)
            self.assertEqual(target.read_bytes(), b"fixture")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)

    @unittest.skipUnless(os.name == "posix", "real POSIX process and chmod required")
    def test_posix_worker_unicode_path_and_effort(self):
        with tempfile.TemporaryDirectory(prefix="MCP 한글 ") as tmp:
            home = Path(tmp).resolve()
            exe = home / "bin" / "opencode"
            exe.parent.mkdir()
            exe.write_text("""#!/bin/sh
set -eu
variant=missing
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--variant" ]; then variant="$2"; fi
    shift
done
cat >/dev/null
echo '{"type":"step_start"}'
printf '{"type":"text","part":{"text":"%s"}}\\n' "$variant"
echo '{"type":"step_finish","part":{"reason":"stop","cost":0}}'
""", encoding="utf8")
            exe.chmod(0o700)
            with patch.dict(os.environ, {"BRIDGE_MCP_HOME": str(home)}):
                self.assertTrue(invoke("opencode_free")["configured"])
                self.assertEqual(invoke("opencode_free", "generate", "검증"), "max")
                self.assertEqual(invoke("opencode_free", "generate", "검증", "low"), "low")
                self.assertFalse(invoke("dot_astra")["configured"])
