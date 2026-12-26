# -*- coding: utf-8 -*-
"""
Registro de inicio automático en Windows para el Agente Cliente POS (Python 3.8 compatible).
Usa HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run sin requerir permisos de Administrador.
"""
import os
import sys

RUN_REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "NequiPayPOS_Client"


def is_windows_platform():
    return sys.platform == "win32"


def build_client_startup_command():
    if getattr(sys, "frozen", False):
        exe_path = os.path.abspath(sys.executable)
        return '"{0}"'.format(exe_path)

    python_exe = os.path.abspath(sys.executable)
    pythonw_exe = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
    runner = pythonw_exe if os.path.exists(pythonw_exe) else python_exe
    agent_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_tray.py")
    return '"{0}" "{1}"'.format(runner, agent_script)


def get_client_autostart_status():
    """Retorna (habilitado, comando_registrado)."""
    if not is_windows_platform():
        return False, None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REGISTRY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
            cmd = str(value or "").strip()
            if not cmd:
                return False, None
            return True, cmd
    except FileNotFoundError:
        return False, None
    except OSError:
        return False, None


def set_client_autostart_enabled(enabled):
    if not is_windows_platform():
        return False, "El inicio automático con Windows solo está disponible en Windows."
    try:
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            RUN_REGISTRY_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                cmd = build_client_startup_command()
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                return True, "Inicio automático con Windows activado."
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass
            return True, "Inicio automático con Windows desactivado."
    except OSError as exc:
        return False, "No se pudo modificar el registro de Windows: {0}".format(exc)
