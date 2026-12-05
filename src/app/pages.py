"""Screens for the migration console.

Each project shows one step. The rest of the work stays in the progress bar
until it is the thing the person has to do.
"""

from __future__ import annotations

import html
import json
import textwrap
from pathlib import Path

from app.planner import INSTANCE_TYPE_NAMES, LAUNCH_CHOICES, MGN_REGIONS

CSS = Path(__file__).parent / "static" / "app.css"

# Stages from the older one-test-for-everything flow are still shown as waves, so old projects keep working.
FLOW = [
    ("servers", "Servers", {"created", "discovering"}),
    ("plan", "Plan", {"plan_ready"}),
    ("waves", "Migrate", {"replicating", "testing", "ready_for_cutover", "cutover_launched", "finished"}),
]

STAGE_LABEL = {
    "created": "Add servers",
    "discovering": "Reading servers",
    "plan_ready": "Review the plan",
    "replicating": "Migrating in waves",
    "testing": "Migrating in waves",
    "ready_for_cutover": "Migrating in waves",
    "cutover_launched": "Migrating in waves",
    "finished": "Finished",
}

WAVE_LABEL = {
    "copying": "Copying disks",
    "testing": "Test copies running",
    "ready": "Test accepted, ready to switch",
    "switched": "Switched, verify and move DNS",
    "verified": "Finished",
    "rolled_back": "Rolled back to the source servers",
}

# What to do at each wave stage. Shown on the wave card so the person runs the cutover, not just the button.
WAVE_RUNBOOK = {
    "copying": "Wait until every server in this wave shows Continuous replication. Agree the test window with the client.",
    "testing": "Sign in to the test copies, open the application, and check the data. The original servers are still live. Accept only when the test passes.",
    "ready": (
        "Before you switch: lower the DNS TTL for the application names at least a day ahead, back up the source "
        "servers, and confirm the client's change window. Switching launches the production copies. It does not move DNS."
    ),
    "switched": (
        "Check that the new servers answer, then move DNS to them and watch the application for the agreed period. "
        "Keep the source servers running until you finish this wave. To roll back now, point DNS at the source "
        "servers and start them, then record the rollback."
    ),
    "verified": "Replication has ended for these servers. The source servers can be decommissioned on the client's schedule.",
    "rolled_back": "Recorded as rolled back. The source servers are the live service. Decide with the client what happens next.",
}

REGION_CITY = {
    "af-south-1": "Cape Town", "ap-east-1": "Hong Kong", "ap-northeast-1": "Tokyo", "ap-northeast-2": "Seoul",
    "ap-northeast-3": "Osaka", "ap-south-1": "Mumbai", "ap-south-2": "Hyderabad", "ap-southeast-1": "Singapore",
    "ap-southeast-2": "Sydney", "ap-southeast-3": "Jakarta", "ap-southeast-4": "Melbourne",
    "ca-central-1": "Canada Central", "ca-west-1": "Calgary", "eu-central-1": "Frankfurt", "eu-central-2": "Zurich",
    "eu-north-1": "Stockholm", "eu-south-1": "Milan", "eu-south-2": "Spain", "eu-west-1": "Ireland",
    "eu-west-2": "London", "eu-west-3": "Paris", "il-central-1": "Tel Aviv", "me-central-1": "UAE",
    "me-south-1": "Bahrain", "mx-central-1": "Mexico", "sa-east-1": "São Paulo", "us-east-1": "N. Virginia",
    "us-east-2": "Ohio", "us-west-1": "N. California", "us-west-2": "Oregon",
}
REGIONS = [
    (code, f"{REGION_CITY[code]} ({code})" if code in REGION_CITY else code)
    for code in MGN_REGIONS
]
REGION_NAMES = dict(REGIONS)


def e(value) -> str:
    return html.escape("" if value is None else str(value))


PAGE_SCRIPT = r"""
document.querySelectorAll("[data-copy]").forEach(function (button) {
  button.addEventListener("click", function () {
    var node = document.getElementById(button.getAttribute("data-copy"));
    if (!node) return;
    navigator.clipboard.writeText(node.innerText).then(function () {
      var original = button.textContent;
      button.textContent = "Copied";
      setTimeout(function () { button.textContent = original; }, 1400);
    });
  });
});

(function () {
  var root = document.documentElement;
  var body = document.body;
  function remember(key, value) { try { localStorage.setItem(key, value); } catch (error) {} }
  function stored(key) { try { return localStorage.getItem(key); } catch (error) { return null; } }

  var navKey = "migrate-nav-hidden";
  function setNav(hidden) {
    body.classList.toggle("nav-hidden", hidden);
    remember(navKey, hidden ? "1" : "0");
  }
  setNav(stored(navKey) === "1");
  var hideNav = document.querySelector("[data-nav-toggle]");
  if (hideNav) hideNav.addEventListener("click", function () { setNav(true); });
  var showNav = document.querySelector("[data-nav-open]");
  if (showNav) showNav.addEventListener("click", function () { setNav(false); });

  var guide = document.getElementById("guide");
  if (!guide) return;
  var yKey = "migrate-guide-y";
  var openKey = "migrate-guide-open";
  function clampY(value) { return Math.min(0.9, Math.max(0.1, value)); }
  function currentY() {
    var value = parseFloat(stored(yKey) || "");
    return isNaN(value) ? 0.5 : value;
  }
  function setY(value) {
    var next = clampY(value);
    root.style.setProperty("--guide-y", String(next));
    remember(yKey, String(next));
  }
  function setOpen(open) {
    body.classList.toggle("guide-closed", !open);
    remember(openKey, open ? "1" : "0");
  }
  setY(currentY());
  setOpen(stored(openKey) === "1");

  var tab = document.querySelector("[data-guide-open]");
  if (tab) tab.addEventListener("click", function () { setOpen(true); });
  var close = document.querySelector("[data-guide-collapse]");
  if (close) close.addEventListener("click", function () { setOpen(false); });
  document.querySelectorAll("[data-guide-move]").forEach(function (button) {
    button.addEventListener("click", function () {
      setY(currentY() + parseInt(button.getAttribute("data-guide-move"), 10) * 0.05);
    });
  });

  var grip = guide.querySelector("[data-guide-grip]");
  var dragging = false;
  grip.addEventListener("pointerdown", function (event) {
    if (event.target.closest("button")) return;
    dragging = true;
    grip.setPointerCapture(event.pointerId);
  });
  grip.addEventListener("pointermove", function (event) {
    if (!dragging) return;
    setY(event.clientY / window.innerHeight);
  });
  grip.addEventListener("pointerup", function () { dragging = false; });
  grip.addEventListener("pointercancel", function () { dragging = false; });
})();

function renderProgress(data) {
  var overall = document.getElementById("overall-pct");
  if (!overall) return;
  overall.textContent = Math.round(data.overall);
  document.getElementById("donut-arc").style.strokeDasharray = (314.16 * data.overall / 100).toFixed(2) + " 314.16";
  document.getElementById("progress-updated").textContent = data.updated;
  data.waves.forEach(function (wave) {
    var row = document.querySelector('[data-wave="' + wave.id + '"]');
    if (!row) return;
    row.querySelector(".wave-pct").textContent = Math.round(wave.percent);
    row.querySelector(".wave-bar").style.width = Math.round(wave.percent) + "%";
    row.querySelector(".wave-label").textContent = wave.label;
    wave.servers.forEach(function (server) {
      var line = row.querySelector('[data-host="' + server.hostname + '"]');
      if (!line) return;
      line.querySelector(".copy-bar").style.width = Math.round(server.copy_pct) + "%";
      line.querySelector(".copy-pct").textContent = Math.round(server.copy_pct) + "%";
      line.querySelector(".prog-state").textContent = server.state_label;
    });
  });
}

(function () {
  var section = document.getElementById("progress");
  if (!section) return;
  var url = section.getAttribute("data-progress-url");
  function tick() {
    if (document.hidden) return;
    fetch(url, { credentials: "same-origin", cache: "no-store" })
      .then(function (response) { if (!response.ok) throw new Error("status"); return response.json(); })
      .then(renderProgress)
      .catch(function () {});
  }
  setInterval(tick, 20000);
})();
"""


def page(title: str, body: str, signed_in: bool = True) -> str:
    if signed_in:
        shell = f"""<div class="shell">
<aside class="sidebar">
  <a class="mark" href="/">Migrate</a>
  <nav class="nav" aria-label="Main">
    <a href="/">Migrations</a>
    <a href="/#new">New migration</a>
  </nav>
  <button type="button" class="ghost nav-toggle" data-nav-toggle>Hide menu</button>
  <form method="post" action="/logout" class="signout"><button class="ghost" type="submit">Sign out</button></form>
</aside>
<button type="button" class="menu-open" data-nav-open>Menu</button>
<main>{body}</main>
</div>"""
    else:
        shell = f'<header class="top"><a class="mark" href="/">Migrate</a></header><main>{body}</main>'
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{e(title)}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;650;700&family=JetBrains+Mono:wght@400;500&display=swap">
  <link rel="stylesheet" href="/static/app.css">
</head>
<body>
{shell}
<script>{PAGE_SCRIPT}</script>
</body>
</html>"""


def login_page(message: str = "") -> str:
    banner = f'<p class="alert bad">{e(message)}</p>' if message else ""
    body = f"""
    <section class="gate">
      <div class="panel">
        <p class="kicker">Migrate</p>
        <h1>Sign in</h1>
        <p class="help">This is the console for the migrations you run.</p>
        {banner}
        <form method="post" action="/login">
          <label for="password">Password</label>
          <input id="password" name="password" type="password" autocomplete="current-password" required>
          <div class="actions"><button class="primary" type="submit">Continue</button></div>
        </form>
      </div>
    </section>"""
    return page("Sign in", body, signed_in=False)


def home_page(projects: list[dict], message: str = "") -> str:
    banner = f'<p class="alert bad">{e(message)}</p>' if message else ""
    options = "".join(
        f'<option value="{e(code)}">{e(name)}</option>' for code, name in REGIONS
    )
    finished = sum(1 for item in projects if item.get("stage") == "finished")
    open_moves = sum(1 for item in projects if item.get("stage") not in {"finished"})
    waiting = sum(1 for item in projects if item.get("stage") in {"created", "discovering"})
    kpis = f"""
    <div class="kpis">
      <div class="kpi"><span>Migrations</span><strong>{len(projects)}</strong></div>
      <div class="kpi"><span>In progress</span><strong>{open_moves}</strong></div>
      <div class="kpi"><span>Waiting for servers</span><strong>{waiting}</strong></div>
      <div class="kpi"><span>Finished</span><strong>{finished}</strong></div>
    </div>"""
    if projects:
        rows = "".join(
            f"""<tr>
              <td><a href="/projects/{e(item['project_id'])}">{e(item['company'])}</a></td>
              <td>{e(item['name'])}</td>
              <td>{e(REGION_NAMES.get(item['region'], item['region']))}</td>
              <td><span class="chip">{e(STAGE_LABEL.get(item['stage'], item['stage']))}</span></td>
            </tr>"""
            for item in projects
        )
        listing = f"""<div class="table-wrap"><table>
          <thead><tr><th>Client</th><th>Migration</th><th>Region</th><th>Stage</th></tr></thead>
          <tbody>{rows}</tbody></table></div>"""
    else:
        listing = '<div class="empty">No migrations yet. Start one with the form on the right.</div>'
    body = f"""
    <div class="page-head">
      <div>
        <p class="kicker">Dashboard</p>
        <h1>Migrations</h1>
      </div>
    </div>
    {kpis}
    <div class="home">
      <section class="stage" aria-labelledby="list-title">
        <h2 id="list-title">All migrations</h2>
        <p class="help">Each migration moves one client's servers into their AWS account.</p>
        {listing}
      </section>
      <section class="stage" id="new">
        <p class="kicker">New migration</p>
        <h2>Start a migration</h2>
        <p class="help">Use the client's AWS account, where the new servers will live.</p>
        {banner}
        <form method="post" action="/projects">
          <label for="company">Client</label>
          <input id="company" name="company" type="text" placeholder="Northwind" required>
          <label for="name">Migration name</label>
          <input id="name" name="name" type="text" placeholder="Production shop" required>
          <label for="region">AWS region</label>
          <select id="region" name="region">{options}</select>
          <label for="account_id">Client AWS account ID</label>
          <input id="account_id" name="account_id" type="text" inputmode="numeric" placeholder="123456789012" required>
          <div class="actions"><button class="primary" type="submit">Start migration</button></div>
        </form>
      </section>
    </div>"""
    return page("Migrations", body)


def project_page(view: dict) -> str:
    project = view["project"]
    stage = project["stage"]
    current = next(i for i, (_key, _label, stages) in enumerate(FLOW) if stage in stages)
    steps = []
    for index, (_key, label, _stages) in enumerate(FLOW):
        state = "done" if index < current else "now" if index == current else ""
        steps.append(f'<li><span class="step {state}"><span class="num">{index + 1}</span>{e(label)}</span></li>')
    error = f'<p class="alert bad">{e(project.get("last_error"))}</p>' if project.get("last_error") else ""
    if project.get("advice"):
        error += (
            '<section class="advice"><p class="kicker">Troubleshooting</p>'
            f"<p>{e(project['advice'])}</p></section>"
        )
    events = "".join(
        f"<li>{e(item.get('message'))}</li>" for item in view["events"]
    ) or "<li>Nothing has happened yet.</li>"
    work = f"""
    <div class="guide-work">
    {_screen_actions(project)}
    <div class="project-head">
      <p class="kicker">{e(project['company'])}</p>
      <h1>{e(project['name'])}</h1>
      <p class="help">Account {e(project['account_id'])} · {e(REGION_NAMES.get(project['region'], project['region']))}</p>
    </div>
    <ol class="steps">{''.join(steps)}</ol>
    <p class="steps-compact">Step {current + 1} of {len(FLOW)} · {e(FLOW[current][1])}</p>
    {error}
    {_step(view)}
    <details class="history">
      <summary>What has happened</summary>
      <ul>{events}</ul>
    </details>
    </div>"""
    return page(
        project["name"],
        f'{_progress_section(view)}{work}{_guide(view)}<button type="button" class="guide-tab" data-guide-open>Guide</button>',
    )


def _progress_section(view: dict) -> str:
    project = view["project"]
    progress = view.get("progress") or {}
    waves = progress.get("waves") or []
    if not waves:
        return ""
    overall = float(progress.get("overall") or 0)
    dash = round(314.16 * overall / 100, 2)
    error = progress.get("error") or ""
    note = f'<p class="alert info">Live copy numbers are unavailable right now. {e(error)}</p>' if error else ""
    rows = "".join(_progress_wave(wave) for wave in waves)
    return f"""
    <section class="stage progress" id="progress" data-progress-url="/projects/{e(project['pk'])}/progress">
      <div class="progress-top">
        <svg class="donut" viewBox="0 0 120 120" role="img" aria-label="Overall progress">
          <circle class="donut-track" cx="60" cy="60" r="50"></circle>
          <circle class="donut-arc" id="donut-arc" cx="60" cy="60" r="50" style="stroke-dasharray: {dash} 314.16"></circle>
        </svg>
        <div>
          <p class="kicker">Live progress</p>
          <p class="progress-number"><span id="overall-pct">{overall:.0f}</span>%</p>
          <p class="help">Overall, weighted by stage. Updated <span id="progress-updated">{e(progress.get('updated', ''))}</span>.</p>
          {note}
        </div>
      </div>
      <div class="progress-waves">{rows}</div>
      <p class="help">Weights: copy 40%, test 30%, switch 20%, finish 10%. Copy numbers come from MGN and show bytes copied. They don't show whether the application works.</p>
    </section>"""


def _progress_wave(wave: dict) -> str:
    servers = "".join(
        f'<div class="prog-server" data-host="{e(server["hostname"])}">'
        f'<span class="prog-name">{e(server["hostname"])}</span>'
        f'<span class="bar"><span class="copy-bar" style="width: {server["copy_pct"]:.0f}%"></span></span>'
        f'<span class="prog-pct copy-pct">{server["copy_pct"]:.0f}%</span>'
        f'<span class="prog-state">{e(server["state_label"])}</span>'
        "</div>"
        for server in wave["servers"]
    )
    return f"""
    <div class="prog-wave" data-wave="{e(wave['id'])}">
      <div class="prog-head">
        <strong>{e(wave['name'])}</strong>
        <span class="chip wave-label">{e(wave['label'])}</span>
        <span class="prog-pct"><span class="wave-pct">{wave['percent']:.0f}</span>%</span>
      </div>
      <div class="bar wide"><span class="wave-bar" style="width: {wave['percent']:.0f}%"></span></div>
      <div class="prog-servers">{servers}</div>
    </div>"""


def _guide(view: dict) -> str:
    project = view["project"]
    messages = []
    for item in view.get("chat") or []:
        mine = item.get("role") != "guide"
        who = "You" if mine else "Guide"
        messages.append(
            f'<article class="bubble {"mine" if mine else "theirs"}"><p class="who">{who}</p><p>{e(item.get("text"))}</p></article>'
        )
    log = "".join(messages) or '<p class="guide-empty">Ask what to do next, or what a server, port, or connection means.</p>'
    error = view.get("guide_error") or ""
    alert = f'<p class="alert bad">{e(error)}</p>' if error else ""
    return f"""
    <aside class="guide" id="guide">
      <header class="guide-bar" data-guide-grip title="Drag to move the guide up or down">
        <div>
          <strong>Guide</strong>
          <p>This migration only. Nothing here changes AWS.</p>
        </div>
        <div class="guide-moves">
          <button type="button" class="ghost" data-guide-move="-1" aria-label="Move guide up">Up</button>
          <button type="button" class="ghost" data-guide-move="1" aria-label="Move guide down">Down</button>
          <button type="button" class="ghost" data-guide-collapse>Close</button>
        </div>
      </header>
      <div class="guide-log">{log}</div>
      {alert}
      <form class="composer" method="post" action="/projects/{e(project['pk'])}/chat">
        <label class="guide-label" for="guide-message">Message</label>
        <textarea id="guide-message" name="message" rows="2" maxlength="2000" required placeholder="Ask about this migration"></textarea>
        <button class="primary" type="submit">Send</button>
      </form>
    </aside>"""


def delete_page(project: dict, blocked: bool, lines: list[str], notes: list[str], ask_name: bool, error: str = "") -> str:
    project_id = project["pk"]
    alert = f'<p class="alert bad">{e(error)}</p>' if error else ""
    items = "".join(f"<li>{e(line)}</li>" for line in lines)
    kept = "".join(f"<li>{e(note)}</li>" for note in notes)
    if blocked:
        action = f'<a class="quiet" href="/projects/{e(project_id)}">Back to the migration</a>'
    else:
        name_field = ""
        if ask_name:
            name_field = f"""
            <label for="name">Type {e(project['name'])} to confirm</label>
            <input id="name" name="name" type="text" autocomplete="off" required>"""
        action = f"""
        <form method="post" action="/projects/{e(project_id)}/delete">
          {name_field}
          <label class="check"><input type="checkbox" name="confirm" value="yes"> Delete this migration and the resources listed above.</label>
          <div class="actions">
            <button class="danger" type="submit">Delete migration</button>
            <a class="quiet" href="/projects/{e(project_id)}">Back</a>
          </div>
        </form>"""
    body = f"""
    <section class="stage">
      <p class="kicker">{e(project['company'])}</p>
      <h2>Delete {e(project['name'])}</h2>
      {alert}
      <p class="help">{"This migration has already been switched, so it cannot be deleted from here. The new servers may be the live service." if blocked else "This removes the migration and the AWS resources it created."}</p>
      <h3>{"A delete would remove" if blocked else "Removed"}</h3>
      <ul>{items}</ul>
      <h3>Left in place</h3>
      <ul>{kept}</ul>
      {action}
    </section>"""
    return page(f"Delete {project['name']}", body)


def _screen_actions(project: dict) -> str:
    project_id = project["pk"]
    if project["stage"] in FLOW[2][2]:
        refresh = _button(project_id, "refresh", "Refresh", "quiet")
    else:
        refresh = f'<a class="quiet" href="/projects/{e(project_id)}">Refresh</a>'
    return f"""
    <div class="screen-tools">
      <a class="quiet" href="/">Back</a>
      <span class="screen-tools-right">
        {refresh}
        <a class="danger" href="/projects/{e(project_id)}/delete">Delete</a>
      </span>
    </div>"""


def _step(view: dict) -> str:
    stage = view["project"]["stage"]
    if stage in {"created", "discovering"}:
        return _servers(view)
    if stage == "plan_ready":
        return _plan(view)
    return _waves(view)


def _servers(view: dict) -> str:
    project = view["project"]
    waiting = ""
    if not view["servers"]:
        waiting = '<p class="empty">Waiting for a server. Leave this page open, or come back after the reporter has run.</p>'
    else:
        waiting = f"""
        <div class="table-wrap">
        <table>
          <thead><tr><th>Server</th><th>Profile</th><th>Workloads</th><th>Replication readiness</th></tr></thead>
          <tbody>{_inventory_rows(view["servers"])}</tbody>
        </table>
        </div>
        <form method="post" action="/projects/{e(project['pk'])}/plan">
          <div class="actions"><button class="primary" type="submit">Build the plan</button></div>
        </form>"""
    local = ""
    if view["localhost"]:
        local = '<p class="alert info">This command only works on this computer. After hosting, it will use the public address.</p>'
    return f"""
    <section class="stage">
      <p class="kicker">Step 1</p>
      <h2>Put the reporter on each server</h2>
      <p class="help">{e(view['day_note'])} It reads CPU, memory, disk, open ports, and which servers talk to each other. It does not copy files. {e(view['sizing_hint'])}</p>
      {local}
      {_command("agent-cmd", view["agent_command"])}
      <p><a href="/projects/{e(project['pk'])}/agent">Download discover.py</a></p>
      {waiting}
      {_role(view, open_details=False)}
    </section>"""


def _plan(view: dict) -> str:
    project = view["project"]
    plan = view["plan"]
    rows = "".join(
        f"<tr><td>{e(server['hostname'])}</td><td>{e(server['instance_type'])}</td>"
        f"<td>{e(server['disk_gb'])} GB</td><td>{e(', '.join(str(port) for port in server['ports']))}</td></tr>"
        for server in plan["servers"]
    )
    admin = ""
    if plan.get("admin_ports"):
        admin = (
            "<p class='help'>Remote login ports stay closed on the new firewall: "
            f"{e(', '.join(str(port) for port in plan['admin_ports']))}.</p>"
        )
    connected = bool((project.get("role_arn") or "").strip())
    if connected:
        action = f"""
        <p class="help">Connected as <code>{e(project['role_arn'])}</code></p>
        <form method="post" action="/projects/{e(project['pk'])}/approve">
          <div class="actions">
            <button class="primary" type="submit">Create this network</button>
          </div>
        </form>"""
    else:
        action = _role(view, open_details=True) + """
        <p class="help">Save the role above, then create the network. Nothing is created until you do.</p>"""
    rebuild = f"""
    <form method="post" action="/projects/{e(project['pk'])}/plan">
      <button class="quiet" type="submit">Rebuild the plan</button>
    </form>"""
    return f"""
    <section class="stage">
      <p class="kicker">The plan</p>
      <h2>{e(plan['application'])}</h2>
      <p class="quote">{e(plan['reasoning'])}</p>
      <p class="help">{e(view['day_note'])} {e(plan['sizing_note'])} Network {e(plan['network']['cidr'])}, subnet {e(plan['network']['subnet'])}.</p>
      {admin}
      <div class="table-wrap">
      <table>
        <thead><tr><th>Server</th><th>Becomes</th><th>Disk</th><th>Open to the internet</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
      </div>
      {_move_groups(plan)}
      {_spend(plan)}
      {_region_costs(plan)}
      {_blockers(plan)}
      {_external(plan)}
      {_infra_report(view)}
      <div class="actions">{rebuild}</div>
      {_network_setup(view)}
      {_launch_settings(view, editable=True)}
      {action}
    </section>"""


def _external(plan: dict) -> str:
    links = plan.get("external_dependencies") or []
    if not links:
        return ""
    rows = "".join(
        f"<tr><td>{e(item['source'])}</td><td>{e(item['remote_ip'])}:{e(item['port'])}</td></tr>"
        for item in links
    )
    return f"""
      <section class="advice">
        <p class="kicker">Connections outside this migration</p>
        <p class="help">These servers connect to addresses that are not part of this plan. Some may be internet services, some may be on-premises systems. Each one must stay reachable from AWS, or move in the plan.</p>
        <div class="table-wrap"><table>
          <thead><tr><th>From</th><th>To</th></tr></thead>
          <tbody>{rows}</tbody>
        </table></div>
      </section>"""


def _infra_report(view: dict) -> str:
    project = view["project"]
    report = view.get("infra_report") or {}
    button = "Write it again" if report else "Write the infrastructure report"
    form = f"""
      <form method="post" action="/projects/{e(project['pk'])}/report">
        <button class="quiet" type="submit">{button}</button>
      </form>"""
    if not report:
        return f"""
      <section class="report">
        <p class="kicker">Infrastructure report</p>
        <p class="help">Reads this plan and recommends where the servers should live. Nothing is created.</p>
        {form}
      </section>"""
    placement = {
        "existing": "Use the client's existing VPC.",
        "new": "A new VPC, after the address check.",
    }.get(report.get("placement") or "", "")
    parts = []
    if placement:
        parts.append(f"<p><strong>{e(placement)}</strong></p>")
    if report.get("headline"):
        parts.append(f"<p class='quote'>{e(report['headline'])}</p>")
    for label, key in (
        ("Where it should live", "network"),
        ("Addresses", "addressing"),
        ("Firewall", "firewall"),
    ):
        if report.get(key):
            parts.append(f"<h3>{label}</h3><p>{e(report[key])}</p>")
    links = report.get("connections") or []
    if links:
        rows = "".join(
            f"<tr><td>{e(item.get('from'))}</td><td>{e(item.get('to'))}</td><td>{e(item.get('decision'))}</td></tr>"
            for item in links
            if isinstance(item, dict)
        )
        parts.append(
            "<h3>Connections</h3><div class='table-wrap'><table>"
            "<thead><tr><th>From</th><th>To</th><th>What to do</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div>"
        )
    steps = report.get("before_create") or []
    if steps:
        items = "".join(f"<li>{e(step)}</li>" for step in steps)
        parts.append(f"<h3>Before the network is created</h3><ul>{items}</ul>")
    body = "".join(parts)
    return f"""
      <section class="report">
        <p class="kicker">Infrastructure report</p>
        {body}
        {form}
      </section>"""


LAUNCH_LABELS = {
    "disposition": {"STARTED": "Start automatically", "STOPPED": "Keep stopped"},
    "boot_mode": {"USE_SOURCE": "Same as source", "UEFI": "UEFI", "LEGACY_BIOS": "Legacy BIOS"},
    "rightsizing": {"NONE": "Fixed size (recommended)", "BASIC": "Let MGN resize"},
}


def _launch_settings(view: dict, editable: bool) -> str:
    project = view["project"]
    plan = view.get("plan") or {}
    servers = plan.get("servers") or []
    if not servers:
        return ""
    rows = []
    for server in servers:
        host = server["hostname"]
        launch = {**{"disposition": "STARTED", "copy_private_ip": False, "copy_tags": True, "boot_mode": "USE_SOURCE", "rightsizing": "NONE"}, **(server.get("launch") or {})}
        if editable:
            sizes = "".join(
                f'<option value="{e(name)}"{" selected" if name == server.get("instance_type") else ""}>{e(name)}</option>'
                for name in INSTANCE_TYPE_NAMES
            )
            def select(key: str) -> str:
                return "".join(
                    f'<option value="{e(option)}"{" selected" if option == launch[key] else ""}>{e(LAUNCH_LABELS[key][option])}</option>'
                    for option in LAUNCH_CHOICES[key]
                )
            rows.append(
                f"<tr><td>{e(host)}</td>"
                f'<td><select name="type__{e(host)}" aria-label="Instance type for {e(host)}">{sizes}</select></td>'
                f'<td><select name="disposition__{e(host)}" aria-label="Start for {e(host)}">{select("disposition")}</select></td>'
                f'<td><select name="boot_mode__{e(host)}" aria-label="Boot mode for {e(host)}">{select("boot_mode")}</select></td>'
                f'<td><select name="rightsizing__{e(host)}" aria-label="Sizing for {e(host)}">{select("rightsizing")}</select></td>'
                f'<td><label class="check"><input type="checkbox" name="private__{e(host)}" value="yes"{" checked" if launch["copy_private_ip"] else ""}> Keep private IP</label></td>'
                f'<td><label class="check"><input type="checkbox" name="tags__{e(host)}" value="yes"{" checked" if launch["copy_tags"] else ""}> Copy tags</label></td></tr>'
            )
        else:
            rows.append(
                f"<tr><td>{e(host)}</td><td>{e(server.get('instance_type'))}</td>"
                f"<td>{e(LAUNCH_LABELS['disposition'][launch['disposition']])}</td>"
                f"<td>{e(LAUNCH_LABELS['boot_mode'][launch['boot_mode']])}</td>"
                f"<td>{e(LAUNCH_LABELS['rightsizing'][launch['rightsizing']])}</td>"
                f"<td>{'Yes' if launch['copy_private_ip'] else 'No'}</td>"
                f"<td>{'Yes' if launch['copy_tags'] else 'No'}</td></tr>"
            )
    head = "<tr><th>Server</th><th>Instance type</th><th>Start</th><th>Boot mode</th><th>Sizing</th><th>Private IP</th><th>Tags</th></tr>"
    if editable:
        note = "Changes apply to MGN and the EC2 launch template before the next test. They're locked once a test or switch starts."
        body = f'<form method="post" action="/projects/{e(project["pk"])}/launch"><div class="table-wrap"><table><thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div><div class="actions"><button class="quiet" type="submit">Save launch settings</button></div></form>'
    else:
        note = "Locked. A test or switch has started, so launch settings can't change from here."
        body = f'<div class="table-wrap"><table><thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div>'
    return f"""
      <details open>
        <summary>Launch settings for each server</summary>
        <p class="help">{e(note)}</p>
        {body}
      </details>"""


def _network_setup(view: dict) -> str:
    project = view["project"]
    setup = view.get("setup") or {}
    existing = setup.get("network_mode") == "existing"
    return f"""
      <h3>Network</h3>
      <form method="post" action="/projects/{e(project['pk'])}/setup">
        <label class="check"><input type="radio" name="network_mode" value="new"{'' if existing else ' checked'}> Create a new VPC with public addresses (the default).</label>
        <label class="check"><input type="radio" name="network_mode" value="existing"{' checked' if existing else ''}> Use the client's existing VPC and subnet, with private addresses only.</label>
        <div class="grid-2">
          <div><label for="vpc_id">VPC ID</label>
            <input id="vpc_id" name="vpc_id" type="text" placeholder="vpc-0123456789abcdef0" value="{e(setup.get('vpc_id') or '')}"></div>
          <div><label for="subnet_id">Subnet ID</label>
            <input id="subnet_id" name="subnet_id" type="text" placeholder="subnet-0123456789abcdef0" value="{e(setup.get('subnet_id') or '')}"></div>
          <div><label for="onprem_cidr">On-premises network</label>
            <input id="onprem_cidr" name="onprem_cidr" type="text" placeholder="10.20.0.0/16" value="{e(setup.get('onprem_cidr') or '')}"></div>
        </div>
        <p class="help">With an existing VPC, the application ports open only to the on-premises network. Replication uses private addresses, so the VPN or Direct Connect must be up before the copy starts.</p>
        <div class="actions"><button class="quiet" type="submit">Save network option</button></div>
      </form>"""


def _region_costs(plan: dict) -> str:
    rows = "".join(
        f"<tr><td>{e(REGION_NAMES.get(item['region'], item['region']))}</td>"
        f"<td>{_money(item['total_monthly_usd'])}</td></tr>"
        for item in plan.get("region_costs") or []
    )
    if not rows:
        return ""
    return f"""
      <p class="help">Same servers in each region, per month, compute and storage.</p>
      <div class="table-wrap"><table>
        <thead><tr><th>Region</th><th>Estimated monthly</th></tr></thead>
        <tbody>{rows}</tbody>
      </table></div>"""


def _waves(view: dict) -> str:
    project = view["project"]
    waves = view.get("waves") or []
    made = ""
    if view.get("network"):
        made = (
            f"<p class='help'>Network created. VPC {e(view['network'].get('vpc_id'))}, "
            f"subnet {e(view['network'].get('subnet_id'))}.</p>"
        )
    commands = _replication_commands(view.get("replication_commands") or [])
    settings_open = _launch_settings(view, editable=all(wave["stage"] == "copying" for wave in waves))
    servers = {server["hostname"]: server for server in view["servers"]}
    table_servers = _server_rows(view["servers"], show_copy=True)
    if not waves:
        return f"""
    <section class="stage">
      <p class="kicker">Migrate</p>
      <h2>Install the replication agent</h2>
      <p class="help">Each move group becomes a wave once the plan is built. Install the agent on each server with the command for its operating system.</p>
      {made}
      {commands}
      <table>
        <thead><tr><th>Server</th><th>Machine</th><th>Disk</th><th>Copy</th></tr></thead>
        <tbody>{table_servers}</tbody>
      </table>
      <div class="actions">{_button(project['pk'], "refresh", "Refresh status", "quiet")}</div>
    </section>"""
    done = sum(1 for wave in waves if wave["stage"] == "verified")
    movable = len(waves) > 1 and all(wave["stage"] == "copying" for wave in waves)
    cross = "".join(
        f"<li>{e(link['source'])} ({e(link['source_wave'])}) → {e(link['target'])} ({e(link['target_wave'])}) "
        f"on port {e(link['port'])}. These servers talk to each other across waves. Check the application "
        f"still works between the two moves.</li>"
        for link in view.get("cross_links") or []
    )
    warning = f'<section class="advice"><p class="kicker">Connections across waves</p><ul>{cross}</ul></section>' if cross else ""
    cards = "".join(_wave_card(project["pk"], wave, servers, waves if movable else None) for wave in waves)
    return f"""
    <section class="stage">
      <p class="kicker">Migrate</p>
      <h2>{done} of {len(waves)} waves finished</h2>
      <p class="help">Each wave moves one group of servers that depend on each other. Work through them in order. Each wave has its own test and its own switch, so one wave can go live while another is still copying.</p>
      {made}
      {commands}
      {warning}
      {settings_open}
      <div class="actions">{_button(project['pk'], "refresh", "Refresh status", "quiet")}</div>
    </section>
    {cards}"""


def _wave_card(project_id: str, wave: dict, servers: dict, move_targets: list[dict] | None) -> str:
    head = "<th>Move to</th>" if move_targets else ""
    rows = "".join(
        f"<tr><td>{e(host)}</td><td>{e((servers.get(host) or {}).get('replication_state') or 'Waiting for replication')}</td>"
        + (_move_form(project_id, host, wave, move_targets) if move_targets else "")
        + "</tr>"
        for host in wave["servers"]
    )
    return f"""
    <section class="stage wave wave-{e(wave['stage'])}">
      <p class="kicker">{e(wave['name'])}</p>
      <h2>{e(WAVE_LABEL.get(wave['stage'], wave['stage']))}{' · archived' if wave.get('archived') else ''}</h2>
      <p class="help">{e(WAVE_RUNBOOK.get(wave['stage'], ''))}</p>
      <div class="table-wrap">
      <table>
        <thead><tr><th>Server</th><th>Copy</th>{head}</tr></thead>
        <tbody>{rows}</tbody>
      </table>
      </div>
      {_test_check(wave)}
      {_wave_actions(project_id, wave)}
    </section>"""


def _move_form(project_id: str, host: str, wave: dict, targets: list[dict]) -> str:
    options = "".join(
        f'<option value="{e(item["id"])}"{" selected" if item["id"] == wave["id"] else ""}>{e(item["name"])}</option>'
        for item in targets
    )
    return (
        f'<td><form class="inline" method="post" action="/projects/{e(project_id)}/waves/move">'
        f'<input type="hidden" name="server" value="{e(host)}">'
        f'<select name="to" aria-label="Move {e(host)} to">{options}</select>'
        f'<button class="quiet" type="submit">Move</button></form></td>'
    )


def _test_check(wave: dict) -> str:
    check = wave.get("test_check")
    if not check:
        return ""
    lines = "".join(
        f"<li>{e(item['hostname'])}: MGN state {e(item['state'] or 'unknown')}, "
        f"test {'started' if item['tested'] else 'not started'}"
        f"{', finalized' if item['test_finalized'] else ''}</li>"
        for item in check.get("servers") or []
    )
    jobs = ", ".join(f"{e(job['job_id'])} {e(job['status'])}" for job in check.get("jobs") or []) or "none"
    missing = (
        f"<p class='alert bad'>Not registered in MGN: {e(', '.join(check['missing']))}</p>"
        if check.get("missing") else ""
    )
    return f"""
      <p class="kicker">What MGN reports · checked {e(check.get('at', ''))}</p>
      <p class="help">Test jobs: {jobs}. This is what MGN reports, not whether the application works. The sign-off is yours.</p>
      <ul>{lines}</ul>
      {missing}"""


def _wave_actions(project_id: str, wave: dict) -> str:
    stage = wave["stage"]
    wave_id = wave["id"]
    if stage == "copying":
        return _wave_form(project_id, wave_id, "test", "Launch a test", "primary")
    if stage == "testing":
        return (
            _wave_form(project_id, wave_id, "check", "Check the test in MGN", "quiet")
            + _wave_form(project_id, wave_id, "accept", "The test passed", "primary")
        )
    if stage == "ready":
        return _wave_form(
            project_id,
            wave_id,
            "switch",
            "Switch this wave to AWS",
            "serious",
            check="I have agreed to switch this wave.",
        )
    if stage == "switched":
        return (
            _wave_form(
                project_id,
                wave_id,
                "finish",
                "Finish this wave",
                "primary",
                check="DNS has moved and the application is verified. Replication for these servers will end.",
            )
            + _wave_form(project_id, wave_id, "rollback", "Record a rollback", "quiet")
        )
    if stage == "verified" and not wave.get("archived"):
        return _wave_form(
            project_id,
            wave_id,
            "archive",
            "Archive the source servers in MGN",
            "quiet",
            check="The old servers are no longer needed for this wave.",
        )
    return ""


def _wave_form(project_id: str, wave_id: str, step: str, label: str, kind: str, check: str = "") -> str:
    box = f'<label class="check"><input type="checkbox" name="confirm" value="yes"> {e(check)}</label>' if check else ""
    return (
        f'<form method="post" action="/projects/{e(project_id)}/waves/{e(wave_id)}/{e(step)}">'
        f"{box}<div class=\"actions\"><button class=\"{e(kind)}\" type=\"submit\">{e(label)}</button></div></form>"
    )


def _inventory_rows(servers: list[dict]) -> str:
    rows = []
    for server in servers:
        ram = max(1, round(int(server["ram_mb"]) / 1024))
        os_line = server.get("os_name") or "Operating system not reported"
        kernel = " · ".join(
            part
            for part in (server.get("kernel") or server.get("os_version") or "", server.get("arch") or "")
            if part
        )
        boot = server.get("boot_mode") or "Boot mode not reported"
        if server.get("disk_used_gb") or server.get("root_free_gb") or server.get("readiness_warnings"):
            free = f"{float(server.get('root_free_gb') or 0):.1f} GB free on root"
        else:
            free = "Free space not reported"
        profile = (
            f"{e(os_line)}<br><span class='muted'>{e(kernel or 'Kernel not reported')} · {e(boot)}</span>"
            f"<br>{e(server['cpu'])} CPU · {ram} GB · {e(server['disk_gb'])} GB disk · {e(free)}"
        )
        services = server.get("services") or []
        badges = (
            "".join(f"<span class='badge'>{e(name)}</span>" for name in services)
            if services
            else "<span class='muted'>None seen</span>"
        )
        warnings = server.get("readiness_warnings") or []
        if warnings:
            items = "".join(f"<li>{e(warning)}</li>" for warning in warnings)
            status = f"<span class='pill warn'>Check</span><ul class='warn-list'>{items}</ul>"
        else:
            status = "<span class='pill ok'>Ready</span>"
        rows.append(f"<tr><td>{e(server['hostname'])}</td><td>{profile}</td><td>{badges}</td><td>{status}</td></tr>")
    return "".join(rows)


def _move_groups(plan: dict) -> str:
    blocks = []
    for group in plan.get("move_groups") or []:
        members = ", ".join(group.get("servers") or [])
        links = group.get("links") or []
        items = (
            "".join(f"<li>{e(link)}</li>" for link in links)
            if links
            else "<li class='muted'>No dependency inside this group.</li>"
        )
        blocks.append(
            f"<article class='group'><h3>{e(group.get('name') or 'Move group')}</h3>"
            f"<p>{e(members)}</p><ul>{items}</ul></article>"
        )
    if not blocks:
        blocks.append("<p class='muted'>No move groups yet.</p>")
    return f"<h3>Move groups and dependencies</h3>{''.join(blocks)}"


def _money(value) -> str:
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def _spend(plan: dict) -> str:
    estimate = plan.get("cost_estimate") or {}
    rows = "".join(
        "<tr>"
        f"<td>{e(row.get('hostname'))}</td>"
        f"<td>{e(row.get('instance_type'))}</td>"
        f"<td>{_money(row.get('monthly_compute_usd'))}</td>"
        f"<td>{_money(row.get('monthly_storage_usd'))}</td>"
        f"<td>{_money(row.get('monthly_total_usd'))}</td>"
        "</tr>"
        for row in estimate.get("servers") or []
    )
    if estimate.get("total_monthly_usd") is None:
        return f"""
    <h3>Estimated monthly AWS spend</h3>
    <div class="spend">
      <p class="total">Not available for this region</p>
      <p class="help">{e(estimate.get('note') or '')} Choose a priced region to see an estimate.</p>
    </div>"""
    return f"""
    <h3>Estimated monthly AWS spend</h3>
    <div class="spend">
      <p class="total">{_money(estimate.get('total_monthly_usd'))} a month</p>
      <p class="help">{e(estimate.get('note') or '')}</p>
      <div class="table-wrap">
      <table>
        <thead><tr><th>Server</th><th>Type</th><th>Compute</th><th>Storage</th><th>Monthly</th></tr></thead>
        <tbody>{rows}</tbody>
      </table>
      </div>
    </div>"""


def _blockers(plan: dict) -> str:
    blockers = plan.get("blockers") or []
    if not blockers:
        return "<p class='pill ok'>No replication blockers in the latest check-in.</p>"
    items = []
    for blocker in blockers:
        warnings = "".join(f"<li>{e(warning)}</li>" for warning in blocker.get("warnings") or [])
        items.append(f"<p><strong>{e(blocker.get('hostname'))}</strong></p><ul class='warn-list'>{warnings}</ul>")
    return "<h3>Replication readiness</h3><div class='blocker'>" + "".join(items) + "</div>"


def _server_rows(servers: list[dict], show_copy: bool) -> str:
    if not servers:
        return '<tr><td colspan="4">No server yet.</td></tr>'
    rows = []
    for server in servers:
        last = (
            e(server.get("replication_state") or "Waiting for the replication agent")
            if show_copy
            else e(", ".join(str(port) for port in server["ports"]) or "none")
        )
        ram = max(1, round(int(server["ram_mb"]) / 1024))
        rows.append(
            f"<tr><td>{e(server['hostname'])}</td><td>{e(server['cpu'])} CPU · {ram} GB</td>"
            f"<td>{e(server['disk_gb'])} GB</td><td>{last}</td></tr>"
        )
    return "".join(rows)


def _role(view: dict, open_details: bool) -> str:
    project = view["project"]
    opened = " open" if open_details else ""
    saved = ""
    if project.get("role_arn"):
        saved = f"<p class='help'>Saved role: {e(project['role_arn'])}</p>"
    return f"""
    <details{opened}>
      <summary>Connect their AWS account</summary>
      <p class="help">Send them the access template. They deploy it in their own AWS account. Paste the RoleArn output from that stack below. The role is <strong>Migrate-{e(project['pk'])}</strong>.</p>
      <p><a href="/projects/{e(project['pk'])}/access">Download the access template</a></p>
      {saved}
      <form method="post" action="/projects/{e(project['pk'])}/role">
        <label for="role_arn">Role ARN</label>
        <input id="role_arn" name="role_arn" type="text" value="{e(project.get('role_arn') or '')}" placeholder="arn:aws:iam::{e(project['account_id'])}:role/Migrate-{e(project['pk'])}">
        <div class="actions"><button class="quiet" type="submit">Save role</button></div>
      </form>
      <details>
        <summary>Show the policies their admin needs</summary>
        <p class="help">Trust policy</p>
        <pre>{e(view['trust'])}</pre>
        <p class="help">Permissions</p>
        <pre>{e(view['permissions'])}</pre>
      </details>
    </details>"""


def _replication_commands(commands: list[dict]) -> str:
    blocks = []
    box = 0
    for item in commands:
        label = f'<p class="help">{e(item.get("label") or "")}</p>'
        command = item.get("command") or ""
        if not command:
            blocks.append(label)
            continue
        blocks.append(label + _command(f"repl-cmd-{box}", command))
        box += 1
    return "".join(blocks)


def _command(element_id: str, command: str) -> str:
    return f"""
    <div class="command">
      <pre id="{e(element_id)}">{e(command)}</pre>
      <button class="quiet" type="button" data-copy="{e(element_id)}">Copy</button>
    </div>"""


def _button(project_id: str, action: str, label: str, kind: str) -> str:
    return (
        f'<form class="inline" method="post" action="/projects/{e(project_id)}/{e(action)}">'
        f'<button class="{e(kind)}" type="submit">{e(label)}</button></form>'
    )


# Application Migration Service rejects UpdateReplicationConfigurationTemplate when
# ec2 and mgn are limited with aws:RequestedRegion, even if the action is listed.
# The service also passes roles that are not only the AWSApplicationMigration* names.
# The MGN roles the tool creates in the client account. Their names all start with this prefix.
MIGRATION_ROLE = "arn:aws:iam::${AWS::AccountId}:role/service-role/AWSApplicationMigration*"
MIGRATION_POLICIES = (
    "arn:aws:iam::aws:policy/service-role/AWSApplicationMigration*",
    "arn:aws:iam::aws:policy/service-role/AWSElasticDisasterRecoveryEc2InstancePolicy",
    "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
)


def _access_statements(_region: str, sub: bool) -> list[dict]:
    def resource(text: str):
        return {"Fn::Sub": text} if sub else text
    return [
        {
            "Sid": "NetworkForLandingZone",
            "Effect": "Allow",
            "Action": ["ec2:*"],
            "Resource": "*",
        },
        {
            "Sid": "ApplicationMigrationService",
            "Effect": "Allow",
            "Action": ["mgn:*"],
            "Resource": "*",
        },
        {
            "Sid": "PassRolesInThisAccount",
            "Effect": "Allow",
            "Action": ["iam:PassRole"],
            "Resource": resource("arn:aws:iam::${AWS::AccountId}:role/*"),
        },
        {
            "Sid": "MigrationRolesOnly",
            "Effect": "Allow",
            "Action": ["iam:GetRole", "iam:CreateRole"],
            "Resource": resource(MIGRATION_ROLE),
        },
        {
            "Sid": "AttachOnlyMigrationPolicies",
            "Effect": "Allow",
            "Action": ["iam:AttachRolePolicy"],
            "Resource": resource(MIGRATION_ROLE),
            "Condition": {"ArnLike": {"iam:PolicyARN": list(MIGRATION_POLICIES)}},
        },
        {
            "Sid": "MgnServiceLinkedRole",
            "Effect": "Allow",
            "Action": ["iam:CreateServiceLinkedRole"],
            "Resource": resource("arn:aws:iam::${AWS::AccountId}:role/aws-service-role/mgn.amazonaws.com/*"),
            "Condition": {"StringEquals": {"iam:AWSServiceName": "mgn.amazonaws.com"}},
        },
        {
            "Sid": "MgnInstanceProfiles",
            "Effect": "Allow",
            "Action": [
                "iam:AddRoleToInstanceProfile",
                "iam:CreateInstanceProfile",
                "iam:GetInstanceProfile",
                "iam:TagInstanceProfile",
                "iam:TagRole",
            ],
            "Resource": [
                resource("arn:aws:iam::${AWS::AccountId}:instance-profile/AWSApplicationMigration*"),
                resource("arn:aws:iam::${AWS::AccountId}:role/AWSApplicationMigration*"),
                resource(MIGRATION_ROLE),
            ],
        },
    ]


def policies(account_id: str, project_id: str, region: str) -> tuple[str, str]:
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{account_id}:root"},
                "Action": "sts:AssumeRole",
                "Condition": {"StringEquals": {"sts:ExternalId": project_id}},
            }
        ],
    }
    permissions = {"Version": "2012-10-17", "Statement": _access_statements(region, sub=False)}
    return json.dumps(trust, indent=2), json.dumps(permissions, indent=2)


def access_template(tool_account_id: str, project_id: str, region: str) -> str:
    if tool_account_id == "123456789012":
        raise ValueError(
            "123456789012 is the local simulator, not a real AWS account. "
            "Set TOOL_ACCOUNT_ID to the account that will host the tool."
        )
    if not tool_account_id.isdigit() or len(tool_account_id) != 12:
        raise ValueError("The tool account id must be 12 digits.")
    if len(project_id) != 12 or any(char not in "0123456789abcdef" for char in project_id):
        raise ValueError("The project id is not valid.")
    if region not in REGION_NAMES:
        raise ValueError("The region is not supported.")
    document = {"Version": "2012-10-17", "Statement": _access_statements(region, sub=True)}
    policy = textwrap.indent(json.dumps(document, indent=2), " " * 12)
    return f"""AWSTemplateFormatVersion: "2010-09-09"
Description: Grants the migration tool access to create the landing zone for this project in {region}.

Parameters:
  ToolAccountId:
    Type: String
    Default: "{tool_account_id}"
    AllowedPattern: "^[0-9]{{12}}$"
    Description: AWS account that hosts the migration tool.
  ExternalId:
    Type: String
    Default: "{project_id}"
    AllowedPattern: "^[a-f0-9]{{12}}$"
    Description: Project id from the migration console. Do not change this.

Resources:
  MigrateAccessRole:
    Type: AWS::IAM::Role
    Properties:
      RoleName: !Sub "Migrate-${{ExternalId}}"
      AssumeRolePolicyDocument:
        Version: "2012-10-17"
        Statement:
          - Effect: Allow
            Principal:
              AWS: !Sub "arn:aws:iam::${{ToolAccountId}}:root"
            Action: sts:AssumeRole
            Condition:
              StringEquals:
                sts:ExternalId: !Ref ExternalId
      Policies:
        - PolicyName: MigrateAccess
          PolicyDocument:
{policy}

Outputs:
  RoleArn:
    Description: Paste this value into the migration console.
    Value: !GetAtt MigrateAccessRole.Arn
"""


def stylesheet() -> str:
    return CSS.read_text(encoding="utf-8")
