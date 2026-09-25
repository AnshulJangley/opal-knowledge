# Agentic RAG with Knowledge Graph

Agentic knowledge retrieval redefined with an AI agent system that combines traditional RAG (vector search) with knowledge graph capabilities to analyze and provide insights about big tech companies and their AI initiatives. The system uses PostgreSQL with pgvector for semantic search and Neo4j with Graphiti for temporal knowledge graphs. The goal is to create Agentic RAG at its finest.

Built with:

- Pydantic AI for the AI Agent Framework
- Graphiti for the Knowledge Graph
- Postgres with PGVector for the Vector Database
- Neo4j for the Knowledge Graph Engine (Graphiti connects to this)
- FastAPI for the Agent API

## Overview

This system includes three main components:

1. **Document Ingestion Pipeline**: Processes markdown documents using semantic chunking and builds both vector embeddings and knowledge graph relationships
2. **AI Agent Interface**: A conversational agent powered by Pydantic AI that can search across both vector database and knowledge graph
3. **Streaming API**: FastAPI backend with real-time streaming responses and comprehensive search capabilities

## Prerequisites

- Python 3.11 or higher
- PostgreSQL database (such as Neon)
- Neo4j database (for knowledge graph)
- LLM Provider API key (OpenAI, Ollama, Gemini, etc.)

### Keycloak SSO

The RAG API supports optional Keycloak OIDC bearer-token validation. Create a
Keycloak realm and a confidential client named `agentic-rag`, then configure
the client audience mapper to emit `agentic-rag` in the access token. Copy
`.env.example` to `.env` and set `OIDC_ISSUER`, `OIDC_AUDIENCE`, and optionally
`OIDC_REQUIRED_ROLES`.

When `OIDC_ISSUER` is set, the API protects chat, search, document, graph, and
session endpoints. It validates the token signature through the Keycloak JWKS
endpoint, issuer, audience, expiry, and optional realm/client roles. The health
endpoint and local UI remain public so operators can see service status.

Keycloak should connect to LDAP/Active Directory through User Federation. The
applications consume OIDC tokens and do not connect to LDAP directly. opal
in this checkout still uses session API-key authentication, so place an
OIDC-aware reverse proxy such as oauth2-proxy or Traefik in front of opal,
or add OIDC support to its Agent Server, before claiming unified SSO.

## Installation

### 1. Set up a virtual environment

```bash
# Create and activate virtual environment
python -m venv venv       # python3 on Linux
source venv/bin/activate  # On Linux/macOS
# or
venv\Scripts\activate     # On Windows
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Set up required tables in Postgres

Execute the SQL in `sql/schema.sql` to create all necessary tables, indexes, and functions.

Be sure to change the embedding dimensions on lines 31, 67, and 100 based on your embedding model. OpenAI's text-embedding-3-small is 1536 and nomic-embed-text from Ollama is 768 dimensions, for reference.

Note that this script will drop all tables before creating/recreating!

### 4. Set up Neo4j

You have a couple easy options for setting up Neo4j:

#### Option A: Using Local-AI-Packaged (Simplified setup - Recommended)
1. Clone the repository: `git clone https://github.com/coleam00/local-ai-packaged`
2. Follow the installation instructions to set up Neo4j through the package
3. Note the username and password you set in .env and the URI will be bolt://localhost:7687

#### Option B: Using Neo4j Desktop
1. Download and install [Neo4j Desktop](https://neo4j.com/download/)
2. Create a new project and add a local DBMS
3. Start the DBMS and set a password
4. Note the connection details (URI, username, password)

### 5. Configure environment variables

Create a `.env` file in the project root:

```bash
# Database Configuration (example Neon connection string)
DATABASE_URL=postgresql://username:password@ep-example-12345.us-east-2.aws.neon.tech/neondb

# Neo4j Configuration  
NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=your_password

# LLM Provider Configuration (choose one)
LLM_PROVIDER=openai
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=sk-your-api-key
LLM_CHOICE=gpt-4.1-mini

# Embedding Configuration
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=https://api.openai.com/v1
EMBEDDING_API_KEY=sk-your-api-key
EMBEDDING_MODEL=text-embedding-3-small

# Ingestion Configuration
INGESTION_LLM_CHOICE=gpt-4.1-nano  # Faster model for processing

# Application Configuration
APP_ENV=development
LOG_LEVEL=INFO
APP_PORT=8058
```

For other LLM providers:
```bash
# Ollama (Local)
LLM_PROVIDER=ollama
LLM_BASE_URL=http://localhost:11434/v1
LLM_API_KEY=ollama
LLM_CHOICE=qwen2.5:14b-instruct

# OpenRouter
LLM_PROVIDER=openrouter
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=your-openrouter-key
LLM_CHOICE=anthropic/claude-3-5-sonnet

# Gemini
LLM_PROVIDER=gemini
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta
LLM_API_KEY=your-gemini-key
LLM_CHOICE=gemini-2.5-flash
```

## Quick Start

### Local Workbench

The API also serves a local Documents and Knowledge Graph workbench.
opal is the primary chat and agent interface. opal uses the same
FastAPI process for document inspection and graph exploration, and does not
load frontend assets from a CDN.
Start it after installing the Python dependencies and configuring PostgreSQL,
Neo4j, and the OpenAI-compatible model endpoints:

```bash
python -m pip install -r requirements.txt
APP_PORT=8058 python -m agent.api
```

Open `http://localhost:8058/`. The Graph tab reads `/graph` and supports entity
search, type filters, node inspection, relationship navigation, and a link back
to Chat. The Documents tab reads `/documents` and `/documents/{document_id}`.

For an air-gapped deployment, point `LLM_BASE_URL` and `EMBEDDING_BASE_URL` at
local OpenAI-compatible services such as Ollama or vLLM. Keep the API, Postgres,
and Neo4j services on the private network.

### Model Auto-Selection Router

`router/` is a local OpenAI-compatible proxy that sits between clients
(the opal UI and agent) and Ollama. It classifies each request — code,
general, vision, reasoning — and forwards it to the model registered for
that category, so one endpoint serves every task type with the right
model.

Classification reads **the user's own request**, not the conversation: an
assistant's earlier reply and the text of an attached document are context,
and classifying them made the route depend on what had been said before
rather than on what was being asked. It also matches **intent, not
vocabulary** — an action applied to an artifact, a language or tool name, or
a file path — because a bare domain noun ("the functions of a network
switch") is ordinary prose, not a request to write code.

```bash
python -m router
```

The router listens on `http://127.0.0.1:8060/v1`. Point any
OpenAI-compatible client at it; the requested model name is ignored
unless it exactly matches a registered model (which acts as an override).

- Live routing dashboard: `http://127.0.0.1:8060/`
- Recent decisions (JSON): `GET /router/decisions`
- Registry + available models: `GET /router/models`
- Hot-add a model (after `ollama pull`): `POST /router/models` with
  `{"category": "code", "model": "qwen2.5-coder:7b"}`

The category-to-model mapping lives in `router/models.json`. Adding a
new open-weight model is `ollama pull <model>` plus one registry entry —
no code change. Routing decisions are appended to
`router/decisions.jsonl` (JSONL), which is the audit trail for the
auto-selection demo.

### 1. Prepare Your Documents

Add your markdown documents to the `documents/` folder:

```bash
mkdir -p documents
```

```bash
cp -r big_tech_docs/* documents/
```
This includes 21 detailed documents about major tech companies and their AI initiatives. Be aware that processing all these files into the knowledge graph will take significant time (potentially 30+ minutes) due to the computational complexity of entity extraction and relationship building.

### 2. Run Document Ingestion

**Important**: You must run ingestion first to populate the databases before the agent can provide meaningful responses.

```bash
# Basic ingestion with semantic chunking
python -m ingestion.ingest

# Clean existing data and re-ingest everything
python -m ingestion.ingest --clean

# Custom settings for faster processing (no knowledge graph)
python -m ingestion.ingest --chunk-size 800 --no-semantic --verbose
```

The ingestion process will:
- Parse and semantically chunk your documents
- Generate embeddings for vector search
- Extract entities and relationships for the knowledge graph
- Store everything in PostgreSQL and Neo4j

NOTE that this can take a while because knowledge graphs are very computationally expensive!

### 3. Configure Agent Behavior (Optional)

Before running the API server, you can customize when the agent uses different tools by modifying the system prompt in `agent/prompts.py`. The system prompt controls:
- When to use vector search vs knowledge graph search
- How to combine results from different sources
- The agent's reasoning strategy for tool selection

### 4. Start the API Server (Terminal 1)

```bash
# Start the FastAPI server
python -m agent.api

# Server will be available at http://localhost:8058
```

### 5. Use the Command Line Interface (Terminal 2)

The CLI provides an interactive way to chat with the agent and see which tools it uses for each query.

```bash
# Start the CLI in a separate terminal from the API (connects to default API at http://localhost:8058)
python cli.py

# Connect to a different URL
python cli.py --url http://localhost:8058

# Connect to a specific port
python cli.py --port 8080
```

#### CLI Features

- **Real-time streaming responses** - See the agent's response as it's generated
- **Tool usage visibility** - Understand which tools the agent used:
  - `vector_search` - Semantic similarity search
  - `graph_search` - Knowledge graph queries
  - `hybrid_search` - Combined search approach
- **Session management** - Maintains conversation context
- **Color-coded output** - Easy to read responses and tool information

#### Example CLI Session

```
🤖 Agentic RAG with Knowledge Graph CLI
============================================================
Connected to: http://localhost:8058

You: What are Microsoft's AI initiatives?

🤖 Assistant:
Microsoft has several major AI initiatives including...

🛠 Tools Used:
  1. vector_search (query='Microsoft AI initiatives', limit=10)
  2. graph_search (query='Microsoft AI projects')

────────────────────────────────────────────────────────────

You: How is Microsoft connected to OpenAI?

🤖 Assistant:
Microsoft has a significant strategic partnership with OpenAI...

🛠 Tools Used:
  1. hybrid_search (query='Microsoft OpenAI partnership', limit=10)
  2. get_entity_relationships (entity='Microsoft')
```

#### CLI Commands

- `help` - Show available commands
- `health` - Check API connection status
- `clear` - Clear current session
- `exit` or `quit` - Exit the CLI

### 6. Test the System

#### Health Check
```bash
curl http://localhost:8058/health
```

#### Chat with the Agent (Non-streaming)
```bash
curl -X POST "http://localhost:8058/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "What are Google'\''s main AI initiatives?"
  }'
```

#### Streaming Chat
```bash
curl -X POST "http://localhost:8058/chat/stream" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Compare Microsoft and Google'\''s AI strategies",
  }'
```

## How It Works

### The Power of Hybrid RAG + Knowledge Graph

This system combines the best of both worlds:

**Vector Database (PostgreSQL + pgvector)**:
- Semantic similarity search across document chunks
- Fast retrieval of contextually relevant information
- Excellent for finding documents about similar topics

**Knowledge Graph (Neo4j + Graphiti)**:
- Temporal relationships between entities (companies, people, technologies)
- Graph traversal for discovering connections
- Perfect for understanding partnerships, acquisitions, and evolution over time

**Intelligent Agent**:
- Automatically chooses the best search strategy
- Combines results from both databases
- Provides context-aware responses with source citations

### Example Queries

The system excels at queries that benefit from both semantic search and relationship understanding:

- **Semantic Questions**: "What AI research is Google working on?" 
  - Uses vector search to find relevant document chunks about Google's AI research

- **Relationship Questions**: "How are Microsoft and OpenAI connected?"
  - Uses knowledge graph to traverse relationships and partnerships

- **Temporal Questions**: "Show me the timeline of Meta's AI announcements"
  - Leverages Graphiti's temporal capabilities to track changes over time

- **Complex Analysis**: "Compare the AI strategies of FAANG companies"
  - Combines vector search for strategy documents with graph traversal for competitive analysis

### Why This Architecture Works So Well

1. **Complementary Strengths**: Vector search finds semantically similar content while knowledge graphs reveal hidden connections

2. **Temporal Intelligence**: Graphiti tracks how facts change over time, perfect for the rapidly evolving AI landscape

3. **Flexible LLM Support**: Switch between OpenAI, Ollama, OpenRouter, or Gemini based on your needs

4. **Production Ready**: Comprehensive testing, error handling, and monitoring

## API Documentation

Visit http://localhost:8058/docs for interactive API documentation once the server is running.

### Ingestion over the API

Documents can be ingested without leaving the chat UI (opal drives
these endpoints via the `opal-knowledge` skill):

- `POST /documents/ingest` — upload one file (multipart `file` field):
  markdown/plain text (`.md` / `.markdown` / `.txt`) is read directly; scanned
  PDFs and images (`.pdf` / `.png` / `.jpg` / `.jpeg` / `.tif` / `.tiff` /
  `.bmp` / `.webp`) are OCR'd to text first. The file is saved to `documents/`
  and ingested into the vector store and knowledge graph.
- `POST /documents/ingest/folder` — JSON body `{"folder": "big_tech_docs"}`;
  ingests every supported file in a folder inside the repo (scanned PDFs and
  images in the folder are OCR'd on read).

One ingestion runs at a time (concurrent requests get `409`). Both return
per-document counts of chunks, entities, and graph relationships.

### Scanned documents and OCR

opal's venv has no PDF/image libraries and the deployment is air-gapped,
so scanned material is OCR'd by local engines only, auto-selected in a
fidelity-ranked chain (override with `OCR_ENGINE=auto|win|tesseract|moondream`):

1. **`win`** — Windows OCR (`Windows.Media.Ocr`) plus PDF page rendering
   (`Windows.Data.Pdf`), driven by `ocr_helper.ps1` at the repo root. Built
   into Windows 11, zero install. This is the only engine that can rasterize
   PDF pages, so it is what makes scanned PDFs ingestable.
2. **`tesseract`** — the Tesseract CLI (images only), if installed.
3. **`moondream`** — Ollama's moondream vision model (images only), reached
   through `OCR_BASE_URL` (default the model router
   `http://127.0.0.1:8060/v1`; it falls back to direct Ollama if the router
   is not answering).

OCR'd documents are tagged `{"ocr": true, "ocr_engine": ..., "ocr_pages": ...}`
in their metadata; the extracted text flows through the same
chunk/embed/graph path as any markdown document, so scanned pages become
vector-searchable and appear in the graph.

Caveats: the `win` engine depends on an installed Windows OCR language pack
(English on a single-language Windows 11 is expected); without a raster
backend, PDFs fail with a clear error rather than indexing nothing.
`moondream` is the guaranteed-present fallback but is weaker on dense printed
pages and tables — prefer print-quality scans and the `win`/`tesseract`
engines for text that must be retrieved verbatim. Understanding scanned
*drawings* is a vision task, not text indexing, and is out of scope for
ingestion.

### Knowledge-graph build mode: `GRAPH_BUILD_MODE`

Document ingestion writes to Neo4j in one of two modes, selected by the
`GRAPH_BUILD_MODE` environment variable:

- **`rule` (default)** — deterministic and **LLM-free**, so it works on the
  bundled `qwen2.5-coder:0.5b` model. The keyword extractor already runs
  during ingestion and tags each chunk with entities
  (`companies` / `people` / `technologies` / `locations`). In rule mode those
  entities are written straight to Neo4j: one `:Document` node per source
  file, `:Entity` nodes carrying a `Company` / `Person` / `Technology` /
  `Location` label, `MENTIONS` edges from the document to each entity, and
  `RELATES_TO` edges between entities that co-occur in the same chunk.
  Node/edge uuids are deterministic, so re-ingesting a document merges rather
  than duplicating. This is why the graph workbench populates on a model that
  cannot drive Graphiti.
- **`graphiti`** — the original temporal LLM path (`Graphiti.add_episode`).
  It produces richer, time-aware facts, but **requires a model large enough
  to reliably emit Graphiti's structured JSON**. The bundled 0.5B model
  cannot: edge extraction times out or returns unparseable JSON, every
  episode errors, and the graph stays empty. Set `GRAPH_BUILD_MODE=graphiti`
  after pulling a bigger model on Ollama (e.g. `qwen2.5:14b`).

```bash
# current small-model default (also the implicit default)
GRAPH_BUILD_MODE=rule
# switch after pulling a bigger model
GRAPH_BUILD_MODE=graphiti
```

Note: rule mode feeds the graph **view** and co-occurrence relationships; it
does not create Graphiti's `Episodic`/fact nodes, so graph *semantic* search
(`/search/graph`, Graphiti's hybrid search) returns little in rule mode.
Vector (`/search/vector`) and hybrid (`/search/hybrid`) search are
unaffected — they read PostgreSQL/pgvector. If you rely on graph semantic
search, run `graphiti` mode with a capable model.

### Local-model note: Graphiti max_tokens (vendored patch)

Relevant only when `GRAPH_BUILD_MODE=graphiti`. Graphiti's edge extraction
hardcodes a 16384-token LLM budget
(`graphiti_core/utils/maintenance/edge_operations.py`). Small local models
that fail to emit parseable JSON in one shot loop until the budget is
exhausted, then error. Two changes keep small models usable while they are
being pointed at Graphiti:

- `agent/graph_utils.py` passes `LLM_MAX_TOKENS` (default 2048) into both
  `LLMConfig` and the `OpenAIClient` constructor (the constructor parameter
  overrides the config and must be set explicitly).
- A **vendored patch** in the installed `graphiti_core` (see above path)
  caps `extract_edges` to the client's configured max tokens. If the venv
  is rebuilt, re-apply it, or upgrade to a Graphiti release that respects
  client max_tokens.

With the bundled 0.5B model the `rule` mode above is the reliable path;
Graphiti structured extraction is not usable at that size.

## Key Features

- **Hybrid Search**: Seamlessly combines vector similarity and graph traversal
- **Temporal Knowledge**: Tracks how information changes over time
- **Streaming Responses**: Real-time AI responses with Server-Sent Events
- **Flexible Providers**: Support for multiple LLM and embedding providers
- **Semantic Chunking**: Intelligent document splitting using LLM analysis
- **Production Ready**: Comprehensive testing, logging, and error handling

## Project Structure

```
agentic-rag-knowledge-graph/
├── agent/                  # AI agent and API
│   ├── agent.py           # Main Pydantic AI agent
│   ├── api.py             # FastAPI application
│   ├── providers.py       # LLM provider abstraction
│   └── models.py          # Data models
├── ingestion/             # Document processing
│   ├── ingest.py         # Main ingestion pipeline
│   ├── chunker.py        # Semantic chunking
│   └── embedder.py       # Embedding generation
├── router/                # Model auto-selection proxy (OpenAI-compatible)
│   ├── main.py           # FastAPI proxy: /v1/chat/completions, /v1/embeddings
│   ├── classifier.py     # Task classification (code / general / vision / reasoning)
│   ├── registry.py       # Category-to-model registry (models.json)
│   └── dashboard.py      # Live routing dashboard served at /
├── sql/                   # Database schema
├── documents/             # Your markdown files
└── tests/                # Comprehensive test suite
```

## Running Tests

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=agent --cov=ingestion --cov-report=html

# Run specific test categories
pytest tests/agent/
pytest tests/ingestion/
```

## Troubleshooting

### Common Issues

**Database Connection**: Ensure your DATABASE_URL is correct and the database is accessible
```bash
# Test your connection
psql -d "$DATABASE_URL" -c "SELECT 1;"
```

**Neo4j Connection**: Verify your Neo4j instance is running and credentials are correct
```bash
# Check if Neo4j is accessible (adjust URL as needed)
curl -u neo4j:password http://localhost:7474/db/data/
```

**No Results from Agent**: Make sure you've run the ingestion pipeline first
```bash
python -m ingestion.ingest --verbose
```

**LLM API Issues**: Check your API key and provider configuration in `.env`

---

Built with ❤️ using Pydantic AI, FastAPI, PostgreSQL, and Neo4j.