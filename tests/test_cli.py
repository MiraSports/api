from __future__ import annotations

import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stream_control import cli


class CliTests(unittest.TestCase):
    def test_web_command_uses_railway_environment(self) -> None:
        with TemporaryDirectory() as directory:
            environment = {
                "PORT": "8123",
                "STREAM_CONTROL_HOST": "0.0.0.0",
                "STREAM_CONTROL_DATA_DIR": directory,
                "FORWARDED_ALLOW_IPS": "*",
            }
            with patch.dict(os.environ, environment, clear=False), patch("uvicorn.run") as run:
                result = cli.main(["web"])

        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.kwargs["host"], "0.0.0.0")
        self.assertEqual(run.call_args.kwargs["port"], 8123)
        self.assertEqual(run.call_args.kwargs["forwarded_allow_ips"], "*")
        self.assertEqual(run.call_args.kwargs["workers"], 1)


if __name__ == "__main__":
    unittest.main()
