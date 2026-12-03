"""python -m master  (o master/bench-master, que además arma el venv)."""
import argparse
import os
import pathlib
import sys
import threading
import webbrowser

import uvicorn

from master import archive
from master.app import LOCAL_HOSTS, BenchCache, create_app

MASTER_USER = "benchmaster"


def bench_authorization(key_file=None, env=None, env_key="ESPBENCH_MASTER_KEY", user=MASTER_USER):
    """El Bearer con que el master lee los benches (spec bench-v3 §4.5 y §7.4): el usuario `benchmaster` (rol
    archiver). La clave sale de --users-key-file (una línea: la clave, o `usuario:clave`) o de ESPBENCH_MASTER_KEY.
    None sin clave (benches sin users.json, o en optional: se leen como siempre)."""
    env = os.environ if env is None else env
    text = ""
    if key_file:
        text = pathlib.Path(key_file).read_text(encoding="utf-8").strip()
    elif env.get(env_key):
        text = env[env_key].strip()
    if not text:
        return None
    default_user = user
    user, sep, key = text.partition(":")
    return f"Bearer {user}:{key}" if sep else f"Bearer {default_user}:{text}"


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
    ap.add_argument("--scheduler-key-file", help="clave del usuario de rol scheduler (la cola de espera pone los "
                                                 "holds; `usuario:clave`, o la clave del usuario `scheduler`; o "
                                                 "ESPBENCH_MASTER_SCHEDULER_KEY)")
    ap.add_argument("--users-key-file", help="clave del usuario benchmaster para leer los benches "
                                             "(o ESPBENCH_MASTER_KEY)")
    ap.add_argument("--archive-dir", default=archive.DEFAULT_DIR,
                    help=f"dónde guarda el archivo de los benches (default {archive.DEFAULT_DIR})")
    ap.add_argument("--archive-days", type=int, default=archive.DEFAULT_DAYS,
                    help=f"retención de sesiones y jobs archivados (default {archive.DEFAULT_DAYS} días)")
    ap.add_argument("--archive-auth-file", metavar="ARCHIVO",
                    help=f"valor del header Authorization para los benches (si no, ${archive.AUTH_ENV})")
    ap.add_argument("--no-archive", action="store_true", help="no archivar (sigue leyendo el archivo que haya)")
    ap.add_argument("--admin", default=os.environ.get("ESPBENCH_MASTER_ADMIN"), metavar="LOGIN",
                    help="login de Tailscale de un admin (bootstrap D15: si nadie lo tiene, entra como admin; "
                         "o ESPBENCH_MASTER_ADMIN)")
    args = ap.parse_args()
    if args.open:
        url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    allowed = allowed_hosts(args.host, args.allow_host)
    bench_auth = bench_authorization(args.users_key_file)
    cache = BenchCache(authorization=bench_auth)
    archiver = None if args.no_archive else make_archiver(args, cache, bench_auth)
    scheduler = bench_authorization(args.scheduler_key_file, env_key="ESPBENCH_MASTER_SCHEDULER_KEY", user="scheduler")
    uvicorn.run(create_app(cache=cache, poll_s=args.poll, allowed_hosts=allowed, users_file=args.users_file,
                           archiver=archiver, archive_dir=args.archive_dir, scheduler_auth=scheduler,
                           master_auth=bench_auth, admin_login=args.admin),
                host=args.host, port=args.port, log_level="warning")


def make_archiver(args, cache, authorization=None):
    """El archiver, si se puede escribir en --archive-dir (en la máquina de un dev, /opt/esp no existe: sin archivo).
    Lee los benches como benchmaster (`authorization`, rol archiver) salvo --archive-auth-file / ESPBENCH_ARCHIVE_AUTH."""
    try:
        pathlib.Path(args.archive_dir).mkdir(parents=True, exist_ok=True)
        probe = pathlib.Path(args.archive_dir) / ".write-test"
        probe.write_text("")
        probe.unlink()
    except OSError as e:
        print(f"[bench-master] sin archivo: no se puede escribir en {args.archive_dir} ({e})", file=sys.stderr)
        return None
    return archive.Archiver(args.archive_dir, cache, days=args.archive_days, auth_file=args.archive_auth_file,
                            authorization=authorization)


if __name__ == "__main__":
    main()
