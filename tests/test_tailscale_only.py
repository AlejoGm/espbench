"""Solo Tailscale (2026-12-09, "eliminar autenticacion con pass, solo debe ser con tailscale"): las personas se
identifican por Tailscale y nunca con usuario + clave. La clave queda solo para las cuentas de sistema (bench-master:
roles master, archiver y scheduler), que corren en nodos con tag y Tailscale no puede identificar como persona.

Cubre el bench (auth, flash TCP, PUT /api/users, mode required), el formato de users.json (los hashes de las personas
se leen y se descartan), bench-master (sin claves de personas) y el cliente (la clave se ignora con un aviso, todo va
por Tailscale con ESPBENCH_USER + ESPBENCH_AGENT, sin login ni llavero)."""
import asyncio
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from fastapi import HTTPException

import common
from client import espbench_lib as lib
from server import api, auth, paths, protocol, users
from tests.tailnet import Tailnet

KEY = "x" * 32


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def net(monkeypatch):
    return Tailnet(monkeypatch)


def old_doc_with_person_keys() -> dict:
    """Un users.json de antes (v12 de sensibox): personas con clave, una sin login de Tailscale."""
    sha = common.hash_user_key(KEY)
    return {"version": 12, "mode": "optional", "users": {
        "alejo": {"key_sha256": sha, "role": "admin", "tailscale": ["alejo@sensify.com"]},
        "facu": {"key_sha256": sha, "role": "user"},
        "benchmaster": {"key_sha256": sha, "role": "master"}}}


# ---------- users.json ----------

def test_old_users_file_with_person_keys_is_read_and_the_keys_dropped():
    doc = common.validate_users_doc(old_doc_with_person_keys())
    assert "key_sha256" not in doc["users"]["alejo"] and "key_sha256" not in doc["users"]["facu"]
    assert doc["users"]["benchmaster"]["key_sha256"] == common.hash_user_key(KEY)    # la del sistema queda
    assert doc["users"]["facu"] == {"role": "user"}      # sin login: queda, pero no hay cómo ser facu


def test_people_never_get_a_key():
    doc, key = common.users_change(common.empty_users_doc(), "add", "alejo", "admin", tailscale=["alejo@sensify.com"])
    assert key is None and "key_sha256" not in doc["users"]["alejo"]
    with pytest.raises(common.UsersError, match="Tailscale"):
        common.users_change(doc, "reset", "alejo")
    doc, key = common.users_change(doc, "add", "benchmaster", "master")
    assert key and doc["users"]["benchmaster"]["key_sha256"] == common.hash_user_key(key)
    doc, key = common.users_change(doc, "reset", "benchmaster")                # el sistema sí rota su clave
    assert key


def test_a_system_account_turned_person_loses_its_key():
    doc, _ = common.users_change(common.empty_users_doc(), "add", "arch", "archiver")
    doc, _ = common.users_change(doc, "role", "arch", "user")
    assert "key_sha256" not in doc["users"]["arch"]


def test_the_bench_loads_an_old_file_and_ignores_the_hashes():
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(old_doc_with_person_keys()))
    doc = users.load()
    assert doc["version"] == 12 and "key_sha256" not in doc["users"]["alejo"]


# ---------- auth del bench ----------

def test_a_person_bearer_is_rejected_saying_it_is_tailscale(net):
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(old_doc_with_person_keys()))
    with pytest.raises(auth.Denied) as e:
        auth.identify(f"Bearer alejo:{KEY}")                     # la clave de antes, que era la buena
    assert (e.value.status, e.value.error) == (401, "auth") and "Tailscale" in e.value.message
    with pytest.raises(auth.Denied) as e:                        # aunque Tailscale lo reconozca: el Bearer no pasa
        auth.identify_request({"authorization": f"Bearer facu:{KEY}"}, net.ip("alejo"))
    assert "Tailscale" in e.value.message


def test_the_system_account_keeps_its_key(net):
    b = net.write_users(alejo="user", benchmaster="master")
    ident = auth.identify_request({"authorization": b["benchmaster"], "x-espbench-on-behalf": "alejo"},
                                  "100.101.9.9")
    assert (ident.principal, ident.via) == ("alejo", "master")


def test_required_mode_asks_for_the_tailscale_person(net):
    net.write_users("required", alejo="user")
    denied = auth.allowed(auth.identify_request({}, "100.101.9.9"), "read")
    assert denied.status == 401 and "Tailscale" in denied.message and "<usuario>:<clave>" not in denied.message
    assert auth.allowed(auth.identify_request({}, net.ip("alejo")), "read") is None


def test_flash_with_user_and_key_in_the_header_is_rejected(net):
    net.write_users(alejo="user")
    h = {"action": "flash", "token": "", "lock_user": "x", "lock_token": "y", "user": "alejo", "key": KEY}
    with pytest.raises(protocol.RequestRejected) as e:
        protocol.flash_auth(h, {}, net.ip("alejo"))
    assert e.value.response["error"] == "unauthorized" and "Tailscale" in e.value.response["message"]


def test_flash_in_required_mode_asks_for_tailscale(net):
    net.write_users("required", alejo="user")
    with pytest.raises(protocol.RequestRejected) as e:
        protocol.flash_auth({"action": "flash", "token": "", "lock_user": "x", "lock_token": "y"}, {}, "100.101.9.9")
    assert "Tailscale" in e.value.response["message"] and "ESPBENCH_KEY" not in e.value.response["message"]


def test_put_users_bootstrap_by_the_tailscale_admin_of_the_new_file(net):
    doc = net.users_doc(alejo="admin", facu="user").doc
    r = run(api.put_users(doc, request=net.req("alejo")))
    assert r["ok"] and r["users"] == 2
    with pytest.raises(HTTPException) as e:                      # facu no es admin del archivo que llega
        newer = net.users_doc(alejo="admin", facu="user").doc
        paths.users_file().unlink()
        run(api.put_users(newer, request=net.req("facu")))
    assert e.value.status_code == 403


# ---------- cliente ----------

def test_client_ignores_a_key_with_one_warning(tmp_path, monkeypatch):
    ucfg = tmp_path / "espbench.json"
    ucfg.write_text(json.dumps({"user": "alejo", "key": "vieja-e-invalida"}))
    warnings = []
    monkeypatch.setattr(lib, "_warn", warnings.append)
    monkeypatch.setattr(lib, "_KEY_WARNED", False)
    c = lib.Config.load(host="pi", env={"ESPBENCH_AGENT": "ota", "ESPBENCH_KEY": "otra"}, cwd=tmp_path,
                        user_config=ucfg)
    assert c.headers() == {"X-Espbench-Agent": "ota"}             # nada de Authorization
    assert c.tailscale_mode and c.me == "alejo/ota"
    lib.Config.load(host="pi", env={"ESPBENCH_KEY": "otra"}, cwd=tmp_path, user_config=ucfg)
    assert len(warnings) == 1 and "Tailscale" in warnings[0] and "ESPBENCH_KEY" in warnings[0]
    assert "otra" not in warnings[0] and "vieja" not in warnings[0]


def test_user_plus_a_project_lock_pair_still_goes_by_tailscale(tmp_path):
    """Un .flashcfg.json de proyecto trae lock_user/lock_token: con ESPBENCH_USER el agente y la sesión van igual (antes
    el par apagaba el modo Tailscale y el pedido salía sin agente)."""
    (tmp_path / ".flashcfg.json").write_text(json.dumps({"remote": {"host": "pi", "lock_user": "yo",
                                                                    "lock_token": "secreto"}}))
    c = lib.Config.load(env={"ESPBENCH_USER": "alejo", "ESPBENCH_AGENT": "ota", "ESPBENCH_SESSION": "s-1234567"},
                        cwd=tmp_path, user_config=tmp_path / "x.json")
    assert c.tailscale_mode and c.me == "alejo/ota"
    assert c.headers() == {"X-Espbench-Agent": "ota", "X-Espbench-Session": "s-1234567"}
    assert c.creds() == {"lock_user": "alejo", "lock_token": "secreto"}     # para un bench sin usuarios


def test_with_a_user_the_api_token_is_not_sent(tmp_path):
    """Un ESPBENCH_TOKEN viejo pisaba a la persona (admin-token) o, si ya no valía, daba `auth` en todos los benches:
    el mismo incidente que la clave."""
    c = lib.Config.load(host="pi", env={"ESPBENCH_USER": "alejo", "ESPBENCH_TOKEN": "t0k"}, cwd=tmp_path,
                        user_config=tmp_path / "x.json")
    assert "Authorization" not in c.headers()
    anon = lib.Config.load(host="pi", env={"ESPBENCH_TOKEN": "t0k"}, cwd=tmp_path, user_config=tmp_path / "x.json")
    assert anon.headers() == {"Authorization": "Bearer t0k"}       # sin usuario, el token de siempre


def test_no_login_no_keyring_in_the_client():
    from client import espbench as cli
    assert not hasattr(lib, "save_key") and not hasattr(lib, "keyring_get")
    assert "login" not in cli.build_parser()._subparsers._group_actions[0].choices
