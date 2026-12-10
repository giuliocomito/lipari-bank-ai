"""Il tool come contratto: che cosa il modello vede e che cosa il codice esegue."""

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from src.llm.types import ToolSpec


@dataclass(frozen=True)
class Tool:
    """Un tool offerto al modello: il contratto pubblico insieme alla sua implementazione."""

    name: str
    description: str  # l'unica cosa che il modello legge per decidere se usarlo
    args_model: type[BaseModel]
    run: Callable[[Any], Awaitable[str]]  # riceve un'istanza di args_model già validata
    scrive: bool = True  # chi non lo dichiara è trattato come un tool che scrive
    # Le risposte che dicono «il dato non c'è»: nella traccia diventano result_kind="vuoto".
    senza_dati: frozenset[str] = frozenset()
    # Per un tool che scrive: estrae dal risultato l'identificativo di ciò che ha creato, che
    # nella traccia diventa la ricevuta. Senza, la ricevuta è l'impronta del risultato.
    ricevuta: Callable[[str], str | None] | None = None

    def to_spec(self) -> ToolSpec:
        """Lo schema per il modello, ricavato dal modello Pydantic che valida gli argomenti.

        Una sola definizione: i limiti dichiarati nei Field (lunghezze, minimi, massimi)
        compaiono anche nello schema, e lo schema non può divergere dalla validazione.
        """
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return ToolSpec(name=self.name, description=self.description, parameters=schema)


def impronta(valore: str) -> str:
    """Uguale per due valori uguali: nel log dice se un valore si ripete, non quale sia."""
    return hashlib.sha256(valore.encode()).hexdigest()[:8]
