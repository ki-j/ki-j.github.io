// Runs the Python visibility code in a Web Worker so the page stays responsive.
// Module worker: loads Pyodide's ES-module loader (pyodide.mjs) instead of the legacy
// pyodide.js + importScripts, and falls back to a self-hosted copy if the CDN is blocked.
const PYODIDE_VERSION = "314.0.7";
const PYODIDE_SOURCES = [
  `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`,
  new URL("pyodide/", self.location).href,   // optional: object_visibility/pyodide/
];

const status = (text) => self.postMessage({ type: "status", text });
const fatal = (text) => self.postMessage({ type: "fatal", text });

async function startPyodide() {
  const failures = [];
  for (const base of PYODIDE_SOURCES) {
    try {
      status(`Loading Python runtime from ${new URL(base).host || "this site"}…`);
      const { loadPyodide } = await import(base + "pyodide.mjs");
      return await loadPyodide({ indexURL: base });
    } catch (err) {
      failures.push(`${base}pyodide.mjs → ${err && err.message ? err.message : err}`);
    }
  }
  throw new Error("Could not load Pyodide from any source:\n" + failures.join("\n"));
}

const ready = (async () => {
  const py = await startPyodide();
  status("Loading astropy and matplotlib (first visit only; cached afterwards)…");
  await py.loadPackage(["numpy", "matplotlib", "pyerfa", "astropy", "astropy_iers_data"]);

  // Copy the Python modules (served next to this worker in py/) into Pyodide's filesystem.
  for (const f of ["helper_functions.py", "visibility_web.py"]) {
    const url = new URL(`py/${f}`, self.location);
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`Could not fetch ${url.pathname} (HTTP ${resp.status})`);
    py.FS.writeFile(f, await resp.text());
  }
  await py.runPythonAsync("import os, sys; sys.path.insert(0, os.getcwd()); import visibility_web");
  status("Ready.");
  return py;
})();
ready.catch((err) => fatal(String(err && err.message ? err.message : err)));

self.onmessage = async (e) => {
  const { id, params } = e.data;
  try {
    const py = await ready;
    py.globals.set("params_json", JSON.stringify(params));
    const out = await py.runPythonAsync("visibility_web.run(params_json)");
    self.postMessage({ type: "result", id, ok: true, result: JSON.parse(out) });
  } catch (err) {
    // Python errors arrive as a full traceback. Keep the whole exception message
    // (which can span several lines), starting at "ValueError: ..." etc.
    const text = String(err && err.message ? err.message : err).trim();
    const marker = err && err.type ? `\n${err.type}:` : null;
    const start = marker ? text.lastIndexOf(marker) : -1;
    const msg = start >= 0 ? text.slice(start + 1) : text.split("\n").pop();
    console.error(text);   // full traceback in the worker's console (F12)
    self.postMessage({ type: "result", id, ok: false, error: msg });
  }
};
