# Login e logout: credenziali in ingresso, token in uscita; il logout revoca il token.
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.deps import UserContext, get_current_user, oauth2_scheme
from src.auth.passwords import hash_password, verify_password
from src.auth.tokens import create_access_token, decode_token
from src.db.models import AppUser, RevokedToken
from src.db.session import get_db

router = APIRouter(prefix="/api/auth", tags=["Auth"])

# Hash di una password che nessuno ha: serve a verificare anche quando l'utente non esiste.
DUMMY_HASH = hash_password("nessuno-ha-questa-password")


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


@router.post("/login", response_model=TokenResponse, summary="Accesso con utente e password")
async def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    """Verifica le credenziali ed emette un token a scadenza.

    Con credenziali sbagliate risponde 401 senza dire quale delle due era errata.
    """
    utente = await db.scalar(select(AppUser).where(AppUser.username == form.username))
    # L'hash si verifica anche senza utente: con due percorsi di durata diversa, chi prova
    # potrebbe capire dal tempo di risposta quali username esistono.
    atteso = utente.password_hash if utente else DUMMY_HASH
    valida = verify_password(form.password, atteso)

    if utente is None or not valida or not utente.active:  # un disattivato non riceve token
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenziali non valide",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return TokenResponse(access_token=create_access_token(utente.username, utente.role))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Revoca il token in uso")
async def logout(
    token: Annotated[str, Depends(oauth2_scheme)],
    user: Annotated[UserContext, Depends(get_current_user)],  # solo un token ancora valido
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """Mette il token in blacklist fino alla sua scadenza; gli altri token dell'utente restano.

    Nella stessa transazione si cancellano le righe dei token già scaduti, che la firma
    respinge comunque: così la tabella contiene soltanto le revoche che servono ancora.
    """
    payload = decode_token(token)
    scadenza = datetime.fromtimestamp(payload["exp"], UTC)
    await db.execute(delete(RevokedToken).where(RevokedToken.expires_at < datetime.now(UTC)))
    db.add(RevokedToken(jti=payload["jti"], username=user.username, expires_at=scadenza))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
