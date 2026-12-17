# RNA sample report

One page per analyzed RNA sample: the stored result of
[the sample analysis](rna-sample-analysis.md), drawn for reading, printing and
sharing inside the team. Research use only. Code:
`src/expression_context/sample_report/`.

## Opening it

The Samples tab shows **View report** on finished runs, and the reason on the
others. The page needs the same rights as the run (its owner or an admin;
anyone else gets 404), and exists only where sample uploads are enabled.

| Path | Answer |
|---|---|
| `GET /expression-context/samples/{run_id}/report` | The page. While the analysis is waiting or running it says so and reloads itself; after a failure it says why and offers a re-run. |
| `GET /v1/expression-context/samples/{run_id}/report.svg` | The report as SVG, the source of the other two. |
| `GET /v1/expression-context/samples/{run_id}/report.pdf` | One continuous page, with selectable text. |
| `GET /v1/expression-context/samples/{run_id}/report.png` | 1.5 times the SVG's size (less for a very long report). |

Everything is `no-store`. Files are named by run id; the sample ID is only
inside the document. A download without a result is `409` with `{code, message}`;
too many reports at once, or a failed conversion, is `503`.

## What it shows

Header, four headline tiles, a summary, the neighbor vote and t-SNE map, up to
15 gene panels, the lineage markers, the target table, methods and limitations.
The summary is assembled from fixed sentences (`words.py`), never written by a
model.

The report computes no science. Every number is a stored one, except:

- **Distributions** (boxes, dots, map) are read from the reference bundle. If
  the loaded bundle isn't the one the result was made with, they are left out
  with a note, and a re-run is offered. Stored numbers are still shown.
- **Marker positions.** The result stores a marker's z but not its value, so
  its position is z mapped back with the same median and MAD.
- **Highest-scoring gene** is the displayed gene with the highest stored score,
  which need not be no. 1: the standard targets come first, whatever their level.

Individual tumors are drawn for the bundle's panel genes only. Other genes have
a box from stored quantiles, and their panel says so.

### Lineage credit

A gene's `l` is 1 when it belongs to the called lineage, 0.5 when only to the
runner-up, else 0. A runner-up gets credit from any score above 0, however far
below a call, so each such gene's panel and table row name the program, its role
and its score. All of it is stored in the result.

### Adding DNA (IMPACT) findings

Sections are functions listed in `SECTIONS` in `build.py`; each gets the
drawing, the context and the next free y, and returns the new y. The comment
there marks where a DNA section belongs. Nothing is drawn for it today.

## How it is drawn

`build.py` writes the SVG directly, so the same result gives the same bytes.
Text is measured with the bundled font's own widths, which is how the layout
avoids clipping. All values are XML-escaped; the file has no script and no
external reference.

[Typst](https://typst.app) (Apache-2.0, a self-contained wheel) converts it. It
needs no browser, system library or network. Each conversion is a separate
process with a 60 s limit, CPU and memory caps on Linux, and a size cap; one
report is made at a time and eight wait, per app process. The SVG is piped in
and nothing is written to disk. The process ends with its request (timeout,
cancelled request) and with the app, even on a forced shutdown. Typst refuses an
SVG that links to a file or a URL, and fetches nothing.

Gene symbols are never shortened: a long one shrinks, and its column widens.

A PNG of a report on the full reference costs about 5 s of CPU and 240 MB, a PDF
about 1 s and 55 MB (medians and peaks of ten runs on a busy laptop, in the
Docker image). `PNG_SCALE` and `CONCURRENCY` in `convert.py` set the trade-off.

The font is [Inter](https://rsms.me/inter/) 4.1 (SIL Open Font License 1.1, text
in `fonts/LICENSE.txt`), cut down to Latin, Greek and the symbols used.
Characters outside it are shown as `?`. To rebuild the files, see
`fonts/build_fonts.py`.

After changing the layout or the Typst version, render the cases in
`tests/expression_context_report_helpers.py` and look at them.
