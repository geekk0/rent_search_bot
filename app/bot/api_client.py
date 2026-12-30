import httpx

from app import i18n
from app.config import settings

# Every call is short now: a search runs as a background run on the backend (minutes
# long), started with one quick POST and then polled - see start_search/get_run.
_SHORT_TIMEOUT = httpx.Timeout(10.0)


def _client(timeout: httpx.Timeout) -> httpx.AsyncClient:
    # Every request names the language of the person being served, so texts the backend composes
    # (progress stage, warnings, the funnel line) come back in it.
    language = i18n.current_language.get()
    return httpx.AsyncClient(
        base_url=settings.backend_url,
        timeout=timeout,
        headers={"X-API-Key": settings.backend_api_key},
        params={"lang": language} if language else None,
    )


def _started_run(response: httpx.Response) -> dict:
    # 409 = this user already has a search running; attach to it instead of failing.
    if response.status_code == 409:
        return {"id": response.json()["detail"]["run_id"], "status": "running", "already_running": True}
    response.raise_for_status()
    return response.json()


async def start_search(payload: dict) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        return _started_run(await client.post("/api/searches", json=payload))


async def start_rerun(config_id: int, telegram_user_id: int) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        return _started_run(
            await client.post(f"/api/searches/{config_id}/rerun", json={"telegram_user_id": telegram_user_id})
        )


async def get_run(run_id: int, telegram_user_id: int) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.get(f"/api/runs/{run_id}", params={"telegram_user_id": telegram_user_id})
        response.raise_for_status()
        return response.json()


async def cancel_run(run_id: int, telegram_user_id: int) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.post(f"/api/runs/{run_id}/cancel", params={"telegram_user_id": telegram_user_id})
        response.raise_for_status()
        return response.json()


async def list_search_history(telegram_user_id: int, region: str) -> list[dict]:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.get(
            "/api/searches", params={"telegram_user_id": telegram_user_id, "region": region}
        )
        response.raise_for_status()
        return response.json()


async def get_top_listings(telegram_user_id: int, region: str, limit: int, offset: int = 0) -> list[dict]:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.get(
            "/api/listings",
            params={"telegram_user_id": telegram_user_id, "region": region, "limit": limit, "offset": offset},
        )
        response.raise_for_status()
        return response.json()


async def clear_listings(telegram_user_id: int, region: str) -> None:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.delete(
            "/api/listings", params={"telegram_user_id": telegram_user_id, "region": region}
        )
        response.raise_for_status()


async def get_map(telegram_user_id: int, region: str) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.get(
            "/api/map", params={"telegram_user_id": telegram_user_id, "region": region}
        )
        response.raise_for_status()
        return response.json()


async def check_geocode(address: str) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.get("/api/geocode/check", params={"address": address})
        response.raise_for_status()
        return response.json()


async def create_login_link(telegram_user_id: int) -> str:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.post("/api/auth/login-link", json={"telegram_user_id": telegram_user_id})
        response.raise_for_status()
        return response.json()["token"]


async def get_me(telegram_user_id: int) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.get("/api/me", params={"telegram_user_id": telegram_user_id})
        response.raise_for_status()
        return response.json()


async def set_language(telegram_user_id: int, language: str) -> dict:
    async with _client(_SHORT_TIMEOUT) as client:
        response = await client.put(
            "/api/me/language", json={"telegram_user_id": telegram_user_id, "language": language}
        )
        response.raise_for_status()
        return response.json()
