# PowerPoint content QA (Claude skill port)

Private-AI embeds the **`pptx-content-qa`** Claude skill so designers can run the same content-parity check inside the chat UI.

Skill source (vendored): [`app/skills/pptx_content_qa/`](../app/skills/pptx_content_qa/) — `SKILL.md` plus the original scripts.

## What it does

Compare an **original client `.pptx`** to a **redesigned `.pptx`**:

1. Extract structured content (titles, bullets, tables, charts, notes, images, PPT Team comments) via `extract_content.py`.
2. Audit the redesigned deck for **font drift** and **proofing language ≠ English (US)** via `check_fonts_and_language.py`.
3. Align and compare in [`app/pptx_compare.py`](../app/pptx_compare.py), splitting the work so the local model only judges:
   - **Alignment (code):** each original slide is matched to the new slide that shares the most distinctive words and numbers (IDF-weighted). Adjacent new slides are added only when they carry more of that slide's content (splits). Unrelated slides are never paired just because they mention the same topic.
   - **Candidates (code):** each line, table row, chart series and note line of the original is normalised (numbering, bullets, line breaks, case and punctuation removed; box size and bold are never seen). It becomes a candidate only if its words or any of its numbers are missing from the matched new slides. Content found on a distant slide is a relocation note, not a loss.
   - **Judgment (LLM):** for candidates only, the model answers reworded / design-only / changed / lost / needs a visual check. Findings always quote the original text from the extraction, so the model cannot invent them.
4. Emit a **short** markdown issues list by default (or a **long** report). Optional **screenshots** when LibreOffice is available and the user asks.

Defaults match the skill (do not ask): screenshots **off**, short report, formatting audit **on**. Override only when the prompt says so (`with screenshots`, `full report`, `only check content`, …).

## How to use in the UI

1. Attach **two** `.pptx` files (name them clearly, e.g. `client-original.pptx` + `redesign.pptx`).
2. Choose **QA slides**, or leave **Auto** and say e.g. “QA these two decks — make sure nothing got lost.”
3. Download the `.md` report (or `.zip` with `assets/` when screenshots ran).

## API

Triggered through the existing create pipeline:

```http
POST /api/create
multipart: prompt, action=pptx_qa|auto, files=<original.pptx>, files=<new.pptx>
```

SSE events are the same as other create flows (`progress` → `file`).

Capabilities: `GET /api/create/capabilities` → `"pptx_qa": true`.

## Screenshots

Requires LibreOffice (`SOFFICE_PATH` or `soffice` on PATH). On Vercel this is usually **unavailable**, so production stays text-only unless you run the gateway locally. Rendering uses LibreOffice → PDF → PyMuPDF (no `pdf2image`).

## Upload size

Vercel rejects request bodies above about 4.5 MB (HTTP 413), which two image-heavy decks easily exceed.
Before uploading for QA, the browser (JSZip) replaces every file under `ppt/media/`, `ppt/embeddings/`,
`ppt/fonts/` and `docProps/thumbnail*` with a 1-byte placeholder. Slide XML, chart caches, notes and
image positions/sizes are untouched, so the extraction and font audit are identical; in testing, two
8.8 MB decks became 30 KB each. Screenshots (local only) still need the full files: use the API directly.

## Limits

| Knob | Default |
| --- | ---: |
| `PPTX_QA_MAX_SLIDES` | 80 per deck |
| `PPTX_QA_WORD_COVERAGE` | 0.7 (share of a passage's words that must survive to skip the LLM) |
| `PPTX_QA_JUDGE_CHUNK` | 12 candidates per LLM call |
| `PPTX_QA_JUDGE_CONCURRENCY` | 4 parallel LLM calls |

## Tests

```powershell
cd app
python -m pytest tests/test_pptx_qa.py -q
```
