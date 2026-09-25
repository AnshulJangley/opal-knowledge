"""
Inline dashboard for the model router.

A single self-contained page that polls /router/decisions and
/router/models every two seconds and shows, live, which model was
picked for each request and why. This is the "model auto-selection"
demo view.
"""

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Opal Model Router</title>
<style>
  :root {
    color-scheme: light dark;
    --bg: #f6f7f9; --panel: #ffffff; --text: #1a1d21; --muted: #6b7280;
    --border: #e2e5ea; --accent: #2563eb;
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #101317; --panel: #171b21; --text: #e7eaee; --muted: #9aa3af; --border: #262c35; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.5 system-ui, "Segoe UI", sans-serif; }
  .wrap { max-width: 980px; margin: 0 auto; padding: 24px 16px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .sub { color: var(--muted); margin: 0 0 20px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
           gap: 12px; margin-bottom: 20px; }
  .card { background: var(--panel); border: 1px solid var(--border);
          border-radius: 10px; padding: 14px; }
  .card .label { color: var(--muted); font-size: 12px; text-transform: uppercase;
                 letter-spacing: .04em; }
  .card .value { font-size: 20px; font-weight: 600; margin-top: 2px; }
  .card .model { font-size: 13px; color: var(--accent); word-break: break-all; }
  table { width: 100%; border-collapse: collapse; background: var(--panel);
          border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
  tr:last-child td { border-bottom: none; }
  .badge { display: inline-block; padding: 1px 9px; border-radius: 999px;
           font-size: 12px; font-weight: 600; }
  .badge.code { background: #1d4ed81f; color: #2563eb; }
  .badge.general { background: #0478571f; color: #059669; }
  .badge.vision { background: #b453091f; color: #d97706; }
  .badge.embedding { background: #6d28d91f; color: #7c3aed; }
  .badge.override { background: #4755691f; color: #64748b; }
  .reason { color: var(--muted); }
  .prompt { color: var(--muted); font-style: italic; max-width: 320px;
            overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .empty { padding: 24px; text-align: center; color: var(--muted);
           background: var(--panel); border: 1px dashed var(--border);
           border-radius: 10px; }
  .pulse { display: inline-block; width: 8px; height: 8px; border-radius: 50%;
           background: #22c55e; margin-right: 6px; animation: blink 2s infinite; }
  @keyframes blink { 50% { opacity: .35; } }
</style>
</head>
<body>
<div class="wrap">
  <h1><span class="pulse"></span>Opal Model Router</h1>
  <p class="sub">Live view of automatic model selection — every request, which model served it, and why. All routing is local.</p>

  <div class="cards" id="cards"></div>

  <div id="table"></div>
</div>

<script>
const CATEGORY_LABELS = { code: "Code", general: "General", vision: "Vision",
                           embedding: "Embedding", override: "Override" };

async function refresh() {
  try {
    const [decR, modR] = await Promise.all([
      fetch("/router/decisions?limit=100"),
      fetch("/router/models"),
    ]);
    const decisions = (await decR.json()).decisions || [];
    const models = await modR.json();

    const routes = models.routes || {};
    const counts = {};
    for (const d of decisions) counts[d.category] = (counts[d.category] || 0) + 1;

    let cards = `<div class="card"><div class="label">Requests routed</div>
      <div class="value">${decisions.length}</div></div>`;
    for (const cat of Object.keys(routes)) {
      cards += `<div class="card"><div class="label">${CATEGORY_LABELS[cat] || cat} model</div>
        <div class="model">${routes[cat] || "—"}</div>
        <div class="value">${counts[cat] || 0}</div></div>`;
    }
    document.getElementById("cards").innerHTML = cards;

    if (!decisions.length) {
      document.getElementById("table").innerHTML =
        '<div class="empty">No requests routed yet — send a prompt through opal (or POST /v1/chat/completions) and decisions will appear here.</div>';
      return;
    }

    const rows = decisions.slice().reverse().map(d => `
      <tr>
        <td>${d.timestamp || ""}</td>
        <td><span class="badge ${d.category}">${CATEGORY_LABELS[d.category] || d.category}</span></td>
        <td><strong>${d.model || ""}</strong></td>
        <td class="reason">${d.reason || ""}</td>
        <td class="prompt" title="${(d.prompt || "").replace(/"/g, "&quot;")}">${d.prompt || ""}</td>
      </tr>`).join("");

    document.getElementById("table").innerHTML = `
      <table>
        <thead><tr><th>Time (UTC)</th><th>Category</th><th>Model</th><th>Why</th><th>Prompt</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  } catch (e) {
    document.getElementById("table").innerHTML =
      '<div class="empty">Router unreachable: ' + e + "</div>";
  }
}

refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""
