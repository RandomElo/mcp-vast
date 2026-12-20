# mcp-vast

Serveur MCP (Python, FastMCP) pour louer des GPU sur [Vast.ai](https://vast.ai) depuis un assistant compatible MCP. Projet non officiel, sans lien avec Vast.ai.

Chaque instance coûte de l'argent réel. Le serveur est conçu pour qu'aucune dépense ne parte par accident, mais il n'a été testé qu'avec une API simulée et des appels sans clé : aucune instance réelle n'a encore été louée avec. Gardez un solde Vast.ai faible, c'est la seule limite que ni ce code ni l'assistant ne peuvent dépasser (désactivez la recharge automatique).

## Outils

| Outil | Effet | Clé | Confirmation |
|---|---|---|---|
| `chercher-offres` | offres à la demande, du moins cher au plus cher | non | |
| `voir-compte` | solde et plafonds réglés | oui pour le solde | |
| `lister-instances`, `voir-instance` | état des instances | oui | |
| `creer-instance` | loue une instance | oui | devis puis accord |
| `demarrer-instance` | redémarre une instance arrêtée | oui | devis puis accord |
| `arreter-instance` | arrête (le disque reste facturé) | oui | |
| `detruire-instance` | supprime l'instance et ses données | oui | `confirm=true` puis accord |

## Garde-fous

- Création et démarrage refusés tant que `VAST_ALLOW_SPEND` ne vaut pas `1`.
- Un premier appel renvoie un devis (prix par heure, `quote_id` valable 2 minutes, à usage unique) sans rien dépenser.
- Le second appel (`confirm=true`) pose la question à l'utilisateur par un dialogue MCP (elicitation). `confirm` seul ne suffit pas : un client sans dialogue ne peut ni créer, ni démarrer, ni détruire (passer par la console Vast.ai).
- Le prix est relu chez Vast avant l'envoi ; toute hausse depuis le devis annule.
- Plafonds par instance, pour tout le compte (instances arrêtées comprises), sur le nombre d'instances, la taille du disque et le coût du Go transféré.
- Uniquement à la demande, jamais aux enchères. Une écriture n'est jamais rejouée.
- Clés SSH, jetons et variables d'environnement des instances ne sont jamais renvoyés.

La bande passante est facturée en plus du prix horaire.

## Installation

```bash
git clone https://github.com/RandomElo/mcp-vast.git
cd mcp-vast
python3 -m venv .venv
.venv/bin/pip install -e .
cp .env.example .env
chmod 600 .env
```

Branchement à Claude Code, à lancer depuis le dossier du projet qui doit s'en servir :

```bash
claude mcp add vast --scope local -- /chemin/vers/mcp-vast/.venv/bin/mcp-vast
```

Ajoutez aussi `mcp__vast__creer-instance`, `mcp__vast__demarrer-instance` et `mcp__vast__detruire-instance` à `permissions.ask` dans vos réglages Claude Code, et ne les autorisez jamais d'office.

## Clé API

1. Créer un compte sur Vast.ai.
2. Ouvrir <https://cloud.vast.ai/manage-keys/>, section « API Keys », bouton « +New ».
3. Restreindre les droits à `user_read`, `instance_read` et `instance_write` (pas de facturation).
4. Copier la clé (affichée une seule fois) dans `.env`, à la ligne `VAST_API_KEY=`, à la place de `change-me`. Ne la collez ni dans une conversation ni dans une commande.
5. Redémarrer le serveur (nouvelle session de l'assistant).

Le droit `instance_write` suffit à dépenser le crédit du compte.

## Réglages

Lus au démarrage, depuis l'environnement ou le fichier `.env` (l'environnement prime).

| Variable | Défaut | Rôle |
|---|---|---|
| `VAST_API_KEY` | | clé API |
| `VAST_ALLOW_SPEND` | `0` | `1` pour autoriser création et démarrage |
| `VAST_MAX_DPH` | `0.50` | plafond $/h par instance |
| `VAST_MAX_TOTAL_DPH` | `0.50` | plafond $/h pour tout le compte |
| `VAST_MAX_INSTANCES` | `1` | nombre d'instances |
| `VAST_MAX_DISK_GB` | `50` | disque maximal |
| `VAST_MAX_GB_TRANSFER_COST` | `0.05` | coût maximal du Go transféré |

## Tests

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

Aucun test ne contacte Vast.ai.
