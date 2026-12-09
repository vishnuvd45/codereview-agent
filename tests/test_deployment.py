"""Phase 13: lightweight default compose + optional profiles, lockfile, Dockerfile, monitoring config, backups."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def _mem_bytes(v) -> int:
    m = re.fullmatch(r"\$\{[A-Z_]+:-(\w+)\}|(\w+)", str(v))
    s = (m.group(1) or m.group(2)).lower()
    units = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30}
    return int(s[:-1]) * units[s[-1]] if s[-1] in units else int(s)


def test_default_deployment_is_app_only_and_fits_4gb():
    services = COMPOSE["services"]
    default = [n for n, s in services.items() if not s.get("profiles")]
    assert default == ["app"]
    app = services["app"]
    assert _mem_bytes(app["mem_limit"]) <= 1 << 30
    env = app["environment"]
    assert env["DATABASE_URL"] == "${DATABASE_URL:-}" and env["JOB_BACKEND"] == "${JOB_BACKEND:-inprocess}"
    assert "host.docker.internal" in env["OLLAMA_BASE_URL"]           # Ollama stays on the host by default
    for dep in app.get("depends_on", {}).values():
        assert dep.get("required") is False                            # optional services never block the default


def test_every_service_has_limits_healthchecks_and_local_ports():
    profiles = set()
    for name, s in COMPOSE["services"].items():
        assert "mem_limit" in s, name
        assert "healthcheck" in s, name
        for p in s.get("ports", []):
            assert str(p).startswith("127.0.0.1:"), (name, p)
        profiles.update(s.get("profiles", []))
    assert {"full", "monitoring", "ollama-cpu", "ollama-gpu"} <= profiles
    full = {n for n, s in COMPOSE["services"].items() if "full" in s.get("profiles", [])}
    assert full == {"worker", "postgres", "redis"}
    gpu = COMPOSE["services"]["ollama-gpu"]["deploy"]["resources"]["reservations"]["devices"][0]
    assert gpu["capabilities"] == ["gpu"]
    budget = sum(_mem_bytes(COMPOSE["services"][n]["mem_limit"]) for n in ("app", "worker", "postgres", "redis",
                                                                            "prometheus", "grafana"))
    assert budget <= 3 << 30   # app + full + monitoring stay under 3 GB of limits


def test_images_are_pinned():
    for name, s in COMPOSE["services"].items():
        if "image" in s and not s["image"].startswith("codereview-agent"):
            assert ":" in s["image"] and not s["image"].endswith(":latest"), name


def test_monitoring_config_matches_real_metric_names():
    from app import main  # noqa: F401  (registers the queue-length source)
    from core import observability as obs
    known = set()
    for fam in obs.REGISTRY.collect():
        known |= {fam.name, fam.name + "_total", fam.name + "_bucket", fam.name + "_count", fam.name + "_sum"}
    dash = json.loads((ROOT / "deploy/grafana/dashboards/codereview-agent.json").read_text())
    exprs = [t["expr"] for p in dash["panels"] for t in p["targets"]]
    assert len(exprs) >= 10
    used = {m for e in exprs for m in re.findall(r"\bcra_[a-z_]+", e)}
    assert used and used <= known, used - known
    prom = yaml.safe_load((ROOT / "deploy/prometheus/prometheus.yml").read_text())
    targets = {t for job in prom["scrape_configs"] for sc in job["static_configs"] for t in sc["targets"]}
    assert targets == {"app:8000", "worker:9101"}
    ds = yaml.safe_load((ROOT / "deploy/grafana/provisioning/datasources/prometheus.yml").read_text())
    assert ds["datasources"][0]["uid"] == dash["panels"][0]["datasource"]["uid"]


def test_lockfile_pins_every_requirement():
    lock = {re.split(r"[=\[ ]", line, maxsplit=1)[0].lower() for line in (ROOT / "requirements.lock").read_text().splitlines()
            if "==" in line and not line.startswith("#")}
    pins = [line for line in (ROOT / "requirements.lock").read_text().splitlines() if line and not line.startswith("#")]
    assert all("==" in p for p in pins)
    for f in ("requirements.txt", "requirements-deploy.txt"):
        for line in (ROOT / f).read_text().splitlines():
            line = line.split("#")[0].strip()
            if line and not line.startswith("-r"):
                name = re.split(r"[<>=\[ ]", line, maxsplit=1)[0].lower().replace("_", "-")
                assert name in lock, (f, name)
    docker = (ROOT / "Dockerfile").read_text()
    assert "requirements.lock" in docker and "USER reviewer" in docker and "HEALTHCHECK" in docker


def test_full_env_example_has_no_real_secret():
    text = (ROOT / "deploy/full.env.example").read_text()
    assert "change-me-local-only" in text and "JOB_BACKEND=redis" in text
    assert "deploy/full.env" in (ROOT / ".gitignore").read_text()


def test_backup_sqlite_and_prune(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("backup", ROOT / "scripts/backup.py")
    backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backup)
    db = tmp_path / "reviews.db"
    with closing(sqlite3.connect(db)) as c:
        c.execute("CREATE TABLE reviews (id TEXT)")
        c.executemany("INSERT INTO reviews VALUES (?)", [("a",), ("b",)])
        c.commit()
    out = tmp_path / "b"
    for stamp in ("20260101-000000", "20260102-000000", "20260103-000000"):
        backup.backup_sqlite(db, out, stamp)
    with closing(sqlite3.connect(out / "reviews-20260103-000000.db")) as c:   # closed, or Windows locks the file
        assert c.execute("SELECT count(*) FROM reviews").fetchone()[0] == 2
    gone = backup.prune(out, 2, "reviews-*.db")
    assert [p.name for p in gone] == ["reviews-20260101-000000.db"]
    assert backup.main(["--db", str(db), "--out", str(out), "--keep", "1"]) == 0
    assert len(list(out.glob("reviews-*.db"))) == 1
    with pytest.raises(SystemExit):
        backup.backup_sqlite(tmp_path / "missing.db", out, "x")


@pytest.mark.skipif(not shutil.which("docker"), reason="docker CLI not installed")
def test_docker_compose_config_validates(tmp_path):
    env = tmp_path / "full.env"
    env.write_text((ROOT / "deploy/full.env.example").read_text())
    for args in ([], ["--profile", "monitoring"], ["--env-file", str(env), "--profile", "full"],
                 ["--profile", "ollama-gpu"], ["--profile", "ollama-cpu"]):
        r = subprocess.run(["docker", "compose", *args, "config", "--quiet"], cwd=ROOT, capture_output=True,
                           text=True, timeout=60)
        if r.returncode != 0 and "is not a docker command" in r.stderr:
            pytest.skip("docker compose plugin not installed")
        assert r.returncode == 0, (args, r.stderr)


def test_shell_scripts_parse():
    if not shutil.which("bash") or os.name == "nt":   # on Windows "bash" is usually the WSL launcher
        pytest.skip("bash not available (Linux/macOS scripts)")
    for f in ("compose.sh", "setup.sh", "run.sh"):
        assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / f)]).returncode == 0, f


def test_check_ps1_helpers_run():
    """check.ps1 calls these; a stale import (app.main.health moved in Phase 6) broke it on the laptop."""
    import sys
    ps1 = (ROOT / "scripts/check.ps1").read_text()
    for helper in ("check_ram.py", "check_health.py"):
        assert f"scripts\\{helper}" in ps1
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / helper)], capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, (helper, r.stderr[-500:])
    assert "-c \"import" not in ps1          # no inline Python left that tests cannot see


def test_powershell_scripts_use_the_active_venv():
    """A second laptop used a venv named `venv` (activated); the scripts only knew `.venv`."""
    for name in ("check.ps1", "run.ps1", "benchmark.ps1", "setup.ps1"):
        text = (ROOT / "scripts" / name).read_text()
        assert "$env:VIRTUAL_ENV" in text and ".\\venv\\Scripts\\python.exe" in text, name
        assert "& .\\.venv\\Scripts\\python.exe" not in text, name        # every call goes through $py
