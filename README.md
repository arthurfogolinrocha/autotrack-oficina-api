# AutoTrack — API de Oficina e Manutenção de Veículos (Case 05)

API REST desenvolvida em **Python + FastAPI** integrada ao **MySQL 8 (InnoDB)** e containerizada com **Docker Compose** para gestão completa de ordens de serviço, controle transacional de estoque e relatórios gerenciais da oficina **AutoTrack**.

---

## Como Executar (1 Comando)

Pré-requisito: apenas **Docker** e **Docker Compose** instalados.

```bash
git clone https://github.com/arthurfogolinrocha/autotrack-oficina-api.git
cd autotrack-oficina-api
docker compose up
```

Ao subir:
- **API FastAPI:** `http://localhost:8000`
- **Documentação interativa (Swagger UI):** `http://localhost:8000/docs`
- **Health Check:** `http://localhost:8000/health`
- **MySQL 8:** porta `3306` (banco `autotrack` inicializado automaticamente via `db/init.sql`)

Para parar e limpar os volumes (resetar o banco do zero):
```bash
docker compose down -v
```

---

## Testando com a Collection do Insomnia

O arquivo **`insomnia_collection.json`** na raiz do repositório contém **todas as rotas** organizadas por pastas prontas para execução:

1. Abra o **Insomnia**.
2. Vá em **Create → Import From File** (ou `Ctrl/Cmd + I`) e selecione `insomnia_collection.json`.
3. A variável de ambiente `base_url` já vem configurada como `http://localhost:8000`.
4. Execute as requisições em ordem (Clientes → Veículos → Serviços → Peças → Ordens de Serviço → Relatórios).

---

## Modelagem Relacional (MySQL 8 — InnoDB)

```mermaid
erDiagram
    clientes ||--o{ veiculos : possui
    veiculos ||--o{ ordens_servico : recebe
    ordens_servico ||--o{ ordem_servicos : contem
    servicos ||--o{ ordem_servicos : realizado_em
    ordens_servico ||--o{ ordem_pecas : consome
    pecas ||--o{ ordem_pecas : utilizada_em

    clientes {
        int id PK
        varchar nome
        varchar telefone
        varchar email UK
        varchar cpf_cnpj UK
    }
    veiculos {
        int id PK
        int cliente_id FK
        varchar placa UK
        varchar marca
        varchar modelo
        smallint ano
    }
    servicos {
        int id PK
        varchar nome UK
        decimal valor_padrao
    }
    pecas {
        int id PK
        varchar nome UK
        varchar codigo UK
        decimal valor_unitario_padrao
        int quantidade_estoque
    }
    ordens_servico {
        int id PK
        int veiculo_id FK
        enum status
        text descricao_problema
        timestamp aberta_em
        timestamp finalizada_em
        timestamp cancelada_em
    }
    ordem_servicos {
        int id PK
        int ordem_id FK
        int servico_id FK
        decimal valor_cobrado
    }
    ordem_pecas {
        int id PK
        int ordem_id FK
        int peca_id FK
        int quantidade
        decimal valor_unitario
    }
```

---

## Regras de Negócio e Garantias ACID Implementadas

1. **Snapshot de Preços Imutável:** `ordem_servicos.valor_cobrado` e `ordem_pecas.valor_unitario` gravam o valor no momento da associação à ordem. Alterações futuras no cadastro geral de serviços ou peças **não alteram** o valor total de ordens antigas.
2. **Sem Duplicidade de Peças na Mesma Ordem:** restrição `UNIQUE (ordem_id, peca_id)` em `ordem_pecas` (retorna `409 Conflict` com orientação para usar `PATCH` caso queira ajustar a quantidade).
3. **Finalização Atômica com Controle de Concorrência (`SELECT ... FOR UPDATE`):**
   - Ao chamar `POST /ordens/{id}/finalizar`, a API abre uma transação explícita, bloqueia a ordem (`FOR UPDATE`) e bloqueia todas as peças envolvidas em ordem crescente de `peca_id` (`ORDER BY id ASC FOR UPDATE`) para **prevenir deadlocks** em finalizações simultâneas.
   - Valida se **todas** as peças possuem estoque suficiente antes de executar qualquer `UPDATE`. Se qualquer item não tiver estoque, faz **ROLLBACK completo** (`409 Conflict`) e **nenhuma baixa é persistida**.
   - Restrição `CHECK (quantidade_estoque >= 0)` no MySQL garante que o estoque **nunca** assuma valor negativo.
4. **Bloqueio de Edição em Ordens Encerradas:** ordens `FINALIZADA` ou `CANCELADA` bloqueiam adição, alteração ou remoção de serviços e peças (`409 Conflict`).

---

## Resumo das Rotas Implementadas

| Módulo | Rotas |
| :--- | :--- |
| **Sistema** | `GET /health` |
| **Clientes** | `POST /clientes`, `GET /clientes`, `GET /clientes/{id}`, `PUT /clientes/{id}`, `DELETE /clientes/{id}` |
| **Veículos** | `POST /veiculos`, `GET /veiculos`, `GET /veiculos/{id}`, `PUT /veiculos/{id}`, `DELETE /veiculos/{id}`, `GET /veiculos/{id}/historico` |
| **Serviços** | `POST /servicos`, `GET /servicos`, `GET /servicos/{id}`, `PUT /servicos/{id}`, `DELETE /servicos/{id}` |
| **Peças** | `POST /pecas`, `GET /pecas`, `GET /pecas/{id}`, `PUT /pecas/{id}`, `DELETE /pecas/{id}` |
| **Ordens de Serviço** | `POST /ordens`, `GET /ordens`, `GET /ordens/{id}`, `GET /ordens/{id}/total`, `PATCH /ordens/{id}/status`, `POST /ordens/{id}/servicos`, `DELETE /ordens/{id}/servicos/{item_id}`, `POST /ordens/{id}/pecas`, `PATCH /ordens/{id}/pecas/{peca_id}`, `DELETE /ordens/{id}/pecas/{peca_id}`, `POST /ordens/{id}/finalizar`, `POST /ordens/{id}/cancelar` |
| **Relatórios** | `GET /ordens/{id}/total`, `GET /relatorios/ordens-por-veiculo`, `GET /relatorios/pecas-mais-utilizadas`, `GET /relatorios/servicos-mais-realizados`, `GET /relatorios/veiculos-sem-ordens`, `GET /relatorios/estoque-pecas` |

