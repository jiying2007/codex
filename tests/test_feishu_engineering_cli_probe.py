"""The legacy help probe is retired; preview cannot access a runtime."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from tools.codex_assets.feishu_engineering_agent.__main__ import main


class EngineeringAgentCLITest(unittest.TestCase):
    def test_offline_preview_does_not_launch_or_access_runtime(self):
        stdout = io.StringIO()
        with mock.patch("subprocess.Popen") as launch, contextlib.redirect_stdout(stdout):
            result = main(["--dry-run","--text","分析启动失败","--allow-repo","codex","--selected-repo","codex"])
        self.assertEqual(0,result)
        preview = json.loads(stdout.getvalue())
        for field in ("runtime_accessed","state_accessed","external_api_accessed","model_invoked","run_enqueued"):
            self.assertFalse(preview[field])
        self.assertEqual("explain",preview["intent"])
        self.assertEqual("codex",preview["repo"])
        launch.assert_not_called()

    def test_retired_help_only_runtime_probe_has_no_compatibility_entry(self):
        for args in (["--probe-runtime"],["--probe-runtime","--text","分析问题"],["--codex-bin","codex"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    main(args)
                self.assertEqual(2,raised.exception.code)

    def test_dry_run_still_requires_message(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                main(["--dry-run","--allow-repo","codex"])
        self.assertEqual(2,raised.exception.code)

    def test_preview_rejects_unapproved_repository_and_unbounded_text(self):
        for args in (["--dry-run","--text","分析问题","--selected-repo","other","--allow-repo","codex"],
                     ["--dry-run","--text","x"*12001]):
            with self.subTest(args=args[:2]),contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    main(args)
                self.assertEqual(2,raised.exception.code)

    def test_preview_never_reflects_credentials_from_environment(self):
        stdout=io.StringIO()
        with mock.patch.dict("os.environ",{"FEISHU_APP_SECRET":"fixture-private-value",
                                          "OPENAI_API_KEY":"fixture-model-value"}):
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(0,main(["--dry-run","--text","分析问题"]))
        self.assertNotIn("fixture-private-value",stdout.getvalue())
        self.assertNotIn("fixture-model-value",stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
