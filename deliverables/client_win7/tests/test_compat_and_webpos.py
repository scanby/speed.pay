# -*- coding: utf-8 -*-
"""Pruebas de compatibilidad Python 3.8, Web POS offline/ES5 y bloqueo de secretos."""
import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import client_config

CLIENT_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CLIENT_DIR.parent.parent
WEB_POS_DIR = CLIENT_DIR / "web_pos"


class CompatAndWebPosTests(unittest.TestCase):
    def test_all_client_python_files_parse_as_python_38(self):
        py_files = sorted(CLIENT_DIR.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 6)
        for path in py_files:
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path), feature_version=(3, 8))

    def test_legacy_config_without_pos_code_or_audio_enabled_loads_with_defaults(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "server_ip": "192.168.1.50",
                        "server_port": 8000,
                        "pos_label": "Caja Vieja",
                        "audio_volume": 80,
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(client_config, "CONFIG_PATH", str(cfg_path)), mock.patch.object(
                client_config, "CONFIG_DIR", tmpdir
            ):
                loaded = client_config.load_client_config()
            self.assertEqual(loaded["server_ip"], "192.168.1.50")
            self.assertEqual(loaded["pos_label"], "Caja Vieja")
            self.assertEqual(loaded.get("pos_code", ""), "")
            self.assertTrue(loaded.get("audio_enabled", False))

    def test_web_pos_index_has_no_external_urls_and_vendor_files_exist(self):
        index_html = (WEB_POS_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"https?://", index_html, re.IGNORECASE),
            "web_pos/index.html no debe cargar recursos externos (CDN).",
        )
        for rel in ("vendor/bulma.min.css", "vendor/socket.io.min.js", "styles.css", "app.js"):
            asset = WEB_POS_DIR / rel
            self.assertTrue(asset.is_file(), "Falta recurso local: {}".format(rel))
            self.assertGreater(asset.stat().st_size, 0, "Recurso vacío: {}".format(rel))
            self.assertIn(rel, index_html, "index.html no referencia {}".format(rel))

    def test_web_pos_app_js_is_es5_and_has_no_inner_html(self):
        app_js_path = WEB_POS_DIR / "app.js"
        app_js = app_js_path.read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", app_js, "app.js no debe usar innerHTML.")

        # Remover comentarios para evitar falsos positivos en la cabecera ES5
        stripped = re.sub(r"/\*.*?\*/", "", app_js, flags=re.DOTALL)
        stripped = re.sub(r"//.*", "", stripped)
        forbidden = [
            (r"\bconst\s+", "const"),
            (r"\blet\s+", "let"),
            (r"\bclass\s+", "class"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]
        for pattern, label in forbidden:
            self.assertIsNone(
                re.search(pattern, stripped),
                "Sintaxis ES6+ prohibida en app.js: {}".format(label),
            )

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [node_bin, "--check", str(app_js_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_web_pos_styles_has_no_flex_gap_for_chrome_70(self):
        styles = (WEB_POS_DIR / "styles.css").read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", styles, flags=re.DOTALL)
        self.assertIsNone(
            re.search(r"(?:^|[;{\s])(?:row-|column-)?gap\s*:", stripped, re.IGNORECASE),
            "styles.css no debe usar gap: (incompatible con Flexbox en Chrome 70).",
        )

    def test_server_ts_and_vite_config_block_secrets(self):
        vite_cfg = (REPO_ROOT / "vite.config.ts").read_text(encoding="utf-8")
        self.assertIn("deny", vite_cfg)
        self.assertIn("deliverables", vite_cfg)

        server_ts = (REPO_ROOT / "server.ts").read_text(encoding="utf-8")
        self.assertIn("PUBLIC_SOURCES", server_ts)
        raw_patterns = re.findall(r"/\^([^\n]+)/,", server_ts)
        self.assertGreaterEqual(len(raw_patterns), 5)
        compiled = [re.compile("^" + p) for p in raw_patterns]

        forbidden_paths = [
            "server/.env",
            "server/data/.jwt_secret",
            "server/data/nequipos.db",
            "server/data/nequipos.db-wal",
            "android_app/release.keystore",
            "android_app/app/build/app.apk",
            ".codegraph/index.db",
        ]
        for secret in forbidden_paths:
            self.assertFalse(
                any(rx.search(secret) for rx in compiled),
                "PUBLIC_SOURCES en server.ts NO debe exponer {}".format(secret),
            )

        allowed_paths = [
            "server/app/main.py",
            "client_win7/web_pos/vendor/bulma.min.css",
            "client_win7/web_pos/vendor/socket.io.min.js",
            "android_app/app/src/main/java/com/nequipos/agent/ui/ConfigActivity.kt",
        ]
        for pub in allowed_paths:
            self.assertTrue(
                any(rx.search(pub) for rx in compiled),
                "PUBLIC_SOURCES debería permitir {}".format(pub),
            )


if __name__ == "__main__":
    unittest.main()
