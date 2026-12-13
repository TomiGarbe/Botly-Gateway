#!/usr/bin/env bash
# Corre un paso de CI dentro de un contenedor descartable del runner f1-ci (ver README.md).
#
# Copia exacta (salvo este párrafo) de deploy/f1/ci-runner/ci-run.sh de TomiGarbe/Botly, commit
# 92e24935: la imagen botly-ci, su entrypoint y el instalador viven allá. Un cambio va primero allá.
#
#   bash deploy/f1/ci-runner/ci-run.sh [opciones] [--] comando [args...]
#
#   --postgres DB      PostgreSQL 16 + pgvector efímero en 127.0.0.1:15432 dentro del contenedor.
#   --venv "f [f...]"  venv cacheado por hash de esos requirements (rutas relativas al directorio
#                      actual), primero en el PATH.
#   --docker           acceso al Docker rootless del CI (no al de producción) y red "host" de ese
#                      Docker, que es su propio namespace: para tests que crean contenedores.
#   --env NOMBRE       pasa esa variable del entorno del paso (repetible). Nada más pasa, salvo las
#                      GITHUB_*/RUNNER_TEMP de abajo.
#
# El directorio actual tiene que estar dentro de $GITHUB_WORKSPACE. Topes de CPU y memoria por
# contenedor: F1_CI_CPUS y F1_CI_MEMORY (los fija el instalador en el .env del runner); el tope
# duro de todo el CI es el slice de systemd del usuario.
set -Eeuo pipefail

die() { echo "ci-run: $*" >&2; exit 2; }

postgres_db='' venv='' with_docker=0 passthrough=()
while (($#)); do
  case "$1" in
    --postgres) postgres_db=${2:?}; shift 2 ;;
    --venv) venv=${2:?}; shift 2 ;;
    --docker) with_docker=1; shift ;;
    --env) [[ "${2:?}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "nombre de variable inválido: $2"
           passthrough+=(-e "$2"); shift 2 ;;
    --) shift; break ;;
    -*) die "opción desconocida: $1" ;;
    *) break ;;
  esac
done
(($#)) || die 'falta el comando'

[[ -n "${GITHUB_WORKSPACE:-}" && -n "${RUNNER_TEMP:-}" ]] || die 'sólo corre dentro de un job de Actions'
case "$PWD/" in "$GITHUB_WORKSPACE"/*) ;; *) die "el directorio actual no está en el workspace: $PWD" ;; esac

image=$(cat /etc/f1-ci/image 2>/dev/null || true)
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] \
  || die 'no hay imagen botly-ci instalada (/etc/f1-ci/image): la construye el Ejecutor, ver deploy/f1/ci-runner/README.md'
socket=${DOCKER_HOST#unix://}
[[ "$socket" == /run/user/"$(id -u)"/docker.sock ]] \
  || die "DOCKER_HOST no apunta al Docker rootless de este usuario: ${DOCKER_HOST:-vacío}"

# Caché de pip, npm y venvs: volumen del Docker de este usuario. PR (f1-ci) y main/develop
# (f1-ci-trusted) son usuarios distintos y no comparten nada.
name="f1ci-${GITHUB_RUN_ID:-0}-${GITHUB_RUN_ATTEMPT:-0}-$$"
args=(run --rm --init --name "$name" --label f1-ci.job=1
  --memory "${F1_CI_MEMORY:-1536m}" --memory-swap "${F1_CI_MEMORY:-1536m}"
  --cpus "${F1_CI_CPUS:-2}" --pids-limit 2048
  --security-opt no-new-privileges:true
  -v "$GITHUB_WORKSPACE:$GITHUB_WORKSPACE" -v "$RUNNER_TEMP:$RUNNER_TEMP"
  -v botly-ci-cache:/cache
  -w "$PWD"
  -e CI=true -e HOME=/root -e TMPDIR="$RUNNER_TEMP/ci-tmp"
  -e BOTLY_CI_CACHE=/cache -e PIP_CACHE_DIR=/cache/pip -e npm_config_cache=/cache/npm
  -e GITHUB_ACTIONS -e GITHUB_WORKSPACE -e GITHUB_SHA -e GITHUB_REF -e GITHUB_EVENT_NAME
  -e GITHUB_RUN_ID -e RUNNER_TEMP
  "${passthrough[@]}")
[[ -n "$postgres_db" ]] && args+=(-e CI_POSTGRES_DB="$postgres_db")
[[ -n "$venv" ]] && args+=(-e CI_VENV_REQUIREMENTS="$venv")
if ((with_docker)); then
  args+=(-v "$socket:/var/run/docker.sock" --network host)
fi

mkdir -p "$RUNNER_TEMP/ci-tmp"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT INT TERM
docker "${args[@]}" "$image" "$@"
