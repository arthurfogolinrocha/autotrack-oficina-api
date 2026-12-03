from decimal import Decimal
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class StatusOrdem(str, Enum):
    ABERTA = "ABERTA"
    EM_EXECUCAO = "EM_EXECUCAO"
    FINALIZADA = "FINALIZADA"
    CANCELADA = "CANCELADA"


# ---------- Clientes ----------
class ClienteCreate(BaseModel):
    nome: str = Field(..., min_length=2, max_length=120, examples=["Carlos Eduardo Silva"])
    telefone: str = Field(..., min_length=8, max_length=30, examples=["(63) 99988-7766"])
    email: Optional[str] = Field(None, max_length=120, examples=["carlos.silva@email.com"])
    cpf_cnpj: Optional[str] = Field(None, max_length=20, examples=["123.456.789-00"])


class ClienteUpdate(BaseModel):
    nome: Optional[str] = Field(None, min_length=2, max_length=120)
    telefone: Optional[str] = Field(None, min_length=8, max_length=30)
    email: Optional[str] = Field(None, max_length=120)
    cpf_cnpj: Optional[str] = Field(None, max_length=20)


# ---------- Veículos ----------
class VeiculoCreate(BaseModel):
    cliente_id: int = Field(..., gt=0, examples=[1])
    placa: str = Field(..., min_length=7, max_length=10, examples=["ABC1D23"])
    marca: str = Field(..., min_length=2, max_length=60, examples=["Toyota"])
    modelo: str = Field(..., min_length=1, max_length=80, examples=["Corolla XEi"])
    ano: int = Field(..., ge=1950, le=2035, examples=[2022])
    cor: Optional[str] = Field(None, max_length=40, examples=["Prata"])


class VeiculoUpdate(BaseModel):
    cliente_id: Optional[int] = Field(None, gt=0)
    placa: Optional[str] = Field(None, min_length=7, max_length=10)
    marca: Optional[str] = Field(None, min_length=2, max_length=60)
    modelo: Optional[str] = Field(None, min_length=1, max_length=80)
    ano: Optional[int] = Field(None, ge=1950, le=2035)
    cor: Optional[str] = Field(None, max_length=40)


# ---------- Serviços ----------
class ServicoCreate(BaseModel):
    nome: str = Field(..., min_length=2, max_length=120, examples=["Troca de óleo e filtro"])
    descricao: Optional[str] = Field(None, examples=["Substituição completa de óleo sintético 5W30"])
    valor_padrao: Decimal = Field(..., ge=0, examples=[180.00])


class ServicoUpdate(BaseModel):
    nome: Optional[str] = Field(None, min_length=2, max_length=120)
    descricao: Optional[str] = None
    valor_padrao: Optional[Decimal] = Field(None, ge=0)


# ---------- Peças ----------
class PecaCreate(BaseModel):
    nome: str = Field(..., min_length=2, max_length=120, examples=["Filtro de óleo sintético"])
    codigo: Optional[str] = Field(None, max_length=40, examples=["FLT-001"])
    valor_unitario_padrao: Decimal = Field(..., ge=0, examples=[65.50])
    quantidade_estoque: int = Field(0, ge=0, examples=[10])


class PecaUpdate(BaseModel):
    nome: Optional[str] = Field(None, min_length=2, max_length=120)
    codigo: Optional[str] = Field(None, max_length=40)
    valor_unitario_padrao: Optional[Decimal] = Field(None, ge=0)
    quantidade_estoque: Optional[int] = Field(None, ge=0)


# ---------- Ordens de Serviço ----------
class OrdemCreate(BaseModel):
    veiculo_id: int = Field(..., gt=0, examples=[1])
    descricao_problema: Optional[str] = Field(None, examples=["Revisão de 40.000 km e barulho no freio dianteiro"])


class OrdemStatusUpdate(BaseModel):
    status: StatusOrdem = Field(..., examples=["EM_EXECUCAO"])


class OrdemServicoAdd(BaseModel):
    servico_id: int = Field(..., gt=0, examples=[1])
    valor_cobrado: Optional[Decimal] = Field(
        None,
        ge=0,
        description="Se omitido, copia o valor_padrao atual do serviço como snapshot da ordem.",
        examples=[180.00],
    )
    observacao: Optional[str] = Field(None, max_length=255)


class OrdemPecaAdd(BaseModel):
    peca_id: int = Field(..., gt=0, examples=[1])
    quantidade: int = Field(..., gt=0, examples=[2])
    valor_unitario: Optional[Decimal] = Field(
        None,
        ge=0,
        description="Se omitido, copia o valor_unitario_padrao atual da peça como snapshot da ordem.",
        examples=[65.50],
    )


class OrdemPecaUpdate(BaseModel):
    quantidade: Optional[int] = Field(None, gt=0)
    valor_unitario: Optional[Decimal] = Field(None, ge=0)

