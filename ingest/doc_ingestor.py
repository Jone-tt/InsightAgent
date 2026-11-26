from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import docling
import pandas as pd
import psycopg
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import (
    PdfPipelineOptions,
    TableFormerMode,
    TableStructureOptions,
)
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import DocItemLabel
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pypdf import PdfReader

from packages.common.config import Settings
from packages.common.llm_client import LLMClient
from packages.common.text_processing import CUSTOM_DICT, load_custom_dictionary, tokenize_chinese
from packages.common.vector_utils import vector_literal

ROOT = Path(__file__).resolve().parents[1]
PDF_DIR = ROOT / "data" / "pdfs"
CACHE_DIR = ROOT / "data" / "ingest_cache"
CACHE_VERSION = 10
MAX_TEXT_CHUNK_CHARS = 1400
MAX_TABLE_ROWS_PER_CHUNK = 30
SMALL_TABLE_ROWS_PER_CHUNK = 2
TABLE_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")


@dataclass
class ParsedChunk:
    doc_id: str
    doc_title: str
    doc_type: str
    fiscal_period: str
    page_no: int
    section_title: str
    content_raw: str
    has_table: bool
    chunk_hash: str
    previous_context: str
    next_context: str
    metadata: dict[str, Any]


def classify_document(path: Path) -> tuple[str, str]:
    quarter = re.search(r"(20\d{2})Q([1-4])", path.stem)
    if quarter:
        fiscal_period = f"{quarter.group(1)}Q{quarter.group(2)}"
    else:
        year = re.search(r"(20\d{2})", path.stem)
        fiscal_period = year.group(1) if year else "ALL"
    if "指标" in path.name:
        doc_type = "metric_manual"
    elif "区域经营复盘" in path.name:
        doc_type = "quarterly_review"
    elif "public_reports" in path.parts:
        doc_type = "annual_report"
    else:
        doc_type = "business_document"
    return doc_type, fiscal_period


def document_id(path: Path) -> str:
    relative = path.relative_to(PDF_DIR).as_posix()
    return hashlib.sha256(relative.encode("utf-8")).hexdigest()[:24]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def split_text(text: str, max_chars: int = MAX_TEXT_CHUNK_CHARS) -> list[str]:
    normalized = re.sub(r"[ \t]+", " ", text).strip()
    if not normalized:
        return []
    if len(normalized) <= max_chars:
        return [normalized]
    blocks = re.split(r"\n\s*\n|(?<=[。；;！？])", normalized)
    chunks: list[str] = []
    current = ""
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        if len(block) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(
                block[index : index + max_chars] for index in range(0, len(block), max_chars)
            )
            continue
        if current and len(current) + len(block) + 1 > max_chars:
            chunks.append(current)
            current = block
        else:
            current = f"{current} {block}".strip()
    if current:
        chunks.append(current)
    return chunks


def _is_noise_text(text: str) -> bool:
    compact = re.sub(r"[\s_\-–—.•·|]+", "", text)
    return len(compact) <= 1


def _deduplicate_raw_chunks(raw_chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[int, str, str, bool]] = set()
    unique: list[dict[str, Any]] = []
    for chunk in raw_chunks:
        key = (
            int(chunk["page_no"]),
            str(chunk["section_title"]),
            str(chunk["content_raw"]).strip(),
            bool(chunk["has_table"]),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(chunk)
    return unique


def _page_no(item: Any, fallback: int) -> int:
    provenance = getattr(item, "prov", None) or []
    if provenance and provenance[0].page_no:
        return int(provenance[0].page_no)
    return fallback


def _item_text(item: Any) -> str:
    text = getattr(item, "text", None)
    return str(text).strip() if text else ""


def _valid_markdown_table(markdown: str) -> bool:
    lines = [line.strip() for line in markdown.splitlines() if line.strip()]
    return (
        len(lines) >= 3
        and lines[0].startswith("|")
        and lines[-1].startswith("|")
        and bool(TABLE_SEPARATOR.match(lines[1]))
    )


def _fallback_table_markdown(table: Any, document: Any) -> str:
    markdown = table.export_to_markdown(document).strip()
    if _valid_markdown_table(markdown):
        return markdown
    frame = table.export_to_dataframe(document)
    if isinstance(frame.columns, pd.MultiIndex):
        columns = [" / ".join(str(part) for part in column) for column in frame.columns]
    else:
        columns = [str(column) for column in frame.columns]
    if not columns:
        columns = ["表格内容"]
        frame = pd.DataFrame({"表格内容": [""]})
    lines = [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    rows = list(frame.itertuples(index=False, name=None))
    if not rows:
        rows = [tuple("" for _ in columns)]
    for row in rows:
        cells = []
        for value in row:
            if pd.isna(value):
                text = ""
            else:
                text = str(value)
            text = text.replace("|", "\\|").replace("\r", "").replace("\n", "<br>")
            cells.append(text)
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _normalized_page_text(text: str) -> str:
    return re.sub(r"\s+", "", text)


@lru_cache
def _business_terms() -> tuple[str, ...]:
    return tuple(
        term.strip()
        for term in CUSTOM_DICT.read_text(encoding="utf-8").splitlines()
        if term.strip()
    )


def _page_index_text(text: str) -> str:
    tokens = re.findall(
        r"[A-Z]{2,}[A-Z0-9-]{2,}|20\d{2}Q[1-4]|[-+]?\d[\d,]*\.\d+%?",
        text,
    )
    business_terms = [term for term in _business_terms() if term in text]
    return " ".join(dict.fromkeys(business_terms + tokens))[:1200]


def _pdf_page_texts(path: Path) -> list[str]:
    reader = PdfReader(path)
    return [page.extract_text() or "" for page in reader.pages]


def _candidate_weight(candidate: str) -> int:
    if re.fullmatch(r"[-+]?0+(?:[.,]0+)?%?", candidate):
        return 0
    if re.fullmatch(r"\d+", candidate):
        return 0
    if re.search(r"[A-Z]{2,}[-A-Z0-9]*", candidate):
        return 10
    if re.search(r"\d[\d,]*\.\d+%?", candidate):
        return 6
    if re.search(r"[A-Za-z]", candidate):
        return 3
    return 1


def _row_page(
    row: str,
    page_texts: list[str],
    fallback_page: int,
    previous_page: int,
) -> int:
    cells = [
        _normalized_page_text(cell)
        for cell in row.strip().strip("|").split("|")
        if _normalized_page_text(cell)
    ]
    candidates = [
        (cell, weight)
        for cell in cells
        if len(cell) >= 4 and (weight := _candidate_weight(cell)) > 0
    ]
    if not candidates:
        return previous_page or fallback_page
    best_page = previous_page or fallback_page
    best_score = 0
    for page_index, page_text in enumerate(page_texts):
        page_no = page_index + 1
        if page_no < (previous_page or fallback_page):
            continue
        normalized_page = _normalized_page_text(page_text)
        score = sum(weight for candidate, weight in candidates if candidate in normalized_page)
        if score > best_score:
            best_score = score
            best_page = page_no
    return best_page


def _split_table_by_page(
    table: Any,
    document: Any,
    path: Path,
    page_texts: list[str],
    fallback_page: int,
) -> list[tuple[int, str, dict[str, Any]]]:
    markdown = _fallback_table_markdown(table, document)
    lines = [line for line in markdown.splitlines() if line.strip()]
    header = lines[:2]
    rows = lines[2:]
    if not rows:
        return [(fallback_page, markdown, {"table_rows": table.data.num_rows})]

    grouped: list[tuple[int, list[str]]] = []
    previous_page = fallback_page
    for row in rows:
        page_no = _row_page(row, page_texts, fallback_page, previous_page)
        previous_page = page_no
        if grouped and grouped[-1][0] == page_no:
            grouped[-1][1].append(row)
        else:
            grouped.append((page_no, [row]))

    result: list[tuple[int, str, dict[str, Any]]] = []
    for page_no, page_rows in grouped:
        rows_per_chunk = (
            SMALL_TABLE_ROWS_PER_CHUNK if len(page_rows) <= 5 else MAX_TABLE_ROWS_PER_CHUNK
        )
        for offset in range(0, len(page_rows), rows_per_chunk):
            chunk_rows = page_rows[offset : offset + rows_per_chunk]
            segment = "\n".join(header + chunk_rows)
            result.append(
                (
                    page_no,
                    segment,
                    {
                        "table_rows": len(chunk_rows),
                        "table_total_rows": len(rows),
                        "table_columns": table.data.num_cols,
                        "table_page_segment": True,
                    },
                )
            )
    return result


def chunks_from_document(path: Path, document: Any) -> list[ParsedChunk]:
    doc_id = document_id(path)
    doc_type, fiscal_period = classify_document(path)
    raw_chunks: list[dict[str, Any]] = []
    current_page = 1
    section_title = path.stem
    text_labels = {
        DocItemLabel.TEXT,
        DocItemLabel.LIST_ITEM,
        DocItemLabel.CAPTION,
        DocItemLabel.FOOTNOTE,
        DocItemLabel.CODE,
        DocItemLabel.FORMULA,
    }
    heading_labels = {DocItemLabel.TITLE, DocItemLabel.SECTION_HEADER}
    page_texts = _pdf_page_texts(path) if document.tables else []

    for item, _level in document.iterate_items():
        current_page = _page_no(item, current_page)
        label = getattr(item, "label", None)
        if label in heading_labels:
            heading = _item_text(item)
            if heading:
                section_title = heading
            continue
        if label == DocItemLabel.TABLE:
            segments = _split_table_by_page(item, document, path, page_texts, current_page)
            for page_no, markdown, table_metadata in segments:
                if not _valid_markdown_table(markdown):
                    raise RuntimeError(f"invalid Markdown table in {path.name} page {page_no}")
                raw_chunks.append(
                    {
                        "page_no": page_no,
                        "section_title": section_title,
                        "content_raw": markdown,
                        "has_table": True,
                        "metadata": {
                            "source_path": path.relative_to(PDF_DIR).as_posix(),
                            "parser": f"docling-{getattr(docling, '__version__', 'unknown')}",
                            "corpus_scope": (
                                "public_report" if doc_type == "annual_report" else "internal"
                            ),
                            "page_index_text": _page_index_text(page_texts[page_no - 1])
                            if page_texts and page_no <= len(page_texts)
                            else "",
                            **table_metadata,
                        },
                    }
                )
            continue
        if label not in text_labels:
            continue
        text = _item_text(item)
        for part in split_text(text):
            if _is_noise_text(part):
                continue
            raw_chunks.append(
                {
                    "page_no": current_page,
                    "section_title": section_title,
                    "content_raw": part,
                    "has_table": False,
                    "metadata": {
                        "source_path": path.relative_to(PDF_DIR).as_posix(),
                        "parser": f"docling-{getattr(docling, '__version__', 'unknown')}",
                        "corpus_scope": (
                            "public_report" if doc_type == "annual_report" else "internal"
                        ),
                        "page_index_text": _page_index_text(page_texts[current_page - 1])
                        if page_texts and current_page <= len(page_texts)
                        else "",
                    },
                }
            )

    if doc_type == "annual_report":
        merged_chunks: list[dict[str, Any]] = []
        for raw in raw_chunks:
            if (
                merged_chunks
                and not raw["has_table"]
                and not merged_chunks[-1]["has_table"]
                and raw["page_no"] == merged_chunks[-1]["page_no"]
                and raw["section_title"] == merged_chunks[-1]["section_title"]
                and len(merged_chunks[-1]["content_raw"]) + len(raw["content_raw"]) + 1
                <= MAX_TEXT_CHUNK_CHARS
            ):
                merged_chunks[-1]["content_raw"] += " " + raw["content_raw"]
            else:
                merged_chunks.append(dict(raw))
        raw_chunks = merged_chunks

    raw_chunks = _deduplicate_raw_chunks(raw_chunks)
    chunks: list[ParsedChunk] = []
    for index, raw in enumerate(raw_chunks):
        previous_context = raw_chunks[index - 1]["content_raw"][-500:] if index else ""
        next_context = (
            raw_chunks[index + 1]["content_raw"][:500] if index + 1 < len(raw_chunks) else ""
        )
        chunk_hash = hashlib.sha256(
            f"{raw['page_no']}|{raw['section_title']}|{raw['content_raw']}".encode()
        ).hexdigest()
        metadata = dict(raw["metadata"])
        metadata["chunk_hash"] = chunk_hash
        chunks.append(
            ParsedChunk(
                doc_id=doc_id,
                doc_title=path.stem,
                doc_type=doc_type,
                fiscal_period=fiscal_period,
                page_no=raw["page_no"],
                section_title=raw["section_title"],
                content_raw=raw["content_raw"],
                has_table=raw["has_table"],
                chunk_hash=chunk_hash,
                previous_context=previous_context,
                next_context=next_context,
                metadata=metadata,
            )
        )
    if not chunks:
        raise RuntimeError(f"Docling produced no chunks for {path}")
    return chunks


def _cache_path(path: Path) -> Path:
    return CACHE_DIR / f"{document_id(path)}.json"


def _read_cache(path: Path, source_hash: str) -> list[ParsedChunk] | None:
    cache_path = _cache_path(path)
    if not cache_path.is_file():
        return None
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    if payload.get("source_sha256") != source_hash or payload.get("cache_version") != CACHE_VERSION:
        return None
    return [ParsedChunk(**item) for item in payload["chunks"]]


def _write_cache(path: Path, source_hash: str, chunks: list[ParsedChunk]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "cache_version": CACHE_VERSION,
        "source_sha256": source_hash,
        "docling_version": getattr(docling, "__version__", "unknown"),
        "chunks": [asdict(chunk) for chunk in chunks],
    }
    _cache_path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _convert_document(path: Path) -> Any:
    options = PdfPipelineOptions(
        do_ocr=False,
        do_table_structure=True,
        table_structure_options=TableStructureOptions(
            do_cell_matching=True,
            mode=TableFormerMode.ACCURATE,
        ),
        document_timeout=3600,
        artifacts_path=None,
    )
    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)}
    )
    result = next(converter.convert_all([path]))
    if result.status.name != "SUCCESS":
        raise RuntimeError(f"Docling conversion failed for {path}: {result.status}")
    return result.document


async def parse_pdf(path: Path, *, force: bool = False) -> tuple[list[ParsedChunk], str]:
    source_hash = file_sha256(path)
    if not force:
        cached = _read_cache(path, source_hash)
        if cached is not None:
            return cached, source_hash
    document = await asyncio.to_thread(_convert_document, path)
    chunks = await asyncio.to_thread(chunks_from_document, path, document)
    _write_cache(path, source_hash, chunks)
    return chunks, source_hash


def _fit_prefix(prefix: str) -> str:
    prefix = " ".join(prefix.splitlines()).strip()
    if len(prefix) < 50:
        while len(prefix) < 50:
            prefix += "请结合文档期数、业务主体与前后文理解本切片。"
    if len(prefix) > 80:
        prefix = prefix[:77].rstrip() + "……"
    return prefix


def _fallback_prefix(chunk: ParsedChunk) -> str:
    unit = "货币及计量单位以原文为准"
    if chunk.doc_type == "metric_manual":
        unit = "金额为数据库原币，数量为订单行数量"
    subject = chunk.doc_title.replace("_", " ")[:24]
    section = chunk.section_title[:24]
    return _fit_prefix(
        f"文档{chunk.fiscal_period}，业务主体{subject}，章节{section}，"
        f"第{chunk.page_no}页；{unit}。本切片用于定位原始表格、指标口径与经营事实。"
    )


async def contextual_prefix(client: LLMClient, chunk: ParsedChunk) -> str:
    excerpt = chunk.content_raw[:1200]
    prompt = f"""请为文档切片生成 50~80 字的中文语境前缀，供检索使用。
必须标明文档期数、业务主体、章节、页码、货币/计量单位；未知单位写“以原文为准”。
只依据给定上下文，不得添加原文没有的事实，不要复述整段内容。

文档标题：{chunk.doc_title}
文档期数：{chunk.fiscal_period}
业务主体：AdventureWorks 或年报发布公司
章节：{chunk.section_title}
页码：{chunk.page_no}
前文：{chunk.previous_context[-500:] or "无"}
当前切片：{excerpt}
后文：{chunk.next_context[:500] or "无"}
"""
    prefix = (await client.chat_small(prompt, temperature=0.1, max_tokens=180)).strip()
    if not prefix:
        return _fallback_prefix(chunk)
    return _fit_prefix(prefix)


async def enhance_chunks(client: LLMClient, chunks: list[ParsedChunk], concurrency: int) -> None:
    semaphore = asyncio.Semaphore(concurrency)

    async def enhance(chunk: ParsedChunk) -> None:
        async with semaphore:
            prefix = await contextual_prefix(client, chunk)
            chunk.metadata["context_prefix"] = prefix
            chunk.metadata["context_model"] = client.settings.model_small

    batch_size = max(2, concurrency * 2)
    for index in range(0, len(chunks), batch_size):
        await asyncio.gather(*(enhance(chunk) for chunk in chunks[index : index + batch_size]))


def content_with_context(chunk: ParsedChunk) -> str:
    page_index = chunk.metadata.get("page_index_text", "")
    anchor = f"页内定位：{page_index}\n" if page_index else ""
    return f"{chunk.metadata['context_prefix']}\n{anchor}\n{chunk.content_raw}"


async def embed_chunks(
    client: LLMClient, chunks: list[ParsedChunk], batch_size: int = 10
) -> list[list[float]]:
    embeddings: list[list[float]] = []
    for index in range(0, len(chunks), batch_size):
        batch = chunks[index : index + batch_size]
        texts = [content_with_context(chunk) for chunk in batch]
        embeddings.extend(await client.embed_texts(texts))
    return embeddings


async def store_document(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    path: Path,
    chunks: list[ParsedChunk],
    embeddings: list[list[float]],
    expected_dimensions: int,
) -> None:
    if len(chunks) != len(embeddings):
        raise ValueError("chunk/embedding count mismatch")
    doc_id = document_id(path)
    async with connection.cursor() as cursor:
        await cursor.execute("DELETE FROM agent_system.doc_chunks WHERE doc_id = %s", (doc_id,))
        async with cursor.copy(
            """
            COPY agent_system.doc_chunks (
                doc_id, doc_title, doc_type, fiscal_period, page_no, section_title,
                content_raw, content_with_context, content_tokenized, has_table,
                metadata, embedding
            ) FROM STDIN
            """
        ) as copy:
            for chunk, embedding in zip(chunks, embeddings, strict=True):
                if len(embedding) != expected_dimensions:
                    raise ValueError(
                        f"embedding dimension mismatch for {path.name}: {len(embedding)}"
                    )
                enhanced_content = content_with_context(chunk)
                await copy.write_row(
                    (
                        chunk.doc_id,
                        chunk.doc_title,
                        chunk.doc_type,
                        chunk.fiscal_period,
                        chunk.page_no,
                        chunk.section_title,
                        chunk.content_raw,
                        enhanced_content,
                        tokenize_chinese(enhanced_content),
                        chunk.has_table,
                        Jsonb(chunk.metadata),
                        vector_literal(embedding),
                    )
                )
    await connection.commit()


async def ensure_indexes(connection: psycopg.AsyncConnection[dict[str, Any]]) -> None:
    async with connection.cursor() as cursor:
        await cursor.execute("DROP INDEX IF EXISTS agent_system.doc_chunks_embedding_idx")
        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS doc_chunks_embedding_hnsw_idx
            ON agent_system.doc_chunks USING hnsw (embedding vector_cosine_ops);
            """
        )
        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS doc_chunks_content_bm25_idx
            ON agent_system.doc_chunks
            USING paradedb (id, content_tokenized)
            WITH (key_field = 'id');
            """
        )
    await connection.commit()


def discover_pdfs(pdf_dir: Path = PDF_DIR) -> list[Path]:
    return sorted(path for path in pdf_dir.rglob("*.pdf") if path.is_file())


async def document_status(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    path: Path,
    source_hash: str,
    *,
    embedding_model: str,
) -> dict[str, Any]:
    async with connection.cursor() as cursor:
        await cursor.execute(
            """
            SELECT
                count(*) AS chunk_count,
                COALESCE(bool_and(metadata->>'source_sha256' = %s), FALSE) AS source_match,
                COALESCE(bool_and(metadata->>'embedding_model' = %s), FALSE) AS embedding_match
            FROM agent_system.doc_chunks
            WHERE doc_id = %s;
            """,
            (source_hash, embedding_model, document_id(path)),
        )
        return await cursor.fetchone()


async def reembed_document(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    path: Path,
    client: LLMClient,
    expected_dimensions: int,
) -> int:
    async with connection.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """
            SELECT id, content_with_context
            FROM agent_system.doc_chunks
            WHERE doc_id = %s
            ORDER BY id;
            """,
            (document_id(path),),
        )
        rows = await cursor.fetchall()
    if not rows:
        return 0
    for offset in range(0, len(rows), 10):
        batch = rows[offset : offset + 10]
        embeddings = await client.embed_texts([row["content_with_context"] for row in batch])
        async with connection.cursor() as cursor:
            for row, embedding in zip(batch, embeddings, strict=True):
                if len(embedding) != expected_dimensions:
                    raise ValueError("re-embedding dimension mismatch")
                await cursor.execute(
                    """
                    UPDATE agent_system.doc_chunks
                    SET embedding = %s::vector,
                        metadata = metadata || jsonb_build_object('embedding_model', %s::text)
                    WHERE id = %s;
                    """,
                    (
                        vector_literal(embedding),
                        client.settings.embedding_model,
                        row["id"],
                    ),
                )
        await connection.commit()
    return len(rows)


async def ingest_documents(
    *,
    pdf_paths: list[Path] | None = None,
    force: bool = False,
) -> int:
    load_custom_dictionary()
    paths = pdf_paths or discover_pdfs()
    if not paths:
        raise RuntimeError(f"no PDFs found under {PDF_DIR}")
    settings = Settings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    client = LLMClient(settings)
    total_chunks = 0
    try:
        async with await psycopg.AsyncConnection.connect(
            dsn, row_factory=dict_row, connect_timeout=10
        ) as connection:
            for path in paths:
                source_hash = file_sha256(path)
                if not force:
                    status = await document_status(
                        connection,
                        path,
                        source_hash,
                        embedding_model=settings.embedding_model,
                    )
                    if status["source_match"]:
                        if status["embedding_match"]:
                            total_chunks += int(status["chunk_count"])
                            print(
                                f"document already indexed: {path.relative_to(PDF_DIR).as_posix()} "
                                f"(chunks={status['chunk_count']})"
                            )
                        else:
                            reembedded = await reembed_document(
                                connection,
                                path,
                                client,
                                settings.embedding_dimensions,
                            )
                            total_chunks += reembedded
                            print(
                                f"document re-embedded: {path.relative_to(PDF_DIR).as_posix()} "
                                f"(chunks={reembedded}, model={settings.embedding_model})"
                            )
                        continue
                chunks, source_hash = await parse_pdf(path, force=force)
                for chunk in chunks:
                    chunk.metadata["source_sha256"] = source_hash
                    chunk.metadata["embedding_model"] = client.settings.embedding_model
                await enhance_chunks(client, chunks, settings.ingest_concurrency)
                embeddings = await embed_chunks(client, chunks)
                await store_document(
                    connection, path, chunks, embeddings, settings.embedding_dimensions
                )
                total_chunks += len(chunks)
                table_chunks = sum(chunk.has_table for chunk in chunks)
                print(
                    f"document indexed: {path.relative_to(PDF_DIR).as_posix()} "
                    f"(pages={max(chunk.page_no for chunk in chunks)}, chunks={len(chunks)}, "
                    f"tables={table_chunks}, sha256={source_hash[:12]})"
                )
            await ensure_indexes(connection)
    finally:
        await client.aclose()
    usage = client.usage_tracker.snapshot()
    print(
        f"doc_chunks: PASS (documents={len(paths)}, chunks={total_chunks}, "
        f"total_tokens={usage.total_tokens}, calls={sum(usage.calls_by_model.values())})"
    )
    return total_chunks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Parse and index PDFs with Docling")
    parser.add_argument("--pdf", action="append", type=Path)
    parser.add_argument("--force", action="store_true")
    return parser


async def main() -> None:
    args = build_parser().parse_args()
    paths = [path.resolve() for path in args.pdf] if args.pdf else None
    await ingest_documents(pdf_paths=paths, force=args.force)


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
