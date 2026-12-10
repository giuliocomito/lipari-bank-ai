"""Il ciclo dell'agente: le quattro uscite, gli errori dei tool, la traccia nel log.

Il modello è un finto che segue un copione: ogni chiamata restituisce la risposta successiva.
Così il test decide che cosa «pensa» il modello e controlla soltanto il codice del ciclo.
"""

import json
import logging
from collections.abc import AsyncGenerator
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, Field

from src.agents.loop import (
    BUDGET_REPLY,
    MAX_STEPS_REPLY,
    argomenti_per_il_log,
    run_agent,
)
from src.agents.registry import Tool, impronta
from src.llm.anthropic_provider import AnthropicProvider
from src.llm.types import LLMResponse, Message, ToolCall, ToolSpec
from tests.finti import CLAUDE, Registro, anthropic_finto, messaggio_anthropic

DOMANDA = [Message(role="system", content="sei un agente"), Message(role="user", content="ciao")]


class ModelloCopione:
    """Restituisce le risposte del copione una dopo l'altra e registra che cosa ha ricevuto."""

    model = "copione"

    def __init__(self, *risposte: LLMResponse) -> None:
        self.copione = list(risposte)
        self.ricevuti: list[list[Message]] = []

    async def complete(
        self, messages: list[Message], max_tokens: int = 500, tools: list[ToolSpec] | None = None
    ) -> LLMResponse:
        self.ricevuti.append(list(messages))
        return self.copione.pop(0)

    async def stream(
        self, messages: list[Message], max_tokens: int = 500
    ) -> AsyncGenerator[str | LLMResponse, None]:
        raise NotImplementedError
        yield ""  # pragma: no cover


def risponde(contenuto: str, costo: str = "0.001") -> LLMResponse:
    return LLMResponse(
        content=contenuto, tokens_used=10, cost_eur=Decimal(costo), model="copione",
        stop_reason="end_turn",
    )  # fmt: skip


def chiede(
    nome: str, argomenti: dict[str, Any], costo: str = "0.001", id_: str = "t1"
) -> LLMResponse:
    return LLMResponse(
        content="",
        tokens_used=10,
        cost_eur=Decimal(costo),
        model="copione",
        stop_reason="tool_use",
        tool_calls=[ToolCall(id=id_, name=nome, arguments=json.dumps(argomenti))],
    )


class SaldoArgs(BaseModel):
    account_id: str = Field(min_length=1)


class SegnalaArgs(BaseModel):
    motivo: str = Field(min_length=10)


class Spia:
    """Conta le esecuzioni dei tool, per sapere se un tool è partito davvero."""

    def __init__(self) -> None:
        self.saldi: list[str] = []
        self.segnalazioni: list[str] = []

    def tools(self) -> list[Tool]:
        async def saldo(a: SaldoArgs) -> str:
            self.saldi.append(a.account_id)
            return "Saldo 1200.00 EUR"

        async def segnala(a: SegnalaArgs) -> str:
            self.segnalazioni.append(a.motivo)
            return "Segnalazione 42 aperta."

        return [
            Tool("get_balance", "Saldo di un conto.", SaldoArgs, saldo, scrive=False),
            Tool("open_alert", "Apre una segnalazione.", SegnalaArgs, segnala),
        ]


@pytest.fixture
def spia() -> Spia:
    return Spia()


async def test_risposta_diretta(spia: Spia) -> None:
    llm = ModelloCopione(risponde("Buongiorno"))
    esito = await run_agent(DOMANDA, spia.tools(), llm)
    assert (esito.reply, esito.stopped_by, esito.steps, esito.tool_calls) == (
        "Buongiorno", "model", 1, 0,
    )  # fmt: skip


async def test_un_tool_poi_la_risposta(spia: Spia) -> None:
    llm = ModelloCopione(chiede("get_balance", {"account_id": "IT1"}), risponde("Il saldo è 1200"))
    esito = await run_agent(DOMANDA, spia.tools(), llm)

    assert (esito.stopped_by, esito.steps, esito.tool_calls) == ("model", 2, 1)
    assert spia.saldi == ["IT1"]
    assert esito.cost_eur == Decimal("0.002")  # il costo è la somma dei passi
    # al secondo passo il modello vede la sua richiesta e poi il risultato, in quest'ordine
    assistente, risultato = llm.ricevuti[1][-2:]
    assert assistente.role == "assistant" and assistente.tool_calls[0].id == "t1"
    assert (risultato.role, risultato.tool_call_id) == ("tool", "t1")
    assert risultato.content == "Saldo 1200.00 EUR"


async def test_la_lista_del_chiamante_non_cambia(spia: Spia) -> None:
    domanda = list(DOMANDA)
    llm = ModelloCopione(chiede("get_balance", {"account_id": "IT1"}), risponde("fatto"))
    await run_agent(domanda, spia.tools(), llm)
    assert domanda == DOMANDA


async def test_finiti_i_passi_si_ferma(spia: Spia) -> None:
    llm = ModelloCopione(*[chiede("get_balance", {"account_id": "IT1"}) for _ in range(3)])
    esito = await run_agent(DOMANDA, spia.tools(), llm, max_steps=3)
    assert (esito.reply, esito.stopped_by, esito.steps) == (MAX_STEPS_REPLY, "max_steps", 3)
    assert len(spia.saldi) == 3


async def test_oltre_il_budget_il_tool_che_scrive_non_parte(spia: Spia) -> None:
    motivo = {"motivo": "bonifico anomalo verso Panama"}
    llm = ModelloCopione(
        chiede("get_balance", {"account_id": "IT1"}, costo="0.03"),
        chiede("open_alert", motivo, costo="0.03"),  # qui la corsa arriva a 0,06 €
    )
    esito = await run_agent(DOMANDA, spia.tools(), llm)
    assert (esito.reply, esito.stopped_by, esito.steps) == (BUDGET_REPLY, "budget", 2)
    assert esito.cost_eur == Decimal("0.06")
    assert spia.segnalazioni == []


async def test_risposta_troncata_non_esegue_i_tool(spia: Spia) -> None:
    troncata = chiede("open_alert", {"motivo": "bonifico anomalo"}).model_copy(
        update={"stop_reason": "max_tokens"}
    )
    esito = await run_agent(DOMANDA, spia.tools(), ModelloCopione(troncata))
    assert esito.stopped_by == "max_tokens"
    assert spia.segnalazioni == []


async def test_tool_inesistente_suggerisce_il_nome(spia: Spia) -> None:
    llm = ModelloCopione(chiede("get_balanc", {"account_id": "IT1"}), risponde("ok"))
    esito = await run_agent(DOMANDA, spia.tools(), llm)
    errore = llm.ricevuti[1][-1].content
    assert "non esiste" in errore and "Forse intendevi 'get_balance'" in errore
    assert esito.stopped_by == "model"  # l'errore torna al modello, il ciclo continua


async def test_argomenti_non_validi_tornano_al_modello(spia: Spia) -> None:
    llm = ModelloCopione(chiede("open_alert", {"motivo": "corto"}), risponde("ok"))
    await run_agent(DOMANDA, spia.tools(), llm)
    errore = llm.ricevuti[1][-1].content
    assert errore.startswith("ERRORE di validazione") and "motivo" in errore
    assert spia.segnalazioni == []


async def test_eccezione_del_tool_non_arriva_al_modello(caplog: pytest.LogCaptureFixture) -> None:
    async def guasto(a: SaldoArgs) -> str:
        raise RuntimeError("SELECT * FROM accounts WHERE iban='IT1'")

    tools = [Tool("get_balance", "Saldo.", SaldoArgs, guasto, scrive=False)]
    llm = ModelloCopione(chiede("get_balance", {"account_id": "IT1"}), risponde("ok"))
    with caplog.at_level(logging.ERROR):
        await run_agent(DOMANDA, tools, llm)
    errore = llm.ricevuti[1][-1].content
    assert errore.startswith("ERRORE: il tool 'get_balance'") and "SELECT" not in errore
    assert any(r.getMessage() == "tool_fallito" for r in caplog.records)


async def test_la_traccia_non_contiene_i_valori(
    spia: Spia, caplog: pytest.LogCaptureFixture
) -> None:
    motivo = "bonifico anomalo verso Panama"
    llm = ModelloCopione(
        chiede("get_balance", {"account_id": "IT60X0542811101000000123"}),
        chiede("open_alert", {"motivo": motivo}, id_="t2"),
        risponde("fatto"),
    )
    with caplog.at_level(logging.INFO):
        esito = await run_agent(DOMANDA, spia.tools(), llm)

    passi = [r for r in caplog.records if r.getMessage() == "agent_step"]
    assert [r.__dict__["tool"] for r in passi] == ["get_balance", "open_alert"]
    assert all(r.__dict__["run_id"] == esito.run_id for r in passi)
    lettura, scrittura = passi
    assert lettura.__dict__["tool_args"] == {
        "account_id": f"24 car. #{impronta('IT60X0542811101000000123')}"
    }
    assert lettura.__dict__["receipt"] is None  # solo chi scrive lascia una ricevuta
    assert scrittura.__dict__["tool_args"] == "<omessi>"
    assert scrittura.__dict__["receipt"] == impronta("Segnalazione 42 aperta.")
    testo_log = " ".join(str(r.__dict__) for r in caplog.records)
    assert "IT60X0542811101000000123" not in testo_log and motivo not in testo_log


def test_argomenti_numerici_restano_in_chiaro() -> None:
    lettura = Tool("t", "d", SaldoArgs, lambda a: None, scrive=False)  # type: ignore[arg-type,return-value]
    assert argomenti_per_il_log(lettura, '{"n": 5, "q": "abc"}') == {
        "n": 5,
        "q": f"3 car. #{impronta('abc')}",
    }
    assert argomenti_per_il_log(lettura, "non json") == "<non validi>"


async def test_claude_riceve_indietro_il_suo_ragionamento(spia: Spia) -> None:
    """Il secondo passo rimanda a Claude la risposta del primo com'era, pensiero compreso."""
    reg = Registro()
    risposte = [
        messaggio_anthropic(
            "", pensiero="serve il saldo", strumenti=[("t1", "get_balance", {"account_id": "IT1"})]
        ),
        messaggio_anthropic("Il saldo è 1200"),
    ]

    def gestore(r: httpx2.Request) -> httpx2.Response:
        reg.annota(r)
        return risposte.pop(0)

    llm = AnthropicProvider(anthropic_finto(gestore), CLAUDE)
    esito = await run_agent(DOMANDA, spia.tools(), llm)

    assert (esito.reply, esito.stopped_by, esito.steps) == ("Il saldo è 1200", "model", 2)
    assistente, risultati = reg.richieste[1]["messages"][-2:]
    assert [b["type"] for b in assistente["content"]] == ["thinking", "tool_use"]
    assert assistente["content"][0]["signature"] == "firma"
    assert risultati["content"][0] == {
        "type": "tool_result", "tool_use_id": "t1", "content": "Saldo 1200.00 EUR",
    }  # fmt: skip
