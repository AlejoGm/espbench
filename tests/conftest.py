"""Aislamiento global: ningún test toca /opt/esp de la máquina donde corre
(en la Pi, leería el estado y los logs de los devices reales), ni sale a buscar
benches a la tailnet real (el CLI sin host hace discovery), ni consulta la
ubicación del bench por IP (geo.py, al arrancar el api en uvicorn), ni le pregunta al tailscaled real quién es
quién (tsid.py: ESPBENCH_TAILSCALE_ID=off; los tests de D15 inyectan un whois falso)."""
import json

import pytest


@pytest.fixture(autouse=True)
def _isolated_esp_base(monkeypatch, tmp_path):
    monkeypatch.setenv("ESP_BASE", str(tmp_path / "_esp_base"))
    benches_cfg = tmp_path / "_benches.json"
    benches_cfg.write_text(json.dumps({"tailscale": False, "hosts": []}))
    monkeypatch.setenv("ESPBENCH_BENCHES_CONFIG", str(benches_cfg))
    monkeypatch.delenv("ESPBENCH_HOST", raising=False)
    monkeypatch.setenv("ESPBENCH_GEO", "off")
    monkeypatch.setenv("ESPBENCH_TAILSCALE_ID", "off")
    monkeypatch.setenv("ESPBENCH_KEYRING", "off")           # nunca el Llavero real del que corre los tests      # sin whois al tailscaled real (D15: los tests lo inyectan)


@pytest.fixture(autouse=True)
def _restore_tailscale_identity():
    """tests/tailnet.py (Tailnet sin monkeypatch) instala su whois falso en `server.auth.tailscale`: se restaura al
    terminar cada test."""
    import sys
    mod = sys.modules.get("server.auth")
    before = getattr(mod, "tailscale", None) if mod else None
    yield
    mod = sys.modules.get("server.auth")
    if mod is not None:
        from server import tsid
        mod.tailscale = before if before is not None else tsid.DISABLED
