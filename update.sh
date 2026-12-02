#!/usr/bin/env bash
# Passage quotidien : RETIENT les nouveaux aperçus audio des flux liés à un notebook,
# hors du dépôt, et les transcrit. Ne publie rien, n'écrit ni dans le flux, ni dans
# l'archive, ni dans git. Un épisode retenu se publie ensuite par :
#   controle.py lister
#   controle.py publier <ID>              (aperçu)
#   controle.py publier <ID> --confirme   (pour vrai)
set -euo pipefail
export PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Sync multi-flux (retenue avant contrôle)"
exec python3 "$REPO/controle.py" synchro
