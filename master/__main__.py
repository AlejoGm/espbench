"""python -m master  (o master/bench-master, que además arma el venv)."""
import argparse
import os
import pathlib
import threading
import webbrowser

import uvicorn

from master.app import LOCAL_HOSTS, BenchCache, create_app

MASTER_USER = "benchmaster"


def bench_authorization(key_file=None, env=None):
    """El Bearer con que el master lee los benches (spec bench-v3 §4.5 y §7.4): el usuario `benchmaster` (rol
    archiver). La clave sale de --users-key-file (una línea: la clave, o `usuario:clave`) o de ESPBENCH_MASTER_KEY.
    None sin clave (benches sin users.json, o en optional: se leen como siempre)."""
    env = os.environ if env is None else env
    text = ""
    if key_file:
        text = pathlib.Path(key_file).read_text(encoding="utf-8").strip()
    elif env.get("ESPBENCH_MASTER_KEY"):
        text = env["ESPBENCH_MASTER_KEY"].strip()
    if not text:
        return None
    user, sep, key = text.partition(":")
    return f"Bearer {user}:{key}" if sep else f"Bearer {MASTER_USER}:{text}"


def allowed_hosts(host: str, extra=()) -> "set | None":
    """Hosts que acepta el guard (app._OnlyFromThisPage): localhost, el --host y los --allow-host (el nombre
    del bench que lo corre: `sensibox`, `sensibox.<tailnet>.ts.net`). Con --host 0.0.0.0 / :: no hay chequeo
    de Host (queda el de Origin): ahí cualquiera de la red llega a las consolas."""
    if host in ("0.0.0.0", "::"):
        return None
    names = {h.strip().lower() for item in extra for h in item.split(",") if h.strip()}
    return LOCAL_HOSTS | {host} | names


def main():
    ap = argparse.ArgumentParser(prog="bench-master", description="Todos los benches de espbench en un solo lugar")
    ap.add_argument("--host", default="127.0.0.1",
                    help="default 127.0.0.1: el proxy expone la consola serie de todos los benches, sin auth")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--poll", type=float, default=5.0, help="segundos entre scans de benches")
    ap.add_argument("--open", action="store_true", help="abrir el navegador")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NOMBRE[,NOMBRE]",
                    help="otros nombres con los que se entra (corriendo en un bench: su nombre de Tailscale)")
    ap.add_argument("--users-file", default=os.environ.get("ESPBENCH_MASTER_USERS")
                    or str(pathlib.Path.home() / ".config" / "espbench-master-users.json"),
                    help="copia de users.json del master (la escribe `espbench users push`)")
    ap.add_argument("--users-key-file", help="clave del usuario benchmaster para leer los benches "
                                             "(o ESPBENCH_MASTER_KEY)")
    args = ap.parse_args()
    if args.open:
        url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    allowed = allowed_hosts(args.host, args.allow_host)
    cache = BenchCache(authorization=bench_authorization(args.users_key_file))
    uvicorn.run(create_app(cache=cache, poll_s=args.poll, allowed_hosts=allowed, users_file=args.users_file),
                host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
