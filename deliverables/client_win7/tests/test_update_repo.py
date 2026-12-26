# -*- coding: utf-8 -*-
import unittest
from unittest import mock

import client_config
import client_updater


class UpdateRepoTest(unittest.TestCase):
    def test_no_example_repo_by_default(self):
        self.assertEqual(client_config.DEFAULT_CONFIG["github_repo"], "")

    def test_example_repo_is_never_queried(self):
        # Cualquiera puede registrar la cuenta "tu-usuario" en GitHub
        for repo in ("", "tu-usuario/nequipos", "Tu-Usuario/nequipos", "/tu-usuario/nequipos/"):
            with mock.patch.object(client_updater.requests, "get") as get:
                result = client_updater.check_client_update(repo)
            get.assert_not_called()
            self.assertEqual(result["status"], "error")
            self.assertIsNone(result["download_url"])


if __name__ == "__main__":
    unittest.main()
