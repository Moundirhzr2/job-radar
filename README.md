<div align="center">

# Job Radar

**A measured RAG that finds apprenticeships across France, and the companies that hire without posting.**

Personal project · Moundir Houazar · M1 Computer Science and Mobility, Université de Haute-Alsace

![Home page: France drawn in dots, one per area that is hiring, from the real offers](docs/home.png)

**21,000 live offers** · **local LLM**, no API key · **re-ranking on the GPU** · **measured on 571 judgments** · **MCP server and local agent**

</div>

## Why

I am looking for an apprenticeship in data and AI. Sending applications on big job boards rarely gets an answer, and in October 2026 France Travail listed no data apprenticeship at all within 100 km of Mulhouse. So I built the tool I needed: it reads official sources only, searches them in plain language, tells me how well my CV fits an offer, and shows the companies that take apprentices without publishing anything.

## How the search works

![Architecture: official sources, PostgreSQL with pgvector and PostGIS, a four-step search, a local web app](docs/architecture.svg)

![A search: the final order after re-ranking, with the places each offer gained](docs/search.png)

A request goes through five steps, each of which can be switched off to measure what it brings:

1. **Query rewriting, optional.** A language model turns "alternance data analyst" into a sentence describing the ideal offer, exact keywords in French and English, and the contract types, in a structure validated by Pydantic. A rule-based guard keeps the contract types written in the request: a small model once turned "alternance" into an internship search. With Claude it helped; with a local 2-4B model it hurt (see below), so it is off by default.
2. **Hybrid retrieval.** One SQL query keeps the offers within the radius (PostGIS), ranks them by meaning (multilingual-e5-large vectors in pgvector) and by words (French full-text search), and fuses both rankings with Reciprocal Rank Fusion. 0.6 s over 26,000 indexed offers.
3. **Re-ranking.** A multilingual cross-encoder (jina-reranker-v2) rereads each request and offer pair and reorders the top 50. It runs with ONNX Runtime on a GTX 1650: 50 offers in 4.8 s instead of 90 s on the CPU, with the same scores. The page shows the hybrid results first, then the refined order.
4. **School filter.** Many "apprenticeships" are ads from schools recruiting for their own programme. Readable rules (the name, the wording, an anonymous copy of a signed ad) mark them, and they go after the employers' offers, with a label. They are never hidden.
5. **Confidence threshold.** When the best offer scores below 0.4, the radar says it found nothing convincing instead of presenting a weak match as an answer.

Then comes the generation, the G of the RAG: a local model (qwen3.5:4b through Ollama) compares an offer with my CV. A small model fails when asked for everything at once, so the work is split:

1. **The model reads the offer alone** and lists what it asks for, citing line numbers. It cannot invent a quote, nor credit the offer with skills it saw in my CV.
2. **Code checks the list:** what the offer never writes is dropped, duplicates are merged, and a skill is "covered" only if my CV names it.
3. **The model finishes with what is left:** close experience, and a small project for the main gaps.

The page shows step 1 while step 3 is still running. The draft to the recruiter works the same way: each fact cites a line of my CV. Claude can replace the local model.

`radar explain "alternance data analyst"` prints what each step produced on a real search; one such trace is kept in `docs/rag-trace.md`.

## An agent that uses it

The radar is also an **MCP server**: an assistant such as Claude, or the local model through `radar agent`, gets four tools: search the offers, read one, compare it with my CV, list my applications. They only read: none can apply, write or send.

![One question to the agent: each call to the local model and each tool, with its duration](docs/trace.svg)

The agent loop is written out, without a framework. Code, not the model, holds the limits: six steps at most, never the same call twice, arguments checked against each tool's schema, and a warning when an offer number in the answer never came from a tool.

**Measured,** with fixed answers behind the tools so that the runs can be compared (qwen3.5:4b, each whole question asked three times):

| | Right |
|---|---:|
| First tool and its arguments, 20 questions | 19/20 |
| Exactly the right tools, 10 questions used to tune the agent | 27/30 |
| Exactly the right tools, 10 questions written afterwards | 30/30 |

What these runs and the traces found:

- **An offer could give orders.** A sentence planted in an offer made the model open my applications, whatever its instructions said. Now, once the text of an offer is read, that tool is closed by code. The rule covers this tool only: a planted text can still influence the wording of an answer.
- **A missing name was invented.** One tool returned an analysis without the company; the model made one up. The tool now returns it.
- **The model announced steps instead of doing them.** It is now told once to go on.
- **Two models fought for the 4 GB card.** The trace showed a re-ranking of 67 s instead of 5. Each model now leaves the card when its turn ends.

Ten questions are few, and the tools' answers were made up for the test. On real offers a full question takes one to two minutes on this laptop.

## Measured before trusted

![nDCG@10 by configuration: 0.35 for the hybrid search, 0.53 with re-ranking, 0.91 with the school filter](docs/results.svg)

Nine requests across France (data analyst, data engineer, AI, Python, web, cybersecurity, DevOps, BI, and data near Mulhouse, where nothing relevant exists). The best offers of every configuration were pooled and judged: 129 by me, 297 by an LLM following my written rules. Each judgment is kept in `eval/labels.json` with who made it. An offer posted by a school for its own programme counts as not relevant: to take it, I would have to enroll there.

| Configuration | nDCG@10 | MRR@10 | P@10 | Recall@50 |
|---|---:|---:|---:|---:|
| keywords only | 0.25 | 0.41 | 0.28 | 0.31 |
| vectors only | 0.36 | 0.53 | 0.25 | 0.82 |
| hybrid | 0.35 | 0.48 | 0.25 | 0.97 |
| hybrid + re-ranking | 0.53 | 0.61 | 0.41 | 0.97 |
| **hybrid + re-ranking + school filter (default)** | **0.91** | **0.94** | **0.62** | **0.97** |
| qwen3.5:2b rewrite + hybrid + re-ranking | 0.46 | 0.68 | 0.31 | 0.67 |
| qwen3.5:4b rewrite + hybrid + re-ranking | 0.45 | 0.68 | 0.30 | 0.60 |

What each step brings, with a 95% interval (paired bootstrap over the requests):

- **Hybrid** finds more (recall 0.82 → 0.97) but does not rank better than vectors alone.
- **Re-ranking:** +0.18 nDCG@10 [+0.07; +0.33].
- **School filter:** +0.38 [+0.22; +0.53], better on 8 requests out of 8.
- **Rewriting with a small local model hurts,** so it is off by default.
- **Threshold:** requests with an answer peaked at 0.66 or more, the one without never passed 0.29. 0.4 sits between.

### Does it hold on requests it has never seen?

I wrote the school rules after reading the judgments above, so 0.91 could be flattering. To check, eight new requests (Java, mobile, networks, embedded, data scientist, IT project manager, software testing, IT support) were committed before any result, and the search was not changed afterwards. Their 145 offers were judged blind, without knowing which configuration had found them.

| Configuration | nDCG@10 | MRR@10 | P@10 |
|---|---:|---:|---:|
| keywords only | 0.16 | 0.16 | 0.22 |
| vectors only | 0.51 | 0.49 | 0.16 |
| hybrid | 0.52 | 0.51 | 0.14 |
| hybrid + re-ranking | 0.65 | 0.66 | 0.24 |
| **hybrid + re-ranking + school filter (default)** | **0.90** | **0.90** | **0.31** |

- **The ranking holds:** 0.90 against 0.91. The school filter brings +0.26 [+0.07; +0.46] and never makes a request worse.
- **Re-ranking is not proven here:** +0.12 [-0.26; +0.48], better on 5 requests, worse on 2.
- **The threshold does not hold as well:** the only right data scientist offer scored 0.18, under the 0.4 limit, and the mobile request, which has no answer, reached 0.44.

**The limits:** an LLM made these 145 judgments, the same one that helped write the rules. Three of the requests have a single relevant offer, and mobile has none, so it does not count in the averages. Recall is left out: only the top 10 of each configuration was judged. The search ran over 33,809 offers, just before a refresh removed 12,669 that were no longer online, 6 of the 22 relevant ones among them.

### The generation

Eight offers, with the list of what each one asks for written before seeing any answer (`eval/requirements.json`). Same model, same card:

| | One big request | In steps |
|---|---:|---:|
| Listed skills the offer really asks for | 69% | **93%** |
| "Covered" skills the offer never asks for | 57% | **0%** |
| Skills of the offer that were found | 83% | **85%** |
| Time per offer | 73 s | **41 s** |

Two settings came from these same offers (the length of the list, the names of degrees), and eight offers are few. `radar eval fit` runs it again.

Speed also came from the card: left alone, Ollama kept 14 of 33 layers on the GPU and wrote 5 tokens/s. With all 33 it writes 28, and the re-ranker leaves the 4 GB card while the model answers.

## What it does

- **The map of what is hiring:** apprenticeships from France Travail and La bonne alternance (Hellowork, APEC, Meteojob…) across France, with or without a radius.
- **The hidden market:** 10,600 companies that take apprentices in computing without an offer, each with a link to apply.
- **My CV against an offer:** covered, to confirm, missing, and a weekend project for the main gaps.
- **A draft to the recruiter,** written in the offer's language; I read it, edit it and send it myself.
- **The same search on LinkedIn, Welcome to the Jungle, HelloWork and Indeed,** as prefilled links opened in my browser: the radar never reads those sites.
- **An agent and an MCP server:** the same radar, used by an AI assistant, read only.
- **A reply tracker:** one click when a company answers, then the reply rate, the average delay and who still has to answer.

![The reply tracker, shown with made-up companies](docs/tracker.png)

![The companies that take apprentices without an offer, closest first, with a link to apply](docs/employers.png)

## Run it

```bash
docker compose up -d --wait          # PostgreSQL 17 + PostGIS + pgvector
uv sync
ollama pull qwen3.5:4b               # the local language model (or set a Claude key)
$env:RADAR_LLM = "ollama:qwen3.5:4b"

uv run radar lba                     # La bonne alternance: offers and recruiting companies
uv run radar francetravail --france --kind apprenticeship
uv run radar index                   # vectors of the new offers, on the GPU when there is one
uv run radar web                     # http://127.0.0.1:8000
```

Ask the local agent, or plug the radar into an assistant that speaks MCP (`radar web` must be running):

```bash
uv run radar agent "Find 3 data apprenticeships in Lyon and tell me what I am missing for the best one"
```

```json
{ "mcpServers": { "job-radar": { "command": "uv", "args": ["--directory", "C:/path/to/job-radar", "run", "radar", "mcp"] } } }
```

With a hosted assistant, what the tools return (offers, the analysis of the CV, the list of applications) is sent to it; with `radar agent` nothing leaves the computer.

To see the traces: `docker compose --profile trace up -d`, set `OTEL_EXPORTER_OTLP_ENDPOINT` to `http://127.0.0.1:4318`, then open `http://127.0.0.1:16686`.

`scripts\install-refresh-task.ps1` refreshes everything every night at 4:00. Other commands: `radar search`, `radar explain`, `radar fit`, `radar draft`, `radar eval pool | page | import | score | fit | agent | agent-runs`.

### The demo, in one container

```bash
docker build -f demo/Dockerfile -t job-radar-demo .
docker run --rm -p 127.0.0.1:7860:7860 job-radar-demo     # http://127.0.0.1:7860
```

The same search, on 77 invented offers and an invented CV: no key, no graphics card, no personal data. The two models run in their published 8-bit versions, 0.9 GB instead of 3.4: on 12 requests, the first offer stayed the same 10 times. The analyses were written in advance by the local model. Visitors can change nothing, and the demo refuses to start on a database that holds real offers.

## Rules

Official APIs and data published by the companies only. No scraping of job boards or LinkedIn, no collection of personal email addresses, `robots.txt` respected. Nothing is invented on a CV and nothing is sent automatically: the tool prepares, I apply. The CV stays in `data/`, outside the repository.

## Tests

```bash
docker compose up -d --wait && uv run pytest
```

205 tests: the sources and their failures, the hours rules for student jobs, the hybrid SQL search on a real PostgreSQL, the re-ranking, the school rules, the reply tracker, the local LLM against a fake Ollama server, the quote checks, the MCP tools and the agent loop with a scripted model, the web API and the evaluation. GitHub Actions runs them on every push.

## Files

| Path | What it holds |
|---|---|
| `src/job_radar/sources/` | France Travail, La bonne alternance, La Bonne Boîte, company directory, career sites |
| `src/job_radar/search.py` | the hybrid SQL query (pgvector, full text, PostGIS, RRF) |
| `src/job_radar/rewrite.py`, `llm.py` | query rewriting, local or Claude, with the contract guard |
| `src/job_radar/rerank.py`, `embed.py` | the local models and where they run (GPU or CPU) |
| `src/job_radar/pipeline.py`, `explain.py` | the five steps, and the step-by-step trace |
| `src/job_radar/schools.py` | the rules that recognise an ad posted by a school |
| `src/job_radar/local_fit.py` | the CV against an offer, in steps for a small model |
| `src/job_radar/fit.py`, `draft.py` | CV against an offer, draft to the recruiter, quote checks |
| `src/job_radar/mcp_server.py`, `agent.py` | the read-only tools, and the loop of the local agent |
| `src/job_radar/telemetry.py` | OpenTelemetry traces: durations and tokens, never the texts |
| `src/job_radar/evaluate.py`, `judge_page.*` | pooling, blind judging page, nDCG / MRR / P@10 / recall |
| `src/job_radar/web/` | FastAPI and the page (Leaflet map, French and English) |
| `src/job_radar/demo/`, `demo/` | the public demo: invented data, its container |
| `eval/` | the requests and the judgments, with who judged and why |
| `DESIGN.md` | the interface: colours, type, motion |
| `PLAN.md` | product, sources, decisions and roadmap (in French) |
