#!/bin/bash
# ─── Kinoscribe — Prerequisites Check ────────────────────────
# Vérifie que l'API OpenAI-compatible est configurée (clé + base URL).
# ──────────────────────────────────────────────────────────────

set -e

BASE_URL="${OPENAI_BASE_URL:-https://api.openai.com/v1}"
API_KEY="${OPENAI_API_KEY:-}"
MODEL="${OPENAI_MODEL:-gpt-4o-mini}"

echo "🎬 Kinoscribe — Prerequisites Check"
echo ""

if [ -z "$API_KEY" ]; then
    echo "⚠️  OPENAI_API_KEY n'est pas définie."
    echo "   Définissez-la avant de lancer:  export OPENAI_API_KEY=sk-..."
    echo "   (ou pointez OPENAI_BASE_URL vers une API locale sans clé)"
    echo ""
fi

# Check API connectivity (list models endpoint)
echo "⏳ Vérification de l'API OpenAI-compatible à $BASE_URL ..."
if curl -sf --max-time 8 -H "Authorization: Bearer $API_KEY" "$BASE_URL/models" > /dev/null 2>&1; then
    echo "✅ API $BASE_URL est joignable"
else
    echo "⚠️  Impossible de joindre l'API à $BASE_URL (ou clé invalide)."
    echo "   Vérifiez OPENAI_BASE_URL et OPENAI_API_KEY."
    echo "   OPENAI_BASE_URL=$BASE_URL"
    echo "   OPENAI_API_KEY=${API_KEY:+<définie>}${API_KEY:-<vide>}"
fi

echo "⏳ Modèle cible: '$MODEL'"
echo "   (le modèle doit être disponible côté fournisseur; sinon ajustez OPENAI_MODEL)"
echo ""

echo "🚀 Prêt ! Lancez avec:  docker compose up -d"
echo "   Puis ouvrez: http://localhost:15000"
