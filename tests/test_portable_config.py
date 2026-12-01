"""配置解析、cooper.py 定位与 stdio 编码的回归测试。"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness import orchestrator as orch  # noqa: E402
from harness._stdio import force_utf8_stdio  # noqa: E402
from harness.adapters import GeminiCooperAdapter  # noqa: E402
from harness.protocol import AdapterError  # noqa: E402


class ConfigPathTests(unittest.TestCase):
    def test_env_var_wins(self):
        with mock.patch.dict(os.environ, {"HARNESS_CONFIG": "~/x.json"}):
            self.assertEqual(orch.default_config_path(), Path("~/x.json").expanduser())

    def test_falls_back_to_pro_config(self):
        env = {k: v for k, v in os.environ.items() if k != "HARNESS_CONFIG"}
        with mock.patch.dict(os.environ, env, clear=True):
            path = orch.default_config_path()
        self.assertIn(path.name, ("local_config.json", "pro_config.json"))

    def test_shipped_config_has_no_personal_paths(self):
        text = (ROOT / "configs" / "pro_config.json").read_text(encoding="utf-8")
        for marker in ("dsh", "26440", "D:\\\\", "C:\\\\Users"):
            self.assertNotIn(marker, text)


class ResolveTests(unittest.TestCase):
    def _clean_env(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("HARNESS_COOPER_PY", "HARNESS_AGY_BINARY")}
        return mock.patch.dict(os.environ, env, clear=True)

    def test_agy_defaults_to_path_lookup(self):
        with self._clean_env():
            self.assertEqual(orch.resolve_agy_binary({}), "agy")

    def test_agy_override_order(self):
        cfg = {"adapters": {"antigravity": {"cli_binary": "from-config"}}}
        with self._clean_env():
            self.assertEqual(orch.resolve_agy_binary(cfg), "from-config")
            with mock.patch.dict(os.environ, {"HARNESS_AGY_BINARY": "from-env"}):
                self.assertEqual(orch.resolve_agy_binary(cfg), "from-env")
                self.assertEqual(orch.resolve_agy_binary(cfg, "from-flag"), "from-flag")

    def test_missing_cooper_raises_config_error_not_systemexit(self):
        with self._clean_env():
            with self.assertRaises(orch.ConfigError):
                orch.resolve_cooper_py({"adapters": {"gemini_web": {"cooper_py": ""}}})
            with self.assertRaises(orch.ConfigError):
                orch.resolve_cooper_py({}, "Z:/definitely/not/here/cooper.py")

    def test_cooper_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "cooper.py"
            f.write_text("", encoding="utf-8")
            with self._clean_env():
                self.assertEqual(orch.resolve_cooper_py({}, str(f)), f)

    def test_workspace_expands_user(self):
        ws = orch.resolve_workspace({"workspace_dir": "~/hw"})
        self.assertEqual(ws, (Path.home() / "hw").resolve())

    def test_workspace_relative_to_repo(self):
        ws = orch.resolve_workspace({})
        self.assertEqual(ws, (ROOT / "harness_workspace").resolve())


class CooperAdapterTests(unittest.TestCase):
    def test_empty_path_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = GeminiCooperAdapter(cooper_py=Path(""), output_dir=Path(tmp))
            with self.assertRaises(AdapterError):
                adapter._load_cooper()


class StdioTests(unittest.TestCase):
    def test_non_utf8_stream_is_switched(self):
        buf = io.BytesIO()
        stream = io.TextIOWrapper(buf, encoding="cp1252")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONIOENCODING"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "stdout", stream), \
                mock.patch.object(sys, "stderr", stream):
            force_utf8_stdio()
            print("额度查询")
            stream.flush()
        self.assertEqual(buf.getvalue().decode("utf-8").strip(), "额度查询")

    def test_respects_explicit_pythonioencoding(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "cp1252"}), \
                mock.patch.object(sys, "stdout", stream):
            force_utf8_stdio()
            self.assertEqual(sys.stdout.encoding, "cp1252")


if __name__ == "__main__":
    unittest.main()
