"""Estensione del Giorno 7: il budget si stima prima della chiamata, non dopo.

Senza l'estensione il ciclo controlla il costo dopo ogni chiamata, quindi si accorge di aver
superato il tetto quando la chiamata che lo supera è già stata pagata. Con l'estensione stima il
costo massimo della prossima chiamata e non la fa se porterebbe la corsa oltre il tetto.

Il modello è finto ma il conto è quello vero: ogni chiamata costa secondo il listino di
claude-opus-5-5, con i token d'ingresso ricavati dai caratteri davvero inviati. Il ciclo usa il
prompt di sistema e gli schemi dei cinque tool del progetto. Con `pytest -s` stampa la tabella.
"""

import math
from collections.abc import AsyncGenerator
from dataclasses import replace
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.agents.loop import BUDGET_PER_RUN, MAX_STEPS, MAX_TOKENS_PER_PASSO, RunResult, run_agent
from src.agents.registry import Tool
from src.agents.tools import RicercaArgs, build_tools_for
from src.api.agent import PROMPT
from src.llm.anthropic_provider import PRICING
from src.llm.types import LLMResponse, Message, ToolCall, ToolSpec
from tests.finti import CLAUDE, MARCO

HAIKU = "claude-haiku-5-5"
PASSAGGIO = (
    "[paesi_rischio_elevato] " + "Testo della policy sui bonifici verso paesi a rischio. " * 5
)


class ModelloAListino:
    """Chiede sempre search_documents e paga ogni chiamata come la pagherebbe Claude.

    `caratteri_per_token` dice quanto è denso il testo vero: con 2,7 la stima dell'input è
    esatta, con un valore più basso il testo produce più token di quelli stimati.
    """

    def __init__(self, uscita: int, caratteri_per_token: float = 2.7, model: str = CLAUDE) -> None:
        self.model = model
        self.uscita = uscita
        self.caratteri_per_token = caratteri_per_token
        self.chiamate = 0

    async def complete(
        self, messages: list[Message], max_tokens: int = 500, tools: list[ToolSpec] | None = None
    ) -> LLMResponse:
        self.chiamate += 1
        caratteri = sum(len(m.content) for m in messages)
        caratteri += sum(len(t.model_dump_json()) for t in tools or [])
        entrata = math.ceil(caratteri / self.caratteri_per_token)
        prezzo_in, prezzo_out = PRICING[self.model]
        return LLMResponse(
            content="",
            tokens_used=entrata + self.uscita,
            cost_eur=(entrata * prezzo_in + self.uscita * prezzo_out) / 1000,
            model=self.model,
            stop_reason="tool_use",
            tool_calls=[
                ToolCall(
                    id=f"t{self.chiamate}",
                    name="search_documents",
                    arguments='{"query": "soglia per i bonifici verso Panama"}',
                )
            ],
        )

    async def stream(
        self, messages: list[Message], max_tokens: int = 500
    ) -> AsyncGenerator[str | LLMResponse, None]:
        raise NotImplementedError
        yield ""  # pragma: no cover


def _tools() -> list[Tool]:
    """I cinque tool veri, con la ricerca che restituisce tre passaggi senza database."""

    async def ricerca(a: RicercaArgs) -> str:
        return "\n\n".join([PASSAGGIO] * 3)

    return [
        replace(t, run=ricerca) if t.name == "search_documents" else t
        for t in build_tools_for(MARCO, MagicMock())
    ]


async def _corsa(
    uscita: int, caratteri: float, stima: bool, riserva: bool = False, max_steps: int = 20
) -> RunResult:
    messaggi = [
        Message(role="system", content=PROMPT),
        Message(role="user", content="Il bonifico di 12.000 € verso Panama va segnalato?"),
    ]
    llm = ModelloAListino(uscita, caratteri)
    piccolo = ModelloAListino(uscita, caratteri, model=HAIKU) if riserva else None
    return await run_agent(
        messaggi, _tools(), llm, riserva=piccolo, max_steps=max_steps, stima_preventiva=stima
    )


def _sforamento(esito: RunResult) -> Decimal:
    return max(Decimal("0"), esito.cost_eur - BUDGET_PER_RUN)


# uscita per passo (token, ragionamento compreso) e densità del testo vero
SCENARI: list[tuple[int, float]] = [(300, 2.7), (700, 2.7), (1000, 2.7), (700, 2.0), (1000, 1.5)]


@pytest.mark.parametrize(("uscita", "caratteri"), SCENARI)
async def test_con_la_riserva_la_corsa_fa_piu_passi(uscita: int, caratteri: float) -> None:
    """La decisione del giorno: sfiorato il tetto, si prosegue con Haiku invece di fermarsi."""
    solo_opus = await _corsa(uscita, caratteri, stima=True, max_steps=MAX_STEPS)
    con_haiku = await _corsa(uscita, caratteri, stima=True, riserva=True, max_steps=MAX_STEPS)

    assert solo_opus.stopped_by == "budget" and not solo_opus.degradato
    assert con_haiku.degradato and con_haiku.steps > solo_opus.steps
    assert _sforamento(con_haiku) == 0  # il tetto vale anche dopo il cambio di modello


@pytest.mark.parametrize(("uscita", "caratteri"), SCENARI)
async def test_con_la_stima_la_corsa_resta_nel_budget(uscita: int, caratteri: float) -> None:
    prima = await _corsa(uscita, caratteri, stima=False)
    dopo = await _corsa(uscita, caratteri, stima=True)

    assert prima.stopped_by == dopo.stopped_by == "budget"
    assert _sforamento(prima) > 0  # senza stima l'ultima chiamata si paga oltre il tetto
    assert _sforamento(dopo) == 0  # con la stima quella chiamata non parte
    assert dopo.steps <= prima.steps - 1


async def test_stima_troppo_alta_ferma_prima_del_primo_passo() -> None:
    """Un tetto più basso di una sola chiamata nel caso peggiore: il modello non si chiama."""
    llm = ModelloAListino(300)
    esito = await run_agent(
        [Message(role="system", content=PROMPT), Message(role="user", content="ciao")],
        _tools(),
        llm,
        budget=Decimal("0.01"),  # sotto i 1000 token d'uscita di Opus, circa 0,018 €
    )
    assert (esito.stopped_by, esito.steps, llm.chiamate) == ("budget", 0, 0)
    assert esito.cost_eur == 0


def test_max_tokens_del_passo_entra_nella_stima() -> None:
    """Il caso peggiore dell'output è tutto max_tokens: è la parte grande della stima."""
    _, prezzo_out = PRICING[CLAUDE]
    assert MAX_TOKENS_PER_PASSO * prezzo_out / 1000 > Decimal("0.017")


async def test_tabella_prima_e_dopo(capsys: pytest.CaptureFixture[str]) -> None:
    righe: list[dict[str, Any]] = []
    for uscita, caratteri in SCENARI:
        prima = await _corsa(uscita, caratteri, stima=False)
        dopo = await _corsa(uscita, caratteri, stima=True)
        haiku = await _corsa(uscita, caratteri, stima=True, riserva=True, max_steps=MAX_STEPS)
        righe.append(
            {
                "uscita": uscita,
                "car/token": caratteri,
                "passi prima": prima.steps,
                "sforo prima €": f"{_sforamento(prima):.4f}",
                "sforo prima %": f"{_sforamento(prima) / BUDGET_PER_RUN:.0%}",
                "passi dopo": dopo.steps,
                "costo dopo €": f"{dopo.cost_eur:.4f}",
                "sforo dopo €": f"{_sforamento(dopo):.4f}",
                "passi con Haiku": haiku.steps,
                "costo con Haiku €": f"{haiku.cost_eur:.4f}",
            }
        )
    with capsys.disabled():
        print()
        print(" | ".join(righe[0]))
        for r in righe:
            print(" | ".join(str(v) for v in r.values()))
