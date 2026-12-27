<div align="center">

# Smart Space

**A local-first, privacy-focused AI file manager.**<br/>
Search your files by meaning and chat with them. Everything runs on your own computer.

![Version 0.1.0](https://img.shields.io/badge/version-0.1.0%20MVP-F5D547)
![Windows](https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white)
![Tauri](https://img.shields.io/badge/Tauri%20v2-desktop-24C8DB?logo=tauri&logoColor=white)
![React](https://img.shields.io/badge/React%2019-UI-61DAFB?logo=react&logoColor=black)
![Python 3.11](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-backend-009688?logo=fastapi&logoColor=white)
![llama.cpp](https://img.shields.io/badge/llama.cpp-local%20LLM-555555)

</div>

Pick one folder. Smart Space reads every document, image and scanned page in it, understands German and English,
and lets you ask questions like *"How much is my rent?"*. The answer cites the exact file it came from.
No cloud, no account, no telemetry: the app only goes online when you download a model.

> Software engineering capstone project, built from the *SMART SPACE Technical Specification (SDD) v0.1*.
> MVP presentation: 23 November 2026.

## Contents

- [Features](#features) · [Privacy by design](#privacy-by-design) · [Status](#status) · [Install](#install)
- [Development setup](#development-setup) · [Build the installer](#build-the-installer)
- [How it works](#how-it-works) · [Tech stack](#tech-stack) · [Models and hardware](#models-and-hardware-tiers)
- [Results](#results) · [Testing](#testing) · [Repository structure](#repository-structure)
- [How we work](#how-we-work) · [Documentation](#documentation) · [Roadmap](#roadmap) · [Team](#team) · [License](#license)

## Features

- **Search by meaning and by keyword.** "rental contract" finds a German *Mietvertrag*, while exact terms like
  `INV-20417` still match. Results come back in 50–200 ms.
- **Chat with your files.** Answers use only your documents, with numbered citations, follow-up questions,
  and German or English replies.
- **Reads almost anything.** PDF, Word, PowerPoint, text, Markdown, CSV, plus photos and scanned PDFs through OCR.
- **One-line AI description of every file**, plus a document type (invoice, contract, CV, lecture, …) and tags.
- **Quick search from anywhere.** Press **Alt+Space** in any app, type, and open the file.
- **Runs quietly in the tray** and can start with Windows. The folder is watched: new, changed and deleted files
  are picked up within seconds.
- **Fits your hardware.** It checks CPU, RAM and GPU, places the PC in one of five tiers, and recommends models
  that run well on it. Models already on the PC are reused instead of downloaded again.
- **Pauses by itself** on battery or when other programs need the CPU.
- **Share and receive files** with a phone or another PC through a link, end-to-end encrypted, on the same Wi-Fi
  or over the internet. Nothing to install on the other device; nothing moves until you accept.
- **Privacy in Settings.** See everything the app stored, delete it, download it as a file, and pick folders the
  app should skip.

## Privacy by design

- The backend listens only on `127.0.0.1`, and every request needs a per-session token. The installed app picks
  a new random token and port on every start.
- The only outbound traffic is a model download you start: HTTPS from allowlisted Hugging Face hosts,
  checked against a SHA-256 hash before use.
- Your files are opened read-only and are never modified, moved or deleted. A test runs every purge mode and
  verifies the folder byte for byte afterwards.
- Logs contain no file contents and no search queries. There is no telemetry.

## Status

**Version 0.1.0 (MVP).** What is in the MVP and what comes later is listed per area in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#12-mvp-vs-future-per-area).

| Part | Owner | Status |
|---|---|---|
| Backend: indexing, OCR, hybrid search, chat with citations, models, privacy | Developer B | ✅ MVP done |
| Desktop app: onboarding, Home, chat, Settings, Privacy, tour, quick search, tray | Developer A | ✅ MVP done |
| Windows installer with the backend bundled | Both | ✅ MVP done |
| macOS, auto-update, quick view, GPU-aware auto-pause | Both | 🔜 After the MVP |

## Install

1. Download `Smart Space_0.1.0_x64-setup.exe` (from a release, or build it yourself; see below).
2. Run it. It installs for your user only and needs no admin rights. The app isn't signed yet, so Windows may say
   "Windows protected your PC": click **More info → Run anyway**.
3. Open **Smart Space** from the Start menu and follow the setup: your PC → AI models (about 2.4 GB, once) → your folder.

| What | Where |
|---|---|
| The app | `%LOCALAPPDATA%\Smart Space\` |
| Its data (index, chats, models, logs) | `%APPDATA%\SmartSpace\` (Settings → Privacy → Open the data folder) |
| Uninstall | Windows Settings → Apps → Smart Space |

## Development setup

**You need:** Windows 10 or 11, [Node.js](https://nodejs.org/) 20+, [Rust](https://rustup.rs/),
[uv](https://docs.astral.sh/uv/), and about 3 GB of free disk space for the smallest model set. A GPU is optional.

```powershell
git clone https://github.com/AnasMehfooz/Smart-Space.git
cd Smart-Space

# Backend: Python 3.11 environment with pinned dependencies
uv --directory backend sync --python 3.11

# llama.cpp server, pinned build, SHA-256 verified (goes to backend\bin\llama)
powershell -ExecutionPolicy Bypass -File scripts\fetch_llama_server.ps1

# cloudflared for Share Anywhere, pinned and SHA-256 verified (goes to backend\bin)
powershell -ExecutionPolicy Bypass -File scripts\fetch_cloudflared.ps1

# Desktop app: installs the frontend packages once, then starts the app and the backend from source
powershell -ExecutionPolicy Bypass -File scripts\start-app.ps1
```

In development the app runs the Python backend with `uv` on port 8765 (token `dev`) and keeps its data in
`%APPDATA%\SmartSpace` (`-DataDir D:\somewhere` uses another folder). Only one Smart Space can run at a time (dev or
installed), so quit the other one from the tray first.

### Backend on its own

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev_backend.ps1
```

Open **http://127.0.0.1:8765/docs**, click **Authorize**, enter `dev`, and try the endpoints. From Git Bash:

```bash
H="Authorization: Bearer dev"; B=http://127.0.0.1:8765/api/v1; J="Content-Type: application/json"
curl -X POST -H "$H" $B/models/emb-mini/download             # 252 MB, activates itself when done
curl -X POST -H "$H" $B/models/llm-3b/download               # 2.1 GB
curl -X PUT  -H "$H" -H "$J" -d '{"root_path":"C:/Users/you/Documents"}' $B/workspace
curl -X POST -H "$H" $B/index/start
curl -H "$H" $B/index/status
curl -X POST -H "$H" -H "$J" -d '{"query":"rental contract"}' $B/search
curl -X POST -H "$H" -H "$J" -d '{}' $B/chat/sessions         # returns {"id": 1, ...}
curl -N -X POST -H "$H" -H "$J" -d '{"content":"How much is my rent?"}' $B/chat/sessions/1/messages
```

## Build the installer

```powershell
cd frontend
npm install                 # once per PC, and after package.json changes
npm run build:installer     # add -- -SkipBackend to reuse the last backend build
```

Output: `frontend\src-tauri\target\release\bundle\nsis\Smart Space_0.1.0_x64-setup.exe` (about 400 MB).
The script builds the backend with PyInstaller, leaves out the NVIDIA-only CUDA engine (the Vulkan engine runs
on NVIDIA, AMD and Intel graphics; the CPU engine covers the rest), and builds the app and a per-user NSIS installer.

## How it works

```mermaid
flowchart LR
    subgraph APP["Desktop app: Tauri v2"]
        UI["React UI<br/>main window + quick search"]
        SHELL["Rust shell<br/>tray, shortcut, starts the backend"]
    end
    subgraph BE["Backend: FastAPI, Python 3.11"]
        API["REST + SSE API<br/>127.0.0.1 only, bearer token"]
        IDX["Indexer<br/>scan, extract, OCR, chunk, embed"]
        SEARCH["Hybrid search<br/>vectors + BM25, RRF fusion"]
        CHAT["RAG chat<br/>answers with citations"]
        MODELS["Model manager<br/>hardware tiers, downloads"]
    end
    UI -->|HTTP + SSE| API
    SHELL -->|spawn, health check| API
    API --> IDX
    API --> SEARCH
    API --> CHAT
    API --> MODELS
    IDX --> DB[("SQLite + FTS5")]
    IDX --> VEC[("LanceDB vectors")]
    SEARCH --> DB
    SEARCH --> VEC
    CHAT --> SEARCH
    CHAT --> LLM["llama-server<br/>llama.cpp, GGUF models"]
    MODELS --> LLM
    IDX -. read only .-> FOLDER[["Your folder"]]
```

**Indexing.** Every file goes through the same pipeline. Search works as soon as a file is embedded;
summaries follow in the background.

```mermaid
flowchart LR
    S["Scan folder<br/>skip hidden and excluded"] --> C{"New or changed?<br/>size, mtime, xxh3 hash"}
    C -->|no| K["Keep existing index"]
    C -->|yes| E["Extract text<br/>PDF, DOCX, PPTX, TXT<br/>OCR for images and scans"]
    E --> H["Chunk<br/>about 1600 characters"]
    H --> V["Embed<br/>multilingual ONNX model"]
    V --> I[("SQLite FTS5 + LanceDB")]
    I --> M["Summary, type, tags<br/>local LLM in background"]
```

**Search** runs a vector search (meaning) and a BM25 keyword search side by side. It merges both rankings with
Reciprocal Rank Fusion and boosts files whose names match. **Chat** retrieves the best passages the same way,
numbers them, and asks the local model to answer only from those passages and cite them as `[1]`, `[2]`.

The full design, with every module of the app and the backend, is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Example

Answers produced on the demo folder (Qwen2.5 3B running locally):

> **You:** How much is my monthly rent and when did the lease start?<br/>
> **Smart Space:** Your monthly rent is 950 Euro. The lease started on March 1, 2024. **[1]**<br/>
> <sub>[1] Housing/Mietvertrag_2024.pdf</sub>
>
> **You:** And how high is the deposit?<br/>
> **Smart Space:** The security deposit is 2,850 Euro, divided into three installments. **[1]**
>
> **You:** Wie hoch war meine Steuererstattung 2023?<br/>
> **Smart Space:** Die Steuererstattung für 2023 betrug 1.240 Euro. **[1]**
>
> **You:** What is the capital of Australia?<br/>
> **Smart Space:** I could not find it in the indexed files.

| Search query | Top result | How it matched |
|---|---|---|
| `rental contract` | `Housing/Mietvertrag_2024.pdf` | Meaning, across languages |
| `Haftpflichtversicherung` | `Scans/Scanned_Insurance_Letter.pdf` | OCR of a scanned page |
| `how much was the cappuccino` | `Images/receipt_coffee.png` | OCR of a photo |
| `INV-20417` | `Finance/Invoice_Laptop_2024.pdf` | Exact keyword |

## Tech stack

| Area | Technology |
|---|---|
| Desktop shell | Tauri v2 (Rust): tray, global shortcut, autostart, single instance |
| UI | React 19 (JavaScript), Vite, Tailwind CSS v4, shadcn/Radix, TanStack Query, React Router |
| Backend | FastAPI, Uvicorn, Pydantic v2, Server-Sent Events |
| Language model runtime | llama.cpp `llama-server` (Vulkan or CPU in the installer; CUDA in development) with GGUF models |
| Embeddings | fastembed (ONNX Runtime), multilingual MiniLM or E5 |
| OCR | RapidOCR (ONNX) |
| Vector store | LanceDB |
| Metadata and keyword search | SQLite with FTS5 |
| Document parsing | PyMuPDF, python-docx, python-pptx, charset-normalizer |
| File watching, hashing | watchdog, xxHash |
| Packaging | PyInstaller (backend), Tauri bundler (NSIS installer) |

## Models and hardware tiers

The app checks your hardware and recommends one model per role.

| Tier | Hardware | Recommended models |
|---|---|---|
| 0 | Less than 8 GB RAM, or no AVX2 | MiniLM + Qwen2.5 1.5B (summaries off) |
| 1 | 8–15 GB RAM, no usable GPU | MiniLM + Qwen2.5 3B on CPU |
| 2 | 16 GB RAM and a 4–5 GB GPU | MiniLM + Qwen2.5 3B on GPU |
| 3 | 6–11 GB GPU, or 24 GB+ RAM | MiniLM or E5 Large + Qwen2.5 7B |
| 4 | 12 GB+ GPU | E5 Large + Qwen2.5 14B |

| Model | Role | Download |
|---|---|---|
| Multilingual MiniLM-L12 v2 (`emb-mini`) | Embeddings | 252 MB |
| Multilingual E5 Large (`emb-large`) | Embeddings | 2.25 GB |
| RapidOCR PP-OCR | OCR | bundled |
| Qwen2.5 Instruct 1.5B / 3B / 7B / 14B, Q4_K_M | Language model | 1.1 / 2.1 / 4.7 / 9.0 GB |

All models are listed in a data-only catalog ([`backend/app/models_catalog.json`](backend/app/models_catalog.json)),
so a newer model can be swapped in without changing code.

## Results

Measured on the development laptop (Intel i5-12450H, 16 GB RAM, NVIDIA RTX 5060 Ti 16 GB):

| Measure | Result |
|---|---|
| Hybrid search | 50–200 ms per query |
| Indexing the demo folder (17 files, 4 needing OCR) | about 35–40 s |
| Chat with Qwen2.5 3B on the GPU | about 83 tokens/s, first answer about 3 s |
| Summaries | about 2 s per file |
| Search quality (32 German and English test queries) | correct file in the top 3: 97%, in the top 10: 100% |
| Packaged backend (PyInstaller) | starts in about 4 s |
| Installer | about 400 MB (Vulkan + CPU engines) |

## Testing

```powershell
cd backend
uv run --python 3.11 pytest -q
```

The backend tests (about 110 cases) run offline with a small test embedder and a stand-in language model server.
They cover the chunker, search ranking, hardware tiers, GPU memory planning, path safety, every file extractor,
the API contract, resumable downloads, the purge safety guarantee, and a full end-to-end run.

The share server has its own tests (`cd share-server` → `uv run pytest -q`). The frontend has unit tests
(`cd frontend` → `npm test`), and every change must pass the production build (`npx vite build`). CI is planned.

## Repository structure

```
Smart-Space/
├── backend/                 FastAPI backend (Python 3.11)
│   ├── app/                 API routes, services, schemas, prompts, model catalog
│   ├── app/share_page/      the page the other device opens when you share
│   └── tests/               pytest suite, fixtures, stand-in LLM, search eval
├── share-server/            connection server for sharing (rooms, signaling), run by the backend on this PC
├── frontend/                Desktop app (Windows 11 style, dark and light)
│   ├── src/                 React UI: Home, Chat, Share, Settings; components; api.js; i18n (EN/DE)
│   ├── src-tauri/           Rust shell: backend sidecar, windows, tray, shortcut, autostart, installer config
│   ├── tests/               node --test unit tests
│   └── scripts/             build-installer.ps1
├── scripts/                 start-app.ps1, backend dev server, llama.cpp and cloudflared downloads, backend build
├── docs/                    API guide and contract
└── PRODUCT.md               Product brief
```

## How we work

- **Tickets:** every piece of work is a GitHub issue, grouped into epics and milestones (`v0.1.0 MVP`, `v0.2.0`, …).
  The full list is in [docs/BACKLOG.md](docs/BACKLOG.md).
- **Branches:** one branch per ticket (`feat/…`, `fix/…`, `docs/…`), merged into `main` through a reviewed pull request.
- **Commits:** small, one change each, with [Conventional Commits](https://www.conventionalcommits.org/) messages
  (`feat(frontend): …`, `fix(backend): …`) that mention the ticket.
- **Versions:** [Semantic Versioning](https://semver.org/). Each release is a git tag (`v0.1.0`) with notes in
  [CHANGELOG.md](CHANGELOG.md).

Details, including reviews, labels, meetings and the release checklist, are in [docs/WORKFLOW.md](docs/WORKFLOW.md).

## Documentation

| Document | For |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How the whole system is built; MVP vs future per area |
| [docs/BACKLOG.md](docs/BACKLOG.md) | Epics and tickets |
| [docs/WORKFLOW.md](docs/WORKFLOW.md) | Git, tickets, reviews, versions, communication |
| [docs/API.md](docs/API.md) · [docs/openapi.json](docs/openapi.json) | Backend API guide and contract |
| [backend/README.md](backend/README.md) | Backend setup, configuration, packaging, design decisions |
| [PRODUCT.md](PRODUCT.md) | Product brief |

## Roadmap

**v0.1.0 (MVP)**
- [x] Backend: indexing, OCR, hybrid search, chat with citations, model manager, privacy controls
- [x] Desktop app: onboarding, Home, chat, Settings, Privacy, first-time tour
- [x] Quick-search window on a global shortcut, tray, Start with Windows
- [x] Windows installer that bundles the backend

**Next (v0.2.0 and later)**
- [ ] Quick view: preview images, PDFs, text and media inside the app
- [ ] Auto-pause for games and GPU-heavy apps; low priority for background work
- [ ] Auto-updater and a signed installer
- [ ] Chat history and tags in the app (backend ready)
- [ ] Choose a model set; CUDA engine as an optional download
- [ ] macOS version
- [ ] CI

## Team

Two-person team: **Developer A** builds the desktop app (frontend and Rust shell), **Developer B** builds the
backend and AI. See [docs/WORKFLOW.md](docs/WORKFLOW.md) for roles and how we work together.

## License

No license has been chosen yet. Notes on third-party components:

- llama.cpp, FastAPI and Tauri are MIT licensed; LanceDB, fastembed and RapidOCR use Apache-2.0.
- PyMuPDF is AGPL-3.0. That is fine for academic use; swap it for pypdf if the project needs a permissive license.
- Qwen2.5 1.5B, 7B and 14B are Apache-2.0. Qwen2.5 3B uses the Qwen Research License (non-commercial).
- MiniLM is Apache-2.0 and E5 is MIT.
