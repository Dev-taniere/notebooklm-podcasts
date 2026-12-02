#!/usr/bin/env bash
# Crée un podcast NotebookLM pour N'IMPORTE QUEL sujet, puis S'ARRÊTE avant la publication.
# Pipeline : génère l'aperçu audio -> attend -> télécharge hors du dépôt -> transcrit.
# Rien n'est écrit dans le flux, l'archive ou git. L'épisode retenu se compare à ses
# sources, puis se publie par une commande à part :
#   controle.py publier <ID>              (aperçu, n'écrit rien)
#   controle.py publier <ID> --confirme   (pour vrai : flux, RSS, push, archive)
#
# Usage :
#   nouveau-podcast.sh --notebook <NOTEBOOK_ID> --feed <slug> --desc "<consigne>" \
#        [--format deep-dive|brief|critique|debate] [--length short|default|long] \
#        [--title "<titre affiché dans le flux>"] [--source <SOURCE_ID>]...
#   nouveau-podcast.sh --notebook <NOTEBOOK_ID> --feed <slug> --artifact <ID>   (audio déjà lancé)
#        [--essai]   pour un essai : jamais publiable
#
# --source (répétable) limite la génération à ces sources : utile pour un notebook de 100+ sources.
#
# Flux (slug) disponibles : voir feeds.json (audiovisuel, daily-musique, daily-tech, apprentissage).
# Le slug doit exister dans feeds.json. Pour un nouveau flux, l'ajouter d'abord (voir SKILL.md).
set -euo pipefail
export PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; cd "$REPO"
NLM="$(command -v notebooklm || echo "$HOME/.local/bin/notebooklm")"

FORMAT="deep-dive"; LENGTH="long"; TITLE=""; NB=""; SLUG=""; DESC=""; WANT_ID=""; ESSAI=(); SRC_ARGS=(); SRC_CTRL=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --notebook) NB="$2"; shift 2;;
    --feed) SLUG="$2"; shift 2;;
    --desc) DESC="$2"; shift 2;;
    --format) FORMAT="$2"; shift 2;;
    --length) LENGTH="$2"; shift 2;;
    --title) TITLE="$2"; shift 2;;
    -s|--source) SRC_ARGS+=(-s "$2"); SRC_CTRL+=(--source "$2"); shift 2;;
    --artifact) WANT_ID="$2"; shift 2;;
    --essai) ESSAI=(--essai); shift;;
    *) echo "Argument inconnu: $1"; exit 1;;
  esac
done
[[ -z "$NB" || -z "$SLUG" ]] && { echo "Requis: --notebook --feed, et --desc ou --artifact"; exit 1; }
[[ -z "$DESC" && -z "$WANT_ID" ]] && { echo "Requis: --desc (générer) ou --artifact (audio déjà lancé)"; exit 1; }

# Le flux doit exister AVANT de générer
python3 -c 'import json,sys; sys.exit(0 if any(x["slug"]==sys.argv[1] for x in json.load(open("feeds.json"))) else "Flux inconnu: "+sys.argv[1]+" (voir feeds.json)")' "$SLUG"

if [[ -z "$WANT_ID" ]]; then
echo "[1/3] Génération de l'aperçu audio (format=$FORMAT, length=$LENGTH)…"
GEN_OUT="$("$NLM" generate audio "$DESC" -n "$NB" --format "$FORMAT" --length "$LENGTH" --language fr --no-wait --json ${SRC_ARGS[@]+"${SRC_ARGS[@]}"} 2>&1 || true)"
# Suivre l'artefact demandé, pas le plus récent (NotebookLM peut générer un aperçu non demandé en parallèle)
WANT_ID="$(printf '%s' "$GEN_OUT" | python3 -c '
import sys,json,re
s=sys.stdin.read(); m=re.search(r"\{[\s\S]*\}",s)
try:
    d=json.loads(m.group(0)); print(d.get("task_id") or d.get("artifact_id") or d.get("id") or "")
except Exception: print("")')"
echo "   artefact demandé : ${WANT_ID:-inconnu (repli sur le plus récent)}"

fi

echo "[2/3] Attente de la fin de génération (peut prendre 5-15 min)…"
AID=""; ASTATUS=""; ATITLE=""
for i in $(seq 1 60); do
  read -r AID ASTATUS ATITLE < <("$NLM" artifact list -n "$NB" --json 2>/dev/null | python3 -c '
import sys,json
d=json.load(sys.stdin); a=[x for x in d.get("artifacts",[]) if x.get("type_id")=="audio"]
w=[x for x in a if x.get("id")==sys.argv[1]]
# Identifiant connu mais pas encore listé : attendre, ne jamais prendre un autre audio
a=w if sys.argv[1] else sorted(a,key=lambda x:x.get("created_at",""),reverse=True)
print(a[0]["id"], a[0].get("status","?"), a[0].get("title","")) if a else print("- none -")' "$WANT_ID") || true
  echo "   …statut=$ASTATUS"
  [[ "$ASTATUS" == "completed" ]] && break
  [[ "$ASTATUS" == "failed" ]] && { echo "ÉCHEC de génération."; exit 2; }
  sleep 20
done
[[ "$ASTATUS" != "completed" ]] && { echo "Délai dépassé."; exit 3; }
[[ -n "$TITLE" ]] || TITLE="$ATITLE"

echo "[3/3] Téléchargement hors du dépôt et transcription…"
python3 controle.py retenir --flux "$SLUG" --notebook "$NB" --artefact "$AID" --titre "$TITLE" \
  ${SRC_CTRL[@]+"${SRC_CTRL[@]}"} ${ESSAI[@]+"${ESSAI[@]}"}
