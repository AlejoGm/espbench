#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
espbench — CLI para agentes (y humanos) sobre client/espbench_lib.py.

    espbench benches
    espbench ls [--all] [--bench B] [--location L] [--where cat=valor ...] [--free]
    espbench pick [--where cat=valor ...] [--reserve [--ttl 30m]]
    espbench note <dev> "texto" | --clear
    espbench set <dev> chip=esp32-s3 conectividad+=lte uso-=ci estado=
    espbench props [add|rm <categoria> <valor> [--label L] [--desc D] [--warn] [--exclude-pick]]
    espbench wifi [on [--for 8h] | off] [--bench B]
    espbench status|who|reserve|release|restart-session <dev>
    espbench events <dev>|--all [--type a,b] [--since A] [--limit N]
    espbench logs <dev> [--since A] [--until X] [--around E] [--before N] [--after N] [--grep re]
                        [--src s] [--cat c,c] [--level E,W] [--max-lines N] [--timeout D] [--for D]
    espbench send <dev> "txt" [--no-enter] [--until X] [--for D] [--timeout D] [--max-lines N]
    espbench flash <dev> [--build-dir B] [--encrypt|--no-encrypt] [--erase] [--verify[=10s]] [--until X] [--timeout D]
    espbench reset <dev> [--bootloader] [--verify[=10s]] [--until X] [--timeout D]
    espbench test <dev> [--build-dir B] [--encrypt|--no-encrypt] [--tags "[ota][modem]"] [--timeout-test 300s]
                        [--junit out.xml] [--no-flash] [--list]
    espbench whoami
    espbench users add <usuario> [--role R] | list | push [--bench B] | reset|rm <usuario> | role <u> <rol> | mode M

Identidad: ESPBENCH_USER + ESPBENCH_KEY (o user/key en ~/.config/espbench.json) y, un agente, ESPBENCH_AGENT:
todo pedido va como `usuario` o `usuario/agente` (spec bench-v3 §4). Sin clave, el par de antes
(ESPBENCH_USER + ESPBENCH_LOCK_TOKEN).

Comunes: --json, --host, --profile, --bench, --expect-panic. Con --json, un objeto
JSON por comando en stdout. Exit codes y `error`: docs/specs/agents-cli.md §8.3.

Sin host (--host, ESPBENCH_HOST, perfil, .flashcfg.json) los benches se encuentran
solos (client/benches.py): `ls` lista las placas de todos y <dev> se busca en todos
(`<dev>@<bench>` o --bench para elegir uno).
"""
import argparse
import contextlib
import dataclasses
import json
import os
import pathlib
import re
import shlex
import sys
import time
import urllib.parse
import webbrowser

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from client import espbench_lib as lib  # noqa: E402
from client import unity_runner as unity  # noqa: E402
from client.espbench_lib import EspbenchError  # noqa: E402


# ---------- salida ----------

class Out:
    def __init__(self, as_json: bool):
        self.json = as_json
        self.extra = {}         # va en todo objeto (discovery: el bench donde está la placa)

    def log(self, msg: str) -> None:
        if not self.json:
            print(msg, file=sys.stderr, flush=True)

    def emit(self, obj: dict, human=None) -> int:
        error = obj.get("error") if not obj.get("ok", True) else None
        if self.extra:
            obj = {**obj, **{k: v for k, v in self.extra.items() if k not in obj}}
        if self.json:
            print(json.dumps(obj, ensure_ascii=False))
        else:
            if human is not None:
                human(obj)
            if error:
                print(f"error: {error}: {obj.get('message') or ''}".rstrip(), file=sys.stderr)
        return lib.exit_code(error)


def _human_lines(r: dict) -> None:
    for line in r.get("lines") or []:
        print(line)
    if r.get("match"):
        print(f"== until: {r['match']}", file=sys.stderr)
    crash = r.get("crash")
    if crash:
        print(f"== {crash.get('type')} {json.dumps(crash.get('detail') or {}, ensure_ascii=False)}", file=sys.stderr)


def _table(rows: list) -> None:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def _human_devices(r: dict) -> None:
    multi = any("bench" in d for d in r["devices"])
    rows = [(("BENCH", "UBICACIÓN") if multi else ()) + ("KEY", "SN", "MAC", "TTY", "STATE", "LIBRE", "LOCK", "FW", "PROPS",
                                              "NOTA")]
    for d in r["devices"]:
        lock = d.get("lock_user") or ""
        if lock and d.get("lock_expires"):
            lock += f" (hasta {d['lock_expires']})"
        fw = " ".join(x for x in (d.get("fw_project"), d.get("fw_version")) if x)
        props = _props_text(d.get("props"))
        note = d.get("note") or ""
        if note:
            note = (note if len(note) <= 40 else note[:39] + "…") + (f" ({d['note_by']})" if d.get("note_by") else "")
        libre = "sí" if d.get("available") else ("no (estado)" if d.get("avoid") else "no")
        cols = ((d.get("bench"), d.get("location")) if multi else ()) + (d["key"], d.get("sn"), d.get("mac"), d.get("tty"),
                                                      d.get("state"), libre, lock, fw, props, note)
        rows.append(tuple(str(x or "-") for x in cols))
    _table(rows)
    for e in r.get("errors") or []:
        print(f"bench {e['bench']}: {e['error']}", file=sys.stderr)


def _props_text(props) -> str:
    return " ".join(f"{k}={','.join(v) if isinstance(v, list) else v}" for k, v in (props or {}).items())


def _human_benches(r: dict) -> None:
    rows = [("BENCH", "UBICACIÓN", "HOST", "VERSION", "AUTH", "PLACAS", "LIBRES", "")]
    for b in r["benches"]:
        note = "viejo: ignorado" if not b["supported"] else (b["error"] or (
            "sin notas/propiedades: actualizar" if b.get("props") is False else ""))
        loc = b.get("location") or {}
        where = (loc.get("label") or "-") + (" (manual)" if loc.get("source") == "manual" else "") + \
            (" (vieja)" if loc.get("stale") else "")
        rows.append((b["name"], where, b["host"], b["version"] or "-", {True: "sí", False: "no"}.get(b["auth"], "-"),
                     str(b["boards"]), str(b["available"]), note))
    _table(rows)
    if r.get("message"):
        print(r["message"])


def _human_events(r: dict) -> None:
    for e in r.get("events") or []:
        who = f"[{e['board']}] " if e.get("board") else ""
        detail = json.dumps(e.get("detail") or {}, ensure_ascii=False)
        print(f"{who}{e.get('ts')} {e.get('type'):<9} {detail} {e.get('cursor')}")


def _human_kv(r: dict) -> None:
    for k, v in r.items():
        if k in ("ok",) or v is None or v == [] or v == {}:
            continue
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        print(f"{k}: {v}")


# ---------- comandos ----------

def cmd_benches(cfg: lib.Config, a, out: Out) -> int:
    """Siempre escanea (y refresca la cache del discovery)."""
    found = lib.Benches(only=None, config=cfg)
    found.load(fresh=True)
    bs = []
    for b in found.found:
        if getattr(a, "bench", None) not in (None, b.name):
            continue
        props = exclude = None
        if not b.legacy and b.ok:
            bc = lib.Client(lib.config_for_bench(cfg, b), log=out.log)
            try:
                bc.properties()
                props, exclude = True, bc.excluded()
            except EspbenchError as e:
                props = False if e.error == "not_found" else None
        bs.append(lib.bench_summary(b, cfg.me, exclude, props))
    r = {"ok": True, "benches": bs}
    if not found.found:
        r["message"] = f"no se encontró ningún bench: {found.why_empty()}"
    return out.emit(r, _human_benches)


# ---------- usuarios (spec bench-v3 §4.6 y §4.8) ----------

def _auth_targets(cfg: lib.Config, a, out: Out, with_master: bool = False, master_always: bool = False) -> list:
    """[(nombre, Client)]: el host de --host / ESPBENCH_HOST, o los benches del discovery (--bench: uno); con
    with_master, también bench-master (ESPBENCH_MASTER), que valida con su copia de users.json."""
    pinned = cfg.host and cfg.sources.get("host") in ("flag", "env") and not getattr(a, "bench", None)
    if pinned:
        targets = [(cfg.host, lib.Client(cfg, log=out.log))]
    else:
        found = lib.Benches(only=getattr(a, "bench", None), config=cfg)
        benches = found.list(fresh=True)
        if not benches and not (with_master and os.environ.get("ESPBENCH_MASTER")):
            raise EspbenchError("not_found", f"no se encontró ningún bench. {found.why_empty()}")
        targets = [(b.name, lib.Client(lib.config_for_bench(cfg, b), log=out.log)) for b in benches]
    master = os.environ.get("ESPBENCH_MASTER", "").strip().rstrip("/")
    if with_master and master and not getattr(a, "bench", None) and (master_always or not pinned):
        targets.append(("bench-master", lib.Client(dataclasses.replace(cfg, host=master, sources=dict(cfg.sources)),
                                                   log=out.log)))
    return targets


def _human_whoami(r: dict) -> None:
    ts = r.get("tailscale") or {}
    print(f"{r.get('principal') or '(sin usuario)'}"
          + (f"  · Tailscale: {ts.get('login')}" + (f" ({ts.get('name')})" if ts.get("name") else "") if ts else ""))
    for b in r.get("benches") or []:
        if b.get("ok"):
            how = {"user": b.get("role"), "token": "admin (token de la API)"}.get(b.get("auth"), "anónimo")
            print(f"  {b['bench']:<20} {how:<26} mode {b.get('mode') or '— (sin usuarios)'}")
        else:
            print(f"  {b['bench']:<20} {b['error']}: {b.get('message') or ''}")


def cmd_whoami(cfg: lib.Config, a, out: Out) -> int:
    """Quién soy (principal) y, en cada bench, si la clave vale y con qué rol."""
    rows = []
    tailscale = None
    targets = _auth_targets(cfg, a, out, with_master=True, master_always=True)
    for name, c in targets:
        try:
            w = c.whoami()
            rows.append({"bench": name, "ok": True, "auth": w.get("auth"), "role": w.get("role"),
                         "principal": w.get("principal"), "mode": w.get("mode"), "via": w.get("via"),
                         "tailscale": w.get("tailscale")})
            tailscale = tailscale or w.get("tailscale")
        except EspbenchError as e:
            rows.append({"bench": name, "ok": False, "error": e.error, "message": e.message})
    seen = next((x["principal"] for x in rows if x.get("ok") and x.get("principal")), None)
    principal = cfg.principal if cfg.authenticated else seen
    r = {"ok": True, "principal": principal, "user": cfg.user or (seen.split("/")[0] if seen else None),
         "agent": cfg.agent or None, "tailscale": tailscale,
         "lock_user": None if (cfg.authenticated or cfg.tailscale_mode) else (cfg.lock_user or None), "benches": rows}
    if cfg.user and not cfg.key and cfg.lock_token:
        r["message"] = "ESPBENCH_USER sin ESPBENCH_KEY: se usa como lock_user (el par de antes)"
    elif tailscale and not seen:
        r["message"] = (f"te vemos por Tailscale como {tailscale.get('login')}, pero no tenés usuario: "
                        "`espbench register` (pide acceso en bench-master)")
    return out.emit(r, _human_whoami)


# ---------- D15: register / login ----------

def _master_client(cfg: lib.Config, out: Out) -> lib.Client:
    master = os.environ.get("ESPBENCH_MASTER", "").strip().rstrip("/")
    if not master:
        raise EspbenchError("bad_request", "hace falta bench-master: ESPBENCH_MASTER=https://<master> (o http://<ip>:8090)")
    return lib.Client(dataclasses.replace(cfg, host=master, sources=dict(cfg.sources)), log=out.log)


def cmd_register(cfg: lib.Config, a, out: Out) -> int:
    """Pide acceso en bench-master con tu identidad de Tailscale (D15). --wait: espera la aprobación de un admin y
    deja tu usuario en ~/.config/espbench.json."""
    mc = _master_client(dataclasses.replace(cfg, user="", key="", token="", agent="", session=""), out)
    w = mc.whoami()
    if w.get("user"):
        lib.update_user_config({"user": w["user"]})
        return out.emit({"ok": True, "user": w["user"], "role": w.get("role"), "tailscale": w.get("tailscale"),
                         "message": f"ya tenés usuario: {w['user']}"}, _human_kv)
    if not w.get("tailscale"):
        raise EspbenchError("no_tailscale", "bench-master no te ve por Tailscale (¿entrás por la red local?): "
                                            "pedí acceso desde un equipo de la tailnet")
    req = (mc.request("POST", "/api/access/request", body={"user": a.name, "note": a.note}) or {}).get("request") or {}
    out.log(f"pedido de acceso como {req.get('user')} ({w['tailscale'].get('login')}): falta que un admin lo apruebe")
    deadline = time.monotonic() + lib.parse_duration(a.wait, "--wait") if a.wait else None
    while deadline is not None and time.monotonic() < deadline:
        time.sleep(min(5.0, max(0.1, deadline - time.monotonic())))
        w = mc.whoami()
        if w.get("user"):
            lib.update_user_config({"user": w["user"]})
            return out.emit({"ok": True, "user": w["user"], "role": w.get("role"), "approved": True,
                             "tailscale": w.get("tailscale")}, _human_kv)
        if (w.get("request") or {}).get("state") == "rejected":
            raise EspbenchError("rejected", "un admin rechazó el pedido de acceso")
    r = {"ok": True, "pending": True, "request": req, "tailscale": w.get("tailscale")}
    if a.wait:
        r.update(ok=False, error="timeout", message=f"sin aprobación en {a.wait}: sigue pendiente")
    return out.emit(r, _human_kv)


def cmd_login(cfg: lib.Config, a, out: Out) -> int:
    """Guarda tu clave (la que te dio un admin al regenerarla) en el almacén seguro del sistema (keyring: Llavero,
    Administrador de credenciales, Secret Service); sin keyring, en ~/.config/espbench.json (600). Para el CLI y los
    agentes en lugares donde Tailscale no alcanza."""
    import getpass
    if a.key_stdin:
        key = sys.stdin.readline().strip()
    else:
        key = getpass.getpass(f"Clave de {a.name}: ").strip()
    if not key:
        raise EspbenchError("bad_request", "clave vacía")
    import common
    if not common.valid_user_name(a.name):
        raise EspbenchError("bad_request", f"usuario inválido: {a.name}")
    checked = None
    if os.environ.get("ESPBENCH_MASTER") or cfg.host:
        c = (_master_client if os.environ.get("ESPBENCH_MASTER") else
             (lambda cf, o: lib.Client(cf, log=o.log)))(dataclasses.replace(cfg, user=a.name, key=key, agent="",
                                                                             session=""), out)
        try:
            w = c.whoami()
            checked = w.get("user") == a.name
            if not checked:
                raise EspbenchError("auth", f"la clave no es de {a.name}")
        except EspbenchError as e:
            if e.error in ("auth",):
                raise EspbenchError("auth", f"{c.config.base_url} no acepta esa clave para {a.name}")
            checked = None                          # sin red: se guarda igual
    where = lib.save_key(a.name, key, cfg.config_path)
    return out.emit({"ok": True, "user": a.name, "stored": where, "checked": checked}, _human_kv)


def _human_users(r: dict) -> None:
    if r.get("key"):
        print(f"Clave de {r['user']} (se muestra una sola vez):\n\n    {r['key']}\n")
        print(f"Después: `espbench users push` (sube {r['file']} a los benches)")
    doc = r.get("doc")
    if doc:
        print(f"{r['file']}: v{doc['version']} · mode {doc['mode']}")
        for name, u in sorted(doc["users"].items()):
            print(f"  {name:<20} {u['role']:<10} {u.get('name') or ''}{'  (deshabilitado)' if u.get('disabled') else ''}")
    for t in r.get("pushed") or []:
        print(f"  {t['bench']:<20} " + (f"v{t['version']} ok" if t.get("ok") else f"{t['error']}: {t.get('message')}"))


def cmd_users(cfg: lib.Config, a, out: Out) -> int:
    """users.json local del admin (solo hashes) y push a los benches (+ bench-master) por PUT /api/users."""
    import common
    path = lib.users_file()
    doc = lib.load_users_file(path)
    if a.op == "list":
        return out.emit({"ok": True, "file": str(path), "doc": common.users_public(doc)}, _human_users)
    if a.op == "push":
        if not doc["users"]:
            raise EspbenchError("bad_request", f"{path} no tiene usuarios: `espbench users add <usuario> --role admin`")
        if os.environ.get("ESPBENCH_MASTER") and not a.direct:
            # D15: bench-master es el dueño de users.json: se sube a él y él lo reparte a todos los benches
            mc = _master_client(cfg, out)
            res = mc.put_users(doc)
            pushed = [{"bench": n, **v} for n, v in (res.get("pushed") or {}).items()]
            return out.emit({"ok": True, "file": str(path), "version": res.get("version"), "via": "bench-master",
                             "pushed": pushed}, _human_users)
        pushed = []
        for name, c in _auth_targets(cfg, a, out, with_master=True):
            try:
                try:
                    res = c.put_users(doc)
                except EspbenchError as e:
                    # Bootstrap de un bench sin users.json con api_token: el primer push va con el token
                    if e.error != "auth" or not c.config.token or not c.config.authenticated:
                        raise
                    res = lib.Client(dataclasses.replace(c.config, user="", key=""), log=out.log).put_users(doc)
                pushed.append({"bench": name, "ok": True, "version": res.get("version")})
            except EspbenchError as e:
                pushed.append({"bench": name, "ok": False, "error": e.error, "message": e.message})
        ok = all(p["ok"] for p in pushed)
        r = {"ok": ok, "file": str(path), "version": doc["version"], "pushed": pushed}
        if not ok:
            r.update(error="push_failed", message="no se pudo subir a todos (ver pushed)")
        return out.emit(r, _human_users)
    try:
        if a.op == "mode":
            new, key = common.users_change(doc, "mode", a.name, by=cfg.user or None,
                                           now=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        else:
            new, key = common.users_change(doc, a.op, a.name, role=a.role, by=cfg.user or None,
                                           now=time.strftime("%Y-%m-%dT%H:%M:%S%z"), display=a.display)
    except common.UsersError as e:
        raise EspbenchError("bad_request", str(e))
    lib.save_users_file(new, path)
    r = {"ok": True, "file": str(path), "version": new["version"], "user": a.name}
    if key:
        r["key"] = key
    return out.emit(r, _human_users)


# ---------- sesiones de agente (spec bench-v3 §5.4) ----------

def _session_targets(cfg: lib.Config, a, out: Out) -> list:
    """Los benches de agent ping/stop: donde se usó la sesión (agents.json), el host fijo y, sin host, los del
    discovery. Sin duplicados (por URL)."""
    seen, targets = set(), []
    rec = lib.agents_load().get(cfg.session) or {}
    for url in rec.get("hosts") or []:
        if url not in seen:
            seen.add(url)
            targets.append((url, lib.Client(dataclasses.replace(cfg, host=url, sources=dict(cfg.sources)), log=out.log)))
    try:
        found = _auth_targets(cfg, a, out)
    except EspbenchError:
        found = []
    for name, c in found:
        if c.config.base_url not in seen:
            seen.add(c.config.base_url)
            targets.append((name, c))
    return targets


def _human_agent(r: dict) -> None:
    if r.get("export"):
        print(r["export"])
        print("# después: espbench agent ping (cada tanto) · espbench agent stop (al terminar)", file=sys.stderr)
        return
    if r.get("unset"):
        print(r["unset"])
    for b in r.get("benches") or []:
        if b.get("ok"):
            s = b.get("session") or {}
            extra = f"{s.get('status')} · se suelta en {s.get('expires_in', 0) // 60} min" if s else ""
            rel = f"liberadas: {', '.join(b['released'])}" if b.get("released") else ""
            print(f"  {b['bench']:<24} {extra or rel or 'ok'}")
        else:
            print(f"  {b['bench']:<24} {b['error']}: {b.get('message') or ''}")


def cmd_agent(cfg: lib.Config, a, out: Out) -> int:
    """agent start <nombre> [--purpose]: crea la sesión (un id propio; cada bench la registra al verla) e imprime los
    export. ping: heartbeat. stop: suelta todo lo de la sesión en todos los benches."""
    import uuid
    if not (cfg.authenticated or cfg.tailscale_mode):
        raise EspbenchError("bad_request", "las sesiones de agente son de un usuario: ESPBENCH_USER (+ ESPBENCH_KEY, "
                                           "o que el bench te reconozca por Tailscale)")
    if a.op == "start":
        import common
        if not a.name or not common.valid_agent_name(a.name):
            raise EspbenchError("bad_request", "agent start <nombre>: a-z, 0-9, '.', '_', '-' (hasta 48)")
        sid = str(uuid.uuid4())
        lib.agents_update(None, lambda d: d.__setitem__(sid, {"agent": a.name, "user": cfg.user, "purpose": a.purpose,
                                                               "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                                               "hosts": []}))
        export = f"export ESPBENCH_AGENT={a.name} ESPBENCH_SESSION={sid}"
        if a.purpose:
            export += " ESPBENCH_PURPOSE=" + shlex.quote(a.purpose)
        return out.emit({"ok": True, "agent": a.name, "principal": f"{cfg.user}/{a.name}", "session": sid,
                         "export": export}, _human_agent)
    if not cfg.session:
        raise EspbenchError("bad_request", f"agent {a.op} necesita ESPBENCH_SESSION (de `espbench agent start`)")
    rows = []
    for name, c in _session_targets(cfg, a, out):
        try:
            if a.op == "ping":
                rows.append({"bench": name, "ok": True, "session": c.heartbeat(cfg.session, cfg.purpose or None)
                             .get("session")})
            else:
                rows.append({"bench": name, "ok": True, "released": c.end_session(cfg.session).get("released") or []})
        except EspbenchError as e:
            rows.append({"bench": name, "ok": False, "error": e.error, "message": e.message})
    r = {"ok": any(x["ok"] for x in rows) or not rows, "session": cfg.session, "benches": rows}
    if a.op == "stop":
        lib.agents_update(None, lambda d: d.pop(cfg.session, None))
        r["unset"] = "unset ESPBENCH_SESSION ESPBENCH_PURPOSE"
    elif rows and not r["ok"]:
        r.update(error=rows[0]["error"], message=rows[0].get("message"))
    return out.emit(r, _human_agent)


def _human_agents(r: dict) -> None:
    for s in r.get("sessions") or []:
        boards = ", ".join(f"{b['bench']}/{b['tty']}" for b in s.get("boards") or []) or "-"
        print(f"{s['principal']:<28} {s['status']:<6} sin señal {s['silent_s'] // 60} min · se suelta en "
              f"{s['expires_in'] // 60} min · {boards}  {s.get('purpose') or ''}".rstrip())


def cmd_agents(cfg: lib.Config, a, out: Out) -> int:
    """Mis sesiones de agente (y sus placas) en todos los benches."""
    if not (cfg.authenticated or cfg.tailscale_mode):
        raise EspbenchError("bad_request", "agents necesita tu usuario (ESPBENCH_USER, con clave o por Tailscale)")
    rows, errors = [], []
    for name, c in _auth_targets(cfg, a, out):
        try:
            for s in c.sessions(cfg.user).get("sessions") or []:
                s["boards"] = [dict(b, bench=name) for b in s.get("boards") or []]
                s["bench"] = name
                rows.append(s)
        except EspbenchError as e:
            errors.append({"bench": name, "error": e.error, "message": e.message})
    r = {"ok": True, "user": cfg.user, "sessions": rows}
    if errors:
        r["errors"] = errors
    return out.emit(r, _human_agents)


def cmd_release_agents(cfg: lib.Config, a, out: Out) -> int:
    """release --agent <nombre> | --all: el dueño suelta lo de sus agentes en todos los benches (sin forzar)."""
    if not (cfg.authenticated or cfg.tailscale_mode):
        raise EspbenchError("bad_request", "release --agent/--all necesita tu usuario (ESPBENCH_USER)")
    owner_cfg = dataclasses.replace(cfg, agent="", session="", sources=dict(cfg.sources))
    want = (lambda u: u == f"{cfg.user}/{a.agent}") if a.agent else (lambda u: u.startswith(cfg.user + "/"))
    released, errors = [], []
    for name, c in _auth_targets(owner_cfg, a, out):
        try:
            devs = c.devices()
        except EspbenchError as e:
            errors.append({"bench": name, "error": e.error, "message": e.message})
            continue
        for d in devs:
            if d.get("lock_user") and want(d["lock_user"]) and d.get("tty_name"):
                try:
                    c.request("POST", f"/api/device/{d['tty_name']}/release", body={})
                    released.append({"bench": name, "tty": d["tty_name"], "board": d.get("device_key") or d.get("mac"),
                                     "holder": d["lock_user"]})
                except EspbenchError as e:
                    errors.append({"bench": name, "tty": d["tty_name"], "error": e.error, "message": e.message})
    r = {"ok": not errors, "released": released}
    if errors:
        r.update(errors=errors, error=errors[0]["error"], message=errors[0].get("message"))
    return out.emit(r, _human_kv)


def _all_boards(c: lib.Client, a, with_unknown: bool = False):
    """(summaries, errors) de un bench (host configurado) o de todos (a.multi). Cada
    summary lleva `bench` si vino del discovery."""
    devs, errors = [], []
    for b, bc in (a.multi if a.multi is not None else [(None, c)]):
        if b is not None and not b.ok:
            errors.append({"bench": b.name, "error": b.error})
        for d in (b.devices if b is not None else bc.devices()):
            if with_unknown or d.get("mac"):
                devs.append({"bench": b.name, "location": lib.bench_discovery.location_label(b.location),
                             **bc.summarize(d)} if b is not None
                            else bc.summarize(d))
    return devs, errors


def _client_of(c: lib.Client, a, summary: dict) -> lib.Client:
    if a.multi is None:
        return c
    return next(bc for b, bc in a.multi if b.name == summary.get("bench"))


def cmd_ls(c: lib.Client, a, out: Out) -> int:
    where = _where_args(c, a)
    devs, errors = _all_boards(c, a, with_unknown=a.all)
    devs = [d for d in devs if lib.matches_where(d, where) and (not a.free or d["available"])]
    if a.location is not None:
        # Con host fijo las placas no traen la ubicación: es la del bench (/api/version).
        disc = lib.bench_discovery
        here = disc.location_label(disc.normalize_location(c.version().get("location"))) if a.multi is None else None
        devs = [d for d in devs if lib.location_matches(d.get("location") if a.multi is not None else here,
                                                        a.location)]
    r = {"ok": True, "devices": devs}
    if errors:
        r["errors"] = errors
    return out.emit(r, _human_devices)


def _clients(c: lib.Client, a) -> list:
    return [bc for _, bc in a.multi] if a.multi is not None else [c]


def _where_args(c: lib.Client, a) -> list:
    """--where cat=valor (repetibles, AND), validados contra los catálogos (unión si hay varios benches)."""
    where = lib.parse_where(getattr(a, "where", None))
    if where:
        cats = []
        for bc in _clients(c, a):
            try:
                cats.append(bc.properties())
            except EspbenchError:
                pass            # bench sin catálogo: se filtra igual
        if cats:
            lib.check_props(where, lib.merge_categories(cats))
    return where


def cmd_pick(c: lib.Client, a, out: Out) -> int:
    """La primera placa libre que cumple --where (sin estado no-tocar/roto, sin boot loop, sin
    nota primero), en cualquier bench. --reserve: la reserva; si otro la toma en el medio, la siguiente."""
    _validate(a)
    where = _where_args(c, a)
    if getattr(a, "wait", None):
        a.reserve = True
        lib.parse_duration(a.wait, "--wait")
    if a.reserve:
        c.config.require_creds("pick --reserve")
    devs, errors = _all_boards(c, a)
    skipped = []
    for s in lib.pick_order(devs, where, me=c.config.me, include_mine=a.include_mine):
        r = {"ok": True, "board": s["key"], **s, "reserved": False}
        if not a.reserve:
            return out.emit(r, _human_kv)
        bc = _client_of(c, a, s)
        try:
            board = bc.resolve(s["mac"], write=True)
            res = bc.reserve(board, int(lib.parse_duration(a.ttl, "--ttl")))
        except EspbenchError as e:
            # Un problema de esa placa o de ese bench (otro la tomó, token de la API de ese
            # bench, red): la siguiente. Lo demás (sin lock_user/lock_token...) corta.
            if e.error not in ("locked", "busy", "device_changed", "not_found", "token_mismatch", "auth",
                               "auth_config", "network", "reservation_lost"):
                e.data = {**e.data, "bench": s.get("bench"), "board": s["key"]}
                raise
            skipped.append({"board": s["key"], "bench": s.get("bench"), "error": e.error, "message": e.message})
            continue
        r.update(reserved=True, lock_user=res.get("user"), lock_expires=res.get("expires"), available=True)
        if skipped:
            r["skipped"] = skipped
        return out.emit(r, _human_kv)
    if getattr(a, "wait", None):
        return _pick_wait(c, a, out, where, skipped)
    what = " que cumpla " + " ".join(f"{k}={v or ''}" for k, v in where) if where else ""
    matching = sum(1 for d in devs if lib.matches_where(d, where))
    raise EspbenchError("not_found", f"ninguna placa libre{what} ({len(devs)} placas, {matching} cumplen el filtro, "
                                     f"{len(skipped)} tomadas en el medio): `espbench ls --json` para ver por qué",
                        data={"skipped": skipped} if skipped else None)


def _pick_wait(c: lib.Client, a, out: Out, where: list, skipped: list) -> int:
    """pick --wait (spec bench-v3 §7.5, D11): sin placa libre, a la cola de bench-master (ESPBENCH_MASTER). El master
    la retiene 5 min a mi nombre (hold) apenas se libera una que cumple; acá se espera por long-poll y se reclama con
    mi propia clave (reserve en el bench). Si se vence la espera, se sale de la cola: queue_timeout."""
    master = os.environ.get("ESPBENCH_MASTER", "").strip().rstrip("/")
    if not master:
        raise EspbenchError("bad_request", "pick --wait usa la cola de bench-master: ESPBENCH_MASTER=http://<master>:8090")
    if not (c.config.authenticated or c.config.tailscale_mode):
        raise EspbenchError("bad_request", "pick --wait necesita tu usuario (ESPBENCH_USER, con clave o por Tailscale)")
    limit = lib.parse_duration(a.wait, "--wait")
    mc = lib.Client(dataclasses.replace(c.config, host=master, sources=dict(c.config.sources)), log=out.log)
    flt = " ".join(f"{k}:{v or ''}" for k, v in where)
    entry = (mc.request("POST", "/api/queue", body={"filter": flt, "ttl_s": max(1, int(limit))}) or {})["entry"]
    out.log(f"en la cola de bench-master ({flt or 'cualquier placa libre'}), posición {entry.get('position', '?')}")
    deadline = time.monotonic() + limit
    try:
        while entry.get("state") == "waiting" and time.monotonic() < deadline:
            wait = max(1, min(25, int(deadline - time.monotonic())))
            entry = (mc.request("GET", f"/api/queue/{entry['id']}", {"wait": wait}) or {}).get("entry") or entry
        if entry.get("state") != "held":
            raise EspbenchError("queue_timeout", f"no se liberó ninguna placa{(' que cumpla ' + flt) if flt else ''} "
                                                 f"en {a.wait} (cola: {entry.get('state')})")
        h = entry["hold"]
        bc = lib.Client(dataclasses.replace(c.config, host=h["url"], sources=dict(c.config.sources)), log=out.log)
        board = bc.resolve(h["mac"] or h["tty"], write=True)
        res = bc.reserve(board, int(lib.parse_duration(a.ttl, "--ttl")))
    except BaseException:
        if entry.get("state") == "waiting":
            try:
                mc.request("DELETE", f"/api/queue/{entry['id']}")
            except EspbenchError:
                pass
        raise
    out.extra["bench"] = h["bench"]
    r = {"ok": True, "board": board.label, "bench": h["bench"], "tty": board.tty, "mac": board.mac, "reserved": True,
         "lock_user": res.get("user"), "lock_expires": res.get("expires"), "queued": True}
    if skipped:
        r["skipped"] = skipped
    return out.emit(r, _human_kv)


def cmd_note(c: lib.Client, a, out: Out) -> int:
    if a.clear == (a.text is not None):
        raise EspbenchError("bad_request", 'note: un texto o --clear (espbench note <dev> "testeando, no tocar")')
    if a.text is not None and not a.text.strip():
        raise EspbenchError("bad_request", "note: texto vacío (para borrarla: --clear)")
    if a.clear and (a.ttl or a.keep):
        raise EspbenchError("bad_request", "note: --ttl y --keep van con un texto, no con --clear")
    if a.ttl and a.keep:
        raise EspbenchError("bad_request", "note: --ttl o --keep, no los dos")
    life = {}
    if a.ttl:
        life["note_ttl_s"] = int(lib.parse_duration(a.ttl, "--ttl"))
    if a.keep:
        life["note_keep"] = True
    c.require_meta("notas")
    if life and "note-life" not in (c.version().get("features") or []):
        raise EspbenchError("unsupported", "el bench no soporta --ttl/--keep en la nota: actualizalo")
    board = c.resolve(a.dev, need_mac=False)
    r = c.set_meta(board, note="" if a.clear else a.text, **life)
    return out.emit({"ok": True, "board": board.label, "note": r.get("note"), "note_by": r.get("note_by"),
                     "note_at": r.get("note_at"), "note_expires": r.get("note_expires"),
                     "note_on_release": bool(r.get("note_on_release"))}, _human_kv)


def cmd_set(c: lib.Client, a, out: Out) -> int:
    props, add, remove = lib.parse_set_ops(a.ops)
    board = c.resolve(a.dev, need_mac=False)
    before = dict(board.info.get("props") or {})
    if not (props or add or remove):        # solo mirar
        return out.emit({"ok": True, "board": board.label, "props": before}, _human_kv)
    cats = c.require_meta("propiedades")
    pairs = [(k, v) for k, vs in list(props.items()) + list(add.items())
             for v in (vs if isinstance(vs, list) else [vs]) if v is not None] + [(k, None) for k in remove]
    lib.check_props(pairs, cats, bench=out.extra.get("bench"))
    fields = {k: v for k, v in (("props", props), ("props_add", add), ("props_remove", remove)) if v}
    r = c.set_meta(board, **fields)
    after = dict(r.get("props") or {})
    changes = {k: {"from": before.get(k), "to": after.get(k)} for k in set(before) | set(after)
               if before.get(k) != after.get(k)}
    return out.emit({"ok": True, "board": board.label, "props": after, "changes": changes}, _human_kv)


def _human_props(r: dict) -> None:
    if "value" in r:
        print(f"{r['category']}={r['value']['id']}")
        return
    multi = len(r.get("benches") or []) > 1
    for cat in r.get("categories") or []:
        print(f"{cat['id']} ({'varios' if cat.get('multi') else 'uno'}):")
        for v in cat.get("values") or []:
            flags = " [no pick]" if v.get("exclude_pick") else (" [!]" if v.get("warn") else "")
            where = f"  [{', '.join(v.get('benches') or [])}]" if multi else ""
            print(f"  {v['id']:<14} {v.get('desc') or ''}{flags}{where}")


def cmd_props(c: lib.Client, a, out: Out) -> int:
    """Sin acción: el catálogo (con varios benches, la unión, y cada valor con `benches`).
    add/rm: el catálogo es de cada bench; con varios, --bench."""
    if not a.action:
        if a.multi is None:
            return out.emit({"ok": True, "categories": c.require_meta("propiedades")}, _human_props)
        lists, names, errors = [], [], []
        for b, bc in a.multi:
            try:
                lists.append(bc.require_meta("propiedades"))
                names.append(b.name)
            except EspbenchError as e:
                errors.append({"bench": b.name, "error": e.error, "message": e.message})
        r = {"ok": True, "categories": lib.merge_categories(lists, names), "benches": names}
        if errors:
            r["errors"] = errors
        return out.emit(r, _human_props)
    if a.action not in ("add", "rm") or len(a.args) != 2:
        raise EspbenchError("bad_request", "props add|rm <categoria> <valor>")
    if a.multi is not None:
        if len(a.multi) != 1:
            names = ", ".join(b.name for b, _ in a.multi) or "ninguno"
            raise EspbenchError("bad_request", f"props {a.action}: el catálogo es de cada bench y hay varios "
                                               f"({names}): elegí uno con --bench <bench>")
        b, c = a.multi[0]
        out.extra["bench"] = b.name
    c.require_meta("propiedades")
    cat, value = a.args
    if a.action == "rm":
        c.request("DELETE", f"/api/properties/{urllib.parse.quote(cat, safe='')}/values/"
                            f"{urllib.parse.quote(value, safe='')}")
        return out.emit({"ok": True, "category": cat, "removed": value}, _human_kv)
    body = {"id": value, "label": a.label, "desc": a.desc, "warn": a.warn, "exclude_pick": a.exclude_pick}
    r = c.request("POST", f"/api/properties/{urllib.parse.quote(cat, safe='')}/values", body=body) or {}
    return out.emit({"ok": True, "category": cat, "value": r.get("value")}, _human_props)


def _hhmm(iso) -> str:
    return iso[11:16] if isinstance(iso, str) and len(iso) >= 16 else "?"


def _human_wifi(r: dict) -> None:
    if not r.get("available"):
        print("Este bench no tiene WiFi.")
        return
    if r.get("configured") is False:
        print(f"WiFi: sin configurar (dongle {r.get('iface') or '?'}): dashboard del bench → WiFi → Configurar")
        return
    head = "prendida" if r.get("on") else "apagada" if r.get("on") is False else "¿?"
    parts = [f"WiFi: {head}", r.get("ssid") or "?"]
    if r.get("channel"):
        parts.append(f"canal {r['channel']}")
    if r.get("on") and r.get("until"):
        parts.append(f"hasta {_hhmm(r['until'])}" + (f" ({r['by']})" if r.get("by") else ""))
    print(" · ".join(parts))
    if r.get("error"):
        print(f"  ⚠ {r['error']}")
    for cl in r.get("clients") or []:
        mins = (cl.get("connected_s") or 0) // 60
        sig = f"{cl['signal_dbm']} dBm" if cl.get("signal_dbm") is not None else ""
        print(f"  {cl.get('board') or cl['mac']:<18} {cl.get('ip') or '-':<14} {sig:<8} conectada hace {mins} min")
    if r.get("on") and not r.get("clients"):
        print("  (ninguna placa conectada)")


def _wifi_status(c: lib.Client) -> dict:
    try:
        r = c.request("GET", "/api/wifi") or {}
    except EspbenchError as e:
        if e.error == "not_found":
            raise EspbenchError("unsupported", "este bench no tiene /api/wifi: actualizalo")
        raise
    if not r.get("available"):
        raise EspbenchError("unsupported", "este bench no tiene WiFi (dongle + 'sudo espbench-wifi setup')")
    return r


def cmd_wifi(c: lib.Client, a, out: Out) -> int:
    """WiFi del banco (docs/specs/bench-wifi.md). Sin host: el único bench que tiene WiFi, o --bench."""
    if a.action not in (None, "on", "off"):
        raise EspbenchError("bad_request", "espbench wifi [on|off] [--for D]")
    for_s = lib.parse_duration(a.for_, "--for") if a.for_ else None
    if for_s is not None and a.action != "on":
        raise EspbenchError("bad_request", "--for va con 'wifi on' (cuánto queda prendida)")
    if a.multi is not None:
        found, errors = [], []
        for b, bc in a.multi:
            try:
                found.append((b, bc, _wifi_status(bc)))
            except EspbenchError as e:
                errors.append(e)
        if not found:
            raise EspbenchError("unsupported", "ningún bench tiene WiFi configurado")
        if len(found) > 1:
            names = ", ".join(b.name for b, _, _ in found)
            raise EspbenchError("ambiguous", f"hay WiFi en varios benches ({names}): elegí uno con --bench <bench>")
        b, c, st = found[0]
        out.extra["bench"] = b.name
    else:
        st = _wifi_status(c)
    if a.action is None:
        return out.emit({"ok": True, **st}, _human_wifi)
    body = {"action": a.action, "for_s": for_s, "user": c.config.me or None, **c.config.creds()}
    r = c.request("POST", "/api/wifi", body=body) or {}
    return out.emit({"ok": True, **r}, _human_wifi)


def cmd_status(c: lib.Client, a, out: Out) -> int:
    board = c.resolve(a.dev, need_mac=False)
    r = {"ok": True, "board": board.label}
    if board.info:
        r.update(c.summarize(board.info))
        for k in ("last_flash_ts", "last_flash_user", "last_flash_ok"):
            r[k] = board.info.get(k)
        r["health"] = board.info.get("health")
        for k in ("ack_at", "ack_by", "ack_note", "acked"):     # el último ACK: quién dio por vistos los panics y por qué
            r[k] = board.info.get(k)
    else:
        r["state"] = None
    if board.mac or not board.info:
        ev = c.board_events(board.key, limit=10)
        r["session"] = ev.get("session")
        r["events"] = ev.get("events")
    return out.emit(r, _human_kv)


def cmd_who(c: lib.Client, a, out: Out) -> int:
    board = c.resolve(a.dev, write=False, need_mac=False)
    if not board.info:
        raise EspbenchError("not_found", f"no hay placa '{a.dev}' conectada")
    r = {"ok": True, "board": board.label, "tty": board.tty, "lock_user": board.lock_user,
         "lock_expires": board.lock_expires, "reservation": bool(board.lock_expires),
         "mine": bool(board.lock_user) and board.lock_user == c.config.me}
    return out.emit(r, _human_kv)


def cmd_events(c: lib.Client, a, out: Out) -> int:
    if a.all:
        evs, errors = [], []
        for b, bc in (a.multi if a.multi is not None else [(None, c)]):
            try:
                for d in (b.devices if b is not None else bc.devices()):
                    if not d.get("mac"):
                        continue
                    key = lib.bare_mac(d["mac"])
                    label = d.get("device_key") or d.get("sn") or d["mac"]
                    r = bc.board_events(key, types=a.type, since=a.since, limit=a.limit)
                    extra = {"bench": b.name} if b is not None else {}
                    evs += [{**e, "board": label, **extra} for e in r.get("events") or []]
            except EspbenchError as e:
                if b is None:
                    raise
                errors.append({"bench": b.name, "error": e.error, "message": e.message})   # un bench no frena al resto
        evs.sort(key=lambda e: e.get("ts") or "")
        if a.limit:
            evs = evs[-a.limit:]
        r = {"ok": True, "events": evs}
        if errors:
            r["errors"] = errors
        return out.emit(r, _human_events)
    if not a.dev:
        raise EspbenchError("bad_request", "events: falta la placa (o --all)")
    board = c.resolve(a.dev)
    r = c.board_events(board.key, types=a.type, since=a.since, limit=a.limit)
    return out.emit({"ok": True, "board": board.label, **r}, _human_events)


def _wait_args(a) -> dict:
    return {"timeout_s": lib.parse_duration(a.timeout, "--timeout") if a.timeout else None,
            "for_s": lib.parse_duration(getattr(a, "for_"), "--for") if getattr(a, "for_", None) else None,
            "max_lines": a.max_lines, "expect_panic": a.expect_panic}


def _validate(a) -> None:
    """Todo lo que puede ser bad_request, ANTES de escribir: una escritura que
    salió y después falla por un argumento deja la placa en un estado que el
    agente no pidió (antes `flash --verify=abc` flasheaba y recién ahí fallaba)."""
    for name, value in (("--timeout", getattr(a, "timeout", None)), ("--for", getattr(a, "for_", None)),
                        ("--verify", getattr(a, "verify", None)), ("--ttl", getattr(a, "ttl", None))):
        if value is not None:
            lib.parse_duration(value, name)
    until = getattr(a, "until", None) or ""
    if until.startswith("idle:"):
        lib.parse_duration(until[5:], "idle")
    for name, pattern in (("--until", until[3:] if until.startswith("re:") else None),
                          ("--grep", getattr(a, "grep", None))):
        if pattern:
            try:
                re.compile(pattern)
            except re.error as e:
                raise EspbenchError("bad_request", f"{name}: regex inválida: {e}")


@contextlib.contextmanager
def _after_written(written: dict):
    """Un error después de escribir lleva lo que ya se escribió (sent, cursor, job_id)."""
    try:
        yield
    except EspbenchError as e:
        e.data = {**{k: v for k, v in written.items() if v is not None and k != "ok"}, **e.data}
        raise


def cmd_logs(c: lib.Client, a, out: Out) -> int:
    if getattr(a, "follow", False):
        return _follow_logs(c, a, out)
    _validate(a)
    board = c.resolve(a.dev)
    r = c.read_range(board.key, since=a.since, until=a.until, around=a.around, before=a.before, after=a.after,
                     grep=a.grep, src=a.src, cat=a.cat, level=a.level, **_wait_args(a))
    r["board"] = board.label
    if a.cat or a.level:
        r["filter"] = {"cat": a.cat, "level": a.level}
    return out.emit(r, _human_lines)


FOLLOW_POLL_S = 1.0


def _follow_logs(c: lib.Client, a, out: Out) -> int:
    """logs --follow: como `tail -f`. Primero lo que pide --since (default: las últimas líneas de la sesión),
    después lo nuevo cada segundo, hasta Ctrl-C. Si la sesión termina (reinicio de sesión), sigue con la nueva."""
    if a.json:
        raise EspbenchError("bad_request", "logs --follow no va con --json (es un stream): usá logs --until/--for")
    if a.around or a.until or a.for_:
        raise EspbenchError("bad_request", "logs --follow no va con --around, --until ni --for")
    board = c.resolve(a.dev)
    params = {"grep": a.grep, "src": a.src, "cat": a.cat, "level": a.level}
    r = c.board_log(board.key, since=a.since or "session", max_lines=a.max_lines or 50, **params)
    while True:
        for line in r.get("lines") or []:
            print(line, flush=True)
        if r.get("session_ended"):
            print("== la sesión terminó: sigo con la nueva", file=sys.stderr, flush=True)
            cursor = "session"
        else:
            cursor = r.get("end") or "session"
        time.sleep(FOLLOW_POLL_S)
        r = c.board_log(board.key, since=cursor, max_lines=2000, **params)


def cmd_ack(c: lib.Client, a, out: Out) -> int:
    """ACK: da por vistos los panics y el reset anormal de la placa hasta ahora (los contadores siguen). --note:
    qué pasó (esperado, bug conocido, ya atendido), para quien mire la placa después."""
    c.require_meta("el ACK")
    board = c.resolve(a.dev, need_mac=False)
    fields = {"ack": True, **({"ack_note": a.note} if a.note else {})}
    r = c.set_meta(board, **fields)
    return out.emit({"ok": True, "board": board.label, "ack_at": r.get("ack_at"), "ack_by": r.get("ack_by"),
                     "ack_note": r.get("ack_note")}, _human_kv)


def cmd_open(c: lib.Client, a, out: Out) -> int:
    """El monitor de la placa en el navegador: por bench-master si ESPBENCH_MASTER está (p. ej. http://sensibox:8090),
    si no directo al bench. Con --json o --print solo devuelve la URL."""
    board = c.resolve(a.dev, need_mac=False)
    if not board.tty:
        raise EspbenchError("not_found", f"no hay placa '{a.dev}' conectada")
    page = "device.html?tty=" + urllib.parse.quote(board.tty, safe="")
    master = os.environ.get("ESPBENCH_MASTER", "").strip().rstrip("/")
    bench = out.extra.get("bench") or (c.version() or {}).get("name")
    if master and bench:
        url = f"{master}/bench/{urllib.parse.quote(bench, safe='')}/{page}"
    else:
        url = f"{c.config.base_url}/{page}"
    if not (a.json or a.print_only):
        webbrowser.open(url)
    return out.emit({"ok": True, "board": board.label, "url": url}, _human_kv)


def _owner(user: str) -> str:
    """Dueño de un lock: "alejo/ota" y "alejo-ota" (la convención <usuario>-<tarea>) son de alejo."""
    for sep in ("/", "-"):
        if sep in user:
            return user.split(sep, 1)[0]
    return user


def cmd_mine(c: lib.Client, a, out: Out) -> int:
    """Lo que tengo yo (mi principal, o ESPBENCH_USER sin clave) y, con --agents, mis agentes (<usuario>/<agente>;
    sin usuarios, también la convención <usuario>-<tarea>), en todos los benches."""
    me = c.config.me
    if not me:
        raise EspbenchError("bad_request", "mine necesita ESPBENCH_USER (y ESPBENCH_KEY, o lock_user en el perfil)")
    if c.config.authenticated or c.config.tailscale_mode:
        owner = c.config.user if a.agents else None
        own = (lambda u: u.split("/", 1)[0])
    else:
        owner = _owner(me) if a.agents else None
        own = _owner
    devs, errors = _all_boards(c, a, with_unknown=False)
    devs = [d for d in devs if d.get("lock_user") and (d["lock_user"] == me or (owner and own(d["lock_user"]) == owner))]
    r = {"ok": True, "user": me, "devices": devs}
    if errors:
        r["errors"] = errors
    return out.emit(r, _human_devices)


def cmd_send(c: lib.Client, a, out: Out) -> int:
    _validate(a)
    board = c.resolve(a.dev, write=True)
    waiting = bool(a.until or a.for_)
    known = c.crash_snapshot(board.key) if waiting else None
    s = c.send(board, a.text, enter=not a.no_enter)
    r = {"ok": True, "board": board.label, "sent": a.text, "cursor": s.get("cursor")}
    if waiting:
        with _after_written(r):
            if not s.get("cursor"):
                raise EspbenchError("unexpected", "el server no devolvió el cursor del send")
            w = c.read_range(board.key, since=s["cursor"], until=a.until, echo=a.text, idle_needs_output=True,
                             known=known, **_wait_args(a))
        if w.get("start") == r["cursor"]:
            w.pop("start")
        r.update({k: v for k, v in w.items() if k != "board"})
    return out.emit(r, _human_lines)


def _verify_window(a) -> float:
    return lib.parse_duration(a.verify, "--verify") if a.verify is not None else 0.0


def _now_cursor(c: lib.Client, board: lib.Board) -> str:
    return c.board_log(board.key, since="now", max_lines=1)["end"]


def _waits_after_write(a) -> bool:
    return a.verify is not None or bool(a.until)


def _after_write(c: lib.Client, a, out: Out, board: lib.Board, since: str, r: dict, known) -> int:
    """--verify / --until después de un flash o un reset."""
    if not _waits_after_write(a):
        return out.emit(r, _human_kv)
    timeout = lib.parse_duration(a.timeout, "--timeout") if a.timeout else lib.VERIFY_TIMEOUT_S
    with _after_written(r):
        v = c.verify(board, since, window_s=_verify_window(a), until=a.until, timeout_s=timeout,
                     expect_panic=a.expect_panic, max_lines=a.max_lines, known=known)
    if v["ok"] and a.max_lines is None:
        v = {k: x for k, x in v.items() if k not in ("lines", "events")}      # ok: alcanza con el boot
    r["verify"] = v
    if not v["ok"]:
        r.update({"ok": False, "error": v["error"], "message": v.get("message")})

    def human(obj):
        _human_lines(v)
        print(f"== verify: {'ok' if v['ok'] else v['error']} (boot: {v.get('boot') or '-'})", file=sys.stderr)
    return out.emit(r, human)


def _flash_target(c: lib.Client, a):
    """El build dir (relativo al project_root del .flashcfg.json) y si va cifrado / con erase. Lo comparten
    `flash` y `test`."""
    fcfg = c.config.flashcfg
    root = pathlib.Path(".")
    if c.config.flashcfg_path is not None:
        root = c.config.flashcfg_path.parent / (fcfg.get("paths") or {}).get("project_root", ".")
    build_dir = pathlib.Path(a.build_dir)
    if not build_dir.is_absolute():
        build_dir = root / build_dir
    encrypt = bool(fcfg.get("encrypt", True)) if a.encrypt is None else a.encrypt
    erase = bool(fcfg.get("erase", False)) or getattr(a, "erase", False)
    return build_dir.resolve(), encrypt, erase


def _flash(c: lib.Client, out: Out, board: lib.Board, build_dir: pathlib.Path, encrypt: bool, erase: bool) -> dict:
    fcfg = c.config.flashcfg
    return c.flash(board, build_dir, chip=str(fcfg.get("chip") or "auto"),
                   baud=int(fcfg.get("flash_baud") or 921600), encrypt=encrypt, erase=erase,
                   on_line=None if out.json else (lambda l: print(l, file=sys.stderr, flush=True)))


def cmd_flash(c: lib.Client, a, out: Out) -> int:
    _validate(a)
    board = c.resolve(a.dev, write=True)
    build_dir, encrypt, erase = _flash_target(c, a)
    before = known = None
    if _waits_after_write(a):
        before, known = _now_cursor(c, board), c.crash_snapshot(board.key)
    r = _flash(c, out, board, build_dir, encrypt, erase)
    r["board"] = board.label
    if not _waits_after_write(a):
        return out.emit(r, _human_kv)
    with _after_written(r):
        ready = c.wait_ready(board)
    if ready is None:
        out.log("la placa no volvió a monitoring todavía; verifico igual")
    return _after_write(c, a, out, board, r.get("cursor") or before, r, known)


def _human_test(r: dict) -> None:
    for t in r.get("tests") or []:
        where = f" ({t['file']}:{t['line']})" if t.get("file") and t["result"] != "pass" else ""
        msg = f": {t['message']}" if t.get("message") and t["result"] != "pass" else ""
        print(f"{t['result']:<8} ({t['number']}) {t['name']}{where}{msg}")
    for c in r.get("cases") or []:
        stages = f"  [{len(c['stages'])} etapas]" if c.get("stages") else ""
        print(f"({c['number']}) {c['name']} {''.join('[' + t + ']' for t in c['tags'])}{stages}")
    s = r.get("summary")
    if s:
        print(f"== {s['total']} tests: {s['pass']} pass, {s['failed']} fallaron "
              f"({s['fail']} fail, {s['timeout']} timeout, {s['panic']} panic), "
              f"{s['ignored'] + s['skipped']} salteados", file=sys.stderr)


def cmd_test(c: lib.Client, a, out: Out) -> int:
    """Corre un test app de Unity (ESP-IDF) y devuelve el resultado por test (client/unity_runner.py)."""
    _validate(a)
    case_timeout = lib.parse_duration(a.timeout_test, "--timeout-test")
    board = c.resolve(a.dev, write=True)
    build_dir, encrypt, erase = _flash_target(c, a)
    info = {"board": board.label, "mac": board.mac, "sn": board.sn, "build_dir": str(build_dir),
            **unity.project_info(build_dir)}

    if not a.no_flash:
        before, known = _now_cursor(c, board), c.crash_snapshot(board.key)
        f = _flash(c, out, board, build_dir, encrypt, erase)
        c.wait_ready(board)
        v = c.verify(board, f.get("cursor") or before, window_s=0.0, until=unity.PRESS_ENTER,
                     timeout_s=lib.VERIFY_TIMEOUT_S, known=known)
        if not v["ok"]:
            return out.emit({"ok": False, "error": v.get("error") or "unexpected", **info,
                             "message": f"el test app no llegó al menú de Unity: {v.get('message') or ''}".rstrip(),
                             "verify": {k: x for k, x in v.items() if k != "events"}})

    runner = unity.Runner(c, board, case_timeout, on_progress=out.log)
    cases = runner.menu()
    if not cases:
        return out.emit({"ok": False, "error": "unexpected", **info,
                         "message": "el menú de Unity no listó ningún test (¿el componente de los tests sin "
                                    "WHOLE_ARCHIVE?)"})
    chosen = unity.select(cases, unity.parse_tags(a.tags))
    if a.list:
        return out.emit({"ok": True, **info, "cases": [dataclasses.asdict(x) for x in chosen]}, _human_test)
    if not chosen:
        return out.emit({"ok": False, "error": "not_found", **info,
                         "message": f"ningún test tiene las tags {a.tags}"})

    reporter = unity.Reporter(c, board, runner.stale_s(chosen), on_warn=out.log)
    reporter.start(len(chosen), info.get("project_name"), c.config.me)
    aborted = None
    try:
        results = runner.run(chosen, reporter)
    except EspbenchError as e:
        # Lo que ya corrió no se tira: sale en el JSON y en el JUnit, con el error que cortó la corrida.
        reporter.end("aborted", e.message)
        results, aborted = runner.results, e
    except BaseException as e:
        reporter.end("aborted", getattr(e, "message", None) or type(e).__name__)
        raise
    else:
        reporter.end()
    summary = unity.summarize(results)
    if a.junit:
        unity.junit(results, pathlib.Path(a.junit), suite=info.get("project_name") or board.label,
                    properties={k: info.get(k) for k in ("board", "mac", "sn", "project_name", "project_version",
                                                         "idf_ver", "target")})
    r = {"ok": summary["failed"] == 0 and aborted is None, **info, "summary": summary, "tests": results}
    if aborted is not None:
        r.update({"error": aborted.error, "message": f"corrida cortada después de {len(results)} de {len(chosen)} "
                                                     f"tests: {aborted.message}", "aborted": True})
    elif summary["failed"]:
        r.update({"error": "tests_failed", "message": f"{summary['failed']} de {summary['total']} tests fallaron"})
    return out.emit(r, _human_test)


def cmd_reset(c: lib.Client, a, out: Out) -> int:
    _validate(a)
    if a.bootloader and _waits_after_write(a):
        raise EspbenchError("bad_request", "--bootloader no se combina con --verify/--until")
    board = c.resolve(a.dev, write=True)
    before = known = None
    if _waits_after_write(a):
        before, known = _now_cursor(c, board), c.crash_snapshot(board.key)
    s = c.command(board, "bootloader" if a.bootloader else "reset")
    r = {"ok": True, "board": board.label, "command": s.get("command"), "cursor": s.get("cursor")}
    return _after_write(c, a, out, board, s.get("cursor") or before, r, known)


def cmd_reserve(c: lib.Client, a, out: Out) -> int:
    _validate(a)
    board = c.resolve(a.dev, write=True)
    r = c.reserve(board, int(lib.parse_duration(a.ttl, "--ttl")))
    return out.emit({"ok": True, "board": board.label, "tty": board.tty, "user": r.get("user"),
                     "expires": r.get("expires")}, _human_kv)


def cmd_release(c: lib.Client, a, out: Out) -> int:
    if not a.dev:
        raise EspbenchError("bad_request", "release <dev> (o --agent <nombre> / --all para lo de tus agentes)")
    board = c.resolve(a.dev, write=True)
    r = c.release(board)
    return out.emit({"ok": True, "board": board.label, "message": r.get("message")}, _human_kv)


def cmd_restart_session(c: lib.Client, a, out: Out) -> int:
    # El proceso puede estar caído (justo para eso es): alcanza con que la Pi conozca el tty
    board = c.resolve(a.dev, write=False, need_mac=False)
    if not board.tty:
        raise EspbenchError("not_found", f"no hay placa '{a.dev}' en la Pi")
    c.restart_session(board)
    return out.emit({"ok": True, "board": board.label, "tty": board.tty}, _human_kv)


def _discover(cfg: lib.Config, a, out: Out, found: "lib.Benches") -> None:
    """Sin host: `ls` / `events --all` van a todos los benches (a.multi); un
    comando con <dev> va al bench donde está la placa (cfg.host) y la nombra por
    su MAC (lo que se pidió puede ser `<dev>@<bench>`)."""
    if a.fn in (cmd_ls, cmd_pick, cmd_props, cmd_wifi, cmd_mine) or (a.fn is cmd_events and getattr(a, "all", False)):
        a.multi = [(b, lib.Client(lib.config_for_bench(cfg, b), log=out.log)) for b in found.list()]
        if a.fn is cmd_props and not a.multi:
            raise EspbenchError("not_found", f"no se encontró ningún bench. {found.why_empty()}")
        return
    if not getattr(a, "dev", None):
        return
    bench, d = found.locate(a.dev)
    cfg.token = lib.config_for_bench(cfg, bench).token
    cfg.host = bench.url
    cfg.sources["host"] = f"bench:{bench.name}"
    a.dev = d.get("mac") or d.get("tty_name")
    out.extra["bench"] = bench.name


# ---------- argumentos ----------

COMMAND_GROUPS = """comandos por flujo:
  buscar      benches, ls, pick, status, who, mine
  usar        reserve, flash, send, reset, test, release
  mirar       events, logs (-f para seguir), open
  etiquetar   note, set (propiedades de una placa), props (catálogo del bench)
  reparar     ack, restart-session, wifi
  usuarios    whoami, register, login, users (add, list, push)
  agentes     agent start|ping|stop, agents, release --agent/--all

`espbench <comando> -h` para el detalle de cada uno."""


def _users_args(a) -> None:
    """`users role <u> <rol>` o `users add <u> --role <rol>`; los que necesitan usuario lo piden acá."""
    a.role = a.role or getattr(a, "role_opt", None)
    if a.op not in ("list", "push") and not a.name:
        raise EspbenchError("bad_request", f"users {a.op} necesita el usuario (mode: optional|required)")
    if a.op == "role" and not a.role:
        raise EspbenchError("bad_request", "users role <usuario> <rol>")


def build_parser() -> argparse.ArgumentParser:
    # Los comunes valen antes o después del subcomando (SUPPRESS: el del subcomando no pisa al de arriba)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="salida JSON (un objeto)")
    common.add_argument("--host", default=argparse.SUPPRESS, help="host de la Pi (host[:puerto], default 8080)")
    common.add_argument("--profile", default=argparse.SUPPRESS, help="perfil de ~/.config/espbench.json")
    common.add_argument("--bench", default=argparse.SUPPRESS,
                        help="solo ese bench (discovery por Tailscale/config, ignora ESPBENCH_HOST y el perfil)")
    common.add_argument("--expect-panic", action="store_true", default=argparse.SUPPRESS,
                        help="un panic en la ventana es el resultado buscado (exit 0)")

    p = argparse.ArgumentParser(prog="espbench", parents=[common], formatter_class=argparse.RawDescriptionHelpFormatter,
                                description="espbench para agentes: placas ESP32 en una Pi (ver client/agent/SKILL.md)",
                                epilog=COMMAND_GROUPS)
    sub = p.add_subparsers(dest="cmd", metavar="COMANDO")
    sub.required = True

    def add(name, fn, help_, dev=True):
        sp = sub.add_parser(name, parents=[common], help=help_)
        sp.set_defaults(fn=fn)
        if dev:
            sp.add_argument("dev", help="device_key, SN, MAC o tty (sin host: también <dev>@<bench>)")
        return sp

    def encrypt_flags(sp):
        """`--encrypt` / `--no-encrypt` (flash y test). Sin ninguno, `encrypt` sale del .flashcfg.json que se encuentre
        desde el directorio actual (default true). Explícito le gana: quien llama sabe si el build es cifrado
        (flasher_args.json) y no tiene por qué depender de dónde se lo corre. Flashear en plano una placa con flash
        encryption la deja en loop en el ROM."""
        enc = sp.add_mutually_exclusive_group()
        enc.add_argument("--encrypt", dest="encrypt", action="store_true", default=None)
        enc.add_argument("--no-encrypt", dest="encrypt", action="store_false", default=None)

    def waits(sp, timeout_help="espera máxima (default 30s)"):
        sp.add_argument("--until", help="evento (boot, panic, flash...), 're:<regex>', texto, o idle:<dur>")
        sp.add_argument("--timeout", help=timeout_help)
        sp.add_argument("--for", dest="for_", metavar="D", help="ventana fija (firmware que nunca queda idle)")
        sp.add_argument("--max-lines", type=int, help="tope de líneas (default 200; cabeza + cola)")

    add("benches", cmd_benches, "benches encontrados (Tailscale + ~/.config/espbench-benches.json)", dev=False)

    sp = add("ls", cmd_ls, "placas de la Pi (sin host: de todos los benches)", dev=False)
    sp.add_argument("--all", action="store_true", help="incluye las que todavía no tienen MAC")
    sp.add_argument("--where", action="append", metavar="CAT=VALOR",
                    help="filtro por propiedad (repetible: todas), ej. chip=esp32-s3; 'estado=' = sin estado")
    sp.add_argument("--free", action="store_true", help="solo disponibles (sin lock ajeno, sin estado no-tocar/roto)")
    sp.add_argument("--location", metavar="TEXTO",
                    help="solo benches cuya ubicación contiene TEXTO (sin mayúsculas; '' = sin ubicación)")

    sp = add("pick", cmd_pick, "la primera placa libre que cumple --where, en cualquier bench", dev=False)
    sp.add_argument("--where", action="append", metavar="CAT=VALOR", help="propiedad requerida (repetible: todas)")
    sp.add_argument("--reserve", action="store_true", help="además la reserva (si otro la toma, la siguiente)")
    sp.add_argument("--include-mine", action="store_true", help="también las que ya tengo reservadas")
    sp.add_argument("--ttl", default="30m", help="vencimiento de la reserva (default 30m)")
    sp.add_argument("--wait", metavar="D", help="sin placa libre: esperar hasta D en la cola de bench-master "
                                                "(ESPBENCH_MASTER) y reservarla apenas se libere (implica --reserve)")

    sp = add("note", cmd_note, "nota de la placa (aviso: \"testeando, no tocar\"); con la placa reservada se borra "
                               "al liberarla o vencer la reserva; libre, queda")
    sp.add_argument("text", nargs="?", help="texto (hasta 200 caracteres)")
    sp.add_argument("--clear", action="store_true", help="borra la nota")
    sp.add_argument("--ttl", metavar="D", help="vence en D (1m a 30d), haya reserva o no")
    sp.add_argument("--keep", action="store_true", help="para siempre, aunque la placa esté reservada")

    sp = add("set", cmd_set, "propiedades de la placa: cat=valor, cat+=valor, cat-=valor, cat= (quitar)")
    sp.add_argument("ops", nargs="*", metavar="CAT=VALOR")

    sp = add("props", cmd_props, "catálogo de propiedades; add/rm de valores", dev=False)
    sp.add_argument("action", nargs="?", metavar="add|rm")
    sp.add_argument("args", nargs="*", metavar="CATEGORIA VALOR")
    sp.add_argument("--label")
    sp.add_argument("--desc")
    sp.add_argument("--warn", action="store_true", help="(estado) estilo de advertencia")
    sp.add_argument("--exclude-pick", action="store_true", help="(estado) pick / ls --free no la eligen")

    sp = add("wifi", cmd_wifi, "WiFi del banco para las placas: estado, on [--for D], off", dev=False)
    sp.add_argument("action", nargs="?", metavar="on|off")
    sp.add_argument("--for", dest="for_", metavar="D", help="con on: cuánto queda prendida (default 8 h, máx 12h)")

    add("status", cmd_status, "estado, salud y últimos eventos de una placa")
    add("who", cmd_who, "quién tiene el lock / la reserva")
    sp = add("mine", cmd_mine, "mis placas tomadas (reservas y locks) en todos los benches", dev=False)
    sp.add_argument("--agents", action="store_true", help="también las de mis agentes (<usuario>-<tarea>, <usuario>/<agente>)")
    sp = add("open", cmd_open, "abre el monitor de la placa en el navegador (por el master con ESPBENCH_MASTER)")
    sp.add_argument("--print", dest="print_only", action="store_true", help="solo la URL, sin abrir el navegador")
    sp = add("ack", cmd_ack, "ACK: da por vistos los panics de la placa hasta ahora (los contadores siguen)")
    sp.add_argument("--note", "-m", help="qué pasó: 'esperado, probando OTA', 'bug conocido, <issue>', 'atendido: ...'")

    sp = add("events", cmd_events, "eventos de una placa (o de todas con --all)", dev=False)
    sp.add_argument("dev", nargs="?", help="device_key, SN, MAC o tty")
    sp.add_argument("--all", action="store_true", help="todas las placas de /api/devices")
    sp.add_argument("--type", help="tipos separados por coma (boot,panic,flash,send,...)")
    sp.add_argument("--since", help="anchor (session, boot~1, 5m, 16:02, c:<cursor>)")
    sp.add_argument("--limit", type=int, help="los últimos N (default 50)")

    sp = add("logs", cmd_logs, "rango del log (con espera opcional)")
    sp.add_argument("--since", help="anchor de inicio (default session)")
    sp.add_argument("--around", help="evento: del boot anterior al siguiente")
    sp.add_argument("--before", type=int, help="con --around: líneas antes")
    sp.add_argument("--after", type=int, help="con --around: líneas después")
    sp.add_argument("--grep", help="regex sobre lo que se muestra")
    sp.add_argument("--src", choices=("serial", "taglog", "all"), help="origen de las líneas")
    sp.add_argument("--cat", help="solo esas categorías, separadas por coma (celular,controlador,nube,wifi-ble,"
                                  "sistema,ota,memoria,banco,otros: las del bench, GET /api/log-categories)")
    sp.add_argument("--level", help="solo esos niveles: E, W, I (I incluye D y V), separados por coma")
    sp.add_argument("-f", "--follow", action="store_true", help="como tail -f: sigue mostrando lo nuevo hasta Ctrl-C (sin --json)")
    waits(sp)

    sp = add("send", cmd_send, "manda texto a la consola serie")
    sp.add_argument("text")
    sp.add_argument("--no-enter", action="store_true", help="sin Enter al final")
    waits(sp)

    sp = add("flash", cmd_flash, "flashea el build dir (flasher_args.json)")
    sp.add_argument("--build-dir", default="build", help="default build (relativo al project_root)")
    encrypt_flags(sp)
    sp.add_argument("--erase", action="store_true")
    sp.add_argument("--verify", nargs="?", const="10s", metavar="D",
                    help="espera el primer boot y una ventana de asentamiento D (default 10s)")
    sp.add_argument("--until", help="además, espera X después del boot")
    sp.add_argument("--timeout", help="espera máxima del boot / until (default 60s)")
    sp.add_argument("--max-lines", type=int)

    sp = add("reset", cmd_reset, "reset (o bootloader) por el monitor")
    sp.add_argument("--bootloader", action="store_true", help="reset a modo download")
    sp.add_argument("--verify", nargs="?", const="10s", metavar="D")
    sp.add_argument("--until")
    sp.add_argument("--timeout")
    sp.add_argument("--max-lines", type=int)

    sp = add("test", cmd_test, "corre un test app de Unity (ESP-IDF) y devuelve el resultado por test")
    sp.add_argument("--build-dir", default="build", help="el test app compilado (default build)")
    encrypt_flags(sp)
    sp.add_argument("--tags", help='solo los tests con todas esas tags: "[ota][modem]" o ota,modem')
    sp.add_argument("--timeout-test", default="300s", help="tope por test (default 300s); uno colgado falla solo")
    sp.add_argument("--junit", metavar="ARCHIVO", help="además, el resultado en JUnit XML")
    sp.add_argument("--no-flash", action="store_true", help="la placa ya tiene el test app")
    sp.add_argument("--list", action="store_true", help="lista los tests que correría, sin correrlos")

    sp = add("reserve", cmd_reserve, "reserva la placa (bloquea send/reset ajenos)")
    sp.add_argument("--ttl", default="30m", help="vencimiento (default 30m)")
    sp = add("release", cmd_release, "suelta la reserva / el lock (--agent/--all: lo de tus agentes)", dev=False)
    sp.add_argument("dev", nargs="?", help="device_key, SN, MAC o tty")
    sp.add_argument("--agent", metavar="NOMBRE", help="lo de tu agente NOMBRE, en todos los benches")
    sp.add_argument("--all", action="store_true", help="lo de todos tus agentes, en todos los benches")
    add("restart-session", cmd_restart_session, "reiniciar sesión: relanza el proceso de la placa en la Pi")

    add("whoami", cmd_whoami, "quién soy (usuario/agente, y por Tailscale) y en qué benches, con qué rol", dev=False)
    sp = add("register", cmd_register, "pedir acceso en bench-master con tu identidad de Tailscale", dev=False)
    sp.add_argument("name", nargs="?", help="usuario propuesto (default: la parte local de tu login de Tailscale)")
    sp.add_argument("--note", help="para el admin (\"soy de electrónica\")")
    sp.add_argument("--wait", nargs="?", const="1h", metavar="D", help="esperar la aprobación (default 1h)")
    sp = add("login", cmd_login, "guardar tu clave en el almacén seguro del sistema (keyring)", dev=False)
    sp.add_argument("name", help="tu usuario")
    sp.add_argument("--key-stdin", action="store_true", help="leer la clave de stdin (sin preguntar)")
    sp = add("agent", cmd_agent, "sesión de agente: start <nombre> [--purpose], ping, stop", dev=False)
    sp.add_argument("op", choices=("start", "ping", "stop"))
    sp.add_argument("name", nargs="?", help="con start: el nombre del agente (ESPBENCH_AGENT)")
    sp.add_argument("--purpose", help="con start: para qué (lo ve el dueño en el master)")
    add("agents", cmd_agents, "mis sesiones de agente y sus placas, en todos los benches", dev=False)
    sp = add("users", cmd_users, "usuarios: users.json local del admin y push a los benches", dev=False)
    sp.add_argument("op", choices=("add", "list", "push", "reset", "rm", "role", "mode", "disable", "enable"))
    sp.add_argument("name", nargs="?", help="usuario (mode: optional|required)")
    sp.add_argument("role", nargs="?", help="con role: user|admin|archiver|scheduler")
    sp.add_argument("--role", dest="role_opt", help="con add: rol (default user)")
    sp.add_argument("--name", dest="display", help="con add: nombre para mostrar")
    sp.add_argument("--direct", action="store_true", help="con push: a cada bench, no por bench-master")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    argv = list(argv if argv is not None else sys.argv[1:])
    as_json = "--json" in argv
    try:
        a = parser.parse_args(argv)
    except SystemExit as e:
        if e.code in (0, None):
            return 0
        if as_json:
            print(json.dumps({"ok": False, "error": "bad_request", "message": "argumentos inválidos (ver --help)"}))
        return 1
    a.json = getattr(a, "json", False)
    a.expect_panic = getattr(a, "expect_panic", False)
    a.multi = None
    out = Out(a.json)
    try:
        cfg = lib.Config.load(host=getattr(a, "host", None), profile=getattr(a, "profile", None),
                              device=getattr(a, "dev", None))
        if a.fn is cmd_release and (getattr(a, "agent", None) or getattr(a, "all", False)):
            a.fn = cmd_release_agents
        if a.fn in (cmd_benches, cmd_whoami, cmd_users, cmd_agent, cmd_agents, cmd_release_agents, cmd_register,
                    cmd_login):
            if a.fn is cmd_users:
                _users_args(a)
            return a.fn(cfg, a, out)
        bench = getattr(a, "bench", None)
        if bench is not None:
            if getattr(a, "host", None):
                raise EspbenchError("bad_request", "--host y --bench no van juntos")
            cfg.host = None
        if cfg.discovery:
            _discover(cfg, a, out, lib.Benches(only=bench, config=cfg))
        client = lib.Client(cfg, log=out.log)
        return a.fn(client, a, out)
    except EspbenchError as e:
        return out.emit(e.to_dict())
    except KeyboardInterrupt:
        return 130
    except Exception as e:      # el contrato también vale para lo imprevisto
        return out.emit({"ok": False, "error": "unexpected", "message": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    sys.exit(main())
