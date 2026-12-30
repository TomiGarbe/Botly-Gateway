#!/usr/bin/env bash
# Despliega el Gateway en las celdas de cells.txt, de a una y en orden, y frena en
# la primera que falla. Lo corre el workflow de main antes de producción
# (.github/workflows/deploy-gateway.yml), con el usuario del runner de deploy:
#
#   bash deploy/cells/deploy-cells.sh <sha> <gateway.tar> [lista]
#
# El release entra por la entrada del helper: con sudo no acepta una ruta.
set -euo pipefail

SHA=${1:-}
RELEASE=${2:-}
LIST=${3:-"$(dirname "$0")/cells.txt"}
HELPER=/usr/local/sbin/botly-deploy-cell-gateway

[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo 'Hace falta el SHA completo del commit.' >&2; exit 2; }
[[ -f "$RELEASE" && -s "$RELEASE" ]] || { echo "No hay release para desplegar: '$RELEASE'" >&2; exit 2; }
[[ -f "$LIST" ]] || { echo "Falta la lista de celdas: $LIST" >&2; exit 2; }

# La lista entera se valida antes de tocar ninguna celda.
cells=()
while IFS= read -r line || [[ -n "$line" ]]; do
  line=${line%%#*}
  read -r cell rest <<< "${line//$'\r'/}" || true
  [[ -n "$cell" ]] || continue
  [[ -z "$rest" && "$cell" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] \
    || { echo "Celda mal escrita en la lista: '$line'" >&2; exit 2; }
  [[ " ${cells[*]} " != *" $cell "* ]] || { echo "La celda '$cell' está repetida en la lista." >&2; exit 2; }
  cells+=("$cell")
done < "$LIST"

if (( ${#cells[@]} == 0 )); then
  echo '::warning::No hay celdas activas: producción sale sin pasar por ninguna.'
  exit 0
fi

for cell in "${cells[@]}"; do
  echo "== Celda $cell"
  sudo -n "$HELPER" "$cell" "$SHA" - < "$RELEASE" || {
    echo "::error::Falló el deploy del Gateway en la celda $cell: no se sigue con las demás celdas ni con producción."
    exit 1
  }
done
