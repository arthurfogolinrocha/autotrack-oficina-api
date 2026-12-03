import os
import time
from contextlib import contextmanager
from typing import Generator

import pymysql
from pymysql.cursors import DictCursor

DB_HOST = os.getenv("DB_HOST", "db")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_USER = os.getenv("DB_USER", "autotrack_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "autotrack_pass")
DB_NAME = os.getenv("DB_NAME", "autotrack")


def create_connection(autocommit: bool = False) -> pymysql.connections.Connection:
    return pymysql.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        database=DB_NAME,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=autocommit,
    )


def wait_for_db(max_retries: int = 30, delay_seconds: float = 2.0) -> None:
    """Aguarda o MySQL ficar pronto ao subir via docker compose up."""
    last_error = None
    for _ in range(max_retries):
        try:
            conn = create_connection(autocommit=True)
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.close()
            return
        except Exception as exc:
            last_error = exc
            time.sleep(delay_seconds)
    raise RuntimeError(f"Não foi possível conectar ao MySQL em {DB_HOST}:{DB_PORT}: {last_error}")


@contextmanager
def get_db() -> Generator[pymysql.connections.Connection, None, None]:
    """Fornece uma conexão transacional (commit automático em sucesso, rollback em exceção)."""
    conn = create_connection(autocommit=False)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
