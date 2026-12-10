"""Il ciclo dell'agente, scritto a mano sopra LLMProvider.

A ogni passo il modello riceve la conversazione e decide: o risponde, o chiede dei tool. Il
codice esegue i tool, aggiunge i risultati e richiama il modello. Il ciclo ha quattro uscite e
ognuna lascia il suo nome in `stopped_by`, perché chi legge la risposta deve sapere se è una
conclusione del modello o un'interruzione decisa dal codice:

- "model": il modello ha risposto senza chiedere tool;
- "budget": la prossima chiamata, nel caso peggiore, porterebbe la corsa oltre BUDGET_PER_RUN
  anche con il modello di riserva, oppure l'ha già portata oltre;
- "max_tokens": la risposta è stata troncata dal limite di token, e i tool non si eseguono;
- "max_steps": i passi sono finiti senza una risposta.
"""

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import get_close_matches
from typing import Literal

from pydantic import ValidationError

from src.agents.registry import Tool, impronta
from src.llm.client import LLMProvider
from src.llm.stima import stima_passo
from src.llm.types import Message, ToolCall

logger = logging.getLogger(__name__)

MAX_STEPS = 6
BUDGET_PER_RUN = Decimal("0.05")  # euro per corsa, controllato prima e dopo ogni chiamata
# Su Claude il ragionamento rientra in max_tokens: con 500, come nel Blueprint, un passo che
# ragiona a lungo verrebbe troncato prima di chiedere il tool. Il valore va misurato.
MAX_TOKENS_PER_PASSO = 1000
# Un tool che non risponde entro questo tempo diventa un errore per il modello, e la corsa
# continua: senza limite, una query bloccata terrebbe ferma la corsa e la richiesta HTTP.
TIMEOUT_TOOL_S = 5.0
MAX_STEPS_REPLY = (
    "Non ho completato la richiesta entro i passi previsti: la risposta non c'è. "
    "Riformula la domanda in modo più circoscritto."
)
BUDGET_REPLY = (
    "Ho interrotto la richiesta perché ha superato il costo previsto per una singola domanda. "
    "Riformula la domanda in modo più circoscritto."
)
TRONCATA_REPLY = "La risposta è stata interrotta dal limite di lunghezza e non è completa."

StoppedBy = Literal["model", "budget", "max_tokens", "max_steps"]


@dataclass
class RunResult:
    run_id: str
    reply: str
    steps: int
    tool_calls: int
    stopped_by: StoppedBy
    cost_eur: Decimal
    tools_usati: list[str] = field(default_factory=list)  # in ordine, per i test e la traccia
    degradato: bool = False  # True se una parte della corsa è passata al modello di riserva


async def run_agent(
    messaggi: list[Message],
    tools: list[Tool],
    llm: LLMProvider,
    riserva: LLMProvider | None = None,
    max_steps: int = MAX_STEPS,
    budget: Decimal = BUDGET_PER_RUN,
    stima_preventiva: bool = True,  # False solo per misurare il ciclo senza l'estensione
) -> RunResult:
    """Esegue una corsa dell'agente e restituisce la risposta con il motivo dell'arresto."""
    run_id = str(uuid.uuid4())
    conversazione = list(messaggi)  # la lista del chiamante non si tocca
    per_nome = {t.name: t for t in tools}
    specifiche = [t.to_spec() for t in tools] or None
    costo = Decimal("0")
    chiamate = 0
    usati: list[str] = []
    pratiche: list[str] = []  # ricevute dei tool che scrivono: le azioni già avvenute
    degradato = False

    def esito(reply: str, passi: int, motivo: StoppedBy) -> RunResult:
        if motivo != "model" and pratiche:
            # Un'azione già fatta non sparisce perché la corsa si è fermata: l'operatore deve
            # ricevere il numero di pratica anche quando la risposta non è completa.
            reply += f" Nel frattempo risulta aperta la segnalazione {', '.join(pratiche)}."
        logger.info(
            "agent_run",
            extra={
                "run_id": run_id,
                "steps": passi,
                "tool_calls": chiamate,
                "stopped_by": motivo,
                "cost_eur": str(costo),
                "degradato": degradato,
            },
        )
        return RunResult(run_id, reply, passi, chiamate, motivo, costo, usati, degradato)

    for passo in range(1, max_steps + 1):
        # Estensione G7: la chiamata si fa solo se, nel caso peggiore, la corsa resta nel budget.
        # Senza questo controllo il ciclo scopre di aver sforato quando ha già pagato.
        if stima_preventiva:
            previsto = stima_passo(llm.model, conversazione, specifiche, MAX_TOKENS_PER_PASSO)
            if costo + previsto > budget and riserva is not None and not degradato:
                # Invece di fermarsi, la corsa continua con il modello piccolo, se ci sta.
                previsto_riserva = stima_passo(
                    riserva.model, conversazione, specifiche, MAX_TOKENS_PER_PASSO
                )
                if costo + previsto_riserva <= budget:
                    logger.info(
                        "agent_degrada",
                        extra={
                            "run_id": run_id,
                            "step": passo,
                            "da": llm.model,
                            "a": riserva.model,
                        },
                    )
                    llm, previsto, degradato = riserva, previsto_riserva, True
            if costo + previsto > budget:
                logger.info(
                    "agent_budget_preventivo",
                    extra={"run_id": run_id, "step": passo, "previsto_eur": str(previsto)},
                )
                return esito(BUDGET_REPLY, passo - 1, "budget")
        risposta = await llm.complete(conversazione, MAX_TOKENS_PER_PASSO, tools=specifiche)
        costo += risposta.cost_eur

        if risposta.stop_reason == "max_tokens":
            # Una chiamata troncata può avere argomenti incompleti: meglio non eseguirla.
            return esito(risposta.content or TRONCATA_REPLY, passo, "max_tokens")
        if not risposta.tool_calls:
            return esito(risposta.content, passo, "model")
        if costo > budget:
            # Resta come rete, perché la stima dell'input può sbagliare. Sta prima dei tool:
            # un tool che scrive non parte a budget superato.
            return esito(BUDGET_REPLY, passo, "budget")

        # La risposta dell'assistente va nella conversazione prima dei risultati dei suoi tool.
        conversazione.append(
            Message(
                role="assistant",
                content=risposta.content,
                tool_calls=risposta.tool_calls,
                blocchi_assistente=risposta.blocchi_assistente,
            )
        )
        for call in risposta.tool_calls:
            inizio = time.perf_counter()
            tool = per_nome.get(call.name)
            risultato = await _execute(tool, call, per_nome)
            chiamate += 1
            usati.append(call.name)
            tipo = tipo_esito(tool, risultato)
            ricevuta = None
            if tool and tool.scrive and tipo == "ok":
                ricevuta = tool.ricevuta(risultato) if tool.ricevuta else impronta(risultato)
                if tool.ricevuta and ricevuta:
                    pratiche.append(ricevuta)
            logger.info(
                "agent_step",
                extra={
                    "run_id": run_id,
                    "step": passo,
                    "tool": call.name,
                    "tool_args": argomenti_per_il_log(tool, call.arguments),
                    "result_kind": tipo,
                    "result_len": len(risultato),
                    # la ricevuta di un'azione che scrive: l'id di ciò che ha creato, non il testo
                    "receipt": ricevuta,
                    "duration_ms": round((time.perf_counter() - inizio) * 1000),
                },
            )
            conversazione.append(Message(role="tool", tool_call_id=call.id, content=risultato))

    return esito(MAX_STEPS_REPLY, max_steps, "max_steps")


async def _execute(tool: Tool | None, call: ToolCall, per_nome: dict[str, Tool]) -> str:
    """Esegue una chiamata. Ogni errore diventa un testo per il modello, mai un'eccezione."""
    if tool is None:
        logger.warning("tool_inesistente", extra={"tool": call.name})
        messaggio = f"ERRORE: il tool '{call.name}' non esiste."
        simili = get_close_matches(call.name, list(per_nome), n=1)
        if simili:
            messaggio += f" Forse intendevi '{simili[0]}'."
        if len(per_nome) <= 10:
            messaggio += f" Tool disponibili: {', '.join(sorted(per_nome))}."
        return messaggio
    try:
        argomenti = tool.args_model.model_validate_json(call.arguments)
    except ValidationError as e:
        # gli errori di Pydantic dicono al modello quale campo correggere
        return f"ERRORE di validazione degli argomenti: {e.errors(include_url=False)}"
    try:
        async with asyncio.timeout(TIMEOUT_TOOL_S):
            return await tool.run(argomenti)
    except Exception as e:  # TimeoutError compreso
        # al modello non va il messaggio dell'eccezione, che può contenere dati o SQL
        logger.exception("tool_fallito", extra={"tool": tool.name, "errore": type(e).__name__})
        return (
            f"ERRORE: il tool '{tool.name}' non ha potuto completare l'operazione. "
            "Non riprovare: spiega all'utente che il dato non è disponibile in questo momento."
        )


def argomenti_per_il_log(tool: Tool | None, argomenti: str) -> dict[str, object] | str:
    """Gli argomenti come si possono scrivere nel log: numeri in chiaro, testi in impronta.

    Gli argomenti di un tool che scrive, o di un tool sconosciuto, non si registrano affatto.
    """
    if tool is None or tool.scrive:
        return "<omessi>"
    try:
        valori = json.loads(argomenti)
    except json.JSONDecodeError:
        return "<non validi>"
    if not isinstance(valori, dict):
        return "<non validi>"
    return {
        chiave: valore
        if isinstance(valore, int | float) and not isinstance(valore, bool)
        else f"{len(str(valore))} car. #{impronta(str(valore))}"
        for chiave, valore in valori.items()
    }


def tipo_esito(tool: Tool | None, risultato: str) -> str:
    """Classifica il risultato per la traccia: errore, nessun dato, oppure dato restituito."""
    if risultato.startswith("ERRORE"):
        return "errore"
    if tool is not None and risultato in tool.senza_dati:
        return "vuoto"
    return "ok"
