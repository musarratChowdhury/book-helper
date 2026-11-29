# Book Helper

Personal, local, desktop-only reading assistant.

## Start
- Windows: double-click `run.bat`
- Mac/Linux: `./run.sh` (first time: `chmod +x run.sh`)

First run installs dependencies (about a minute). After that it opens in a few seconds.

The AI answers run through your **local [OpenCode](https://opencode.ai)** — no separate API key
is needed. OpenCode must be installed and on your PATH, with at least one working model
(e.g. your OpenCode Go subscription or a free `opencode/*` model). If it's missing, the app
tells you on startup.

## Use
1. Upload a PDF. It is parsed once (text per page, chapters from the PDF outline) and stored in `data/`.
2. Read in the center. Select any text (or leave empty to use the whole page).
3. Buttons / keys **1-4**: Analogy, Core message, Simpler words, Action steps.
4. **Reading plan**: choose days and your reading speed to get a page-by-day schedule plus a skim/deep strategy.
5. **Save to notes** on any result, then **Export notes** for a Markdown file.

## Model
- Default model: `opencode-go/deepseek-v4.1-flash` (DeepSeek V4 Flash).
- Change it in **AI settings** (sidebar) — a searchable list of your installed models is loaded,
  or type any `provider/model` id — or set `BOOK_HELPER_MODEL=...` in `.env`.
- To use OpenRouter free models, set `BOOK_HELPER_MODEL=openrouter/free` and add `OPENROUTER_API_KEY=...` to `.env`.
  OpenRouter free models work without OpenCode installed — just provide the API key.

## Notes
- Scanned (image-only) PDFs have no text; the app warns you. Run OCR first (e.g. `ocrmypdf in.pdf out.pdf`).
- The app writes `.ocwork/opencode.jsonc`, a project-local OpenCode config that runs a dedicated
  `bookhelper` agent with **all tools disabled** (PDF text is untrusted input) and a plain-reading
  persona. It never touches your global OpenCode config.
- Only the selected text plus the current page are sent to the AI, not the whole book.
