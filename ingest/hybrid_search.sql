CREATE OR REPLACE FUNCTION agent_system.hybrid_search(
    p_query_tokenized TEXT,
    p_query_embedding VECTOR(1024),
    p_doc_type TEXT DEFAULT NULL,
    p_fiscal_period TEXT DEFAULT NULL,
    p_bm25_limit INTEGER DEFAULT 20,
    p_vector_limit INTEGER DEFAULT 20,
    p_rrf_k INTEGER DEFAULT 60,
    p_corpus_scope TEXT DEFAULT NULL
)
RETURNS TABLE (
    chunk_id BIGINT,
    rrf_score DOUBLE PRECISION,
    bm25_rank INTEGER,
    vector_rank INTEGER
)
LANGUAGE SQL
STABLE
AS $$
WITH filtered AS (
    SELECT id, content_tokenized, embedding
    FROM agent_system.doc_chunks
    WHERE (p_doc_type IS NULL OR doc_type = p_doc_type)
      AND (p_fiscal_period IS NULL OR fiscal_period = p_fiscal_period)
      AND (
          p_corpus_scope IS NULL
          OR (p_corpus_scope = 'public_report' AND doc_type = 'annual_report')
          OR (p_corpus_scope = 'internal' AND doc_type IN ('metric_manual', 'quarterly_review', 'business_document'))
      )
),
bm25_ranked AS (
    SELECT id, paradedb.score(id) AS score
    FROM agent_system.doc_chunks
    WHERE (p_doc_type IS NULL OR doc_type = p_doc_type)
      AND (p_fiscal_period IS NULL OR fiscal_period = p_fiscal_period)
      AND (
          p_corpus_scope IS NULL
          OR (p_corpus_scope = 'public_report' AND doc_type = 'annual_report')
          OR (p_corpus_scope = 'internal' AND doc_type IN ('metric_manual', 'quarterly_review', 'business_document'))
      )
      AND content_tokenized &&& p_query_tokenized
    ORDER BY score DESC
    LIMIT p_bm25_limit
),
bm25 AS (
    SELECT id, ROW_NUMBER() OVER (ORDER BY score DESC)::INTEGER AS rank
    FROM bm25_ranked
),
vector_ranked AS (
    SELECT id, embedding <=> p_query_embedding AS distance
    FROM filtered
    WHERE embedding IS NOT NULL
    ORDER BY distance ASC
    LIMIT p_vector_limit
),
vector AS (
    SELECT id, ROW_NUMBER() OVER (ORDER BY distance ASC)::INTEGER AS rank
    FROM vector_ranked
)
SELECT
    COALESCE(bm25.id, vector.id) AS chunk_id,
    COALESCE(1.0 / (p_rrf_k + bm25.rank), 0.0)
        + COALESCE(1.0 / (p_rrf_k + vector.rank), 0.0) AS rrf_score,
    bm25.rank AS bm25_rank,
    vector.rank AS vector_rank
FROM bm25
FULL OUTER JOIN vector USING (id)
ORDER BY rrf_score DESC, chunk_id;
$$;

GRANT EXECUTE ON FUNCTION agent_system.hybrid_search(
    TEXT, VECTOR(1024), TEXT, TEXT, INTEGER, INTEGER, INTEGER, TEXT
) TO agent_readonly;
