# -*- coding: utf-8 -*-
import ast
import json
import os
import sys
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Las dependencias del icono y Socket.IO no están disponibles en todos los hosts de pruebas.
pystray_stub = mock.MagicMock()
sys.modules.setdefault("pystray", pystray_stub)
socketio_stub = mock.MagicMock()
sys.modules.setdefault("socketio", socketio_stub)
try:
    import PIL  # noqa: F401
except ImportError:
    pil_stub = mock.MagicMock()
    sys.modules.setdefault("PIL", pil_stub)
    sys.modules.setdefault("PIL.Image", pil_stub.Image)
    sys.modules.setdefault("PIL.ImageDraw", pil_stub.ImageDraw)

import client_autostart
import agent_tray
import client_config


class TrayAndConfigTests(unittest.TestCase):
    def test_old_config_is_merged_with_new_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as file_obj:
                json.dump({"server_ip": "10.0.0.2", "server_port": 8000}, file_obj)
            with mock.patch.object(client_config, "CONFIG_DIR", tmp), mock.patch.object(client_config, "CONFIG_PATH", path):
                config = client_config.load_client_config()
            self.assertEqual(config["pos_code"], "")
            self.assertTrue(config["audio_enabled"])
            self.assertFalse(config["start_with_windows"])
            self.assertFalse(config["auto_login_kiosk"])
            self.assertEqual(config["server_ip"], "10.0.0.2")

    def test_verify_pos_connection_prefers_app_version(self):
        response = mock.Mock(status_code=200)
        response.json.return_value = {"ok": True, "app_version": "1.0.0"}
        with mock.patch.object(client_config.requests, "get", return_value=response) as get:
            ok, text = client_config.verify_pos_connection({"server_ip": "10.0.0.5", "server_port": 8000, "pos_code": "XYZ"})
        self.assertTrue(ok)
        self.assertIn("v1.0.0", text)
        self.assertEqual(get.call_args.kwargs["headers"], {"X-Pos-Code": "XYZ"})

    def test_verify_pos_connection_200_sends_code_header(self):
        response = mock.Mock(status_code=200)
        response.json.return_value = {"version": "2.4.1"}
        with mock.patch.object(client_config.requests, "get", return_value=response) as get:
            ok, text = client_config.verify_pos_connection({"server_ip": "10.0.0.5", "server_port": 8000, "pos_code": "ABC"})
        self.assertTrue(ok)
        self.assertIn("v2.4.1", text)
        self.assertEqual(get.call_args.kwargs["headers"], {"X-Pos-Code": "ABC"})
        self.assertNotIn("ABC", get.call_args.args[0])

    def test_verify_pos_connection_401_and_network_error(self):
        with mock.patch.object(client_config.requests, "get", return_value=mock.Mock(status_code=401)):
            ok, text = client_config.verify_pos_connection({"server_ip": "host", "server_port": 8000, "pos_code": "bad"})
        self.assertFalse(ok)
        self.assertEqual(text, "El servidor responde, pero el código de caja no coincide.")
        with mock.patch.object(client_config.requests, "get", side_effect=client_config.requests.ConnectionError("offline")):
            ok, text = client_config.verify_pos_connection({"server_ip": "host", "server_port": 8000, "pos_code": ""})
        self.assertFalse(ok)
        self.assertIn("error de red", text)

    def make_agent(self, config=None):
        agent = agent_tray.PosTrayAgent.__new__(agent_tray.PosTrayAgent)
        agent.config = config or {"audio_enabled": True, "audio_volume": 100}
        agent.server_url = "http://localhost:8000"
        agent.audio_queue = __import__("queue").Queue(maxsize=32)
        agent.announced_tx_ids = OrderedDict()
        agent.audio_cache_dir = tempfile.mkdtemp()
        agent.http_session = mock.Mock()
        return agent

    def test_fifo_queue_order(self):
        agent = self.make_agent()
        agent.audio_queue.put_nowait(("first", 1))
        agent.audio_queue.put_nowait(("second", 2))
        self.assertEqual(agent.audio_queue.get_nowait()[0], "first")
        self.assertEqual(agent.audio_queue.get_nowait()[0], "second")

    def test_audio_cache_avoids_second_http_get(self):
        agent = self.make_agent()
        response = mock.Mock(content=b"audio-bytes")
        agent.http_session.get.return_value = response
        url = "http://localhost:8000/static/audio/sign/tts_abc123_salome.mp3"
        first = agent._get_cached_audio(url)
        second = agent._get_cached_audio(url)
        self.assertEqual(first, second)
        self.assertTrue(os.path.isfile(first))
        agent.http_session.get.assert_called_once_with(url, timeout=6)

    def test_audio_cache_lru_removes_oldest_entry_over_limit(self):
        agent = self.make_agent()
        paths = []
        for index in range(201):
            path = os.path.join(agent.audio_cache_dir, "audio{0}.mp3".format(index))
            with open(path, "wb") as cache_file:
                cache_file.write(b"x")
            os.utime(path, (index + 10, index + 10))
            paths.append(path)
        agent._trim_audio_cache()
        self.assertFalse(os.path.exists(paths[0]))
        self.assertTrue(os.path.exists(paths[1]))
        self.assertTrue(os.path.exists(paths[-1]))

    def test_new_deposit_and_ready_are_deduplicated(self):
        agent = self.make_agent()
        # Contrato real del servidor: usa "id" (entero > 0), nunca "tx_id"
        payload = {"id": 42, "audio_url": "/static/audio/sig/file.mp3"}
        agent._handle_deposit_event(payload, is_ready=False)
        agent._handle_deposit_event(payload, is_ready=True)
        self.assertEqual(agent.audio_queue.qsize(), 1)
        self.assertIn("42", agent.announced_tx_ids)

        # Avisos de prueba (id=0) no se deduplican: se pueden probar varias veces seguidas
        test_payload = {"id": 0, "is_test": True, "audio_url": "/static/audio/sig/test.mp3"}
        agent._handle_deposit_event(test_payload, is_ready=False)
        agent._handle_deposit_event(test_payload, is_ready=False)
        self.assertEqual(agent.audio_queue.qsize(), 3)

    def test_audio_disabled_and_payload_tts_disabled_are_respected(self):
        payload = {"tx_id": "tx-2", "audio_url": "/static/audio/sig/file.mp3"}
        agent = self.make_agent({"audio_enabled": False})
        agent._handle_deposit_event(payload, False)
        self.assertEqual(agent.audio_queue.qsize(), 0)
        agent.config["audio_enabled"] = True
        agent._handle_deposit_event(dict(payload, tts_enabled=False), False)
        self.assertEqual(agent.audio_queue.qsize(), 0)

    def test_kiosk_url_selects_agent_audio(self):
        agent = self.make_agent({"audio_enabled": True, "kiosk_mode": False})
        agent.server_url = "http://localhost:8000"
        with mock.patch.object(agent_tray.webbrowser, "open") as open_browser:
            agent.open_pos_kiosk()
        self.assertEqual(open_browser.call_args.args[0], "http://localhost:8000/pos/?audio=agente")

    def test_kiosk_url_autologin_uses_fragment_only(self):
        agent = self.make_agent({
            "audio_enabled": True,
            "kiosk_mode": False,
            "auto_login_kiosk": True,
            "pos_code": "ABCD-1234",
        })
        agent.server_url = "http://localhost:8000"
        with mock.patch.object(agent_tray.webbrowser, "open") as open_browser:
            agent.open_pos_kiosk()
        url = open_browser.call_args.args[0]
        self.assertEqual(url, "http://localhost:8000/pos/?audio=agente#autologin=ABCD-1234")
        self.assertNotIn("?pos_code=", url)

        agent.config["audio_enabled"] = False
        with mock.patch.object(agent_tray.webbrowser, "open") as open_browser:
            agent.open_pos_kiosk()
        self.assertEqual(open_browser.call_args.args[0], "http://localhost:8000/pos/#autologin=ABCD-1234")

        agent.config["auto_login_kiosk"] = False
        agent.config["audio_enabled"] = True
        with mock.patch.object(agent_tray.webbrowser, "open") as open_browser:
            agent.open_pos_kiosk()
        self.assertNotIn("#autologin=", open_browser.call_args.args[0])

    def test_client_autostart_non_windows(self):
        with mock.patch.object(client_autostart.sys, "platform", "linux"):
            self.assertEqual(client_autostart.get_client_autostart_status(), (False, None))
            ok, msg = client_autostart.set_client_autostart_enabled(True)
            self.assertFalse(ok)
            self.assertIn("Windows", msg)

    def test_client_autostart_windows_registry_enable_query_disable(self):
        store = {}

        class FakeKey(object):
            def __enter__(self):
                return self

            def __exit__(self, _exc_type, _exc, _tb):
                return False

        fake_winreg = mock.Mock()
        fake_winreg.HKEY_CURRENT_USER = 1
        fake_winreg.KEY_READ = 2
        fake_winreg.KEY_SET_VALUE = 4
        fake_winreg.REG_SZ = 1
        fake_winreg.OpenKey.return_value = FakeKey()
        fake_winreg.CreateKeyEx.return_value = FakeKey()

        def set_value(_key, name, _res, _type, value):
            store[name] = value

        def query_value(_key, name):
            if name not in store:
                raise FileNotFoundError(name)
            return store[name], 1

        def delete_value(_key, name):
            if name not in store:
                raise FileNotFoundError(name)
            del store[name]

        fake_winreg.SetValueEx.side_effect = set_value
        fake_winreg.QueryValueEx.side_effect = query_value
        fake_winreg.DeleteValue.side_effect = delete_value

        with mock.patch.object(client_autostart.sys, "platform", "win32"), mock.patch.dict(
            sys.modules, {"winreg": fake_winreg}
        ):
            self.assertEqual(client_autostart.get_client_autostart_status(), (False, None))
            ok, _ = client_autostart.set_client_autostart_enabled(True)
            self.assertTrue(ok)
            enabled, cmd = client_autostart.get_client_autostart_status()
            self.assertTrue(enabled)
            self.assertIn("agent_tray.py", cmd)

            with mock.patch.object(client_autostart.sys, "frozen", True, create=True), mock.patch.object(
                client_autostart.sys, "executable", "/opt/NequiPayPOS_Client_Win7.exe"
            ):
                frozen_cmd = client_autostart.build_client_startup_command()
                self.assertTrue(frozen_cmd.endswith('NequiPayPOS_Client_Win7.exe"'))

            ok, _ = client_autostart.set_client_autostart_enabled(False)
            self.assertTrue(ok)
            self.assertEqual(client_autostart.get_client_autostart_status(), (False, None))

            # Borrar cuando ya no existe no debe fallar
            ok, _ = client_autostart.set_client_autostart_enabled(False)
            self.assertTrue(ok)

            # Error OSError se captura limpiamente
            fake_winreg.CreateKeyEx.side_effect = OSError("access denied")
            ok, msg = client_autostart.set_client_autostart_enabled(True)
            self.assertFalse(ok)
            self.assertIn("registro", msg)

    def test_all_python_sources_parse_as_python_38(self):
        for path in ROOT.rglob("*.py"):
            with self.subTest(path=str(path.relative_to(ROOT))):
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 8))


if __name__ == "__main__":
    unittest.main()
