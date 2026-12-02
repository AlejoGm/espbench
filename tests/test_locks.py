"""Tests de locks.py: formato user:token[:expires[:mac]], vencimiento (se borra
al leer) y la reserva de otra placa al arrancar."""
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from server import locks, paths

FUTURE = int(time.time()) + 3600
PAST = int(time.time()) - 10


def test_parse_flash_lock_compatible():
    assert locks.parse("alejo:t0k") == locks.Lock("alejo", "t0k")
    assert locks.parse("alejo") == locks.Lock("alejo", "")
    assert locks.parse("") is None


def test_parse_and_format_reservation():
    lock = locks.parse(f"alejo:t0k:{FUTURE}:aabbccddeeff")
    assert lock == locks.Lock("alejo", "t0k", FUTURE, "AABBCCDDEEFF") and lock.reservation
    assert locks.format_lock(lock) == f"alejo:t0k:{FUTURE}:AABBCCDDEEFF"
    assert locks.format_lock(locks.Lock("a", "b", FUTURE)) == f"a:b:{FUTURE}"
    assert locks.format_lock(locks.Lock("a", "b", None, "AABBCCDDEEFF")) == "a:b"


def test_credentials_with_colon_round_trip():
    """Un lock_token con ':' (.flashcfg.json viejos) va escapado: antes "a:1"
    como token de un flash quedaba "user:a:1" = una reserva vencida en 1970, o
    sea ningún lock. Un par sin ':' ni '%' queda igual que siempre."""
    for user, token in (("alejo", "a:1"), ("alejo", "x:123:AABBCCDDEEFF"), ("a:b", "t0k"), ("al", "50%"),
                        ("al", "%3A"), ("al", "%25:%"), ("alejo", "t0k")):
        for lock in (locks.Lock(user, token), locks.Lock(user, token, FUTURE, "AABBCCDDEEFF")):
            text = locks.format_lock(lock)
            assert text.count(":") == (1 if lock.expires is None else 3), text
            assert locks.parse(text) == lock, text
    assert locks.format_lock(locks.Lock("alejo", "t0k")) == "alejo:t0k"
    assert locks.parse("alejo:a:b") == locks.Lock("alejo", "a:b")            # lock viejo con ':' literal
    assert locks.valid_credential("a:b") and not locks.valid_credential("a\nb") and not locks.valid_credential("")


def test_read_ignores_expired_without_deleting():
    """Borrarlo al leer era una carrera: entre la lectura y el borrado otro
    proceso escribía una reserva nueva, y se perdía."""
    locks.write("ttyUSB0", locks.Lock("alejo", "t0k", PAST))
    assert locks.read("ttyUSB0") is None
    assert paths.lock_file("ttyUSB0").exists()


def test_read_expired_does_not_delete_a_fresh_lock(monkeypatch):
    locks.write("ttyUSB0", locks.Lock("viejo", "t", PAST))
    real_parse = locks.parse

    def racing_parse(text):        # el otro proceso escribe justo después de que leímos
        lock = real_parse(text)
        locks.write("ttyUSB0", locks.Lock("nuevo", "t2", FUTURE))
        return lock
    monkeypatch.setattr(locks, "parse", racing_parse)
    assert locks.read("ttyUSB0") is None
    monkeypatch.setattr(locks, "parse", real_parse)
    assert locks.read("ttyUSB0").user == "nuevo"


def test_exclusive_serializes_between_holders():
    import threading
    order = []
    inside = threading.Event()

    def holder():
        with locks.exclusive("ttyUSB0"):
            inside.set()
            time.sleep(0.2)
            order.append("primero")
    t = threading.Thread(target=holder)
    t.start()
    inside.wait(2)
    with locks.exclusive("ttyUSB0"):           # otro fd: flock lo bloquea hasta que suelte
        order.append("segundo")
    t.join()
    assert order == ["primero", "segundo"]
    lck = paths.lock_file("ttyUSB0").with_name("ttyUSB0.lck")
    assert lck.stat().st_mode & 0o777 == 0o666


def test_read_keeps_valid_and_permanent():
    locks.write("ttyUSB0", locks.Lock("alejo", "t0k", FUTURE, "AA:BB:CC:DD:EE:FF"))
    locks.write("ttyUSB1", locks.Lock("juan", "x"))
    assert locks.read("ttyUSB0").mac == "AABBCCDDEEFF"
    assert locks.read("ttyUSB1") == locks.Lock("juan", "x")
    assert paths.lock_file("ttyUSB0").stat().st_mode & 0o777 == 0o666


def test_drop_if_other_board():
    locks.write("ttyUSB0", locks.Lock("alejo", "t0k", FUTURE, "AABBCCDDEEFF"))
    assert locks.drop_if_other_board("ttyUSB0", "AA:BB:CC:DD:EE:FF") is None   # la misma placa
    assert paths.lock_file("ttyUSB0").exists()
    assert locks.drop_if_other_board("ttyUSB0", "11:22:33:44:55:66").user == "alejo"
    assert not paths.lock_file("ttyUSB0").exists()


def test_drop_if_other_board_keeps_flash_lock_and_reservation_without_mac():
    locks.write("ttyUSB0", locks.Lock("alejo", "t0k"))
    locks.write("ttyUSB1", locks.Lock("alejo", "t0k", FUTURE))
    assert locks.drop_if_other_board("ttyUSB0", "11:22:33:44:55:66") is None
    assert locks.drop_if_other_board("ttyUSB1", "11:22:33:44:55:66") is None
    assert paths.lock_file("ttyUSB0").exists() and paths.lock_file("ttyUSB1").exists()


# ---------- usuarios: principal y centinela ~auth (spec bench-v3 §4.3) ----------

A = locks.AUTH_TOKEN


def test_auth_lock_round_trip_with_principal():
    """El principal va en `user` ('/' sin escape) y el token es el centinela."""
    lock = locks.Lock("alejo/ota-pr123", A, FUTURE, "AABBCCDDEEFF")
    assert locks.format_lock(lock) == f"alejo/ota-pr123:~auth:{FUTURE}:AABBCCDDEEFF"
    assert locks.parse(locks.format_lock(lock)) == lock
    assert locks.parse("alejo:~auth") == locks.Lock("alejo", A)


def test_pair_can_not_use_the_sentinel():
    assert not locks.valid_credential(A)


def test_relation_table():
    """La tabla de §4.3 con D4: el usuario sobre su agente y el agente sobre su usuario pueden; los hermanos no;
    un par nunca es dueño de un lock autenticado ni al revés."""
    cases = [
        (("alejo", A), ("alejo", A), locks.SELF),
        (("alejo/ota", A), ("alejo/ota", A), locks.SELF),
        (("alejo/ota", A), ("alejo", A), locks.OWNER),
        (("alejo", A), ("alejo/ota", A), locks.AGENT),
        (("alejo/a", A), ("alejo/b", A), locks.SIBLING),
        (("alejo", A), ("facu", A), locks.OTHER),
        (("alejo/ota", A), ("facu/ota", A), locks.OTHER),
        (("alejo", A), ("alejo", "t0k"), locks.OTHER),            # par con el mismo nombre: no es el usuario
        (("alejo", "t0k"), ("alejo", A), locks.OTHER),            # lock heredado: el usuario no lo toma
        (("alejo", "t0k"), ("alejo", "t0k"), locks.SELF),
        (("alejo", "t0k"), ("alejo", "otro"), locks.MISMATCH),
        (("alejo", "t0k"), ("juan", "t0k"), locks.OTHER),
    ]
    for (hu, ht), (pu, pt), want in cases:
        got = locks.relation(locks.Lock(hu, ht, FUTURE), pu, pt)
        assert got == want, (hu, pu, got)
    assert set(locks.MINE) == {locks.SELF, locks.OWNER, locks.AGENT}
