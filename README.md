# Strategic Council

A LangGraph workflow where several LLM roles argue about a project idea before it becomes a specification. One role drafts a concept, the next ones attack it, check it against Google Search and recalculate the numbers, and the user approves the result or sends it back.

The backend is FastAPI with Server-Sent Events, the models are Gemini through `google-genai`. Prompts and the interface are in Russian.

## How the graph works

```mermaid
flowchart TD
    START([start]) --> clarification_check
    clarification_check -->|input is too vague| clarify_interrupt
    clarification_check --> director
    clarify_interrupt --> director
    director --> critic
    critic --> realist
    realist --> validator
    validator --> synthesizer
    synthesizer --> audit_gate
    audit_gate --> review
    review -->|approved| END([end])
    review -->|edits| clarification_check
    critic & realist -->|first rejection| director
    critic & realist -->|second rejection| synthesizer
    critic & realist -->|constraints conflict| conflict_interrupt
    conflict_interrupt --> director
    synthesizer -->|aborted| END
```

| Node | What it does |
|---|---|
| `clarification_check` | Decides if the task is clear enough, starts the facts ledger |
| `director` | Drafts the concept |
| `critic` | Looks for wrong assumptions and returns a verdict |
| `realist` | Checks prices, laws and competitors with Google Search |
| `validator` | Runs calculations with Gemini code execution |
| `synthesizer` | Writes the final specification |
| `audit_gate` | Checks the specification with plain code, then with a separate LLM call |
| `clarify_interrupt`, `conflict_interrupt`, `review` | Pause and wait for the user |

The critic and the realist start their answers with a verdict. `FATAL_REJECT` sends the concept back to the director once. A second rejection ends the run, so the agents cannot loop forever and burn tokens.

Facts are collected in one ledger with IDs: `U1` came from the user, `S1` from search, `A1` from a calculation that ran without errors. The audit step flags any reference in the specification that has no entry there.

## Pausing and resuming

The three pause nodes call `interrupt()` and never call the LLM. LangGraph runs a node again from its first line after a pause, so an LLM call in the same node would be paid for twice.

`AsyncSqliteSaver` stores the state after each step under the session's `thread_id`. The user's answer goes back in as `Command(resume=...)`, and this still works after a server restart.

## Streaming

`run_graph_worker` in `backend/app.py` iterates over `graph.astream(stream_mode="updates")` and puts events into an `asyncio.Queue`. The `/api/council/stream/{thread_id}` endpoint sends them to the browser. The stop button cancels the task together with the pending Gemini request.

Every LLM call is written to `ledger.jsonl` with its token count and an estimated cost, based on the prices in `backend/config.py`.

## Requirements

- Python 3.13. This is the version it was developed and tested on; others are untested.
- Access to Gemini, one of:
  - an API key from [Google AI Studio](https://aistudio.google.com/apikey)
  - a Google Cloud project with Vertex AI enabled and the [gcloud CLI](https://cloud.google.com/sdk/docs/install) installed
- An internet connection for Gemini calls.

There is no database to install (SQLite ships with Python) and no front-end build step. Gemini calls are billed to your own account: one small task on the economy preset came to about $0.09 by the app's own estimate.

## Running it

The commands are for Windows PowerShell. From the project folder, install the packages and create the settings file:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

On Linux or macOS activate with `source .venv/bin/activate` and use `cp` instead of `copy`.

Open `.env` and fill in one of these:

- `GEMINI_API_KEY` if you have an API key
- `GOOGLE_CLOUD_PROJECT` for Vertex AI, after running `gcloud auth application-default login`

Start the server and open http://localhost:8000:

```powershell
python -m uvicorn backend.app:app --port 8000
```

Sessions are saved in the `storage/` folder, which is created on first use.

Tests use a mocked Gemini client and need no key:

```powershell
pip install pytest pytest-asyncio httpx
python -m pytest tests
```

## Limitations

- There are no quality evals yet, so I can't show numbers that the council beats a single prompt.
- It is a local tool for one user. There is no authentication, so don't expose the port.
- Search and code execution are Gemini's built-in tools. The project has no custom function calling.
