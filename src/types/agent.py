# Contratti dell'agente del Giorno 7.
from typing import Literal

from pydantic import BaseModel, Field


class AgentRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class AgentResponse(BaseModel):
    run_id: str  # lo stesso delle righe agent_step nel log: lega la risposta alla sua traccia
    reply: str
    steps: int
    tool_calls: int
    # Chi ha deciso la fine: il modello, oppure il codice per budget, lunghezza o passi finiti.
    stopped_by: Literal["model", "budget", "max_tokens", "max_steps"]
    cost_eur: float  # nella risposta JSON il costo è un numero, come in /chat
    degraded: bool  # una parte della risposta viene dal modello di riserva, più piccolo
