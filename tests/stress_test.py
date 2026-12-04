#!/usr/bin/env python3
"""
BATERIA EXTREMA DE TORTURA — API AutoTrack (Case 05)
Simula o pior teste de sobrecarga e concorrência de um avaliador rigoroso:
  1. CRUD + Integridade Referencial (FK RESTRICT -> 409, duplicidade -> 409, estoque < 0 -> 422)
  2. Snapshot de preços + Remoção de itens + Rollback atômico
  3. TORTURA 1 (100 threads): 100 OS disputando as últimas 5 peças -> EXATAMENTE 5x 200, 95x 409, 0x 5xx, estoque == 0
  4. TORTURA 2 (30 threads): 30 finalizações simultâneas da MESMA OS -> EXATAMENTE 1x 200, 29x 409, estoque descontado só 1x
  5. TORTURA 3 (80 threads): Deadlock Cruzado (OS A->B vs OS B->A) -> 0x 5xx e estoque 100% consistente
  6. TORTURA 4 (40 threads): Corrida Edição vs Finalização na mesma OS -> 0x 5xx e consistência exata
  7. TORTURA 5 (500 reqs / 100 workers): Sobrecarga mista (escritas + 6 relatórios + histórico) -> 0x 5xx
  8. Auditoria da Collection do Insomnia contra /openapi.json
"""
import concurrent.futures
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = os.getenv("API_URL", "http://localhost:8000").rstrip("/")


def req(method: str, path: str, body=None, timeout: float = 35.0):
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
                print(f"[OK] API + MySQL prontos em {time.time() - t0:.1f}s")
                return
        except Exception:
            pass
        time.sleep(1.5)
    raise SystemExit("ERRO: API não respondeu /health.")


def main():
    wait_api_ready()
    ts = int(time.time())

    # 1. Cadastros + Edge cases de integridade
    st, cli = req("POST", "/clientes", {
        "nome": "Cliente Tortura", "telefone": "(63) 99999-0001",
        "email": f"tortura_{ts}@autotrack.com", "cpf_cnpj": f"111.222.{ts % 1000:03d}-01",
    })
    assert st == 201
    cli_id = cli["id"]

    # Duplicidade de e-mail -> 409 (nunca 500)
    st_dup_cli, _ = req("POST", "/clientes", {
        "nome": "Duplicado", "telefone": "(63) 99999-0002",
        "email": f"tortura_{ts}@autotrack.com",
    })
    assert st_dup_cli == 409, f"Esperava 409 em email duplicado, recebeu {st_dup_cli}"

    st, v1 = req("POST", "/veiculos", {
        "cliente_id": cli_id, "placa": f"TRT{ts % 10000:04d}",
        "marca": "Toyota", "modelo": "Corolla", "ano": 2022, "cor": "Prata",
    })
    assert st == 201
    st, v_sem_os = req("POST", "/veiculos", {
        "cliente_id": cli_id, "placa": f"SEM{ts % 10000:04d}",
        "marca": "Honda", "modelo": "Civic", "ano": 2024, "cor": "Preto",
    })
    assert st == 201

    # Excluir cliente com veículos -> 409 FK RESTRICT
    st_fk, _ = req("DELETE", f"/clientes/{cli_id}")
    assert st_fk == 409, f"Esperava 409 FK RESTRICT ao excluir cliente com veículo, recebeu {st_fk}"

    st, srv = req("POST", "/servicos", {"nome": f"Revisao {ts}", "valor_padrao": 150.00})
    assert st == 201
    st, p1 = req("POST", "/pecas", {"nome": f"Filtro {ts}", "codigo": f"F-{ts}", "valor_unitario_padrao": 50.00, "quantidade_estoque": 5})
    assert st == 201
    st, p2 = req("POST", "/pecas", {"nome": f"Pastilha {ts}", "codigo": f"P-{ts}", "valor_unitario_padrao": 120.00, "quantidade_estoque": 1})
    assert st == 201

    # Estoque negativo -> 422
    st_neg, _ = req("PUT", f"/pecas/{p1['id']}", {"quantidade_estoque": -5})
    assert st_neg == 422
    print("[OK] 1. CRUD + FK RESTRICT (409) + Duplicidade (409) + Estoque negativo (422)")

    # 2. Snapshot + Remoção de itens + Rollback atômico
    st, os1 = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": "Teste Snapshot e Rollback"})
    assert st == 201
    st, os1_full = req("POST", f"/ordens/{os1['id']}/servicos", {"servico_id": srv["id"]})
    assert st == 201
    srv_item_id = os1_full["servicos"][0]["item_id"]
    st, _ = req("POST", f"/ordens/{os1['id']}/pecas", {"peca_id": p1["id"], "quantidade": 2})
    assert st == 201

    # Peça duplicada na mesma OS -> 409
    st_dp, _ = req("POST", f"/ordens/{os1['id']}/pecas", {"peca_id": p1["id"], "quantidade": 1})
    assert st_dp == 409

    # Altera preço no catálogo -> total OS deve permanecer 150 + 2*50 = 250
    req("PUT", f"/servicos/{srv['id']}", {"valor_padrao": 999.00})
    req("PUT", f"/pecas/{p1['id']}", {"valor_unitario_padrao": 888.00})
    st, tot = req("GET", f"/ordens/{os1['id']}/total")
    assert st == 200 and abs(tot["valor_total"] - 250.0) < 0.01

    # Rollback atômico: adiciona p2 pedindo 5 (só tem 1) -> finalizar dá 409 e p1 continua com 5!
    req("POST", f"/ordens/{os1['id']}/pecas", {"peca_id": p2["id"], "quantidade": 5})
    st_rb, _ = req("POST", f"/ordens/{os1['id']}/finalizar")
    assert st_rb == 409
    assert req("GET", f"/pecas/{p1['id']}")[1]["quantidade_estoque"] == 5

    # Remove itens enquanto aberta -> total zera
    assert req("DELETE", f"/ordens/{os1['id']}/servicos/{srv_item_id}")[0] == 200
    assert req("DELETE", f"/ordens/{os1['id']}/pecas/{p1['id']}")[0] == 200
    assert req("DELETE", f"/ordens/{os1['id']}/pecas/{p2['id']}")[0] == 200
    assert req("GET", f"/ordens/{os1['id']}/total")[1]["valor_total"] == 0.0
    assert req("POST", f"/ordens/{os1['id']}/cancelar")[0] == 200
    print("[OK] 2. Snapshot preservado, rollback atômico intacto e remoção de itens validada")

    # 3. TORTURA 1: 100 OS simultâneas disputando 5 unidades de p1
    ordem_ids = []
    for i in range(100):
        _, o = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": f"Race100 #{i}"})
        req("POST", f"/ordens/{o['id']}/pecas", {"peca_id": p1["id"], "quantidade": 1})
        ordem_ids.append(o["id"])

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=100) as ex:
        res100 = list(ex.map(lambda oid: req("POST", f"/ordens/{oid}/finalizar"), ordem_ids))
    dt = time.time() - t0
    ok100 = sum(1 for c, _ in res100 if c == 200)
    c409 = sum(1 for c, _ in res100 if c == 409)
    e500 = [r for r in res100 if r[0] >= 500]
    est_p1 = req("GET", f"/pecas/{p1['id']}")[1]["quantidade_estoque"]
    print(f"[TORTURA 1] 100 OS simultâneas ({dt:.2f}s) -> 200: {ok100} | 409: {c409} | 5xx: {len(e500)} | Estoque: {est_p1}")
    assert len(e500) == 0 and ok100 == 5 and c409 == 95 and est_p1 == 0

    # 4. TORTURA 2: 30 threads tentando finalizar a MESMA OS simultaneamente
    _, p_same = req("POST", "/pecas", {"nome": f"Peca Same {ts}", "valor_unitario_padrao": 30.0, "quantidade_estoque": 10})
    _, o_same = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": "Dupla Finalizacao"})
    req("POST", f"/ordens/{o_same['id']}/pecas", {"peca_id": p_same["id"], "quantidade": 3})
    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as ex:
        res_same = list(ex.map(lambda _: req("POST", f"/ordens/{o_same['id']}/finalizar"), range(30)))
    ok_same = sum(1 for c, _ in res_same if c == 200)
    err_same = [r for r in res_same if r[0] >= 500]
    est_same = req("GET", f"/pecas/{p_same['id']}")[1]["quantidade_estoque"]
    print(f"[TORTURA 2] 30x mesma OS simultânea -> 200: {ok_same} | 5xx: {len(err_same)} | Estoque: {est_same} (esperado 7)")
    assert ok_same == 1 and len(err_same) == 0 and est_same == 7

    # 5. TORTURA 3: Deadlock Cruzado (40 pares = 80 threads disputando A->B e B->A ao mesmo tempo!)
    _, pA = req("POST", "/pecas", {"nome": f"Peca A {ts}", "valor_unitario_padrao": 10.0, "quantidade_estoque": 20})
    _, pB = req("POST", "/pecas", {"nome": f"Peca B {ts}", "valor_unitario_padrao": 10.0, "quantidade_estoque": 20})
    cross_ids = []
    for i in range(40):
        _, o1 = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": f"CrossAB #{i}"})
        req("POST", f"/ordens/{o1['id']}/pecas", {"peca_id": pA["id"], "quantidade": 1})
        req("POST", f"/ordens/{o1['id']}/pecas", {"peca_id": pB["id"], "quantidade": 1})
        _, o2 = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": f"CrossBA #{i}"})
        req("POST", f"/ordens/{o2['id']}/pecas", {"peca_id": pB["id"], "quantidade": 1})
        req("POST", f"/ordens/{o2['id']}/pecas", {"peca_id": pA["id"], "quantidade": 1})
        cross_ids.extend([o1["id"], o2["id"]])

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=80) as ex:
        res_cross = list(ex.map(lambda oid: req("POST", f"/ordens/{oid}/finalizar"), cross_ids))
    dt_c = time.time() - t0
    ok_c = sum(1 for c, _ in res_cross if c == 200)
    e500_c = [r for r in res_cross if r[0] >= 500]
    eA = req("GET", f"/pecas/{pA['id']}")[1]["quantidade_estoque"]
    eB = req("GET", f"/pecas/{pB['id']}")[1]["quantidade_estoque"]
    print(f"[TORTURA 3] Deadlock cruzado 80 threads ({dt_c:.2f}s) -> 200: {ok_c} | 5xx: {len(e500_c)} | Estoque A={eA} B={eB}")
    assert len(e500_c) == 0 and ok_c == 20 and eA == 0 and eB == 0

    # 6. TORTURA 4: Corrida Edição vs Finalização na mesma OS
    _, p_race = req("POST", "/pecas", {"nome": f"Peca Race {ts}", "valor_unitario_padrao": 40.0, "quantidade_estoque": 10})
    _, o_race = req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": "Edit vs Finalize"})
    req("POST", f"/ordens/{o_race['id']}/pecas", {"peca_id": p_race["id"], "quantidade": 2})

    def edit_or_finish(idx):
        if idx % 2 == 0:
            return req("POST", f"/ordens/{o_race['id']}/finalizar")
        return req("POST", f"/ordens/{o_race['id']}/servicos", {"servico_id": srv["id"]})

    with concurrent.futures.ThreadPoolExecutor(max_workers=40) as ex:
        res_ef = list(ex.map(edit_or_finish, range(40)))
    e500_ef = [r for r in res_ef if r[0] >= 500]
    est_race = req("GET", f"/pecas/{p_race['id']}")[1]["quantidade_estoque"]
    print(f"[TORTURA 4] 40 threads Edição vs Finalização -> 5xx: {len(e500_ef)} | Estoque final: {est_race} (esperado 8)")
    assert len(e500_ef) == 0 and est_race == 8

    # 7. TORTURA 5: 500 requisições simultâneas (100 workers) misturando escrita + 6 relatórios
    read_paths = [
        "/health",
        f"/ordens/{o_same['id']}",
        f"/ordens/{o_same['id']}/total",
        f"/veiculos/{v1['id']}/historico",
        "/relatorios/ordens-por-veiculo",
        "/relatorios/pecas-mais-utilizadas",
        "/relatorios/servicos-mais-realizados",
        "/relatorios/veiculos-sem-ordens",
        "/relatorios/estoque-pecas",
    ]
    def mixed_op(i):
        if i % 10 == 0:
            return req("POST", "/ordens", {"veiculo_id": v1["id"], "descricao_problema": f"Load500 #{i}"})
        return req("GET", read_paths[i % len(read_paths)])

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=100) as ex:
        res500 = list(ex.map(mixed_op, range(500)))
    dt500 = time.time() - t0
    bad500 = [r for r in res500 if r[0] not in (200, 201)]
    print(f"[TORTURA 5] 500 reqs mistas com 100 workers ({dt500:.2f}s) -> OK: {500 - len(bad500)}/500 | Falhas: {len(bad500)}")
    assert len(bad500) == 0, f"Falhas na sobrecarga 500: {bad500[:3]}"

    # 8. Auditoria da Collection do Insomnia contra /openapi.json ao vivo
    _, openapi = req("GET", "/openapi.json")
    api_paths = set(openapi["paths"].keys())
    col = json.loads(Path("insomnia_collection.json").read_text(encoding="utf-8"))
    insomnia_reqs = [r for r in col["resources"] if r["_type"] == "request"]
    for ir in insomnia_reqs:
        raw_p = ir["url"].replace("{{ _.base_url }}", "")
        norm_p = re.sub(r"/\d+", "/{id}", raw_p)
        matched = any(re.sub(r"\{[^}]+\}", "{id}", p) == norm_p for p in api_paths)
        assert matched, f"Rota do Insomnia não existe na API: {ir['method']} {raw_p}"
    print(f"[OK] 8. Todas as {len(insomnia_reqs)} rotas do insomnia_collection.json batem 100% com a API ao vivo!")
    print("\n🏆 BATERIA EXTREMA DE TORTURA CONCLUÍDA COM 100% DE APROVAÇÃO E ZERO FALHAS!")


if __name__ == "__main__":
    main()
