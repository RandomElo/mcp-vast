import asyncio

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

from mcp_vast import config as settings
from mcp_vast.api import VastApi
from mcp_vast.safety import Quotes
from mcp_vast.server import build_server

FAKE_KEY = "fake-key-for-tests"
OFFER = {"ask_contract_id": 7, "gpu_name": "RTX 4090", "num_gpus": 1, "dph_total": 0.30,
         "inet_up_cost": 0.01, "inet_down_cost": 0.01, "rentable": True, "rented": False}


class FakeVast:
    """API simulée : aucune requête ne sort de la machine."""

    def __init__(self):
        self.offer = dict(OFFER)
        self.instances: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.fail: dict[str, object] = {}
        self.created_dph = None

    def writes(self) -> list[httpx.Request]:
        return [r for r in self.requests
                if r.method in ("PUT", "DELETE") and r.url.path != "/api/v0/bundles/"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method, path = request.method, request.url.path
        failure = self.fail.get(f"{method} {path}")
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        if path == "/api/v0/bundles/":
            return httpx.Response(200, json={"offers": [self.offer] if self.offer else []})
        if path == "/api/v0/users/current/":
            return httpx.Response(200, json={"balance": 0, "credit": 0, "email": "x@example.org",
                                             "api_key": FAKE_KEY})
        if path == "/api/v1/instances/":
            return httpx.Response(200, json={"instances": self.instances})
        if method == "GET":
            wanted = int(path.rstrip("/").split("/")[-1])
            row = next((r for r in self.instances if r["id"] == wanted), None)
            return httpx.Response(200, json={"instances": row})
        if path.startswith("/api/v0/asks/"):
            self.instances.append({"id": 99, "dph_total": self.created_dph or self.offer["dph_total"],
                                   "jupyter_token": "t", "extra_env": [["A", "B"]]})
            return httpx.Response(200, json={"success": True, "new_contract": 99})
        return httpx.Response(200, json={"success": True})


@pytest.fixture
def vast():
    return FakeVast()


@pytest.fixture(params=["legacy", "auto"])
def call(vast, request):
    """Appelle un outil à travers le protocole MCP. answer : réponse de l'utilisateur au dialogue."""
    env = {"VAST_API_KEY": FAKE_KEY, "VAST_ALLOW_SPEND": "1"}
    state = {"quotes": Quotes()}

    def run(*calls, answer="Confirmer", env_extra=None, on_ask=None):
        config = settings.from_env(env | (env_extra or {}))
        api = VastApi(config.api_key, transport=httpx.MockTransport(vast.handle))
        server = build_server(config, api, state["quotes"])

        async def elicit(message, response_type, params, context):
            if on_ask:
                on_ask()
            if answer is None:
                return ElicitResult(action="decline")
            return {"value": answer}

        async def go():
            kwargs = {"mode": request.param}
            kwargs |= {} if answer == "unsupported" else {"elicitation_handler": elicit}
            results = []
            async with Client(server, **kwargs) as client:
                for name, args in calls:
                    args = args(results) if callable(args) else args
                    results.append((await client.call_tool(name, args)).data)
            return results[-1]

        return asyncio.run(go())

    run.quotes = state
    return run
