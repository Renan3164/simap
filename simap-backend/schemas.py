"""Modelos Pydantic de entrada (validação dos POST/PATCH)."""
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field

StatusAlerta = Literal["PENDENTE", "EM_ATENDIMENTO", "CONCLUIDO"]
Severidade = Literal["BAIXO", "MEDIO", "ALTO", "CRITICO"]
Disponibilidade = Literal["DISPONIVEL", "EM_MISSAO"]


class OrgaoIn(BaseModel):
    nome_orgao: str = Field(..., min_length=2, max_length=150)
    sigla: str = Field(..., min_length=2, max_length=20)
    esfera_atuacao: str = Field("FEDERAL", max_length=50)
    telefone_contato: Optional[str] = Field(None, max_length=30)


class EquipeIn(BaseModel):
    id_orgao: int
    nome_equipe: str = Field(..., min_length=2, max_length=120)
    lider_responsavel: str = Field(..., min_length=2, max_length=120)
    status_disponibilidade: Disponibilidade = "DISPONIVEL"


class EquipeStatusIn(BaseModel):
    status_disponibilidade: Disponibilidade


class OcorrenciaIn(BaseModel):
    id_alerta: int
    id_orgao: int
    nivel_severidade: Severidade = "MEDIO"
    id_equipe: Optional[int] = Field(None, description="Equipe a despachar (fica EM_MISSAO)")


class InspecaoIn(BaseModel):
    id_ocorrencia: int
    id_equipe: int
    relatorio_campo: str = Field(..., min_length=5)
    area_afetada_ha: Decimal = Field(..., ge=0, max_digits=12, decimal_places=2)
    encerrar_ocorrencia: bool = True


class AlertaStatusIn(BaseModel):
    status_alerta: StatusAlerta
