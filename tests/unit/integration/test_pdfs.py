import json
from pathlib import Path

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[3]
PDF_DIR = ROOT / "data" / "pdfs"


def test_aligned_pdf_set_and_manifest() -> None:
    manifest = json.loads((PDF_DIR / "manifest.json").read_text(encoding="utf-8"))
    artifacts = manifest["artifacts"]

    assert len(artifacts) == 5
    assert manifest["snapshot"]["order_count"] == 31_465
    for artifact in artifacts:
        path = PDF_DIR / artifact["file"]
        assert path.is_file()
        assert path.stat().st_size == artifact["bytes"]
        reader = PdfReader(path)
        assert len(reader.pages) == artifact["pages"]
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        assert "AdventureWorks" in text
        assert "净销售额" in text
        assert "促销补贴" in text


def test_public_reports_manifest_and_total_corpus() -> None:
    public_dir = PDF_DIR / "public_reports"
    records = [
        json.loads(line)
        for line in (public_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 6
    for record in records:
        path = public_dir / record["file"]
        assert path.is_file()
        assert len(PdfReader(path).pages) == record["pages"]
    total = len(list(PDF_DIR.glob("*.pdf"))) + len(list(public_dir.glob("*.pdf")))
    assert total >= 11


def test_metric_manual_contains_three_ambiguity_groups() -> None:
    reader = PdfReader(PDF_DIR / "集团经营指标口径手册.pdf")
    text = "\n".join(page.extract_text() or "" for page in reader.pages)

    for token in ("毛利率", "活跃客户", "运费率", "30 天口径", "90 天口径", "管理调整口径"):
        assert token in text
