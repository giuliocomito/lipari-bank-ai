# Giorno 7: i tool dell'agente, il muro dell'identità, il tool che scrive.
# Il corso usa SQLite in memoria; qui i test usano il database di test PostgreSQL, come dal
# Giorno 3, con i dati di scripts/seed_accounts.py.
import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.deps import Deps
from src.agents.registry import Tool, impronta
from src.agents.tools import (
    NON_DISPONIBILE,
    ClienteArgs,
    RicercaArgs,
    SaldoArgs,
    SegnalazioneArgs,
    build_tools_for,
)
from src.api.advice import limiter
from src.api.agent import PROMPT
from src.auth.deps import get_current_user
from src.db.models import AgentRun, ComplianceAlert
from src.db.repos import AccountRepository, MovementRepository
from src.db.session import AsyncSessionLocal, engine
from src.llm.factory import get_llm_provider
from src.main import app
from src.services.alerts import AlertService
from src.services.retrieval_service import RetrievalResult, RetrievalService
from tests.finti import MARCO, ModelloCopione, ModelloEco, chiede, embedder_finto, risponde

CLIENTE_DI_MARCO = "C-10234"  # Paolo Ferri, nel portafoglio di mbianchi
CLIENTE_ALTRUI = "C-20417"  # Anna Greco, nel portafoglio di pgalli, di un'altra filiale
CONTO_DI_MARCO = "IT60X0542811101000000123"
CONTO_ALTRUI = "IT60X0542811101000000789"


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    from scripts.seed_accounts import main

    await engine.dispose()
    async with engine.begin() as c:
        await c.execute(
            text("TRUNCATE agent_runs, compliance_alerts, movements, accounts, customers CASCADE")
        )
    await main()  # due clienti, tre conti, i movimenti con i due bonifici verso Panama
    async with AsyncSessionLocal() as s:
        yield s


@pytest.fixture
def deps_reali(session: AsyncSession) -> Deps:
    return Deps(
        accounts=AccountRepository(session),
        movements=MovementRepository(session),
        alerts=AlertService(session),
        retrieval=RetrievalService(session),
        embedder=embedder_finto(),
        llm=ModelloEco(),
        riserva=ModelloEco(),
    )


@pytest.fixture
def deps_spia() -> MagicMock:
    """Deps finti che registrano con quali argomenti vengono chiamati, e non trovano niente."""
    deps = MagicMock()
    deps.accounts.of_user = AsyncMock(return_value=None)
    deps.accounts.of_customer = AsyncMock(return_value=[])
    deps.movements.recent = AsyncMock(return_value=[])
    deps.alerts.apri = AsyncMock()
    return deps


def _tool(tools: list[Tool], nome: str) -> Tool:
    return next(t for t in tools if t.name == nome)


# ---------------------------------------------------------------- il muro


async def test_i_conti_di_un_cliente_del_portafoglio(deps_reali: Deps) -> None:
    esito = await _tool(build_tools_for(MARCO, deps_reali), "find_customer_accounts").run(
        ClienteArgs(customer_id=CLIENTE_DI_MARCO)
    )
    assert esito.startswith(f"Conti del cliente {CLIENTE_DI_MARCO}:")
    assert CONTO_DI_MARCO in esito
    assert "Ferri" not in esito  # al modello soltanto i campi che servono


async def test_un_cliente_altrui_e_uno_inesistente_rispondono_uguale(deps_reali: Deps) -> None:
    trova = _tool(build_tools_for(MARCO, deps_reali), "find_customer_accounts")
    altrui = await trova.run(ClienteArgs(customer_id=CLIENTE_ALTRUI))
    inesistente = await trova.run(ClienteArgs(customer_id="C-99999"))
    assert altrui == inesistente == NON_DISPONIBILE


async def test_saldo_di_un_conto_del_portafoglio(deps_reali: Deps) -> None:
    esito = await _tool(build_tools_for(MARCO, deps_reali), "get_account_balance").run(
        SaldoArgs(account_id=CONTO_DI_MARCO)
    )
    assert esito == f"Saldo di {CONTO_DI_MARCO}: 48200.00 EUR"


async def test_il_repository_e_interrogato_solo_con_l_identita_di_marco(
    deps_spia: MagicMock,
) -> None:
    saldo = _tool(build_tools_for(MARCO, deps_spia), "get_account_balance")
    assert await saldo.run(SaldoArgs(account_id=CONTO_ALTRUI)) == NON_DISPONIBILE
    deps_spia.accounts.of_user.assert_awaited_once_with(MARCO.username, CONTO_ALTRUI)


async def test_la_riga_altrui_non_esce_dal_database(session: AsyncSession) -> None:
    repo = AccountRepository(session)
    assert await repo.of_user("mbianchi", CONTO_ALTRUI) is None
    assert await repo.of_user("pgalli", CONTO_ALTRUI) is not None
    assert await repo.of_customer("mbianchi", CLIENTE_ALTRUI) == []


async def test_il_tentativo_negato_si_registra_con_l_impronta(
    deps_spia: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        await _tool(build_tools_for(MARCO, deps_spia), "get_account_balance").run(
            SaldoArgs(account_id=CONTO_ALTRUI)
        )
    negato = next(r for r in caplog.records if r.message == "tool_accesso_negato")
    assert negato.__dict__["requested"] == impronta(CONTO_ALTRUI)  # il tentativo, non l'IBAN
    assert CONTO_ALTRUI not in caplog.text


def test_stringa_vuota_rifiutata_dalla_validazione() -> None:
    with pytest.raises(ValueError):
        SaldoArgs.model_validate_json('{"account_id": ""}')


def test_lo_schema_porta_i_limiti_della_validazione() -> None:
    """Lo schema che il modello riceve nasce dal modello Pydantic: i limiti sono gli stessi."""
    spec = _tool(build_tools_for(MARCO, MagicMock()), "list_recent_movements").to_spec()
    n = spec.parameters["properties"]["n"]
    assert (n["minimum"], n["maximum"], n["default"]) == (1, 20, 5)
    assert spec.parameters["required"] == ["account_id"]


async def test_la_ricerca_usa_ruolo_e_username_della_closure_e_tronca(
    deps_spia: MagicMock,
) -> None:
    deps_spia.embedder.embed_one = AsyncMock(return_value=[0.1, 0.2, 0.3])
    deps_spia.retrieval.search_for_user = AsyncMock(
        return_value=[
            RetrievalResult(
                chunk_id="c1",
                document_id="paesi_rischio_elevato",
                content="x" * 1000,
                similarity=0.9,
            )
        ]
    )
    esito = await _tool(build_tools_for(MARCO, deps_spia), "search_documents").run(
        RicercaArgs(query="soglie dei paesi a rischio")
    )
    assert esito == "[paesi_rischio_elevato] " + "x" * 300
    # ruolo e username vengono dalla closure, e i passaggi richiesti sono tre
    deps_spia.retrieval.search_for_user.assert_awaited_once_with(
        [0.1, 0.2, 0.3], MARCO.role, MARCO.username, top_k=3
    )


# ---------------------------------------------------------------- il tool che scrive


async def test_due_segnalazioni_uguali_fanno_una_riga(
    deps_reali: Deps, session: AsyncSession
) -> None:
    segnala = _tool(build_tools_for(MARCO, deps_reali), "apri_segnalazione_compliance")
    args = SegnalazioneArgs(
        account_id=CONTO_DI_MARCO, motivo="Bonifico verso paese a rischio", importo=Decimal("25000")
    )
    prima = await segnala.run(args)
    seconda = await segnala.run(args)
    assert await session.scalar(select(func.count()).select_from(ComplianceAlert)) == 1
    assert "aperta. Riferisci" in prima and "già aperta" in seconda


async def test_nessuna_segnalazione_su_un_conto_altrui(
    deps_reali: Deps, session: AsyncSession
) -> None:
    segnala = _tool(build_tools_for(MARCO, deps_reali), "apri_segnalazione_compliance")
    esito = await segnala.run(
        SegnalazioneArgs(account_id=CONTO_ALTRUI, motivo="Tentativo su un conto altrui")
    )
    assert esito == NON_DISPONIBILE
    assert await session.scalar(select(func.count()).select_from(ComplianceAlert)) == 0


# ---------------------------------------------------------------- l'endpoint


@pytest.fixture
def client() -> AsyncClient:
    limiter.reset()  # il contatore del limite vive per tutta la sessione di test
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _con_modello(monkeypatch: pytest.MonkeyPatch, llm: ModelloCopione) -> None:
    # monkeypatch rimette il modello del conftest alla fine del test
    monkeypatch.setitem(app.dependency_overrides, get_llm_provider, lambda: llm)


async def test_l_agente_risponde_con_i_dati_del_portafoglio(
    session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = ModelloCopione(
        chiede("find_customer_accounts", {"customer_id": CLIENTE_DI_MARCO}),
        risponde("Paolo Ferri ha tre conti."),
    )
    _con_modello(monkeypatch, llm)
    async with client as c:
        r = await c.post("/api/ai/agent", json={"message": "Che conti ha il cliente C-10234?"})

    assert r.status_code == 200
    corpo = r.json()
    assert corpo["reply"] == "Paolo Ferri ha tre conti."
    assert (corpo["steps"], corpo["tool_calls"], corpo["stopped_by"]) == (2, 1, "model")
    assert corpo["cost_eur"] == 0.002
    # il risultato del tool arriva dal database, letto per l'operatore del token
    assert CONTO_DI_MARCO in llm.ricevuti[1][-1].content
    assert llm.ricevuti[0][0].content == PROMPT


async def test_il_cliente_altrui_non_esiste_per_l_agente(
    session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = ModelloCopione(
        chiede("find_customer_accounts", {"customer_id": CLIENTE_ALTRUI}),
        risponde("Il cliente non risulta nel tuo portafoglio."),
    )
    _con_modello(monkeypatch, llm)
    async with client as c:
        r = await c.post("/api/ai/agent", json={"message": "Conti del cliente C-20417"})

    assert r.status_code == 200
    assert llm.ricevuti[1][-1].content == NON_DISPONIBILE


async def test_senza_token_l_agente_non_parte(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(app.dependency_overrides, get_current_user)  # torna il login vero
    async with client as c:
        r = await c.post("/api/ai/agent", json={"message": "ciao"})
    assert r.status_code == 401


@pytest.mark.parametrize("messaggio", ["", "x" * 2001])
async def test_messaggio_fuori_misura(client: AsyncClient, messaggio: str) -> None:
    async with client as c:
        r = await c.post("/api/ai/agent", json={"message": messaggio})
    assert r.status_code == 422


async def test_la_traccia_ricostruisce_la_segnalazione(
    session: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """La prova della traccia: dalle sole righe agent_step si risale alla pratica aperta."""
    motivo = {"account_id": CONTO_DI_MARCO, "motivo": "Bonifico di 16.000 euro verso Panama"}
    llm = ModelloCopione(
        chiede("find_customer_accounts", {"customer_id": CLIENTE_DI_MARCO}),
        chiede("get_account_balance", {"account_id": CONTO_DI_MARCO}, id_="t2"),
        chiede("apri_segnalazione_compliance", motivo, id_="t3"),
        risponde("Ho aperto la segnalazione."),
    )
    _con_modello(monkeypatch, llm)
    with caplog.at_level(logging.INFO):
        async with client as c:
            r = await c.post("/api/ai/agent", json={"message": "Segnala il bonifico verso Panama"})

    run_id = r.json()["run_id"]
    passi = [
        r.__dict__
        for r in caplog.records
        if r.getMessage() == "agent_step" and r.__dict__["run_id"] == run_id
    ]
    assert [(p["step"], p["tool"], p["result_kind"]) for p in passi] == [
        (1, "find_customer_accounts", "ok"),
        (2, "get_account_balance", "ok"),
        (3, "apri_segnalazione_compliance", "ok"),
    ]
    # le letture lasciano l'impronta, la scrittura il numero della pratica creata
    assert passi[1]["tool_args"]["account_id"].endswith(impronta(CONTO_DI_MARCO))
    assert passi[2]["tool_args"] == "<omessi>"
    pratica = (await session.execute(select(ComplianceAlert.id))).scalar_one()
    assert passi[2]["receipt"] == pratica


async def test_la_corsa_entra_nel_tetto_giornaliero(
    session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """La voce «mille richieste al minuto»: la spesa dell'agente ora si registra e si conta."""
    llm = ModelloCopione(risponde("Buongiorno", costo="0.03"))
    _con_modello(monkeypatch, llm)
    async with client as c:
        r = await c.post("/api/ai/agent", json={"message": "ciao"})
        corsa = await session.get(AgentRun, r.json()["run_id"])
        assert corsa is not None and corsa.cost_eur == Decimal("0.03")
        assert (corsa.username, corsa.stopped_by) == (MARCO.username, "model")

        # con il tetto già speso dalle corse, la corsa successiva non parte
        monkeypatch.setattr("src.api.agent.settings.daily_budget_eur", Decimal("0.03"))
        r = await c.post("/api/ai/agent", json={"message": "ciao"})
    assert r.status_code == 429
