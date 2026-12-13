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
| `azure-static-web-apps-*.yml` | `build` | `f1-ci` en PR a `main`; **GitHub** en push a `main` (lo que va a producción no se arma en un runner persistente) |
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

Un runner por nivel registrado para este repo, con las etiquetas `f1-ci` y `f1-ci-trusted`: los
workflows no cambian según en qué usuario corran. El instalador de Botly ya sabe registrarlos
(desde su `SRC` preparado):

```bash
bash "$SRC/install-ci-runner.sh" --register trusted TomiGarbe/Botly-Gateway gateway --runner-from /opt/actions-runner-botly-dev
bash "$SRC/install-ci-runner.sh" --register pr TomiGarbe/Botly-Gateway gateway --runner-from /opt/actions-runner-botly-dev
```

**No registrarlos así sin decisión del owner.** Con el instalador actual quedarían en los mismos
usuarios que los de Botly (`github-runner-ci`, `github-runner-ci-trusted`). Un job corre como ese
usuario y puede leer todo lo suyo: el workspace del otro repo (`/home/<usuario>/work-botly`), las
credenciales de su runner (`/var/lib/f1-ci/runners/*`, legibles por el grupo del usuario) y el
volumen de caché. Botly es privado y este repo es público, así que un PR del Gateway que llegue a
correr podría leer código de Botly o hacerse pasar por su runner. Lo seguro es un usuario por repo y
nivel, lo que requiere un cambio en el instalador de Botly.

Orden de puesta en marcha:

1. Política de forks (abajo).
2. Usuarios decididos por el owner y runners registrados.
3. Prueba negativa de `f1-ci-trusted` en este repo, como en el README de Botly.
4. Merge de los workflows. Si se mergean antes, los jobs de `main` quedan en cola sin runner y no
   hay deploy.

## El repo es público

Un PR de un fork trae su propio YAML: ningún `if:` lo frena. Lo único que protege es *Settings →
Actions → General → Fork pull request workflows → Require approval for all external
contributors* (API: `approval_policy: all_external_contributors`), y no aprobar nunca la ejecución
de un fork: aprobarla es correr su código en F1, en el usuario de PR. Tiene que estar así **antes**
de registrar los runners.

Esto ya hace falta hoy, sin estos runners: el runner de deploy `f1-botly-gateway` no tiene un hook que
rechace otros eventos, y un PR que corra puede pedirlo con su propio `runs-on`.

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
