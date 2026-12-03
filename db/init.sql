CREATE DATABASE IF NOT EXISTS autotrack
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE autotrack;

-- 1. Clientes
CREATE TABLE IF NOT EXISTS clientes (
    id INT AUTO_INCREMENT PRIMARY KEY,
    nome VARCHAR(120) NOT NULL,
    telefone VARCHAR(30) NOT NULL,
    email VARCHAR(120) UNIQUE,
    cpf_cnpj VARCHAR(20) UNIQUE,
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

-- 2. Veículos (cada veículo pertence a um cliente; um cliente pode ter vários veículos)
CREATE TABLE IF NOT EXISTS veiculos (
    id INT AUTO_INCREMENT PRIMARY KEY,
    cliente_id INT NOT NULL,
    placa VARCHAR(10) NOT NULL UNIQUE,
    marca VARCHAR(60) NOT NULL,
    modelo VARCHAR(80) NOT NULL,
    ano SMALLINT UNSIGNED NOT NULL,
    cor VARCHAR(40),
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_veiculos_cliente
        FOREIGN KEY (cliente_id) REFERENCES clientes(id)
        ON UPDATE CASCADE
        ON DELETE RESTRICT,
    INDEX idx_veiculos_cliente (cliente_id)
) ENGINE=InnoDB;

-- 3. Catálogo de Serviços
CREATE TABLE IF NOT EXISTS servicos (
    id INT AUTO_INCREMENT PRIMARY KEY,
    nome VARCHAR(120) NOT NULL UNIQUE,
    descricao TEXT,
    valor_padrao DECIMAL(10, 2) NOT NULL,
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_servicos_valor_padrao CHECK (valor_padrao >= 0)
) ENGINE=InnoDB;

-- 4. Catálogo de Peças com trava de estoque não-negativo no nível do banco
CREATE TABLE IF NOT EXISTS pecas (
    id INT AUTO_INCREMENT PRIMARY KEY,
    nome VARCHAR(120) NOT NULL UNIQUE,
    codigo VARCHAR(40) UNIQUE,
    valor_unitario_padrao DECIMAL(10, 2) NOT NULL,
    quantidade_estoque INT NOT NULL DEFAULT 0,
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_pecas_valor CHECK (valor_unitario_padrao >= 0),
    CONSTRAINT chk_pecas_estoque_nao_negativo CHECK (quantidade_estoque >= 0)
) ENGINE=InnoDB;

-- 5. Ordens de Serviço
CREATE TABLE IF NOT EXISTS ordens_servico (
    id INT AUTO_INCREMENT PRIMARY KEY,
    veiculo_id INT NOT NULL,
    status ENUM('ABERTA', 'EM_EXECUCAO', 'FINALIZADA', 'CANCELADA') NOT NULL DEFAULT 'ABERTA',
    descricao_problema TEXT,
    aberta_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finalizada_em TIMESTAMP NULL DEFAULT NULL,
    cancelada_em TIMESTAMP NULL DEFAULT NULL,
    CONSTRAINT fk_os_veiculo
        FOREIGN KEY (veiculo_id) REFERENCES veiculos(id)
        ON UPDATE CASCADE
        ON DELETE RESTRICT,
    INDEX idx_os_veiculo (veiculo_id),
    INDEX idx_os_status (status)
) ENGINE=InnoDB;

-- 6. Serviços realizados em uma Ordem (armazena valor_cobrado no momento da associação)
CREATE TABLE IF NOT EXISTS ordem_servicos (
    id INT AUTO_INCREMENT PRIMARY KEY,
    ordem_id INT NOT NULL,
    servico_id INT NOT NULL,
    valor_cobrado DECIMAL(10, 2) NOT NULL,
    observacao VARCHAR(255),
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_ordem_servicos_ordem
        FOREIGN KEY (ordem_id) REFERENCES ordens_servico(id)
        ON UPDATE CASCADE
        ON DELETE CASCADE,
    CONSTRAINT fk_ordem_servicos_servico
        FOREIGN KEY (servico_id) REFERENCES servicos(id)
        ON UPDATE CASCADE
        ON DELETE RESTRICT,
    CONSTRAINT chk_ordem_servicos_valor CHECK (valor_cobrado >= 0),
    INDEX idx_ordem_servicos_ordem (ordem_id),
    INDEX idx_ordem_servicos_servico (servico_id)
) ENGINE=InnoDB;

-- 7. Peças utilizadas em uma Ordem
-- Regra de negócio: uma peça NÃO pode aparecer mais de uma vez na mesma ordem (UNIQUE ordem_id, peca_id)
-- e armazena valor_unitario no momento da associação (imutável a mudanças futuras no catálogo)
CREATE TABLE IF NOT EXISTS ordem_pecas (
    id INT AUTO_INCREMENT PRIMARY KEY,
    ordem_id INT NOT NULL,
    peca_id INT NOT NULL,
    quantidade INT NOT NULL,
    valor_unitario DECIMAL(10, 2) NOT NULL,
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_ordem_peca UNIQUE (ordem_id, peca_id),
    CONSTRAINT fk_ordem_pecas_ordem
        FOREIGN KEY (ordem_id) REFERENCES ordens_servico(id)
        ON UPDATE CASCADE
        ON DELETE CASCADE,
    CONSTRAINT fk_ordem_pecas_peca
        FOREIGN KEY (peca_id) REFERENCES pecas(id)
        ON UPDATE CASCADE
        ON DELETE RESTRICT,
    CONSTRAINT chk_ordem_pecas_qtd CHECK (quantidade > 0),
    CONSTRAINT chk_ordem_pecas_valor CHECK (valor_unitario >= 0),
    INDEX idx_ordem_pecas_ordem (ordem_id),
    INDEX idx_ordem_pecas_peca (peca_id)
) ENGINE=InnoDB;

