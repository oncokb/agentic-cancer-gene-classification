// RNA sample report page (sample_report/): re-run button, and a page that
// reloads itself once a waiting analysis ends. The report itself needs no script.
"use strict";
(function (root) {
  const POLL_MS = 5000;
  const PENDING = ["queued", "analyzing"];

  function rerunMessage(status, body) {
    const detail = body && body.detail;
    if (status === 409) return "The analysis is already running.";
    if (status === 404) return "This sample no longer exists.";
    if (status === 401) return "You are signed out. Reload the page to sign in again.";
    if (status === 403) return "You don't have permission to re-run this analysis.";
    if (detail && typeof detail.message === "string") return detail.message;
    return "The analysis couldn't be started. Try again later.";
  }

  function createReportPage({ document: doc, window: win, fetch: fetchFn }) {
    const page = doc.getElementById("sr-page");
    const message = doc.getElementById("sr-message");
    const button = doc.getElementById("sr-rerun");
    const url = page.getAttribute("data-analysis");
    const initial = page.getAttribute("data-state");

    function say(text) { if (message) message.textContent = text; }

    async function request(options) {
      try {
        const response = await fetchFn(url, {
          credentials: "same-origin", headers: { Accept: "application/json" }, ...options,
        });
        let body = null;
        try { body = await response.json(); } catch (_) { body = null; }
        return { status: response.status, body };
      } catch (_) {
        return { status: 0, body: null };
      }
    }

    async function rerun() {
      button.disabled = true;
      say("Starting the analysis…");
      const { status, body } = await request({ method: "POST" });
      if (status === 202) { win.location.reload(); return; }
      button.disabled = false;
      say(rerunMessage(status, body));
    }

    async function poll() {
      const { status, body } = await request({});
      if (status === 200 && body) {
        const code = body.reason ? body.reason.code : null;
        if (!PENDING.includes(code)) { win.location.reload(); return; }
      } else if ([401, 403, 404].includes(status)) {
        say("This page can't check the analysis any more. Reload it to see why.");
        return;
      }
      win.setTimeout(poll, POLL_MS);
    }

    if (button) button.addEventListener("click", rerun);
    if (PENDING.includes(initial)) win.setTimeout(poll, POLL_MS);
    return { rerun, poll };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { createReportPage, rerunMessage };
  } else {
    createReportPage({ document: root.document, window: root, fetch: root.fetch.bind(root) });
  }
})(typeof window !== "undefined" ? window : globalThis);
