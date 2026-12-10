from collections.abc import AsyncGenerator
from decimal import Decimal

import openai
from openai import AsyncOpenAI, omit
from openai.types import CompletionUsage
from openai.types.chat import (
    ChatCompletionMessageFunctionToolCallParam,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)

from src.exceptions import LLMProviderError
from src.llm.types import LLMResponse, Message, ToolCall, ToolSpec

# EUR per 1000 token, nell'ordine (input, output), dal listino fornito dal corso. Il fornitore
# predefinito del progetto è Anthropic; questo provider resta come alternativa.
PRICING: dict[str, tuple[Decimal, Decimal]] = {
    "gpt-4o-mini": (Decimal("0.00014"), Decimal("0.00056")),
    "gpt-4o": (Decimal("0.0023"), Decimal("0.0091")),
}


def _messaggi(messages: list[Message]) -> list[ChatCompletionMessageParam]:
    tradotti: list[ChatCompletionMessageParam] = []
    for m in messages:
        if m.role == "system":
            tradotti.append({"role": "system", "content": m.content})
        elif m.role == "user":
            tradotti.append({"role": "user", "content": m.content})
        elif m.role == "tool":  # risultato di uno strumento, legato alla sua chiamata
            tradotti.append(
                {"role": "tool", "tool_call_id": m.tool_call_id or "", "content": m.content}
            )
        elif m.tool_calls:  # turno dell'assistente con chiamate a strumenti, rimandato intatto
            chiamate: list[ChatCompletionMessageFunctionToolCallParam] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for c in m.tool_calls
            ]
            tradotti.append({"role": "assistant", "content": m.content, "tool_calls": chiamate})
        else:
            tradotti.append({"role": "assistant", "content": m.content})
    return tradotti


def _strumenti(tools: list[ToolSpec]) -> list[ChatCompletionToolParam]:
    return [
        {
            "type": "function",
            "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
        }
        for t in tools
    ]


# I motivi di arresto di OpenAI tradotti nei nomi di Anthropic, che LLMResponse usa per tutti.
MOTIVI_DI_ARRESTO = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}


class OpenAIProvider:
    def __init__(self, client: AsyncOpenAI, model: str) -> None:
        if model not in PRICING:  # senza prezzo il costo non verrebbe conteggiato
            raise ValueError(f"Nessun prezzo per {model}: aggiungilo a PRICING")
        self._client = client  # creato una volta dalla factory
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    def _risposta(
        self,
        testo: str,
        usage: CompletionUsage | None,
        chiamate: list[ToolCall] | None = None,
        fine: str | None = None,
    ) -> LLMResponse:
        entrata, uscita = (usage.prompt_tokens, usage.completion_tokens) if usage else (0, 0)
        prezzo_in, prezzo_out = PRICING[self._model]
        return LLMResponse(
            content=testo,
            tokens_used=entrata + uscita,
            cost_eur=(entrata * prezzo_in + uscita * prezzo_out) / 1000,
            model=self._model,
            tool_calls=chiamate or [],
            stop_reason=MOTIVI_DI_ARRESTO.get(fine or "", fine),
        )

    async def complete(
        self, messages: list[Message], max_tokens: int = 500, tools: list[ToolSpec] | None = None
    ) -> LLMResponse:
        try:
            r = await self._client.chat.completions.create(
                model=self._model,
                messages=_messaggi(messages),
                max_tokens=max_tokens,
                temperature=0.3,
                tools=_strumenti(tools) if tools else omit,
            )
        except openai.APIError as exc:  # esauriti i tentativi dell'SDK, è un guasto del fornitore
            raise LLMProviderError("openai", str(exc)) from exc
        messaggio = r.choices[0].message
        chiamate = [
            ToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments)
            for c in messaggio.tool_calls or []
            if c.type == "function"
        ]
        return self._risposta(
            messaggio.content or "", r.usage, chiamate, r.choices[0].finish_reason
        )

    async def stream(
        self, messages: list[Message], max_tokens: int = 500
    ) -> AsyncGenerator[str | LLMResponse, None]:
        testo: list[str] = []
        usage: CompletionUsage | None = None
        try:
            pezzi = await self._client.chat.completions.create(
                model=self._model,
                messages=_messaggi(messages),
                max_tokens=max_tokens,
                temperature=0.3,
                stream=True,
                stream_options={"include_usage": True},  # serve per avere il consumo
            )
            async for pezzo in pezzi:
                if pezzo.usage is not None:  # l'ultimo pezzo ha il consumo e choices vuote
                    usage = pezzo.usage
                if pezzo.choices and pezzo.choices[0].delta.content:
                    testo.append(pezzo.choices[0].delta.content)
                    yield pezzo.choices[0].delta.content
        except openai.APIError as exc:
            raise LLMProviderError("openai", str(exc)) from exc
        yield self._risposta("".join(testo), usage)
