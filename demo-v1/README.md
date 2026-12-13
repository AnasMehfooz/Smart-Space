# Smart Space v1 · professor demo (local only)

The MVP-plan screens (SmartSpace_MVP_Plan.pdf, section 1.1 and B3) in the white "ui-v1" design, running as the
desktop app. Hidden from git (`.git/info/exclude`); never committed or pushed. The real product frontend is
`frontend/` (Developer A).

## Run

```powershell
.\demo-v1\start-app.ps1          # normal data, opens on Home
.\demo-v1\start-app.ps1 -Fresh   # empty data folder: the whole first start
```

The script loads this frontend into the Tauri shell from `frontend/src-tauri` (native folder dialog, Open,
Show in folder) without changing the shell's files, and the app starts the backend from
`.worktrees/backend-fix/backend`. Closing the window stops the backend it started.

## Demo script (MVP plan 1.3)

1. Start with `-Fresh`. Welcome explains the privacy promise (local only, no telemetry).
2. Choose folder… → `C:\SmartSpaceDemoFiles` (native Windows dialog).
3. Hardware card (best GPU, memory, tier) and the models: the ones already on this PC install in seconds.
4. Open Smart Space → Home: files go Queued → Processing → Indexed while the scan bar moves.
5. Search in English and German (`rental contract` finds Mietvertrag_2024.pdf); filters, snippet, summary, tags.
6. Open a result and Show in folder: the real file opens in Windows; the app never changes it.
7. Privacy: what is stored, Delete the index (type DELETE), counts go to zero; Read the folder again.
8. Chat: a question with citations (click a number to see the passage).
9. Quick search: press Alt+Space anywhere in Windows, type, Enter opens the file (Ctrl+Enter: show in folder,
   Shift+Enter: show it in Smart Space).

Closing the window asks once: keep running in the tray (quick search keeps working) or quit. "Don't ask again"
remembers the answer; quit from the tray icon at any time.

| Page | MVP plan |
|---|---|
| Onboarding | welcome + privacy → pick folder → hardware + models → Get started |
| Home | flat file list with path, AI document type, status badges, live scan bar (pause/resume) |
| Search | meaning + keyword search, filters (type, document type, date), snippet, summary, tags, Open / Show in folder / Copy path / Details |
| File panel | preview, summary, tags, text preview, Open / Show in folder, Remove from index / Add back |
| Privacy | counts and sizes, purge with typed DELETE, re-index |
| Chat | stretch goal 1: streaming answer with citations |
| Quick search (`/quick`) | stretch goal 2: the shell's Alt+Space window, up to six files, keyboard only |
