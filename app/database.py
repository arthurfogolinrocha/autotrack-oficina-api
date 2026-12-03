from __future__ import annotations

import os
import random
import threading
import time
from contextlib import contextmanager
from typing import Callable, Generator, TypeVar

import pymysql
from dbutils.pooled_db import PooledDB
from pymysql.cursors import DictCursor

DB_HOST = os.getenv("DB_HOST", "db")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_USER = os.getenv("DB_USER", "autotrack_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "autotrack_pass")
DB_NAME = os.getenv("DB_NAME", "autotrack")

POOL_MIN_CACHED = int(os.getenv("DB_POOL_MIN", "8"))
POOL_MAX_CACHED = int(os.getenv("DB_POOL_MAX_CACHED", "30"))
POOL_MAX_CONNECTIONS = int(os.getenv("DB_POOL_MAX_CONNECTIONS", "80"))

TRANSIENT_MYSQL_ERRORS = {1205, 1213, 2006, 2013}  # Lock wait timeout, Deadlock, Gone away, Lost connection

_pool_lock = threading.Lock()
_pool: PooledDB | None = None

T = TypeVar("T")


def _get_pool() -> PooledDB:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = PooledDB(
                    creator=pymysql,
                    mincached=POOL_MIN_CACHED,
                    maxcached=POOL_MAX_CACHED,
                    maxconnections=POOL_MAX_CONNECTIONS,
                    blocking=True,  # Enfileira requisições sob pico em vez de lançar TooManyConnections
                    maxusage=0,
                    setsession=["SET SESSION innodb_lock_wait_timeout = 30"],
                    ping=1,  # Valida/reconecta automaticamente conexões ociosas
                    host=DB_HOST,
                    port=DB_PORT,
                    user=DB_USER,
                    password=DB_PASSWORD,
                    database=DB_NAME,
                    charset="utf8mb4",
                    cursorclass=DictCursor,
                    autocommit=False,
                    connect_timeout=10,
                    read_timeout=30,
                    write_timeout=30,
                )
    return _pool


def wait_for_db(max_retries: int = 30, delay_seconds: float = 2.0) -> None:
    """Aguarda o MySQL ficar pronto ao subir via docker compose up e aquece o pool."""
    last_error = None
    for _ in range(max_retries):
        try:
            conn = pymysql.connect(
                host=DB_HOST,
                port=DB_PORT,
                user=DB_USER,
                password=DB_PASSWORD,
                database=DB_NAME,
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=True,
                connect_timeout=5,
            )
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.close()
            _get_pool()
            return
        except Exception as exc:
            last_error = exc
            time.sleep(delay_seconds)
    raise RuntimeError(f"Não foi possível conectar ao MySQL em {DB_HOST}:{DB_PORT}: {last_error}")


@contextmanager
def get_db() -> Generator[pymysql.connections.Connection, None, None]:
    """Fornece uma conexão do pool com transação explícita (commit em sucesso, rollback em erro)."""
    conn = _get_pool().connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def execute_with_retry(fn: Callable[[], T], max_attempts: int = 5) -> T:
    """
    Reexecuta automaticamente transações que sofreram deadlock (1213), lock wait timeout (1205)
    ou queda transitória de conexão (2006/2013) sob estresse extremo de concorrência.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except pymysql.MySQLError as exc:
            code = exc.args[0] if exc.args else None
            if code in TRANSIENT_MYSQL_ERRORS and attempt < max_attempts:
                # Exponential backoff com jitter para desfazer contenção
                sleep_s = (0.025 * (2 ** (attempt - 1))) + random.uniform(0.005, 0.035)
                time.sleep(sleep_s)
                continue
            raise
    raise RuntimeError("Falha inesperada no loop de retry transacional.")
