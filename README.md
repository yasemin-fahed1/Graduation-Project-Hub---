# Graduation Project Hub — v3
Existing Flask / Jinja / SQLite academic workspace, upgraded in place (December 2026).
See the Arabic delivery report, `DEVELOPMENT_REPORT_AR.md`, and the complete file manifest,
`CHANGE_MANIFEST.txt`. The original v2 Arabic report remains as historical documentation.

## Start the application
Python 3.10+; Python 3.12 was used for the integration tests. Extract the entire archive,
open the `eng_pro/pro/Graduation_Project_Hub` directory, and keep the `database` and `uploads`
folders next to app.py.

```bash
python -m venv venv
# Windows PowerShell:
venv\Scripts\Activate.ps1
# macOS/Linux (instead of the Windows command):
source venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000/ in a browser. Use your existing accounts; no demo users or
passwords are included. A student can register directly. Admin/doctor registration still
requires operator-defined invitation codes:

```powershell
$env:SECRET_KEY="your-long-random-secret"
$env:ADMIN_INVITE_CODE="your-private-code"
$env:DOCTOR_INVITE_CODE="your-private-code"
python app.py
```

Set corresponding environment variables with `export` in Bash. With no SECRET_KEY,
the development process generates a random session key (sessions expire on restart).
Use a stable private key in deployments.

## Data migration and backup
The delivered SQLite database is the original database upgraded using an additive,
versioned migration, not a replacement dataset. All original row IDs, project names,
user accounts, and uploaded files are preserved. The migration is in enhancements.py,
called by init_db() in app.py. It is idempotent and uses a transaction.

To upgrade **your own newer copy** of the original project, stop the application and back
up your current database/hub.db and uploads directory privately. Copy the updated source
and static/template files into the original folder, **not** the provided database over
your own newer database. Then run:

```bash
python -c "from app import init_db; init_db()"
python app.py
```

The migration adds task description, received date, account assignment and deletion
marker; phase description, progress, and deletion marker; note title/type, writer ID/role
and deletion marker; proposal fields and analysis JSON; and actual progress snapshots.
Existing milestones lacking measured progress retain NULL except recorded completions.
Tasks and notes with ambiguous legacy names retain original text. Deleting a task,
milestone or note is a soft delete; it disappears from the UI and analytics without
erasing the original record. There is no UI restore function.

## Roles
- Student: own and team projects, assigned/team tasks, timeline and notes; private draft
  creation, editing and submission; changes requested by supervisors can be resubmitted.
- Doctor: assigned project workspaces, own notes, evaluation and progress. Unassigned
  pending ideas are a review queue; reviewing one assigns the doctor. Other doctors'
  projects cannot be administered. Archive/similarity, public ranking and favorites
  retain the existing cross-project discovery behavior (drafts are excluded).
- Admin: submitted projects, archive, tasks, phases, notes, analytics, account/data-entry
  features, and explicit doctor assignment through Idea Reviews.

Note: the original SQLite file includes projects historically assigned to an admin and
unassigned projects. Those assignments are preserved; an admin can explicitly select a
doctor from Idea Reviews. Archived projects without a student account must be linked
through Data Entry Center rather than inventing an owner.

## Idea guide and local Ollama analysis
Local evidence mode uses input-driven, explainable evidence coverage scores, project type
and keyword-specific recommendations, and the existing multilingual TF-IDF similarity
ranker. It is not a generative AI model or proof of quality/plagiarism. Proposals,
analysis and downloadable Arabic/English PDF reports are retained in the existing
project workflow. For model-based analysis use **Analyze with Ollama**, which calls
the local Llama 3.2 service; no external provider or API key is needed. If Ollama is
unavailable, the local evidence-based result remains available.

## Data entry
The admin-only archive supports manual projects, existing or manual student/supervisor
names, registered team membership, CSV import/export and account linking. Required CSV
columns: student_email,title,category,description. Optional: technology,academic_year,
supervisor_email,team_emails (semicolon-separated),status. Use the existing template download.
Existing user uploads and presentation video are retained.

## Run tests
```bash
python -m unittest discover -s tests -v
```
Tests clone database/uploads into disposable temporary directories. Test accounts,
test submissions, and simulated AI responses never enter the supplied database.
The new tests cover validation, per-role authorization, migration preservation,
task history, draft privacy, analysis and PDF exports. See the report for scope.
The existing development server is not a production deployment: use HTTPS,
secure configuration, backups, rate limits, file scanning and a production WSGI server.

## Upload a complete project folder (December 2026 update)

The Project Files screen still supports individual uploads. To submit a complete
project, open **Upload Folder**, choose the project and directory, and submit.
All selected file paths are retained in a single ZIP bundle. No uploaded source
code is executed. Authorized users can download the bundle using **Download ZIP**.

Folder selection depends on the device/browser. For browsers without directory
selection, or if you need to retain empty subdirectories, compress the project
directory on your device and use **Upload Folder ZIP**. It validates the archive
without extracting it and preserves the archive's names and directory entries.
Do not include credentials, private keys, caches, virtual environments, executable
binaries, repository metadata or other unrelated files. The server rejects
unsupported extensions, nested ZIPs, encrypted archives, unsafe paths, and
duplicate/conflicting names rather than saving a partial project.

The existing 25 MiB total HTTP request limit is retained (multipart headers count
toward it). ZIP archives are also limited to 25 MiB after expansion; a project
may contain up to 900 files and 1,800 ZIP entries including directories. Paths
must be portable and at most 512 UTF-8 bytes. These validation checks are not a
full malware scanner. Files are stored outside the static directory and only
downloaded as attachments after the existing project-permission checks.

No database migration is needed for this upload enhancement; the existing files
table distinguishes new folder bundles through a reserved storage-name prefix.
Original file records and uploads remain valid.

The optional browser regression script can be run with Playwright and a local
Chromium installation:
```bash
pip install playwright
python -m playwright install chromium
python tests/browser_ui_check.py
```
Set `CHROME_PATH` if you want to use an existing compatible Chromium binary.
The script uses a disposable, synthetic test database and never modifies the
supplied database. The regular unit/integration suite requires only
`requirements.txt`.


## Local AI with Ollama (llama3.2)

1. Install and open Ollama.
2. In a terminal, run `ollama pull llama3.2` (once) and then `ollama list` to confirm the model is installed.
3. Keep Ollama running while using the project. Its local API should be available at `http://127.0.0.1:11434`.
4. Start the Flask project as usual, open **Project Idea Guide**, fill in the proposal, then choose **Analyze with Ollama (llama3.2)**.

The integration uses Ollama's local `/api/chat` endpoint. Proposal fields are sent to the Ollama service on this computer, not to OpenAI or a cloud AI provider. The default is `llama3.2` at `http://127.0.0.1:11434`. If needed, configure a local `llama3.2:<tag>` or a loopback Ollama address.


## Kora, Your AI Assistant (local Ollama)
The separate `/ai-assistant` page provides private, per-account conversations using the
local Ollama HTTP API (`http://127.0.0.1:11434`) and model `llama3.2`.
Install/start Ollama, then run `ollama pull llama3.2` and `ollama serve` if the
desktop service is not already running. No OpenAI key or paid API is used.
Conversation tables are created additively by `init_db()`; existing user and project
records are retained. Chat requests are scoped to the signed-in account and are
sent only to the configured local Ollama endpoint. The existing project idea guide
and its separate Analyze with Ollama action remain available at `/assistant`.


### Kora streaming and optional local performance settings
Kora sends a streaming request to Ollama and displays each text fragment as it
arrives. The model can stay loaded for 20 minutes between requests. Complete
messages remain in SQLite; only the request context is reduced (latest relevant
messages and an initial project anchor when possible). With very long histories,
older details may need to be restated. The chat supports Arabic and English using
the existing language selector.

The following environment variables are optional; leave them unset for defaults.
Choose settings based on the memory/CPU/GPU on the computer running Ollama:
- `OLLAMA_KEEP_ALIVE=20m` — model retention; lower if memory is constrained.
- `KORA_NUM_CTX=8192` — context window; reduce to 4096 if memory is limited
  (long prompts may lose context).
- `KORA_NUM_PREDICT=768` — ordinary response token limit.
- `KORA_LONG_NUM_PREDICT=1536` — longer answers for explicit detail/code requests.
- `KORA_NUM_THREAD` — leave unset for Ollama's automatic thread selection;
  optionally tune based on the CPU's physical cores.
- `OLLAMA_MODEL=llama3.2` — only the Llama 3.2 model family.
- `OLLAMA_BASE_URL=http://127.0.0.1:11434` — local loopback endpoint only.

Example PowerShell for a lower-memory PC (optional):
```powershell
$env:KORA_NUM_CTX="4096"
python app.py
```

Kora's POST endpoint accepts `Accept: application/x-ndjson` for streaming
(accepted, delta, done/error events); clients without that header retain the
previous JSON response contract. Run Flask without response-buffering middleware
when using streaming. Actual inference time depends on Ollama, hardware, model
warmth and prompt size. A first request may still be slow while the model loads.

Run regression tests: `python -m unittest discover -s tests -p "test_*.py" -v`.
For browser checks install Playwright in the development environment, install
Chromium or set CHROME_PATH, then run `python tests/browser_kora_check.py`.
Tests use a local mock HTTP endpoint for the Ollama protocol, not the model itself.
To verify actual Llama 3.2 on your PC, run Ollama and follow the manual checklist
in KORA_UPDATE_AR.md.
