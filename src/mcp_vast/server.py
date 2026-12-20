"""Serveur MCP Vast.ai (stdio)."""

import asyncio
import logging
from typing import Annotated

import mcp_types
from fastmcp import Context, FastMCP
from pydantic import Field

from . import config as settings
from . import safety
from .api import UnknownOutcome, VastApi, VastError

INSTRUCTIONS = (
    "Location de GPU Vast.ai : chaque instance coûte de l'argent réel. Pour créer ou démarrer, "
    "appeler d'abord l'outil sans confirm, montrer le prix à l'utilisateur et attendre son accord "
    "avant de rappeler avec confirm=true et le quote_id. Même règle pour détruire (données perdues)."
)
CONFIRM, CANCEL = "Confirmer", "Annuler"
# Les mêmes pour la recherche et pour relire l'offre choisie : on ne loue que ce qu'on montrerait.
OFFER_FILTERS = {"verified": {"eq": True}, "external": {"eq": False}, "rentable": {"eq": True},
                 "rented": {"eq": False}}

PositiveId = Annotated[int, Field(gt=0)]


def refused(reason: str, **extra) -> dict:
    return {"done": False, "refused": reason, **extra}


# À partir de cette version du protocole, le serveur ne peut plus interroger le client en cours
# d'appel : il renvoie la question, et le client rappelle l'outil avec la réponse.
INPUT_REQUIRED_PROTOCOL = "2026-07-28"


async def ask_human(ctx: Context, message: str) -> bool | None | mcp_types.InputRequiredResult:
    """True si accepté, False si refusé, None si le client ne sait pas poser la question.
    Un InputRequiredResult est à renvoyer tel quel par l'outil."""
    params = ctx.session.client_params
    if params is None or params.capabilities.elicitation is None:
        return None
    try:
        if str(ctx.request_context.protocol_version) < INPUT_REQUIRED_PROTOCOL:
            answer = await ctx.elicit(message, [CONFIRM, CANCEL])
            return answer.action == "accept" and answer.data == CONFIRM
        if ctx.input_responses is None:
            schema = {"type": "object", "required": ["value"], "properties": {
                "value": {"type": "string", "enum": [CONFIRM, CANCEL]}}}
            question = mcp_types.ElicitRequestFormParams(message=message, requested_schema=schema)
            return mcp_types.InputRequiredResult(
                input_requests={"confirm": mcp_types.ElicitRequest(params=question)}
            )
        answer = ctx.input_responses["confirm"]
        return answer.action == "accept" and (answer.content or {}).get("value") == CONFIRM
    except Exception:
        logging.getLogger(__name__).warning("Confirmation impossible", exc_info=True)
        return False


def build_server(config: settings.Config, api: VastApi | None = None,
                 quotes: safety.Quotes | None = None) -> FastMCP:
    api = api or VastApi(config.api_key)
    quotes = quotes or safety.Quotes()
    # Deux confirmations simultanées ne doivent pas passer le contrôle du compte en même temps.
    spend_lock = asyncio.Lock()
    mcp = FastMCP("vast", instructions=INSTRUCTIONS)

    async def fetch_offer(offer_id: int, disk_gb: int) -> dict:
        offers = await api.search({
            **OFFER_FILTERS, "ask_contract_id": {"eq": offer_id}, "type": "on-demand",
            "allocated_storage": disk_gb,
        })
        for offer in offers:
            if offer.get("ask_contract_id") == offer_id:
                return offer
        raise VastError(f"Offre {offer_id} introuvable ou déjà louée.")

    def rejection(answer: bool | None) -> str | None:
        if answer is None:
            return ("Ce client MCP ne permet pas de demander la confirmation à l'utilisateur : "
                    "action impossible depuis ici, passer par la console Vast.ai.")
        return None if answer else "L'utilisateur n'a pas confirmé."

    @mcp.tool(name="chercher-offres")
    async def search_offers(
        gpu_name: str | None = None,
        num_gpus: Annotated[int, Field(ge=1, le=16)] = 1,
        max_dph: Annotated[float, Field(gt=0)] | None = None,
        disk_gb: Annotated[int, Field(ge=1, le=2000)] = 20,
        limit: Annotated[int, Field(ge=1, le=20)] = 10,
    ) -> dict:
        """Cherche des GPU à louer (à la demande), du moins cher au plus cher. Sans clé, sans frais.
        gpu_name comme chez Vast, par exemple "RTX 4090". Prix en $/h, disque de disk_gb inclus."""
        query = {
            **OFFER_FILTERS, "num_gpus": {"eq": num_gpus}, "type": "on-demand",
            "order": [["dph_total", "asc"]], "limit": limit, "allocated_storage": disk_gb,
        }
        if gpu_name:
            query["gpu_name"] = {"eq": gpu_name.replace("_", " ")}
        if max_dph:
            query["dph_total"] = {"lte": max_dph}
        offers = []
        for offer in await api.search(query):
            row = safety.pick(offer, safety.OFFER_FIELDS)
            row["over_ceiling"] = safety.offer_blocker(offer, config) is not None
            offers.append(row)
        return {"offers": offers, "max_dph": config.max_dph}

    @mcp.tool(name="voir-compte")
    async def show_account() -> dict:
        """Solde du compte Vast.ai et plafonds de dépense réglés sur ce serveur."""
        limits = {
            "spending_enabled": config.spend_blocker() is None,
            "spending_blocker": config.spend_blocker(),
            "max_dph": config.max_dph, "max_total_dph": config.max_total_dph,
            "max_instances": config.max_instances, "max_disk_gb": config.max_disk_gb,
        }
        try:
            account = await api.account()
        except VastError as exc:
            return {"account": None, "error": str(exc), "limits": limits}
        return {"account": safety.pick(account, ("balance", "credit", "can_pay")), "limits": limits}

    @mcp.tool(name="lister-instances")
    async def list_instances() -> dict:
        """Liste les instances du compte, arrêtées comprises."""
        rows = await api.instances()
        return {"instances": [safety.pick(row, safety.INSTANCE_FIELDS) for row in rows]}

    @mcp.tool(name="voir-instance")
    async def show_instance(instance_id: PositiveId) -> dict:
        """Détail d'une instance."""
        return {"instance": safety.pick(await api.instance(instance_id), safety.INSTANCE_FIELDS)}

    @mcp.tool(name="creer-instance")
    async def create_instance(
        ctx: Context,
        offer_id: PositiveId,
        image: Annotated[str, Field(min_length=1, max_length=200)],
        disk_gb: Annotated[int, Field(ge=1)] = 20,
        confirm: bool = False,
        quote_id: str | None = None,
    ) -> dict:
        """Loue une instance (DÉPENSE RÉELLE). Sans confirm : renvoie un devis (prix horaire et
        quote_id, valable 2 minutes) sans rien créer. Avec confirm=true et ce quote_id, après accord
        de l'utilisateur : crée l'instance. image est une image Docker."""
        if blocker := config.spend_blocker():
            return refused(blocker)
        if disk_gb > config.max_disk_gb:
            return refused(f"Disque limité à {config.max_disk_gb} Go (VAST_MAX_DISK_GB).")
        async with spend_lock:
            offer = await fetch_offer(offer_id, disk_gb)
            if blocker := safety.offer_blocker(offer, config):
                return refused(blocker)
            dph = safety.price(offer["dph_total"])
            if blocker := safety.account_blocker(await api.instances(), dph, config):
                return refused(blocker)

            action = ("create", offer_id, image, disk_gb)
            quote = quotes.get(quote_id, action) if confirm else None
            if quote is None or dph > quote.dph:
                quotes.drop(quote_id)
                return {
                    "done": False,
                    "quote_id": quotes.issue(action, dph),
                    "dph_total": dph,
                    "offer": safety.pick(offer, safety.OFFER_FIELDS),
                    "warning": (f"Coûtera {dph:.4f} $/h. Le disque reste facturé à l'arrêt, "
                                "jusqu'à la destruction. Bande passante en plus."),
                }
            summary = (f"Louer {offer.get('gpu_name')} à {dph:.4f} $/h "
                       f"(offre {offer_id}, image {image}, disque {disk_gb} Go) ?")
            answer = await ask_human(ctx, summary)
            if isinstance(answer, mcp_types.InputRequiredResult):
                return answer
            quotes.drop(quote_id)
            if blocker := rejection(answer):
                return refused(blocker)

            # Le prix a pu bouger pendant que l'utilisateur lisait la question.
            offer = await fetch_offer(offer_id, disk_gb)
            if blocker := safety.offer_blocker(offer, config):
                return refused(blocker)
            if safety.price(offer["dph_total"]) > quote.dph:
                return refused("Le prix a augmenté depuis le devis : en demander un nouveau.")

            label = f"mcp-{quote_id}"
            payload = {"client_id": "me", "image": image, "disk": disk_gb, "price": None,
                       "label": label, "runtype": "ssh_proxy", "env": {}}
            try:
                result = await api.create(offer_id, payload)
            except UnknownOutcome as exc:
                return await after_unknown_create(str(exc), label)

            instance_id = result.get("new_contract")
            if not isinstance(instance_id, int):
                return await after_unknown_create("Identifiant absent de la réponse.", label)
            return await check_created(instance_id, dph)

    async def after_unknown_create(reason: str, label: str) -> dict:
        try:
            found = [safety.pick(row, safety.INSTANCE_FIELDS)
                     for row in await api.instances() if row.get("label") == label]
        except VastError:
            found = None
        return {
            "done": None,
            "unknown": f"{reason} Résultat inconnu : ne pas recommencer sans vérifier.",
            "label": label,
            "instances_found": found,
            "next": "Vérifier avec lister-instances et la console Vast.ai.",
        }

    async def check_created(instance_id: int, quoted: float) -> dict:
        try:
            real = safety.price((await api.instance(instance_id)).get("dph_total"))
        except VastError:
            real = None
        blocker = None
        if real is not None and real > config.max_dph:
            blocker = f"Prix réel {real:.4f} $/h au-dessus du plafond"
        elif real is not None and real > quoted:
            try:
                blocker = safety.account_blocker(await api.instances(), real, config, instance_id)
            except VastError:
                blocker = None
        if blocker:
            try:
                await api.destroy(instance_id)
            except VastError as exc:
                return {"done": True, "instance_id": instance_id, "dph_total": real,
                        "alert": f"{blocker} et destruction échouée : {exc} "
                                 "Détruire l'instance à la main."}
            return refused(f"{blocker} : instance détruite.")
        return {"done": True, "instance_id": instance_id, "dph_total": real or quoted,
                "reminder": "Facturée jusqu'à destruction (detruire-instance)."}

    @mcp.tool(name="demarrer-instance")
    async def start_instance(ctx: Context, instance_id: PositiveId, confirm: bool = False,
                             quote_id: str | None = None) -> dict:
        """Redémarre une instance arrêtée (DÉPENSE RÉELLE). Sans confirm : renvoie le prix et un
        quote_id. Avec confirm=true et ce quote_id, après accord de l'utilisateur : démarre."""
        if blocker := config.spend_blocker():
            return refused(blocker)
        async with spend_lock:
            row = await api.instance(instance_id)
            dph = safety.instance_price(row)
            # Sans le prix du GPU seul, le total d'une instance arrêtée peut ne compter que le disque.
            if not dph or safety.price(row.get("dph_base")) is None:
                return refused("Prix horaire de l'instance absent ou invalide.")
            if row.get("is_bid"):
                return refused("Instance interruptible (enchère) : non gérée.")
            if dph > config.max_dph:
                return refused(f"{dph:.4f} $/h dépasse le plafond de {config.max_dph:g} $/h.")
            rows = await api.instances()
            if blocker := safety.account_blocker(rows, dph, config, existing_id=instance_id):
                return refused(blocker)

            action = ("start", instance_id)
            quote = quotes.get(quote_id, action) if confirm else None
            if quote is None or dph > quote.dph:
                quotes.drop(quote_id)
                return {"done": False, "quote_id": quotes.issue(action, dph), "dph_total": dph,
                        "warning": f"Coûtera {dph:.4f} $/h tant qu'elle tourne."}
            answer = await ask_human(ctx, f"Démarrer l'instance {instance_id} à {dph:.4f} $/h ?")
            if isinstance(answer, mcp_types.InputRequiredResult):
                return answer
            quotes.drop(quote_id)
            if blocker := rejection(answer):
                return refused(blocker)
            latest = safety.instance_price(await api.instance(instance_id))
            if not latest or latest > quote.dph:
                return refused("Le prix a changé depuis le devis : en demander un nouveau.")
            try:
                await api.set_state(instance_id, "running")
            except UnknownOutcome as exc:
                return {"done": None, "unknown": f"{exc} Vérifier avec voir-instance."}
            return {"done": True, "instance_id": instance_id, "dph_total": latest}

    @mcp.tool(name="arreter-instance")
    async def stop_instance(instance_id: PositiveId) -> dict:
        """Arrête une instance. Ne coûte rien, mais le disque reste facturé jusqu'à destruction."""
        try:
            await api.set_state(instance_id, "stopped")
        except UnknownOutcome as exc:
            return {"done": None, "unknown": f"{exc} Vérifier avec voir-instance."}
        return {"done": True, "instance_id": instance_id,
                "warning": "Le disque reste facturé tant que l'instance n'est pas détruite."}

    @mcp.tool(name="detruire-instance")
    async def destroy_instance(ctx: Context, instance_id: PositiveId,
                               confirm: bool = False) -> dict:
        """Détruit une instance et ses données, sans retour possible. Sans confirm : montre
        l'instance visée. Avec confirm=true, après accord de l'utilisateur : la détruit."""
        if not confirm:
            row = safety.pick(await api.instance(instance_id), safety.INSTANCE_FIELDS)
            return {"done": False, "instance": row,
                    "warning": "Destruction définitive, données perdues. Rappeler avec confirm=true."}
        answer = await ask_human(ctx, f"Détruire l'instance {instance_id} et ses données ?")
        if isinstance(answer, mcp_types.InputRequiredResult):
            return answer
        if blocker := rejection(answer):
            return refused(blocker)
        try:
            await api.destroy(instance_id)
        except UnknownOutcome as exc:
            return {"done": None, "unknown": f"{exc} Vérifier avec lister-instances."}
        return {"done": True, "instance_id": instance_id}

    return mcp


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings.load_env_file()
    build_server(settings.from_env()).run(show_banner=False)


if __name__ == "__main__":
    main()
