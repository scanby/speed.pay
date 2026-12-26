from __future__ import annotations

import io
import json
import os
import threading
import tkinter as tk
import webbrowser
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Callable, Optional

import qrcode

try:
    from PIL import Image, ImageDraw, ImageTk
except Exception:  # pragma: no cover
    Image = None
    ImageDraw = None
    ImageTk = None

try:
    import pystray
except Exception:  # pragma: no cover
    pystray = None

from app.domain.entities import AuditLog, ServerSettings, User, UserRole
from app.domain.services import parse_confirmed_channels
from app.infrastructure.config import (
    detect_all_lan_ips,
    detect_lan_ip,
    gui_log_buffer,
    logger,
    settings,
)
from app.infrastructure.database import SessionLocal
from app.infrastructure.device_registry import device_registry
from app.infrastructure.email_listener import EmailImapService, email_runtime_tracker
from app.infrastructure.repositories_impl import (
    SqlAlchemyAuditRepository,
    SqlAlchemyConfigRepository,
    SqlAlchemyTransactionRepository,
    SqlAlchemyUserRepository,
)
from app.infrastructure.security import derive_pos_client_code, hash_password
from app.infrastructure.socketio_manager import socket_manager
from app.infrastructure.updater_service import get_installed_version
from app.infrastructure.windows_autostart import (
    get_autostart_status,
    is_windows_platform,
    set_autostart_enabled,
)


def _format_cop(amount: Decimal) -> str:
    val = int(round(float(amount)))
    return f"${val:,}".replace(",", ".")


def _format_local_time(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_tz = datetime.now().astimezone().tzinfo
    return dt.astimezone(local_tz).strftime("%I:%M:%S %p")


class ServerControlGui:
    """Interfaz gráfica nativa (Tkinter + Bandeja) del Servidor Central NequiPay POS."""

    def __init__(
        self,
        server_status: Callable[[], tuple[str, str]],
        listening_port: int,
        start_minimized: bool = False,
        on_shutdown: Optional[Callable[[], None]] = None,
    ) -> None:
        self._server_status = server_status
        self._listening_port = listening_port
        self._start_minimized = start_minimized
        self._on_shutdown = on_shutdown
        self._tray_icon: Any = None
        self._qr_photo: Any = None
        self._last_qr_payload: str = ""
        self._token_visible = False
        self._raw_api_token = ""
        self._closing = False

        self.root = tk.Tk()
        version = get_installed_version()
        self.root.title(f"NequiPay POS — Centro de Control del Servidor (v{version})")
        self.root.geometry("980x680")
        self.root.minsize(880, 600)
        self.root.configure(bg="#F8FAFC")

        self._setup_styles()
        self._build_ui(version)
        self.root.protocol("WM_DELETE_WINDOW", self._handle_window_close)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background="#F8FAFC", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 8), font=("Segoe UI", 9, "bold"))
        style.configure("Treeview", rowheight=26, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))

    def _build_ui(self, version: str) -> None:
        # Encabezado superior
        header = tk.Frame(self.root, bg="#0F172A", padx=18, pady=12)
        header.pack(fill="x")

        title_col = tk.Frame(header, bg="#0F172A")
        title_col.pack(side="left")
        tk.Label(
            title_col,
            text=f"NequiPay POS Central · v{version}",
            font=("Segoe UI", 14, "bold"),
            fg="#FFFFFF",
            bg="#0F172A",
        ).pack(anchor="w")
        tk.Label(
            title_col,
            text="Servidor LAN de Notificaciones Nequi, Audio TTS y Auditoría SQLite WAL",
            font=("Segoe UI", 9),
            fg="#94A3B8",
            bg="#0F172A",
        ).pack(anchor="w")

        badges_col = tk.Frame(header, bg="#0F172A")
        badges_col.pack(side="right")

        self.server_badge = tk.Label(
            badges_col,
            text="● Iniciando servidor...",
            font=("Segoe UI", 9, "bold"),
            bg="#ECFDF5",
            fg="#15803D",
            padx=10,
            pady=4,
        )
        self.server_badge.pack(anchor="e", pady=(0, 4))

        self.android_badge = tk.Label(
            badges_col,
            text="● Verificando App Android...",
            font=("Segoe UI", 9, "bold"),
            bg="#FEF2F2",
            fg="#B91C1C",
            padx=10,
            pady=4,
        )
        self.android_badge.pack(anchor="e")

        # Notebook principal
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(12, 6))

        self.tab_network = tk.Frame(self.notebook, bg="#F8FAFC")
        self.tab_users = tk.Frame(self.notebook, bg="#F8FAFC")
        self.tab_email = tk.Frame(self.notebook, bg="#F8FAFC")
        self.tab_logs = tk.Frame(self.notebook, bg="#F8FAFC")

        self.notebook.add(self.tab_network, text="Red, Enlace y Arranque")
        self.notebook.add(self.tab_users, text="Gestión de Usuarios")
        self.notebook.add(self.tab_email, text="Correo IMAP (Respaldo)")
        self.notebook.add(self.tab_logs, text="Pagos de Hoy y Registro")

        self._build_network_tab()
        self._build_users_tab()
        self._build_email_tab()
        self._build_logs_tab()

        # Barra inferior
        footer = tk.Frame(self.root, bg="#F8FAFC", padx=14, pady=8)
        footer.pack(fill="x")

        self.footer_info = tk.Label(
            footer,
            text="Modo servidor activo en segundo plano.",
            font=("Segoe UI", 8),
            fg="#64748B",
            bg="#F8FAFC",
        )
        self.footer_info.pack(side="left")

        tk.Button(
            footer,
            text="Detener y Salir",
            command=self._confirm_full_exit,
            bg="#DC2626",
            fg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="right", padx=(6, 0))

        tk.Button(
            footer,
            text="Minimizar a Bandeja" if pystray is not None else "Minimizar Ventana",
            command=self._minimize_to_tray_or_taskbar,
            bg="#E2E8F0",
            fg="#0F172A",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="right")

    def _build_network_tab(self) -> None:
        container = tk.Frame(self.tab_network, bg="#F8FAFC", padx=10, pady=10)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=3)
        container.columnconfigure(1, weight=2)
        container.rowconfigure(1, weight=1)

        # Tarjeta izquierda: Dirección IP y enlace
        net_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=16, pady=14)
        net_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 8))

        tk.Label(
            net_card,
            text="Dirección IP para Enlazar Dispositivos",
            font=("Segoe UI", 11, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w")
        tk.Label(
            net_card,
            text="Ingresa esta IP en las cajas Windows y en la App Android (o escanea el QR).",
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#64748B",
        ).pack(anchor="w", pady=(0, 10))

        ip_box = tk.Frame(net_card, bg="#F1F5F9", padx=12, pady=10)
        ip_box.pack(fill="x", pady=(0, 8))

        self.lan_ip_var = tk.StringVar(value=detect_lan_ip())
        tk.Label(
            ip_box,
            text="IP LAN Principal:",
            font=("Segoe UI", 8, "bold"),
            bg="#F1F5F9",
            fg="#475569",
        ).pack(anchor="w")
        ip_row = tk.Frame(ip_box, bg="#F1F5F9")
        ip_row.pack(fill="x", pady=(2, 0))
        tk.Label(
            ip_row,
            textvariable=self.lan_ip_var,
            font=("Consolas", 18, "bold"),
            bg="#F1F5F9",
            fg="#0F172A",
        ).pack(side="left")

        self.port_label_var = tk.StringVar(value=f"Puerto: {settings.SERVER_PORT}")
        tk.Label(
            ip_row,
            textvariable=self.port_label_var,
            font=("Consolas", 11, "bold"),
            bg="#F1F5F9",
            fg="#DA0081",
            padx=12,
        ).pack(side="left")

        tk.Button(
            ip_row,
            text="Copiar IP",
            command=lambda: self._copy_to_clipboard(self.lan_ip_var.get(), "Dirección IP copiada"),
            bg="#0F172A",
            fg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="right")

        self.all_ips_var = tk.StringVar(value="")
        tk.Label(
            net_card,
            textvariable=self.all_ips_var,
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#475569",
        ).pack(anchor="w", pady=(0, 8))

        # URL Web POS
        url_row = tk.Frame(net_card, bg="#FFFFFF")
        url_row.pack(fill="x", pady=3)
        tk.Label(url_row, text="Monitor Web POS:", font=("Segoe UI", 9, "bold"), bg="#FFFFFF", fg="#0F172A").pack(
            side="left"
        )
        self.pos_url_var = tk.StringVar(value=f"http://{detect_lan_ip()}:{settings.SERVER_PORT}/pos/")
        tk.Label(url_row, textvariable=self.pos_url_var, font=("Consolas", 9), bg="#FFFFFF", fg="#2563EB").pack(
            side="left", padx=8
        )

        url_btns = tk.Frame(net_card, bg="#FFFFFF")
        url_btns.pack(fill="x", pady=(2, 10))
        tk.Button(
            url_btns,
            text="Abrir Monitor Web",
            command=lambda: webbrowser.open(self.pos_url_var.get()),
            bg="#DA0081",
            fg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            url_btns,
            text="Copiar URL POS",
            command=lambda: self._copy_to_clipboard(self.pos_url_var.get(), "URL POS copiada"),
            bg="#E2E8F0",
            fg="#0F172A",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="left")

        # Token API Android
        token_row = tk.Frame(net_card, bg="#FFFFFF")
        token_row.pack(fill="x", pady=(4, 2))
        tk.Label(token_row, text="Token API Android:", font=("Segoe UI", 9, "bold"), bg="#FFFFFF", fg="#0F172A").pack(
            side="left"
        )
        self.token_display_var = tk.StringVar(value="••••••••")
        tk.Label(token_row, textvariable=self.token_display_var, font=("Consolas", 9), bg="#FFFFFF", fg="#334155").pack(
            side="left", padx=8
        )
        tk.Button(
            token_row,
            text="Mostrar/Ocultar",
            command=self._toggle_token_visibility,
            bg="#F1F5F9",
            fg="#0F172A",
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
            relief="flat",
        ).pack(side="right", padx=(4, 0))
        tk.Button(
            token_row,
            text="Copiar Token",
            command=lambda: self._copy_to_clipboard(self._raw_api_token, "Token API copiado"),
            bg="#F1F5F9",
            fg="#0F172A",
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
            relief="flat",
        ).pack(side="right")

        code_row = tk.Frame(net_card, bg="#FFFFFF")
        code_row.pack(fill="x", pady=(6, 0))
        tk.Label(code_row, text="Código de caja:", font=("Segoe UI", 9, "bold"), bg="#FFFFFF", fg="#0F172A").pack(side="left")
        self.pos_code_var = tk.StringVar(value="")
        tk.Entry(
            code_row, textvariable=self.pos_code_var, state="readonly", width=24, font=("Consolas", 9), relief="flat"
        ).pack(side="left", padx=8)

        # Sección Arranque Automático con Windows
        tk.Frame(net_card, bg="#E2E8F0", height=1).pack(fill="x", pady=10)
        tk.Label(
            net_card,
            text="Arranque Automático con el Sistema Operativo",
            font=("Segoe UI", 10, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w")

        enabled_now, _, min_now = get_autostart_status()
        self.autostart_var = tk.BooleanVar(value=enabled_now)
        self.autostart_min_var = tk.BooleanVar(value=min_now)

        tk.Checkbutton(
            net_card,
            text="Ejecutar servidor automáticamente al iniciar Windows",
            variable=self.autostart_var,
            command=self._apply_autostart_setting,
            bg="#FFFFFF",
            fg="#0F172A",
            font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(4, 0))

        tk.Checkbutton(
            net_card,
            text="Iniciar minimizado en la bandeja del sistema al arrancar",
            variable=self.autostart_min_var,
            command=self._apply_autostart_setting,
            bg="#FFFFFF",
            fg="#475569",
            font=("Segoe UI", 8),
        ).pack(anchor="w", padx=(18, 0))

        self.autostart_status_var = tk.StringVar(value="")
        tk.Label(
            net_card,
            textvariable=self.autostart_status_var,
            font=("Segoe UI", 8, "bold"),
            bg="#FFFFFF",
            fg="#15803D" if enabled_now else "#64748B",
        ).pack(anchor="w", pady=(4, 0))
        self._refresh_autostart_label()

        # Tarjeta derecha: QR de Vinculación
        qr_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=16, pady=14)
        qr_card.grid(row=0, column=1, sticky="nsew", pady=(0, 8))

        tk.Label(
            qr_card,
            text="QR de Vinculación Android",
            font=("Segoe UI", 11, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w")
        tk.Label(
            qr_card,
            text="Escanea desde 'Escanear QR del Servidor' en la app Android.",
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#64748B",
            wraplength=290,
            justify="left",
        ).pack(anchor="w", pady=(0, 8))

        self.qr_label = tk.Label(qr_card, bg="#FFFFFF", text="Generando QR...")
        self.qr_label.pack(expand=True, pady=4)

        # Panel inferior: Dispositivos Enlazados y Estado de Escucha
        devices_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=16, pady=12)
        devices_card.grid(row=1, column=0, columnspan=2, sticky="nsew")

        dev_hdr = tk.Frame(devices_card, bg="#FFFFFF")
        dev_hdr.pack(fill="x", pady=(0, 6))
        tk.Label(
            dev_hdr,
            text="Estado de Enlace y Escucha de Dispositivos",
            font=("Segoe UI", 10, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(side="left")

        self.pos_clients_summary_var = tk.StringVar(value="Terminales POS conectadas: 0")
        tk.Label(
            dev_hdr,
            textvariable=self.pos_clients_summary_var,
            font=("Segoe UI", 9, "bold"),
            bg="#F1F5F9",
            fg="#334155",
            padx=8,
            pady=2,
        ).pack(side="right")

        self.overall_android_label = tk.Label(
            devices_card,
            text="Esperando latido de la App Android...",
            font=("Segoe UI", 9, "bold"),
            bg="#FEF2F2",
            fg="#B91C1C",
            anchor="w",
            padx=10,
            pady=6,
        )
        self.overall_android_label.pack(fill="x", pady=(0, 8))

        cols = ("alias", "model", "ip", "status", "battery", "queue", "last_seen")
        self.devices_tree = ttk.Treeview(devices_card, columns=cols, show="headings", height=5)
        self.devices_tree.heading("alias", text="Cuenta / Alias")
        self.devices_tree.heading("model", text="Teléfono")
        self.devices_tree.heading("ip", text="IP LAN")
        self.devices_tree.heading("status", text="Estado de Escucha Nequi")
        self.devices_tree.heading("battery", text="Batería")
        self.devices_tree.heading("queue", text="Cola")
        self.devices_tree.heading("last_seen", text="Último Latido")

        self.devices_tree.column("alias", width=120)
        self.devices_tree.column("model", width=150)
        self.devices_tree.column("ip", width=110)
        self.devices_tree.column("status", width=230)
        self.devices_tree.column("battery", width=85, anchor="center")
        self.devices_tree.column("queue", width=55, anchor="center")
        self.devices_tree.column("last_seen", width=95, anchor="center")
        self.devices_tree.pack(fill="both", expand=True)

    def _build_users_tab(self) -> None:
        container = tk.Frame(self.tab_users, bg="#F8FAFC", padx=10, pady=10)
        container.pack(fill="both", expand=True)

        list_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=14, pady=12)
        list_card.pack(fill="both", expand=True, pady=(0, 10))

        hdr = tk.Frame(list_card, bg="#FFFFFF")
        hdr.pack(fill="x", pady=(0, 8))
        tk.Label(
            hdr,
            text="Usuarios del Sistema (Administradores y Cajeros)",
            font=("Segoe UI", 11, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(side="left")
        tk.Button(
            hdr,
            text="Actualizar Lista",
            command=self._refresh_users_table,
            bg="#E2E8F0",
            fg="#0F172A",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="right")

        cols = ("id", "username", "full_name", "role", "status", "created")
        self.users_tree = ttk.Treeview(list_card, columns=cols, show="headings", height=8)
        self.users_tree.heading("id", text="ID")
        self.users_tree.heading("username", text="Usuario")
        self.users_tree.heading("full_name", text="Nombre Completo")
        self.users_tree.heading("role", text="Rol")
        self.users_tree.heading("status", text="Estado")
        self.users_tree.heading("created", text="Creado")

        self.users_tree.column("id", width=45, anchor="center")
        self.users_tree.column("username", width=140)
        self.users_tree.column("full_name", width=220)
        self.users_tree.column("role", width=90, anchor="center")
        self.users_tree.column("status", width=100, anchor="center")
        self.users_tree.column("created", width=160, anchor="center")
        self.users_tree.pack(fill="both", expand=True)

        actions_row = tk.Frame(list_card, bg="#FFFFFF")
        actions_row.pack(fill="x", pady=(8, 0))
        tk.Button(
            actions_row,
            text="Activar / Desactivar Seleccionado",
            command=self._toggle_selected_user,
            bg="#0F172A",
            fg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
            padx=12,
            pady=5,
            relief="flat",
        ).pack(side="left", padx=(0, 8))
        tk.Button(
            actions_row,
            text="Cambiar / Restablecer Contraseña",
            command=self._open_reset_password_dialog,
            bg="#DA0081",
            fg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
            padx=12,
            pady=5,
            relief="flat",
        ).pack(side="left")

        # Formulario Crear Usuario
        create_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=14, pady=12)
        create_card.pack(fill="x")

        tk.Label(
            create_card,
            text="Crear Nuevo Usuario",
            font=("Segoe UI", 10, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w", pady=(0, 8))

        form_row = tk.Frame(create_card, bg="#FFFFFF")
        form_row.pack(fill="x")

        self.new_user_var = tk.StringVar()
        self.new_name_var = tk.StringVar()
        self.new_pass_var = tk.StringVar()
        self.new_role_var = tk.StringVar(value="CAJERO")

        tk.Label(form_row, text="Usuario:", bg="#FFFFFF", font=("Segoe UI", 8, "bold")).grid(row=0, column=0, sticky="w")
        tk.Entry(form_row, textvariable=self.new_user_var, width=18).grid(row=1, column=0, padx=(0, 8), pady=2)

        tk.Label(form_row, text="Nombre Completo:", bg="#FFFFFF", font=("Segoe UI", 8, "bold")).grid(
            row=0, column=1, sticky="w"
        )
        tk.Entry(form_row, textvariable=self.new_name_var, width=26).grid(row=1, column=1, padx=(0, 8), pady=2)

        tk.Label(form_row, text="Contraseña (mín. 6):", bg="#FFFFFF", font=("Segoe UI", 8, "bold")).grid(
            row=0, column=2, sticky="w"
        )
        tk.Entry(form_row, textvariable=self.new_pass_var, show="*", width=18).grid(
            row=1, column=2, padx=(0, 8), pady=2
        )

        tk.Label(form_row, text="Rol:", bg="#FFFFFF", font=("Segoe UI", 8, "bold")).grid(row=0, column=3, sticky="w")
        role_combo = ttk.Combobox(
            form_row,
            textvariable=self.new_role_var,
            values=["CAJERO", "ADMIN"],
            state="readonly",
            width=12,
        )
        role_combo.grid(row=1, column=3, padx=(0, 10), pady=2)

        tk.Button(
            form_row,
            text="Crear Usuario",
            command=self._create_user_from_gui,
            bg="#16A34A",
            fg="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=4,
            relief="flat",
        ).grid(row=1, column=4, pady=2)

        self.user_feedback_var = tk.StringVar(value="")
        tk.Label(
            create_card,
            textvariable=self.user_feedback_var,
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#334155",
        ).pack(anchor="w", pady=(6, 0))

    def _build_logs_tab(self) -> None:
        container = tk.Frame(self.tab_logs, bg="#F8FAFC", padx=10, pady=10)
        container.pack(fill="both", expand=True)

        top_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=14, pady=10)
        top_card.pack(fill="both", expand=False, pady=(0, 10))

        hdr = tk.Frame(top_card, bg="#FFFFFF")
        hdr.pack(fill="x", pady=(0, 6))
        tk.Label(
            hdr,
            text="Movimientos Recibidos Hoy",
            font=("Segoe UI", 10, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(side="left")

        self.today_kpi_var = tk.StringVar(value="Hoy: 0 pagos · Total: $0")
        tk.Label(
            hdr,
            textvariable=self.today_kpi_var,
            font=("Segoe UI", 9, "bold"),
            bg="#ECFDF5",
            fg="#15803D",
            padx=10,
            pady=2,
        ).pack(side="right")

        tx_cols = ("time", "alias", "sender", "amount")
        self.tx_tree = ttk.Treeview(top_card, columns=tx_cols, show="headings", height=5)
        self.tx_tree.heading("time", text="Hora Local")
        self.tx_tree.heading("alias", text="Cuenta Nequi")
        self.tx_tree.heading("sender", text="Remitente")
        self.tx_tree.heading("amount", text="Monto COP")
        self.tx_tree.column("time", width=120, anchor="center")
        self.tx_tree.column("alias", width=160)
        self.tx_tree.column("sender", width=260)
        self.tx_tree.column("amount", width=130, anchor="e")
        self.tx_tree.pack(fill="x")

        logs_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=14, pady=10)
        logs_card.pack(fill="both", expand=True)

        log_hdr = tk.Frame(logs_card, bg="#FFFFFF")
        log_hdr.pack(fill="x", pady=(0, 6))
        tk.Label(
            log_hdr,
            text="Registro Técnico del Servidor (Tiempo Real)",
            font=("Segoe UI", 10, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(side="left")
        tk.Button(
            log_hdr,
            text="Copiar Registro",
            command=lambda: self._copy_to_clipboard(self.logs_text.get("1.0", "end"), "Registro copiado"),
            bg="#E2E8F0",
            fg="#0F172A",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=3,
            relief="flat",
        ).pack(side="right")

        self.logs_text = scrolledtext.ScrolledText(
            logs_card,
            height=10,
            font=("Consolas", 8),
            bg="#0F172A",
            fg="#E2E8F0",
            state="disabled",
        )
        self.logs_text.pack(fill="both", expand=True)

    def _copy_to_clipboard(self, value: str, feedback: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.footer_info.config(text=feedback, fg="#15803D")
        except Exception:
            pass

    def _build_email_tab(self) -> None:
        container = tk.Frame(self.tab_email, bg="#F8FAFC", padx=14, pady=12)
        container.pack(fill="both", expand=True)

        card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=16, pady=14)
        card.pack(fill="x", pady=(0, 10))

        tk.Label(
            card,
            text="Canal de Respaldo por Correo Electrónico (IMAP TLS)",
            font=("Segoe UI", 11, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w")
        tk.Label(
            card,
            text=(
                "Opcional: monitorea correos de notificación de Nequi/Nequi Negocios y los correlaciona "
                "sin duplicar pagos ya capturados por Push o SMS. En Gmail/Outlook usa una Contraseña de Aplicación."
            ),
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#64748B",
            wraplength=860,
            justify="left",
        ).pack(anchor="w", pady=(2, 10))

        self.email_enabled_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            card,
            text="Activar lectura automática de correo electrónico (EMAIL_IMAP)",
            variable=self.email_enabled_var,
            bg="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            fg="#0F172A",
        ).pack(anchor="w", pady=(0, 8))

        presets_row = tk.Frame(card, bg="#FFFFFF")
        presets_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            presets_row,
            text="Preajuste rápido:",
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#475569",
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            presets_row,
            text="Gmail (imap.gmail.com)",
            command=lambda: self._apply_email_preset("imap.gmail.com", 993),
            bg="#F1F5F9",
            fg="#0F172A",
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
            relief="flat",
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            presets_row,
            text="Outlook / Office 365",
            command=lambda: self._apply_email_preset("outlook.office365.com", 993),
            bg="#F1F5F9",
            fg="#0F172A",
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
            relief="flat",
        ).pack(side="left")

        grid = tk.Frame(card, bg="#FFFFFF")
        grid.pack(fill="x")
        for c in (1, 3):
            grid.columnconfigure(c, weight=1)

        self.email_host_var = tk.StringVar(value="imap.gmail.com")
        self.email_port_var = tk.StringVar(value="993")
        self.email_folder_var = tk.StringVar(value="INBOX")
        self.email_alias_var = tk.StringVar(value="Caja Principal")
        self.email_poll_var = tk.StringVar(value="25")
        self.email_user_var = tk.StringVar(value="")
        self.email_pass_var = tk.StringVar(value="")

        def _lbl(r: int, c: int, txt: str) -> None:
            tk.Label(grid, text=txt, font=("Segoe UI", 8, "bold"), bg="#FFFFFF", fg="#334155").grid(
                row=r, column=c, sticky="w", padx=(0, 8), pady=5
            )

        _lbl(0, 0, "Servidor IMAP:")
        tk.Entry(grid, textvariable=self.email_host_var).grid(row=0, column=1, sticky="ew", padx=(0, 14), pady=5)
        _lbl(0, 2, "Puerto SSL:")
        tk.Entry(grid, textvariable=self.email_port_var, width=10).grid(row=0, column=3, sticky="w", pady=5)

        _lbl(1, 0, "Correo electrónico:")
        tk.Entry(grid, textvariable=self.email_user_var).grid(row=1, column=1, sticky="ew", padx=(0, 14), pady=5)
        _lbl(1, 2, "Clave de aplicación:")
        tk.Entry(grid, textvariable=self.email_pass_var, show="*").grid(row=1, column=3, sticky="ew", pady=5)

        _lbl(2, 0, "Alias Cuenta Nequi:")
        tk.Entry(grid, textvariable=self.email_alias_var).grid(row=2, column=1, sticky="ew", padx=(0, 14), pady=5)
        _lbl(2, 2, "Carpeta / Intervalo (s):")
        sub_row = tk.Frame(grid, bg="#FFFFFF")
        sub_row.grid(row=2, column=3, sticky="ew", pady=5)
        tk.Entry(sub_row, textvariable=self.email_folder_var, width=14).pack(side="left", padx=(0, 8))
        tk.Entry(sub_row, textvariable=self.email_poll_var, width=6).pack(side="left")

        btn_row = tk.Frame(card, bg="#FFFFFF")
        btn_row.pack(fill="x", pady=(12, 4))
        tk.Button(
            btn_row,
            text="Guardar Configuración IMAP",
            command=self._save_email_settings,
            bg="#DA0081",
            fg="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=5,
            relief="flat",
        ).pack(side="left", padx=(0, 8))
        tk.Button(
            btn_row,
            text="Probar Conexión IMAP",
            command=self._test_email_connection,
            bg="#0F172A",
            fg="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=5,
            relief="flat",
        ).pack(side="left")

        self.email_feedback_var = tk.StringVar(
            value="Deja 'Clave de aplicación' en blanco al editar si ya guardaste una."
        )
        tk.Label(
            card,
            textvariable=self.email_feedback_var,
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#475569",
        ).pack(anchor="w", pady=(4, 0))

        status_card = tk.Frame(container, bg="#FFFFFF", bd=1, relief="solid", padx=16, pady=12)
        status_card.pack(fill="x")
        tk.Label(
            status_card,
            text="Estado del Monitor IMAP en Tiempo Real",
            font=("Segoe UI", 10, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w", pady=(0, 6))
        self.email_status_var = tk.StringVar(value="Canal correo IMAP desactivado (opcional)")
        self.email_stats_var = tk.StringVar(value="Pagos capturados por correo: 0 · Duplicados correlacionados: 0")
        tk.Label(
            status_card,
            textvariable=self.email_status_var,
            font=("Segoe UI", 9, "bold"),
            bg="#FFFFFF",
            fg="#334155",
            wraplength=860,
            justify="left",
        ).pack(anchor="w")
        tk.Label(
            status_card,
            textvariable=self.email_stats_var,
            font=("Segoe UI", 8),
            bg="#FFFFFF",
            fg="#64748B",
        ).pack(anchor="w", pady=(4, 0))

    def _apply_email_preset(self, host: str, port: int) -> None:
        self.email_host_var.set(host)
        self.email_port_var.set(str(port))

    def _load_email_settings_into_form(self) -> None:
        try:
            with SessionLocal() as db:
                cfg = SqlAlchemyConfigRepository(db).get_settings()
            self.email_enabled_var.set(bool(cfg.email_enabled))
            self.email_host_var.set(cfg.email_imap_host)
            self.email_port_var.set(str(cfg.email_imap_port))
            self.email_folder_var.set(cfg.email_folder)
            self.email_alias_var.set(cfg.email_account_alias)
            self.email_poll_var.set(str(cfg.email_poll_seconds))
            self.email_user_var.set(cfg.email_username)
            self.email_pass_var.set("")
            if cfg.email_password:
                self.email_feedback_var.set("Contraseña de aplicación ya guardada (deja vacío para conservarla).")
        except Exception as exc:
            self.email_feedback_var.set(f"Error cargando configuración IMAP: {exc}")

    def _save_email_settings(self) -> None:
        try:
            port = int(self.email_port_var.get().strip() or "993")
            poll_s = max(15, int(self.email_poll_var.get().strip() or "25"))
            host = self.email_host_var.get().strip() or "imap.gmail.com"
            folder = self.email_folder_var.get().strip() or "INBOX"
            alias = self.email_alias_var.get().strip() or "Caja Principal"
            username = self.email_user_var.get().strip()
            entered_pwd = self.email_pass_var.get()
            enabled = bool(self.email_enabled_var.get())

            with SessionLocal() as db:
                repo = SqlAlchemyConfigRepository(db)
                current = repo.get_settings()
                pwd_to_store = entered_pwd if entered_pwd != "" else current.email_password
                reset_cursor = host != current.email_imap_host or username != current.email_username or folder != current.email_folder
                repo.save_settings(
                    replace(
                        current,
                        email_enabled=enabled,
                        email_imap_host=host,
                        email_imap_port=port,
                        email_username=username,
                        email_password=pwd_to_store,
                        email_account_alias=alias,
                        email_poll_seconds=poll_s,
                        email_folder=folder,
                        email_last_uid=0 if reset_cursor else current.email_last_uid,
                    )
                )
                SqlAlchemyAuditRepository(db).record(
                    AuditLog(
                        id=None,
                        actor_username="SERVER_GUI",
                        action="GUI_UPDATE_EMAIL_CONFIG",
                        details=f"Enabled={enabled} Host={host}:{port} User={username}",
                        ip_address="127.0.0.1",
                    )
                )
            self.email_pass_var.set("")
            if enabled:
                email_runtime_tracker.set_status("active", f"Activado: esperando lectura de {username} ({folder})")
                self.email_feedback_var.set("Configuración IMAP guardada y canal activado.")
            else:
                email_runtime_tracker.set_status("disabled", "Canal correo IMAP desactivado (opcional)")
                self.email_feedback_var.set("Configuración IMAP guardada (canal desactivado).")
        except Exception as exc:
            self.email_feedback_var.set(f"Error guardando IMAP: {exc}")

    def _test_email_connection(self) -> None:
        host = self.email_host_var.get().strip() or "imap.gmail.com"
        folder = self.email_folder_var.get().strip() or "INBOX"
        username = self.email_user_var.get().strip()
        entered_pwd = self.email_pass_var.get()
        try:
            port = int(self.email_port_var.get().strip() or "993")
        except ValueError:
            self.email_feedback_var.set("El puerto IMAP debe ser un número (normalmente 993).")
            return

        if not entered_pwd:
            try:
                with SessionLocal() as db:
                    entered_pwd = SqlAlchemyConfigRepository(db).get_settings().email_password
            except Exception:
                pass

        self.email_feedback_var.set("Probando conexión TLS con el servidor IMAP...")

        def _worker() -> None:
            ok, msg = EmailImapService.test_connection(host, port, username, entered_pwd, folder)
            self.root.after(0, lambda: self.email_feedback_var.set(("OK · " if ok else "Error · ") + msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _toggle_token_visibility(self) -> None:
        self._token_visible = not self._token_visible
        self._update_token_label()

    def _update_token_label(self) -> None:
        if not self._raw_api_token:
            self.token_display_var.set("No disponible")
        elif self._token_visible:
            self.token_display_var.set(self._raw_api_token)
        else:
            masked = self._raw_api_token[:8] + "••••••••" + self._raw_api_token[-4:]
            self.token_display_var.set(masked)

    def _refresh_autostart_label(self) -> None:
        if not is_windows_platform():
            self.autostart_status_var.set("Arranque automático con Windows: disponible al ejecutar en Windows.")
            return
        enabled, cmd, _ = get_autostart_status()
        if enabled:
            self.autostart_status_var.set(f"Programado en inicio de Windows: SÍ ({cmd})")
        else:
            self.autostart_status_var.set("Programado en inicio de Windows: NO")

    def _apply_autostart_setting(self) -> None:
        ok, msg = set_autostart_enabled(
            enabled=bool(self.autostart_var.get()),
            start_minimized=bool(self.autostart_min_var.get()),
        )
        self._refresh_autostart_label()
        self.footer_info.config(text=msg, fg="#15803D" if ok else "#B91C1C")
        if not ok and is_windows_platform():
            messagebox.showwarning("Inicio automático", msg, parent=self.root)

    def _render_qr_image(self, lan_ip: str, port: int, api_token: str) -> None:
        if Image is None or ImageTk is None or not api_token:
            return
        payload = json.dumps(
            {
                "server_ip": lan_ip,
                "server_port": port,
                "api_token": api_token,
                "protocol": "http",
            },
            separators=(",", ":"),
        )
        if payload == self._last_qr_payload:
            return
        self._last_qr_payload = payload

        qr = qrcode.QRCode(version=1, box_size=6, border=2)
        qr.add_data(payload)
        qr.make(fit=True)
        pil_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        pil_img = pil_img.resize((205, 205), Image.NEAREST)
        self._qr_photo = ImageTk.PhotoImage(pil_img)
        self.qr_label.config(image=self._qr_photo, text="")

    def _refresh_users_table(self) -> None:
        try:
            with SessionLocal() as db:
                users = SqlAlchemyUserRepository(db).list_all()
        except Exception as exc:
            self.user_feedback_var.set(f"Error consultando usuarios: {exc}")
            return

        selected = self.users_tree.selection()
        selected_id = selected[0] if selected else None

        for row_id in self.users_tree.get_children():
            self.users_tree.delete(row_id)

        for u in users:
            uid = str(u.id or 0)
            status_lbl = "Activo" if u.is_active else "Deshabilitado"
            created_lbl = u.created_at.strftime("%Y-%m-%d %H:%M")
            self.users_tree.insert(
                "",
                "end",
                iid=uid,
                values=(uid, u.username, u.full_name, u.role.value, status_lbl, created_lbl),
            )

        if selected_id and self.users_tree.exists(selected_id):
            self.users_tree.selection_set(selected_id)

    def _create_user_from_gui(self) -> None:
        username = self.new_user_var.get().strip()
        full_name = self.new_name_var.get().strip()
        password = self.new_pass_var.get()
        role_str = self.new_role_var.get().strip() or "CAJERO"

        if len(username) < 3 or " " in username:
            self.user_feedback_var.set("El usuario debe tener mínimo 3 caracteres y sin espacios.")
            return
        if len(full_name) < 2:
            self.user_feedback_var.set("Ingresa el nombre completo.")
            return
        if len(password) < 6:
            self.user_feedback_var.set("La contraseña debe tener mínimo 6 caracteres.")
            return

        try:
            with SessionLocal() as db:
                user_repo = SqlAlchemyUserRepository(db)
                audit_repo = SqlAlchemyAuditRepository(db)
                if user_repo.get_by_username(username):
                    self.user_feedback_var.set(f"El usuario '{username}' ya existe.")
                    return
                created = user_repo.create(
                    User(
                        id=None,
                        username=username,
                        full_name=full_name,
                        password_hash=hash_password(password),
                        role=UserRole(role_str),
                        is_active=True,
                    )
                )
                audit_repo.record(
                    AuditLog(
                        id=None,
                        actor_username="SERVER_GUI",
                        action="GUI_CREATE_USER",
                        details=f"Usuario creado desde GUI: {created.username} ({created.role.value})",
                        ip_address="127.0.0.1",
                    )
                )
            self.new_user_var.set("")
            self.new_name_var.set("")
            self.new_pass_var.set("")
            self.user_feedback_var.set(f"Usuario '{created.username}' ({created.role.value}) creado correctamente.")
            self._refresh_users_table()
        except Exception as exc:
            self.user_feedback_var.set(f"No se pudo crear el usuario: {exc}")

    def _toggle_selected_user(self) -> None:
        sel = self.users_tree.selection()
        if not sel:
            self.user_feedback_var.set("Selecciona un usuario de la tabla primero.")
            return
        user_id = int(sel[0])
        try:
            with SessionLocal() as db:
                user_repo = SqlAlchemyUserRepository(db)
                audit_repo = SqlAlchemyAuditRepository(db)
                target = user_repo.get_by_id(user_id)
                if not target:
                    self.user_feedback_var.set("Usuario no encontrado.")
                    return
                if target.is_active and user_repo.is_last_active_admin(user_id):
                    self.user_feedback_var.set("Es el único administrador activo: activa o crea otro primero.")
                    return
                updated = user_repo.set_active(user_id, not target.is_active)
                audit_repo.record(
                    AuditLog(
                        id=None,
                        actor_username="SERVER_GUI",
                        action="GUI_TOGGLE_USER",
                        details=f"{target.username} is_active={not target.is_active}",
                        ip_address="127.0.0.1",
                    )
                )
            if updated:
                lbl = "activado" if updated.is_active else "deshabilitado"
                self.user_feedback_var.set(f"Usuario '{updated.username}' {lbl}.")
            self._refresh_users_table()
        except Exception as exc:
            self.user_feedback_var.set(f"Error cambiando estado: {exc}")

    def _open_reset_password_dialog(self) -> None:
        sel = self.users_tree.selection()
        if not sel:
            self.user_feedback_var.set("Selecciona un usuario de la tabla para cambiar su contraseña.")
            return
        user_id = int(sel[0])
        values = self.users_tree.item(sel[0], "values")
        username = values[1] if len(values) > 1 else f"#{user_id}"

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Cambiar Contraseña — {username}")
        dlg.geometry("360x165")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.configure(bg="#FFFFFF")

        tk.Label(
            dlg,
            text=f"Nueva contraseña para '{username}':",
            font=("Segoe UI", 9, "bold"),
            bg="#FFFFFF",
            fg="#0F172A",
        ).pack(anchor="w", padx=16, pady=(16, 6))

        pwd_var = tk.StringVar()
        entry = tk.Entry(dlg, textvariable=pwd_var, show="*", width=34)
        entry.pack(padx=16, fill="x")
        entry.focus_set()

        err_var = tk.StringVar(value="")
        tk.Label(dlg, textvariable=err_var, font=("Segoe UI", 8), bg="#FFFFFF", fg="#B91C1C").pack(
            anchor="w", padx=16, pady=(4, 6)
        )

        def _save_pwd() -> None:
            new_pwd = pwd_var.get()
            if len(new_pwd) < 6:
                err_var.set("Mínimo 6 caracteres.")
                return
            try:
                with SessionLocal() as db:
                    SqlAlchemyUserRepository(db).update_password(user_id, hash_password(new_pwd))
                    SqlAlchemyAuditRepository(db).record(
                        AuditLog(
                            id=None,
                            actor_username="SERVER_GUI",
                            action="GUI_RESET_PASSWORD",
                            details=f"Contraseña restablecida para {username}",
                            ip_address="127.0.0.1",
                        )
                    )
                self.user_feedback_var.set(f"Contraseña actualizada para '{username}'.")
                dlg.destroy()
            except Exception as exc:
                err_var.set(str(exc))

        btns = tk.Frame(dlg, bg="#FFFFFF")
        btns.pack(fill="x", padx=16, pady=(4, 12))
        tk.Button(
            btns,
            text="Guardar Contraseña",
            command=_save_pwd,
            bg="#DA0081",
            fg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
            padx=12,
            pady=4,
            relief="flat",
        ).pack(side="right")
        tk.Button(
            btns,
            text="Cancelar",
            command=dlg.destroy,
            bg="#E2E8F0",
            fg="#0F172A",
            font=("Segoe UI", 8),
            padx=10,
            pady=4,
            relief="flat",
        ).pack(side="right", padx=(0, 6))

    def _periodic_refresh(self) -> None:
        if self._closing:
            return
        try:
            lan_ip = detect_lan_ip()
            all_ips = detect_all_lan_ips()
            with SessionLocal() as db:
                cfg = SqlAlchemyConfigRepository(db).get_settings()
                today = date.today()
                tx_repo = SqlAlchemyTransactionRepository(db)
                tx_count, tx_total_str = tx_repo.get_daily_summary(today)
                today_items = tx_repo.list_for_date(today, limit=25)

            self.lan_ip_var.set(lan_ip)
            self.port_label_var.set(f"Puerto: {cfg.server_port}")
            self.pos_url_var.set(f"http://{lan_ip}:{cfg.server_port}/pos/")
            if len(all_ips) > 1:
                self.all_ips_var.set("Otras IPs locales detectadas: " + ", ".join(all_ips))
            else:
                self.all_ips_var.set(f"Adaptador LAN activo: {lan_ip}")

            self._raw_api_token = cfg.api_token
            self.pos_code_var.set(derive_pos_client_code(cfg.api_token))
            self._update_token_label()
            self._render_qr_image(lan_ip, cfg.server_port, cfg.api_token)
            state, detail = self._server_status()
            if state == "listening":
                self.server_badge.config(
                    text=f"● Servidor escuchando ({lan_ip}:{self._listening_port})", bg="#ECFDF5", fg="#15803D"
                )
            elif state == "error":
                self.server_badge.config(text=f"● Servidor DETENIDO: {detail}", bg="#FEF2F2", fg="#B91C1C")
            else:
                self.server_badge.config(text="● Iniciando servidor...", bg="#FFFBEB", fg="#B45309")

            # Estado en vivo de Android y terminales POS
            summary = device_registry.summarize_overall()
            overall_state = str(summary["state"])
            overall_text = str(summary["text"])
            if overall_state == "listening":
                badge_bg, badge_fg = "#ECFDF5", "#15803D"
                short_badge = "● App Android: Enlazada y escuchando"
            elif overall_state == "warning":
                badge_bg, badge_fg = "#FFFBEB", "#B45309"
                short_badge = "● App Android: Enlazada (sin escucha Nequi)"
            else:
                badge_bg, badge_fg = "#FEF2F2", "#B91C1C"
                short_badge = "● App Android: Sin enlace / Sin señal"

            self.android_badge.config(text=short_badge, bg=badge_bg, fg=badge_fg)
            self.overall_android_label.config(text=overall_text, bg=badge_bg, fg=badge_fg)

            pos_count = socket_manager.get_active_client_count()
            self.pos_clients_summary_var.set(f"Cajas/Navegadores POS conectados: {pos_count}")

            for row_id in self.devices_tree.get_children():
                self.devices_tree.delete(row_id)
            for dev in summary["devices"]:
                secs = dev.seconds_since_seen()
                seen_lbl = f"hace {secs}s" if secs < 120 else f"hace {secs // 60}m"
                bat_lbl = "Sin límite" if dev.battery_unrestricted else "Restringida"
                self.devices_tree.insert(
                    "",
                    "end",
                    values=(
                        dev.account_alias,
                        f"{dev.device_model} (v{dev.app_version})",
                        dev.ip_address,
                        dev.status_label(),
                        bat_lbl,
                        dev.pending_queue_count,
                        seen_lbl,
                    ),
                )

            # Estado del monitor IMAP (Fase 3)
            snap = email_runtime_tracker.snapshot()
            self.email_status_var.set(str(snap["message"]))
            self.email_stats_var.set(
                f"Pagos capturados por correo: {snap['captured_count']} · "
                f"Duplicados correlacionados: {snap['dedup_count']}"
            )

            # Movimientos del día
            self.today_kpi_var.set(f"Hoy: {tx_count} avisos de pago · Total: {_format_cop(Decimal(tx_total_str))}")
            for row_id in self.tx_tree.get_children():
                self.tx_tree.delete(row_id)
            for tx in today_items:
                ch_labels = []
                for c in parse_confirmed_channels(tx.confirmed_channels, tx.source):
                    if c == "ANDROID_NOTIFICATION":
                        ch_labels.append("Push")
                    elif c == "ANDROID_SMS":
                        ch_labels.append("SMS")
                    elif c == "EMAIL_IMAP":
                        ch_labels.append("Email")
                    elif c == "MANUAL_TEST":
                        ch_labels.append("Prueba")
                    else:
                        ch_labels.append(c)
                alias_with_ch = f"{tx.account_alias} ({' + '.join(ch_labels)})" if ch_labels else tx.account_alias
                self.tx_tree.insert(
                    "",
                    "end",
                    values=(
                        _format_local_time(tx.captured_at),
                        alias_with_ch,
                        tx.sender_name,
                        _format_cop(tx.amount_cop),
                    ),
                )

            # Logs en vivo
            log_lines = gui_log_buffer.get_lines()
            content = "\n".join(log_lines)
            self.logs_text.config(state="normal")
            self.logs_text.delete("1.0", "end")
            self.logs_text.insert("1.0", content)
            self.logs_text.see("end")
            self.logs_text.config(state="disabled")
        except Exception as exc:
            logger.debug("Error refrescando GUI del servidor: %s", exc)
        finally:
            if not self._closing:
                self.root.after(2000, self._periodic_refresh)

    def _build_tray_icon_image(self):
        if Image is None or ImageDraw is None:
            return None
        img = Image.new("RGB", (64, 64), (15, 23, 42))
        draw = ImageDraw.Draw(img)
        draw.ellipse((10, 10, 54, 54), fill=(218, 0, 129))
        return img

    def _start_tray_if_available(self) -> None:
        if pystray is None or Image is None:
            return

        def _on_open(_icon=None, _item=None):
            self.root.after(0, self._show_window)

        def _on_web(_icon=None, _item=None):
            webbrowser.open(self.pos_url_var.get())

        def _on_exit(_icon=None, _item=None):
            self.root.after(0, self._force_exit)

        menu = pystray.Menu(
            pystray.MenuItem("Abrir Centro de Control", _on_open, default=True),
            pystray.MenuItem("Abrir Monitor Web POS", _on_web),
            pystray.MenuItem("Detener y Salir del Servidor", _on_exit),
        )
        self._tray_icon = pystray.Icon(
            "nequipos_server",
            self._build_tray_icon_image(),
            "NequiPay POS — Servidor Central",
            menu,
        )
        threading.Thread(target=self._tray_icon.run, daemon=True).start()

    def _show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _minimize_to_tray_or_taskbar(self) -> None:
        if self._tray_icon is not None:
            self.root.withdraw()
        else:
            self.root.iconify()

    def _handle_window_close(self) -> None:
        if self._tray_icon is not None:
            self.root.withdraw()
            self.footer_info.config(
                text="Servidor minimizado en bandeja del sistema (sigue escuchando).",
                fg="#475569",
            )
        else:
            self._confirm_full_exit()

    def _confirm_full_exit(self) -> None:
        ok = messagebox.askyesno(
            "Detener Servidor NequiPay POS",
            "¿Deseas detener el servidor POS?\nMientras esté detenido no se recibirán ni anunciarán pagos.",
            parent=self.root,
        )
        if ok:
            self._force_exit()

    def _force_exit(self) -> None:
        self._closing = True
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        if self._on_shutdown is not None:
            self._on_shutdown()
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def run(self) -> None:
        self._start_tray_if_available()
        self._refresh_users_table()
        self._load_email_settings_into_form()
        self._periodic_refresh()
        if self._start_minimized and self._tray_icon is not None:
            self.root.withdraw()
        self.root.mainloop()
