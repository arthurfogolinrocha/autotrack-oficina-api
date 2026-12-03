import os
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

os.environ["SKIP_DB_WAIT"] = "1"

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_openapi_has_all_required_endpoints():
    schema = app.openapi()
    paths = set(schema["paths"].keys())
    required = {
        "/health",
        "/clientes",
        "/clientes/{cliente_id}",
        "/veiculos",
        "/veiculos/{veiculo_id}",
        "/veiculos/{veiculo_id}/historico",
        "/servicos",
        "/servicos/{servico_id}",
        "/pecas",
        "/pecas/{peca_id}",
        "/ordens",
        "/ordens/{ordem_id}",
        "/ordens/{ordem_id}/total",
        "/ordens/{ordem_id}/status",
        "/ordens/{ordem_id}/servicos",
        "/ordens/{ordem_id}/servicos/{item_id}",
        "/ordens/{ordem_id}/pecas",
        "/ordens/{ordem_id}/pecas/{peca_id}",
        "/ordens/{ordem_id}/finalizar",
        "/ordens/{ordem_id}/cancelar",
        "/relatorios/ordens-por-veiculo",
        "/relatorios/pecas-mais-utilizadas",
        "/relatorios/servicos-mais-realizados",
        "/relatorios/veiculos-sem-ordens",
        "/relatorios/estoque-pecas",
    }
    assert required.issubset(paths)


def test_pydantic_rejects_negative_stock_and_invalid_quantity():
    r1 = client.post("/pecas", json={"nome": "Vela", "valor_unitario_padrao": 25.0, "quantidade_estoque": -1})
    assert r1.status_code == 422

    r2 = client.post("/ordens/1/pecas", json={"peca_id": 1, "quantidade": 0})
    assert r2.status_code == 422

    r3 = client.patch("/ordens/1/status", json={"status": "INVALIDO"})
    assert r3.status_code == 422


def test_finalizar_ordem_faz_rollback_quando_qualquer_peca_nao_tem_estoque():
    """Garante atomicidade: se 1 peça faltar, retorna 409 e nenhum UPDATE de estoque é executado."""
    executed_sql = []

    class FakeCursor:
        def __init__(self):
            self._queue = [
                # 1. SELECT ordem FOR UPDATE
                {"id": 1, "status": "EM_EXECUCAO"},
                # 2. SELECT ordem_pecas ORDER BY peca_id ASC
                [
                    {"peca_id": 1, "quantidade": 2},
                    {"peca_id": 2, "quantidade": 5},
                ],
                # 3. SELECT pecas FOR UPDATE (peca 1 tem estoque, peca 2 NÃO tem!)
                [
                    {"id": 1, "nome": "Filtro", "quantidade_estoque": 10},
                    {"id": 2, "nome": "Pastilha", "quantidade_estoque": 3},
                ],
            ]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed_sql.append(sql)

        def fetchone(self):
            return self._queue.pop(0)

        def fetchall(self):
            return self._queue.pop(0)

    fake_conn = MagicMock()
    fake_conn.cursor.return_value = FakeCursor()

    @contextmanager
    def fake_get_db():
        yield fake_conn

    with patch("app.main.get_db", fake_get_db):
        res = client.post("/ordens/1/finalizar")

    assert res.status_code == 409
    detail = res.json()["detail"]
    assert len(detail["itens_sem_estoque"]) == 1
    assert detail["itens_sem_estoque"][0]["peca_id"] == 2
    # Garante que usou FOR UPDATE e que NENHUM UPDATE de estoque foi disparado
    assert any("FOR UPDATE" in s for s in executed_sql)
    assert not any("UPDATE pecas" in s for s in executed_sql)


def test_ordem_finalizada_bloqueia_novos_itens():
    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return {"id": 1, "status": "FINALIZADA"}

    fake_conn = MagicMock()
    fake_conn.cursor.return_value = FakeCursor()

    @contextmanager
    def fake_get_db():
        yield fake_conn

    with patch("app.main.get_db", fake_get_db):
        r_srv = client.post("/ordens/1/servicos", json={"servico_id": 1})
        r_pec = client.post("/ordens/1/pecas", json={"peca_id": 1, "quantidade": 1})

    assert r_srv.status_code == 409
    assert r_pec.status_code == 409



def test_execute_with_retry_recupera_de_deadlock_1213():
    import pymysql
    from app.database import execute_with_retry

    attempts = {"count": 0}

    def flaky_tx():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise pymysql.OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")
        return {"ok": True, "attempts": attempts["count"]}

    result = execute_with_retry(flaky_tx, max_attempts=5)
    assert result == {"ok": True, "attempts": 3}
