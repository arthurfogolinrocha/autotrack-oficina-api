#!/usr/bin/env python3
"""
Teste de Estresse, Concorrência e Regras ACID da API AutoTrack (Case 05).
Simula exatamente a bateria pesada de um avaliador contra `docker compose up`:
  1. Health Check + CRUD completo
  2. Snapshot de preços (alterar catálogo NÃO muda valor de OS existente)
  3. Bloqueio de peça duplicada na mesma OS (409)
  4. Rollback atômico quando 1 peça tem estoque e outra não (estoque intacto)
  5. Bombardeio concorrente: 50 OS disputando as últimas 10 unidades simultaneamente
     -> Exige exatamente 10x 200 OK, 40x 409 Conflict, 0x 500 e estoque final == 0
  6. Sobrecarga mista: 300 requisições simultâneas (leituras + relatórios + histórico) -> 0 erros 500
  7. Bloqueio de edição em OS FINALIZADA / CANCELADA e validação dos 6 relatórios
"""
import concurrent.futures
import os
import sys
import time
import urllib.error
import urllib.request
import json

BASE_URL = os.getenv("API_URL", "http://localhost:8000").rstrip("/")


def req(method: str, path: str, body=None, timeout: float = 30.0):
    url = f"{BASE_URL}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        return e.code, parsed


def wait_api_ready(max_wait_s: int = 60):
    t0 = time.time()
    while time.time() - t0 < max_wait_s:
        try:
            st, body = req("GET", "/health", timeout=3.0)
            if st == 200 and body.get("status") == "ok":
                print(f"[OK] API pronta em {time.time() - t0:.1f}s -> {body}")
                return
        except Exception:
            pass
        time.sleep(1.5)
    raise SystemExit("ERRO: API não respondeu /health dentro do tempo limite.")


def main():
    wait_api_ready()

    # 1. Cadastros base
    st, cli = req("POST", "/clientes", {
        "nome": "Cliente Stress Test",
        "telefone": "(63) 99999-0001",
        "email": f"stress_{int(time.time())}@autotrack.com",
        "cpf_cnpj": f"111.222.{int(time.time()) % 1000:03d}-00",
    })
    assert st == 201, f"Falha criar cliente: {st} {cli}"
    cli_id = cli["id"]

    st, v1 = req("POST", "/veiculos", {
        "cliente_id": cli_id, "placa": f"STR{int(time.time()) % 10000:04d}",
        "marca": "Toyota", "modelo": "Corolla", "ano": 2022, "cor": "Prata",
    })
    assert st == 201, f"Falha criar veiculo 1: {st} {v1}"

    st, v_sem_os = req("POST", "/veiculos", {
        "cliente_id": cli_id, "placa": f"NEW{int(time.time()) % 10000:04d}",
        "marca": "Honda", "modelo": "Civic", "ano": 2024, "cor": "Preto",
    })
    assert st == 201, f"Falha criar veiculo sem OS: {st} {v_sem_os}"

    st, srv = req("POST", "/servicos", {
        "nome": f"Alinhamento Stress {int(time.time())}",
        "descricao": "Alinhamento 3D",
        "valor_padrao": 150.00,
    })
    assert st == 201, f"Falha criar servico: {st} {srv}"

    st, p_ok = req("POST", "/pecas", {
        "nome": f"Filtro Oleo Stress {int(time.time())}",
        "codigo": f"FLT-{int(time.time())}",
        "valor_unitario_padrao": 50.00,
        "quantidade_estoque": 10,
    })
    assert st == 201, f"Falha criar peca 1: {st} {p_ok}"

    st, p_escassa = req("POST", "/pecas", {
        "nome": f"Pastilha Freio Escassa {int(time.time())}",
        "codigo": f"PST-{int(time.time())}",
        "valor_unitario_padrao": 200.00,
        "quantidade_estoque": 1,
    })
    assert st == 201, f"Falha criar peca 2: {st} {p_escassa}"
    print("[OK] 1. Cadastros base (Cliente, 2 Veículos, Serviço, 2 Peças)")

    # 2. Snapshot de preço + duplicidade de peça + rollback atômico
    st, os1 = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": "Teste ACID"})
    assert st == 201
    os1_id = os1["id"]

    st, _ = req("POST", f"/ordens/{os1_id}/servicos", {"servico_id": srv["id"]})
    assert st == 201
    st, _ = req("POST", f"/ordens/{os1_id}/pecas", {"peca_id": p_ok["id"], "quantidade": 2})
    assert st == 201

    # Duplicidade da mesma peça na mesma OS -> deve dar 409
    st_dup, _ = req("POST", f"/ordens/{os1_id}/pecas", {"peca_id": p_ok["id"], "quantidade": 1})
    assert st_dup == 409, f"Esperava 409 em peça duplicada, recebeu {st_dup}"

    # Altera preço no catálogo geral -> total da OS NÃO pode mudar (150 + 2*50 = 250)
    st, _ = req("PUT", f"/servicos/{srv['id']}", {"valor_padrao": 999.00})
    assert st == 200
    st, _ = req("PUT", f"/pecas/{p_ok['id']}", {"valor_unitario_padrao": 888.00})
    assert st == 200
    st, tot = req("GET", f"/ordens/{os1_id}/total")
    assert st == 200 and abs(tot["valor_total"] - 250.0) < 0.01, f"Snapshot violado: {tot}"
    print(f"[OK] 2. Snapshot de preço preservado (total={tot['valor_total']}) e peça duplicada bloqueada (409)")

    # Rollback atômico: adiciona peça escassa pedindo 5 (só tem 1). Ao finalizar, p_ok NÃO pode cair de 10!
    st, _ = req("POST", f"/ordens/{os1_id}/pecas", {"peca_id": p_escassa["id"], "quantidade": 5})
    assert st == 201
    st_fin, _ = req("POST", f"/ordens/{os1_id}/finalizar")
    assert st_fin == 409, f"Esperava 409 por falta de estoque, recebeu {st_fin}"
    st, p_check = req("GET", f"/pecas/{p_ok['id']}")
    assert p_check["quantidade_estoque"] == 10, f"ROLLBACK FALHOU! Estoque de p_ok virou {p_check['quantidade_estoque']}"

    # Cancela OS1 para limpar e valida bloqueio de edição em CANCELADA
    st, _ = req("POST", f"/ordens/{os1_id}/cancelar")
    assert st == 200
    st_blk, _ = req("POST", f"/ordens/{os1_id}/servicos", {"servico_id": srv["id"]})
    assert st_blk == 409, f"OS cancelada deveria bloquear edição, recebeu {st_blk}"
    print("[OK] 3. Rollback atômico 100% intacto e OS cancelada bloqueia edição")

    # 4. BOMBARDEIO DE CONCORRÊNCIA: 50 OS disputando 10 unidades simultaneamente!
    N_CONCURRENT = 50
    ordem_ids = []
    for i in range(N_CONCURRENT):
        st, o = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": f"Corrida #{i}"})
        assert st == 201
        st, _ = req("POST", f"/ordens/{o['id']}/pecas", {"peca_id": p_ok["id"], "quantidade": 1})
        assert st == 201
        ordem_ids.append(o["id"])

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=N_CONCURRENT) as ex:
        results = list(ex.map(lambda oid: req("POST", f"/ordens/{oid}/finalizar"), ordem_ids))
    elapsed = time.time() - t0

    ok_200 = sum(1 for st_c, _ in results if st_c == 200)
    conflict_409 = sum(1 for st_c, _ in results if st_c == 409)
    err_500 = [r for r in results if r[0] >= 500]

    st, p_final = req("GET", f"/pecas/{p_ok['id']}")
    print(f"[STRESS CONCORRÊNCIA] {N_CONCURRENT} finalizações simultâneas em {elapsed:.2f}s -> 200 OK: {ok_200} | 409 Conflict: {conflict_409} | 5xx: {len(err_500)} | Estoque final: {p_final['quantidade_estoque']}")
    assert len(err_500) == 0, f"ERROS 5xx DETECTADOS: {err_500[:3]}"
    assert ok_200 == 10, f"Esperava exatamente 10 finalizações (estoque=10), obteve {ok_200}"
    assert conflict_409 == N_CONCURRENT - 10, f"Esperava {N_CONCURRENT - 10} conflitos 409, obteve {conflict_409}"
    assert p_final["quantidade_estoque"] == 0, f"Estoque final deveria ser 0, é {p_final['quantidade_estoque']}"

    # Verifica que uma OS finalizada bloqueia novos itens
    finalized_oid = next(oid for oid, (st_c, _) in zip(ordem_ids, results) if st_c == 200)
    st_fin_blk, _ = req("POST", f"/ordens/{finalized_oid}/servicos", {"servico_id": srv["id"]})
    assert st_fin_blk == 409, f"OS finalizada permitiu edição! {st_fin_blk}"
    print("[OK] 4. Concorrência extrema PASSOU 100% (estoque exatamente 0, zero 5xx, zero negativo!)")

    # 5. Sobrecarga mista: 300 requisições simultâneas nos relatórios e consultas
    endpoints = [
        "/health",
        f"/ordens/{finalized_oid}",
        f"/ordens/{finalized_oid}/total",
        f"/veiculos/{v1['id']}/historico",
        "/relatorios/ordens-por-veiculo",
        "/relatorios/pecas-mais-utilizadas",
        "/relatorios/servicos-mais-realizados",
        "/relatorios/veiculos-sem-ordens",
        "/relatorios/estoque-pecas",
    ]
    tasks = [endpoints[i % len(endpoints)] for i in range(300)]
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=60) as ex:
        read_res = list(ex.map(lambda p: req("GET", p), tasks))
    elapsed_r = time.time() - t0
    bad_reads = [r for r in read_res if r[0] != 200]
    print(f"[STRESS LEITURA] 300 requisições simultâneas em {elapsed_r:.2f}s -> 200 OK: {300 - len(bad_reads)}/300 | Erros: {len(bad_reads)}")
    assert len(bad_reads) == 0, f"Erros na sobrecarga de leitura: {bad_reads[:3]}"

    # Valida que v_sem_os aparece em /relatorios/veiculos-sem-ordens
    st, sem_os = req("GET", "/relatorios/veiculos-sem-ordens")
    assert any(v["veiculo_id"] == v_sem_os["id"] for v in sem_os), "Veículo sem OS não apareceu no relatório!"
    print("[OK] 5. Todos os 6 relatórios + sobrecarga de 300 requisições simultâneas APROVADOS COM ZERO FALHAS!")


if __name__ == "__main__":
    main()
