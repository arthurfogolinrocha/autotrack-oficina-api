import os
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Optional

import pymysql
from fastapi import FastAPI, HTTPException, Query, status

from app.database import execute_with_retry, get_db, wait_for_db
from app.schemas import (
    ClienteCreate,
    ClienteUpdate,
    OrdemCreate,
    OrdemPecaAdd,
    OrdemPecaUpdate,
    OrdemServicoAdd,
    OrdemStatusUpdate,
    PecaCreate,
    PecaUpdate,
    ServicoCreate,
    ServicoUpdate,
    StatusOrdem,
    VeiculoCreate,
    VeiculoUpdate,
)

EDITABLE_STATUSES = {StatusOrdem.ABERTA.value, StatusOrdem.EM_EXECUCAO.value}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.getenv("SKIP_DB_WAIT", "0") != "1":
        wait_for_db()
    yield


app = FastAPI(
    title="AutoTrack — API de Oficina e Manutenção de Veículos",
    description=(
        "API REST em FastAPI + MySQL para gestão de clientes, veículos, catálogo de serviços e peças, "
        "ordens de serviço com controle transacional de estoque (SELECT ... FOR UPDATE) e relatórios gerenciais."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def handle_mysql_error(exc: pymysql.MySQLError, context: str = "Operação") -> None:
    code = exc.args[0] if exc.args else None
    if code == 1062:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{context}: registro duplicado (violação de unicidade).",
        )
    if code == 1451:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{context}: registro possui vínculos ativos e não pode ser excluído.",
        )
    if code == 1452:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{context}: referência relacionada não encontrada.",
        )
    if code == 3819:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{context}: violação de regra de integridade (valor/estoque inválido).",
        )
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"Erro de banco de dados em {context}: {exc}",
    )


def _fetch_ordem_completa(cur, ordem_id: int) -> dict:
    cur.execute(
        """
        SELECT
            os.id,
            os.status,
            os.descricao_problema,
            os.aberta_em,
            os.finalizada_em,
            os.cancelada_em,
            v.id AS veiculo_id,
            v.placa,
            v.marca,
            v.modelo,
            v.ano,
            v.cor,
            c.id AS cliente_id,
            c.nome AS cliente_nome,
            c.telefone AS cliente_telefone,
            c.email AS cliente_email
        FROM ordens_servico os
        JOIN veiculos v ON v.id = os.veiculo_id
        JOIN clientes c ON c.id = v.cliente_id
        WHERE os.id = %s
        """,
        (ordem_id,),
    )
    ordem = cur.fetchone()
    if not ordem:
        raise HTTPException(status_code=404, detail=f"Ordem de serviço {ordem_id} não encontrada.")

    cur.execute(
        """
        SELECT
            osv.id AS item_id,
            osv.servico_id,
            s.nome AS servico_nome,
            osv.valor_cobrado,
            osv.observacao,
            osv.criado_em
        FROM ordem_servicos osv
        JOIN servicos s ON s.id = osv.servico_id
        WHERE osv.ordem_id = %s
        ORDER BY osv.id ASC
        """,
        (ordem_id,),
    )
    servicos = cur.fetchall()

    cur.execute(
        """
        SELECT
            op.id AS item_id,
            op.peca_id,
            p.nome AS peca_nome,
            p.codigo AS peca_codigo,
            op.quantidade,
            op.valor_unitario,
            (op.quantidade * op.valor_unitario) AS subtotal,
            p.quantidade_estoque AS estoque_atual,
            op.criado_em
        FROM ordem_pecas op
        JOIN pecas p ON p.id = op.peca_id
        WHERE op.ordem_id = %s
        ORDER BY op.id ASC
        """,
        (ordem_id,),
    )
    pecas = cur.fetchall()

    total_servicos = sum((Decimal(str(s["valor_cobrado"])) for s in servicos), Decimal("0.00"))
    total_pecas = sum((Decimal(str(p["subtotal"])) for p in pecas), Decimal("0.00"))
    valor_total = total_servicos + total_pecas

    return {
        "id": ordem["id"],
        "status": ordem["status"],
        "descricao_problema": ordem["descricao_problema"],
        "aberta_em": ordem["aberta_em"],
        "finalizada_em": ordem["finalizada_em"],
        "cancelada_em": ordem["cancelada_em"],
        "cliente": {
            "id": ordem["cliente_id"],
            "nome": ordem["cliente_nome"],
            "telefone": ordem["cliente_telefone"],
            "email": ordem["cliente_email"],
        },
        "veiculo": {
            "id": ordem["veiculo_id"],
            "placa": ordem["placa"],
            "marca": ordem["marca"],
            "modelo": ordem["modelo"],
            "ano": ordem["ano"],
            "cor": ordem["cor"],
        },
        "servicos": servicos,
        "pecas": pecas,
        "resumo_financeiro": {
            "total_servicos": float(total_servicos),
            "total_pecas": float(total_pecas),
            "valor_total": float(valor_total),
        },
    }


def _assert_ordem_editavel(cur, ordem_id: int) -> dict:
    # FOR UPDATE evita race condition entre adicionar/remover itens e finalizar/cancelar simultaneamente
    cur.execute("SELECT id, status FROM ordens_servico WHERE id = %s FOR UPDATE", (ordem_id,))
    ordem = cur.fetchone()
    if not ordem:
        raise HTTPException(status_code=404, detail=f"Ordem de serviço {ordem_id} não encontrada.")
    if ordem["status"] not in EDITABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"A ordem {ordem_id} está com situação '{ordem['status']}' e não permite "
                "adicionar, alterar ou remover serviços e peças."
            ),
        )
    return ordem


# ==============================================================================
# HEALTH CHECK
# ==============================================================================
@app.get("/health", tags=["Sistema"])
def health_check():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            cur.fetchone()
    return {"status": "ok", "service": "AutoTrack API", "database": "connected"}


# ==============================================================================
# CLIENTES (CRUD)
# ==============================================================================
@app.post("/clientes", status_code=status.HTTP_201_CREATED, tags=["Clientes"])
def criar_cliente(payload: ClienteCreate):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO clientes (nome, telefone, email, cpf_cnpj)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (payload.nome, payload.telefone, payload.email, payload.cpf_cnpj),
                )
                novo_id = cur.lastrowid
                cur.execute("SELECT * FROM clientes WHERE id = %s", (novo_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Cadastrar cliente")


@app.get("/clientes", tags=["Clientes"])
def listar_clientes():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM clientes ORDER BY id ASC")
            return cur.fetchall()


@app.get("/clientes/{cliente_id}", tags=["Clientes"])
def obter_cliente(cliente_id: int):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM clientes WHERE id = %s", (cliente_id,))
            cliente = cur.fetchone()
            if not cliente:
                raise HTTPException(status_code=404, detail="Cliente não encontrado.")
            cur.execute("SELECT * FROM veiculos WHERE cliente_id = %s ORDER BY id ASC", (cliente_id,))
            cliente["veiculos"] = cur.fetchall()
            return cliente


@app.put("/clientes/{cliente_id}", tags=["Clientes"])
def atualizar_cliente(cliente_id: int, payload: ClienteUpdate):
    dados = payload.model_dump(exclude_unset=True)
    if not dados:
        raise HTTPException(status_code=400, detail="Nenhum campo enviado para atualização.")
    set_clause = ", ".join(f"{col} = %s" for col in dados.keys())
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE clientes SET {set_clause} WHERE id = %s", (*dados.values(), cliente_id))
                if cur.rowcount == 0:
                    cur.execute("SELECT id FROM clientes WHERE id = %s", (cliente_id,))
                    if not cur.fetchone():
                        raise HTTPException(status_code=404, detail="Cliente não encontrado.")
                cur.execute("SELECT * FROM clientes WHERE id = %s", (cliente_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Atualizar cliente")


@app.delete("/clientes/{cliente_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Clientes"])
def excluir_cliente(cliente_id: int):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM clientes WHERE id = %s", (cliente_id,))
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Cliente não encontrado.")
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Excluir cliente")


# ==============================================================================
# VEÍCULOS (CRUD + HISTÓRICO)
# ==============================================================================
@app.post("/veiculos", status_code=status.HTTP_201_CREATED, tags=["Veículos"])
def criar_veiculo(payload: VeiculoCreate):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM clientes WHERE id = %s", (payload.cliente_id,))
                if not cur.fetchone():
                    raise HTTPException(status_code=404, detail=f"Cliente {payload.cliente_id} não encontrado.")
                cur.execute(
                    """
                    INSERT INTO veiculos (cliente_id, placa, marca, modelo, ano, cor)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        payload.cliente_id,
                        payload.placa.upper().strip(),
                        payload.marca,
                        payload.modelo,
                        payload.ano,
                        payload.cor,
                    ),
                )
                novo_id = cur.lastrowid
                cur.execute("SELECT * FROM veiculos WHERE id = %s", (novo_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Cadastrar veículo")


@app.get("/veiculos", tags=["Veículos"])
def listar_veiculos(cliente_id: Optional[int] = Query(None, gt=0)):
    with get_db() as conn:
        with conn.cursor() as cur:
            if cliente_id is not None:
                cur.execute(
                    """
                    SELECT v.*, c.nome AS cliente_nome
                    FROM veiculos v
                    JOIN clientes c ON c.id = v.cliente_id
                    WHERE v.cliente_id = %s
                    ORDER BY v.id ASC
                    """,
                    (cliente_id,),
                )
            else:
                cur.execute(
                    """
                    SELECT v.*, c.nome AS cliente_nome
                    FROM veiculos v
                    JOIN clientes c ON c.id = v.cliente_id
                    ORDER BY v.id ASC
                    """
                )
            return cur.fetchall()


@app.get("/veiculos/{veiculo_id}", tags=["Veículos"])
def obter_veiculo(veiculo_id: int):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT v.*, c.nome AS cliente_nome, c.telefone AS cliente_telefone
                FROM veiculos v
                JOIN clientes c ON c.id = v.cliente_id
                WHERE v.id = %s
                """,
                (veiculo_id,),
            )
            veiculo = cur.fetchone()
            if not veiculo:
                raise HTTPException(status_code=404, detail="Veículo não encontrado.")
            return veiculo


@app.put("/veiculos/{veiculo_id}", tags=["Veículos"])
def atualizar_veiculo(veiculo_id: int, payload: VeiculoUpdate):
    dados = payload.model_dump(exclude_unset=True)
    if not dados:
        raise HTTPException(status_code=400, detail="Nenhum campo enviado para atualização.")
    if "placa" in dados and dados["placa"]:
        dados["placa"] = dados["placa"].upper().strip()
    set_clause = ", ".join(f"{col} = %s" for col in dados.keys())
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE veiculos SET {set_clause} WHERE id = %s", (*dados.values(), veiculo_id))
                if cur.rowcount == 0:
                    cur.execute("SELECT id FROM veiculos WHERE id = %s", (veiculo_id,))
                    if not cur.fetchone():
                        raise HTTPException(status_code=404, detail="Veículo não encontrado.")
                cur.execute("SELECT * FROM veiculos WHERE id = %s", (veiculo_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Atualizar veículo")


@app.delete("/veiculos/{veiculo_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Veículos"])
def excluir_veiculo(veiculo_id: int):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM veiculos WHERE id = %s", (veiculo_id,))
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Veículo não encontrado.")
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Excluir veículo")


@app.get("/veiculos/{veiculo_id}/historico", tags=["Veículos"])
def historico_veiculo(veiculo_id: int):
    """Consulta o histórico completo de ordens de serviço de um veículo."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT v.*, c.nome AS cliente_nome
                FROM veiculos v
                JOIN clientes c ON c.id = v.cliente_id
                WHERE v.id = %s
                """,
                (veiculo_id,),
            )
            veiculo = cur.fetchone()
            if not veiculo:
                raise HTTPException(status_code=404, detail="Veículo não encontrado.")

            cur.execute(
                """
                SELECT
                    os.id,
                    os.status,
                    os.descricao_problema,
                    os.aberta_em,
                    os.finalizada_em,
                    os.cancelada_em,
                    COALESCE((SELECT SUM(osv.valor_cobrado) FROM ordem_servicos osv WHERE osv.ordem_id = os.id), 0) AS total_servicos,
                    COALESCE((SELECT SUM(op.quantidade * op.valor_unitario) FROM ordem_pecas op WHERE op.ordem_id = os.id), 0) AS total_pecas
                FROM ordens_servico os
                WHERE os.veiculo_id = %s
                ORDER BY os.aberta_em DESC, os.id DESC
                """,
                (veiculo_id,),
            )
            ordens = cur.fetchall()
            for o in ordens:
                o["total_servicos"] = float(o["total_servicos"])
                o["total_pecas"] = float(o["total_pecas"])
                o["valor_total"] = round(o["total_servicos"] + o["total_pecas"], 2)

            return {
                "veiculo": veiculo,
                "total_ordens": len(ordens),
                "ordens": ordens,
            }


# ==============================================================================
# SERVIÇOS (CRUD)
# ==============================================================================
@app.post("/servicos", status_code=status.HTTP_201_CREATED, tags=["Serviços"])
def criar_servico(payload: ServicoCreate):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO servicos (nome, descricao, valor_padrao)
                    VALUES (%s, %s, %s)
                    """,
                    (payload.nome, payload.descricao, payload.valor_padrao),
                )
                novo_id = cur.lastrowid
                cur.execute("SELECT * FROM servicos WHERE id = %s", (novo_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Cadastrar serviço")


@app.get("/servicos", tags=["Serviços"])
def listar_servicos():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM servicos ORDER BY id ASC")
            return cur.fetchall()


@app.get("/servicos/{servico_id}", tags=["Serviços"])
def obter_servico(servico_id: int):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM servicos WHERE id = %s", (servico_id,))
            srv = cur.fetchone()
            if not srv:
                raise HTTPException(status_code=404, detail="Serviço não encontrado.")
            return srv


@app.put("/servicos/{servico_id}", tags=["Serviços"])
def atualizar_servico(servico_id: int, payload: ServicoUpdate):
    dados = payload.model_dump(exclude_unset=True)
    if not dados:
        raise HTTPException(status_code=400, detail="Nenhum campo enviado para atualização.")
    set_clause = ", ".join(f"{col} = %s" for col in dados.keys())
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE servicos SET {set_clause} WHERE id = %s", (*dados.values(), servico_id))
                if cur.rowcount == 0:
                    cur.execute("SELECT id FROM servicos WHERE id = %s", (servico_id,))
                    if not cur.fetchone():
                        raise HTTPException(status_code=404, detail="Serviço não encontrado.")
                cur.execute("SELECT * FROM servicos WHERE id = %s", (servico_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Atualizar serviço")


@app.delete("/servicos/{servico_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Serviços"])
def excluir_servico(servico_id: int):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM servicos WHERE id = %s", (servico_id,))
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Serviço não encontrado.")
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Excluir serviço")


# ==============================================================================
# PEÇAS (CRUD)
# ==============================================================================
@app.post("/pecas", status_code=status.HTTP_201_CREATED, tags=["Peças"])
def criar_peca(payload: PecaCreate):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pecas (nome, codigo, valor_unitario_padrao, quantidade_estoque)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (payload.nome, payload.codigo, payload.valor_unitario_padrao, payload.quantidade_estoque),
                )
                novo_id = cur.lastrowid
                cur.execute("SELECT * FROM pecas WHERE id = %s", (novo_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Cadastrar peça")


@app.get("/pecas", tags=["Peças"])
def listar_pecas():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM pecas ORDER BY id ASC")
            return cur.fetchall()


@app.get("/pecas/{peca_id}", tags=["Peças"])
def obter_peca(peca_id: int):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM pecas WHERE id = %s", (peca_id,))
            peca = cur.fetchone()
            if not peca:
                raise HTTPException(status_code=404, detail="Peça não encontrada.")
            return peca


@app.put("/pecas/{peca_id}", tags=["Peças"])
def atualizar_peca(peca_id: int, payload: PecaUpdate):
    dados = payload.model_dump(exclude_unset=True)
    if not dados:
        raise HTTPException(status_code=400, detail="Nenhum campo enviado para atualização.")
    set_clause = ", ".join(f"{col} = %s" for col in dados.keys())
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE pecas SET {set_clause} WHERE id = %s", (*dados.values(), peca_id))
                if cur.rowcount == 0:
                    cur.execute("SELECT id FROM pecas WHERE id = %s", (peca_id,))
                    if not cur.fetchone():
                        raise HTTPException(status_code=404, detail="Peça não encontrada.")
                cur.execute("SELECT * FROM pecas WHERE id = %s", (peca_id,))
                return cur.fetchone()
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Atualizar peça")


@app.delete("/pecas/{peca_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Peças"])
def excluir_peca(peca_id: int):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM pecas WHERE id = %s", (peca_id,))
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Peça não encontrada.")
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Excluir peça")


# ==============================================================================
# ORDENS DE SERVIÇO (CICLO DE VIDA, ITENS E TRANSAÇÃO ACID)
# ==============================================================================
@app.post("/ordens", status_code=status.HTTP_201_CREATED, tags=["Ordens de Serviço"])
def abrir_ordem(payload: OrdemCreate):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM veiculos WHERE id = %s", (payload.veiculo_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Veículo {payload.veiculo_id} não encontrado.")
            cur.execute(
                """
                INSERT INTO ordens_servico (veiculo_id, status, descricao_problema)
                VALUES (%s, 'ABERTA', %s)
                """,
                (payload.veiculo_id, payload.descricao_problema),
            )
            ordem_id = cur.lastrowid
            return _fetch_ordem_completa(cur, ordem_id)


@app.get("/ordens", tags=["Ordens de Serviço"])
def listar_ordens(
    status_filtro: Optional[StatusOrdem] = Query(None, alias="status"),
    veiculo_id: Optional[int] = Query(None, gt=0),
):
    conditions = []
    params = []
    if status_filtro is not None:
        conditions.append("os.status = %s")
        params.append(status_filtro.value)
    if veiculo_id is not None:
        conditions.append("os.veiculo_id = %s")
        params.append(veiculo_id)

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    os.id,
                    os.veiculo_id,
                    v.placa,
                    v.marca,
                    v.modelo,
                    c.nome AS cliente_nome,
                    os.status,
                    os.descricao_problema,
                    os.aberta_em,
                    os.finalizada_em,
                    os.cancelada_em
                FROM ordens_servico os
                JOIN veiculos v ON v.id = os.veiculo_id
                JOIN clientes c ON c.id = v.cliente_id
                {where_sql}
                ORDER BY os.id DESC
                """,
                tuple(params),
            )
            return cur.fetchall()


@app.get("/ordens/{ordem_id}", tags=["Ordens de Serviço"])
def consultar_ordem_completa(ordem_id: int):
    """Consulta uma ordem completa (cliente, veículo, serviços, peças e totais snapshot)."""
    with get_db() as conn:
        with conn.cursor() as cur:
            return _fetch_ordem_completa(cur, ordem_id)


@app.get("/ordens/{ordem_id}/total", tags=["Ordens de Serviço", "Relatórios"])
def consultar_valor_total_ordem(ordem_id: int):
    """Retorna o valor total da ordem baseado nos valores registrados no momento da associação."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, status FROM ordens_servico WHERE id = %s", (ordem_id,))
            ordem = cur.fetchone()
            if not ordem:
                raise HTTPException(status_code=404, detail=f"Ordem de serviço {ordem_id} não encontrada.")

            cur.execute(
                "SELECT COALESCE(SUM(valor_cobrado), 0) AS total_servicos FROM ordem_servicos WHERE ordem_id = %s",
                (ordem_id,),
            )
            total_servicos = Decimal(str(cur.fetchone()["total_servicos"]))

            cur.execute(
                "SELECT COALESCE(SUM(quantidade * valor_unitario), 0) AS total_pecas FROM ordem_pecas WHERE ordem_id = %s",
                (ordem_id,),
            )
            total_pecas = Decimal(str(cur.fetchone()["total_pecas"]))

            return {
                "ordem_id": ordem_id,
                "status": ordem["status"],
                "total_servicos": float(total_servicos),
                "total_pecas": float(total_pecas),
                "valor_total": float(total_servicos + total_pecas),
            }


@app.patch("/ordens/{ordem_id}/status", tags=["Ordens de Serviço"])
def atualizar_status_ordem(ordem_id: int, payload: OrdemStatusUpdate):
    """Permite transitar entre ABERTA e EM_EXECUCAO. Para finalizar/cancelar use as rotas dedicadas."""
    if payload.status == StatusOrdem.FINALIZADA:
        raise HTTPException(
            status_code=400,
            detail="Use POST /ordens/{ordem_id}/finalizar para finalizar a ordem com baixa atômica de estoque.",
        )
    if payload.status == StatusOrdem.CANCELADA:
        raise HTTPException(
            status_code=400,
            detail="Use POST /ordens/{ordem_id}/cancelar para cancelar a ordem.",
        )

    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                _assert_ordem_editavel(cur, ordem_id)
                cur.execute(
                    "UPDATE ordens_servico SET status = %s WHERE id = %s",
                    (payload.status.value, ordem_id),
                )
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Atualizar status da ordem")


@app.post("/ordens/{ordem_id}/servicos", status_code=status.HTTP_201_CREATED, tags=["Ordens de Serviço"])
def adicionar_servico_ordem(ordem_id: int, payload: OrdemServicoAdd):
    """Associa um serviço à ordem registrando o valor utilizado naquela ordem (snapshot)."""
    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                _assert_ordem_editavel(cur, ordem_id)
                cur.execute("SELECT id, nome, valor_padrao FROM servicos WHERE id = %s", (payload.servico_id,))
                srv = cur.fetchone()
                if not srv:
                    raise HTTPException(status_code=404, detail=f"Serviço {payload.servico_id} não encontrado.")

                valor_final = payload.valor_cobrado if payload.valor_cobrado is not None else srv["valor_padrao"]
                cur.execute(
                    """
                    INSERT INTO ordem_servicos (ordem_id, servico_id, valor_cobrado, observacao)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (ordem_id, payload.servico_id, valor_final, payload.observacao),
                )
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Adicionar serviço na ordem")


@app.delete("/ordens/{ordem_id}/servicos/{item_id}", tags=["Ordens de Serviço"])
def remover_servico_ordem(ordem_id: int, item_id: int):
    """Remove um serviço da ordem enquanto ela permitir alterações."""
    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                _assert_ordem_editavel(cur, ordem_id)
                cur.execute(
                    "DELETE FROM ordem_servicos WHERE id = %s AND ordem_id = %s",
                    (item_id, ordem_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Item de serviço não encontrado nesta ordem.")
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Remover serviço da ordem")


@app.post("/ordens/{ordem_id}/pecas", status_code=status.HTTP_201_CREATED, tags=["Ordens de Serviço"])
def adicionar_peca_ordem(ordem_id: int, payload: OrdemPecaAdd):
    """
    Associa uma peça à ordem registrando quantidade e valor unitário (snapshot).
    Regra de negócio: uma mesma peça NÃO pode aparecer duplicada na mesma ordem.
    """
    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                _assert_ordem_editavel(cur, ordem_id)
                cur.execute(
                    "SELECT id, nome, valor_unitario_padrao FROM pecas WHERE id = %s",
                    (payload.peca_id,),
                )
                peca = cur.fetchone()
                if not peca:
                    raise HTTPException(status_code=404, detail=f"Peça {payload.peca_id} não encontrada.")

                valor_final = (
                    payload.valor_unitario
                    if payload.valor_unitario is not None
                    else peca["valor_unitario_padrao"]
                )
                cur.execute(
                    """
                    INSERT INTO ordem_pecas (ordem_id, peca_id, quantidade, valor_unitario)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (ordem_id, payload.peca_id, payload.quantidade, valor_final),
                )
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        if exc.args and exc.args[0] == 1062:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"A peça {payload.peca_id} já está associada à ordem {ordem_id}. "
                    "Use PATCH /ordens/{ordem_id}/pecas/{peca_id} para atualizar a quantidade."
                ),
            )
        handle_mysql_error(exc, "Adicionar peça na ordem")


@app.patch("/ordens/{ordem_id}/pecas/{peca_id}", tags=["Ordens de Serviço"])
def atualizar_peca_ordem(ordem_id: int, peca_id: int, payload: OrdemPecaUpdate):
    dados = payload.model_dump(exclude_unset=True)
    if not dados:
        raise HTTPException(status_code=400, detail="Nenhum campo enviado para atualização.")
    set_clause = ", ".join(f"{col} = %s" for col in dados.keys())

    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                _assert_ordem_editavel(cur, ordem_id)
                cur.execute(
                    f"UPDATE ordem_pecas SET {set_clause} WHERE ordem_id = %s AND peca_id = %s",
                    (*dados.values(), ordem_id, peca_id),
                )
                if cur.rowcount == 0:
                    cur.execute(
                        "SELECT id FROM ordem_pecas WHERE ordem_id = %s AND peca_id = %s",
                        (ordem_id, peca_id),
                    )
                    if not cur.fetchone():
                        raise HTTPException(status_code=404, detail="Peça não encontrada nesta ordem.")
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Atualizar peça na ordem")


@app.delete("/ordens/{ordem_id}/pecas/{peca_id}", tags=["Ordens de Serviço"])
def remover_peca_ordem(ordem_id: int, peca_id: int):
    """Remove uma peça da ordem enquanto ela permitir alterações."""
    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                _assert_ordem_editavel(cur, ordem_id)
                cur.execute(
                    "DELETE FROM ordem_pecas WHERE ordem_id = %s AND peca_id = %s",
                    (ordem_id, peca_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Peça não encontrada nesta ordem.")
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Remover peça da ordem")


@app.post("/ordens/{ordem_id}/finalizar", tags=["Ordens de Serviço"])
def finalizar_ordem(ordem_id: int):
    """
    Finaliza a ordem de serviço em uma ÚNICA transação ACID com bloqueio pessimista (FOR UPDATE)
    e retry automático em caso de deadlock (1213) ou lock wait timeout (1205) sob carga extrema:
    1. Bloqueia a linha da ordem (evita dupla finalização concorrente).
    2. Ordena as peças por peca_id ASC e bloqueia as linhas na tabela pecas com FOR UPDATE (evita deadlock).
    3. Verifica se TODAS as peças possuem estoque suficiente.
    4. Se qualquer peça não tiver estoque, aborta com 409 e faz ROLLBACK (nenhuma baixa é persistida).
    5. Desconta todas as peças com guarda extra `quantidade_estoque >= %s` e marca FINALIZADA em 1 COMMIT.
    """
    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                # 1. Lock pessimista na ordem
                cur.execute(
                    "SELECT id, status FROM ordens_servico WHERE id = %s FOR UPDATE",
                    (ordem_id,),
                )
                ordem = cur.fetchone()
                if not ordem:
                    raise HTTPException(status_code=404, detail=f"Ordem de serviço {ordem_id} não encontrada.")
                if ordem["status"] == StatusOrdem.FINALIZADA.value:
                    raise HTTPException(status_code=409, detail=f"A ordem {ordem_id} já está FINALIZADA.")
                if ordem["status"] == StatusOrdem.CANCELADA.value:
                    raise HTTPException(status_code=409, detail=f"A ordem {ordem_id} está CANCELADA e não pode ser finalizada.")

                # 2. Lista peças ordenadas por peca_id ASC (prevenção de deadlock em concorrência)
                cur.execute(
                    """
                    SELECT peca_id, quantidade
                    FROM ordem_pecas
                    WHERE ordem_id = %s
                    ORDER BY peca_id ASC
                    """,
                    (ordem_id,),
                )
                itens_peca = cur.fetchall()

                if itens_peca:
                    peca_ids = [item["peca_id"] for item in itens_peca]
                    placeholders = ", ".join(["%s"] * len(peca_ids))

                    # 3. Lock pessimista nas peças envolvidas (ORDER BY id ASC)
                    cur.execute(
                        f"""
                        SELECT id, nome, quantidade_estoque
                        FROM pecas
                        WHERE id IN ({placeholders})
                        ORDER BY id ASC
                        FOR UPDATE
                        """,
                        tuple(peca_ids),
                    )
                    estoque_map = {row["id"]: row for row in cur.fetchall()}

                    # 4. Validação atômica de TODOS os itens antes de qualquer UPDATE
                    faltantes = []
                    for item in itens_peca:
                        peca_db = estoque_map.get(item["peca_id"])
                        disponivel = peca_db["quantidade_estoque"] if peca_db else 0
                        if disponivel < item["quantidade"]:
                            faltantes.append(
                                {
                                    "peca_id": item["peca_id"],
                                    "nome": peca_db["nome"] if peca_db else "Desconhecida",
                                    "solicitado": item["quantidade"],
                                    "disponivel": disponivel,
                                }
                            )

                    if faltantes:
                        # Context manager executará ROLLBACK automaticamente ao levantar HTTPException
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "mensagem": "Estoque insuficiente para finalizar a ordem. Nenhuma baixa foi realizada.",
                                "itens_sem_estoque": faltantes,
                            },
                        )

                    # 5. Baixa atômica de estoque com dupla proteção (WHERE quantidade_estoque >= %s)
                    for item in itens_peca:
                        cur.execute(
                            """
                            UPDATE pecas
                            SET quantidade_estoque = quantidade_estoque - %s
                            WHERE id = %s AND quantidade_estoque >= %s
                            """,
                            (item["quantidade"], item["peca_id"], item["quantidade"]),
                        )
                        if cur.rowcount == 0:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="Estoque insuficiente detectado durante a baixa atômica. Transação revertida.",
                            )

                cur.execute(
                    """
                    UPDATE ordens_servico
                    SET status = 'FINALIZADA', finalizada_em = CURRENT_TIMESTAMP
                    WHERE id = %s
                    """,
                    (ordem_id,),
                )
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Finalizar ordem de serviço")


@app.post("/ordens/{ordem_id}/cancelar", tags=["Ordens de Serviço"])
def cancelar_ordem(ordem_id: int):
    """Cancela uma ordem ABERTA ou EM_EXECUCAO (sem alterar estoque)."""
    def _tx():
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, status FROM ordens_servico WHERE id = %s FOR UPDATE", (ordem_id,))
                ordem = cur.fetchone()
                if not ordem:
                    raise HTTPException(status_code=404, detail=f"Ordem de serviço {ordem_id} não encontrada.")
                if ordem["status"] == StatusOrdem.FINALIZADA.value:
                    raise HTTPException(status_code=409, detail="Não é possível cancelar uma ordem já FINALIZADA.")
                if ordem["status"] == StatusOrdem.CANCELADA.value:
                    raise HTTPException(status_code=409, detail="Esta ordem já está CANCELADA.")

                cur.execute(
                    """
                    UPDATE ordens_servico
                    SET status = 'CANCELADA', cancelada_em = CURRENT_TIMESTAMP
                    WHERE id = %s
                    """,
                    (ordem_id,),
                )
                return _fetch_ordem_completa(cur, ordem_id)

    try:
        return execute_with_retry(_tx)
    except pymysql.MySQLError as exc:
        handle_mysql_error(exc, "Cancelar ordem de serviço")


# ==============================================================================
# RELATÓRIOS E CONSULTAS ANALÍTICAS OBRIGATÓRIAS
# ==============================================================================
@app.get("/relatorios/ordens-por-veiculo", tags=["Relatórios"])
def relatorio_ordens_por_veiculo():
    """Quantidade de ordens de serviço realizadas por veículo."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    v.id AS veiculo_id,
                    v.placa,
                    v.marca,
                    v.modelo,
                    c.nome AS cliente_nome,
                    COUNT(os.id) AS total_ordens,
                    SUM(CASE WHEN os.status = 'FINALIZADA' THEN 1 ELSE 0 END) AS ordens_finalizadas,
                    SUM(CASE WHEN os.status IN ('ABERTA', 'EM_EXECUCAO') THEN 1 ELSE 0 END) AS ordens_em_andamento,
                    SUM(CASE WHEN os.status = 'CANCELADA' THEN 1 ELSE 0 END) AS ordens_canceladas
                FROM veiculos v
                JOIN clientes c ON c.id = v.cliente_id
                LEFT JOIN ordens_servico os ON os.veiculo_id = v.id
                GROUP BY v.id, v.placa, v.marca, v.modelo, c.nome
                ORDER BY total_ordens DESC, v.id ASC
                """
            )
            rows = cur.fetchall()
            for r in rows:
                r["ordens_finalizadas"] = int(r["ordens_finalizadas"] or 0)
                r["ordens_em_andamento"] = int(r["ordens_em_andamento"] or 0)
                r["ordens_canceladas"] = int(r["ordens_canceladas"] or 0)
            return rows


@app.get("/relatorios/pecas-mais-utilizadas", tags=["Relatórios"])
def relatorio_pecas_mais_utilizadas():
    """Ranking de peças mais utilizadas (considerando ordens não canceladas)."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    p.id AS peca_id,
                    p.nome,
                    p.codigo,
                    SUM(op.quantidade) AS total_unidades_utilizadas,
                    COUNT(DISTINCT op.ordem_id) AS quantidade_ordens,
                    SUM(op.quantidade * op.valor_unitario) AS receita_total_peca
                FROM ordem_pecas op
                JOIN pecas p ON p.id = op.peca_id
                JOIN ordens_servico os ON os.id = op.ordem_id
                WHERE os.status <> 'CANCELADA'
                GROUP BY p.id, p.nome, p.codigo
                ORDER BY total_unidades_utilizadas DESC, p.id ASC
                """
            )
            rows = cur.fetchall()
            for r in rows:
                r["total_unidades_utilizadas"] = int(r["total_unidades_utilizadas"])
                r["receita_total_peca"] = float(r["receita_total_peca"])
            return rows


@app.get("/relatorios/servicos-mais-realizados", tags=["Relatórios"])
def relatorio_servicos_mais_realizados():
    """Ranking de serviços mais realizados (considerando ordens não canceladas)."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    s.id AS servico_id,
                    s.nome,
                    COUNT(osv.id) AS total_execucoes,
                    SUM(osv.valor_cobrado) AS receita_total_servico
                FROM ordem_servicos osv
                JOIN servicos s ON s.id = osv.servico_id
                JOIN ordens_servico os ON os.id = osv.ordem_id
                WHERE os.status <> 'CANCELADA'
                GROUP BY s.id, s.nome
                ORDER BY total_execucoes DESC, s.id ASC
                """
            )
            rows = cur.fetchall()
            for r in rows:
                r["receita_total_servico"] = float(r["receita_total_servico"])
            return rows


@app.get("/relatorios/veiculos-sem-ordens", tags=["Relatórios"])
def relatorio_veiculos_sem_ordens():
    """Lista veículos que nunca tiveram uma ordem de serviço."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    v.id AS veiculo_id,
                    v.placa,
                    v.marca,
                    v.modelo,
                    v.ano,
                    v.cor,
                    c.id AS cliente_id,
                    c.nome AS cliente_nome
                FROM veiculos v
                JOIN clientes c ON c.id = v.cliente_id
                LEFT JOIN ordens_servico os ON os.veiculo_id = v.id
                WHERE os.id IS NULL
                ORDER BY v.id ASC
                """
            )
            return cur.fetchall()


@app.get("/relatorios/estoque-pecas", tags=["Relatórios"])
def relatorio_estoque_pecas():
    """Quantidade disponível em estoque de cada peça cadastrada."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id AS peca_id,
                    nome,
                    codigo,
                    valor_unitario_padrao,
                    quantidade_estoque
                FROM pecas
                ORDER BY quantidade_estoque ASC, nome ASC
                """
            )
            rows = cur.fetchall()
            for r in rows:
                r["valor_unitario_padrao"] = float(r["valor_unitario_padrao"])
            return rows

