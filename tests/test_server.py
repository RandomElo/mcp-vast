import json

import httpx
import pytest

from mcp_vast import config as settings
from mcp_vast.safety import Quotes

from conftest import FAKE_KEY

ARGS = {"offer_id": 7, "image": "ubuntu:22.04"}
PREVIEW = ("creer-instance", ARGS)
CONFIRM = ("creer-instance",
           lambda results: ARGS | {"confirm": True, "quote_id": results[0]["quote_id"]})
STOPPED = {"id": 5, "dph_total": 0.30, "dph_base": 0.29, "storage_total_cost": 0.01, "actual_status": "exited"}


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "0", "abc", "11"])
def test_invalid_ceiling_disables_spending(bad):
    config = settings.from_env({"VAST_ALLOW_SPEND": "1", "VAST_MAX_DPH": bad})
    assert "VAST_MAX_DPH" in config.spend_blocker()


def test_defaults_refuse_spending_and_hide_key():
    config = settings.from_env({"VAST_API_KEY": FAKE_KEY})
    assert config.spend_blocker()
    assert FAKE_KEY not in repr(config)


def test_env_file_never_overrides_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("VAST_MAX_DPH", "0.2")
    monkeypatch.delenv("VAST_MAX_DISK_GB", raising=False)
    path = tmp_path / ".env"
    path.write_text("VAST_MAX_DPH=9\nVAST_MAX_DISK_GB='30'\nOTHER=1\n")
    settings.load_env_file(path)
    config = settings.from_env()
    assert (config.max_dph, config.max_disk_gb) == (0.2, 30)


def test_search_works_without_key(call, vast):
    result = call(("chercher-offres", {"gpu_name": "RTX_4090", "disk_gb": 40}),
                  env_extra={"VAST_API_KEY": ""})
    query = json.loads(vast.requests[0].content)
    assert query["type"] == "on-demand" and query["allocated_storage"] == 40
    assert query["gpu_name"] == {"eq": "RTX 4090"}
    assert "authorization" not in vast.requests[0].headers
    assert result["offers"][0]["over_ceiling"] is False


def test_account_is_filtered(call):
    result = call(("voir-compte", {}))
    assert result["account"] == {"balance": 0, "credit": 0}
    assert FAKE_KEY not in json.dumps(result)


def test_missing_key_is_explicit(call, vast):
    result = call(("voir-compte", {}), env_extra={"VAST_API_KEY": "change-me"})
    assert "VAST_API_KEY" in result["error"] and not vast.requests


def test_instances_hide_secrets(call, vast):
    vast.instances = [STOPPED | {"jupyter_token": "t", "ssh_key": "k", "extra_env": []}]
    assert set(call(("lister-instances", {}))["instances"][0]) == {
        "id", "dph_total", "storage_total_cost", "actual_status"}


def test_preview_creates_nothing(call, vast):
    result = call(PREVIEW)
    assert result["dph_total"] == 0.30 and result["quote_id"] and not vast.writes()


def test_create_after_preview_and_approval(call, vast):
    result = call(PREVIEW, CONFIRM)
    assert result["done"] is True and result["instance_id"] == 99
    [put] = vast.writes()
    body = json.loads(put.content)
    assert put.url.path == "/api/v0/asks/7/" and body["price"] is None
    assert body["label"].startswith("mcp-") and put.headers["authorization"].endswith(FAKE_KEY)


@pytest.mark.parametrize("answer", ["Annuler", None, "unsupported"])
def test_no_creation_without_human_approval(call, vast, answer):
    result = call(PREVIEW, CONFIRM, answer=answer)
    assert result["done"] is False and "refused" in result and not vast.writes()


def test_confirm_without_quote_only_previews(call, vast):
    result = call(("creer-instance", ARGS | {"confirm": True, "quote_id": "invented"}))
    assert result["done"] is False and result["quote_id"] and not vast.writes()


def test_quote_bound_to_parameters(call, vast):
    result = call(PREVIEW, ("creer-instance", lambda r: ARGS | {
        "image": "other", "confirm": True, "quote_id": r[0]["quote_id"]}))
    assert result["done"] is False and not vast.writes()


def test_quote_expires(call, vast):
    now = [0.0]
    call.quotes["quotes"] = Quotes(clock=lambda: now[0])

    def later(results):
        now[0] = 121
        return CONFIRM[1](results)

    assert call(PREVIEW, ("creer-instance", later))["done"] is False and not vast.writes()


def test_price_rise_after_quote(call, vast):
    def raised(results):
        vast.offer["dph_total"] = 0.31
        return CONFIRM[1](results)

    result = call(PREVIEW, ("creer-instance", raised))
    assert result["done"] is False and result["dph_total"] == 0.31 and not vast.writes()


def test_price_rise_during_dialog(call, vast):
    result = call(PREVIEW, CONFIRM, on_ask=lambda: vast.offer.update(dph_total=0.31))
    assert result["done"] is False and not vast.writes()


@pytest.mark.parametrize("change", [
    {"dph_total": 0.51}, {"dph_total": None}, {"dph_total": -1}, {"rented": True},
    {"rentable": None}, {"inet_up_cost": None}, {"inet_down_cost": 1.0},
])
def test_bad_offer_refused(call, vast, change):
    vast.offer.update(change)
    assert "refused" in call(PREVIEW) and not vast.writes()


@pytest.mark.parametrize("env", [
    {"VAST_ALLOW_SPEND": "0"}, {"VAST_MAX_DPH": "0.2"}, {"VAST_MAX_TOTAL_DPH": "0.2"},
    {"VAST_MAX_DISK_GB": "10"},
])
def test_limits_refuse(call, vast, env):
    assert "refused" in call(PREVIEW, env_extra=env) and not vast.writes()


def test_stopped_instance_counts(call, vast):
    vast.instances = [dict(STOPPED)]
    assert "VAST_MAX_INSTANCES" in call(PREVIEW)["refused"]
    assert "Total" in call(PREVIEW, env_extra={"VAST_MAX_INSTANCES": "3"})["refused"]


def test_unreadable_instance_list_blocks(call, vast):
    vast.fail["GET /api/v1/instances/"] = httpx.Response(500)
    with pytest.raises(Exception, match="500"):
        call(PREVIEW)
    assert not vast.writes()


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("x"), httpx.Response(503)])
def test_uncertain_creation_is_never_retried(call, vast, failure):
    vast.fail["PUT /api/v0/asks/7/"] = failure
    result = call(PREVIEW, CONFIRM)
    assert result["done"] is None and result["label"].startswith("mcp-")
    assert len(vast.writes()) == 1


def test_price_above_ceiling_after_creation_destroys(call, vast):
    vast.created_dph = 0.9
    result = call(PREVIEW, CONFIRM)
    assert "détruite" in result["refused"]
    assert [r.method for r in vast.writes()] == ["PUT", "DELETE"]


def test_redirect_is_not_followed_and_error_is_scrubbed(call, vast):
    vast.fail["GET /api/v1/instances/"] = httpx.Response(
        301, headers={"location": "https://evil.example/"}, text=f"moved {FAKE_KEY}")
    with pytest.raises(Exception) as caught:
        call(("lister-instances", {}))
    assert len(vast.requests) == 1 and FAKE_KEY not in str(caught.value)


def test_read_retries_on_503_but_not_429(call, vast):
    for status, expected in ((503, 2), (429, 1)):
        vast.requests.clear()
        vast.fail["GET /api/v1/instances/"] = httpx.Response(status)
        with pytest.raises(Exception):
            call(("lister-instances", {}))
        assert len(vast.requests) == expected


START = ("demarrer-instance", {"instance_id": 5})
START_CONFIRM = ("demarrer-instance", lambda r: {
    "instance_id": 5, "confirm": True, "quote_id": r[0]["quote_id"]})


def test_start_needs_approval(call, vast):
    vast.instances = [dict(STOPPED)]
    assert call(START)["quote_id"] and not vast.writes()
    assert "refused" in call(START, START_CONFIRM, answer="Annuler") and not vast.writes()
    assert "refused" in call(START, env_extra={"VAST_ALLOW_SPEND": "0"})
    assert "refused" in call(START, env_extra={"VAST_MAX_DPH": "0.2"})
    assert call(START, START_CONFIRM)["done"] is True
    assert json.loads(vast.writes()[0].content) == {"state": "running"}


def test_stop_warns_about_storage(call, vast):
    result = call(("arreter-instance", {"instance_id": 5}))
    assert "facturé" in result["warning"]
    assert json.loads(vast.writes()[0].content) == {"state": "stopped"}


def test_destroy_needs_confirm_and_ignores_kill_switch(call, vast):
    vast.instances = [dict(STOPPED)]
    off = {"VAST_ALLOW_SPEND": "0"}
    assert call(("detruire-instance", {"instance_id": 5}), env_extra=off)["done"] is False
    args = ("detruire-instance", {"instance_id": 5, "confirm": True})
    assert call(args, answer="Annuler", env_extra=off)["done"] is False and not vast.writes()
    assert call(args, answer="unsupported", env_extra=off)["done"] is False and not vast.writes()
    assert call(args, env_extra=off)["done"] is True
    assert vast.writes()[0].method == "DELETE"


def test_total_ceiling_checked_after_creation(call, vast):
    vast.created_dph = 0.40
    result = call(PREVIEW, CONFIRM, env_extra={"VAST_MAX_TOTAL_DPH": "0.35"})
    assert "détruite" in result["refused"]


def test_start_needs_gpu_price(call, vast):
    vast.instances = [{"id": 5, "dph_total": 0.01}]
    assert "refused" in call(START) and not vast.writes()
