#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
users.py — usuarios fijos del bench: meta/users.json (docs/specs/bench-v3.md §4.1).

    {"version": 7, "mode": "optional"|"required", "updated": "...", "updated_by": "alejo",
     "users": {"alejo": {"role": "admin", "tailscale": ["alejo@sensify.com"], "name": "Alejo", "avatar": {...}},
               "benchmaster": {"key_sha256": "...", "role": "master"}}}

- Sin el archivo: auth como siempre (api_token y el par lock_user/lock_token).
- Las personas (user, admin) entran solo por Tailscale (D15, y desde 2026-12-09 sin clave): su login va en
  `tailscale`. Solo las cuentas de sistema (common.SYSTEM_ROLES: master, archiver, scheduler) tienen clave, aleatoria
  (192 bits) y guardada como sha256 (D1). `verify` compara en tiempo constante, también cuando el usuario no existe.
  Un archivo de antes con hashes de personas se lee igual: common.validate_users_doc los descarta.
- Se relee por pedido (como auth.py): `load` mira el mtime y solo vuelve a parsear si cambió. Crearlo o cambiarlo no
  requiere reiniciar nada. Un archivo roto o ilegible es `UsersConfigError`: falla cerrado, nunca "sin usuarios".
- Escrituras (PUT /api/users, `espbench-admin users`): con flock en meta/users.json.lck, temp + os.replace. El
  formato y los cambios (alta, reset, baja, rol, modo) viven en common.py: los comparte el CLI (`espbench users`).

CLI (lo llama `espbench-admin users`, como root):

    python -m server.users add <usuario> [--role user|admin|archiver|scheduler] [--name "Nombre"]  # sistema: clave
    python -m server.users list [--json]
    python -m server.users reset|rm|disable|enable <usuario>
    python -m server.users role <usuario> <rol>
    python -m server.users mode optional|required
    python -m server.users add <usuario> --tailscale <login>              # la persona, por Tailscale
    python -m server.users tailscale <usuario> [<login>...]
    python -m server.users import <users.json>                            # bootstrap D15: sin mirar la versión
"""
import contextlib
import datetime as dt
import fcntl
import hmac
import json
import os
import pathlib
import sys
import tempfile
import threading
from typing import Optional, Tuple

# common.py: en la Pi está en /opt/esp (al lado de server/); en el repo, en la raíz (los tests la ponen en el path)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import common  # noqa: E402
from common import UsersError  # noqa: E402,F401  (re-export)
from server import paths, taglog  # noqa: E402

TAG = "users"

_DUMMY_SHA = "0" * 64
_cache_lock = threading.Lock()
_cache: dict = {"key": None, "doc": None}


class UsersConfigError(Exception):
    """users.json existe pero no se puede leer o no es válido. Falla cerrado."""


class StaleVersion(Exception):
    """PUT /api/users con una `version` que no es mayor que la del bench."""

    def __init__(self, have: int, got: int):
        super().__init__(f"el bench ya tiene la versión {have} de users.json (llegó la {got}): "
                         "un push viejo no pisa uno nuevo")
        self.have, self.got = have, got


def _now() -> str:
    return dt.datetime.now().astimezone().replace(microsecond=0).isoformat()


def load() -> Optional[dict]:
    """El documento validado, o None si no hay archivo. UsersConfigError si está roto o ilegible."""
    path = paths.users_file()
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise UsersConfigError(f"no se pudo leer {path}: {e}")
    key = (str(path), st.st_mtime_ns, st.st_size, st.st_ino)
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["doc"]
    try:
        doc = common.validate_users_doc(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise UsersConfigError(f"{path} roto o ilegible: {e}")
    with _cache_lock:
        _cache["key"], _cache["doc"] = key, doc
    return doc


def mode() -> Optional[str]:
    """None sin archivo; "optional" o "required". Un archivo roto cuenta como "required" (falla cerrado)."""
    try:
        doc = load()
    except UsersConfigError:
        return "required"
    return doc["mode"] if doc else None


def verify(doc: dict, name: str, key: str) -> Optional[dict]:
    """La entrada de la cuenta de sistema si la clave es la suya (deshabilitado incluido: lo decide quien llama), o
    None. Una persona nunca: entra por Tailscale. Tiempo constante: con un usuario que no existe se compara igual
    contra un hash de mentira."""
    entry = doc["users"].get(name) if isinstance(name, str) else None
    expected = (entry or {}).get("key_sha256") or _DUMMY_SHA       # sin clave (solo Tailscale, D15): nunca
    given = common.hash_user_key(key if isinstance(key, str) else "")
    ok = hmac.compare_digest(given.encode("ascii"), expected.encode("ascii"))
    if not ok or entry is None or not entry.get("key_sha256") or entry.get("role") not in common.SYSTEM_ROLES:
        return None
    return entry


# ---------- escritura ----------

@contextlib.contextmanager
def _exclusive():
    path = paths.users_file().with_name("users.json.lck")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o666)
    try:
        try:
            os.fchmod(fd, 0o666)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(doc: dict) -> None:
    """Atómico. 644: lo lee el api y el proceso de cada placa; lo reemplaza el api (meta/ es suyo) o root. Escrito
    por root (espbench-admin), queda del dueño de meta/ para que el api lo siga pudiendo reemplazar."""
    path = paths.users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".users.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        if os.geteuid() == 0:
            st = path.parent.stat()
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def replace(new_doc, by: Optional[str] = None) -> dict:
    """PUT /api/users: el documento entero, solo si su `version` es mayor que la que hay (StaleVersion si no).
    UsersError si no es válido. Devuelve lo que quedó escrito."""
    doc = common.validate_users_doc(new_doc)
    with _exclusive():
        try:
            cur = load()
        except UsersConfigError:
            cur = None          # uno roto se puede reemplazar entero
        if cur is not None and doc["version"] <= cur["version"]:
            raise StaleVersion(cur["version"], doc["version"])
        _write(doc)
    taglog.info(TAG, f"users.json v{doc['version']} ({len(doc['users'])} usuarios, mode {doc['mode']})"
                     + (f" por {by}" if by else ""))
    return doc


def change(op: str, name: str, role: Optional[str] = None, by: Optional[str] = None,
           display: Optional[str] = None, tailscale=None, with_key=None) -> Tuple[dict, Optional[str]]:
    """add | reset | rm | role | disable | enable | mode sobre el archivo (lo crea en `optional` si no existe).
    Devuelve (documento, clave nueva o None): solo una cuenta de sistema tiene clave, y se muestra una sola vez."""
    with _exclusive():
        cur = load() or common.empty_users_doc()
        doc, key = common.users_change(cur, op, name, role=role, by=by, now=_now(), display=display,
                                       tailscale=tailscale)
        _write(doc)
    taglog.info(TAG, f"users {op} {name}" + (f" ({role})" if role else "") + f" → v{doc['version']}")
    return doc, key


def import_file(path, by: Optional[str] = None) -> dict:
    """`espbench-admin users import <archivo>` (root, en la Pi): reemplaza users.json por ese, **sin** mirar la
    versión. Es el paso único del bootstrap de D15: un bench con un users.json que no tiene al usuario `master` no
    le acepta el push a bench-master; con el users.json del master (que sí lo tiene) importado, los siguientes los
    hace el master solo."""
    doc = common.validate_users_doc(json.loads(pathlib.Path(path).read_text(encoding="utf-8")))
    with _exclusive():
        _write(doc)
    taglog.info(TAG, f"users.json importado de {path}: v{doc['version']}" + (f" por {by}" if by else ""))
    return doc


# ---------- CLI (espbench-admin users) ----------

def _print_list(doc: Optional[dict]) -> None:
    if doc is None:
        print(f"No hay {paths.users_file()}: el bench usa el api_token y el par lock_user/lock_token, como siempre.")
        return
    print(f"users.json v{doc['version']} · mode {doc['mode']}"
          + (f" · {doc['updated']} por {doc['updated_by']}" if doc.get("updated") else ""))
    for name, u in sorted(doc["users"].items()):
        ts = ", ".join(u.get("tailscale") or [])
        print(f"  {name:<20} {u['role']:<10} {u.get('name') or ''}{'  (deshabilitado)' if u.get('disabled') else ''}"
              + (f"  tailscale: {ts}" if ts else "")
              + ("  (sin login de Tailscale: no puede entrar)" if not ts and u["role"] not in common.SYSTEM_ROLES
                 else ""))


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="espbench-admin users", description="usuarios del bench (meta/users.json)")
    sub = ap.add_subparsers(dest="op", required=True)
    sp = sub.add_parser("add", help="alta: una persona con su login de Tailscale; una cuenta de sistema imprime su "
                                    "clave una sola vez")
    sp.add_argument("name")
    sp.add_argument("--role", default="user", choices=common.USER_ROLES)
    sp.add_argument("--name", dest="display", help="nombre para mostrar")
    sp.add_argument("--tailscale", action="append", metavar="LOGIN", help="login de Tailscale de la persona (D15)")
    sp.add_argument("--no-key", action="store_true", help=argparse.SUPPRESS)    # de antes: las personas ya no tienen
    sp = sub.add_parser("tailscale", help="los logins de Tailscale de un usuario (reemplaza; sin logins, los saca)")
    sp.add_argument("name")
    sp.add_argument("logins", nargs="*")
    sp = sub.add_parser("import", help="reemplaza users.json por un archivo, sin mirar la versión (bootstrap D15)")
    sp.add_argument("file")
    sp = sub.add_parser("list", help="usuarios y roles (sin claves)")
    sp.add_argument("--json", action="store_true")
    for op, help_ in (("reset", "clave nueva de una cuenta de sistema (la vieja deja de valer)"), ("rm", "baja"),
                      ("disable", "deshabilitar sin borrar"), ("enable", "volver a habilitar")):
        sub.add_parser(op, help=help_).add_argument("name")
    sp = sub.add_parser("role", help="cambiar el rol")
    sp.add_argument("name")
    sp.add_argument("role", choices=common.USER_ROLES)
    sp = sub.add_parser("mode", help="optional (migración: lo de antes sigue andando) o required (todo con usuario)")
    sp.add_argument("mode", choices=common.USERS_MODES)
    a = ap.parse_args(argv)
    by = os.environ.get("SUDO_USER") or "espbench-admin"
    try:
        if a.op == "list":
            doc = load()
            if a.json:
                print(json.dumps(common.users_public(doc) if doc else None, ensure_ascii=False, indent=2))
            else:
                _print_list(doc)
            return 0
        if a.op == "mode":
            doc, _ = change("mode", a.mode, by=by)
            print(f"mode {doc['mode']} (users.json v{doc['version']})")
            return 0
        if a.op == "import":
            doc = import_file(a.file, by=by)
            print(f"users.json importado: v{doc['version']} ({len(doc['users'])} usuarios, mode {doc['mode']})")
            return 0
        logins = getattr(a, "logins", None) if a.op == "tailscale" else getattr(a, "tailscale", None)
        doc, key = change(a.op, a.name, role=getattr(a, "role", None), by=by, display=getattr(a, "display", None),
                          tailscale=logins)
    except (UsersError, UsersConfigError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{a.op} {a.name}: users.json v{doc['version']} (mode {doc['mode']})")
    if key:
        print(f"\nClave de {a.name} (se muestra una sola vez):\n\n    {key}\n")
        print("Es de una cuenta de sistema (bench-master): va en su --users-key-file, no en el CLI de una persona.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
