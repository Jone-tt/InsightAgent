from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pypdf import PdfReader

from packages.common.config import DatabaseSettings

ROOT = Path(__file__).resolve().parents[1]
CONTAINER = "insight-agent-postgres"
INIT_CONTAINER = "insight-agent-db-init-1"
PDF_DIR = ROOT / "data" / "pdfs"


def _run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(command)}\n{result.stdout}\n{result.stderr}")
    return result


def _credentials(url: str) -> tuple[str, str, str]:
    parsed = urlsplit(url)
    return parsed.username or "", unquote(parsed.password or ""), parsed.path.lstrip("/")


def _psql(
    role: str, password: str, database: str, statement: str, *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return _run(
        [
            "docker",
            "exec",
            "-e",
            f"PGPASSWORD={password}",
            CONTAINER,
            "psql",
            "-h",
            "127.0.0.1",
            "-p",
            "5432",
            "-U",
            role,
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-At",
            "-c",
            statement,
        ],
        check=check,
    )


def verify_compose() -> str:
    health = _run(
        ["docker", "inspect", "--format", "{{.State.Health.Status}}", CONTAINER]
    ).stdout.strip()
    init_exit = _run(
        ["docker", "inspect", "--format", "{{.State.ExitCode}}", INIT_CONTAINER]
    ).stdout.strip()
    ports = _run(
        ["docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", CONTAINER]
    ).stdout.strip()
    assert health == "healthy", health
    assert init_exit == "0", init_exit
    print(f"Compose services: PASS (postgres={health}, db_init_exit={init_exit})")
    print(f"Published ports: {ports}")
    return ports


def verify_database() -> None:
    settings = DatabaseSettings()
    admin_user, admin_password, database = _credentials(settings.database_url)
    readonly_user, readonly_password, readonly_database = _credentials(
        settings.readonly_database_url
    )

    extensions = _psql(
        admin_user,
        admin_password,
        database,
        "SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pg_search') ORDER BY 1;",
    ).stdout.splitlines()
    assert set(extensions) == {"vector", "pg_search"}, extensions
    print(f"Extensions: PASS ({', '.join(extensions)})")

    counts = _psql(
        admin_user,
        admin_password,
        database,
        """
        SELECT
          (SELECT count(*) FROM information_schema.tables
           WHERE table_schema IN ('sales','production','purchasing','person')
             AND table_type = 'BASE TABLE'),
          (SELECT count(*) FROM sales.salesorderdetail);
        """,
    ).stdout.strip()
    table_count, row_count = (int(value) for value in counts.split("|"))
    assert table_count >= 35, table_count
    assert row_count > 0, row_count
    print(f"AdventureWorks: PASS (core_tables={table_count}, order_details={row_count})")

    readonly_count = _psql(
        readonly_user,
        readonly_password,
        readonly_database,
        "SELECT count(*) FROM sales.salesorderdetail;",
    ).stdout.strip()
    assert int(readonly_count) == row_count
    print(f"agent_readonly SELECT: PASS (count={readonly_count})")

    for label, statement in (
        ("CREATE", "CREATE TABLE stage1_forbidden(id int)"),
        ("DELETE", "DELETE FROM sales.salesorderdetail WHERE FALSE"),
    ):
        result = _psql(readonly_user, readonly_password, readonly_database, statement, check=False)
        assert result.returncode != 0, f"{label} unexpectedly succeeded"
        assert "permission denied" in result.stderr.lower(), result.stderr
        print(f"agent_readonly {label}: PASS (permission denied)")


def verify_pdfs() -> None:
    manifest = json.loads((PDF_DIR / "manifest.json").read_text(encoding="utf-8"))
    artifacts = manifest["artifacts"]
    public_dir = PDF_DIR / "public_reports"
    public_manifest = [
        json.loads(line)
        for line in (public_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    total_pdfs = len(list(PDF_DIR.glob("*.pdf"))) + len(list(public_dir.glob("*.pdf")))
    assert len(artifacts) == 5
    assert len(public_manifest) == 6
    assert total_pdfs >= 11
    for artifact in artifacts:
        path = PDF_DIR / artifact["file"]
        reader = PdfReader(path)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        assert "AdventureWorks" in text
        assert "净销售额" in text
        assert "促销补贴" in text
        print(f"PDF: PASS ({artifact['file']}, pages={len(reader.pages)})")
    for artifact in public_manifest:
        path = public_dir / artifact["file"]
        assert path.is_file()
        assert len(PdfReader(path).pages) == artifact["pages"]
    print(f"Public annual reports: PASS ({len(public_manifest)} files)")
    print(f"Total PDF corpus: PASS ({total_pdfs} files)")


def verify_sandbox() -> None:
    _run(["docker", "image", "inspect", "insight-agent-sandbox:latest"])
    fixture = ROOT / "tests" / "fixtures" / "render_chinese.py"
    output = PDF_DIR / "sandbox_chinese_check.png"
    result = _run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "512m",
            "--cpus",
            "1",
            "--pids-limit",
            "128",
            "-v",
            f"{fixture.as_posix()}:/workspace/render_chinese.py:ro",
            "-v",
            f"{PDF_DIR.as_posix()}:/workspace/output",
            "insight-agent-sandbox:latest",
            "python",
            "/workspace/render_chinese.py",
        ]
    )
    assert "Glyph" not in result.stderr
    assert "findfont" not in result.stderr
    assert output.is_file() and output.stat().st_size > 10_000
    print(f"Sandbox Chinese PNG: PASS ({output.name}, bytes={output.stat().st_size})")


def main() -> None:
    verify_compose()
    verify_database()
    verify_pdfs()
    verify_sandbox()
    print("STAGE 1 ACCEPTANCE: PASS")


if __name__ == "__main__":
    main()
