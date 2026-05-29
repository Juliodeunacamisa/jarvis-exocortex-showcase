---
type: skill-request-template
version: "1.0"
usage: >
  JARVIS remplit ce template via vault_create() quand il identifie une lacune
  de capacité. the Operator valide, puis Claude Code implémente. Le développeur
  enregistre le SHA-256 dans skill_hashes.json avant de redémarrer le container.
---

# Proposition de Nouvelle Skill — {TITRE_COURT}

**Date :** {DATE_ISO_8601}
**Demande originale de the Operator :** "{TEXTE_EXACT_DE_LA_DEMANDE}"
**Raison de l'échec :** {POURQUOI_LES_OUTILS_ACTUELS_SONT_INSUFFISANTS}

---

## Capability Gap

{DESCRIPTION_DU_MANQUE_EN_2_3_PHRASES. Expliquer ce qui a été tenté et pourquoi
les outils existants (web_search, web_browse, deep_research, vault_tools, etc.)
ne peuvent pas satisfaire la demande.}

---

## Skill Proposée

**Nom de fichier :** `{nom_skill}.py`
**Fonction principale :** `async def {nom_function}({params}) -> dict`
**Description :** {CE_QUE_LA_FONCTION_FAIT, ses entrées, ses sorties attendues}

### Exemple d'implémentation (pseudo-code indicatif)

```python
# NE PAS EXÉCUTER — exemple indicatif pour guider Claude Code

async def {nom_function}({params}) -> dict:
    """Description courte."""
    # 1. {étape_1}
    # 2. {étape_2}
    # 3. {étape_3}
    return {
        "result": ...,
        "error": None,  # ou message d'erreur str
    }
```

---

## Dépendances Requises

| Type | Valeur |
|------|--------|
| Package Python | `{package_name}=={version}` (ou "aucun") |
| Service Docker requis | {aucun / nom du service existant / nouveau service à ajouter} |
| Réseau Docker | {middleware / webaccess / backend / aucun} |
| Action level attendu | {GREEN / YELLOW / ORANGE} |

---

## Cas d'Usage Attendus

1. the Operator dit : "{exemple_message_1}"
2. the Operator dit : "{exemple_message_2}"
3. the Operator dit : "{exemple_message_3}" *(optionnel)*

---

## Risques et Considérations de Sécurité

| Risque | Mitigation |
|--------|-----------|
| {risque_1} | {mitigation_1} |
| {risque_2} | {mitigation_2} |

---

## Checklist d'Implémentation pour Claude Code

### Fichiers à créer / modifier

- [ ] **Créer** `openclaw-integration/skills/{nom_skill}.py`
  - Suivre le pattern de `skills/web_search.py` (imports locaux dans les fonctions, return dict avec `error` key)
  - Ajouter docstring avec Args et Returns documentés
  - Logger avec `logging.getLogger("openclaw.skills.{nom_skill}")`

- [ ] **Modifier** `config/skill_hashes.json`
  - Calculer le hash : `shasum -a 256 skills/{nom_skill}.py`
  - Ajouter `"{nom_skill}.py": "{sha256}"` dans le JSON
  - Mettre à jour `_last_verified` avec la date du jour ISO 8601

- [ ] **Modifier** `config/system_prompt.md`
  - Ajouter `{nom_function}({params})` dans la section appropriée
  - Décrire les arguments, la sortie et quand l'utiliser

- [ ] **Modifier** `security-proxy/llm_router.py` *(si nécessaire)*
  - Ajouter des keywords de routing dans `_TIER3_KEYWORDS` si la skill est complexe

### Commandes de vérification

```bash
# 1. Calculer le hash (depuis le dossier openclaw-integration)
shasum -a 256 skills/{nom_skill}.py

# 2. Vérifier que le hash correspond à skill_hashes.json
python3 -c "
import json
with open('config/skill_hashes.json') as f:
    h = json.load(f)
print('Hash enregistré :', h.get('{nom_skill}.py', 'NON TROUVÉ'))
"

# 3. Redémarrer le container OpenClaw pour recharger les skills
docker compose restart openclaw

# 4. Vérifier dans les logs que la skill est chargée
docker compose logs openclaw --tail=20 | grep -i "{nom_skill}"

# 5. Test d'intégration (adapter selon la skill)
# {COMMANDE_DE_TEST_SPÉCIFIQUE}
```

---

## Notes additionnelles

{TOUT_CONTEXTE_SUPPLÉMENTAIRE_UTILE. Laisser vide si aucun.}
