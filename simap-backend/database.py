"""Conexão resiliente com o MySQL (Railway) via SQLAlchemy + PyMySQL.

Variáveis de ambiente (Render): DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME.
"""
import os
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

DATABASE_URL = URL.create(
    drivername="mysql+pymysql",
    username=os.getenv("DB_USER", "root"),
    password=os.getenv("DB_PASSWORD", ""),
    host=os.getenv("DB_HOST", "localhost"),
    port=int(os.getenv("DB_PORT", "3306")),
    database=os.getenv("DB_NAME", "simap_db"),
    query={"charset": "utf8mb4"},
)

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,   # testa a conexão antes de usar (evita "MySQL server has gone away")
    pool_recycle=280,     # recicla antes do timeout de ociosidade do proxy da Railway
    pool_size=5,
    max_overflow=5,
    pool_timeout=20,
    connect_args={"connect_timeout": 10},
)


@contextmanager
def transacao():
    """Abre uma conexão com transação: commit no sucesso, rollback em erro."""
    with engine.begin() as conn:
        yield conn


@contextmanager
def leitura():
    with engine.connect() as conn:
        yield conn


def linhas(conn, sql: str, **params) -> list[dict]:
    return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def linha(conn, sql: str, **params) -> dict | None:
    r = conn.execute(text(sql), params).mappings().first()
    return dict(r) if r else None


def escalar(conn, sql: str, **params):
    return conn.execute(text(sql), params).scalar()


def conectar_banco():
    """Compatibilidade com o código antigo (conexão PyMySQL crua)."""
    return engine.raw_connection()
