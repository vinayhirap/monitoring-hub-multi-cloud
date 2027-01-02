"""Installers must not lose a live box's .env, and the backup script must parse."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _src(name):
    return (ROOT / name).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("name", ["setup.sh", "deploy/deploy.sh"])
def test_installer_saves_env_before_delete_and_restores_it(name):
    s = _src(name)
    saved = s.index('cp -p "$REPO_DIR/.env" "$PRESERVE_DIR/env"')
    deleted = s.index('rm -rf "$REPO_DIR"')
    restored = s.index('cp -p "$PRESERVE_DIR/env" "$REPO_DIR/.env"')
    assert saved < deleted < restored


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
@pytest.mark.parametrize("name", ["setup.sh", "deploy/deploy.sh", "deploy/update.sh", "scripts/db_backup.sh"])
def test_shell_scripts_parse(name):
    r = subprocess.run(["bash", "-n", name], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
