# CI/CD del Gateway en F1

El workflow `.github/workflows/deploy-gateway.yml` prueba el backend en un
runner hospedado por GitHub y, solo si la suite pasa, entrega un artefacto al
runner dedicado que vive dentro de WSL `Ubuntu-24.04` en F1. La conexion sale
desde F1 hacia GitHub; no se publican puertos del runner ni se guardan claves
SSH del servidor en el repositorio.

El frontend conserva su workflow independiente de Azure Static Web Apps. Este
pipeline no lo construye ni lo despliega; ese workflow se publica desde F1, en
el mismo runner (ver «Panel en Azure»).

## Triggers y tests

El pipeline se dispara:

- con un push a `main` que cambie `gateway/**` o el propio workflow;
- manualmente mediante *Actions -> Deploy gateway (F1) -> Run workflow*.

El job `test` usa Ubuntu, Python 3.12 y cache de pip. Instala las dependencias
pinneadas de `gateway/requirements-dev.txt` (que incluye las de runtime) y
ejecuta `python -m pytest -q` desde `gateway/`. Pytest no entra en la imagen de
produccion: el Dockerfile instala solamente `requirements.txt`.

No se debe agregar `pull_request` como trigger de este workflow. El job de
deploy corre dentro de F1 y jamas debe ejecutar codigo proveniente de un PR.

## Celdas

Antes de producción, el job `cells` despliega el Gateway en cada celda de
`deploy/cells/cells.txt`, de a una y en ese orden, con
`sudo -n /usr/local/sbin/botly-deploy-cell-gateway <celda> <sha> - < release.tar`
(el release entra por la entrada). El helper y sus reglas de sudo son de
TomiGarbe/Botly (`deploy/cells/README.md`): los instala `install_cell.py`, y la
copia instalada no cambia al mergear.

El instalador reescribe entera la regla de sudo de la celda: cada corrida lleva
los dos runners, `--runner-user github-runner-botly-deploy` y
`--gateway-runner-user github-runner-gw-deploy`. Con uno solo, el otro pipeline
pierde el permiso y frena su producción.

- Si una celda falla, no se sigue con las demás ni con producción. Las anteriores
  de la lista quedan en la versión nueva. El helper intenta volver la que falló a
  su versión anterior (o la detiene, si era su primer deploy); si el log pide
  revisar a mano, revisarla.
- Sin celdas en la lista, el job avisa y producción sale igual.
- En una urgencia, el deploy manual tiene `saltear_celdas`. Re-ejecutar esa
  corrida conserva la opción: vuelve a saltearlas.
- El job `cells` no declara `environment`: si `production` pide aprobación manual,
  las celdas se despliegan antes.
- El cambio de `cells.txt` no dispara el workflow solo: correrlo a mano o esperar
  al próximo cambio en `gateway/`.

## Flujo de cada deploy

Lo que sigue es el de producción (job `deploy`).

1. GitHub empaqueta exactamente `gateway/` del `$GITHUB_SHA` con `git archive`.
2. El runner espera el lock `/run/botly-deploy-gateway.lock` e invoca solamente
   `sudo -n /usr/local/sbin/botly-deploy-gateway <sha> <release.tar>`.
3. El binario root copia y valida el tar (incluido path traversal) y lo extrae
   bajo `/srv/botly/_deploy_staging/pipeline-gateway-*`.
4. Antes de mutar, valida Compose y confirma que la imagen efectiva es
   `botly-gateway:local`. Esta coincide con `docker/docker-compose.yml`; si F1
   difiere, el deploy aborta y hay que reconciliar Compose expresamente.
5. Respalda `/srv/botly/gateway` en
   `/srv/botly/_predeploy_backup/pipeline-gateway-before-*` y etiqueta la
   imagen activa como `botly-gateway:rollback-*`.
6. Reemplaza solo `/srv/botly/gateway`, preserva cualquier `.env` legado y,
   desde `/srv/botly/compose`, construye y recrea exclusivamente `gateway`.
7. Espera `http://127.0.0.1:9000/health` y verifica `status`, `service`,
   `version`, `gitSha` y el label OCI `org.opencontainers.image.revision`.

El build recibe `GATEWAY_GIT_SHA` y `GATEWAY_BUILD_VERSION`. El Dockerfile los
conserva como variables de entorno y labels OCI; `/health` los publica como
`gitSha` y `version`.

### Estado legado observado en F1

El preflight de solo lectura del 2026-09-23 encontro que el Compose instalado
en F1 usaba el servicio `botly-gateway`, la imagen
`botly-botly-gateway` y el contenedor `botly-gateway`. Tambien publica metadata
`unknown` en `/health`. Eso no coincide con el contrato objetivo de este repo:
servicio `gateway`, imagen `botly-gateway:local` y contenedor
`botly-gateway-1`.

La configuracion se reconcilio el 2026-09-23 sin reconstruir codigo: se
reetiqueto la imagen activa, se preservo `botly_gateway_data` y se recreo
solamente el Gateway. La metadata seguira en `unknown` hasta el primer deploy
trazable. El backup previo quedo en `/srv/botly/compose/` con el patron
`docker-compose.yml.before-gateway-reconcile-*` y la imagen anterior con el
tag `pre-reconcile-*`.

La reconciliacion conserva `botly-gateway` como alias DNS en `botly-net`, ya
que Botly API usa ese hostname en `GATEWAY_INTERNAL_URL`; el nombre del servicio
Compose pasa a ser `gateway` sin romper el trafico interno existente.

### Persistencia, backup y rollback

El pipeline no toca `/srv/botly/config`, archivos `.env` ni volumenes Docker.
`gateway_data` sigue montado en `/var/lib/botly`, por lo que recrear el
contenedor no elimina estado. Tampoco reinicia ni recrea Evolution, PostgreSQL,
Redis o Botly API.

Si falla el reemplazo, build, recreate, health o la revision OCI, el script
restaura codigo e imagen anteriores y recrea solamente `gateway`, sin build.
Informa separadamente si el rollback tampoco queda healthy. Conserva los cinco
staging, backups y tags `rollback-*` mas recientes creados por este pipeline;
no borra artefactos con otros nombres.

## Instalar el segundo runner

En GitHub, abrir *Settings -> Actions -> Runners -> New self-hosted runner* y
generar un token para este repositorio. Vence rapidamente: usarlo al ejecutar
el instalador. Desde PowerShell, copiar los tres archivos a Windows y entrar a
la WSL de produccion por SSH (ajustar usuario, host y clave):

```powershell
$key = Join-Path $env:USERPROFILE '.ssh\claude-migracion-server'
$hostName = 'crist@100.82.151.84'
ssh -i $key $hostName "wsl -d Ubuntu-24.04 -u root -- mkdir -p /mnt/c/srv/_bootstrap/gateway"
scp -i $key deploy\f1\botly-deploy-gateway.sh deploy\f1\install-runner.sh deploy\f1\runner-job-started-gateway.sh deploy\f1\README.md "${hostName}:C:/srv/_bootstrap/gateway/"
ssh -t -i $key $hostName "wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/srv/_bootstrap/gateway/install-runner.sh"
```

El instalador solicita el token sin eco y no lo persiste. Crea/reutiliza el
usuario sin privilegios `github-runner-gw-deploy` (propio del runner de deploy:
`github-runner` es el de Botly y tiene sudo para `botly-deploy-backend`, y
`github-runner-gw` es el del runner de CI de PR `f1-ci-gateway`), instala el runner en
`/opt/actions-runner-gateway`, lo registra como `f1-gateway` con label
`f1-botly-gateway`, instala su hook de job (ver «Hook del runner») e instala su
propio servicio systemd. No altera el runner de Botly que vive en
`/opt/actions-runner`.

Si el Gateway ya esta registrado, volver a correr `install-runner.sh` actualiza
solamente `/usr/local/sbin/botly-deploy-gateway`, su sudoers y el hook (y
reinicia el runner si el hook es nuevo y no hay un job en curso). Los cambios al
script versionado **no** actualizan la copia root por medio del workflow; esa
reinstalacion manual es deliberada.

> `f1-gateway` corre como `github-runner-gw-deploy` (antes `github-runner`; mover un runner ya
> registrado de usuario no lo hace el instalador, es una operacion del Ejecutor en F1).
> `botly-deploy-gateway` exige que `release.tar` sea de ese usuario: si la copia instalada en
> `/usr/local/sbin` es anterior a este cambio, el deploy corta con «El release no pertenece al
> usuario del runner» hasta volver a correr `install-runner.sh`.

## Configurar el environment

En *Settings -> Environments*, crear o abrir `production`, agregar los
*Required reviewers* y deshabilitar autoaprobaciones si la politica lo exige.
El job muestra como URL `https://gateway-server.botly.com.ar` y espera la
aprobacion antes de ocupar el runner F1.

## Panel en Azure

El workflow `.github/workflows/azure-static-web-apps-proud-dune-0da0d830f.yml` publica el panel
(`frontend/`) en Azure Static Web Apps **sin ningun job en runners de GitHub** (la cuenta rechaza
los de `ubuntu-latest` por un pago). Es el mismo patron que el panel de Botly (`deploy/f1/README.md`
de TomiGarbe/Botly, «Panel en Azure»):

| Job | Runner | Evento | Secretos |
|---|---|---|---|
| `build` | `f1-ci` (PR) / `f1-ci-trusted` (push a `main`) | PR y push | ninguno |
| `deploy` | `f1-botly-gateway` (`f1-gateway`, usuario `github-runner-gw-deploy`) | solo push a `main` | token de SWA |

- El build sube el artefacto `gateway-frontend-release` (solo estaticos, con
  `staticwebapp.config.json`). El job `deploy` lo baja con `actions/download-artifact` fijada por SHA
  y publica con el binario oficial `StaticSitesClient` (el que usan la accion de Azure y la CLI de
  SWA), sin Docker, npm ni descargas en el job.
- El binario lo instala root, una sola vez para los dos repos, en `/usr/local/lib/botly-swa/` con
  `deploy/f1/install-swa-client.sh` de TomiGarbe/Botly. El job comprueba que sea de root, no
  escribible por otros, y su SHA-256 (`SWA_CLIENT_SHA256`, el mismo que fija el workflow del Core).
- El token entra solo al paso que publica, por el entorno del proceso (no por argumentos ni a disco)
  y sin `DEPLOYMENT_ENVIRONMENT`, que publicaria en un entorno de vista previa.
- **No hay vista previa de PR** y se elimino `close_pull_request_job`: ningun codigo de un PR puede
  ver el token. En un PR solo corre `build` (tests y build en `f1-ci`). Los entornos de vista previa
  que Azure ya tenga abiertos de PR anteriores no se cierran solos: borrarlos en el portal de Azure.

### Token de Azure (pasos del owner)

`AZURE_STATIC_WEB_APPS_API_TOKEN_PROUD_DUNE_0DA0D830F` hoy es un secreto del **repositorio**: lo lee
cualquier rama del repo (que es publico) y lo veian los previews de PR. Para que el deploy sea seguro:

1. *Settings -> Environments -> `production`*: *Deployment branches and tags* = solo `main`.
2. Rotar el token en Azure (el actual hay que dar por expuesto).
3. Cargar el token nuevo como secreto del **environment `production`**.
4. Borrar el secreto del repositorio.

El token **ya esta expuesto hoy**, con o sin este workflow: mientras el secreto siga en el repo, un
workflow en cualquier rama puede leerlo. Hacer estos pasos cuanto antes, y en cualquier caso antes de
mergear a `main`. Cuando el secreto esta solo en el environment, el job `deploy` lo recibe unicamente si
el environment `production` lo permite para `main`; como ese environment pide *Required reviewers*
(ver «Configurar el environment»), cada deploy del panel espera tambien esa aprobacion.

## Hook del runner

`f1-gateway` solo debe tomar `push` o `workflow_dispatch` de `main` de `TomiGarbe/Botly-Gateway`. Un
PR de una rama del repo puede pedir `runs-on: f1-botly-gateway` en su propio YAML, y ese runner tiene
sudo para `botly-deploy-gateway` y recibe los secretos del environment `production`.

- `deploy/f1/runner-job-started-gateway.sh` es el hook `ACTIONS_RUNNER_HOOK_JOB_STARTED`: sale con
  error si no es `TomiGarbe/Botly-Gateway`, evento `push`/`workflow_dispatch` y `refs/heads/main`
  (GitHub ignora las asignaciones a `GITHUB_*` desde el YAML).
- `install-runner.sh` lo instala como root en `/usr/local/lib/botly-runner/job-started-gateway.sh`
  (otra ruta que la del hook de Botly) y deja una sola linea `ACTIONS_RUNNER_HOOK_JOB_STARTED=...` en
  el `.env` de `/opt/actions-runner-gateway`, que el usuario del runner lee y escribe.
- El job `deploy` comprueba que `ACTIONS_RUNNER_HOOK_JOB_STARTED` apunte a esa ruta. Eso prueba la
  configuracion, no que el hook corra: la prueba es la negativa de abajo.

### Verificacion del hook (prueba negativa)

Con el hook instalado y el runner reiniciado, en un PR **de una rama de este repo** agregar un
workflow temporal con `on: pull_request`, `runs-on: [self-hosted, f1-botly-gateway]` y un paso que
corra `id`. Tiene que fallar en *Set up job* con «f1-gateway solo corre push o workflow_dispatch de
main», sin ejecutar el paso. Repetir con `env: BASH_ENV: /tmp/x`, `SHELLOPTS` y `PS4` en el job: el
hook corre antes y los ignora. Cerrar el PR sin mergear. Esta prueba necesita el runner ocioso.

## Verificacion operativa

Dentro de `Ubuntu-24.04`:

```bash
systemctl list-units 'actions.runner.TomiGarbe-Botly-Gateway.*'
systemctl status 'actions.runner.TomiGarbe-Botly-Gateway.*'
sudo -u github-runner-gw-deploy sudo -n -l
cd /srv/botly/compose
docker compose ps gateway
docker inspect --format '{{.Name}} {{.Config.Image}} {{index .Config.Labels "org.opencontainers.image.revision"}}' botly-gateway-1
curl -fsS http://127.0.0.1:9000/health
```

El contenedor debe ser `botly-gateway-1`, la imagen `botly-gateway:local` y el
`gitSha` del health debe coincidir con el SHA mostrado en Actions y con el label
OCI.

## Rollback manual

La opcion preferida es un `git revert` del cambio en `main`: el push vuelve a
pasar tests y genera un artefacto trazable. Ejecutar el workflow a mano desde
otra rama ya no sirve: el hook del runner de tests (`f1-ci-trusted`) solo acepta
`main`. Si el pipeline no
esta disponible, un operador root puede restaurar un par backup/tag coincidente
bajo el mismo lock (reemplazar los placeholders y verificar las rutas antes):

```bash
sudo -i
exec 9>/run/botly-deploy-gateway.lock
flock -n 9
test -d /srv/botly/_predeploy_backup/pipeline-gateway-before-<sha>-<timestamp>
rm -rf /srv/botly/gateway
cp -a /srv/botly/_predeploy_backup/pipeline-gateway-before-<sha>-<timestamp> /srv/botly/gateway
docker image tag botly-gateway:rollback-<timestamp> botly-gateway:local
cd /srv/botly/compose
docker compose up -d --no-deps --force-recreate --no-build gateway
curl -fsS http://127.0.0.1:9000/health
```

No usar Docker Desktop: todos los comandos Docker de produccion se ejecutan en
WSL `Ubuntu-24.04`.
