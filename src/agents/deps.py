"""I servizi che i tool usano, costruiti a ogni richiesta con la sessione di quella richiesta."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repos import AccountRepository, MovementRepository
from src.db.session import get_db
from src.llm.client import LLMProvider
from src.llm.embedding_client import EmbeddingClient
from src.llm.factory import get_embedder, get_llm_provider, get_llm_riserva
from src.services.alerts import AlertService
from src.services.retrieval_service import RetrievalService


@dataclass(frozen=True)
class Deps:
    accounts: AccountRepository
    movements: MovementRepository
    alerts: AlertService
    retrieval: RetrievalService
    embedder: EmbeddingClient
    # Il corso usa qui l'SDK di OpenAI; il progetto usa LLMProvider, che traduce già i tool e i
    # loro risultati nel formato di Claude e calcola il costo in euro.
    llm: LLMProvider
    riserva: LLMProvider  # il modello piccolo su cui la corsa prosegue a budget quasi finito


async def get_deps(
    db: Annotated[AsyncSession, Depends(get_db)],
    embedder: Annotated[EmbeddingClient, Depends(get_embedder)],
    llm: Annotated[LLMProvider, Depends(get_llm_provider)],
    riserva: Annotated[LLMProvider, Depends(get_llm_riserva)],
) -> Deps:
    # Embedder e modello arrivano come dipendenze e non come chiamate dirette: così i test, e il
    # conftest con i suoi finti, li sostituiscono con dependency_overrides.
    return Deps(
        accounts=AccountRepository(db),
        movements=MovementRepository(db),
        alerts=AlertService(db),
        retrieval=RetrievalService(db),
        embedder=embedder,
        llm=llm,
        riserva=riserva,
    )
