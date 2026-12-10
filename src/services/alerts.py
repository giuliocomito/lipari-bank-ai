"""L'unico punto del progetto in cui nasce una segnalazione alla Compliance."""

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Account, ComplianceAlert, Customer


class AlertService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def apri(
        self, *, autore: str, account_id: str, motivo: str, importo: Decimal | None
    ) -> tuple[ComplianceAlert, bool]:
        """Apre la segnalazione o restituisce quella già aperta; il bool dice se è nuova."""
        # Secondo controllo, indipendente da chi chiama: il conto è nel portafoglio di chi scrive?
        # Il tool lo ha già verificato, ma il servizio non deve fidarsi del suo chiamante.
        operatore = await self.session.scalar(
            select(Customer.operator)
            .join(Account, Account.customer_id == Customer.id)
            .where(Account.id == account_id)
        )
        if operatore != autore:
            raise PermissionError(f"{autore} non ha in portafoglio il conto {account_id}")

        # Una pratica per conto, operatore, giorno e importo: la stessa richiesta ripetuta oggi
        # è la stessa pratica, mentre un importo diverso è un'altra operazione.
        cifra = "-" if importo is None else format(importo.normalize(), "f")  # 25000 = 25000.00
        chiave = f"{account_id}:{autore}:{date.today().isoformat()}:{cifra}"

        esistente = await self._per_chiave(chiave)  # il caso normale: nessuna scrittura inutile
        if esistente is not None:
            return esistente, False

        alert = ComplianceAlert(
            account_id=account_id,
            opened_by=autore,
            reason=motivo,
            amount=importo,
            idempotency_key=chiave,
        )
        try:
            # Due chiamate nello stesso istante superano entrambe il controllo qui sopra: decide
            # il vincolo unique. Il savepoint annulla soltanto questa INSERT, non la sessione.
            async with self.session.begin_nested():
                self.session.add(alert)
        except IntegrityError:
            vincitrice = await self._per_chiave(chiave)
            if vincitrice is None:  # il vincolo violato era un altro: l'errore va mostrato
                raise
            return vincitrice, False
        await self.session.commit()
        return alert, True

    async def _per_chiave(self, chiave: str) -> ComplianceAlert | None:
        return await self.session.scalar(
            select(ComplianceAlert).where(ComplianceAlert.idempotency_key == chiave)
        )
