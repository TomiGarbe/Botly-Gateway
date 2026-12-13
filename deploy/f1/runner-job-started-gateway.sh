#!/usr/bin/env bash
# Hook ACTIONS_RUNNER_HOOK_JOB_STARTED del runner de deploy f1-gateway (usuario github-runner-gw-deploy).
#
# Lo instala install-runner.sh como root en /usr/local/lib/botly-runner/job-started-gateway.sh y el
# runner lo lee de su .env. Corre como github-runner-gw-deploy antes del primer paso de cada job; si sale con
# error, el job falla en «Set up job» sin ejecutar nada.
#
# El YAML de un PR puede pedir runs-on: f1-botly-gateway. Este runner tiene sudo para el script de
# deploy y recibe los secretos del environment production, así que sólo toma push o workflow_dispatch
# de main de TomiGarbe/Botly-Gateway. GitHub ignora las asignaciones a GITHUB_* desde el YAML, por eso
# se puede decidir con estas variables. Es la misma lógica que runner-job-started.sh de TomiGarbe/Botly.
set -Euo pipefail

if [[ "${GITHUB_REPOSITORY:-}" != TomiGarbe/Botly-Gateway \
      || ! "${GITHUB_EVENT_NAME:-}" =~ ^(push|workflow_dispatch)$ \
      || "${GITHUB_REF:-}" != refs/heads/main ]]; then
  echo "f1-gateway sólo corre push o workflow_dispatch de main de TomiGarbe/Botly-Gateway, no ${GITHUB_REPOSITORY:-?} ${GITHUB_EVENT_NAME:-?} ${GITHUB_REF:-?}." >&2
  exit 1
fi
exit 0
