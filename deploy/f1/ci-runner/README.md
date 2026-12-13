# CI del Gateway en los runners aislados de F1

Los tests y el build del frontend corren en F1, en los mismos runners aislados que Botly Core:
`f1-ci` (PR) y `f1-ci-trusted` (push y `workflow_dispatch` de `main`/`develop`). El diseño, la
instalación, la verificación y la vuelta atrás están en `deploy/f1/ci-runner/README.md` de
**TomiGarbe/Botly** (PR #177). Acá sólo está lo propio del Gateway.

## Qué corre dónde

| Workflow | Job | Runner |
|---|---|---|
| `test-pr.yml` | `gateway`, `frontend` | `f1-ci` (PR a `develop`) |
| `deploy-gateway.yml` | `test` | `f1-ci-trusted` (push a `main` o a mano desde `main`) |
| `deploy-gateway.yml` | `deploy` | `f1-botly-gateway` (sin cambios; sólo desde `main`) |
| `azure-static-web-apps-*.yml` | `build` | `f1-ci` en PR a `main`; `f1-ci-trusted` en push a `main` |
| `azure-static-web-apps-*.yml` | `deploy`, `close_pull_request_job` | **GitHub** (`ubuntu-latest`), con el token de Azure |

- Ningún job de `f1-ci*` usa `secrets.*` ni environments; el checkout va con
  `persist-credentials: false`.
- Cada paso que ejecuta código del repo pasa por `ci-run.sh` (copia del de Botly): un contenedor
  descartable de la imagen `botly-ci`, con topes de CPU, memoria y procesos.
- Postgres: el de la imagen, efímero, en `127.0.0.1:15432`, usuario `botly`, base `gateway_test`.
  Los tests lo leen de `GATEWAY_TEST_DATABASE_URL` (en GitHub era un servicio en el 15433).
- `/var/lib/botly` se crea dentro del contenedor, que corre como su root (rootless: el usuario del
  CI en F1).

## Runners

Mismos usuarios, discos, Docker rootless, firewall, imagen y candado que Botly: un runner más por
nivel, registrado para este repo (desde el `SRC` del instalador de Botly ya preparado):

```bash
bash "$SRC/install-ci-runner.sh" --register trusted TomiGarbe/Botly-Gateway gateway --runner-from /opt/actions-runner-botly-dev
bash "$SRC/install-ci-runner.sh" --register pr TomiGarbe/Botly-Gateway gateway --runner-from /opt/actions-runner-botly-dev
```

Quedan `f1-ci-trusted-gateway` y `f1-ci-gateway` en `/var/lib/f1-ci/runners/`, con su workspace en
`/home/<usuario>/work-gateway`.

## El repo es público

Un PR de un fork trae su propio YAML: ningún `if:` lo frena. Lo único que protege es *Settings →
Actions → General → Fork pull request workflows → Require approval for all external
contributors* (API: `approval_policy: all_external_contributors`), y no aprobar nunca la ejecución
de un fork: aprobarla es correr su código en F1, en el usuario de PR. Tiene que estar así **antes**
de registrar los runners.

## Vuelta atrás

1. Revertir el PR que trajo estos workflows (o volver `runs-on` a `ubuntu-latest`).
2. Desregistrar sólo los runners del Gateway, como root en la WSL (no toca los de Botly):

   ```bash
   for d in /var/lib/f1-ci/runners/f1-ci-gateway /var/lib/f1-ci/runners/f1-ci-trusted-gateway; do
     [ -f "$d/.service" ] || continue
     u=$(cat "$d/.service")
     (cd "$d" && ./svc.sh stop; ./svc.sh uninstall)
     rm -rf "/etc/systemd/system/$u.d" "$d"
   done
   systemctl daemon-reload
   ```

3. Borrar `f1-ci-gateway` y `f1-ci-trusted-gateway`, que quedan *Offline*, en *Settings → Actions →
   Runners* de este repo.
