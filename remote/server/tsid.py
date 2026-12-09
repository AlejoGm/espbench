#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tsid.py — quién es la persona detrás de un pedido, por Tailscale (docs/specs/bench-v3.md §10, D15).

La tailnet ya sabe quién es cada uno: no hace falta que las personas manejen claves.

- Pedido que llega del **propio nodo** (el par es 127.0.0.1 / ::1 o una IP de Tailscale de este equipo): es
  `tailscale serve` (HTTPS en el master), que agrega `Tailscale-User-Login` y `Tailscale-User-Name`. Esos headers
  **solo** valen si el par es el propio nodo: un miembro que le pega directo al puerto los podría mandar inventados.
- Pedido desde **otra IP de la tailnet** (100.64.0.0/10, fd7a:115c:a1e0::/48): `whois` al tailscaled local (LocalAPI
  por su socket, `GET /localapi/v0/whois?addr=<ip>`; si no hay socket, `tailscale whois --json <ip>`). Un nodo con
  tag (los benches, la sensibox) no es una persona: sin identidad.
- Cache del whois por IP (60 s). Si el whois falla o no hay tailscaled: sin identidad, y todo sigue como hasta ahora
  (claves). Nunca rompe un pedido.

`Person(login, name, node)`; `identify(peer_ip, headers)` → Person o None. `node(peer_ip)` → `Node(name, tags)` del
equipo que llama (otra IP de la tailnet, con o sin tag), o None: lo usa la adopción de users.json por bench-master
(auth.adopt_by_master, por `tag:benchmaster`). Para tests, `whois` y `self_ips` se inyectan (sin Tailscale real).
"""
import dataclasses
import email.header
import http.client
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from typing import Callable, Dict, Optional, Set, Tuple
from urllib.parse import quote

CACHE_S = 60.0
SOCKETS = ("/var/run/tailscale/tailscaled.sock", "/run/tailscale/tailscaled.sock",
           "/Library/Tailscale/tailscaled.sock")
_TS4 = ipaddress.ip_network("100.64.0.0/10")
_TS6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_LOOPBACK = ("127.0.0.1", "::1", "localhost")


@dataclasses.dataclass(frozen=True)
class Person:
    login: str                      # UserProfile.LoginName ("alejo@sensify.com"), en minúsculas
    name: Optional[str] = None      # DisplayName
    node: Optional[str] = None      # el equipo desde el que vino (si se sabe)
    via: str = "whois"              # whois | serve (headers de `tailscale serve`)

    def public(self) -> dict:
        return {"login": self.login, "name": self.name, "node": self.node, "via": self.via}


@dataclasses.dataclass(frozen=True)
class Node:
    """El equipo detrás de una IP de la tailnet (de su whois): nombre y tags (asignados por un admin de la tailnet,
    los `tagOwners` de la ACL: un miembro no se los puede poner a su equipo)."""
    name: Optional[str] = None
    tags: Tuple[str, ...] = ()


def node_from_whois(data) -> Optional[Node]:
    if not isinstance(data, dict) or not isinstance(data.get("Node"), dict):
        return None
    n = data["Node"]
    tags = tuple(t for t in (n.get("Tags") or ()) if isinstance(t, str))
    name = n.get("ComputedName") or n.get("Name") or None
    return Node((name or "").rstrip(".") or None if isinstance(name, str) else None, tags)


def in_tailnet(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    return a in (_TS4 if a.version == 4 else _TS6)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("local-tailscaled.sock", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def _localapi(path: str, timeout: float = 2.0) -> Optional[dict]:
    """GET a la LocalAPI de tailscaled por su socket. None si no hay socket o falla."""
    for sock in SOCKETS:
        if not os.path.exists(sock):
            continue
        try:
            c = _UnixHTTPConnection(sock, timeout)
            c.request("GET", path, headers={"Host": "local-tailscaled.sock"})
            r = c.getresponse()
            body = r.read()
            c.close()
        except OSError:
            continue
        if r.status != 200:
            return None
        try:
            return json.loads(body)
        except ValueError:
            return None
    return None


def _cli(args, timeout: float = 3.0) -> Optional[str]:
    exe = shutil.which("tailscale") or ("/Applications/Tailscale.app/Contents/MacOS/Tailscale"
                                        if os.path.exists("/Applications/Tailscale.app/Contents/MacOS/Tailscale") else None)
    if not exe:
        return None
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def default_whois(ip: str) -> Optional[dict]:
    """El whois de tailscaled: {"Node": {...,"Tags": [...]}, "UserProfile": {"LoginName", "DisplayName"}}."""
    data = _localapi(f"/localapi/v0/whois?addr={quote(ip)}")
    if data is not None:
        return data
    out = _cli(["whois", "--json", ip])
    try:
        return json.loads(out) if out else None
    except ValueError:
        return None


def default_self_ips() -> Set[str]:
    """Las IPs de Tailscale de este equipo (para reconocer a `tailscale serve`)."""
    st = _localapi("/localapi/v0/status")
    ips = set()
    if st and isinstance(st.get("Self"), dict):
        ips.update(st["Self"].get("TailscaleIPs") or [])
    if not ips:
        out = _cli(["ip"])
        ips.update(l.strip() for l in (out or "").splitlines() if l.strip())
    return ips


def person_from_whois(data) -> Optional[Person]:
    """Una persona, o None si el nodo tiene tag (un bench, la sensibox) o el whois no dice nada útil."""
    if not isinstance(data, dict):
        return None
    node = data.get("Node") or {}
    if node.get("Tags"):
        return None
    prof = data.get("UserProfile") or {}
    login = prof.get("LoginName")
    if not isinstance(login, str) or "@" not in login or login == "tagged-devices":
        return None
    name = node.get("ComputedName") or node.get("Name") or None
    return Person(login.lower(), prof.get("DisplayName") or None, (name or "").rstrip(".") or None, "whois")


class TailscaleIdentity:
    def __init__(self, whois: Callable[[str], Optional[dict]] = default_whois,
                 self_ips: Callable[[], Set[str]] = default_self_ips, ttl: float = CACHE_S,
                 now: Callable[[], float] = time.monotonic, enabled: bool = True):
        self._whois = whois
        self._self_ips = self_ips
        self.ttl = ttl
        self._now = now
        self.enabled = enabled
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, Optional[dict]]] = {}     # IP → (vence, whois crudo)
        self._mine: Optional[Tuple[float, Set[str]]] = None

    def own_ips(self) -> Set[str]:
        now = self._now()
        with self._lock:
            if self._mine and self._mine[0] > now:
                return self._mine[1]
        try:
            ips = set(self._self_ips() or ())
        except Exception:
            ips = set()
        with self._lock:
            self._mine = (now + 300, ips)
        return ips

    def from_self(self, peer: Optional[str]) -> bool:
        if not peer:
            return False
        return peer in _LOOPBACK or (in_tailnet(peer) and peer in self.own_ips())

    def _lookup(self, ip: str) -> Optional[dict]:
        """El whois crudo de esa IP, con cache de `ttl`. None si falla (whois roto: sin identidad)."""
        now = self._now()
        with self._lock:
            hit = self._cache.get(ip)
            if hit and hit[0] > now:
                return hit[1]
        try:
            data = self._whois(ip)
        except Exception:
            data = None
        data = data if isinstance(data, dict) else None
        with self._lock:
            self._cache[ip] = (now + self.ttl, data)
        return data

    def whois(self, ip: str) -> Optional[Person]:
        return person_from_whois(self._lookup(ip))

    def node(self, peer: Optional[str]) -> Optional[Node]:
        """El equipo de otra IP de la tailnet (nombre y tags), o None: apagado, sin par, el propio nodo (cualquier
        proceso local llega por loopback o por la IP propia), fuera de la tailnet o whois roto."""
        if not self.enabled or not peer or self.from_self(peer) or not in_tailnet(peer):
            return None
        return node_from_whois(self._lookup(peer))

    def identify(self, peer: Optional[str], headers) -> Optional[Person]:
        """`peer`: la IP del que llama (request.client.host). `headers`: con nombres en minúsculas."""
        if not self.enabled or not peer:
            return None
        if self.from_self(peer):
            login = (header_text(headers.get("tailscale-user-login")) or "") if headers else ""
            if login and "@" in login:
                name = header_text(headers.get("tailscale-user-name"))
                return Person(login.lower(), name, None, "serve")
            return None
        if in_tailnet(peer):
            return self.whois(peer)
        return None


def header_text(value: Optional[str]) -> Optional[str]:
    """Un header de `tailscale serve` con acentos llega como encoded-word de RFC 2047
    (`=?utf-8?q?Alejo_Garc=C3=ADa?=`): decodificado. Texto común queda igual; uno roto, tal cual."""
    value = (value or "").strip()
    if not value:
        return None
    if "=?" not in value:
        return value
    try:
        parts = email.header.decode_header(value)
        out = "".join(p.decode(enc or "utf-8", errors="replace") if isinstance(p, bytes) else p for p, enc in parts)
        return out.strip() or None
    except (ValueError, LookupError):
        return value


DISABLED = TailscaleIdentity(enabled=False)


def from_env() -> TailscaleIdentity:
    """ESPBENCH_TAILSCALE_ID=off lo apaga (sin whois: todo con claves)."""
    return TailscaleIdentity(enabled=os.environ.get("ESPBENCH_TAILSCALE_ID", "on").lower() not in ("0", "off", "no"))
