"""Almacén en base de datos: Postgres (Supabase) en despliegue y SQLite en local y tests.

El registro MiFID y la transcripción son de solo añadir: este código solo inserta, y la propia base
bloquea UPDATE, DELETE y TRUNCATE (migraciones en backend/migraciones/; en SQLite, triggers propios).
La concurrencia es optimista: la clave (client_id, version) impide que dos escrituras creen la misma
versión; la segunda recibe ConflictoVersion y `store` relee y reintenta.
"""

from __future__ import annotations

import random
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, delete, func, insert, inspect, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from ..modelos import EstadoPerfil, Perfil, Turno
from ..persistencia import db, migrar, seguridad
from ..persistencia.tablas import (
    clients,
    metadata,
    personal_versions,
    profile_versions,
    session_audio,
    sessions,
    turns,
)
from ..personal import CapaPersonal
from .base import AudioSesion, ConflictoVersion, cliente_del_lote, id_turno


def _utc(momento: datetime | None) -> datetime | None:
    """SQLite devuelve fechas sin zona; se interpretan como UTC."""
    if momento is not None and momento.tzinfo is None:
        return momento.replace(tzinfo=timezone.utc)
    return momento


MAX_REINTENTOS_TURNO = 8


class AlmacenBD:
    tipo = "bd"

    def __init__(self, motor: Engine):
        self.motor = motor
        # StaticPool comparte una conexión física SQLite. Todas las operaciones
        # del almacén deben respetar el mismo candado, también sesiones y MiFID.
        self._personal_sqlite = threading.RLock()
        self._con_audio: bool | None = None  # se comprueba una vez: la tabla es opcional (migración 0002)

    @contextmanager
    def _conexion(self):
        candado = self._personal_sqlite if self.motor.dialect.name == "sqlite" else nullcontext()
        with candado, self.motor.connect() as conexion:
            yield conexion

    @contextmanager
    def _transaccion(self):
        candado = self._personal_sqlite if self.motor.dialect.name == "sqlite" else nullcontext()
        with candado, self.motor.begin() as conexion:
            yield conexion

    @classmethod
    def desde_url(cls, url: str | None = None) -> AlmacenBD:
        """Sin url usa DATABASE_URL (o SQLite local). En Postgres exige las migraciones aplicadas."""
        motor = db.crear_motor(url)
        try:
            db.preparar(motor)
        except Exception:
            motor.dispose()
            raise
        return cls(motor)

    # ---------- perfil (capa MiFID) ----------

    @staticmethod
    def _fila(perfil: Perfil) -> dict[str, Any]:
        return {"client_id": perfil.client_id, "version": perfil.version, "status": perfil.status.value,
                "reason": perfil.reason, "author": perfil.author,
                "snapshot": perfil.model_dump(mode="json"), "created_at": perfil.created_at}

    def crear(self, perfil: Perfil) -> bool:
        """Crea el cliente y su versión 1 en una transacción. False si ya existía."""
        try:
            with self._transaccion() as c:
                c.execute(insert(clients).values(client_id=perfil.client_id, created_at=perfil.created_at))
                c.execute(insert(profile_versions).values(**self._fila(perfil)))
            return True
        except IntegrityError:
            if self.ultima(perfil.client_id) is not None:
                return False
            raise

    def insertar(self, perfil: Perfil) -> None:
        try:
            with self._transaccion() as c:
                c.execute(insert(profile_versions).values(**self._fila(perfil)))
        except IntegrityError as e:
            # Solo es conflicto si otra escritura ya creó esa versión; otra violación se propaga.
            if self.version(perfil.client_id, perfil.version) is not None:
                raise ConflictoVersion(f"La versión {perfil.version} de {perfil.client_id} ya existe") from e
            raise

    def insertar_lote(self, perfiles: list[Perfil]) -> None:
        cid = cliente_del_lote(perfiles)
        try:
            with self._transaccion() as c:
                # Comparación optimista. La PK protege además si otro proceso escribe
                # después de esta lectura; cualquier colisión deshace el lote entero.
                ultima = c.execute(select(func.max(profile_versions.c.version)).where(
                    profile_versions.c.client_id == cid)).scalar()
                if ultima is None or perfiles[0].version != ultima + 1:
                    raise ConflictoVersion(f"La versión de {cid} ha cambiado")
                for perfil in perfiles:
                    c.execute(insert(profile_versions).values(**self._fila(perfil)))
        except IntegrityError as e:
            # Tras el rollback, solo se reintenta si una versión fue ocupada por otro escritor.
            # Otros fallos de integridad se propagan: no son conflictos de versión.
            if any(self.version(cid, p.version) is not None for p in perfiles):
                raise ConflictoVersion(f"La versión de {cid} ha cambiado") from e
            raise
        except OperationalError as e:
            codigo_sqlite = getattr(e.orig, "sqlite_errorcode", 0) or 0
            ocupado = (self.motor.dialect.name == "sqlite"
                       and (codigo_sqlite & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
            # En PostgreSQL también se debe repetir la transacción completa tras
            # una serialización fallida o un deadlock, nunca solo su último INSERT.
            if ocupado or getattr(e.orig, "sqlstate", None) in ("40001", "40P01"):
                raise ConflictoVersion(f"Escritura concurrente en {cid}") from e
            raise

    def _un_perfil(self, consulta) -> Perfil | None:
        with self._conexion() as c:
            fila = c.execute(consulta).first()
        return None if fila is None else Perfil.model_validate(fila.snapshot)

    def ultima(self, client_id: str) -> Perfil | None:
        t = profile_versions.c
        return self._un_perfil(select(t.snapshot).where(t.client_id == client_id)
                               .order_by(t.version.desc()).limit(1))

    def version(self, client_id: str, version: int) -> Perfil | None:
        t = profile_versions.c
        return self._un_perfil(select(t.snapshot).where(t.client_id == client_id, t.version == version))

    def ultima_activa(self, client_id: str, desde: int) -> Perfil | None:
        t = profile_versions.c
        return self._un_perfil(select(t.snapshot).where(
            t.client_id == client_id, t.status == EstadoPerfil.active.value, t.version >= desde,
        ).order_by(t.version.desc()).limit(1))

    def ultima_de_autor(self, client_id: str, autor: str) -> int | None:
        t = profile_versions.c
        with self._conexion() as c:
            return c.execute(select(func.max(t.version)).where(t.client_id == client_id, t.author == autor)).scalar()

    def historial(self, client_id: str) -> list[dict[str, Any]]:
        t = profile_versions.c
        consulta = (select(t.version, t.created_at, t.reason, t.author, t.status)
                    .where(t.client_id == client_id).order_by(t.version))
        with self._conexion() as c:
            return [{**f._asdict(), "created_at": _utc(f.created_at), "status": EstadoPerfil(f.status)}
                    for f in c.execute(consulta)]

    def clientes(self, limite: int) -> list[dict[str, Any]]:
        t = profile_versions.c
        ultima = (select(t.client_id, func.max(t.version).label("version"))
                  .group_by(t.client_id).subquery())
        consulta = (select(t.client_id, t.version, t.status, t.created_at, t.reason)
                    .join(ultima, (t.client_id == ultima.c.client_id) & (t.version == ultima.c.version))
                    .order_by(t.created_at.desc()).limit(limite))
        with self._conexion() as c:
            return [{"client_id": f.client_id, "version": f.version, "status": EstadoPerfil(f.status),
                     "updated_at": _utc(f.created_at), "reason": f.reason} for f in c.execute(consulta)]

    # ---------- capa personal ----------

    @contextmanager
    def transaccion_personal(self, client_id: str):
        # SQLite reserva la escritura ANTES de leer la revisión. PostgreSQL bloquea
        # una fila estable, existente aunque no haya ninguna versión personal.
        sqlite = self.motor.dialect.name == "sqlite"
        try:
            with self._conexion() as conexion:
                try:
                    if sqlite:
                        conexion.exec_driver_sql("BEGIN IMMEDIATE")
                    else:
                        conexion.begin()
                        conexion.execute(select(clients.c.client_id).where(
                            clients.c.client_id == client_id).with_for_update()).one()
                    yield _PersonalBD(conexion, client_id)
                    conexion.commit()
                except BaseException:
                    conexion.rollback()
                    raise
        except OperationalError as e:
            codigo = getattr(e.orig, "sqlite_errorcode", 0) or 0
            if ((sqlite and (codigo & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
                    or getattr(e.orig, "sqlstate", None) in ("40001", "40P01")):
                raise ConflictoVersion(f"Escritura personal concurrente en {client_id}") from e
            raise

    def ultima_personal(self, client_id: str) -> CapaPersonal | None:
        # No cerrar una lectura sobre la conexión compartida de StaticPool
        # mientras otra operación personal está usando su transacción.
        with self._conexion() as c:
            return _PersonalBD(c, client_id).ultima()

    def insertar_personal(self, capa: CapaPersonal) -> None:
        with self.transaccion_personal(capa.client_id) as transaccion:
            transaccion.insertar(capa)

    def borrar_personal(self, client_id: str) -> int:
        """Derecho de supresión (RGPD): borra la capa personal del cliente. El registro MiFID no se toca."""
        with self.transaccion_personal(client_id) as transaccion:
            return transaccion.borrar()

    # ---------- sesiones y transcripción ----------

    def crear_sesion(self, session_id: str, client_id: str, canal: str, momento: datetime) -> None:
        with self._transaccion() as c:
            c.execute(insert(sessions).values(session_id=session_id, client_id=client_id,
                                              channel=canal, started_at=momento))

    def sesion(self, session_id: str) -> dict[str, Any] | None:
        with self._conexion() as c:
            fila = c.execute(select(sessions).where(sessions.c.session_id == session_id)).first()
        if fila is None:
            return None
        d = fila._asdict()
        d["started_at"], d["ended_at"] = _utc(d["started_at"]), _utc(d["ended_at"])
        return d

    def finalizar_sesion(self, session_id: str, conversation_id: str, momento: datetime) -> bool:
        with self._transaccion() as c:
            resultado = c.execute(update(sessions).where(
                sessions.c.session_id == session_id,
                sessions.c.ended_at.is_(None),
                or_(sessions.c.conversation_id.is_(None), sessions.c.conversation_id == conversation_id),
            ).values(conversation_id=conversation_id, ended_at=momento))
            if resultado.rowcount == 1:
                return True
            actual = c.execute(select(sessions.c.conversation_id, sessions.c.ended_at).where(
                sessions.c.session_id == session_id)).first()
            if actual is None:
                return False
            if actual.conversation_id not in (None, conversation_id):
                raise ConflictoVersion(f"La sesión {session_id} ya pertenece a otra conversación")
            return False

    def insertar_turno(self, session_id: str, turno: Turno, momento: datetime) -> tuple[Turno, bool]:
        t = turns.c
        for intento in range(MAX_REINTENTOS_TURNO):
            try:
                with self._transaccion() as c:
                    # Bloquea la fila de la sesión (Postgres; SQLite ya serializa escrituras): sin esto, dos
                    # procesos cuentan el mismo índice a la vez y chocan en cada reintento.
                    c.execute(select(sessions.c.session_id).where(sessions.c.session_id == session_id)
                              .with_for_update())
                    if turno.turn_id:
                        previo = c.execute(select(t.turn_id, t.speaker, t.text, t.t_start, t.t_end).where(
                            t.session_id == session_id, t.turn_id == turno.turn_id)).first()
                        if previo is not None:
                            return Turno.model_validate(previo._asdict()), False
                    idx = c.execute(select(func.count()).select_from(turns)
                                    .where(t.session_id == session_id)).scalar_one()
                    nuevo = turno
                    if not turno.turn_id:
                        candidato = id_turno(idx)
                        existe = c.execute(select(t.turn_id).where(
                            t.session_id == session_id, t.turn_id == candidato)).first()
                        nuevo = turno.model_copy(update={
                            "turn_id": candidato if existe is None else f"{candidato}-{uuid.uuid4().hex[:4]}"})
                    c.execute(insert(turns).values(
                        session_id=session_id, turn_id=nuevo.turn_id, idx=idx, speaker=nuevo.speaker,
                        text=nuevo.text, t_start=nuevo.t_start, t_end=nuevo.t_end, created_at=momento))
                    return nuevo, True
            except IntegrityError:
                # Otro proceso tomó el mismo índice a la vez (en SQLite no hay bloqueo de fila): se reintenta
                # tras una espera aleatoria corta, para no volver a chocar en el mismo instante.
                time.sleep(random.uniform(0.005, 0.02) * (intento + 1))
        raise ConflictoVersion(f"No se pudo guardar el turno en {session_id}")

    def turnos(self, session_id: str) -> list[Turno]:
        t = turns.c
        consulta = (select(t.turn_id, t.speaker, t.text, t.t_start, t.t_end)
                    .where(t.session_id == session_id).order_by(t.idx))
        with self._conexion() as c:
            return [Turno.model_validate(f._asdict()) for f in c.execute(consulta)]

    # ---------- audio de las sesiones ----------

    def audio_disponible(self) -> bool:
        if self._con_audio is None:
            self._con_audio = db.tiene_tabla(self.motor, "session_audio")
        return self._con_audio

    @staticmethod
    def _registro(fila) -> AudioSesion:
        return AudioSesion(session_id=fila.session_id, conversation_id=fila.conversation_id,
                           content_type=fila.content_type, size_bytes=fila.size_bytes, duration_s=fila.duration_s,
                           timings=dict(fila.timings or {}), transcript=list(fila.transcript or []),
                           created_at=_utc(fila.created_at))

    def guardar_audio(self, registro: AudioSesion, datos: bytes, momento: datetime) -> bool:
        if not self.audio_disponible():
            return False
        try:
            with self._transaccion() as c:
                if c.execute(select(session_audio.c.session_id)
                             .where(session_audio.c.session_id == registro.session_id)).first() is not None:
                    return False
                c.execute(insert(session_audio).values(
                    session_id=registro.session_id, conversation_id=registro.conversation_id,
                    content_type=registro.content_type, size_bytes=len(datos), duration_s=registro.duration_s,
                    timings=registro.timings, transcript=registro.transcript, audio=datos, created_at=momento))
                return True
        except IntegrityError:  # otro proceso lo guardó a la vez: el primero gana
            return False

    def audio(self, session_id: str) -> tuple[AudioSesion, bytes] | None:
        if not self.audio_disponible():
            return None
        with self._conexion() as c:
            fila = c.execute(select(session_audio).where(session_audio.c.session_id == session_id)).first()
        return None if fila is None else (self._registro(fila), bytes(fila.audio))

    def info_audio(self, session_ids: list[str]) -> dict[str, AudioSesion]:
        if not session_ids or not self.audio_disponible():
            return {}
        a = session_audio.c
        consulta = select(a.session_id, a.conversation_id, a.content_type, a.size_bytes, a.duration_s, a.timings,
                          a.transcript, a.created_at).where(a.session_id.in_(session_ids))
        with self._conexion() as c:
            return {f.session_id: self._registro(f) for f in c.execute(consulta)}

    # ---------- utilidades ----------

    def reiniciar(self) -> None:
        """SOLO TESTS. Vacía la base recreándola; se niega fuera de una base local de pruebas."""
        u = self.motor.url
        if u.get_backend_name() == "sqlite":
            if u.database not in (None, "", ":memory:") and "test" not in Path(u.database).name:
                raise RuntimeError("reiniciar() solo se permite en SQLite en memoria o de pruebas")
            metadata.drop_all(self.motor)
            db.preparar(self.motor)
            self._con_audio = None
            return
        # Local, con 'test' en el nombre y marcada como desechable en el servidor; si no, BaseNoAutorizada.
        seguridad.vaciar_esquema_publico(self.motor)
        migrar.aplicar(self.motor)
        inspect(self.motor).clear_cache()
        self._con_audio = None

    def comprobar_conexion(self) -> None:
        with self._conexion() as c:
            c.execute(select(1))

    def cerrar(self) -> None:
        self.motor.dispose()


def url_de_prueba(url: str) -> str:
    """Utilidad para tests: rechaza cualquier base que no sea local y de pruebas (sin conectar)."""
    return seguridad.comprobar_url_de_pruebas(url)


class _PersonalBD:
    def __init__(self, conexion, client_id: str):
        self.conexion, self.client_id = conexion, client_id

    def ultima(self) -> CapaPersonal | None:
        t = personal_versions.c
        fila = self.conexion.execute(select(personal_versions).where(t.client_id == self.client_id)
                                     .order_by(t.version.desc()).limit(1)).first()
        if fila is None:
            return None
        datos = fila._asdict()
        datos["consent_at"], datos["created_at"] = _utc(datos["consent_at"]), _utc(datos["created_at"])
        return CapaPersonal.model_validate(datos)

    def cantidad(self) -> int:
        return self.conexion.execute(select(func.count()).select_from(personal_versions).where(
            personal_versions.c.client_id == self.client_id)).scalar_one()

    def insertar(self, capa: CapaPersonal) -> None:
        if capa.client_id != self.client_id:
            raise ValueError("La capa pertenece a otro cliente")
        self.conexion.execute(insert(personal_versions).values(**capa.model_dump()))

    def borrar(self) -> int:
        return self.conexion.execute(delete(personal_versions).where(
            personal_versions.c.client_id == self.client_id)).rowcount
