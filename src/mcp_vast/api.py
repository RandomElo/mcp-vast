"""Client HTTP minimal de l'API Vast.ai, d'après le client officiel vast-ai/vast-cli."""

import json

import httpx

BASE_URL = "https://console.vast.ai"


class VastError(Exception):
    """Erreur renvoyée à l'utilisateur, sans secret."""


class UnknownOutcome(VastError):
    """Une écriture est partie, on ne sait pas si Vast l'a appliquée."""


class VastApi:
    def __init__(self, api_key: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self._key = api_key
        self._http = httpx.AsyncClient(
            base_url=BASE_URL, timeout=30, follow_redirects=False, transport=transport
        )

    def scrub(self, text: str) -> str:
        return text.replace(self._key, "<clé>") if self._key else text

    async def _send(self, method: str, path: str, *, auth: bool, retry: bool, **kwargs) -> dict:
        headers = {}
        # La recherche d'offres est publique : la clé n'y est pas envoyée.
        if auth:
            if not self._key:
                raise VastError("Clé absente : définir VAST_API_KEY (voir le README).")
            headers["Authorization"] = f"Bearer {self._key}"
        write = not retry
        # Une écriture n'est jamais rejouée : elle pourrait créer un doublon facturé.
        for attempt in range(2 if retry else 1):
            try:
                response = await self._http.request(method, path, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                if retry and attempt == 0:
                    continue
                error = UnknownOutcome if write else VastError
                raise error(f"Vast.ai injoignable ({type(exc).__name__}).") from None
            if retry and attempt == 0 and response.status_code in (502, 503, 504):
                continue
            break
        if response.status_code >= 500 and write:
            raise UnknownOutcome(f"Vast.ai a répondu {response.status_code}.")
        if not response.is_success:
            raise VastError(
                self.scrub(f"Vast.ai a répondu {response.status_code} : {response.text[:300]}")
            )
        try:
            data = response.json()
        except ValueError:
            error = UnknownOutcome if write else VastError
            raise error("Réponse illisible de Vast.ai.") from None
        if not isinstance(data, dict):
            error = UnknownOutcome if write else VastError
            raise error("Réponse inattendue de Vast.ai.")
        if data.get("success") is False:
            raise VastError(self.scrub(f"Refus de Vast.ai : {data.get('msg') or data.get('error')}"))
        return data

    async def search(self, query: dict) -> list[dict]:
        data = await self._send("POST", "/api/v0/bundles/", auth=False, retry=True, json=query)
        offers = data.get("offers")
        if not isinstance(offers, list):
            raise VastError("Liste d'offres absente de la réponse.")
        return offers

    async def account(self) -> dict:
        return await self._send("GET", "/api/v0/users/current/", auth=True, retry=True)

    async def instances(self) -> list[dict]:
        rows: list[dict] = []
        params = {"select_filters": "{}", "order_by": json.dumps([{"col": "id", "dir": "asc"}]),
                  "limit": "25"}
        for _ in range(20):
            data = await self._send("GET", "/api/v1/instances/", auth=True, retry=True, params=params)
            page = data.get("instances")
            if not isinstance(page, list):
                raise VastError("Liste d'instances absente de la réponse.")
            rows += page
            if not data.get("next_token"):
                return rows
            params["after_token"] = str(data["next_token"])
        raise VastError("Trop de pages d'instances : liste incomplète.")

    async def instance(self, instance_id: int) -> dict:
        data = await self._send(
            "GET", f"/api/v0/instances/{int(instance_id)}/", auth=True, retry=True,
            params={"owner": "me"},
        )
        row = data.get("instances")
        if not isinstance(row, dict):
            raise VastError(f"Instance {instance_id} introuvable.")
        return row

    async def create(self, offer_id: int, payload: dict) -> dict:
        return await self._send("PUT", f"/api/v0/asks/{int(offer_id)}/", auth=True, retry=False,
                                json=payload)

    async def set_state(self, instance_id: int, state: str) -> dict:
        return await self._send("PUT", f"/api/v0/instances/{int(instance_id)}/", auth=True,
                                retry=False, json={"state": state})

    async def destroy(self, instance_id: int) -> dict:
        return await self._send("DELETE", f"/api/v0/instances/{int(instance_id)}/", auth=True,
                                retry=False, json={})
