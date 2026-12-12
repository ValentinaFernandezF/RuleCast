"""Local dotenv loading and precedence without real credentials."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from rulecast.agent import load_local_environment


class ConfigurationTests(unittest.TestCase):
    def test_loads_local_key_and_model_into_environment(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            path = Path(folder) / ".env"
            path.write_text(
                "OPENAI_API_KEY=test-local-key\nOPENAI_MODEL=test-model\n",
                encoding="utf-8",
            )
            self.assertTrue(load_local_environment(path))
            self.assertEqual(os.environ["OPENAI_API_KEY"], "test-local-key")
            self.assertEqual(os.environ["OPENAI_MODEL"], "test-model")

    def test_process_environment_takes_priority_over_local_file(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {
            "OPENAI_API_KEY": "test-injected-key", "OPENAI_MODEL": "test-injected-model",
        }, clear=True):
            path = Path(folder) / ".env"
            path.write_text(
                "OPENAI_API_KEY=test-local-key\nOPENAI_MODEL=test-local-model\n",
                encoding="utf-8",
            )
            load_local_environment(path)
            self.assertEqual(os.environ["OPENAI_API_KEY"], "test-injected-key")
            self.assertEqual(os.environ["OPENAI_MODEL"], "test-injected-model")

    def test_missing_file_leaves_environment_available_for_container_configuration(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            self.assertFalse(load_local_environment(Path(folder) / "missing.env"))
            self.assertNotIn("OPENAI_API_KEY", os.environ)


if __name__ == "__main__":
    unittest.main()
