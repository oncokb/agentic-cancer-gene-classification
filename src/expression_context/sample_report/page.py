"""The HTML around the report: toolbar, the SVG itself, or why there is none.

Every value is escaped, and the Content-Security-Policy allows no inline script
and no inline style but the SVG's own font rules (by hash).
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import Dict, Optional

from src.expression_context.sample_report.svg import stylesheet_csp_hash
from src.expression_context.sample_runs.service import SAMPLES_PREFIX

PAGE_PREFIX = "/expression-context/samples"
STATIC_PREFIX = f"{PAGE_PREFIX}/static"
TITLES = {
    "queued": "The report isn't ready yet",
    "analyzing": "The report isn't ready yet",
    "reference_unavailable": "This sample can't be analyzed yet",
    "result_missing": "The stored result is missing",
    "unsupported_result": "This result needs a new analysis",
    "busy": "The report couldn't be drawn right now",
}
# Reasons that end by themselves: the page checks for news.
PENDING = ("queued", "analyzing")


@dataclass(frozen=True)
class Reason:
    code: str
    message: str


def content_security_policy() -> str:
    return "; ".join((
        "default-src 'none'", "script-src 'self'", f"style-src 'self' {stylesheet_csp_hash()}",
        "font-src data:", "img-src 'self'", "connect-src 'self'", "base-uri 'none'",
        "form-action 'none'", "frame-ancestors 'none'",
    ))


def headers() -> Dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": content_security_policy(),
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
    }


def _document(run_id: str, body: str, *, state: str) -> str:
    api = f"{SAMPLES_PREFIX}/{run_id}"
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>RNA sample report — Cancer Gene Classification</title>
    <link rel="icon" type="image/svg+xml" href="/static/favicon.svg" />
    <link rel="stylesheet" href="/static/styles.css" />
    <link rel="stylesheet" href="{STATIC_PREFIX}/sample-report.css" />
  </head>
  <body class="api-keys-body">
    <main class="sr-page" id="sr-page" data-analysis="{escape(api)}/analysis" data-state="{escape(state)}">
{body}
    </main>
    <script src="{STATIC_PREFIX}/sample-report.js"></script>
  </body>
</html>
"""


def _toolbar(actions: str) -> str:
    return f"""      <header class="sr-bar">
        <a class="api-keys-back" href="/expression-context?tab=samples">&larr; Back to samples</a>
        <p class="sr-use">Research use only</p>
        <div class="sr-actions">{actions}</div>
      </header>
      <p class="sr-message" id="sr-message" role="status" aria-live="polite"></p>"""


def _rerun(primary: bool) -> str:
    kind = "primary-action" if primary else "sr-button"
    return f'<button class="{kind}" id="sr-rerun" type="button">Re-run analysis</button>'


def report_page(run_id: str, svg: str, *, can_rerun: bool, complete: bool) -> str:
    """``complete`` is False when the distributions could not be drawn."""
    base = f"{escape(SAMPLES_PREFIX)}/{escape(run_id)}/report"
    links = "".join(
        f'<a class="sr-button" href="{base}.{kind}" download>Download {kind.upper()}</a>'
        for kind in ("pdf", "png", "svg"))
    note = "" if complete else (
        '\n      <p class="sr-note">The t-SNE map and the expression distributions are left out: the '
        "reference data this result was made with isn't loaded. "
        + ("Re-run the analysis for a complete report." if can_rerun else "") + "</p>")
    return _document(run_id, f"""{_toolbar(links + (_rerun(not complete) if can_rerun else ""))}
      <h1 class="sr-hidden">RNA sample report</h1>{note}
      <details class="sr-tools" id="explorer"><summary>Gene explorer · My genes</summary>
        <form id="lookup"><label>Symbol or alias <input id="symbol" required autocomplete="off"></label>
        <label>Compare with <select id="cohort"><option value="">Declared and all cohorts</option></select></label>
        <button class="sr-button">Explore</button></form>
        <h3>My genes</h3><div id="saved"></div>
        <a class="sr-button" id="appendix" href="{base}.pdf?include_genes=true" download hidden>Download PDF with My genes</a><div role="status" id="comparison"></div>
      </details>
      <details class="sr-tools" id="ranking"><summary>Ranking preview · Default report below</summary>
        <p>Weights must add up to 1. Preview saves a custom ranking for this run. The standard report stays unchanged.</p>
        <form id="weights"></form><p role="status" id="rank-status"></p>
        <div id="rank-results" class="sr-scroll" tabindex="0"></div>
      </details>
      <div class="sr-report" role="region" aria-label="Report" tabindex="0">{svg}</div>""",
                     state="done")


def reason_page(run_id: str, reason: Reason, *, can_rerun: bool) -> str:
    title = TITLES.get(reason.code, "The analysis failed")
    waiting = ("\n        <p>This page updates by itself when the analysis ends.</p>"
               if reason.code in PENDING else "")
    return _document(run_id, f"""{_toolbar("")}
      <section class="api-keys-card sr-state">
        <h1>{escape(title)}</h1>
        <p>{escape(reason.message)}</p>{waiting}
        {_rerun(True) if can_rerun else ""}
      </section>""", state=reason.code if reason.code in PENDING else "stopped")


def rerun_allowed(reason: Optional[Reason], reference_unavailable: bool) -> bool:
    """A run that is waiting or running needs no re-run, and without a reference
    the API refuses one."""
    return not reference_unavailable and (
        reason is None or reason.code not in (*PENDING, "busy", "reference_unavailable"))
