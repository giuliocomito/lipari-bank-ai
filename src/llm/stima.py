"""Stima del consumo di uno stream interrotto prima della fine.

Il conteggio esatto dei token arriva solo con l'ultimo evento dello stream, che manca se il
client chiude la pagina o il fornitore cade. La generazione avvenuta va comunque pagata, quindi
qui la si stima dai caratteri. Secondo il glossario di Anthropic, sui modelli precedenti un
token vale circa 3,5 caratteri di testo inglese e i modelli recenti producono circa il 30% di
token in più: 3,5 / 1,3 ≈ 2,7 caratteri per token. La stima non conta i token di
ragionamento, che lo stream non mostra, quindi per l'output è per difetto.
"""

import json
import math
from decimal import Decimal

from src.llm.anthropic_provider import PRICING as PREZZI_ANTHROPIC
from src.llm.openai_provider import PRICING as PREZZI_OPENAI
from src.llm.types import LLMResponse, Message, ToolSpec

CARATTERI_PER_TOKEN = 2.7
LISTINO: dict[str, tuple[Decimal, Decimal]] = {**PREZZI_ANTHROPIC, **PREZZI_OPENAI}


def token_stimati(testo: str) -> int:
    return math.ceil(len(testo) / CARATTERI_PER_TOKEN)


def stima_interrotta(modello: str, messaggi: list[Message], testo_parziale: str) -> LLMResponse:
    """Stima il consumo di una risposta interrotta: tutto l'input e l'output ricevuto fin lì."""
    entrata = sum(token_stimati(m.content) for m in messaggi)
    uscita = token_stimati(testo_parziale)
    prezzo_in, prezzo_out = LISTINO.get(modello, (Decimal("0"), Decimal("0")))
    return LLMResponse(
        content=testo_parziale,
        tokens_used=entrata + uscita,
        cost_eur=(entrata * prezzo_in + uscita * prezzo_out) / 1000,
        model=modello,
    )


def stima_passo(
    modello: str, messaggi: list[Message], tools: list[ToolSpec] | None, max_tokens: int
) -> Decimal:
    """Il costo massimo della prossima chiamata, calcolato prima di farla (estensione G7).

    L'input si stima dai caratteri: la conversazione, gli argomenti delle chiamate già fatte e
    gli schemi dei tool, che il modello rilegge a ogni passo. L'output non si può prevedere, e
    si conta il caso peggiore: tutti i max_tokens, ragionamento compreso. Per un modello senza
    prezzo la stima è zero e il controllo preventivo non scatta.
    """
    if modello not in LISTINO:
        return Decimal("0")
    testi = [m.content for m in messaggi]
    testi += [c.arguments for m in messaggi for c in m.tool_calls]
    testi += [json.dumps(t.model_dump()) for t in tools or []]
    entrata = sum(token_stimati(t) for t in testi)
    prezzo_in, prezzo_out = LISTINO[modello]
    return (entrata * prezzo_in + max_tokens * prezzo_out) / 1000
