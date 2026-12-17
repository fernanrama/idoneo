"""La demo fija sigue disponible si falla Postgres. Las escrituras nunca cambian de almacén."""

import socket
from contextlib import nullcontext

import pytest
from fastapi.testclient import TestClient
from psycopg import OperationalError as ErrorPostgres
from sqlalchemy.exc import OperationalError

from app import main
from app.perfil import store


@pytest.fixture(autouse=True)
def arranque_aislado(monkeypatch):
    # El gestor MCP solo admite un ciclo de vida por proceso. Aquí probamos el arranque de la API.
    monkeypatch.setattr(main.mcp.session_manager, "run", nullcontext)
    anterior = main.app.state.reintentar_en
    try:
        yield
    finally:
        main.app.state.reintentar_en = anterior


def test_caida_y_recuperacion(monkeypatch, caplog):
    intentos = []
    disponible = False

    def comprobar():
        intentos.append(1)
        if not disponible:
            raise OperationalError("SELECT ...", {}, ErrorPostgres("secreto-de-prueba"))

    monkeypatch.setattr(store, "comprobar_conexion", comprobar)
    monkeypatch.setenv("DEMO_ENDPOINTS", "1")
    monkeypatch.setenv("LOAD_DEMO_FIXTURE", "1")
    fixtures = []
    monkeypatch.setattr(store, "asegurar_fixture", fixtures.append)
    with TestClient(main.app) as web:
        assert web.get("/api/health").json() == {"status": "degraded"}
        assert web.get("/api/ready").status_code == 503
        assert web.get("/api/demo/profile").json()["client_id"] == "carmen-68"
        assert web.get("/api/demo/constraints").status_code == 200
        origen = "http://localhost:3000"
        for ruta in ("/api/demo/sessions", "/api/sessions", "/mcp", "/api/demo/reset"):
            r = web.post(ruta, headers={"Origin": origen}, json={})
            assert r.status_code == 503
            assert r.headers["access-control-allow-origin"] == origen
            assert int(r.headers["retry-after"]) > 0
            assert "secreto-de-prueba" not in r.text
        assert not fixtures and len(intentos) == 1
        assert "secreto-de-prueba" not in caplog.text
        monkeypatch.setenv("DEMO_ENDPOINTS", "0")
        assert web.get("/api/demo/profile").status_code == 404
        disponible = True
        main.app.state.reintentar_en = 0
        assert web.get("/api/ready").status_code == 200
        assert web.get("/api/health").json() == {"status": "ok"}
        assert fixtures == ["carmen-68", "carmen-corta"]
        assert len(intentos) == 3  # arranque, recuperación y consulta de disponibilidad


def test_error_de_esquema_sigue_impidiendo_arrancar(monkeypatch):
    def sin_tablas():
        raise RuntimeError("Faltan tablas")

    monkeypatch.setattr(store, "comprobar_conexion", sin_tablas)
    with pytest.raises(RuntimeError, match="Faltan tablas"), TestClient(main.app):
        pass


def test_postgres_inaccesible_no_crea_almacen_alternativo(monkeypatch):
    monkeypatch.setattr(store, "_almacen", None)
    monkeypatch.setenv("PERFIL_ALMACEN", "bd")
    monkeypatch.setenv("DEMO_ENDPOINTS", "1")
    with socket.socket() as puerto_cerrado:
        puerto_cerrado.bind(("127.0.0.1", 0))
        puerto = puerto_cerrado.getsockname()[1]
        monkeypatch.setenv("DATABASE_URL", f"postgresql://test:test@127.0.0.1:{puerto}/test")
        with TestClient(main.app) as web:
            assert web.get("/api/health").json() == {"status": "degraded"}
            assert web.get("/api/demo/profile").status_code == 200
            assert web.post("/api/sessions", json={}).status_code == 503
            assert store._almacen is None


def test_no_repite_escrituras_al_perder_la_conexion(monkeypatch):
    monkeypatch.setenv("DEMO_ENDPOINTS", "1")
    llamadas = []

    def escribir(*args):
        llamadas.append(1)
        raise OperationalError("INSERT ...", {}, ErrorPostgres("desconexión"))

    monkeypatch.setattr(store, "copiar_fixture", escribir)
    with TestClient(main.app) as web:
        assert web.get("/api/ready").status_code == 200
        assert web.post("/api/demo/sessions").status_code == 503
        assert web.get("/api/ready").status_code == 503
        assert web.post("/api/demo/sessions").status_code == 503
        assert len(llamadas) == 1
