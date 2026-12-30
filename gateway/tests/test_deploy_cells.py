"""deploy/cells/deploy-cells.sh y el job de celdas de deploy-gateway.yml, sin sudo ni servidor."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "deploy" / "cells" / "deploy-cells.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-gateway.yml"
SHA = "a" * 40
HELPER = "/usr/local/sbin/botly-deploy-cell-gateway"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="corre en el contenedor de CI (bash)")

# sudo falso: anota los argumentos y lo que le llegó por la entrada; falla en FAKE_FAILS.
SUDO = """#!/bin/sh
echo "$* <$(cat)>" >> "$FAKE_HISTORY"
[ "$3" != "${FAKE_FAILS:-}" ]
"""


def run(tmp_path, listed=None, *, sha=SHA, fails="", release=b"release"):
    bins = tmp_path / "bin"
    bins.mkdir()
    (bins / "sudo").write_text(SUDO)
    (bins / "sudo").chmod(0o755)
    history = tmp_path / "history"
    history.touch()
    tar = tmp_path / "release.tar"
    tar.write_bytes(release)
    args = ["bash", str(SCRIPT), sha, str(tar)]
    if listed is not None:
        (tmp_path / "cells.txt").write_bytes(listed.encode())
        args.append(str(tmp_path / "cells.txt"))
    env = dict(os.environ, PATH=f"{bins}:{os.environ['PATH']}", FAKE_HISTORY=str(history), FAKE_FAILS=fails)
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30, check=False)
    return result, history.read_text().splitlines()


def call(cell):
    return f"-n {HELPER} {cell} {SHA} - <release>"


@posix_only
def test_deploys_every_listed_cell_in_order_with_the_release_on_stdin(tmp_path):
    result, calls = run(tmp_path, "# comentario\r\nprueba-1  # la de prueba\r\n\n# apagada\n  dedicada-1")
    assert result.returncode == 0, result.stderr
    assert calls == [call("prueba-1"), call("dedicada-1")]


@posix_only
def test_stops_at_the_first_cell_that_fails(tmp_path):
    result, calls = run(tmp_path, "prueba-1\ndedicada-1\ndedicada-2\n", fails="dedicada-1")
    assert result.returncode == 1
    assert calls == [call("prueba-1"), call("dedicada-1")]
    assert "::error::" in result.stdout


@posix_only
@pytest.mark.parametrize("listed", ["", "# prueba-1\n\n"])
def test_a_list_without_active_cells_deploys_nothing(tmp_path, listed):
    result, calls = run(tmp_path, listed)
    assert result.returncode == 0, result.stderr
    assert calls == []


@posix_only
@pytest.mark.parametrize("wrong", ["Prueba-1", "prueba-1 dedicada-1", "../etc", "-x", "a" * 33, "prueba-1"])
def test_a_wrong_or_repeated_entry_deploys_no_cell(tmp_path, wrong):
    result, calls = run(tmp_path, f"prueba-1\n{wrong}\n")
    assert result.returncode == 2
    assert calls == []


@posix_only
@pytest.mark.parametrize("kwargs", [{"sha": "abc"}, {"release": b""}])
def test_refuses_a_short_sha_or_an_empty_release(tmp_path, kwargs):
    result, calls = run(tmp_path, "prueba-1\n", **kwargs)
    assert result.returncode == 2
    assert calls == []


@posix_only
def test_the_committed_list_is_valid(tmp_path):
    result, _calls = run(tmp_path)
    assert result.returncode == 0, result.stderr


def test_production_waits_for_the_cells():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    jobs = workflow.split("\njobs:\n", 1)[1]
    cells = jobs.split("\n  cells:\n", 1)[1].split("\n  deploy:\n", 1)[0]
    deploy = jobs.split("\n  deploy:\n", 1)[1]
    assert "needs: test\n" in cells
    assert "if: github.ref == 'refs/heads/main' && !inputs.saltear_celdas\n" in cells
    assert "bash deploy/cells/deploy-cells.sh" in cells
    assert "needs: [test, cells]" in deploy
    # La condición entera: sin !cancelled() se perdería saltear_celdas, y con otra
    # rama de éxito producción podría salir con una celda fallida.
    condition = deploy.split("if: >-\n", 1)[1].split("needs:", 1)[0]
    assert " ".join(condition.split()) == (
        "!cancelled() && github.ref == 'refs/heads/main' && needs.test.result == 'success' "
        "&& (needs.cells.result == 'success' || (needs.cells.result == 'skipped' && inputs.saltear_celdas))"
    )
    assert "pull_request" not in workflow.split("\njobs:\n", 1)[0].split("\non:\n", 1)[1]
