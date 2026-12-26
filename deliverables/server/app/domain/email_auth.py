from __future__ import annotations

import re
from email.message import Message
from email.utils import parseaddr
from typing import Dict, Iterable, List, Optional, Tuple

# authserv-id con el que cada proveedor firma el resultado de sus comprobaciones.
_AUTHSERV_BY_IMAP_HOST = {
    "imap.gmail.com": "mx.google.com",
    "imap.googlemail.com": "mx.google.com",
}


def resolve_authserv_id(imap_host: str, configured: str = "") -> Optional[str]:
    explicit = (configured or "").strip().lower()
    return explicit or _AUTHSERV_BY_IMAP_HOST.get((imap_host or "").strip().lower())


def parse_domains(csv: str) -> Tuple[str, ...]:
    return tuple(d.strip().lower().lstrip("@") for d in (csv or "").split(",") if d.strip())


def _belongs_to(domain: str, allowed: Iterable[str]) -> bool:
    return any(domain == base or domain.endswith("." + base) for base in allowed)


def _strip_comments_and_quotes(value: str) -> str:
    """Quita comentarios (anidados) y cadenas entre comillas: su texto lo puede elegir el remitente."""
    out: List[str] = []
    depth = 0
    quoted = False
    escaped = False
    for ch in value:
        if escaped:
            escaped = False
        elif ch == "\\" and (quoted or depth):
            escaped = True
        elif quoted:
            quoted = ch != '"'
        elif ch == '"' and not depth:
            quoted = True
        elif ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif not depth:
            out.append(ch)
    return "".join(out)


def _parse_results(header: str) -> Tuple[str, List[Tuple[str, str, Dict[str, str]]]]:
    sections = _strip_comments_and_quotes(header).split(";")
    authserv = (sections[0].split() or [""])[0].lower()
    results = []
    for section in sections[1:]:
        tokens = section.split()
        match = re.fullmatch(r"([a-z0-9-]+)=([a-z]+)", tokens[0].lower()) if tokens else None
        if match:
            props = dict(t.lower().split("=", 1) for t in tokens[1:] if "=" in t)
            results.append((match.group(1), match.group(2), props))
    return authserv, results


def is_authenticated_sender(msg: Message, allowed_domains: Iterable[str], authserv_id: str) -> bool:
    """
    Confirma que el correo viene de verdad de uno de los dominios permitidos.

    El campo From lo escribe quien envía, así que se exige que el servidor que recibió
    el correo haya validado DMARC (o DKIM alineado). Solo cuenta la primera cabecera
    Authentication-Results: la añade el proveedor por encima de las que traiga el correo.
    """
    allowed = tuple(allowed_domains)
    from_headers = msg.get_all("From") or []
    if len(from_headers) != 1:
        return False
    address = parseaddr(str(from_headers[0]))[1].lower()
    domain = address.rpartition("@")[2]
    if not domain or not _belongs_to(domain, allowed):
        return False

    auth_headers = msg.get_all("Authentication-Results") or []
    if not auth_headers:
        return False
    authserv, results = _parse_results(str(auth_headers[0]))
    if authserv != authserv_id.lower():
        return False

    dmarc = [(verdict, props) for method, verdict, props in results if method == "dmarc"]
    if dmarc:
        return all(v == "pass" and p.get("header.from") == domain for v, p in dmarc)

    for method, verdict, props in results:
        if method == "dkim" and verdict == "pass":
            signer = (props.get("header.d") or props.get("header.i", "")).rpartition("@")[2]
            if signer and (domain == signer or domain.endswith("." + signer)) and _belongs_to(signer, allowed):
                return True
    return False
