# Le dipendenze FastAPI che dicono chi sta chiedendo e con quale ruolo.
from collections.abc import Awaitable, Callable
from typing import Annotated, NoReturn

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.tokens import decode_token
from src.db.models import AppUser, RevokedToken
from src.db.session import get_db

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


class UserContext(BaseModel):
    username: str
    role: str


def _non_autorizzato(motivo: str) -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=motivo,
        headers={"WWW-Authenticate": "Bearer"},  # come ogni 401: il client deve rifare login
    )


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> UserContext:
    """L'utente del token, se il token è valido, non è revocato e l'utente è ancora attivo.

    La firma da sola non basta: dice soltanto che il token era valido quando è stato emesso. Il
    database dice se lo è ancora, cioè se nessuno lo ha revocato e se l'utente esiste ed è
    attivo. Il ruolo si legge dal database, così un cambio di ruolo vale subito.
    """
    payload = decode_token(token)
    username, jti = payload.get("sub"), payload.get("jti")
    if not isinstance(username, str):
        _non_autorizzato("Token senza subject")
    if not isinstance(jti, str):  # emesso prima della revoca, o costruito a mano
        _non_autorizzato("Token non valido")
    if await db.get(RevokedToken, jti) is not None:
        _non_autorizzato("Token revocato")
    ruolo = await db.scalar(
        select(AppUser.role).where(AppUser.username == username, AppUser.active.is_(True))
    )
    if ruolo is None:  # utente cancellato o disattivato dopo l'emissione del token
        _non_autorizzato("Utente non più abilitato")
    return UserContext(username=username, role=ruolo)


def require_role(*allowed: str) -> Callable[[UserContext], Awaitable[UserContext]]:
    """Crea una dipendenza che lascia passare soltanto i ruoli indicati, con 403 agli altri."""

    async def _check(user: Annotated[UserContext, Depends(get_current_user)]) -> UserContext:
        if user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Accesso riservato a: {', '.join(allowed)}",
            )
        return user

    return _check
