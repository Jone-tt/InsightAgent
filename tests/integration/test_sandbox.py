import subprocess
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]


def test_sandbox_renders_chinese_png_without_font_warnings() -> None:
    fixture = ROOT / "tests" / "fixtures" / "render_chinese.py"
    output_dir = ROOT / "data" / "pdfs"
    output = output_dir / "sandbox_chinese_check.png"
    command = [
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
        f"{output_dir.as_posix()}:/workspace/output",
        "insight-agent-sandbox:latest",
        "python",
        "/workspace/render_chinese.py",
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Glyph" not in result.stderr
    assert "findfont" not in result.stderr
    assert output.is_file()
    with Image.open(output) as image:
        assert image.format == "PNG"
        assert image.width >= 800
        assert image.height >= 400
