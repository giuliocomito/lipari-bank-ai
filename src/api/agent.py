# L'agente del Giorno 7: una domanda dell'operatore, i tool del suo portafoglio, una risposta.
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.deps import Deps, get_deps
from src.agents.loop import run_agent
from src.agents.tools import build_tools_for
from src.api.advice import limiter
from src.auth.deps import UserContext, get_current_user
from src.config import settings
from src.db.models import AgentRun
from src.db.repos import ChatRepository
from src.db.session import get_db
from src.llm.prompt import load_prompt
from src.llm.types import Message
from src.observability.cost_tracker import CostTracker
from src.types.agent import AgentRequest, AgentResponse

router = APIRouter(prefix="/api/ai", tags=["Agent"])
PROMPT = load_prompt("agent_system_v1")


@router.post(
    "/agent",
    response_model=AgentResponse,
    summary="Esegue una richiesta dell'operatore con i tool del suo portafoglio",
    description="Ogni richiesta è una corsa a sé: l'agente non ricorda le richieste precedenti.",
)
@limiter.limit("10/minute")  # una corsa costa fino a sei chiamate al modello
async def agent(
    request: Request,  # slowapi legge la chiave del limite dalla richiesta
    req: AgentRequest,
    user: Annotated[UserContext, Depends(get_current_user)],
    deps: Annotated[Deps, Depends(get_deps)],
    session: Annotated[AsyncSession, Depends(get_db)],  # la stessa sessione dei tool
) -> AgentResponse:
    await CostTracker(ChatRepository(session), settings.daily_budget_eur).verifica()
    # L'operatore entra nei tool dalla factory, preso dal token: nel messaggio c'è solo la domanda.
    tools = build_tools_for(user, deps)
    messaggi = [Message(role="system", content=PROMPT), Message(role="user", content=req.message)]
    esito = await run_agent(messaggi, tools, deps.llm, riserva=deps.riserva)
    # La spesa della corsa entra nel tetto giornaliero, come quella della chat.
    session.add(
        AgentRun(
            run_id=esito.run_id,
            username=user.username,
            steps=esito.steps,
            tool_calls=esito.tool_calls,
            stopped_by=esito.stopped_by,
            degraded=esito.degradato,
            cost_eur=esito.cost_eur,
        )
    )
    await session.commit()
    return AgentResponse(
        run_id=esito.run_id,
        reply=esito.reply,
        steps=esito.steps,
        tool_calls=esito.tool_calls,
        stopped_by=esito.stopped_by,
        cost_eur=float(esito.cost_eur),
        degraded=esito.degradato,
    )
