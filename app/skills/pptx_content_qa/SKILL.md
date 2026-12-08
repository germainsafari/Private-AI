---
name: "pptx-content-qa"
description: Runs a content-parity QA check between an original client PowerPoint deck and a redesigned version, catching text, data, or numbers dropped or altered during the redesign. Also audits the redesigned deck's formatting hygiene -- fonts that don't match its slide masters and text whose proofing language isn't English (US). Defaults to a short, text-only issues list including the formatting audit; long report and screenshots on request. Use for "QA" a redesigned deck, "check if content matches," "compare original and new deck," "make sure nothing got lost," "content parity check," "check the fonts match the template," "check proofing language," "double check against the client's version," "did we keep the numbers right," or any two .pptx files needing confidence the redesign kept the substance and left no stray formatting. Not for deck creation, templating, or brand redesign -- this is the after-the-fact content and formatting-hygiene check.
---

# PowerPoint Content QA

Presentation designers take a client's raw deck and rebuild it into a proper template: rewording bullets, turning tables into charts, redistributing one slide's content across two slides, restyling everything. The redesign should change *how* the content looks, never *what* it says. This skill's job is to catch the difference: read the original and the redesigned deck, and report anywhere the redesign appears to have dropped, altered, or lost a piece of content that was in the original -- by default as a short, text-only list, with side-by-side screenshots and a longer report available when the user asks for them (see Step 0).

This is a content check, not a design or style review. Rewording a bullet to be punchier, changing "Revenue increased twelve percent" to "+12% revenue," or moving a stat from a paragraph into a chart label -- none of that is a problem as long as the underlying facts, numbers, and claims survive. Only flag things where the *substance* seems to have actually gone missing or changed.

## Inputs

You need two .pptx files: the **original** (client's raw deck, or whatever was the source of truth before the redesign) and the **new** (the redesigned/templated version). If the user has only given you one, or it's unclear which is which, ask before proceeding -- comparing a deck against itself or against the wrong file wastes the whole exercise.

## Step 0: Apply the default scope (don't ask)

Three choices shape how much work a run does and what the report looks like. Each has a fixed default, and **you should not ask the user about any of them** -- just apply the defaults and start. Only deviate when the user's request explicitly says otherwise (e.g. "with screenshots", "full report", "skip the font check", "only content parity"); in that case change just the choice they addressed and keep the defaults for the rest.

| Choice | Default | Switch it when the user says something like... |
|---|---|---|
| Screenshots | **Off** -- text-only report, no rendering, no `assets/` folder | "with screenshots", "show me before/after", "visual proof", "highlight the issues" |
| Report length | **Short** -- just the numbered list of issues, one line each | "full report", "long version", "detailed report", "with summary" |
| Formatting audit (Step 1b) | **On** -- fonts + proofing language are checked and listed | "only check content", "skip the font/language check", "just make sure nothing got lost" |

Why these defaults: most runs are a quick pre-send sanity check, where the team wants a scannable list of what to fix rather than a document to read. Rendering both decks through LibreOffice is the slowest part of the workflow, so it only happens when someone actually wants visual proof. The formatting audit, on the other hand, is cheap and catches problems a content-only pass misses (a bullet that kept its Word font, a paragraph still tagged French), so it stays on unless explicitly declined.

The three choices are independent of each other -- a short report can still carry screenshots, and a long report can skip the formatting audit. Carry them through the rest of the workflow: they don't change Steps 1-3 (you still need the full extraction and comparison either way), only what Steps 1b and 4 produce. If you're running with the defaults, it's fine to mention them in one line when sharing the result (e.g. "Short report, no screenshots, formatting audit included -- say if you want the long version or screenshots."), but don't hold up the work to confirm them.

## Step 1: Extract structured content from both decks

Run the bundled script on each file:

```bash
python3 scripts/extract_content.py original.pptx --out original.json
python3 scripts/extract_content.py new.pptx --out new.json
```

This pulls, per slide: title, body text (bullets/text boxes, in reading order), table cell text, chart data (categories + series values), and speaker notes. It also separates out anything that looks like an internal review comment -- text starting with something like `[PPT Team:]` (any spacing/punctuation variant), or a solid-yellow text box that couldn't be matched to that pattern -- into its own `ppt_team_comments` / `flagged_yellow_unrecognized` field. These are the designers' own notes to each other, not client content, so **never treat them as content the new deck is missing or as content that has to appear anywhere in the original.** Do read them, though -- they're often exactly the explanation for why a slide was split, merged, or restructured (see Step 2).

It also records an `images` list per slide: the name, size (in inches), and position of every picture on that slide, with no attempt to read what's in them. This matters for Step 3 -- a slide built from a picture has content this script cannot see, since it only reads text.

**Every extracted element carries a position, not just text.** Titles, text items, tables, charts, and images are each a dict with `shape_id`, `element_type`, and `bbox_emu` (`{"left","top","width","height"}` in EMU -- the unit PowerPoint's file format uses natively). The deck-level JSON also carries `slide_width_emu`/`slide_height_emu`. This is what makes Step 4's highlighted screenshots possible: once you know *which shape* an issue is in, `bbox_emu` says exactly where it sits on the slide. (Speaker notes have no bbox -- they're not a visible slide element.)

Read both JSON files in full before comparing -- don't sample only a few slides.

If a shape lands in `flagged_yellow_unrecognized`, it's a yellow box python-pptx couldn't confidently classify as a PPT Team note by its wording. Glance at it: if it clearly reads as an internal instruction, treat it like a comment; if it's actually client content that happens to be highlighted yellow, treat it as normal content. Use judgment rather than a hard rule here.

## Step 1b: Audit fonts and proofing language in the redesigned deck (skip if out of scope)

This check is unlike Steps 1-4: it doesn't compare the two decks against each other, it checks the **new** deck against itself -- specifically, against the fonts its own slide masters declare. There's no equivalent check to run on the original, since a client's raw source deck was never meant to conform to any template. Run it once, on `new.pptx` only:

```bash
python3 scripts/check_fonts_and_language.py new.pptx --out font_language.json
```

**Fonts.** In PowerPoint, ordinary placeholder text doesn't carry an explicit font at all -- it inherits the theme's Heading/Body font through the placeholder -> layout -> master chain. So the only way a slide ends up with the "wrong" font is a run that *explicitly* sets one, which almost always means text was pasted in from another document (Word, Excel, another deck) and kept its source formatting instead of picking up the template's. The script resolves what "right" means by reading each slide master's theme (Heading/Body fonts) plus any font a master or layout intentionally pins on a placeholder, unions them into an `allowed_fonts` list, and reports every run whose explicit font isn't in that list as a `font_issues` entry -- with the slide, the shape, a text snippet, and the offending font name.

**Proofing language.** PowerPoint stores "Set Proofing Language" as a `lang` tag on runs. The script collects every language tag actually present across the deck (`language_summary`, e.g. `{"en-us": 142, "fr-fr": 3, "(no lang set)": 40}`) and lists every run tagged with something other than English (US) in `language_issues`. A large `(no lang set)` count isn't itself a violation -- there's no reliable way to infer intent from a missing attribute -- but a nonzero count of any other language almost always means a paragraph was pasted in from a foreign-language source and will spell-check against the wrong dictionary if left as-is.

Read `font_issues` and `language_issues` in full and carry them into the report (Step 4c) as a "Formatting audit" section, independent of the slide-by-slide content comparison. Don't try to match these to original-deck slides the way Step 2/3 issues are matched -- they stand on their own, keyed to the new deck's slide numbers.

## Step 2: Align slides between the two decks

Most of the time slide order is preserved 1:1: slide 3 in the original corresponds to slide 3 in the redesign. But redesigns often restructure: one dense original slide gets split into two, two thin slides get merged into one, or a table becomes a chart that lives on its own slide now. When that happens, the designer has usually left a PPT Team comment flagging it -- that's your strongest signal that a structural change is intentional rather than a sign content went missing.

Work through the decks in parallel, slide by slide, keeping a running offset:

1. Start by comparing original slide *i* to new slide *i*.
2. If the content doesn't line up well (the new slide covers only part of what the original slide had, or covers unrelated material), check the neighboring new slides for the rest of the original slide's content, and check nearby PPT Team comments for an explanation ("split into two," "moved chart to its own slide," etc.).
3. Once you find where an original slide's content actually landed, treat that as the match (even if it's now 1-to-2, 2-to-1, or shifted by a slide or more) and continue from there with the new offset.
4. If content shows up out of order with no explanatory comment, still try to match it by substance rather than position -- but flag it in the report as an unflagged structural change, since normally the team leaves a note when they do this.

The goal of this step is just to figure out "where did the content from original slide N end up," so Step 3 can compare like with like. Don't force a 1:1 mapping if the decks clearly don't have one.

## Step 3: Compare content within each matched group

For each original slide (or group of slides) matched to its new counterpart(s), check whether everything substantive survived:

- **Text content** (titles, bullets, body text): every distinct claim, fact, or point in the original should be findable somewhere in the matched new slide(s) -- possibly reworded, shortened, or visually restructured (e.g., a paragraph turned into bullets, or a bullet turned into a chart annotation). Flag it only if a specific claim or point seems to be genuinely gone, not just phrased differently.
- **Numbers and data** (in running text, tables, or charts): these deserve the tightest scrutiny, since a transcription slip here is the costliest kind of error. If the original has "$1.2M" or "12%" or "Q3 2025," that exact value should appear somewhere in the new slide -- in a table, a chart data label, or text. If a table became a chart, check the chart's category/series values against the original table's cells directly. Any numeric value that changed, or disappeared, is worth flagging even if everything else looks fine.
- **Speaker notes**: compare original notes to new notes for the matched slide(s). If notes content seems to have moved into the visible slide (or vice versa) rather than being dropped, that's fine -- note it as a relocation, not a loss, as long as the substance is still present somewhere in the matched group.
- **Entities and specifics**: names of people, companies, products, regions, dates -- these are easy to accidentally drop when someone shortens a bullet for visual reasons. Watch for them specifically.

Do not flag: paraphrasing, shortened phrasing, reordering of bullets, a table becoming a chart (or vice versa) as long as the values match, or content that moved between the slide body and speaker notes without being lost.

As you find each issue, note which specific element(s) it lives in on each side (the `shape_id`/`bbox_emu` from the original slide's JSON, and the corresponding element in the new slide's JSON if the content still exists there in altered form) -- Step 4 needs this to draw the highlight box in the right place. If an issue is genuinely "not found anywhere in the new slide," there's nothing to highlight on the new side; that's fine, say so.

### When content can't actually be checked: text that used to live in a picture

Redesigns often rebuild a diagram that was a flattened picture in the original into native, editable PowerPoint shapes with real text labels -- turning a static image into something the client can actually edit later. That's good practice, but it creates a real gap for this kind of QA: if the new slide has text labels (e.g. component names, a legend, a callout) that have no counterpart anywhere in the original's extracted text, check whether the *matched original slide* has a sizeable picture in its `images` list (a large diagram, not a small 0.3-0.5in logo or footer mark). If so, that picture is almost certainly where this content used to live -- as pixels, which this script cannot read.

Don't call this a miss, and don't silently pass it either -- both are guesses. Put it in its own **"Needs a visual check"** bucket in the report (see Step 4): name what's new, name the original picture that likely contained it, and say plainly that a human needs to eyeball the two side by side to confirm nothing was altered or invented in the rebuild. This is a distinct, expected category of finding, not a failure of the check. Note the original picture's `shape_id`/`bbox_emu` -- Step 4 highlights it the same way as any other issue.

## Step 4: Produce screenshots (if wanted), then write the QA report

The report's job is to let someone confirm every finding at a glance. By default (screenshots off, Step 0) that just means a clear line per issue: skip 4a and 4b and go straight to 4c. Only when the user asked for screenshots do you also render and highlight, so each issue gets a screenshot pair showing it.

### 4a. Render both decks to images (only if the user asked for screenshots)

Once, per deck (not per issue), render every slide to a PNG:

```bash
mkdir -p assets/render_original assets/render_new
python3 scripts/render_slides.py original.pptx assets/render_original
python3 scripts/render_slides.py new.pptx assets/render_new
```

This uses LibreOffice headless (via `soffice --convert-to pdf`, then rasterizing the PDF) so the screenshots reflect real PowerPoint layout, not a hand-drawn approximation. It writes `slide_0001.png`, `slide_0002.png`, etc., 1-indexed to match each slide's `index` field from Step 1's JSON.

### 4b. Highlight the specific element for each issue (only if the user asked for screenshots)

For each issue found in Step 3, draw a highlight box around the exact shape in question, on both the original slide's screenshot and the new slide's screenshot (skip the new-side box if the content isn't found there at all -- there's nothing to point at). Use the shape's `bbox_emu` from the JSON and the deck's `slide_width_emu`/`slide_height_emu`:

```bash
python3 scripts/highlight_slide.py assets/render_original/slide_0002.png assets/issue01_original.png \
  --slide-width-emu 12191695 --slide-height-emu 6858000 \
  --left 1828800 --top 1828800 --width 5486400 --height 2286000 --label "Table"

python3 scripts/highlight_slide.py assets/render_new/slide_0002.png assets/issue01_new.png \
  --slide-width-emu 12191695 --slide-height-emu 6858000 \
  --left 1828800 --top 1828800 --width 5486400 --height 2286000 --label "Table"
```

Number the output files by issue (`issue01_original.png`, `issue01_new.png`, `issue02_original.png`, ...) so each pair is unambiguous in the report. If a slide has multiple issues, generate a separate highlighted pair per issue even if they're on the same slide -- one box per screenshot keeps each one readable. If an element's `bbox_emu` came back `null` in the JSON (placeholders occasionally inherit position from the slide layout instead of setting their own), skip the highlight call and just use the plain render from 4a for that side.

For "Needs a visual check" findings, highlight the original picture's `bbox_emu` on the original-slide screenshot; use the plain new-slide screenshot on the other side unless the new content maps cleanly to one identifiable shape.

For each Step 1b finding (font or language issue), there's only a new-deck side to show -- there's no original-deck counterpart to point at, since the check isn't a comparison. Highlight the offending shape's `bbox_emu` on the corresponding `assets/render_new/slide_NNNN.png` the same way, and use just that single image in the report rather than a before/after pair.

```bash
python3 scripts/highlight_slide.py assets/render_new/slide_0005.png assets/fmt01_new.png \
  --slide-width-emu 12191695 --slide-height-emu 6858000 \
  --left 457200 --top 1600200 --width 8229600 --height 4525963 --label "Comic Sans MS"
```

Number these `fmt01_new.png`, `fmt02_new.png`, ... separately from the `issueNN` numbering used for content-parity findings, so the two kinds of finding stay visually distinguishable in the report.

### 4c. Write the report

Use the **short** template unless the user asked for a long/full report (Step 0). Screenshot lines appear inside either template only if the user asked for screenshots. The two choices are independent, so there are effectively four variants -- just include or omit the screenshot line according to that one flag, inside whichever template matches the length choice.

**Short report** (the default): just the list of issues, one entry each, no summary blurb and no closing sections -- this is what "without more elaborative comments" means. Still cover the same findings (including "Needs a visual check" ones, just folded into the list with that as their type), just without the surrounding framing:

````markdown
# Content QA Report: [original filename] -> [new filename]
Generated [date]

1. **Slide [orig #] -> [new #] -- [Type]:** [one-line description of what's wrong, e.g. "EMEA revenue changed from 42.5 to 24.5 in the regional revenue table."]
[If screenshots are in scope, immediately below:]
   ![](assets/issueNN_original.png){width=45%} ![](assets/issueNN_new.png){width=45%}
2. [next issue, same shape]
...

[If Step 1b was in scope, its findings continue the same numbered list -- each one is "Slide [new #] -- Font mismatch" or "Slide [new #] -- Proofing language", one line describing what was found vs. expected, with a single `fmtNN_new.png` screenshot below it (not a pair) when screenshots are in scope. If it found nothing, skip straight to a final line: "No font or proofing-language issues found."]
````

**Long report** (only when the user asks for it): the issues table is the primary content, with a labeled screenshot pair placed immediately under each table row it belongs to when screenshots are in scope. This layout (table row for the facts, images right below for visual proof) is deliberate -- putting screenshots *inside* table cells was tested and doesn't work: at any reasonable page width the images render illegibly small or get clipped off the page entirely. Keeping the table compact and the screenshots full-width underneath is what actually reads well once converted to PDF.

````markdown
# Content QA Report: [original filename] -> [new filename]
Generated [date]

## Summary
[1-3 sentences: how many slides checked, how many issues found, overall confidence]

## Issues Found

| Slide | Type | Element | Original | New |
|---|---|---|---|---|
| [orig #] -> [new #] | Missing content / Data mismatch / Unexplained structural change / Needs verification | [shape/placeholder/table/chart/picture/speaker notes + a short label] | [exact text or value from the original] | [what appears in the new deck instead, or "not found"] |
[one row per issue, ordered by slide number]

[If screenshots are in scope, immediately below each row's block:]
**Slide [orig #] (original) vs Slide [new #] (new) -- Issue [N]:**

![](assets/issueNN_original.png){width=45%} ![](assets/issueNN_new.png){width=45%}

[repeat the row + screenshot-pair block for every issue]

## Needs a visual check
[For each case from Step 3's "content that used to live in a picture": a short table row (same columns, Type = "Needs verification"), plus its own screenshot pair below it if screenshots are in scope -- if not, say in one line which original slide/picture and which new slide a human should compare directly. Omit this section entirely if there are none.]

## Formatting audit
[Omit this whole section if Step 1b was out of scope. Otherwise, one paragraph naming the deck's expected fonts (from `allowed_fonts`) and the language target (English (US)), then a table:]

| Slide | Type | Element | Found | Expected |
|---|---|---|---|---|
| [new #] | Font mismatch / Proofing language | [shape/placeholder/table + a short label] | [the offending font name, or the language tag found, e.g. "fr-FR"] | [the deck's allowed fonts, or "English (US)"] |
[one row per entry in font_issues and language_issues, ordered by slide number]

[If screenshots are in scope, immediately below each row:]
**Slide [new #] (new) -- Formatting issue [N]:**

![](assets/fmtNN_new.png){width=45%}

[repeat the row + screenshot block for every formatting finding. If font_issues and language_issues are both empty, this section is just one line: "No font or proofing-language issues found; every explicit font used matches the template masters and all tagged text is English (US)."]

## Slides with no issues
[List slide numbers/ranges that checked out cleanly, or say "all other slides matched" if that's simpler]

## PPT Team comments encountered
[List each comment found, with its slide number, purely as context -- these were excluded from the content comparison itself]
````

If there are zero issues: long report still gets the full "checked N slides, found nothing missing" treatment (screenshots aren't needed either way when there's nothing to point at); short report is just that one line, nothing else. The same applies to the formatting audit specifically -- a clean result there still gets its one-line "no issues found" statement rather than being omitted silently, so the reader knows the check ran. Keep it honest either way: if a slide's alignment was ambiguous (Step 2) and you're not fully confident you matched it correctly, say so as a "Needs verification" item rather than silently guessing.

Save the report next to the two decks (e.g. `content-qa-report.md`), along with the `assets/` folder of screenshots if any were generated, and share it with the user. If the user wants a PDF instead of (or in addition to) the Markdown, convert it with:

```bash
pandoc content-qa-report.md -o content-qa-report.pdf --pdf-engine=wkhtmltopdf \
  --pdf-engine-opt=--orientation --pdf-engine-opt=Landscape \
  -V margin-top=12mm -V margin-bottom=12mm -V margin-left=10mm -V margin-right=10mm
```

Landscape orientation and the explicit `{width=45%}` on each image are both load-bearing when the report has screenshots -- without them the table and screenshots either overflow the page or shrink to unreadable thumbnails. Run pandoc from the same directory the Markdown file's relative image paths (`assets/...`) resolve against, or use absolute paths in the image references. A text-only report (screenshots off) has no such constraint -- plain portrait conversion is fine, and the landscape/orientation flags are unnecessary (harmless either way, but there's no reason to bother).

## A note on judgment

This isn't a script that can run unattended and produce a trustworthy verdict -- text similarity alone will flag every reworded bullet as "missing" and miss a transposed number that happens to share most of its digits. Read the extracted content the way an editor would: understand what each slide is actually claiming, then check whether that claim survived. The extraction script's job is just to get you clean, complete text (and each element's position) instead of parsing raw XML by hand -- the actual comparison is a reading comprehension task, and the screenshots exist so a human doesn't have to take your word for it.

The Step 1b formatting audit is the exception to all of that: fonts and language tags are literal XML attributes, not prose, so `check_fonts_and_language.py`'s output is exact -- there's no reading-comprehension judgment call for whether "Comic Sans MS" matches "Calibri." The judgment call there is smaller and different: deciding whether a flagged font is genuinely a leftover paste artifact worth fixing, or a deliberate one-off (a quote pulled as a graphic element, a trademarked product wordmark) that happens to trip the check. When in doubt, report it -- a human glancing at the screenshot can dismiss a false positive in seconds, but a real leftover font that goes unreported ships to the client.
