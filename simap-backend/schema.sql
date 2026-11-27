-- =====================================================================
-- SIMAP v2.0 — Script SEGURO para o schema `railway` (MySQL 8)
-- * CREATE TABLE IF NOT EXISTS: não altera tabelas que já existem.
-- * INSERT IGNORE: não sobrescreve nem duplica registros existentes.
-- * Nenhum DROP / TRUNCATE / DELETE / ALTER.
-- Pode ser executado várias vezes. A API também roda este arquivo no
-- startup (CREATE sempre; INSERTs apenas se a tabela estiver vazia).
-- =====================================================================

CREATE TABLE IF NOT EXISTS regiao_bioma (
  id_bioma            INT AUTO_INCREMENT PRIMARY KEY,
  nome_bioma          VARCHAR(60)  NOT NULL,
  area_total_km2      DECIMAL(12,2) NULL,
  estado_predominante VARCHAR(60)  NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS satelite_alerta_inpe (
  id_alerta          INT AUTO_INCREMENT PRIMARY KEY,
  id_bioma           INT NOT NULL,
  data_hora_deteccao DATETIME NOT NULL,
  latitude           DECIMAL(10,6) NOT NULL,
  longitude          DECIMAL(10,6) NOT NULL,
  tipo_incidente     VARCHAR(100) NOT NULL,
  status_alerta      VARCHAR(20)  NOT NULL DEFAULT 'PENDENTE',
  satelite           VARCHAR(40)  NULL,
  municipio          VARCHAR(120) NULL,
  estado             VARCHAR(60)  NULL,
  frp                DECIMAL(10,2) NULL,
  risco_fogo         DECIMAL(5,2) NULL,
  precipitacao       DECIMAL(8,2) NULL,
  dias_sem_chuva     INT NULL,
  focos_proximos     INT NULL,
  criticidade        VARCHAR(20)  NULL,
  motivo_criticidade VARCHAR(255) NULL,
  INDEX idx_alerta_data (data_hora_deteccao),
  INDEX idx_alerta_status (status_alerta),
  INDEX idx_alerta_criticidade (criticidade),
  CONSTRAINT fk_alerta_bioma FOREIGN KEY (id_bioma) REFERENCES regiao_bioma(id_bioma)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS orgao_fiscalizacao (
  id_orgao         INT AUTO_INCREMENT PRIMARY KEY,
  nome_orgao       VARCHAR(150) NOT NULL,
  sigla            VARCHAR(20)  NOT NULL,
  esfera_atuacao   VARCHAR(50)  NULL,
  telefone_contato VARCHAR(30)  NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS equipe_campo (
  id_equipe              INT AUTO_INCREMENT PRIMARY KEY,
  id_orgao               INT NOT NULL,
  nome_equipe            VARCHAR(120) NOT NULL,
  lider_responsavel      VARCHAR(120) NULL,
  status_disponibilidade VARCHAR(20)  NOT NULL DEFAULT 'DISPONIVEL',
  CONSTRAINT fk_equipe_orgao FOREIGN KEY (id_orgao) REFERENCES orgao_fiscalizacao(id_orgao)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ocorrencia (
  id_ocorrencia     INT AUTO_INCREMENT PRIMARY KEY,
  id_alerta         INT NOT NULL,
  id_orgao          INT NOT NULL,
  data_abertura     DATETIME NOT NULL,
  nivel_severidade  VARCHAR(20) NOT NULL DEFAULT 'MEDIO',
  status_ocorrencia VARCHAR(20) NOT NULL DEFAULT 'EM_ATENDIMENTO',
  CONSTRAINT fk_ocorrencia_alerta FOREIGN KEY (id_alerta) REFERENCES satelite_alerta_inpe(id_alerta),
  CONSTRAINT fk_ocorrencia_orgao  FOREIGN KEY (id_orgao)  REFERENCES orgao_fiscalizacao(id_orgao)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS inspecao (
  id_inspecao     INT AUTO_INCREMENT PRIMARY KEY,
  id_ocorrencia   INT NOT NULL,
  id_equipe       INT NOT NULL,
  data_inspecao   DATETIME NOT NULL,
  relatorio_campo TEXT NULL,
  area_afetada_ha DECIMAL(12,2) NULL,
  CONSTRAINT fk_inspecao_ocorrencia FOREIGN KEY (id_ocorrencia) REFERENCES ocorrencia(id_ocorrencia),
  CONSTRAINT fk_inspecao_equipe     FOREIGN KEY (id_equipe)     REFERENCES equipe_campo(id_equipe)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ---------------------------------------------------------------------
-- Dados iniciais (idempotentes)
-- ---------------------------------------------------------------------
INSERT IGNORE INTO regiao_bioma (id_bioma, nome_bioma, area_total_km2, estado_predominante) VALUES
  (1, 'Amazônia',       4196943.00, 'Amazonas'),
  (2, 'Cerrado',        2036448.00, 'Goiás'),
  (3, 'Mata Atlântica', 1110182.00, 'Minas Gerais'),
  (4, 'Caatinga',        844453.00, 'Bahia'),
  (5, 'Pampa',           176496.00, 'Rio Grande do Sul'),
  (6, 'Pantanal',        150355.00, 'Mato Grosso do Sul');

INSERT IGNORE INTO orgao_fiscalizacao (id_orgao, nome_orgao, sigla, esfera_atuacao, telefone_contato) VALUES
  (1, 'Instituto Brasileiro do Meio Ambiente e dos Recursos Naturais Renováveis', 'IBAMA',  'FEDERAL',   '0800 061 8080'),
  (2, 'Instituto Chico Mendes de Conservação da Biodiversidade',                 'ICMBio', 'FEDERAL',   '(61) 2028-9000'),
  (3, 'Defesa Civil',                                                             'DC',     'ESTADUAL',  '199'),
  (4, 'Polícia Militar Ambiental',                                                'PMA',    'ESTADUAL',  '190');

INSERT IGNORE INTO equipe_campo (id_equipe, id_orgao, nome_equipe, lider_responsavel, status_disponibilidade) VALUES
  (1, 1, 'PrevFogo Alfa',             'Carlos Menezes',  'DISPONIVEL'),
  (2, 1, 'PrevFogo Bravo',            'Ana Ribeiro',     'DISPONIVEL'),
  (3, 2, 'Brigada ICMBio Cerrado',    'João Tavares',    'DISPONIVEL'),
  (4, 2, 'Brigada ICMBio Amazônia',   'Luana Azevedo',   'DISPONIVEL'),
  (5, 3, 'Defesa Civil — Resposta 1', 'Marcos Pereira',  'DISPONIVEL'),
  (6, 4, 'PMA — Pelotão Ambiental',   'Sgt. Rita Gomes', 'DISPONIVEL');
