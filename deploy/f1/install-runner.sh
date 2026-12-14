#!/usr/bin/env bash
# Instala el runner exclusivo de Botly Gateway dentro de WSL Ubuntu-24.04.
#
# Tambien sirve para actualizar: si el runner ya esta registrado, reinstala el script de deploy, el
# sudoers y el hook que limita el runner a main (y lo reinicia si el hook es nuevo).
#
# RUNNER_USER es un usuario propio del runner de deploy del Gateway. No es github-runner (el del runner
# de Botly, con sudo para botly-deploy-backend) ni github-runner-gw / github-runner-gw-trusted (los
# runners de CI f1-ci y f1-ci-trusted del Gateway, que corren codigo de PR/main en contenedores):
# compartir usuario con cualquiera de ellos daria a un job acceso al sudo y al token del deploy.
set -euo pipefail

REPO_URL="https://github.com/TomiGarbe/Botly-Gateway"
RUNNER_USER=github-runner-gw-deploy
RUNNER_HOME=/opt/actions-runner-gateway
RUNNER_NAME=f1-gateway
RUNNER_LABELS=f1-botly-gateway
RUNNER_UNIT=actions.runner.TomiGarbe-Botly-Gateway.f1-gateway.service
DEPLOY_BIN=/usr/local/sbin/botly-deploy-gateway
SUDOERS_FILE=/etc/sudoers.d/botly-deploy-gateway
HOOK_DIR=/usr/local/lib/botly-runner
HOOK_BIN=$HOOK_DIR/job-started-gateway.sh
HOOK_LINE="ACTIONS_RUNNER_HOOK_JOB_STARTED=$HOOK_BIN"
HERE="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Correr como root dentro de Ubuntu-24.04." >&2; exit 1; }
case "$RUNNER_USER" in
  github-runner|github-runner-gw|github-runner-gw-trusted)
    echo "RUNNER_USER=$RUNNER_USER es el usuario de otro runner (Botly o CI del Gateway): el runner de deploy necesita uno propio." >&2
    exit 1 ;;
esac
[ -f "$HERE/botly-deploy-gateway.sh" ] || { echo "Falta botly-deploy-gateway.sh junto al instalador." >&2; exit 1; }
[ -f "$HERE/runner-job-started-gateway.sh" ] || { echo "Falta runner-job-started-gateway.sh junto al instalador." >&2; exit 1; }

# El hook va en el .env del runner (lo lee al arrancar). Devuelve 0 si hubo que agregarlo.
# La carpeta del runner es de $RUNNER_USER: root no lee ni escribe ahi con sus permisos. El .env lo lee
# y lo reescribe el usuario del runner (sin la terminal de root: setsid y /dev/null), y queda una sola
# linea ACTIONS_RUNNER_HOOK_*. Misma logica que install-runner.sh de TomiGarbe/Botly.
as_runner() { setsid -w runuser -u "$RUNNER_USER" -- timeout 10 "$@"; }
ensure_hook_env() {
  local envf="$RUNNER_HOME/.env" tmp current=""
  if [ -L "$envf" ] || { [ -e "$envf" ] && [ ! -f "$envf" ]; }; then
    echo "$envf no es un archivo regular: revisar el runner antes de seguir." >&2
    exit 1
  fi
  if [ -e "$envf" ]; then
    current="$(as_runner cat -- "$envf" < /dev/null 2>/dev/null)" \
      || { echo "No se pudo leer $envf como $RUNNER_USER." >&2; exit 1; }
  fi
  if [ "$(grep -c '^ACTIONS_RUNNER_HOOK_' <<<"$current")" = 1 ] && grep -qxF "$HOOK_LINE" <<<"$current"; then
    return 1
  fi
  # Se llama desde un if: ahi set -e no corre, asi que cada paso sale a mano si falla.
  tmp="$(mktemp)" || { echo "mktemp fallo." >&2; exit 1; }
  { grep -v '^ACTIONS_RUNNER_HOOK_' <<<"$current" | grep -v '^$' || true; echo "$HOOK_LINE"; } > "$tmp" \
    || { echo "No se pudo armar el .env nuevo." >&2; rm -f "$tmp"; exit 1; }
  # Lo escribe el usuario del runner: queda suyo, como el resto de su carpeta.
  as_runner sh -c 'umask 022; cat > "$1.new" && mv -f "$1.new" "$1"' sh "$envf" < "$tmp" > /dev/null 2>&1 \
    || { echo "No se pudo escribir $envf como $RUNNER_USER." >&2; rm -f "$tmp"; exit 1; }
  rm -f "$tmp"
  return 0
}

echo "== 1. Instalar la frontera privilegiada"
install -m 0755 -o root -g root "$HERE/botly-deploy-gateway.sh" "$DEPLOY_BIN"

echo "== 2. Usuario sin privilegios del runner"
id "$RUNNER_USER" >/dev/null 2>&1 || useradd --system --create-home --home-dir "/home/$RUNNER_USER" --shell /bin/bash "$RUNNER_USER"

echo "== 3. Sudoers dedicado al unico binario permitido"
sudoers_tmp="$(mktemp)"
trap 'rm -f -- "$sudoers_tmp"' EXIT
printf '%s ALL=(root) NOPASSWD: %s\n' "$RUNNER_USER" "$DEPLOY_BIN" > "$sudoers_tmp"
visudo -cf "$sudoers_tmp" >/dev/null
install -m 0440 -o root -g root "$sudoers_tmp" "$SUDOERS_FILE"
visudo -cf "$SUDOERS_FILE" >/dev/null
rm -f -- "$sudoers_tmp"
trap - EXIT

echo "== 3b. Hook: el runner solo toma push o workflow_dispatch de main"
install -d -m 0755 -o root -g root "$HOOK_DIR"
install -m 0755 -o root -g root "$HERE/runner-job-started-gateway.sh" "$HOOK_BIN"

if [ -f "$RUNNER_HOME/.runner" ]; then
  # Nombre fijo (svc.sh: actions.runner.<dueño>-<repo>.<nombre>.service), no leido de la carpeta del
  # runner, para no reiniciar otro servicio.
  systemctl cat "$RUNNER_UNIT" >/dev/null 2>&1 \
    || { echo "No existe $RUNNER_UNIT: ver systemctl list-units 'actions.runner.*' y corregir RUNNER_UNIT." >&2; exit 1; }
  if ensure_hook_env; then
    # El runner lee el .env al arrancar: reiniciarlo, pero nunca con un job en curso.
    if pgrep -f "$RUNNER_HOME/bin/Runner.Worker" >/dev/null; then
      echo "El runner tiene un job en curso: el hook queda en .env y toma efecto al reiniciarlo." >&2
      echo "Esperar a que termine y correr: systemctl restart $RUNNER_UNIT" >&2
      exit 3
    fi
    systemctl restart "$RUNNER_UNIT"
    echo "== Hook agregado al .env y runner reiniciado."
  else
    echo "== El hook ya estaba en el .env. Si el runner no se reinicio desde entonces (por ejemplo,"
    echo "   tras salir con codigo 3), reiniciarlo con el runner ocioso: systemctl restart $RUNNER_UNIT"
  fi
  echo "== Runner ya registrado: solo se actualizaron el script de deploy, sudoers y hook."
  exit 0
fi

echo "== 4. Descargar la ultima version del runner y verificar SHA-256"
apt-get update >/dev/null
apt-get install -y --no-install-recommends curl tar git ca-certificates python3 sudo >/dev/null
release_json="$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest)"
version="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"].removeprefix("v"))' <<<"$release_json")"
asset_name="actions-runner-linux-x64-$version.tar.gz"
expected_sha="$(ASSET_NAME="$asset_name" python3 -c '
import json, os, re, sys
release = json.load(sys.stdin)
name = os.environ["ASSET_NAME"]
asset = next((item for item in release.get("assets", []) if item.get("name") == name), {})
digest = str(asset.get("digest") or "")
if re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
    print(digest.split(":", 1)[1].lower())
else:
    match = re.search(r"<!-- BEGIN SHA linux-x64 -->([0-9a-fA-F]{64})<!-- END SHA linux-x64 -->", release.get("body") or "")
    print(match.group(1).lower() if match else "")
' <<<"$release_json")"
[[ "$expected_sha" =~ ^[0-9a-f]{64}$ ]] || { echo "GitHub no publico un SHA-256 verificable para $asset_name." >&2; exit 1; }

mkdir -p -- "$RUNNER_HOME"
archive="$RUNNER_HOME/$asset_name"
if [ -f "$archive" ] && printf '%s  %s\n' "$expected_sha" "$archive" | sha256sum -c --status; then
  echo "Paquete ya descargado y verificado; se reutiliza."
else
  rm -f -- "$archive"
  curl -fsSL -o "$archive" "https://github.com/actions/runner/releases/download/v$version/$asset_name"
fi
printf '%s  %s\n' "$expected_sha" "$archive" | sha256sum -c -
tar -xzf "$archive" -C "$RUNNER_HOME"
rm -f -- "$archive"
"$RUNNER_HOME/bin/installdependencies.sh" >/dev/null
chown -R "$RUNNER_USER:$RUNNER_USER" "$RUNNER_HOME"

echo "== 5. Registrar el runner independiente en $REPO_URL"
read -rsp "Token de registro: " token
echo
runuser -u "$RUNNER_USER" -- "$RUNNER_HOME/config.sh" --unattended \
  --url "$REPO_URL" --token "$token" \
  --name "$RUNNER_NAME" --labels "$RUNNER_LABELS" --work _work --replace
unset token
ensure_hook_env || true

echo "== 6. Instalar y arrancar su propio servicio systemd"
cd "$RUNNER_HOME"
./svc.sh install "$RUNNER_USER"
./svc.sh start
./svc.sh status | head -5

echo
echo "Listo: '$RUNNER_NAME' debe aparecer Online con el label '$RUNNER_LABELS'."
