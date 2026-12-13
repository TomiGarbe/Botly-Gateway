# CI del Gateway en los runners aislados de F1

Los tests y el build del frontend de los PR corren en F1, en runners aislados como los de Botly Core
pero con usuarios propios: `f1-ci` (PR) y `f1-ci-trusted` (push y `workflow_dispatch` de `main`).
El diseño, la instalación, la verificación y la vuelta atrás están en `deploy/f1/ci-runner/README.md`
de **TomiGarbe/Botly** (PR #177 y PR #180, sección «Gateway»). Acá sólo está lo propio del Gateway.

## Qué corre dónde

| Workflow | Job | Runner |
|---|---|---|
| `test-pr.yml` | `gateway`, `frontend` | `f1-ci` (PR a `develop`) |
| `deploy-gateway.yml` | `test` | `f1-ci-trusted` (push a `main` o a mano desde `main`) |
| `deploy-gateway.yml` | `deploy` | `f1-botly-gateway` (sin cambios; sólo desde `main`) |
| `azure-static-web-apps-*.yml` | `build` | `f1-ci` en PR a `main`; `f1-ci-trusted` en push a `main` (el hook de ese runner rechaza todo lo demás) |
| `azure-static-web-apps-*.yml` | `deploy` | `f1-botly-gateway` (`f1-gateway`), sólo push a `main`, con el token de Azure en el environment `production` (`deploy/f1/README.md`, «Panel en Azure»). Sin vista previa de PR |

- Ningún job de `f1-ci*` usa `secrets.*` ni environments; el checkout va con
  `persist-credentials: false`.
- Cada paso que ejecuta código del repo pasa por `ci-run.sh` (copia del de Botly): un contenedor
  descartable de la imagen `botly-ci`, con topes de CPU, memoria y procesos.
- Postgres: el de la imagen, efímero, en `127.0.0.1:15432`, usuario `botly`, base `gateway_test`.
  Los tests lo leen de `GATEWAY_TEST_DATABASE_URL` (en GitHub era un servicio en el 15433).
- `/var/lib/botly` se crea dentro del contenedor, que corre como su root (rootless: el usuario del
  CI en F1).

## Runners

El Gateway tiene sus propios usuarios, separados de los de Botly: Botly es privado y este repo es
público, y un job puede leer todo lo de su usuario (workspace, credenciales del runner, caché).
Lo instala `install-ci-runner.sh` de TomiGarbe/Botly desde b9d6626c (PR #180), con `--repo gateway`:

| Usuario | Runner en GitHub | Etiqueta | Corre |
|---|---|---|---|
| `github-runner-gw` | `f1-ci-gateway` | `f1-ci` | PR |
| `github-runner-gw-trusted` | `f1-ci-trusted-gateway` | `f1-ci-trusted` | sólo push o `workflow_dispatch` de `main` de este repo (su hook rechaza todo lo demás, también `develop`) |

Cada uno tiene disco propio de 10 GiB, Docker rootless, un slice de 1280 MiB, contenedores de
1024 MiB, `/tmp` y `/var/tmp` propios en memoria (512 y 128 MiB) y `OOMScoreAdjust=500`. Los
workflows sólo usan `$RUNNER_TEMP`. La imagen `botly-ci` es la misma que la de Botly, y el candado
de CI es común: un job de CI a la vez en F1.

Como root en la WSL, con el `SRC` de ese commit (el detalle, la verificación y la prueba negativa
están en el README de Botly):

```bash
bash "$SRC/install-ci-runner.sh" --prepare "$SRC" --repo gateway
bash "$SRC/install-ci-runner.sh" --register trusted TomiGarbe/Botly-Gateway gateway --runner-from /opt/actions-runner-botly-dev
bash "$SRC/install-ci-runner.sh" --register pr TomiGarbe/Botly-Gateway gateway --runner-from /opt/actions-runner-botly-dev
```

Orden de puesta en marcha:

1. Política de forks (abajo). Ya está en `all_external_contributors`.
2. Instalador de Botly integrado, `--prepare --repo gateway` y los dos `--register`.
3. Prueba negativa de `f1-ci-trusted` en este repo: un PR no puede correr en él.
4. Merge de estos workflows. Si se mergean antes, los jobs de `main` quedan en cola sin runner y no
   hay deploy.

## El repo es público

Un PR de un fork trae su propio YAML: ningún `if:` lo frena. Lo único que protege es *Settings →
Actions → General → Fork pull request workflows → Require approval for all external
contributors* (API: `approval_policy: all_external_contributors`), y no aprobar nunca la ejecución
de un fork: aprobarla es correr su código en F1, en el usuario de PR. Tiene que estar así **antes**
de registrar los runners.

Esto ya hace falta hoy, sin estos runners: un PR que corra puede pedir el runner de deploy
`f1-botly-gateway` con su propio `runs-on`. Lo frena el hook `deploy/f1/runner-job-started-gateway.sh`
(`deploy/f1/README.md`, «Hook del runner»), una vez instalado en F1; mientras no lo esté, no.

## Vuelta atrás

1. Revertir el PR que trajo estos workflows (o volver `runs-on` a `ubuntu-latest`).
2. Quitar sólo lo del Gateway (runners, usuarios, discos, Docker y saltos del firewall), como root
   en la WSL. No toca Botly:

   ```bash
   bash "$SRC/install-ci-runner.sh" --remove --repo gateway
   ```

3. Borrar `f1-ci-gateway` y `f1-ci-trusted-gateway`, que quedan *Offline*, en *Settings → Actions →
   Runners* de este repo.
