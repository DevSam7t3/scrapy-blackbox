"use strict";

// Everything from the recording is inserted as text, and never as HTML. The only
// exception is a saved page, which is shown in a frame without any rights.

const data = JSON.parse(document.getElementById("data").textContent);
const requests = data.requests;
const byId = new Map(requests.map((request) => [request.id, request]));
const childrenOf = new Map();
for (const request of requests) {
  if (!request.parent) continue;
  if (!childrenOf.has(request.parent)) childrenOf.set(request.parent, []);
  childrenOf.get(request.parent).push(request);
}
const replayOf = new Map((data.replay?.pages ?? []).map((page) => [page.request, page]));
const pages = requests.filter((request) => !request.is_minor);

const PART = 50;

// Helpers

/** Create an element. Children that are text stay text. */
function h(name, attributes, ...children) {
  const [tag, ...classes] = name.split(".");
  const element = document.createElement(tag || "div");
  if (classes.length) element.className = classes.join(" ");
  for (const [key, value] of Object.entries(attributes ?? {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) element.addEventListener(key.slice(2), value);
    else element.setAttribute(key, value === true ? "" : value);
  }
  element.append(...children.flat(Infinity).filter((child) => child || child === 0));
  return element;
}

const ICONS = {
  bad: "M12 8v5M12 16.5v.01M12 3.5 2.5 20h19L12 3.5Z",
  good: "M20 6 9.5 17 4 11.5",
  open: "M12 7v5l3 2M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z",
  skipped: "M5 12h14",
  chevron: "m9 5 7 7-7 7",
  back: "m15 5-7 7 7 7",
  copy: "M9 9h11v11H9zM5 15H4V4h11v1",
  info: "M12 11v5M12 7.5v.01M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z",
};

function icon(name, className = "") {
  const space = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(space, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", `icon ${className}`);
  const path = document.createElementNS(space, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

const format = (number) => number.toLocaleString();
const plural = (count, word) => `${format(count)} ${word}${count === 1 ? "" : "s"}`;
const recorded = (text, tag = "span") => h(`${tag}.recorded`, null, String(text));

function duration(ms) {
  if (ms < 1) return "under 1 ms";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ${Math.round(seconds % 60)} s`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function fileSize(bytes) {
  if (bytes < 1024) return `${bytes} bytes`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** The part of a URL that tells the pages of one site apart. */
function shortUrl(request) {
  const start = request.url.indexOf(request.host);
  const path = start < 0 ? request.url : request.url.slice(start + request.host.length);
  return path || "/";
}

function valueText(value) {
  if (value === null || value === undefined || value === "") return "empty";
  if (typeof value !== "object") return String(value);
  // A list or a dict of simple values is easier to read in lines.
  const entries = Object.entries(value);
  if (!entries.length) return "empty";
  if (entries.some(([, inner]) => inner !== null && typeof inner === "object")) return JSON.stringify(value, null, 2);
  return entries.map(([name, inner]) => (Array.isArray(value) ? "" : `${name}: `) + (inner ?? "empty")).join("\n");
}

const isEmpty = (value) =>
  value === null || value === undefined || value === "" ||
  (typeof value === "object" && Object.keys(value).length === 0);

const TONE_WORDS = {
  bad: "Needs attention",
  good: "Worked",
  open: "Not clear",
  skipped: "Skipped",
};

const linkTo = (request) => `#/request/${encodeURIComponent(request.id)}`;

let toastTimer;
function toast(text) {
  const element = document.getElementById("status");
  element.textContent = text;
  element.classList.add("is-shown");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.remove("is-shown"), 3000);
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // Some browsers do not allow it for a local file.
    const area = h("textarea", { "aria-hidden": "true" });
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  toast("Copied. Paste it in the folder of your project.");
}

const copyButton = (label, text, isPrimary) =>
  h(`button.button${isPrimary ? ".primary" : ""}`, { type: "button", onclick: () => copy(text) },
    icon("copy"), label);

function notice(kind, ...lines) {
  return h(`div.notice.${kind}`, null, icon(kind === "bad" ? "bad" : "info"),
    h("div", null, lines.map((line) => h("p", null, line))));
}

/** A fold whose content is only made when somebody opens it. */
function fold(title, aside, fill, isOpen = false) {
  const body = h("div.fold");
  const element = h("details", { open: isOpen },
    h("summary", null, icon("chevron", "chevron"), title, aside && h("span.aside", null, aside)), body);
  const make = () => { if (!body.childNodes.length) body.append(...[fill()].flat(Infinity).filter(Boolean)); };
  if (isOpen) make();
  element.addEventListener("toggle", () => element.open && make());
  return element;
}

/** Show a long list in parts, so that ten thousand rows stay quick. */
function longList(entries, makeRow, className = "", part = PART) {
  const list = h(`ul.rows${className}`);
  const more = h("button.button", { type: "button" });
  const holder = h("div", null, list, h("div.actions", null, more));
  let shown = 0;
  const add = (moveFocus) => {
    const next = entries.slice(shown, shown + part).map((entry) => h("li", null, makeRow(entry)));
    list.append(...next);
    shown += next.length;
    const left = entries.length - shown;
    more.parentElement.hidden = left <= 0;
    more.textContent = `Show ${format(Math.min(part, left))} more of ${format(left)}`;
    if (moveFocus) next[0]?.querySelector("a, button")?.focus();
  };
  more.addEventListener("click", () => add(true));
  add(false);
  return holder;
}

function requestRow(request) {
  const text = request.problem ?? (request.tone === "good" ? resultText(request) : request.summary);
  return h("a.row", { href: linkTo(request) },
    icon(request.tone, `tone-${request.tone}`),
    h("span.row-main", null,
      h("span.row-title.one-line.recorded", { title: request.url }, shortUrl(request)),
      h("span.row-text.one-line.recorded", null, h("span.unseen", null, `${TONE_WORDS[request.tone]}: `), text)),
    h("span.row-end", null, request.callback),
    icon("chevron", "chevron"));
}

const shorten = (text, length = 160) => (text.length > length ? `${text.slice(0, length)}…` : text);

function resultText(request) {
  const page = request.page;
  if (!page) return request.summary;
  const parts = [];
  if (page.n_items) parts.push(plural(page.n_items, "item"));
  if (page.n_requests) parts.push(plural(page.n_requests, "request"));
  return parts.join(" and ") || `status ${page.status}`;
}

// Overview

function overview() {
  const { run, counts } = data;
  const failed = counts.failed;
  document.title = `${run.spider}: crawl report`;
  return [
    h("p.eyebrow", null, runLine()),
    h("h1", null, failed
      ? `${format(failed)} of ${plural(counts.pages, "page")} need${failed === 1 ? "s" : ""} attention`
      : counts.pages ? `All ${plural(counts.pages, "page")} worked` : "Nothing was recorded"),
    h("p.lead", null, leadText(failed)),
    data.warnings.map((warning) => notice("bad", h("strong", null, "A field got lost"), recorded(warning))),
    data.gaps.length > 0 && notice("open", h("strong", null, "This recording is not complete"), ...data.gaps),
    data.problems.length > 0 && problemSection(),
    data.replay && replayTeaser(),
    figureSection(),
    aboutSection(),
  ];
}

function runLine() {
  const { run } = data;
  const parts = [];
  if (run.started_at) {
    parts.push(new Date(run.started_at).toLocaleString(undefined, { dateStyle: "long", timeStyle: "short" }));
  }
  if (run.seconds) parts.push(duration(run.seconds * 1000));
  if (run.finish_reason && run.finish_reason !== "finished") parts.push(`stopped: ${run.finish_reason}`);
  if (run.status !== "finished") parts.push(run.status);
  return parts.join("  ·  ");
}

function leadText(failed) {
  if (!failed) return "Every page that the spider asked for was downloaded and parsed.";
  const count = data.problems.length;
  if (count < 2) return "They all have the same problem. Open it to see the pages.";
  return `There are ${count} different problems. The most frequent one comes first.`;
}

function problemSection() {
  const row = (problem) => h("a.row", { href: listLink({ problem: problem.title, callback: problem.callback }) },
    h("span.count.number.tone-bad", null, format(problem.count)),
    h("span.row-main", null,
      h("span.row-title.recorded", null, problem.title),
      h("span.row-text", null, `${problem.count === 1 ? "page" : "pages"} of ${problem.callback}`)),
    icon("chevron", "chevron"));
  const first = data.problems.slice(0, 5);
  const rest = data.problems.slice(5);
  const list = (problems) => h("ul.rows.problems", null, problems.map((problem) => h("li", null, row(problem))));
  return h("section.near", { "aria-labelledby": "problems" },
    h("h2", { id: "problems" }, "What went wrong"),
    list(first),
    rest.length > 0 && fold(`${plural(rest.length, "more problem")}`, null, () => list(rest)));
}

function replayTeaser() {
  const counts = replayCounts();
  return h("section", null,
    h("h2", null, "After your last change"),
    h("ul.rows", null, h("li", null, h("a.row", { href: "#/replay" },
      h("span.row-main", null,
        h("span.row-title", null, counts.map(([name, count]) => `${format(count)} ${name}`).join(", ")),
        h("span.row-text", null, "The current code on the saved pages")),
      icon("chevron", "chevron")))));
}

const STAGE_WORDS = { download: "Download", callback: "Your callback", pipelines: "Pipelines" };

function figureSection() {
  const { counts, stages } = data;
  const known = Object.keys(STAGE_WORDS).filter((name) => stages[name] !== undefined);
  const slowest = known.sort((a, b) => stages[b] - stages[a])[0];
  const figure = (name, value, note) => h("div", null, h("dt", null, name),
    h("dd.number", null, value, note && h("div.note", null, note)));
  return h("section.low", null,
    h("h2", null, "The crawl in numbers"),
    h("dl.figures", null,
      figure("Pages", format(counts.pages)),
      figure("Items", format(counts.items)),
      slowest && figure("Slowest step", STAGE_WORDS[slowest], `${duration(stages[slowest])} for a page`),
      counts.skipped > 0 && figure("Skipped", format(counts.skipped), "such as duplicates")),
    h("div.folds", null, fold("Pages of each callback", null, () => callbackTable())));
}

function callbackTable() {
  return h("ul.rows", null, data.callbacks.map((callback) => h("li", null,
    h("a.row", { href: listLink({ show: "all", callback: callback.name }) },
      h("span.row-main", null,
        h("span.row-title", null, callback.name),
        h("span.row-text", null, [plural(callback.pages, "page"), plural(callback.items, "item"),
          callback.failed && `${format(callback.failed)} with a problem`].filter(Boolean).join(", "))),
      icon("chevron", "chevron")))));
}

function aboutSection() {
  const { left_out: left, run } = data;
  const missing = [
    left.requests > 0 && `${plural(left.requests, "request")} are not in this report.`,
    left.bodies > 0 && `${plural(left.bodies, "saved page")} are left out, so they have no preview.`,
    left.hidden > 0 && `${plural(left.hidden, "request")} are hidden, because the project asked for that.`,
  ].filter(Boolean);
  const facts = {
    "Run": run.id,
    "Spider arguments": isEmpty(run.arguments) ? null : run.arguments,
    "Git commit": run.git_commit,
    ...run.versions,
    "Report made": new Date(run.created_at).toLocaleString(),
  };
  return h("section.low", null,
    h("h2", null, "About this report"),
    missing.length > 0 && h("p", null, missing.join(" "), " The recording has everything."),
    h("p.gap.quiet", null, "It can hold private data from the pages and items. Make one without saved pages before you share it: ",
      h("span.mono", null, "--no-bodies")),
    h("div.folds", null, fold("Run and versions", null, () => valueList(facts))));
}

// Requests

function listLink(filters) {
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value));
  return `#/requests${query.size ? `?${query}` : ""}`;
}

const SHOWN = {
  bad: "Needs attention",
  good: "Worked",
  other: "Skipped or not clear",
  all: "All",
};

const isShown = (request, show) =>
  show === "all" || request.tone === show || (show === "other" && ["open", "skipped"].includes(request.tone));

function requestList(query) {
  document.title = `Pages, ${data.run.spider}`;
  const hasProblems = pages.some((request) => request.tone === "bad");
  const filters = {
    show: query.get("show") || (query.get("problem") || hasProblems ? "bad" : "all"),
    q: query.get("q") ?? "",
    problem: query.get("problem") ?? "",
    callback: query.get("callback") ?? "",
    host: query.get("host") ?? "",
    status: query.get("status") ?? "",
    tag: query.get("tag") ?? "",
  };
  const results = h("div");
  const chips = h("div.chips", { role: "group", "aria-label": "Which pages" });

  const fits = (request, show) => {
    const text = `${request.url} ${request.key ?? ""}`.toLowerCase();
    return isShown(request, show) &&
      (!filters.q || text.includes(filters.q.toLowerCase())) &&
      (!filters.problem || request.problem === filters.problem) &&
      (!filters.callback || request.callback === filters.callback) &&
      (!filters.host || request.host === filters.host) &&
      (!filters.status || String(request.status ?? "none") === filters.status) &&
      (!filters.tag || request.tags.includes(filters.tag));
  };

  const update = () => {
    // Kept in the address, so that "back" and a bookmark show the same list.
    history.replaceState(null, "", listLink(filters));
    const numbers = Object.keys(SHOWN).map((show) => [show, pages.filter((request) => fits(request, show)).length]);
    // A choice without any page would only be in the way.
    chips.replaceChildren(...numbers.filter(([show, count]) => count || show === filters.show).map(([show, count]) =>
      h("button.chip", { type: "button", "aria-pressed": String(filters.show === show),
        onclick: () => { filters.show = show; update(); } },
      `${SHOWN[show]} `, h("span.number", null, format(count)))));
    const found = pages.filter((request) => fits(request, filters.show));
    results.replaceChildren(found.length ? longList(found, requestRow) : h("div.empty", null,
      h("h3", null, "No page fits"),
      h("p", null, "Try another word, or show all pages."),
      h("div.actions", null, h("a.button", { href: listLink({ show: "all" }) }, "Show all pages"))));
  };

  let timer;
  const search = h("input", { type: "search", id: "search", value: filters.q, autocomplete: "off",
    oninput: (event) => { clearTimeout(timer); timer = setTimeout(() => { filters.q = event.target.value; update(); }, 150); } });
  const choice = (name, label, values) => values.length > 1 && h("label.field", null, h("span", null, label),
    h("select", { onchange: (event) => { filters[name] = event.target.value; update(); } },
      h("option", { value: "" }, "All"),
      values.map((value) => h("option", { value, selected: value === filters[name] }, value))));
  const distinct = (values) => [...new Set(values)].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  const more = [
    choice("callback", "Callback", distinct(pages.map((request) => request.callback))),
    choice("status", "Status", distinct(pages.map((request) => String(request.status ?? "none")))),
    choice("host", "Site", distinct(pages.map((request) => request.host))),
    choice("tag", "Tag", distinct(pages.flatMap((request) => request.tags))),
    choice("problem", "Problem", distinct(data.problems.map((problem) => problem.title))),
  ].filter(Boolean);
  const isFiltered = ["callback", "status", "host", "tag"].some((name) => filters[name]);

  update();
  return [
    h("h1.long", null, filters.problem || "Pages"),
    h("div.tools", null,
      h("label.field", null, h("span", null, "Search in the addresses"), search),
      chips,
      more.length > 0 && h("details", { open: isFiltered && !filters.problem },
        h("summary", null, icon("chevron", "chevron"), "More filters"),
        h("div.filters", null, more))),
    h("section.near", { "aria-label": "Results" }, results),
  ];
}

// One request

function requestDetails(id, query) {
  const request = byId.get(id);
  if (!request || request.is_hidden) return notFound("This page is not in the report.");
  document.title = `${shorten(shortUrl(request), 60)}, ${data.run.spider}`;
  const replayed = replayOf.get(id);
  const isOpenable = /^https?:\/\//i.test(request.url);
  return [
    h("a.back", { href: lastList }, icon("back"), "Pages"),
    h("p.eyebrow.recorded", null, isOpenable
      ? h("a", { href: request.url, target: "_blank", rel: "noopener noreferrer" }, request.url)
      : request.url),
    h("h1.long.recorded", null, headline(request)),
    h("p.lead", null, h("span.badge", { class: `badge tone-${request.tone}` }, icon(request.tone), TONE_WORDS[request.tone]),
      `${request.callback || "no callback"}, ${request.tone === "good" ? resultText(request) : `status ${request.status ?? "unknown"}`}`),
    request.command && h("div.actions", null, copyButton("Copy replay command", request.command, true)),
    request.notes.length > 0 && notice("info", ...request.notes.map((note) => recorded(note))),
    replayed && replayed.outcome !== "same" && h("section", null,
      h("h2", null, "After your last change"),
      h("p.recorded", null, sentence(replayed.difference)), replayDetails(replayed)),
    errorSection(request),
    itemSection(request),
    pathSection(request),
    h("section.low", null,
      h("h2", null, "More about this page"),
      h("div.folds", null,
        attemptList(request) && request.answer !== "download_failed" &&
          fold("Attempts", String(request.attempts.length), () => attemptList(request)),
        request.page && fold("Saved page", savedAside(request.page), () => savedPage(request.page), query.get("show") === "page"),
        fold("Time", null, () => timing(request)),
        Object.entries(request.details).map(([name, values]) => fold(name, null, () => valueList(values))))),
  ];
}

const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1);

function headline(request) {
  if (request.answer === "worked" && request.page) return "Everything worked";
  return shorten(sentence(request.problem ?? request.summary), 200);
}

/** Only what the headline and the items do not say already. */
function errorSection(request) {
  if (request.tone !== "bad") return null;
  const isDownload = request.answer === "download_failed";
  const tracebacks = request.errors.filter((error) => error.stage !== "download" && error.traceback);
  if (request.answer === "missing_field" && !tracebacks.length) return null;
  return h("section", null,
    h("h2", null, "What happened"),
    h("p.recorded", null, sentence(shorten(request.summary, 600))),
    tracebacks.map((error) => h("pre.recorded", { tabindex: "0", "aria-label": `Error in the ${error.stage}` }, error.traceback)),
    isDownload && attemptList(request));
}

function attemptList(request) {
  if (!request.attempts.length) return null;
  return h("ol.path", null, request.attempts.map((attempt, number) =>
    h(`li${number === request.attempts.length - 1 ? ".here" : ""}`, null,
      h("span.step-title", null, `${{ retry: "Tried again", redirect: "Redirected" }[attempt.kind] ?? "First try"}: `,
        attempt.status ?? "no answer"),
      h("div.small.quiet.recorded", null, attempt.error ? shorten(attempt.error, 300) : attempt.url))));
}

function itemSection(request) {
  if (!request.items.length) return null;
  // The ones with a problem first.
  const order = (item) => (item.missing.length || item.outcome !== "scraped" ? 0 : 1);
  const items = [...request.items].sort((a, b) => order(a) - order(b));
  return h("section", null,
    h("h2", null, items.length === 1 ? "The item" : `${format(items.length)} items`),
    items.slice(0, 3).map((item) => itemCard(item)),
    items.length > 3 && h("div.folds", null,
      fold(plural(items.length - 3, "more item"), null, () => items.slice(3).map((item) => itemCard(item)))));
}

const OUTCOME_WORDS = {
  scraped: ["good", "Exported"],
  dropped: ["bad", "Dropped by a pipeline"],
  error: ["bad", "Failed in a pipeline"],
  filtered: ["skipped", "Removed by a middleware"],
  unfinished: ["open", "Not finished"],
};

function itemCard(item) {
  const [tone, word] = OUTCOME_WORDS[item.outcome] ?? ["open", "Result unknown"];
  const missing = new Set(item.missing);
  const values = Object.entries(item.values ?? {}).sort(([a], [b]) => missing.has(b) - missing.has(a));
  for (const name of missing) if (!(name in (item.values ?? {}))) values.unshift([name, null]);
  return h("div.item", null,
    h("div.item-head", null, h("h3.recorded", null, item.class),
      h("span.badge", { class: `badge tone-${tone}` }, icon(tone), word)),
    item.reason && h("p.recorded.small", null, item.reason),
    values.length ? h("dl.values", null, values.map(([name, value]) => {
      const changed = item.final && name in item.final;
      return h(missing.has(name) ? "div.is-missing" : "div", null, h("dt.recorded", null, name),
        h("dd.recorded", null, longText(missing.has(name) && isEmpty(value) ? "missing" : valueText(value)),
          changed && h("div.small.quiet", null, "After the pipelines: ", longText(valueText(item.final[name])))));
    })) : h("p.quiet.small", null, "The values were not saved at this level."));
}

function longText(text) {
  if (text.length <= 300) return text;
  const holder = h("span", null, `${text.slice(0, 280)}… `);
  holder.append(h("button.link", { type: "button", onclick: () => holder.replaceChildren(text) }, "Show all"));
  return holder;
}

function pathSection(request) {
  const way = [];
  for (let each = request; each && !way.includes(each); each = byId.get(each.parent)) way.unshift(each);
  const children = childrenOf.get(request.id) ?? [];
  const step = (each) => h(`li${each === request ? ".here" : ""}`, null,
    each === request || each.is_hidden
      ? h("span.step-title.recorded", null, each.is_hidden ? "A hidden request" : shortUrl(each))
      : h("a.step-title.recorded", { href: linkTo(each) }, shortUrl(each)),
    !each.is_hidden && h("div.small.quiet", null, each === request ? "This page" : `${each.callback}, ${resultText(each)}`));
  // A spider that follows "next" links can have a very long way.
  const hidden = way.length > 8 ? way.slice(2, -4) : [];
  const start = hidden.length ? way.slice(0, 2) : way;
  const end = hidden.length ? way.slice(-4) : [];
  const list = h("ol.path", null, start.map(step));
  if (hidden.length) {
    const more = h("li", null, h("button.chip", { type: "button",
      onclick: () => more.replaceWith(...hidden.map(step)) }, `Show ${plural(hidden.length, "step")} between`));
    list.append(more, ...end.map(step));
  }
  return h("section", null,
    h("h2", null, "How the spider got here"),
    list,
    children.length > 0 && h("div.folds", null,
      fold("Where it went from here", plural(children.length, "request"), () => tree(children))));
}

/** The requests that a page led to. Each can be opened to see its own. */
function tree(children) {
  return longList(children, (child) => {
    const own = childrenOf.get(child.id)?.length ?? 0;
    return own ? h("div", null, requestRow(child),
      fold(`${plural(own, "request")} from there`, null, () => tree(childrenOf.get(child.id)))) : requestRow(child);
  });
}

function timing(request) {
  const words = { waiting: "Waiting in the queue", ...STAGE_WORDS };
  const known = Object.entries(words).filter(([name]) => request.timing[name] !== undefined);
  if (!known.length) return h("p.quiet", null, "No times were recorded.");
  return h("dl.values", null, known.map(([name, word]) => h("div", null, h("dt", null, word),
    h("dd.number", null, duration(request.timing[name])))));
}

function valueList(values) {
  const entries = Object.entries(values).filter(([, value]) => value !== null && value !== undefined);
  return h("dl.values.plain", null, entries.map(([name, value]) => h("div", null, h("dt.recorded", null, name),
    h("dd.recorded.mono", null, longText(Array.isArray(value) ? value.map(valueText).join("\n") : valueText(value))))));
}

// Saved pages

const savedAside = (page) => (page.body ? fileSize(page.size) : "not in this report");

// A frame without rights cannot run scripts, but some tags could still connect.
const TAGS_THAT_CONNECT = /<(?=(?:link|meta|base|iframe|frame|object|embed|portal)\b)/gi;

function savedPage(page) {
  if (!page.body) {
    const reason = page.is_saved
      ? "It was left out to keep the report small. The recording has it."
      : `The page is ${page.body_text}.`;
    return h("p.quiet", null, reason);
  }
  const holder = h("div", null, h("p.quiet", null, "Opening the page…"));
  bodyText(page).then((text) => showPage(holder, page, text), () => {
    holder.replaceChildren(h("p.quiet", null, "This browser cannot open the page. Use a current one, or scrapy blackbox show."));
  });
  return holder;
}

async function bodyText(page) {
  const packed = atob(document.getElementById(`body-${page.body}`).textContent);
  const bytes = Uint8Array.from(packed, (character) => character.charCodeAt(0));
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate"));
  const body = await new Response(stream).arrayBuffer();
  let decoder;
  try {
    decoder = new TextDecoder(page.encoding || "utf-8");
  } catch {
    decoder = new TextDecoder("utf-8");
  }
  return decoder.decode(body);
}

function showPage(holder, page, text) {
  const views = h("div");
  const isHtml = page.type === "HtmlResponse";
  const buttons = [];
  const choose = (name) => {
    for (const button of buttons) button.setAttribute("aria-pressed", String(button.dataset.view === name));
    views.replaceChildren(name === "preview" ? preview(text) : source(text));
  };
  for (const [name, label] of isHtml ? [["preview", "Preview"], ["source", "Source"]] : []) {
    buttons.push(h("button.chip", { type: "button", "data-view": name, onclick: () => choose(name) }, label));
  }
  holder.replaceChildren(h("div.chips", { role: "group", "aria-label": "How to show the page" }, buttons), views);
  choose(isHtml ? "preview" : "source");
}

function preview(text) {
  const frame = h("iframe", { sandbox: "", title: "The saved page", referrerpolicy: "no-referrer" });
  frame.srcdoc = text.replace(TAGS_THAT_CONNECT, "<disabled-");
  return h("div", null, frame,
    h("p.small.quiet.gap", null, "A saved copy. Scripts, images and styles of the site do not load, so it can look plain."));
}

function source(text) {
  const code = h("pre.recorded", { tabindex: "0", "aria-label": "Source" });
  const summary = h("p.small.quiet", { role: "status" });
  let marks = [];
  let current = -1;
  const go = () => {
    marks[current]?.classList.remove("current");
    current = (current + 1) % marks.length;
    marks[current].classList.add("current");
    marks[current].scrollIntoView({ block: "center" });
    summary.textContent = `${format(current + 1)} of ${format(marks.length)}`;
  };
  const find = (word) => {
    marks = [];
    current = -1;
    summary.textContent = "";
    if (word.length < 2) return code.replaceChildren(text);
    const parts = [];
    const lower = text.toLowerCase();
    let from = 0;
    for (let at = lower.indexOf(word.toLowerCase()); at >= 0 && marks.length < 1000; at = lower.indexOf(word.toLowerCase(), from)) {
      const mark = h("mark", null, text.slice(at, at + word.length));
      parts.push(text.slice(from, at), mark);
      marks.push(mark);
      from = at + word.length;
    }
    code.replaceChildren(...parts, text.slice(from));
    if (marks.length) go();
    else summary.textContent = "Not found";
  };
  find("");
  let timer;
  return h("div", null,
    h("label.field.gap", null, h("span", null, "Search in the source. Enter goes to the next place."),
      h("input", { type: "search", autocomplete: "off",
        oninput: (event) => { clearTimeout(timer); timer = setTimeout(() => find(event.target.value), 200); },
        onkeydown: (event) => event.key === "Enter" && marks.length && go() })),
    summary, code);
}

// Items

function itemList(query) {
  document.title = `Items, ${data.run.spider}`;
  const all = requests.flatMap((request) => request.items.map((item) => ({ item, request })));
  const results = h("div");
  const filters = { q: query.get("q") ?? "", show: query.get("show") || "all" };
  const chips = h("div.chips", { role: "group", "aria-label": "Which items" });
  const isBad = ({ item }) => item.missing.length > 0 || item.outcome !== "scraped";
  const textOf = (entry) => (entry.text ??= `${JSON.stringify(entry.item.values)} ${entry.request.url}`.toLowerCase());
  const row = ({ item, request }) => {
    const bad = isBad({ item });
    const values = Object.entries(item.values ?? {}).filter(([, value]) => !isEmpty(value));
    return h("a.row", { href: linkTo(request) }, icon(bad ? "bad" : "good", `tone-${bad ? "bad" : "good"}`),
      h("span.row-main", null,
        h("span.row-title.recorded", null, shorten(values.slice(0, 1).map(([, value]) => valueText(value)).join() || item.class, 90)),
        h("span.row-text.recorded", null, item.missing.length
          ? `Missing: ${item.missing.join(", ")}`
          : item.outcome === "scraped"
            ? shorten(values.slice(1, 4).map(([name, value]) => `${name}: ${valueText(value)}`).join(", "), 140)
            : (OUTCOME_WORDS[item.outcome] ?? ["", "Result unknown"])[1])),
      h("span.row-end", null, request.callback), icon("chevron", "chevron"));
  };
  const update = () => {
    const found = all.filter((entry) => !filters.q || textOf(entry).includes(filters.q.toLowerCase()));
    const bad = found.filter(isBad);
    chips.replaceChildren(...[["all", "All", found], ["bad", "Needs attention", bad]].map(([show, label, entries]) =>
      h("button.chip", { type: "button", "aria-pressed": String(filters.show === show),
        onclick: () => { filters.show = show; update(); } }, `${label} `, h("span.number", null, format(entries.length)))));
    const shown = filters.show === "bad" ? bad : found;
    results.replaceChildren(shown.length ? longList(shown, row) : h("div.empty", null, h("h3", null, "No item fits"),
      h("p", null, all.length ? "Try another word." : "The callbacks yielded no items, or they were not saved at this level.")));
    const params = new URLSearchParams(Object.entries(filters).filter(([name, value]) => value && !(name === "show" && value === "all")));
    history.replaceState(null, "", `#/items${params.size ? `?${params}` : ""}`);
  };
  let timer;
  update();
  return [
    h("h1.long", null, "Items"),
    h("div.tools", null,
      h("label.field", null, h("span", null, "Search in the values"),
        h("input", { type: "search", value: filters.q, autocomplete: "off",
          oninput: (event) => { clearTimeout(timer); timer = setTimeout(() => { filters.q = event.target.value; update(); }, 200); } })),
      chips),
    h("section.near", { "aria-label": "Results" }, results),
  ];
}

// Replay

const REPLAY_ORDER = ["broken", "uncertain", "changed", "cannot replay", "fixed", "same"];
const REPLAY_TONES = { broken: "bad", uncertain: "open", changed: "open", "cannot replay": "skipped", fixed: "good", same: "good" };

const replayCounts = () => REPLAY_ORDER.map((name) => [name, data.replay.counts[name] ?? 0]).filter(([, count]) => count);

function replayView() {
  document.title = `Replay, ${data.run.spider}`;
  if (!data.replay) {
    const command = `${data.run.replay_all} --html`;
    return [h("h1.long", null, "Replay"), h("div.empty", null,
      h("h3", null, "No replay yet"),
      h("p", null, "A replay runs your current code on the saved pages, without the network. Then this page shows what is fixed and what is broken."),
      h("p.mono", null, command),
      h("div.actions", null, copyButton("Copy the command", command, true)))];
  }
  const replay = data.replay;
  const groups = new Map();
  for (const page of replay.pages.filter((each) => each.outcome !== "same")) {
    const key = JSON.stringify([page.outcome, page.callback, page.difference]);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(page);
  }
  const ordered = [...groups.values()].sort((a, b) =>
    REPLAY_ORDER.indexOf(a[0].outcome) - REPLAY_ORDER.indexOf(b[0].outcome) || b.length - a.length);
  const suspicious = replay.empty_selectors.filter((selector) => selector.is_suspicious);
  const failing = replay.pages.filter((page) => page.still_fails).length;
  return [
    h("p.eyebrow", null, `Your current code on ${plural(replay.pages.length, "saved page")}`),
    h("h1", null, replayHeadline()),
    failing > 0 && h("p.lead", null, `${plural(failing, "page")} still fail${failing === 1 ? "s" : ""} as in the crawl, or in another way.`),
    [...replay.notes, ...replay.blocked_connections.map((target) => `A connection to ${target} was blocked.`)]
      .map((note) => notice("info", recorded(note))),
    suspicious.length > 0 && h("section.near", null,
      h("h2", null, "Selectors that matched nothing"),
      h("p", null, "On the pages with a problem. Start here."),
      h("ul.rows", null, suspicious.slice(0, 8).map((selector) => h("li", null, h("div.row", null,
        h("span.row-main", null, h("span.row-title.mono.recorded", null, selector.selector),
          h("span.row-text.recorded", null, selector.place ?? `${selector.file}:${selector.line}`)),
        h("span.row-end", null, selector.where)))))),
    ordered.length > 0 && h("section", null, h("h2", null, "What is different"),
      h("div.folds", null, ordered.map((group, number) => fold(
        h("span", null, h("span.badge", { class: `badge tone-${REPLAY_TONES[group[0].outcome]}` },
          icon(REPLAY_TONES[group[0].outcome]), `${format(group.length)} ${group[0].outcome}`),
        h("span.recorded", null, `  ${shorten(group[0].difference || "", 140)}`)),
        group[0].callback, () => replayGroup(group), number === 0)))),
  ];
}

function replayHeadline() {
  const counts = Object.fromEntries(replayCounts());
  const parts = ["broken", "uncertain", "changed", "fixed"].filter((name) => counts[name])
    .map((name) => `${format(counts[name])} ${name}`);
  if (!parts.length) return counts["cannot replay"] ? "Some pages cannot be replayed" : "Nothing is different";
  const text = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0];
  return `${text} ${counts[parts[0].split(" ").at(-1)] === 1 && parts.length === 1 ? "page" : "pages"}`;
}

/** One example says what changed. The other pages follow as a short list. */
function replayGroup(group) {
  const [example, ...others] = group;
  const request = byId.get(example.request);
  const address = request ? shortUrl(request) : example.url;
  return [
    h("p.small.quiet", null, others.length ? "For example " : "On ",
      request ? h("a.recorded", { href: linkTo(request) }, address) : recorded(address)),
    replayDetails(example),
    others.length > 0 && h("div.gap", null, h("h3", null, plural(others.length, "more page")), longList(others, replayRow, ".dense", 10)),
  ];
}

function replayRow(page) {
  const request = byId.get(page.request);
  const text = request ? shortUrl(request) : page.url;
  const content = [h("span.row-main", null, h("span.one-line.recorded", { title: page.url }, text))];
  return request
    ? h("a.row", { href: linkTo(request) }, content, icon("chevron", "chevron"))
    : h("div.row", null, content);
}

function replayDetails(page) {
  // Colour only tells about a value that was lost or gained.
  const change = (name, before, after) => {
    const tone = isEmpty(after) && !isEmpty(before) ? "lost" : isEmpty(before) && !isEmpty(after) ? "gained" : "";
    return h("div.change", null,
      h("div.change-name.recorded", null, name),
      h("div", null, h("span.label", null, "In the crawl"), h("del.recorded", null, longText(valueText(before)))),
      h(`div${tone ? `.${tone}` : ""}`, null, h("span.label", null, "Now"), h("ins.recorded", null, longText(valueText(after)))));
  };
  const changes = page.different_items.flatMap(({ before, after }) => {
    if (!before || !after) return [change(before ? "An item is gone" : "A new item", before, after)];
    return [...new Set([...Object.keys(before), ...Object.keys(after)])]
      .filter((name) => JSON.stringify(before[name]) !== JSON.stringify(after[name]))
      .map((name) => change(name, before[name], after[name]));
  });
  const lines = [
    page.error && `It raises ${page.error}`,
    ...page.doubts.map((doubt) => `Not certain: ${doubt}`),
    ...page.lost_requests.map((text) => `No longer follows ${text}`),
    ...page.new_requests.map((text) => `Now follows ${text}`),
  ].filter(Boolean);
  return h("div", null,
    changes.slice(0, 5),
    changes.length > 5 && fold(plural(changes.length - 5, "more change"), null, () => changes.slice(5)),
    lines.slice(0, 10).map((line) => h("p.small.recorded.gap", null, shorten(line, 400))),
    !changes.length && !lines.length && h("p.recorded.gap", null, sentence(page.difference || page.outcome)));
}

// Moving around

function notFound(text) {
  return [h("h1.long", null, "Not here"), h("p.lead", null, text),
    h("div.actions", null, h("a.button.primary", { href: "#/" }, "Go to the overview"))];
}

const VIEWS = [["", "Overview"], ["requests", "Pages"], ["items", "Items"], ["replay", "Replay"]];

let lastList = "#/requests";
let current = null;
const positions = new Map();

function show() {
  const hash = location.hash || "#/";
  if (!hash.startsWith("#/")) return;
  if (current !== null) positions.set(current, scrollY);
  const [path, query = ""] = hash.slice(2).split("?");
  const [view, id] = path.split("/");
  const params = new URLSearchParams(query);
  const make = {
    "": overview,
    requests: () => requestList(params),
    request: () => requestDetails(decodeURIComponent(id ?? ""), params),
    items: () => itemList(params),
    replay: replayView,
  }[view] ?? (() => notFound("This address has no page."));
  const main = document.getElementById("main");
  main.replaceChildren(...[make()].flat(Infinity).filter(Boolean));
  if (view === "requests" || view === "items") lastList = location.hash;
  document.getElementById("nav").replaceChildren(...VIEWS.map(([name, label]) => h("a", {
    href: `#/${name}`, "aria-current": (name === view || (name === "requests" && view === "request")) && "page",
  }, label)));
  const isBack = positions.has(location.hash) && location.hash !== current;
  scrollTo(0, isBack ? positions.get(location.hash) : 0);
  if (current !== null) main.focus({ preventScroll: true });
  current = location.hash || "#/";
}

document.getElementById("brand").textContent = data.run.spider;
addEventListener("hashchange", show);
show();
