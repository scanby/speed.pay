from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional, Tuple

RUN_REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "NequiPayPOS_Server"


def is_windows_platform() -> bool:
    return sys.platform == "win32"


def build_startup_command(start_minimized: bool = False) -> str:
    extra_flag = " --minimized" if start_minimized else ""
    if getattr(sys, "frozen", False):
        exe_path = str(Path(sys.executable).resolve())
        return f'"{exe_path}"{extra_flag}'

    python_exe = Path(sys.executable).resolve()
    pythonw = python_exe.with_name("pythonw.exe")
    runner = str(pythonw if pythonw.exists() else python_exe)
    main_script = str(Path(__file__).resolve().parent.parent / "main.py")
    return f'"{runner}" "{main_script}"{extra_flag}'


def get_autostart_status() -> Tuple[bool, Optional[str], bool]:
    """Retorna (habilitado, comando_registrado, inicia_minimizado)."""
    if not is_windows_platform():
        return False, None, False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REGISTRY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
            cmd = str(value or "").strip()
            if not cmd:
                return False, None, False
            return True, cmd, "--minimized" in cmd
    except FileNotFoundError:
        return False, None, False
    except OSError:
        return False, None, False


def set_autostart_enabled(enabled: bool, start_minimized: bool = False) -> Tuple[bool, str]:
    if not is_windows_platform():
        return False, "El arranque automático con el sistema solo está disponible en Windows."

    try:
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            RUN_REGISTRY_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                cmd = build_startup_command(start_minimized=start_minimized)
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                mode_label = "minimizado en bandeja" if start_minimized else "con ventana visible"
                return True, f"Inicio automático activado ({mode_label})."
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass
            return True, "Inicio automático con Windows desactivado."
    except OSError as exc:
        return False, f"No se pudo modificar el registro de Windows: {exc}"
