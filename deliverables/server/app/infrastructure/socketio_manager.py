from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import socketio

from app.infrastructure.config import logger
from app.infrastructure.device_registry import device_registry


class SocketIOManager:
    def __init__(self) -> None:
        self.sio = socketio.AsyncServer(
            async_mode="asgi",
            ping_interval=25,
            ping_timeout=20,
        )
        self._connected_clients: Dict[str, Dict[str, Any]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Devuelve quién se conecta, o None para rechazarlo. Sin asignar, no entra nadie.
        self.authorize: Callable[[dict, dict], Optional[str]] = lambda _environ, _auth: None
        self.authorize_context: Optional[Callable[[dict, dict], Optional[Dict[str, Any]]]] = None
        self.revalidate_client: Optional[Callable[[Dict[str, Any]], bool]] = None
        self._register_handlers()

    def _register_handlers(self) -> None:
        @self.sio.event
        async def connect(sid: str, environ: dict, auth: dict | None = None) -> None:
            self._loop = asyncio.get_running_loop()
            client_ip = environ.get("REMOTE_ADDR", "unknown")
            auth = auth if isinstance(auth, dict) else {}
            agent_type = str(auth.get("agent", "web_browser"))[:40]
            if self.authorize_context is not None:
                ctx = self.authorize_context(environ, auth)
                identity = str(ctx.get("identity")) if ctx else None
            else:
                identity = self.authorize(environ, auth)
                ctx = {"identity": identity, "auth_kind": "legacy"} if identity is not None else None
            if identity is None or ctx is None:
                logger.warning("Cliente POS rechazado (sin sesión ni código de caja): ip=%s agent=%s", client_ip, agent_type)
                raise socketio.exceptions.ConnectionRefusedError("unauthorized")
            self._connected_clients[sid] = {
                "ip": client_ip,
                "agent": agent_type,
                "connected_at": datetime.utcnow().isoformat(),
                "auth_kind": ctx.get("auth_kind"),
                "kiosk": bool(ctx.get("kiosk")),
                "user_id": ctx.get("user_id"),
                "tk_fp": ctx.get("tk_fp"),
                "token_version": ctx.get("token_version"),
            }
            await self.sio.enter_room(sid, "pos_monitors")
            logger.info("Cliente POS conectado: sid=%s ip=%s agent=%s (%s)", sid, client_ip, agent_type, identity)

        @self.sio.event
        async def disconnect(sid: str) -> None:
            info = self._connected_clients.pop(sid, None)
            logger.warning("Cliente POS desconectado: sid=%s info=%s", sid, info)

        @self.sio.on("heartbeat_ping")
        async def handle_heartbeat(sid: str, data: dict | None = None) -> dict:
            self._loop = asyncio.get_running_loop()
            info = self._connected_clients.get(sid)
            if info and self.revalidate_client is not None and not self.revalidate_client(info):
                self._connected_clients.pop(sid, None)
                try:
                    await self.sio.leave_room(sid, "pos_monitors")
                    await self.sio.disconnect(sid)
                except Exception:
                    pass
                return {"status": "unauthorized"}
            summary = device_registry.summarize_overall()
            return {
                "nequi_health_state": summary["nequi_health_state"],
                "health_warnings": summary["health_warnings"],
                "status": "ok",
                "server_time": datetime.utcnow().isoformat(),
                "active_clients": len(self._connected_clients),
            }

    async def _disconnect_sids(self, sids: List[str]) -> None:
        for sid in sids:
            try:
                await self.sio.leave_room(sid, "pos_monitors")
            except Exception:
                pass
            try:
                await self.sio.disconnect(sid)
            except Exception:
                pass

    def disconnect_matching(self, predicate: Callable[[Dict[str, Any]], bool]) -> int:
        """Expulsa de inmediato a los clientes Socket.IO que coincidan (seguro desde hilos sync)."""
        to_drop: List[str] = []
        for sid, info in list(self._connected_clients.items()):
            if predicate(info):
                self._connected_clients.pop(sid, None)
                to_drop.append(sid)
        if not to_drop:
            return 0
        logger.info("Revocando %d conexión(es) Socket.IO activa(s).", len(to_drop))
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is not None and current_loop is self._loop:
            current_loop.create_task(self._disconnect_sids(to_drop))
        elif self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._disconnect_sids(to_drop), self._loop)
        return len(to_drop)

    async def broadcast_deposit(self, payload: Dict[str, Any]) -> None:
        self._loop = asyncio.get_running_loop()
        await self.sio.emit("new_deposit", payload, room="pos_monitors")
        logger.info(
            "Evento new_deposit emitido a %d clientes POS (tx_id=%s, monto=%s)",
            len(self._connected_clients),
            payload.get("id"),
            payload.get("amount_cop"),
        )

    async def broadcast_audio_ready(self, payload: Dict[str, Any]) -> None:
        self._loop = asyncio.get_running_loop()
        await self.sio.emit("deposit_audio_ready", payload, room="pos_monitors")

    def get_active_client_count(self) -> int:
        return len(self._connected_clients)

    def get_connected_clients_snapshot(self) -> list[Dict[str, Any]]:
        return [
            {
                "sid": sid,
                "ip": info.get("ip", "unknown"),
                "agent": info.get("agent", "web_browser"),
                "connected_at": info.get("connected_at", ""),
            }
            for sid, info in self._connected_clients.items()
        ]


socket_manager = SocketIOManager()
