"""Static safety and version checks; not a substitute for native installer QA."""
import ast
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "windows" / "packaging"


class ReleasePackagingTests(unittest.TestCase):
    def test_runtime_manifest_and_lock_agree(self):
        version = json.loads((ROOT / "package.json").read_text())["version"]
        constants = ast.parse((ROOT / "config.py").read_text()).body
        runtime = next(ast.literal_eval(node.value) for node in constants
                       if isinstance(node, ast.Assign) and any(
                           isinstance(target, ast.Name) and target.id == "VERSION"
                           for target in node.targets))
        self.assertEqual(version, runtime)
        self.assertEqual(version, json.loads((PACK / "downloads.lock.json").read_text())["app_version"])
        self.assertEqual((PACK / "build_windows.py").read_text().count("-DAPP_VERSION={VERSION}"), 2)

    def test_installer_validates_staged_payload_and_has_rollback(self):
        script = (PACK / "installer.nsi").read_text(encoding="utf-8")
        self.assertIn('SetOutPath "$PendingDir"', script)
        self.assertIn('WriteUninstaller "$PendingDir' + chr(92) + 'Uninstall.exe"', script)
        self.assertLess(script.index('validate_install.py'), script.index('Rename "$PendingDir" "$INSTDIR"'))
        self.assertIn('IfErrors restore_install', script)
        self.assertIn('Rename "$RollbackDir" "$INSTDIR"', script)
        self.assertIn('${VersionCompare}', script)
