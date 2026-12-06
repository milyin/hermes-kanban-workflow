"""The workflow installer requires a dedicated local Hermes directory."""
# Copyright (c) 2026

from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import install


class RuntimeParentTest(unittest.TestCase):
    def test_home_directory_is_rejected_before_acquiring_the_workflow(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            template = home / ".hermes-kanban-workflow"
            template.mkdir()
            with (patch.object(Path, "home", return_value=home),
                  patch.object(install, "TEMPLATE", template),
                  patch.object(install, "acquire_workprompts") as acquire,
                  redirect_stderr(StringIO()) as errors):
                self.assertEqual(1, install.main(["init", "--non-interactive", "--workflow-repo", ""]))
            acquire.assert_not_called()
            self.assertIn("directly in your home directory", errors.getvalue())
            self.assertFalse((home / ".hermes-local").exists())
