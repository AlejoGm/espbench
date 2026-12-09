"""Una tailnet de mentira para los tests: las personas se identifican por Tailscale (D15), no por clave.

`Tailnet(monkeypatch)` (o sin él: tests/conftest.py la restaura) instala en `auth.tailscale` un TailscaleIdentity con
whois falso: cada persona tiene una IP de la tailnet y un login `<usuario>@sensify.com`. `write_users(**roles)` escribe el users.json del bench con esas
personas (sin clave) y las cuentas de sistema (master, archiver, scheduler) con clave.

    net = Tailnet(monkeypatch)
    b = net.write_users(alejo="user", benchmaster="master")
    api.device_reserve("ttyUSB0", {...}, request=b["alejo"])              # la persona, por su IP
    api.device_reserve("ttyUSB0", {...}, request=b.req("alejo", "ota"))   # su agente
    api.get_users(authorization=b["benchmaster"])                          # una cuenta de sistema: el Bearer
"""
import json
import types

import common

SYSTEM_ROLES = ("master", "archiver", "scheduler")
TAGGED_IP = "100.101.9.9"          # un nodo con tag (un bench, la sensibox): no es una persona


def login_of(name: str) -> str:
    return f"{name}@sensify.com"


class Tailnet:
    def __init__(self, monkeypatch=None):
        from server import auth, tsid
        self.ips = {}
        self.whois_calls = []
        self.identity = tsid.TailscaleIdentity(whois=self._whois, self_ips=lambda: set())
        if monkeypatch is not None:
            monkeypatch.setattr(auth, "tailscale", self.identity)
        else:
            auth.tailscale = self.identity          # tests/conftest.py la restaura al terminar el test

    def _whois(self, ip):
        self.whois_calls.append(ip)
        if ip == TAGGED_IP:
            return {"Node": {"Tags": ["tag:bench"], "ComputedName": "sensipi04"},
                    "UserProfile": {"LoginName": "tagged-devices"}}
        for name, own in self.ips.items():
            if own == ip:
                return {"Node": {"Tags": [], "ComputedName": f"{name}-mbp"},
                        "UserProfile": {"LoginName": login_of(name), "DisplayName": name.title()}}
        return None

    def ip(self, name: str) -> str:
        if name not in self.ips:
            self.ips[name] = f"100.101.1.{len(self.ips) + 2}"
        return self.ips[name]

    def req(self, name=None, agent=None, session=None, purpose=None, **headers):
        """Un pedido de `name` (por su IP de la tailnet) o, sin nombre, de un nodo con tag."""
        h = {k.replace("_", "-").lower(): v for k, v in headers.items()}
        if agent:
            h["x-espbench-agent"] = agent
        if session:
            h["x-espbench-session"] = session
        if purpose:
            h["x-espbench-purpose"] = purpose
        host = self.ip(name) if name else TAGGED_IP
        return types.SimpleNamespace(headers=h, client=types.SimpleNamespace(host=host))

    def users_doc(self, mode="optional", **roles) -> "Users":
        doc = common.empty_users_doc(mode)
        out = Users(self)
        for name, role in roles.items():
            if role in SYSTEM_ROLES:
                doc, key = common.users_change(doc, "add", name, role)
                out.bearers[name] = f"Bearer {name}:{key}"
            else:
                self.ip(name)
                doc, _ = common.users_change(doc, "add", name, role, tailscale=[login_of(name)])
        out.doc = doc
        return out

    def write_users(self, mode="optional", **roles) -> "Users":
        from server import paths
        out = self.users_doc(mode, **roles)
        paths.users_file().parent.mkdir(parents=True, exist_ok=True)
        paths.users_file().write_text(json.dumps(out.doc))
        return out


class Users:
    """`u[name]`: el Bearer de una cuenta de sistema, o un pedido de la persona (por su IP)."""

    def __init__(self, net: Tailnet):
        self.net = net
        self.bearers = {}
        self.doc = None

    def __getitem__(self, name):
        if name in self.bearers:
            return self.bearers[name]
        return self.net.req(name)

    def req(self, name, agent=None, session=None, purpose=None, **kw):
        return self.net.req(name, agent, session, purpose, **kw)


def as_loopback(monkeypatch, name: str) -> None:
    """tests/benchsim.py escucha en 127.0.0.1 (el api y el flash TCP en este proceso): que esa IP sea la persona
    `name` de la tailnet (y no el propio nodo, que solo se fía de los headers de `tailscale serve`). Llamarla de nuevo
    cambia quién está del otro lado; con name=None, nadie (un nodo con tag)."""
    from server import auth, tsid
    whois = {}
    if name:
        whois["127.0.0.1"] = {"Node": {"Tags": [], "ComputedName": f"{name}-mbp"},
                              "UserProfile": {"LoginName": login_of(name), "DisplayName": name.title()}}
    else:
        whois["127.0.0.1"] = {"Node": {"Tags": ["tag:bench"]}, "UserProfile": {"LoginName": "tagged-devices"}}
    monkeypatch.setattr(auth, "tailscale", tsid.TailscaleIdentity(whois=whois.get, self_ips=lambda: set()))
    monkeypatch.setattr(tsid, "in_tailnet", lambda ip: ip == "127.0.0.1")
    monkeypatch.setattr(tsid, "_LOOPBACK", frozenset())
