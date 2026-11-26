CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_search;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS tablefunc;

SELECT format('CREATE ROLE agent_admin LOGIN PASSWORD %L', :'agent_admin_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_admin')\gexec

SELECT format('CREATE ROLE agent_readonly LOGIN PASSWORD %L', :'agent_readonly_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_readonly')\gexec

ALTER ROLE agent_admin WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'agent_admin_password';
ALTER ROLE agent_readonly WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'agent_readonly_password';

GRANT CONNECT, CREATE, TEMPORARY ON DATABASE :"database_name" TO agent_admin;
GRANT CONNECT ON DATABASE :"database_name" TO agent_readonly;

CREATE SCHEMA IF NOT EXISTS agent_system AUTHORIZATION agent_admin;
CREATE SCHEMA IF NOT EXISTS bird_financial AUTHORIZATION agent_admin;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CREATE ON SCHEMA public TO agent_admin;
GRANT USAGE ON SCHEMA public TO agent_readonly;

SET ROLE agent_admin;

CREATE TABLE IF NOT EXISTS agent_system.doc_chunks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    doc_id TEXT NOT NULL,
    doc_title TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    fiscal_period TEXT,
    page_no INTEGER NOT NULL CHECK (page_no > 0),
    section_title TEXT,
    content_raw TEXT NOT NULL,
    content_with_context TEXT NOT NULL,
    content_tokenized TEXT NOT NULL,
    has_table BOOLEAN NOT NULL DEFAULT FALSE,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    embedding vector(1024),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS doc_chunks_doc_id_idx
    ON agent_system.doc_chunks (doc_id);
CREATE INDEX IF NOT EXISTS doc_chunks_fiscal_period_idx
    ON agent_system.doc_chunks (fiscal_period);
CREATE INDEX IF NOT EXISTS doc_chunks_embedding_hnsw_idx
    ON agent_system.doc_chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS agent_system.schema_catalog (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    schema_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    ddl_text TEXT NOT NULL,
    summary_text TEXT NOT NULL,
    fk_relations JSONB NOT NULL DEFAULT '{}'::jsonb,
    enum_samples JSONB NOT NULL DEFAULT '{}'::jsonb,
    embedding vector(1024),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (schema_name, table_name)
);

CREATE INDEX IF NOT EXISTS schema_catalog_embedding_hnsw_idx
    ON agent_system.schema_catalog USING hnsw (embedding vector_cosine_ops);

REVOKE ALL ON SCHEMA agent_system FROM PUBLIC;
GRANT USAGE ON SCHEMA agent_system TO agent_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA agent_system TO agent_readonly;

REVOKE ALL ON SCHEMA bird_financial FROM PUBLIC;

GRANT USAGE ON SCHEMA bird_financial TO agent_readonly;

ALTER DEFAULT PRIVILEGES FOR ROLE agent_admin IN SCHEMA agent_system
    GRANT SELECT ON TABLES TO agent_readonly;
ALTER DEFAULT PRIVILEGES FOR ROLE agent_admin IN SCHEMA bird_financial
    GRANT SELECT ON TABLES TO agent_readonly;

RESET ROLE;
