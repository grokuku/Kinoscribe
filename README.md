> ## ⚠️ Avertissement
>
> Ce projet est **100% vibecoding** — entièrement généré par IA, sans revue humaine sérieuse du code.
> C'est un projet **expérimental** : probablement pas stable, pas forcément utilisable en l'état, et susceptible de casser de façon inattendue.
> Utilisez-le à vos risques et périls (et avec un peu de bienveillance). 🙃

# Kinoscribe

*Kino* (cinéma) + *scribe* (celui qui écrit) — traduction locale et contextualisée de sous-titres par IA.

## ✨ Features

- 🎯 **Traduction contextualisée** — Lore narratif, profils de personnages et glossaire injectés dans chaque prompt
- 👤 **Résolution de genre** — SDH + LLM pour lever les ambiguïtés (ex: EN → FR accord en genre)
- 📜 **Fenêtre glissante** — Chaque batch connaît les N lignes précédentes traduites
- 📊 **Monitoring CPS** — Détecte les sous-titres trop denses pour leur timing
- 📖 **Glossaire automatique** — Noms propres, argot et néologismes traduits de façon cohérente
- 🔌 **Provider LLM OpenAI-compatible** — OpenAI, OpenRouter, Together, ou tout serveur compatible (local inclus)
- 🐳 **Docker** — `docker compose up` et c'est parti

## 🚀 Quick Start

```bash
# Définissez votre clé API (ou une base URL OpenAI-compatible)
export OPENAI_API_KEY=sk-...            # votre clé API
# Optionnel : export OPENAI_BASE_URL=https://api.openai.com/v1
# Optionnel : export OPENAI_MODEL=gpt-4o-mini

# Vérification des prérequis (connectivité + modèle)
./setup.sh

# Lancement
docker compose up -d

# Ouvrez http://localhost:15000
```

## 📖 Workflow

1. **Créer une bibliothèque (Library)** — Pointez vers un dossier de films (local, monté ou distant SSH/SMB)
2. **Scanner la bibliothèque** — Kinoscribe détecte les films et leurs fichiers de sous-titres
3. **Lancer la traduction** — Kinoscribe, pour chaque film :
   - Analyse les SDH pour identifier les locuteurs
   - Construit les profils de personnages (genre, personnalité)
   - Génère un résumé narratif (lore)
   - Construit un glossaire film-spécifique
   - Traduit par batch avec fenêtre glissante (2 passes : draft → refine)
   - Vérifie le CPS et écrit le fichier de sortie
4. **Télécharger le résultat**

## 🏗️ Architecture

```
┌──────────────────┐     ┌──────────────────┐     ┌──────────────────────────┐
│  Frontend (Nginx)│────▶│  Backend (FastAPI)│────▶│  OpenAI-compatible API   │
│  :15000          │◀────│  :8000           │◀────│  (OpenAI/OpenRouter/…)   │
└──────────────────┘     └──────────────────┘     └──────────────────────────┘
     Volume: dist/           Volume: data/                API distante ou locale
                               │
                          SQLite (data/)
```

## ⚙️ Configuration

| Variable | Défaut | Description |
|---|---|---|
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | URL d'une API compatible OpenAI (OpenAI, OpenRouter, Together, local…) |
| `OPENAI_API_KEY` | *(vide)* | Clé API OpenAI / OpenRouter / Together |
| `OPENAI_MODEL` | `gpt-4o-mini` | Modèle principal de traduction |
| `OPENAI_REFINE_MODEL` | *(vide = même modèle)* | Modèle optionnel pour la passe d'affinage |
| `TARGET_LANG` | `fr` | Langue cible par défaut |
| `CPS_LIMIT` | `25` | Limite caractères/seconde |
| `SLIDING_WINDOW_SIZE` | `20` | Lignes de contexte glissant |
| `SECRET_KEY` | *(change-me)* | **À définir obligatoirement en production** — chiffre les mots de passe SSH et données sensibles |

> 🔐 **Production** : définissez toujours `SECRET_KEY` sur une longue chaîne aléatoire, et fournissez une vraie `OPENAI_API_KEY`.

## 🛠️ Dev (sans Docker)

```bash
# Backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload

# Frontend
cd frontend
npm install
npm run dev
```

## 🧪 Tests

```bash
cd backend
python -m pytest
```

## 📋 Roadmap

- [x] Parser SRT/VTT/ASS + écriture
- [x] SDH speaker extraction
- [x] Profilage de personnages (LLM + SDH)
- [x] Sliding window contextual translation
- [x] Glossaire automatique
- [x] Frontend React
- [x] Docker Compose
- [x] Provider OpenAI-compatible (migration depuis Ollama)
- [x] Pipelines Library → Scan → Traduction
- [x] Tests pytest (backend)
- [ ] API TMDB (cast, metadata auto)
- [ ] Cross-lingual gender analysis
- [ ] WebSocket suivi temps réel
- [ ] Radarr/Sonarr integration

## License

MIT
