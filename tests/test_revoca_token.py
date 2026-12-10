# La revoca dei token: logout, utente disattivato, ruolo cambiato dopo il login.
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update

from src.auth.deps import get_current_user
from src.auth.tokens import ALGORITHM
from src.config import settings
from src.db.models import AppUser, RevokedToken
from src.db.session import AsyncSessionLocal, engine
from src.main import app

# Un conto che non esiste: con un token valido la risposta è 404, con un token respinto è 401.
PROTETTO = (
    "/api/ai/accounts/IT60X0542811101000000999/movements?date_from=2026-01-01&date_to=2026-12-31"
)


@pytest.fixture(autouse=True)
async def utenti_puliti() -> AsyncIterator[None]:
    from scripts.seed_users import main

    await engine.dispose()
    async with engine.begin() as c:
        await c.execute(text("TRUNCATE revoked_tokens, app_users"))
    await main()  # i quattro utenti di sviluppo, attivi e con il ruolo del seed
    yield


@pytest.fixture(autouse=True)
def login_vero() -> Iterator[None]:
    """Toglie l'utente finto del conftest: qui conta proprio il token."""
    prima = dict(app.dependency_overrides)
    app.dependency_overrides.pop(get_current_user, None)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(prima)


def client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _token(c: AsyncClient, username: str) -> str:
    r = await c.post("/api/auth/login", data={"username": username, "password": "bootcamp"})
    assert r.status_code == 200, r.text
    return str(r.json()["access_token"])


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_il_logout_revoca_solo_il_token_usato() -> None:
    async with client() as c:
        primo, secondo = await _token(c, "mbianchi"), await _token(c, "mbianchi")
        assert (await c.get(PROTETTO, headers=_bearer(primo))).status_code == 404

        assert (await c.post("/api/auth/logout", headers=_bearer(primo))).status_code == 204

        respinto = await c.get(PROTETTO, headers=_bearer(primo))
        assert respinto.status_code == 401 and respinto.json()["message"] == "Token revocato"
        assert respinto.headers["WWW-Authenticate"] == "Bearer"
        # l'altro token dello stesso utente, per esempio su un altro dispositivo, resta valido
        assert (await c.get(PROTETTO, headers=_bearer(secondo))).status_code == 404


async def test_un_utente_disattivato_perde_l_accesso_anche_con_un_token_valido() -> None:
    async with client() as c:
        token = await _token(c, "mbianchi")
        async with AsyncSessionLocal() as s:
            await s.execute(
                update(AppUser).where(AppUser.username == "mbianchi").values(active=False)
            )
            await s.commit()

        respinto = await c.get(PROTETTO, headers=_bearer(token))
        assert respinto.status_code == 401
        assert respinto.json()["message"] == "Utente non più abilitato"
        # e non ne riceve uno nuovo: il login risponde come a credenziali sbagliate
        r = await c.post("/api/auth/login", data={"username": "mbianchi", "password": "bootcamp"})
        assert r.status_code == 401 and r.json()["message"] == "Credenziali non valide"


async def test_un_cambio_di_ruolo_vale_subito_e_non_alla_scadenza_del_token() -> None:
    async with client() as c:
        token = await _token(c, "grossi")  # compliance_lead: può caricare documenti
        async with AsyncSessionLocal() as s:
            await s.execute(
                update(AppUser).where(AppUser.username == "grossi").values(role="operator")
            )
            await s.commit()

        r = await c.post("/api/ai/documents/ingest", headers=_bearer(token), json={})
        # 403 e non 422: il ruolo è stato letto dal database prima ancora di guardare il corpo
        assert r.status_code == 403


async def test_un_token_senza_identificativo_e_respinto() -> None:
    adesso = datetime.now(UTC)
    senza_jti = jwt.encode(
        {
            "sub": "mbianchi",
            "role": "operator",
            "iat": adesso,
            "exp": adesso + timedelta(minutes=5),
        },
        settings.jwt_secret,
        algorithm=ALGORITHM,
    )
    async with client() as c:
        r = await c.get(PROTETTO, headers=_bearer(senza_jti))
    assert r.status_code == 401 and r.json()["message"] == "Token non valido"


async def test_il_logout_cancella_le_revoche_gia_scadute() -> None:
    async with AsyncSessionLocal() as s:
        s.add(
            RevokedToken(
                jti="vecchio",
                username="mbianchi",
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
        await s.commit()
    async with client() as c:
        token = await _token(c, "mbianchi")
        assert (await c.post("/api/auth/logout", headers=_bearer(token))).status_code == 204
    async with AsyncSessionLocal() as s:
        # resta soltanto la revoca appena fatta, che serve fino alla scadenza del suo token
        assert await s.scalar(select(func.count()).select_from(RevokedToken)) == 1
        assert await s.get(RevokedToken, "vecchio") is None
