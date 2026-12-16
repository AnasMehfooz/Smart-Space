# SMART SPACE backend API: guide for the frontend

Base URL `http://127.0.0.1:<port>/api/v1`. Dev: `http://127.0.0.1:8765/api/v1`, token `dev`
(`scripts/dev_backend.ps1`, Swagger UI at `http://127.0.0.1:8765/docs`). In the app, Tauri's
`get_backend_info()` returns `{port, token}`.

- **Auth:** every request needs `Authorization: Bearer <token>`, except `GET /health`. Streams under `/…/events`
  also accept `?token=<token>` (for `EventSource`); prefer `fetch` streaming with the header.
- **CORS:** `tauri://localhost`, `http://tauri.localhost`, `https://tauri.localhost`, `http://localhost:5173`.
- **Errors (all 4xx/5xx):** `{"error": {"code": "FILE_NOT_FOUND", "message": "...", "details": {}}}`. Codes: SDD 10.10
  plus `MODEL_ACTIVE` (409, deleting the active model) and `NOT_FOUND`/`METHOD_NOT_ALLOWED`.
- **Pagination:** `?limit=50&offset=0` (max 200) → `{items, total, limit, offset}`.
- **Contract:** this file plus `docs/openapi.json` (also served live at `/openapi.json`, which needs the token unless `SS_DEV=1`, and
  browsable at `/docs` when `SS_DEV=1`). The frontend is JavaScript, so no type generation step is needed.
- Timestamps are ISO 8601 UTC (`2026-11-17T15:51:30Z`). IDs are integers, model IDs strings.

## Startup and onboarding flow

```
GET  /health                         poll until ready=true (no auth)
GET  /workspace                      null -> onboarding
GET  /models/catalog                 no active embedding model -> onboarding
1 Welcome
2 Pick folder (Tauri dialog) -> PUT /workspace {root_path}            400 WORKSPACE_PATH_INVALID shows the message
3 GET /system/hardware               {tier, cpu_name, ram_total_mb, gpus[...], best_gpu, battery, ...}
4 GET /models/recommendations        {tier, ctx_cap, recommended:{embedding,llm,ocr}, alternatives[], warnings[]}
  (let the user pick: recommended set, or any alternative; prefer ones that are installed or have local_copy)
  POST /models/{id}/download         202 {download_id}; progress on GET /models/downloads/events
                                     (a model with local_copy is installed from that copy, no internet)
  (first model of a role is auto-activated when the download completes)
5 POST /index/start                  202; progress on GET /index/events -> redirect to Home
```

## Endpoints

| Group | Method + path | Notes |
|---|---|---|
| system | `GET /health` | `{status, ready, version, db_ok, llm_state}` |
| | `POST /system/shutdown` | Tauri calls this on quit, waits 3 s, then kills |
| | `GET /system/info` | version, data_dir, sizes, python, platform, logs_dir |
| | `GET /system/hardware`, `POST /system/hardware/scan` | profile + `tier`; `best_gpu` = the usable GPU with the most VRAM (the one the tier and the LLM use; show this one, `gpus[]` keeps the driver's order) |
| models | `GET /models/catalog` | each: `status` (not_installed/downloading/installed/failed), `is_active`, `recommended`, `fits_hardware` (false → red "may be slow or crash"), `download` (live progress or queue position), `local_copy` (folder of an identical copy already on this PC, or null) |
| | `GET /models/recommendations` | `alternatives[]` lists **every** other embedding and language model, also ones above this PC's tier: `{id, role, display_name, size_bytes, fits_hardware, note, status, local_copy}`, installed and found-on-this-PC first. The recommendation is only a default; always let the user choose |
| | `POST /models/{id}/download` / `POST /models/{id}/cancel` | 507 `DISK_FULL` if not enough space |
| | `POST /models/{id}/activate` body `{confirm_reindex}` | embedding change with an existing index → 409 `REINDEX_REQUIRED` until `confirm_reindex: true`; 409 `INDEX_BUSY` while indexing |
| | `DELETE /models/{id}` | 409 `MODEL_ACTIVE` for the active one |
| | `GET /models/llm/status` | `{state: stopped/starting/ready/error, model_id, ctx, gpu_layers, backend, device, vram_used_mb, error}`; `device` is the GPU llama.cpp uses (e.g. `CUDA0`), null on CPU |
| | `POST /models/llm/start` (202, then poll status), `POST /models/llm/stop` | the LLM also starts lazily on first use |
| workspace | `GET /workspace` | `null` or `{root_path, status, created_at, last_scan_at, exists, counts}` |
| | `PUT /workspace` `{root_path, replace?}` | another path → 409 `WORKSPACE_EXISTS` unless `replace: true` (purges old index); response has `warnings[]` |
| | `DELETE /workspace` | unlink + delete the whole index (files untouched) |
| | `GET /workspace/stats` | by_status, by_ext, by_kind, chunks, summaries |
| | `GET/POST /workspace/exclusions`, `DELETE /workspace/exclusions/{id}` | glob relative to root (`Backups/**`, `*.tmp`); built-ins → 422 |
| files | `GET /files/tree?parent=Housing` | direct children: dirs (`child_count`, `file_count`, `indexed_count`) then files (`file_id`, `status`, `skip_reason`) |
| | `GET /files?folder&ext=pdf,docx&kind&status=error,skipped&tag&doc_type&q_name&sort=name\|mtime\|size\|indexed_at\|path&order` | paginated; each item also has `doc_type`, `tags` (list of names, `[]` if none) and `summary_short` (first ~160 chars of the summary, cut at a word, `…` if cut; `null` if no summary) |
| | `GET /files/{id}` | detail incl. `abs_path` (for `open_file`/`reveal_in_folder`), `summary{text,doc_type,model_id,generated_at}`, `tags[{name,source}]`, `chunk_count` |
| | `GET /files/{id}/chunks?limit=20` | extracted text (debug/preview) |
| | `GET /files/{id}/preview?page=1` | `image/jpeg` ≤ 1024 px, images and PDF pages |
| | `POST /files/{id}/reindex` | 202 |
| | `PUT /files/{id}/tags` `{tags: [...]}` | replaces **user** tags; AI tags stay |
| | `DELETE /files/{id}/index` | drops derived data; file becomes `skipped/excluded` |
| index | `POST /index/start` (202), `/pause`, `/resume`, `/retry-failed` | start needs a workspace + active embedding model |
| | `GET /index/status` | `{state: idle/scanning/indexing/paused, total, indexed, pending, processing, skipped, errors, summaries_done, summaries_pending, eta_s, paused_reason: user/battery/cpu, embedding_model}` |
| | `GET /index/errors?include_skipped=true` | paginated, error first |
| search | `POST /search` | below |
| chat | `GET/POST /chat/sessions`, `DELETE /chat/sessions` (all) | |
| | `GET/PATCH/DELETE /chat/sessions/{id}` | GET includes `messages[]` with `citations[]`, `generating` |
| | `POST /chat/sessions/{id}/messages` `{content, filters?}` | SSE stream, below |
| | `POST /chat/sessions/{id}/stop` | `{stopped}` |
| privacy | `GET /privacy/overview`, `GET /privacy/audit`, `GET /privacy/export` | |
| | `POST /privacy/purge` `{scope: index/file/chats/shares/models/everything, file_ids?, confirm: true}` (`shares` = the Share and Receive history, never files) | 400 `CONFIRM_REQUIRED` without confirm → `{items_deleted, bytes_freed}` |
| settings | `GET /settings`, `PUT /settings` (partial) | unknown keys or wrong types → 422 |
| share | `/share/...` | Share and Receive on the same Wi-Fi, see [Share and Receive](#share-and-receive-same-wi-fi) |

File `status`: `pending | processing | indexed | skipped | error`; `skip_reason`: `unsupported | too_large | empty |
encrypted | no_text | excluded`; `summary_state`: `none | pending | done | failed`; `kind`: `document | image | other`.

## Search

```json
POST /search
{"query": "rental contract 2024", "mode": "full",
 "filters": {"ext": ["pdf"], "kind": null, "folder": "Housing", "tags": [], "doc_type": null,
             "date_from": "2024-01-01", "date_to": null},
 "limit": 10}
```
```json
{"query": "rental contract 2024", "mode": "full", "took_ms": 61,
 "results": [{"file_id": 15, "rel_path": "Housing/Mietvertrag_2024.pdf", "name": "Mietvertrag_2024.pdf",
   "ext": "pdf", "kind": "document", "score": 0.0328, "size_bytes": 2380, "mtime": "2024-03-02T10:11:00Z",
   "status": "indexed", "summary": "Rental agreement for …", "doc_type": "contract", "tags": ["miete", "kaution"],
   "snippet": {"chunk_id": 25, "page": 1, "source": "text", "text": "… monthly <mark>rent</mark> of …"}}]}
```
- `snippet.text` is **HTML-escaped**; only `<mark>` tags are added, so it is safe for `dangerouslySetInnerHTML`.
- `mode: "quick"` (Spotlight): max 6 results with `file_id, rel_path, name, ext, kind, score, snippet` only.
- `date_from/date_to` filter on file modification time (`YYYY-MM-DD` or ISO datetime). Queries are never stored.
- Only files Smart Space reads are returned: a file removed with `DELETE /files/{id}/index`, skipped or in error
  never shows up, not even when its name matches.

## Server-Sent Events

Read with `fetch` + a stream parser so the Bearer header can be sent (`event:` / `data:` lines, blank line ends an event).

**`GET /index/events`** - on connect you get the current `state_changed` and `progress`, then:

| event | data |
|---|---|
| `state_changed` | `{state, paused_reason}` |
| `progress` | `{indexed, total, eta_s, pending, processing, skipped, errors, summaries_done, summaries_pending}` (≤ 2/s) |
| `file_processing` | `{file_id, rel_path}` when a file starts extraction → "scanning now: …" (files skipped at scan time as `unsupported` never get it) |
| `file_indexed` / `file_skipped` / `file_removed` | `{file_id}` (+ `reason` for skipped) → invalidate `['files']` |
| `file_error` | `{file_id, message}` |
| `summary_done` / `summary_failed` | `{file_id}` |

**`GET /models/downloads/events`**: `queued {model_id, position}`, `progress {model_id, bytes_done, bytes_total,
speed_bps, eta_s, source}` (every 500 ms; `source: "local"` while a copy already on this PC is verified and installed), `completed {model_id}`, `failed {model_id, message}`, `cancelled {model_id}`.

**`POST /chat/sessions/{id}/messages`** (response is the stream, in this order):

| event | data |
|---|---|
| `meta` | `{message_id, user_message_id, model_id, search_only}`; `search_only: true` → show "Install a language model to get answers" |
| `files` | `{results: [...search result objects...]}` (top 5 file cards, always sent) |
| `token` | `{t: "The rent is "}` (many) |
| `sources` | `{citations: [{n, file_id, chunk_id, page, name, rel_path, score}]}` maps `[n]` in the answer. When the model forgets the `[n]` markers, the sources are still filled in: from a file name in the answer, or else from the numbers it quotes (`chunk_id` is then the passage holding them). So list `citations` as the sources even if the text has no `[n]`. An answer that says it could not find anything has **no** citations: show the `files` cards as "possibly related" instead |
| `done` | `{message_id, tokens_in, tokens_out, took_ms, stopped, failed}` |
| `error` | `{code: LLM_NOT_READY / LLM_START_FAILED / MODEL_NOT_INSTALLED / INTERNAL_ERROR, message, details}` (then `done`) |

Validation errors (unknown session 404, empty message 422, already generating 409) come back as normal JSON
before the stream starts. The first message also sets the session title (first 40 chars). The first answer after
start-up waits for llama-server to load (a few seconds on GPU).

```js
// minimal SSE-over-fetch reader
async function* sse(url, token, body) {
  const res = await fetch(url, { method: body ? "POST" : "GET", headers: { Authorization: `Bearer ${token}`,
    "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  if (!res.ok) throw await res.json();               // {error:{code,message,details}}
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "", event = "message";
  for (;;) {
    const { value, done } = await reader.read(); if (done) return;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, i).replace(/\r$/, ""); buf = buf.slice(i + 1);
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) yield { event, data: JSON.parse(line.slice(5)) };
    }
  }
}
```

## Share and Receive (same Wi-Fi)

Send files from this PC to a phone or another PC, or receive files onto this PC, through a browser page on the
other device. Nothing to install there. Part A is **Same Wi-Fi** (`mode: "lan"`); **Anywhere** is Part B.

How it works: `POST /share/sessions` starts a second, small server on the Wi-Fi (`0.0.0.0:8731`, or a free port if
8731 is taken; `SS_SHARE_PORT` changes it) and returns a link, a QR link and a 6-digit code. The other device opens
the link, scans the QR code (unlocked at once) or types the code, and the PC gets `peer_joined`. **Nothing moves
until the PC user clicks Allow** (send: the device; receive: each `offer`). The share server only listens while a
Same Wi-Fi session is open and stops 6 s after the last one ends (in those seconds it only tells open share pages
that their link is over, so they show "Sharing was stopped" rather than "Connection lost"). `/api/v1` itself stays on
127.0.0.1.

| Method + path | Notes |
|---|---|
| `GET /share/network` | `{addresses, preferred, port, connected, pc_name, anywhere: {available, reason}}`. `connected: false` → "Connect this PC to Wi-Fi". `anywhere.reason` is `"not_built"` until Part B |
| `POST /share/sessions` `{mode: "lan", direction: "send"\|"receive", file_ids?}` | 201 Session. Send needs 1-500 `file_ids` (indexed files in the workspace). 409 `WORKSPACE_NOT_SET`, 400 `NO_NETWORK`, 404 `FILE_NOT_FOUND` (unknown, removed, excluded or gone from disk), 503 `ANYWHERE_UNAVAILABLE` for `mode: "anywhere"` |
| `GET /share/sessions/{id}` | Session. 404 `SHARE_SESSION_NOT_FOUND`, 410 `SHARE_EXPIRED` |
| `POST /share/sessions/{id}/files` `{file_ids}` / `DELETE /share/sessions/{id}/files/{file_id}` | add / remove files on a send share → Session |
| `POST /share/sessions/{id}/peers/{peer_id}/allow` / `.../deny`, optional body `{offer_id}` | 204. Allow also accepts the device's waiting offer; pass the `offer_id` from the `offer` event to accept exactly the files shown (409 `OFFER_CHANGED` if they were already answered). A device can't replace an offer the PC hasn't answered (its page gets 409 `OFFER_PENDING`). Allow re-checks disk space (507 `DISK_FULL`). One device per share: allowing a second → 403 `SHARE_ALREADY_USED`; the other waiting devices are declined. Deny on an allowed receiving device declines only its new offer; on a sending share it also stops a running download |
| `DELETE /share/sessions/{id}` | 204. Stops the share: running transfers are cancelled, half-received files deleted |
| `GET /share/transfers?limit&offset&direction=send\|receive&mode=lan\|anywhere` | history, newest first: `{items: [{id, mode, direction, peer_label, file_name, size_bytes, bytes_done, status: in_progress/done/failed/cancelled, saved_rel_path, file_id, error, started_at, finished_at}], total}` |
| `DELETE /share/transfers` | 204, clears the history (running transfers stay) |
| `GET /share/events` | SSE, below |

Session: `{id, mode, direction, status: waiting/connected/locked/closed/expired, url, qr_url, code, expires_at,
files: [{file_id, name, size_bytes}], peers: [{id, label, status: waiting_approval/allowed/denied, connection: "lan"}],
save_folder}`. Show `url` and `code` as text and `qr_url` as the QR code (it is `url#k=<key>`; the key in the fragment
is never sent to a server). `label` is the device, e.g. "Pixel 8", "iPhone", "Windows PC".

Timeouts: a link nobody connects to expires 10 minutes after it was made (`session_expired {reason: "link_expired"}`);
if devices joined but none was allowed, it expires 20 minutes after it was made. A share with an allowed device and no
activity for 30 minutes closes itself (`reason: "idle"`). 5 wrong codes lock the share
(`code_locked`, status `locked`): start a new one.

**`GET /share/events`** (every event has `session_id`):

| event | data |
|---|---|
| `peer_joined` | `{peer: {id, label, status, connection}}` → "Pixel 8 wants to download 3 files. Allow / Deny" |
| `offer` | `{peer_id, offer_id, files: [{name, size_bytes}], total_bytes}` → "iPhone wants to send you 5 files (24 MB)" |
| `transfer_started` | `{transfer_id, file_name, size_bytes, direction, peer_label, mode}` |
| `transfer_progress` | `{transfer_id, bytes_done, size_bytes}` (≤ 4/s per transfer) |
| `transfer_paused` | `{transfer_id, bytes_done}`: no bytes for 15 s (the device lost Wi-Fi); it continues by itself |
| `transfer_done` | `{transfer_id, saved_rel_path?}` (received files: `Received/<name>` in the workspace) |
| `transfer_failed` | `{transfer_id, error}` (`cancelled` when the share was stopped) |
| `code_locked` | `{}` |
| `session_expired` / `session_closed` | `{reason?}` |

Received files go to `<workspace>/Received/` under a safe name (never overwriting: `photo (1).jpg`), keep the
sender's modified time and are indexed like any other file. The offer is refused with 507 `DISK_FULL` when the
files plus 1 GB don't fit. Purge scope `shares` deletes the history only.

**Known limit:** Same Wi-Fi traffic is plain HTTP on the local network, not encrypted. Someone on the same network
who sniffs the traffic could see the files. The frontend should show "Use this on networks you trust, like your home
Wi-Fi." (Anywhere, Part B, is encrypted.) On first use Windows may ask to allow Smart Space through the firewall;
if that is blocked the other device can't open the page, while `/share/network` still answers.

## Share, encrypted (what the app uses: `mode: "anywhere"`)

The app shares only this way, also on the same Wi-Fi, so files are always end-to-end encrypted (WebRTC data channel,
DTLS, plus a key in the link that both sides prove with HMAC, bound to both DTLS fingerprints). It costs nothing and
needs no account or server of ours: while a share is open, the backend runs the connection server itself on
`127.0.0.1:<random>` and makes it reachable with a Cloudflare quick tunnel (`cloudflared`, shipped next to the
backend; `SS_CLOUDFLARED` overrides the path). The tunnel starts with the first open share and stops 8 s after the
last one. Cloudflare only connects the two devices: it sees the other device's IP address, never files, their names
or the key (the key is in the link's `#k=` fragment, which browsers never send). STUN is `stun.cloudflare.com` only,
and only for `network: "internet"`; no relay (TURN) is used.

**Opt-in (GDPR).** Setting `sharing_enabled` is `false` by default. Until the user turns it on (after the notice above),
`POST /share/sessions` with `mode: "anywhere"` answers 403 `SHARING_OFF`. `PUT /settings {"sharing_enabled": true}`.

| Method + path | Notes |
|---|---|
| `POST /share/sessions` `{mode: "anywhere", direction, file_ids?, network: "local"\|"internet", hold: true}` | 201 Session (takes a few seconds the first time: it starts the tunnel). `network: "local"`: only a device on the same network can connect (no STUN, so only local addresses). `hold: true`: the share has no fixed link time; it lives while the app sends keepalives. 403 `SHARING_OFF`; 503 `ANYWHERE_UNAVAILABLE` with `details.reason`: `not_installed` (no cloudflared), `no_internet`, `tunnel_failed`, `server` |
| `POST /share/sessions/{id}/keepalive` | 204. Send at least every 30 s while the share popup is open (the app sends every 25 s). A held share ends 90 s after the last keepalive (`session_expired`, reason `link_expired` if nobody joined, else `app_closed`) |
| `GET /share/network` | `anywhere: {available, reason}`: `not_installed` or `no_internet` |

Session adds `network`, `hold` and `link_ready`. **Show the link and QR code only when `link_ready` is true.** A new
quick-tunnel address must first appear in Cloudflare's DNS; the backend checks that (DNS over HTTPS at
cloudflare-dns.com, never the PC's own resolver, which would remember "no such name") and sends the event
`link_ready` when it does. Usually seconds; in December 2026 Cloudflare took 5-20 minutes
([cloudflared#1835](https://github.com/cloudflare/cloudflared/issues/1835)). If it never appears within 20 minutes,
the open shares end with `session_expired {reason: "anywhere_down"}`. Peers have `connection: "direct"\|"relay"`.

More events: `link_ready {}`; `anywhere_down {reason: "server_down"}` (the connection server is unreachable; it keeps
retrying); `peer_connection {peer_id, connection}`; `peer_offline {peer_id}` (the device dropped; its page reconnects
by itself). `session_expired {reason: "anywhere_down"}` when the tunnel died or never became reachable.

The page for the other device is `backend/app/share_page/` (`index.html`, `share.css`, `rtc.js`), served by the
connection server with a strict CSP (`connect-src 'self' wss://<tunnel host>`, no inline scripts). It keeps received
pieces in IndexedDB (verified with SHA-256) so a dropped connection resumes, and reconnects by itself.

## Settings (defaults)

`language "en"`, `max_file_size_mb 100`, `max_pdf_pages 500`, `index_cpu_threads cores/2`,
`summaries_enabled true` (false on tier 0), `llm_idle_unload_min 10`, `llm_preload false`,
`chunk_target_chars 1600`, `chunk_overlap_chars 240`, `search_top_k 10`, `rag_top_k 6`, `sharing_enabled false`.
Reading new files pauses on battery and under heavy CPU load by itself. Start with Windows and the quick-search
shortcut belong to the desktop app (tray menu, Settings), not to the backend.
