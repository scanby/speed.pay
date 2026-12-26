import os
import tempfile

# Antes de importar la app: nada de pruebas en la base de datos ni en los registros reales
_tmp = tempfile.mkdtemp(prefix="nequipos_tests_")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_tmp, "test.db").replace("\\", "/")
os.environ["LOG_DIR"] = os.path.join(_tmp, "logs")
os.environ["AUDIO_DIR"] = os.path.join(_tmp, "audio")
os.environ["JWT_SECRET_KEY"] = "clave-exclusiva-de-las-pruebas-0123456789abcdef"

import pytest  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """Base de datos vacía y propia de cada prueba, también para las tareas en segundo plano."""
    import app.application.use_cases as cases
    import app.infrastructure.database as database
    import app.infrastructure.socketio_manager as socketio_manager
    import app.main as main
    import app.presentation.routes.deposit_routes as deposit_routes
    import app.presentation.socket_auth as socket_auth
    from app.infrastructure.device_registry import DevicePresenceRegistry

    engine = create_engine(f"sqlite:///{(tmp_path / 'caja.db').as_posix()}", connect_args={"check_same_thread": False})
    event.listen(engine, "connect", database._set_sqlite_wal_pragmas)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(database, "engine", engine)
    for module in (database, cases, main, socket_auth):
        monkeypatch.setattr(module, "SessionLocal", factory)
    registry = DevicePresenceRegistry()
    for module in (cases, main, socketio_manager, deposit_routes):
        monkeypatch.setattr(module, "device_registry", registry)
    database.init_database()
    yield factory
    engine.dispose()


@pytest.fixture
def client(sessions):
    from fastapi.testclient import TestClient

    import app.main as main
    from app.infrastructure.database import get_db_session

    def db():
        with sessions() as session:
            yield session

    main.fastapi_app.dependency_overrides[get_db_session] = db
    yield TestClient(main.fastapi_app)
    main.fastapi_app.dependency_overrides.clear()


@pytest.fixture
def admin(client):
    res = client.post("/api/auth/setup", json={"username": "ana", "full_name": "Ana Ruiz", "password": "clave-larga"})
    client.cookies.clear()
    return res.json()


@pytest.fixture
def api_token(sessions):
    from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository

    with sessions() as db:
        return SqlAlchemyConfigRepository(db).get_settings().api_token
