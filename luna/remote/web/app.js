// Пульт Луны: лента и ввод для телефона. Без сборки и библиотек.
"use strict";

const KEY = "luna.device";
const $ = (id) => document.getElementById(id);
const feed = $("feed");
let token = "";
try { token = localStorage.getItem(KEY) || ""; } catch (e) { token = ""; }
let epoch = "", seq = 0, alive = true, failures = 0;
let state = {};
let turnOpen = false;  // ход идёт по самой ленте, а не по нынешнему состоянию: история тоже честная
let cur = null, think = null;
const tools = new Map(), cards = new Map();
let todoEl = null;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// Маленький markdown: блоки кода, таблицы, `код`, **жирный**, абзацы.
function inline(s) {
  return esc(s)
    .replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
}

// Ячейки строки таблицы: «|» внутри `кода` и «\|» колонки не делят.
function cells(line) {
  const out = [""];
  for (const tok of line.trim().match(/\\\||`[^`]*`|\||[^|`\\]+|./g) || []) {
    if (tok === "|") out.push("");
    else out[out.length - 1] += tok.replace(/\\\|/g, "|");
  }
  if (line.trim().startsWith("|")) out.shift();
  if (out.length > 1 && !out[out.length - 1].trim()) out.pop();
  return out.map((c) => c.trim());
}

function isDelimiter(line) {
  return line.includes("|") && cells(line).every((c) => /^:?-+:?$/.test(c));
}

function para(lines) {
  return lines.join("").trim() ? "<p>" + inline(lines.join("\n")) + "</p>" : "";
}

function blocks(part) {
  let html = "", buf = [];
  const lines = part.split("\n");
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].includes("|") && i + 1 < lines.length && isDelimiter(lines[i + 1])) {
      const row = (line, tag) => "<tr>" + cells(line).map((c) => "<" + tag + ">" + inline(c) + "</" + tag + ">").join("") + "</tr>";
      let table = row(lines[i], "th");
      for (i += 2; i < lines.length && lines[i].includes("|"); i++) table += row(lines[i], "td");
      i--;
      html += para(buf) + '<div class="table"><table>' + table + "</table></div>";
      buf = [];
    } else if (!lines[i].trim()) {
      html += para(buf);
      buf = [];
    } else {
      buf.push(lines[i]);
    }
  }
  return html + para(buf);
}

function md(text) {
  const parts = String(text).split(/```/);
  let html = "";
  parts.forEach((part, i) => {
    if (i % 2) {
      const body = part.replace(/^[\w+-]*\n/, "");
      html += "<pre><code>" + esc(body) + "</code></pre>";
    } else {
      html += blocks(part);
    }
  });
  return html;
}

function el(tag, cls, html) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (html !== undefined) e.innerHTML = html;
  return e;
}

function nearBottom() {
  return feed.scrollHeight - feed.scrollTop - feed.clientHeight < 120;
}

function add(node) {
  const stick = nearBottom();
  feed.appendChild(node);
  if (stick) feed.scrollTop = feed.scrollHeight;
  return node;
}

function note(text, cls) {
  add(el("div", "msg notice " + (cls || ""), esc(text)));
}

async function api(path, body, signal) {
  const opts = { headers: {}, signal, cache: "no-store" };
  if (token) opts.headers["Authorization"] = "Bearer " + token;
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(path, opts);
  let data = {};
  try { data = await r.json(); } catch (e) { data = {}; }
  if (r.status === 401) { unpaired(""); throw new Error("unpaired"); }
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

function unpaired(err) {
  token = "";
  try { localStorage.removeItem(KEY); } catch (e) { /* приватный режим */ }
  $("pairing").hidden = false;
  feed.hidden = true;
  $("bottom").hidden = true;
  $("pairerr").textContent = err || "";
  $("sub").textContent = "не сопряжено";
}

function paired() {
  $("pairing").hidden = true;
  feed.hidden = false;
  $("bottom").hidden = false;
}

function send(action) {
  return api("/api/send", action).catch((e) => note("Не отправилось: " + e.message, "err"));
}

// --- лента -----------------------------------------------------------------

function resetFeed() {
  feed.innerHTML = "";
  cur = think = todoEl = null;
  turnOpen = false;
  tools.clear(); cards.clear();
}

function agentText(text) {
  if (!cur) { cur = add(el("div", "msg agent")); cur._raw = ""; }
  cur._raw += text;
  const stick = nearBottom();
  cur.innerHTML = md(cur._raw);
  if (stick) feed.scrollTop = feed.scrollHeight;
}

function thinking(text) {
  if (!think) {
    think = add(el("details", "msg think"));
    think.innerHTML = "<summary>💭 рассуждает…</summary><div></div>";
  }
  think.lastChild.textContent += text;
}

function toolCall(d) {
  const t = el("details", "msg tool");
  t.innerHTML = '<summary><span class="mark">⋯</span> <span class="name">' + esc(d.name) +
    "</span> " + esc(d.intent || "") + '</summary><pre class="out"></pre>';
  tools.set(String(d.id), t);
  cur = think = null;
  add(t);
}

function toolResult(d) {
  const t = tools.get(String(d.id));
  if (!t) return;
  t.classList.add(d.ok ? "ok" : "bad");
  t.querySelector(".mark").textContent = d.ok ? "✓" : "✗";
  if (d.summary) t.querySelector("summary").append(" — " + d.summary);
  if (d.output) t.querySelector(".out").textContent = d.output;
}

function guardAsk(d) {
  const c = el("div", "msg card ask");
  const args = JSON.stringify(d.args || {}, null, 1);
  c.innerHTML = '<div class="q">🛡 Разрешить ' + esc(d.tool) + "?</div>" +
    (d.intent ? "<div>" + esc(d.intent) + "</div>" : "") +
    (d.reason ? '<div class="dim">' + esc(d.reason) + "</div>" : "") +
    '<div class="args">' + esc(args.length > 3000 ? args.slice(0, 3000) + "…" : args) + "</div>" +
    '<div class="row"></div>';
  const row = c.querySelector(".row");
  for (const [label, decision, cls] of [["Да", "yes", "primary"], ["Всегда", "always", ""],
    ["Нет", "no", ""], ["Стоп", "stop", "danger"]]) {
    const b = el("button", "btn small " + cls, label);
    b.onclick = () => { send({ type: "guard", id: d.id, decision }); resolve(c, label); };
    row.appendChild(b);
  }
  cards.set("g:" + d.id, c);
  cur = null;
  add(c);
  attention("Луна ждёт решения");
}

function askUser(d) {
  const c = el("div", "msg card ask");
  c.innerHTML = '<div class="q">❓ ' + esc(d.question) + '</div><div class="row"></div>';
  const row = c.querySelector(".row");
  for (const opt of d.options || []) {
    const b = el("button", "btn small", esc(opt));
    b.onclick = () => { send({ type: "answer", id: d.id, text: String(opt) }); resolve(c, opt); };
    row.appendChild(b);
  }
  const input = el("textarea"); input.rows = 1; input.placeholder = "Свой ответ…";
  const ok = el("button", "btn small primary", "Ответить");
  ok.onclick = () => {
    const text = input.value.trim();
    if (!text) return;
    send({ type: "answer", id: d.id, text }); resolve(c, text);
  };
  row.append(input, ok);
  cards.set("a:" + d.id, c);
  cur = null;
  add(c);
  attention("Луна задала вопрос");
}

function resolve(card, text) {
  if (!card || card._done) return;
  card._done = true;
  const row = card.querySelector(".row");
  if (row) row.outerHTML = '<div class="dim">→ ' + esc(text) + "</div>";
}

function todo(items) {
  if (!todoEl) todoEl = add(el("div", "msg card todo"));
  todoEl.innerHTML = "<div class='q'>План</div><ol>" + (items || []).map((it) =>
    '<li class="' + esc(it.status) + '">' + esc(it.text) + "</li>").join("") + "</ol>";
}

const DECISIONS = { yes: "Да", always: "Всегда", always_project: "Всегда в проекте", no: "Нет",
  stop: "Стоп", edit: "Правка", no_replace: "Нет, вместо этого…", allow: "разрешено", deny: "отказ" };

function onEvent(d) {
  // дети (спутники, рой) — только вехи и то, что ждёт человека
  if (d.agent_id && !["guard.ask", "guard.verdict", "ask.user"].includes(d.type)) {
    if (d.type === "agent.spawn") note("✦ " + (d.name || "спутник") + " — " + (d.role || "в работе"));
    else if (d.type === "agent.done") note("✦ " + (d.name || "спутник") + " сдал: " + (d.summary || "").slice(0, 300));
    return;
  }
  switch (d.type) {
    case "agent.text": agentText(d.text || ""); break;
    case "agent.text.done": cur = null; break;
    case "agent.thinking": thinking(d.text || ""); break;
    case "thinking.summary": if (think) think.firstChild.textContent = "💭 " + d.text; break;
    case "tool.call": toolCall(d); break;
    case "tool.output": { const t = tools.get(String(d.id)); if (t) t.querySelector(".out").textContent += d.text || ""; break; }
    case "tool.result": toolResult(d); break;
    case "guard.ask": guardAsk(d); break;
    case "guard.verdict": resolve(cards.get("g:" + d.id), DECISIONS[d.decision] || d.decision); break;
    case "ask.user": askUser(d); break;
    case "todo": todo(d.items); break;
    case "turn.start": cur = think = null; turnOpen = true; break;
    case "turn.done": cur = think = null; turnOpen = false;
      if (d.reason && d.reason !== "end") note("Ход окончен: " + d.reason, "warn");
      break;
    case "error": note("✗ " + (d.message || "ошибка"), "err"); break;
    case "notice": note(d.text || "", d.level === "warn" ? "warn" : ""); break;
    case "btw.answer": add(el("div", "msg card", "<div class='q'>в сторону</div>" + md(d.text || ""))); break;
    case "nibbler.say": if (d.to !== "agent") note("Ниблер: " + (d.text || "")); break;
    case "context.compacted": note("🌊 прилив: контекст " + d.before_pct + "% → " + d.after_pct + "%"); break;
    case "session.rewound": note("↶ откат к ходу " + d.turn); break;
    case "usage": if (d.context_pct !== undefined) state.ctx = d.context_pct; header(); break;
    case "mode.changed": state.mode = d.mode; header(); break;
    default: break;
  }
}

function onCommand(d) {
  switch (d.type) {
    case "user.message": {
      if (!d.text) break;
      cur = think = null;
      const u = el("div", "msg user" + (turnOpen && (d.delivery || "inject") === "inject" ? " inject" : ""));
      u.textContent = d.text;
      add(u);
      feed.scrollTop = feed.scrollHeight;
      break;
    }
    case "guard.answer": resolve(cards.get("g:" + d.id), DECISIONS[d.decision] || d.decision); break;
    case "user.answer": resolve(cards.get("a:" + d.id), d.text); break;
    case "interrupt": note("⏹ ход прерван"); break;
    case "shell": add(el("div", "msg user", "<code>!" + esc(d.command) + "</code>")); break;
    default: break;
  }
}

function header() {
  const busy = !!state.busy;
  document.body.classList.toggle("busy", busy);
  $("stop").hidden = !busy;
  $("title").textContent = state.title || "Луна";
  const bits = [state.model || "модель не выбрана", state.mode || ""];
  if (state.ctx !== undefined) bits.push("контекст " + state.ctx + "%");
  bits.push(busy ? "работает…" : "ждёт");
  $("sub").textContent = bits.filter(Boolean).join(" · ");
  $("moon").textContent = state.newmoon ? "🌑" : (busy ? "🌔" : "🌕");
}

function attention(text) {
  if (document.hidden) document.title = "❗ " + text;
  try { if (navigator.vibrate) navigator.vibrate(120); } catch (e) { /* нет вибро */ }
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) document.title = "Луна · пульт"; });

// --- опрос -------------------------------------------------------------------

async function loop() {
  while (alive && token) {
    try {
      const q = "/api/events?epoch=" + encodeURIComponent(epoch) + "&after=" + seq + "&wait=" + (seq ? 25 : 0);
      const ctl = new AbortController();
      const timer = setTimeout(() => ctl.abort(), 40000);
      const data = await api(q, undefined, ctl.signal);
      clearTimeout(timer);
      failures = 0;
      if (data.reset || data.epoch !== epoch) resetFeed();
      epoch = data.epoch; seq = data.seq;
      Object.assign(state, data.state || {});
      for (const item of data.items || []) {
        if (item.kind === "ui") continue; // записи интерфейса хоста — для другой Луны
        try { (item.kind === "command" ? onCommand : onEvent)(item.data || {}); }
        catch (e) { console.error(e); }
      }
      header();
    } catch (e) {
      if (!token) return;
      failures++;
      $("sub").textContent = "нет связи, повторяю…";
      await new Promise((r) => setTimeout(r, Math.min(15000, 1000 * failures)));
    }
  }
}

async function pairFromHash() {
  const m = location.hash.match(/pair=([\w-]+)/); // дальше может идти &fp=… для другой Луны
  if (!m) return;
  history.replaceState(null, "", location.pathname);
  try {
    const name = (navigator.userAgentData && navigator.userAgentData.platform) ||
      (navigator.userAgent.match(/\(([^;)]+)/) || [])[1] || "телефон";
    const r = await fetch("/api/pair", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: m[1], name }) });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.token) { unpaired(data.error || "Ссылка не подошла — сделай новую /pair."); return; }
    token = data.token;
    try { localStorage.setItem(KEY, token); } catch (e) { /* приватный режим: до закрытия вкладки */ }
  } catch (e) {
    unpaired("Не удалось связаться с Луной: " + e.message);
  }
}

// --- ввод --------------------------------------------------------------------

const input = $("input");
function grow() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, innerHeight * 0.4) + "px"; }
input.addEventListener("input", grow);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(); }
});
function submit() {
  const text = input.value;
  if (!text.trim()) return;
  input.value = ""; grow();
  send({ type: "say", text });
}
$("send").onclick = submit;
$("stop").onclick = () => send({ type: "interrupt" });

(async () => {
  await pairFromHash();
  if (!token) { unpaired($("pairerr").textContent); return; }
  paired();
  loop();
})();
