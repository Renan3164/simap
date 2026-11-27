"""SIMAP v2.0 — API REST (FastAPI) para monitoramento de focos de calor e fluxo operacional.

Tabelas usadas: regiao_bioma, satelite_alerta_inpe, orgao_fiscalizacao,
equipe_campo, ocorrencia, inspecao (schema `railway`, MySQL na Railway).

Convenção de horário: todos os DATETIME são gravados em UTC (o CSV do INPE
já vem em GMT) e devolvidos em ISO-8601 com sufixo "Z".
"""
import asyncio
import csv
import io
import logging
import math
import os
import random
import re
import threading
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from database import escalar, leitura, linha, linhas, transacao
from schemas import (
    AlertaStatusIn,
    EquipeIn,
    EquipeStatusIn,
    InspecaoIn,
    OcorrenciaIn,
    OrgaoIn,
)

log = logging.getLogger("simap")
logging.basicConfig(level=logging.INFO)

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
INPE_BASE_DIARIO = "https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv/diario/Brasil/"
INPE_TIMEOUT = (6, 30)  # (conexão, leitura) em segundos
AUTO_SYNC_MINUTOS = float(os.getenv("AUTO_SYNC_MINUTOS", "10"))  # 0 desliga

STATUS_ALERTA = ("PENDENTE", "EM_ATENDIMENTO", "CONCLUIDO")
STATUS_FINAL = "CONCLUIDO"

# IDs padrão (usados só se regiao_bioma não puder ser lida)
BIOMAS_PADRAO = {
    "amazonia": 1, "cerrado": 2, "mata atlantica": 3,
    "caatinga": 4, "pampa": 5, "pantanal": 6,
}

# Polígonos simplificados (lon, lat) dos 6 biomas — usados para gerar focos
# de contingência dentro do bioma correto e para classificar pontos sem bioma.
POLIGONOS_BIOMA = {
    "pantanal": [(-58.0, -16.0), (-56.5, -15.8), (-55.3, -17.0), (-55.0, -19.0),
                 (-55.8, -20.6), (-57.5, -22.0), (-58.0, -19.5)],
    "pampa": [(-57.6, -30.2), (-55.0, -28.5), (-53.0, -29.0), (-51.0, -30.0),
              (-50.5, -31.0), (-52.5, -33.7), (-53.5, -33.6), (-55.5, -31.0)],
    "caatinga": [(-44.5, -3.5), (-40.5, -3.0), (-37.5, -4.8), (-35.5, -6.5), (-36.0, -9.0),
                 (-38.0, -11.5), (-40.0, -14.5), (-41.5, -15.5), (-43.5, -15.0),
                 (-43.5, -10.0), (-42.5, -6.0)],
    "mata atlantica": [(-35.0, -6.0), (-35.5, -9.0), (-38.5, -13.0), (-39.3, -17.8),
                       (-40.5, -21.0), (-42.0, -23.0), (-46.0, -24.2), (-48.5, -26.5),
                       (-49.0, -29.0), (-51.0, -29.8), (-53.5, -28.0), (-54.5, -25.5),
                       (-53.5, -23.0), (-50.0, -22.5), (-47.0, -21.0), (-44.5, -20.5),
                       (-42.5, -18.0), (-40.5, -15.5), (-38.5, -11.5), (-36.0, -9.5)],
    "cerrado": [(-60.0, -14.0), (-56.0, -14.0), (-52.0, -12.0), (-49.5, -8.5), (-47.0, -5.0),
                (-44.0, -3.5), (-42.5, -6.0), (-43.5, -10.0), (-44.0, -14.0), (-43.5, -18.0),
                (-45.0, -20.5), (-47.5, -22.5), (-51.0, -22.5), (-54.0, -21.0),
                (-55.5, -18.0), (-57.0, -16.0)],
    "amazonia": [(-73.5, -7.5), (-70.0, -11.0), (-65.0, -12.5), (-60.0, -13.8), (-56.0, -13.5),
                 (-52.0, -12.0), (-50.0, -9.5), (-48.5, -6.0), (-46.0, -4.5), (-44.5, -2.5),
                 (-48.0, -0.5), (-50.5, 1.5), (-51.5, 4.0), (-60.0, 4.5), (-64.0, 2.0),
                 (-67.0, 1.5), (-70.0, -1.0), (-73.0, -4.0)],
}
# Peso relativo de cada bioma na simulação (aprox. distribuição histórica de focos)
PESO_SIMULACAO = {"amazonia": 40, "cerrado": 30, "caatinga": 10,
                  "mata atlantica": 9, "pantanal": 8, "pampa": 3}


# ---------------------------------------------------------------------------
# Utilitários
# ---------------------------------------------------------------------------
def agora_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def normalizar(txt: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", txt or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def ponto_no_poligono(lon: float, lat: float, poligono) -> bool:
    dentro = False
    j = len(poligono) - 1
    for i, (xi, yi) in enumerate(poligono):
        xj, yj = poligono[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            dentro = not dentro
        j = i
    return dentro


def bioma_por_coordenada(lat: float, lon: float) -> Optional[str]:
    for chave, poligono in POLIGONOS_BIOMA.items():  # ordem: biomas menores primeiro
        if ponto_no_poligono(lon, lat, poligono):
            return chave
    return None


def ponto_aleatorio(chave_bioma: str) -> tuple[float, float]:
    poligono = POLIGONOS_BIOMA[chave_bioma]
    lons = [p[0] for p in poligono]
    lats = [p[1] for p in poligono]
    for _ in range(500):
        lon = random.uniform(min(lons), max(lons))
        lat = random.uniform(min(lats), max(lats))
        if ponto_no_poligono(lon, lat, poligono):
            return round(lat, 6), round(lon, 6)
    return round(sum(lats) / len(lats), 6), round(sum(lons) / len(lons), 6)


def serializar(valor):
    if isinstance(valor, datetime):
        return valor.isoformat() + "Z"
    if isinstance(valor, Decimal):  # SUM()/COUNT() inteiros -> int; DECIMAL(x,y) -> float
        return int(valor) if valor.as_tuple().exponent >= 0 else float(valor)
    return valor


def limpar(registros):
    if isinstance(registros, dict):
        return {k: serializar(v) for k, v in registros.items()}
    return [limpar(r) for r in registros]


def mapa_biomas(conn) -> dict[str, int]:
    try:
        rows = linhas(conn, "SELECT id_bioma, nome_bioma FROM regiao_bioma")
        mapa = {normalizar(r["nome_bioma"]): r["id_bioma"] for r in rows}
        return mapa or dict(BIOMAS_PADRAO)
    except Exception:
        return dict(BIOMAS_PADRAO)


# ---------------------------------------------------------------------------
# Bootstrap do schema (CREATE TABLE IF NOT EXISTS + seed se vazio)
# ---------------------------------------------------------------------------
def _comandos_sql() -> list[str]:
    caminho = Path(__file__).with_name("schema.sql")
    if not caminho.exists():
        return []
    sem_comentarios = "\n".join(
        l for l in caminho.read_text(encoding="utf-8").splitlines() if not l.strip().startswith("--")
    )
    return [c.strip() for c in sem_comentarios.split(";") if c.strip()]


_PALAVRAS_NAO_COLUNA = {"PRIMARY", "INDEX", "KEY", "UNIQUE", "CONSTRAINT", "FOREIGN", "FULLTEXT", "CHECK"}


def colunas_esperadas() -> dict[str, list[tuple[str, str]]]:
    """{tabela: [(coluna, definição)]} extraído dos CREATE TABLE do schema.sql."""
    esperado: dict[str, list[tuple[str, str]]] = {}
    for cmd in _comandos_sql():
        m = re.match(r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*)\)[^)]*$", cmd, re.S | re.I)
        if not m:
            continue
        cols = []
        for linha_def in m.group(2).splitlines():
            linha_def = linha_def.strip().rstrip(",")
            partes = linha_def.split(None, 1)
            if len(partes) == 2 and partes[0].upper() not in _PALAVRAS_NAO_COLUNA:
                cols.append((partes[0], partes[1]))
        esperado[m.group(1)] = cols
    return esperado


def _definicao_para_add(definicao: str) -> str:
    """Adiciona a coluna de forma segura numa tabela que já tem linhas:
    sem AUTO_INCREMENT/PRIMARY KEY e, se for NOT NULL sem DEFAULT, como NULL."""
    d = re.sub(r"\bAUTO_INCREMENT\b|\bPRIMARY KEY\b", "", definicao, flags=re.I)
    if re.search(r"\bNOT NULL\b", d, re.I) and not re.search(r"\bDEFAULT\b", d, re.I):
        d = re.sub(r"\bNOT NULL\b", "NULL", d, flags=re.I)
    return re.sub(r"\s+", " ", d).strip()


def diagnostico_schema(conn) -> dict:
    existentes: dict[str, set[str]] = {}
    obrigatorias: dict[str, dict[str, str]] = {}  # NOT NULL, sem DEFAULT, sem AUTO_INCREMENT
    for r in linhas(conn, """
        SELECT TABLE_NAME AS t, COLUMN_NAME AS c, COLUMN_TYPE AS tipo, IS_NULLABLE AS nulo,
               COLUMN_DEFAULT AS padrao, EXTRA AS extra
        FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
    """):
        t, c = r["t"].lower(), r["c"].lower()
        existentes.setdefault(t, set()).add(c)
        if r["nulo"] == "NO" and r["padrao"] is None and "auto_increment" not in (r["extra"] or "").lower():
            obrigatorias.setdefault(t, {})[c] = r["tipo"]
    resultado = {}
    for tabela, cols in colunas_esperadas().items():
        t = tabela.lower()
        atuais = existentes.get(t)
        extras = sorted(atuais - {c.lower() for c, _ in cols}) if atuais else []
        resultado[tabela] = {
            "existe": atuais is not None,
            "colunas_faltando": [c for c, _ in cols if atuais is not None and c.lower() not in atuais],
            "colunas_extras": extras,
            # colunas legadas que a API não preenche e que bloqueariam INSERTs
            "extras_obrigatorias": {c: obrigatorias[t][c] for c in extras if c in obrigatorias.get(t, {})},
        }
    return resultado


def migrar_colunas_faltantes(conn) -> list[str]:
    """CREATE TABLE IF NOT EXISTS não altera tabelas antigas: adiciona as colunas que faltam."""
    aplicadas = []
    defs = {t: dict(cols) for t, cols in colunas_esperadas().items()}
    for tabela, info in diagnostico_schema(conn).items():
        for col in info["colunas_faltando"]:
            sql = f"ALTER TABLE `{tabela}` ADD COLUMN `{col}` {_definicao_para_add(defs[tabela][col])}"
            conn.exec_driver_sql(sql)
            aplicadas.append(sql)
            log.warning("Migração aplicada: %s", sql)
        for col, tipo in info["extras_obrigatorias"].items():
            sql = f"ALTER TABLE `{tabela}` MODIFY COLUMN `{col}` {tipo} NULL"
            conn.exec_driver_sql(sql)
            aplicadas.append(sql)
            log.warning("Migração aplicada: %s", sql)
    # Índices declarados no schema.sql que não existem na tabela antiga
    existentes = {(r["t"].lower(), r["i"].lower()) for r in linhas(conn, """
        SELECT DISTINCT TABLE_NAME AS t, INDEX_NAME AS i FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
    """)}
    for cmd in _comandos_sql():
        m = re.match(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", cmd, re.I)
        if not m:
            continue
        for nome, cols in re.findall(r"^\s*INDEX\s+(\w+)\s*\(([^)]+)\)", cmd, re.I | re.M):
            if (m.group(1).lower(), nome.lower()) not in existentes:
                sql = f"CREATE INDEX `{nome}` ON `{m.group(1)}` ({cols})"
                conn.exec_driver_sql(sql)
                aplicadas.append(sql)
                log.warning("Migração aplicada: %s", sql)
    return aplicadas


def garantir_schema_e_seed() -> None:
    comandos = _comandos_sql()
    with transacao() as conn:
        for cmd in comandos:
            if cmd.upper().startswith("CREATE TABLE"):
                conn.exec_driver_sql(cmd)
    with transacao() as conn:
        migrar_colunas_faltantes(conn)
    for cmd in comandos:
        m = re.match(r"INSERT IGNORE INTO\s+(\w+)", cmd, re.I)
        if not m:
            continue
        try:  # cada seed na sua transação: uma falha não impede as demais
            with transacao() as conn:
                if escalar(conn, f"SELECT COUNT(*) FROM {m.group(1)}") == 0:
                    conn.exec_driver_sql(cmd)
                    log.info("Seed aplicado em %s", m.group(1))
        except Exception as e:
            log.error("Seed de %s falhou: %s", m.group(1), e)


# ---------------------------------------------------------------------------
# Ingestão INPE
# ---------------------------------------------------------------------------
def url_csv_inpe(dia) -> str:
    return f"{INPE_BASE_DIARIO}focos_diario_br_{dia:%Y%m%d}.csv"


def baixar_csv_dia(dia) -> Optional[str]:
    url = url_csv_inpe(dia)
    try:
        resp = requests.get(url, timeout=INPE_TIMEOUT, headers={"User-Agent": "SIMAP/2.0"})
        if resp.status_code == 200 and resp.content:
            txt = resp.content.decode("utf-8-sig", errors="replace")
            if "lat" in txt[:300] and "lon" in txt[:300]:
                return txt
    except requests.RequestException as e:
        log.warning("INPE indisponível (%s): %s", url, e)
    return None


def baixar_csv_inpe() -> tuple[Optional[str], Optional[str]]:
    """Baixa o CSV diário mais recente (hoje UTC; se ainda não existir, ontem)."""
    hoje = datetime.now(timezone.utc).date()
    for dia in (hoje, hoje - timedelta(days=1)):
        txt = baixar_csv_dia(dia)
        if txt:
            return txt, url_csv_inpe(dia)
    return None, None


# ---------------------------------------------------------------------------
# Criticidade ambiental (filtro de falsos positivos)
# ---------------------------------------------------------------------------
# Colunas reais do CSV diário do INPE:
#   id, lat, lon, data_hora_gmt, satelite, municipio, estado, pais, municipio_id,
#   estado_id, pais_id, numero_dias_sem_chuva, precipitacao, risco_fogo, bioma, frp
# No arquivo diário, risco_fogo / precipitacao / numero_dias_sem_chuva costumam vir
# vazios (são preenchidos depois pelo INPE) e valores negativos (-999) significam
# "sem dado". FRP (Fire Radiative Power, MW) vem para quase todos os sensores, mas a
# escala depende do tamanho do pixel: VIIRS (375 m) mediana ~1,5 MW; GOES (2 km) ~65 MW.
CRITICIDADES = ("critico", "moderado", "fraco", "ruido_urbano")
CRITICIDADES_RELEVANTES = ("critico", "moderado")

# (abaixo disto = anomalia fraca, a partir disto = queima intensa) em MW, por família de sensor
FRP_LIMIARES = {
    "VIIRS": (1.0, 8.0),
    "MODIS": (5.0, 30.0),
    "GOES": (25.0, 150.0),
    "MSG": (10.0, 60.0),
    "AVHRR": (3.0, 20.0),
}

# Áreas urbanas densas (centro lat, lon, raio km): capitais e regiões metropolitanas.
# Nelas, detecções térmicas costumam ser telhados, asfalto, chaminés e iluminação —
# não incêndio florestal nem desmatamento.
CENTROS_URBANOS = [
    ("São Paulo", -23.550, -46.633, 30), ("Rio de Janeiro", -22.906, -43.197, 25),
    ("Belo Horizonte", -19.920, -43.938, 18), ("Brasília", -15.794, -47.882, 15),
    ("Salvador", -12.971, -38.501, 15), ("Fortaleza", -3.732, -38.527, 15),
    ("Recife", -8.054, -34.881, 15), ("Porto Alegre", -30.035, -51.218, 18),
    ("Curitiba", -25.429, -49.271, 15), ("Manaus", -3.119, -60.022, 12),
    ("Belém", -1.456, -48.490, 12), ("Goiânia", -16.686, -49.265, 12),
    ("Campinas", -22.906, -47.061, 12), ("São Luís", -2.530, -44.303, 10),
    ("Maceió", -9.666, -35.735, 8), ("Natal", -5.795, -35.209, 9),
    ("Teresina", -5.089, -42.802, 10), ("João Pessoa", -7.115, -34.864, 8),
    ("Aracaju", -10.947, -37.073, 8), ("Campo Grande", -20.470, -54.620, 10),
    ("Cuiabá", -15.601, -56.097, 10), ("Florianópolis", -27.595, -48.548, 10),
    ("Vitória", -20.315, -40.312, 10), ("Porto Velho", -8.761, -63.900, 7),
    ("Macapá", 0.035, -51.070, 7), ("Boa Vista", 2.820, -60.672, 7),
    ("Rio Branco", -9.975, -67.810, 7), ("Palmas", -10.184, -48.333, 6),
    ("Santos", -23.961, -46.333, 8), ("São José dos Campos", -23.179, -45.887, 8),
    ("Sorocaba", -23.501, -47.458, 8), ("Ribeirão Preto", -21.177, -47.810, 8),
    ("Uberlândia", -18.918, -48.277, 8), ("Joinville", -26.304, -48.846, 8),
    ("Londrina", -23.310, -51.163, 8), ("Juiz de Fora", -21.764, -43.350, 7),
]
# Fontes térmicas industriais conhecidas (siderúrgicas, refinarias, polos petroquímicos):
# são a principal causa de "focos" persistentes que não são queimadas.
FONTES_INDUSTRIAIS = [
    ("Polo de Cubatão", -23.870, -46.420, 6), ("CSN Volta Redonda", -22.512, -44.100, 5),
    ("Usiminas Ipatinga", -19.490, -42.530, 5), ("ArcelorMittal Tubarão", -20.240, -40.230, 5),
    ("REPLAN Paulínia", -22.720, -47.140, 5), ("REDUC Duque de Caxias", -22.710, -43.270, 5),
    ("Polo de Camaçari", -12.660, -38.320, 7), ("Gerdau Ouro Branco", -20.520, -43.700, 5),
    ("Refinaria Abreu e Lima", -8.390, -34.980, 5), ("REPAR Araucária", -25.570, -49.350, 5),
]


def _dist_km(lat1, lon1, lat2, lon2) -> float:
    dlat = (lat2 - lat1) * 111.32
    dlon = (lon2 - lon1) * 111.32 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dlat, dlon)


def area_urbana(lat: float, lon: float) -> Optional[str]:
    for nome, clat, clon, raio in FONTES_INDUSTRIAIS:
        if _dist_km(lat, lon, clat, clon) <= raio:
            return f"fonte industrial: {nome}"
    for nome, clat, clon, raio in CENTROS_URBANOS:
        if _dist_km(lat, lon, clat, clon) <= raio:
            return f"área urbana densa: {nome}"
    return None


def familia_sensor(satelite: Optional[str]) -> Optional[str]:
    s = (satelite or "").upper()
    if any(x in s for x in ("NOAA-20", "NOAA-21", "NPP", "VIIRS", "SIMULA")):
        return "VIIRS"
    if any(x in s for x in ("AQUA", "TERRA", "MODIS")):
        return "MODIS"
    if "GOES" in s:
        return "GOES"
    if "MSG" in s:
        return "MSG"
    if "METOP" in s or re.search(r"NOAA-1\d", s):
        return "AVHRR"
    return None


def satelite_do_tipo(tipo: Optional[str]) -> Optional[str]:
    m = re.search(r"\(([^)]+)\)\s*$", tipo or "")
    return m.group(1).strip() if m else None


def _num(v) -> Optional[float]:
    try:
        x = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return None if x < 0 or math.isnan(x) else x  # INPE usa -999 para "sem dado"


def classificar_foco(lat, lon, satelite=None, frp=None, risco_fogo=None, precipitacao=None,
                     dias_sem_chuva=None, focos_proximos=None) -> tuple[str, str]:
    """Devolve (criticidade, motivo). critico/moderado = provável queimada/desmatamento real."""
    lat, lon = float(lat), float(lon)
    frp, risco_fogo, precipitacao, dias_sem_chuva = map(_num, (frp, risco_fogo, precipitacao, dias_sem_chuva))
    fam = familia_sensor(satelite)
    lim = FRP_LIMIARES.get(fam)
    motivos = []

    if frp is not None and lim:
        nivel = 0 if frp < lim[0] else 2 if frp >= lim[1] else 1
        motivos.append(f"FRP {frp:g} MW ({('fraco', 'médio', 'alto')[nivel]} p/ {fam})")
    else:
        nivel = 1
        motivos.append("sem FRP")
    if risco_fogo is not None:
        if risco_fogo >= 0.7:
            nivel += 1
            motivos.append(f"risco de fogo {risco_fogo:.2f}")
        elif risco_fogo <= 0.15:
            nivel -= 1
            motivos.append(f"risco de fogo baixo {risco_fogo:.2f}")
    if precipitacao is not None and precipitacao >= 10:
        nivel -= 1
        motivos.append(f"chuva {precipitacao:g} mm")
    if dias_sem_chuva is not None and dias_sem_chuva >= 20 and risco_fogo is None:
        nivel += 1
        motivos.append(f"{int(dias_sem_chuva)} dias sem chuva")
    # Várias detecções no entorno confirmam que uma anomalia fraca não é ruído isolado,
    # mas não tornam o foco crítico sozinhas (o GOES redetecta o mesmo pixel a cada 10 min).
    if nivel <= 0 and focos_proximos and focos_proximos >= 3:
        nivel = 1
        motivos.append(f"confirmado por {int(focos_proximos)} detecções vizinhas")
    nivel = max(0, min(2, nivel))

    urbano = area_urbana(lat, lon)
    if urbano:
        if frp is not None and lim and frp >= lim[1] * 2:
            return "moderado", f"{urbano}, mas intensidade muito alta; " + "; ".join(motivos)
        return "ruido_urbano", urbano
    return ("fraco", "moderado", "critico")[nivel], "; ".join(motivos)


def _contar_vizinhos(focos: list[dict], passo: float = 0.05) -> None:
    """Detecções no raio de ~5 km (grade 3x3 de 0,05°) no mesmo arquivo: frente de fogo ativa."""
    grade: dict[tuple[int, int], int] = {}
    for f in focos:
        c = (int(math.floor(f["lat"] / passo)), int(math.floor(f["lon"] / passo)))
        grade[c] = grade.get(c, 0) + 1
    for f in focos:
        i, j = int(math.floor(f["lat"] / passo)), int(math.floor(f["lon"] / passo))
        f["focos_proximos"] = sum(grade.get((i + di, j + dj), 0) for di in (-1, 0, 1) for dj in (-1, 0, 1)) - 1


def ler_csv_inpe(conteudo: str) -> list[dict]:
    """Todas as linhas válidas do CSV, com os campos reais do INPE."""
    focos, vistos = [], set()
    for bruto in csv.DictReader(io.StringIO(conteudo)):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in bruto.items()}
        try:
            lat = float(row.get("lat", ""))
            lon = float(row.get("lon", ""))
            dt_txt = row.get("data_hora_gmt") or row.get("data") or ""
            dt = datetime.strptime(dt_txt[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if not (-34.5 <= lat <= 6.0 and -74.5 <= lon <= -28.0):
            continue
        ident = (dt, round(lat, 4), round(lon, 4))
        if ident in vistos:
            continue
        vistos.add(ident)
        dias = _num(row.get("numero_dias_sem_chuva"))
        focos.append({
            "data": dt, "lat": round(lat, 6), "lon": round(lon, 6),
            "bioma_csv": row.get("bioma", ""),
            "satelite": (row.get("satelite") or "INPE")[:40],
            "municipio": (row.get("municipio") or None) and row["municipio"][:120],
            "estado": (row.get("estado") or None) and row["estado"][:60],
            "frp": _num(row.get("frp")),
            "risco_fogo": _num(row.get("risco_fogo")),
            "precipitacao": _num(row.get("precipitacao")),
            "dias_sem_chuva": int(dias) if dias is not None else None,
        })
    _contar_vizinhos(focos)
    return focos


def _aplicar_classificacao(f: dict) -> dict:
    f["criticidade"], motivo = classificar_foco(
        f["lat"], f["lon"], f.get("satelite"), f.get("frp"), f.get("risco_fogo"),
        f.get("precipitacao"), f.get("dias_sem_chuva"), f.get("focos_proximos"))
    f["motivo_criticidade"] = motivo[:255]
    return f


def parse_focos_inpe(conteudo: str, biomas: dict[str, int]) -> list[dict]:
    focos = []
    for f in ler_csv_inpe(conteudo):
        chave = normalizar(f["bioma_csv"]) or bioma_por_coordenada(f["lat"], f["lon"])
        id_bioma = biomas.get(chave) if chave else None
        if id_bioma is None:
            continue
        f.update(id_bioma=id_bioma, chave_bioma=chave, tipo=f"Foco de Calor ({f['satelite']})"[:100])
        focos.append(_aplicar_classificacao(f))
    return focos


def selecionar_diverso(focos: list[dict], limite: int) -> list[dict]:
    """Prioriza focos relevantes (crítico > moderado > fraco > ruído) e, dentro de cada nível,
    os mais recentes, alternando entre biomas para cobrir o país todo."""
    ordem = {c: i for i, c in enumerate(CRITICIDADES)}
    por_bioma: dict[int, list[dict]] = {}
    for f in sorted(focos, key=lambda f: (ordem.get(f.get("criticidade"), 9), -f["data"].timestamp())):
        por_bioma.setdefault(f["id_bioma"], []).append(f)
    filas = list(por_bioma.values())
    escolhidos = []
    while filas and len(escolhidos) < limite:
        for fila in list(filas):
            if not fila:
                filas.remove(fila)
                continue
            escolhidos.append(fila.pop(0))
            if len(escolhidos) >= limite:
                break
    return escolhidos


def remover_existentes(conn, focos: list[dict]) -> list[dict]:
    if not focos:
        return []
    inicio = min(f["data"] for f in focos)
    fim = max(f["data"] for f in focos)
    existentes = {
        (r["data_hora_deteccao"], round(float(r["latitude"]), 4), round(float(r["longitude"]), 4))
        for r in linhas(conn, """
            SELECT data_hora_deteccao, latitude, longitude FROM satelite_alerta_inpe
            WHERE data_hora_deteccao BETWEEN :ini AND :fim
        """, ini=inicio, fim=fim)
    }
    return [f for f in focos if (f["data"], round(f["lat"], 4), round(f["lon"], 4)) not in existentes]


def gerar_focos_contingencia(biomas: dict[str, int], quantidade: int) -> list[dict]:
    """Focos dinâmicos (timestamp atual) dentro dos polígonos reais dos biomas,
    com FRP sintético na escala do VIIRS para passar pela mesma classificação."""
    chaves = [c for c in PESO_SIMULACAO if c in biomas]
    pesos = [PESO_SIMULACAO[c] for c in chaves]
    agora = agora_utc()
    focos = []
    for _ in range(quantidade):
        chave = random.choices(chaves, weights=pesos)[0]
        lat, lon = ponto_aleatorio(chave)
        focos.append(_aplicar_classificacao({
            "id_bioma": biomas[chave], "chave_bioma": chave,
            "data": agora - timedelta(seconds=random.randint(0, 600)),
            "lat": lat, "lon": lon, "tipo": "Foco de Calor (Simulação SIMAP)",
            "satelite": "SIMULACAO", "municipio": None, "estado": None,
            "frp": round(random.lognormvariate(0.6, 1.1), 2),
            "risco_fogo": None, "precipitacao": None, "dias_sem_chuva": None, "focos_proximos": 0,
        }))
    return focos


def inserir_focos(conn, focos: list[dict]) -> int:
    if not focos:
        return 0
    conn.execute(text("""
        INSERT INTO satelite_alerta_inpe
            (id_bioma, data_hora_deteccao, latitude, longitude, tipo_incidente, status_alerta,
             satelite, municipio, estado, frp, risco_fogo, precipitacao, dias_sem_chuva,
             focos_proximos, criticidade, motivo_criticidade)
        VALUES (:id_bioma, :data, :lat, :lon, :tipo, 'PENDENTE',
                :satelite, :municipio, :estado, :frp, :risco_fogo, :precipitacao, :dias_sem_chuva,
                :focos_proximos, :criticidade, :motivo_criticidade)
    """), focos)
    return len(focos)


def _contagem_criticidade(focos: list[dict]) -> dict:
    return {c: sum(1 for f in focos if f.get("criticidade") == c) for c in CRITICIDADES}


def executar_sincronizacao(limite: int = 30, fonte: str = "auto") -> dict:
    limite = max(1, min(limite, 500))
    conteudo, url = (None, None) if fonte == "simulacao" else baixar_csv_inpe()

    with transacao() as conn:
        biomas = mapa_biomas(conn)
        if conteudo:
            todos = parse_focos_inpe(conteudo, biomas)
            novos = remover_existentes(conn, todos)
            escolhidos = selecionar_diverso(novos, limite)
            inseridos = inserir_focos(conn, escolhidos)
            return {
                "status": "Sucesso",
                "fonte": "INPE - Programa Queimadas (CSV diário)",
                "url": url,
                "focos_no_arquivo": len(todos),
                "criticidade_no_arquivo": _contagem_criticidade(todos),
                "novos_alertas_inseridos": inseridos,
                "criticidade_inseridos": _contagem_criticidade(escolhidos),
                "sincronizado_em": agora_utc().isoformat() + "Z",
            }
        if fonte == "inpe":
            raise HTTPException(503, "Serviço do INPE indisponível no momento.")
        focos = gerar_focos_contingencia(biomas, min(limite, random.randint(3, 8)))
        inseridos = inserir_focos(conn, focos)
        return {
            "status": "Sucesso",
            "fonte": "Simulação SIMAP (INPE indisponível)" if fonte == "auto" else "Simulação SIMAP",
            "url": None,
            "novos_alertas_inseridos": inseridos,
            "criticidade_inseridos": _contagem_criticidade(focos),
            "sincronizado_em": agora_utc().isoformat() + "Z",
        }


# ---------------------------------------------------------------------------
# Reclassificação dos alertas já salvos
# ---------------------------------------------------------------------------
_reclassificando = threading.Lock()


def _complementar_com_csv(rows: list[dict], max_dias: int = 4) -> int:
    """Preenche FRP / satélite / município dos alertas antigos casando (data, lat, lon)
    com os CSVs diários do INPE (só para os dias que ainda estão no servidor)."""
    faltando = [r for r in rows if r["frp"] is None and r["focos_proximos"] is None
                and r["satelite"] and r["satelite"] != "SIMULACAO"]
    dias = sorted({r["data_hora_deteccao"].date() for r in faltando}, reverse=True)[:max_dias]
    preenchidos = 0
    for dia in dias:
        txt = baixar_csv_dia(dia)
        if not txt:
            continue
        idx = {(f["data"], round(f["lat"], 4), round(f["lon"], 4)): f for f in ler_csv_inpe(txt)}
        for r in faltando:
            f = idx.get((r["data_hora_deteccao"], round(float(r["latitude"]), 4), round(float(r["longitude"]), 4)))
            if f and r.get("focos_proximos") is None:  # focos_proximos marca "já complementado"
                for k in ("satelite", "municipio", "estado", "frp", "risco_fogo", "precipitacao",
                          "dias_sem_chuva", "focos_proximos"):
                    if r.get(k) is None:
                        r[k] = f[k]
                r["_complementado"] = True
                preenchidos += 1
    return preenchidos


def reclassificar_alertas(complementar_inpe: bool = True) -> dict:
    """Recalcula criticidade de todos os alertas (idempotente, não apaga nada)."""
    if not _reclassificando.acquire(blocking=False):
        return {"status": "em_andamento"}
    try:
        with leitura() as conn:
            rows = linhas(conn, """
                SELECT id_alerta, data_hora_deteccao, latitude, longitude, tipo_incidente,
                       satelite, municipio, estado, frp, risco_fogo, precipitacao, dias_sem_chuva,
                       focos_proximos, criticidade, motivo_criticidade
                FROM satelite_alerta_inpe
            """)
        for r in rows:
            r["_sat_original"] = r["satelite"]
            r["satelite"] = r["satelite"] or satelite_do_tipo(r["tipo_incidente"])
            if r["satelite"] and "SIMULA" in r["satelite"].upper():
                r["satelite"] = "SIMULACAO"
        complementados = _complementar_com_csv(rows) if complementar_inpe else 0

        mudancas = []
        for r in rows:
            crit, motivo = classificar_foco(r["latitude"], r["longitude"], r["satelite"], r["frp"],
                                            r["risco_fogo"], r["precipitacao"], r["dias_sem_chuva"],
                                            r["focos_proximos"])
            novo = {"id": r["id_alerta"], "crit": crit, "motivo": motivo[:255],
                    "sat": (r["satelite"] or None) and r["satelite"][:40],
                    "mun": r["municipio"], "uf": r["estado"],
                    "frp": r["frp"], "risco": r["risco_fogo"], "prec": r["precipitacao"],
                    "dias": r["dias_sem_chuva"], "viz": r["focos_proximos"]}
            if ((crit, novo["motivo"]) != (r["criticidade"], r["motivo_criticidade"])
                    or r.get("_complementado") or r["_sat_original"] != novo["sat"]):
                mudancas.append(novo)

        if mudancas:
            with transacao() as conn:
                conn.exec_driver_sql("""
                    CREATE TEMPORARY TABLE IF NOT EXISTS tmp_reclass (
                      id INT PRIMARY KEY, crit VARCHAR(20), motivo VARCHAR(255), sat VARCHAR(40),
                      mun VARCHAR(120), uf VARCHAR(60), frp DECIMAL(10,2), risco DECIMAL(5,2),
                      prec DECIMAL(8,2), dias INT, viz INT)
                """)
                conn.exec_driver_sql("DELETE FROM tmp_reclass")
                for i in range(0, len(mudancas), 1000):
                    conn.execute(text("""
                        INSERT INTO tmp_reclass (id, crit, motivo, sat, mun, uf, frp, risco, prec, dias, viz)
                        VALUES (:id, :crit, :motivo, :sat, :mun, :uf, :frp, :risco, :prec, :dias, :viz)
                    """), mudancas[i:i + 1000])
                conn.exec_driver_sql("""
                    UPDATE satelite_alerta_inpe a JOIN tmp_reclass t ON t.id = a.id_alerta
                    SET a.criticidade = t.crit, a.motivo_criticidade = t.motivo,
                        a.satelite = COALESCE(a.satelite, t.sat), a.municipio = COALESCE(a.municipio, t.mun),
                        a.estado = COALESCE(a.estado, t.uf), a.frp = COALESCE(a.frp, t.frp),
                        a.risco_fogo = COALESCE(a.risco_fogo, t.risco),
                        a.precipitacao = COALESCE(a.precipitacao, t.prec),
                        a.dias_sem_chuva = COALESCE(a.dias_sem_chuva, t.dias),
                        a.focos_proximos = COALESCE(a.focos_proximos, t.viz)
                """)
                conn.exec_driver_sql("DROP TEMPORARY TABLE IF EXISTS tmp_reclass")
        with leitura() as conn:
            contagem = {r["c"] or "sem_classificacao": int(r["n"]) for r in linhas(
                conn, "SELECT criticidade AS c, COUNT(*) AS n FROM satelite_alerta_inpe GROUP BY criticidade")}
        resultado = {"status": "ok", "alertas": len(rows), "atualizados": len(mudancas),
                     "complementados_com_csv_inpe": complementados, "por_criticidade": contagem}
        log.info("Reclassificação: %s", resultado)
        return resultado
    finally:
        _reclassificando.release()


async def _loop_auto_sync():
    while True:
        await asyncio.sleep(AUTO_SYNC_MINUTOS * 60)
        try:
            r = await asyncio.to_thread(executar_sincronizacao, 30, "inpe")
            log.info("Auto-sync INPE: %s novos", r.get("novos_alertas_inseridos"))
        except Exception as e:  # nunca derruba a API
            log.warning("Auto-sync falhou: %s", getattr(e, "detail", e))


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await asyncio.to_thread(garantir_schema_e_seed)
    except Exception as e:
        log.error("Bootstrap do schema falhou (API segue no ar): %s", e)
    tarefa = asyncio.create_task(_loop_auto_sync()) if AUTO_SYNC_MINUTOS > 0 else None
    # Reclassifica os alertas já salvos em segundo plano (não atrasa o startup)
    reclass = asyncio.create_task(asyncio.to_thread(_reclassificar_seguro))
    yield
    for t in (tarefa, reclass):
        if t:
            t.cancel()


def _reclassificar_seguro():
    try:
        reclassificar_alertas(True)
    except Exception as e:
        log.error("Reclassificação de alertas falhou: %s", e)


app = FastAPI(title="SIMAP - Integração INPE", version="2.1", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://simap123.netlify.app", "*"],
    allow_credentials=False,  # obrigatório para que "*" funcione em testes locais
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def erro_inesperado(request: Request, exc: Exception):
    log.exception("Erro não tratado em %s", request.url.path)
    resp = JSONResponse(status_code=500,
                        content={"detail": f"Erro interno: {type(exc).__name__}: {str(exc)[:300]}"})
    # Respostas de erro geradas aqui não passam pelo CORSMiddleware.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.get("/diagnostico/schema")
def diagnostico():
    with leitura() as conn:
        return diagnostico_schema(conn)


@app.post("/diagnostico/migrar")
def migrar():
    garantir_schema_e_seed()
    with leitura() as conn:
        return {"status": "ok", "schema": diagnostico_schema(conn)}


@app.get("/")
def status_api():
    return {"sistema": "SIMAP", "versao": "2.1", "status": "Online", "fonte": "INPE - Programa Queimadas"}


@app.get("/health")
def health():
    try:
        with leitura() as conn:
            escalar(conn, "SELECT 1")
        return {"api": "ok", "banco": "ok", "horario_utc": agora_utc().isoformat() + "Z"}
    except Exception as e:
        raise HTTPException(503, f"Banco indisponível: {e}")


# ---------------------------------------------------------------------------
# Sincronização
# ---------------------------------------------------------------------------
@app.post("/sincronizar-inpe")
def sincronizar_dados_inpe(
    limite: int = Query(30, ge=1, le=500),
    fonte: str = Query("auto", pattern="^(auto|inpe|simulacao)$"),
):
    try:
        return executar_sincronizacao(limite, fonte)
    except HTTPException:
        raise
    except Exception as erro:
        log.exception("Erro na sincronização")
        raise HTTPException(500, f"Erro na integração: {erro}")


# ---------------------------------------------------------------------------
# Filtros compartilhados (alertas + dashboard)
# ---------------------------------------------------------------------------
def filtros_alerta(id_bioma: Optional[int], status: Optional[str], busca: Optional[str],
                   horas: Optional[int], apenas_criticos: bool = False,
                   criticidade: Optional[str] = None) -> tuple[str, dict]:
    cond, params = ["1=1"], {}
    if apenas_criticos:
        # Alertas ainda não classificados contam como relevantes (não somem do painel)
        cond.append("COALESCE(a.criticidade, 'moderado') IN ('critico', 'moderado')")
    if criticidade:
        valores = [c.strip().lower() for c in criticidade.split(",") if c.strip().lower() in CRITICIDADES]
        if valores:
            cond.append("a.criticidade IN (" + ", ".join(f":crit{i}" for i in range(len(valores))) + ")")
            params.update({f"crit{i}": v for i, v in enumerate(valores)})
    if id_bioma:
        cond.append("a.id_bioma = :id_bioma")
        params["id_bioma"] = id_bioma
    if status and status.upper() in STATUS_ALERTA:
        cond.append("a.status_alerta = :status")
        params["status"] = status.upper()
    if horas:
        cond.append("a.data_hora_deteccao >= :desde")
        params["desde"] = agora_utc() - timedelta(hours=horas)
    if busca and busca.strip():
        b = busca.strip()
        numeros = re.findall(r"-?\d+(?:[.,]\d+)?", b)
        if len(numeros) >= 2 and re.fullmatch(r"[\s\-\d.,;/]+", b):
            # Busca por coordenada "lat, lon" -> raio aproximado de 0,5°
            lat, lon = (float(n.replace(",", ".")) for n in numeros[:2])
            cond.append("a.latitude BETWEEN :lat_min AND :lat_max AND a.longitude BETWEEN :lon_min AND :lon_max")
            params.update(lat_min=lat - 0.5, lat_max=lat + 0.5, lon_min=lon - 0.5, lon_max=lon + 0.5)
        elif re.fullmatch(r"#?\d+", b):
            cond.append("a.id_alerta = :id_busca")
            params["id_busca"] = int(b.lstrip("#"))
        elif re.fullmatch(r"-?\d+(?:[.,]\d+)?", b):
            cond.append("(CAST(a.latitude AS CHAR) LIKE :coord OR CAST(a.longitude AS CHAR) LIKE :coord)")
            params["coord"] = b.replace(",", ".") + "%"
        else:
            cond.append("(b.nome_bioma LIKE :txt OR a.tipo_incidente LIKE :txt OR a.status_alerta LIKE :txt"
                        " OR a.municipio LIKE :txt OR a.estado LIKE :txt OR a.satelite LIKE :txt"
                        " OR a.criticidade LIKE :txt)")
            params["txt"] = f"%{b}%"
    return " AND ".join(cond), params


# ---------------------------------------------------------------------------
# Biomas e alertas
# ---------------------------------------------------------------------------
@app.get("/biomas")
def listar_biomas():
    with leitura() as conn:
        return limpar(linhas(conn, "SELECT * FROM regiao_bioma ORDER BY id_bioma"))


@app.get("/alertas")
def listar_alertas(
    id_bioma: Optional[int] = None,
    status: Optional[str] = None,
    busca: Optional[str] = None,
    horas: Optional[int] = Query(None, ge=1, le=24 * 365),
    limite: int = Query(300, ge=1, le=2000),
    apenas_criticos: bool = Query(False, description="Só focos com alta probabilidade de incêndio/desmatamento "
                                                    "(criticidade critico ou moderado; exclui ruído urbano e anomalias fracas)"),
    criticidade: Optional[str] = Query(None, description="Lista separada por vírgula: critico,moderado,fraco,ruido_urbano"),
):
    where, params = filtros_alerta(id_bioma, status, busca, horas, apenas_criticos, criticidade)
    with leitura() as conn:
        total = escalar(conn, f"""
            SELECT COUNT(*) FROM satelite_alerta_inpe a
            JOIN regiao_bioma b ON a.id_bioma = b.id_bioma WHERE {where}
        """, **params)
        resultados = linhas(conn, f"""
            SELECT a.id_alerta, a.id_bioma, b.nome_bioma, a.data_hora_deteccao,
                   a.latitude, a.longitude, a.tipo_incidente, a.status_alerta,
                   a.satelite, a.municipio, a.estado, a.frp, a.risco_fogo, a.precipitacao,
                   a.dias_sem_chuva, a.focos_proximos, a.criticidade, a.motivo_criticidade,
                   o.id_ocorrencia, o.nivel_severidade, o.status_ocorrencia,
                   org.sigla AS orgao_sigla
            FROM satelite_alerta_inpe a
            JOIN regiao_bioma b ON a.id_bioma = b.id_bioma
            LEFT JOIN ocorrencia o ON o.id_ocorrencia = (
                SELECT MAX(o2.id_ocorrencia) FROM ocorrencia o2 WHERE o2.id_alerta = a.id_alerta)
            LEFT JOIN orgao_fiscalizacao org ON org.id_orgao = o.id_orgao
            WHERE {where}
            ORDER BY a.data_hora_deteccao DESC, a.id_alerta DESC
            LIMIT {int(limite)}
        """, **params)
    return {"total": total, "exibidos": len(resultados), "alertas": limpar(resultados)}


@app.post("/alertas/reclassificar")
def reclassificar(complementar_inpe: bool = Query(True, description="Buscar FRP/satélite nos CSVs do INPE")):
    return reclassificar_alertas(complementar_inpe)


@app.patch("/alertas/{id_alerta}/status")
def alterar_status_alerta(id_alerta: int, dados: AlertaStatusIn):
    with transacao() as conn:
        r = conn.execute(text("UPDATE satelite_alerta_inpe SET status_alerta = :s WHERE id_alerta = :id"),
                         {"s": dados.status_alerta, "id": id_alerta})
        if r.rowcount == 0 and not escalar(conn, "SELECT 1 FROM satelite_alerta_inpe WHERE id_alerta = :id",
                                          id=id_alerta):
            raise HTTPException(404, "Alerta não encontrado.")
    return {"id_alerta": id_alerta, "status_alerta": dados.status_alerta}


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
@app.get("/dashboard/resumo")
def dashboard_resumo(
    id_bioma: Optional[int] = None,
    status: Optional[str] = None,
    busca: Optional[str] = None,
    horas: Optional[int] = Query(None, ge=1, le=24 * 365),
    granularidade: str = Query("hora", pattern="^(hora|dia)$"),
    apenas_criticos: bool = False,
    criticidade: Optional[str] = None,
):
    where, params = filtros_alerta(id_bioma, status, busca, horas, apenas_criticos, criticidade)
    base = f"FROM satelite_alerta_inpe a JOIN regiao_bioma b ON a.id_bioma = b.id_bioma WHERE {where}"
    filtro_bioma_oc = "AND a.id_bioma = :id_bioma" if id_bioma else ""

    with leitura() as conn:
        por_status_rows = linhas(conn, f"SELECT a.status_alerta AS status, COUNT(*) AS total {base} GROUP BY a.status_alerta", **params)
        por_status = {s: 0 for s in STATUS_ALERTA}
        for r in por_status_rows:
            por_status[r["status"]] = por_status.get(r["status"], 0) + int(r["total"])

        por_bioma = linhas(conn, f"""
            SELECT b.id_bioma, b.nome_bioma, COALESCE(x.total, 0) AS total,
                   COALESCE(x.pendentes, 0) AS pendentes
            FROM regiao_bioma b
            LEFT JOIN (
                SELECT a.id_bioma, COUNT(*) AS total,
                       SUM(a.status_alerta = 'PENDENTE') AS pendentes
                {base} GROUP BY a.id_bioma
            ) x ON x.id_bioma = b.id_bioma
            ORDER BY total DESC, b.nome_bioma
        """, **params)

        oc = linha(conn, f"""
            SELECT SUM(o.status_ocorrencia <> :fim) AS abertas,
                   SUM(o.status_ocorrencia = :fim)  AS concluidas,
                   COUNT(*) AS total
            FROM ocorrencia o JOIN satelite_alerta_inpe a ON a.id_alerta = o.id_alerta
            WHERE 1=1 {filtro_bioma_oc}
        """, fim=STATUS_FINAL, **({"id_bioma": id_bioma} if id_bioma else {}))

        area = escalar(conn, f"""
            SELECT COALESCE(SUM(i.area_afetada_ha), 0)
            FROM inspecao i
            JOIN ocorrencia o ON o.id_ocorrencia = i.id_ocorrencia
            JOIN satelite_alerta_inpe a ON a.id_alerta = o.id_alerta
            WHERE 1=1 {filtro_bioma_oc}
        """, **({"id_bioma": id_bioma} if id_bioma else {}))

        equipes = linhas(conn, """
            SELECT status_disponibilidade AS status, COUNT(*) AS total
            FROM equipe_campo GROUP BY status_disponibilidade
        """)
        eq = {r["status"]: int(r["total"]) for r in equipes}

        # Série temporal (janela fixa pela granularidade; ignora o filtro de período)
        agora = agora_utc()
        if granularidade == "hora":
            fim_bucket = agora.replace(minute=0, second=0)
            buckets = [fim_bucket - timedelta(hours=h) for h in range(47, -1, -1)]
            fmt, fmt_py = "%Y-%m-%d %H:00", "%Y-%m-%d %H:00"
        else:
            fim_bucket = agora.replace(hour=0, minute=0, second=0)
            buckets = [fim_bucket - timedelta(days=d) for d in range(29, -1, -1)]
            fmt, fmt_py = "%Y-%m-%d", "%Y-%m-%d"
        where_serie, params_serie = filtros_alerta(id_bioma, status, busca, None, apenas_criticos, criticidade)
        serie_rows = linhas(conn, f"""
            SELECT DATE_FORMAT(a.data_hora_deteccao, :fmt) AS bucket, COUNT(*) AS total
            FROM satelite_alerta_inpe a JOIN regiao_bioma b ON a.id_bioma = b.id_bioma
            WHERE {where_serie} AND a.data_hora_deteccao >= :serie_ini
            GROUP BY 1 ORDER BY 1
        """, fmt=fmt, serie_ini=buckets[0], **params_serie)
        contagem = {r["bucket"]: int(r["total"]) for r in serie_rows}
        serie = [{"periodo": b.isoformat() + "Z", "total": contagem.get(b.strftime(fmt_py), 0)} for b in buckets]

        ultima = escalar(conn, "SELECT MAX(data_hora_deteccao) FROM satelite_alerta_inpe")

        # Distribuição por criticidade com os demais filtros, mas SEM o filtro de criticidade,
        # para o painel mostrar quanto ruído foi descartado.
        where_crit, params_crit = filtros_alerta(id_bioma, status, busca, horas)
        por_criticidade = {c: 0 for c in CRITICIDADES}
        for r in linhas(conn, f"""
            SELECT COALESCE(a.criticidade, 'moderado') AS c, COUNT(*) AS n
            FROM satelite_alerta_inpe a JOIN regiao_bioma b ON a.id_bioma = b.id_bioma
            WHERE {where_crit} GROUP BY 1
        """, **params_crit):
            por_criticidade[r["c"]] = por_criticidade.get(r["c"], 0) + int(r["n"])

    total_alertas = sum(por_status.values())
    return {
        "kpis": {
            "total_alertas": total_alertas,
            "focos_ativos": total_alertas - por_status.get(STATUS_FINAL, 0),
            "alertas_pendentes": por_status.get("PENDENTE", 0),
            "alertas_em_atendimento": por_status.get("EM_ATENDIMENTO", 0),
            "alertas_concluidos": por_status.get(STATUS_FINAL, 0),
            "ocorrencias_abertas": int(oc["abertas"] or 0) if oc else 0,
            "ocorrencias_concluidas": int(oc["concluidas"] or 0) if oc else 0,
            "equipes_disponiveis": eq.get("DISPONIVEL", 0),
            "equipes_em_campo": eq.get("EM_MISSAO", 0),
            "equipes_total": sum(eq.values()),
            "area_total_afetada_ha": float(area or 0),
        },
        "por_status": por_status,
        "por_criticidade": por_criticidade,
        "filtro_apenas_criticos": apenas_criticos,
        "por_bioma": limpar(por_bioma),
        "serie_temporal": {"granularidade": granularidade, "pontos": serie},
        "ultima_deteccao": serializar(ultima),
        "gerado_em": agora.isoformat() + "Z",
    }


# ---------------------------------------------------------------------------
# Órgãos de fiscalização
# ---------------------------------------------------------------------------
@app.get("/orgaos")
def listar_orgaos():
    with leitura() as conn:
        vazio = escalar(conn, "SELECT COUNT(*) FROM orgao_fiscalizacao") == 0
    if vazio:
        garantir_schema_e_seed()
    with leitura() as conn:
        return limpar(linhas(conn, """
            SELECT o.*, COUNT(e.id_equipe) AS total_equipes,
                   COALESCE(SUM(e.status_disponibilidade = 'DISPONIVEL'), 0) AS equipes_disponiveis
            FROM orgao_fiscalizacao o
            LEFT JOIN equipe_campo e ON e.id_orgao = o.id_orgao
            GROUP BY o.id_orgao ORDER BY o.sigla
        """))


@app.post("/orgaos", status_code=201)
def criar_orgao(dados: OrgaoIn):
    with transacao() as conn:
        r = conn.execute(text("""
            INSERT INTO orgao_fiscalizacao (nome_orgao, sigla, esfera_atuacao, telefone_contato)
            VALUES (:nome_orgao, :sigla, :esfera_atuacao, :telefone_contato)
        """), {**dados.model_dump(), "sigla": dados.sigla.upper(), "esfera_atuacao": dados.esfera_atuacao.upper()})
        return limpar(linha(conn, "SELECT * FROM orgao_fiscalizacao WHERE id_orgao = :id", id=r.lastrowid))


# ---------------------------------------------------------------------------
# Equipes de campo
# ---------------------------------------------------------------------------
@app.get("/equipes")
def listar_equipes(id_orgao: Optional[int] = None, status: Optional[str] = None):
    cond, params = ["1=1"], {}
    if id_orgao:
        cond.append("e.id_orgao = :id_orgao")
        params["id_orgao"] = id_orgao
    if status:
        cond.append("e.status_disponibilidade = :status")
        params["status"] = status.upper()
    with leitura() as conn:
        return limpar(linhas(conn, f"""
            SELECT e.*, o.sigla AS orgao_sigla, o.nome_orgao
            FROM equipe_campo e JOIN orgao_fiscalizacao o ON o.id_orgao = e.id_orgao
            WHERE {' AND '.join(cond)}
            ORDER BY o.sigla, e.nome_equipe
        """, **params))


@app.post("/equipes", status_code=201)
def criar_equipe(dados: EquipeIn):
    with transacao() as conn:
        if not escalar(conn, "SELECT 1 FROM orgao_fiscalizacao WHERE id_orgao = :id", id=dados.id_orgao):
            raise HTTPException(404, "Órgão não encontrado.")
        r = conn.execute(text("""
            INSERT INTO equipe_campo (id_orgao, nome_equipe, lider_responsavel, status_disponibilidade)
            VALUES (:id_orgao, :nome_equipe, :lider_responsavel, :status_disponibilidade)
        """), dados.model_dump())
        return limpar(linha(conn, """
            SELECT e.*, o.sigla AS orgao_sigla FROM equipe_campo e
            JOIN orgao_fiscalizacao o ON o.id_orgao = e.id_orgao WHERE e.id_equipe = :id
        """, id=r.lastrowid))


@app.patch("/equipes/{id_equipe}/status")
def alterar_status_equipe(id_equipe: int, dados: EquipeStatusIn):
    with transacao() as conn:
        if not escalar(conn, "SELECT 1 FROM equipe_campo WHERE id_equipe = :id", id=id_equipe):
            raise HTTPException(404, "Equipe não encontrada.")
        conn.execute(text("UPDATE equipe_campo SET status_disponibilidade = :s WHERE id_equipe = :id"),
                     {"s": dados.status_disponibilidade, "id": id_equipe})
    return {"id_equipe": id_equipe, "status_disponibilidade": dados.status_disponibilidade}


# ---------------------------------------------------------------------------
# Ocorrências
# ---------------------------------------------------------------------------
SQL_OCORRENCIA = """
    SELECT o.*, a.latitude, a.longitude, a.data_hora_deteccao, a.status_alerta, a.tipo_incidente,
           b.nome_bioma, org.sigla AS orgao_sigla, org.nome_orgao,
           (SELECT COUNT(*) FROM inspecao i WHERE i.id_ocorrencia = o.id_ocorrencia) AS total_inspecoes,
           (SELECT COALESCE(SUM(i.area_afetada_ha), 0) FROM inspecao i
             WHERE i.id_ocorrencia = o.id_ocorrencia) AS area_afetada_ha
    FROM ocorrencia o
    JOIN satelite_alerta_inpe a ON a.id_alerta = o.id_alerta
    JOIN regiao_bioma b ON b.id_bioma = a.id_bioma
    JOIN orgao_fiscalizacao org ON org.id_orgao = o.id_orgao
"""


@app.get("/ocorrencias")
def listar_ocorrencias(status: Optional[str] = Query(None, description="ABERTAS, CONCLUIDO ou um status exato"),
                       limite: int = Query(200, ge=1, le=1000)):
    cond, params = "", {}
    if status:
        if status.upper() == "ABERTAS":
            cond, params = "WHERE o.status_ocorrencia <> :fim", {"fim": STATUS_FINAL}
        else:
            cond, params = "WHERE o.status_ocorrencia = :st", {"st": status.upper()}
    with leitura() as conn:
        return limpar(linhas(conn, f"{SQL_OCORRENCIA} {cond} ORDER BY o.data_abertura DESC LIMIT {int(limite)}", **params))


@app.post("/ocorrencias", status_code=201)
def criar_ocorrencia(dados: OcorrenciaIn):
    with transacao() as conn:
        alerta = linha(conn, "SELECT id_alerta, status_alerta FROM satelite_alerta_inpe WHERE id_alerta = :id FOR UPDATE",
                       id=dados.id_alerta)
        if not alerta:
            raise HTTPException(404, "Alerta não encontrado.")
        aberta = escalar(conn, """
            SELECT id_ocorrencia FROM ocorrencia WHERE id_alerta = :id AND status_ocorrencia <> :fim LIMIT 1
        """, id=dados.id_alerta, fim=STATUS_FINAL)
        if aberta:
            raise HTTPException(409, f"Este alerta já possui a ocorrência aberta #{aberta}.")
        if not escalar(conn, "SELECT 1 FROM orgao_fiscalizacao WHERE id_orgao = :id", id=dados.id_orgao):
            raise HTTPException(404, "Órgão não encontrado.")

        if dados.id_equipe:
            equipe = linha(conn, "SELECT * FROM equipe_campo WHERE id_equipe = :id FOR UPDATE", id=dados.id_equipe)
            if not equipe:
                raise HTTPException(404, "Equipe não encontrada.")
            if equipe["id_orgao"] != dados.id_orgao:
                raise HTTPException(422, "A equipe selecionada não pertence ao órgão escolhido.")
            if equipe["status_disponibilidade"] != "DISPONIVEL":
                raise HTTPException(409, f"A equipe '{equipe['nome_equipe']}' já está em missão.")

        r = conn.execute(text("""
            INSERT INTO ocorrencia (id_alerta, id_orgao, data_abertura, nivel_severidade, status_ocorrencia)
            VALUES (:id_alerta, :id_orgao, :agora, :sev, 'EM_ATENDIMENTO')
        """), {"id_alerta": dados.id_alerta, "id_orgao": dados.id_orgao, "agora": agora_utc(),
               "sev": dados.nivel_severidade})
        id_oc = r.lastrowid
        conn.execute(text("UPDATE satelite_alerta_inpe SET status_alerta = 'EM_ATENDIMENTO' WHERE id_alerta = :id"),
                     {"id": dados.id_alerta})
        if dados.id_equipe:
            conn.execute(text("UPDATE equipe_campo SET status_disponibilidade = 'EM_MISSAO' WHERE id_equipe = :id"),
                         {"id": dados.id_equipe})
        criada = linha(conn, f"{SQL_OCORRENCIA} WHERE o.id_ocorrencia = :id", id=id_oc)
    return limpar({**criada, "id_equipe_despachada": dados.id_equipe})


# ---------------------------------------------------------------------------
# Inspeções
# ---------------------------------------------------------------------------
@app.get("/inspecoes")
def listar_inspecoes(id_ocorrencia: Optional[int] = None, limite: int = Query(200, ge=1, le=1000)):
    cond, params = "", {}
    if id_ocorrencia:
        cond, params = "WHERE i.id_ocorrencia = :id", {"id": id_ocorrencia}
    with leitura() as conn:
        return limpar(linhas(conn, f"""
            SELECT i.*, e.nome_equipe, e.lider_responsavel, org.sigla AS orgao_sigla,
                   o.nivel_severidade, o.status_ocorrencia, o.id_alerta,
                   a.latitude, a.longitude, b.nome_bioma
            FROM inspecao i
            JOIN ocorrencia o ON o.id_ocorrencia = i.id_ocorrencia
            JOIN equipe_campo e ON e.id_equipe = i.id_equipe
            JOIN orgao_fiscalizacao org ON org.id_orgao = o.id_orgao
            JOIN satelite_alerta_inpe a ON a.id_alerta = o.id_alerta
            JOIN regiao_bioma b ON b.id_bioma = a.id_bioma
            {cond}
            ORDER BY i.data_inspecao DESC LIMIT {int(limite)}
        """, **params))


@app.post("/inspecoes", status_code=201)
def criar_inspecao(dados: InspecaoIn):
    with transacao() as conn:
        oc = linha(conn, "SELECT * FROM ocorrencia WHERE id_ocorrencia = :id FOR UPDATE", id=dados.id_ocorrencia)
        if not oc:
            raise HTTPException(404, "Ocorrência não encontrada.")
        if oc["status_ocorrencia"] == STATUS_FINAL:
            raise HTTPException(409, "Esta ocorrência já foi encerrada.")
        if not escalar(conn, "SELECT 1 FROM equipe_campo WHERE id_equipe = :id", id=dados.id_equipe):
            raise HTTPException(404, "Equipe não encontrada.")

        r = conn.execute(text("""
            INSERT INTO inspecao (id_ocorrencia, id_equipe, data_inspecao, relatorio_campo, area_afetada_ha)
            VALUES (:oc, :eq, :agora, :rel, :area)
        """), {"oc": dados.id_ocorrencia, "eq": dados.id_equipe, "agora": agora_utc(),
               "rel": dados.relatorio_campo.strip(), "area": dados.area_afetada_ha})
        id_insp = r.lastrowid

        if dados.encerrar_ocorrencia:
            conn.execute(text("UPDATE ocorrencia SET status_ocorrencia = :fim WHERE id_ocorrencia = :id"),
                         {"fim": STATUS_FINAL, "id": dados.id_ocorrencia})
            conn.execute(text("UPDATE satelite_alerta_inpe SET status_alerta = :fim WHERE id_alerta = :id"),
                         {"fim": STATUS_FINAL, "id": oc["id_alerta"]})
            conn.execute(text("UPDATE equipe_campo SET status_disponibilidade = 'DISPONIVEL' WHERE id_equipe = :id"),
                         {"id": dados.id_equipe})
        criada = linha(conn, "SELECT * FROM inspecao WHERE id_inspecao = :id", id=id_insp)
    return limpar({**criada, "ocorrencia_encerrada": dados.encerrar_ocorrencia})
