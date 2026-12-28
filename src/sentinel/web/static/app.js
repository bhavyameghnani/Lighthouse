// Pages of the admin UI. All text is added with textContent, never as HTML.

const main = document.getElementById("main");
const dialog = document.getElementById("dialog");
const notice = document.getElementById("notice");
let state;

const KINDS = {
  fund: "Mutual fund / ETF", stock: "Stock", bond: "Bond", fd: "Fixed deposit", ppf: "PPF",
  epf: "EPF", gold: "Gold", cash: "Cash", other: "Other",
};
const CLASS_OF = {
  fund: "equity", stock: "equity", bond: "fixed income", fd: "fixed income", ppf: "fixed income",
  epf: "fixed income", gold: "gold", cash: "cash", other: "other",
};
const CLASSES = ["equity", "fixed income", "hybrid", "gold", "cash", "other"];

// --- small helpers ---

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el) el[key] = value;
    else el.setAttribute(key, value);
  }
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

const rupees = (n) => n === null || n === undefined ? "—" : new Intl.NumberFormat("en-IN", {
  style: "currency", currency: "INR", maximumFractionDigits: 0 }).format(n);
const number = (n, digits = 3) => n === null || n === undefined ? "—"
  : new Intl.NumberFormat("en-IN", { maximumFractionDigits: digits }).format(n);
const percent = (n) => n === null || n === undefined ? "—" : `${n.toFixed(1)}%`;
const signed = (n, text) => (n > 0 ? "+" : "") + text;
const sum = (list) => list.reduce((a, b) => a + b, 0);
const nameOf = (ticker) => state.assets.find((a) => a.ticker === ticker)?.name ?? ticker;
const words = (text) => text.split(",").map((x) => x.trim()).filter(Boolean);

function say(text) {
  notice.textContent = text;
  notice.hidden = !text;
}

async function call(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  let reply;
  try {
    reply = await fetch(`/api/${path}`, options);
  } catch {
    throw new Error("The admin server is not running. Start it with: uv run sentinel web");
  }
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) {
    throw Object.assign(new Error(data.error || "Something went wrong; see the terminal."), { data });
  }
  return data;
}

function table(headers, rows, empty) {
  if (!rows.length) return h("p", { className: "muted" }, empty);
  const cell = (tag, c) => c?.num !== undefined ? h(tag, { className: "num" }, c.num) : h(tag, {}, c);
  return h("div", { className: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, headers.map((c) => cell("th", c)))),
    h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => cell("td", c)))))));
}

// --- dialogs ---

// Fields: {key, label, type, options, value, hint, ...input properties}
function openForm(title, fields, onSave, onDelete) {
  const inputs = {};
  const error = h("p", { className: "error", role: "alert" });
  const save = h("button", { className: "main", type: "submit" }, "Save");
  const run = async (work) => {
    save.disabled = true;
    error.textContent = "";
    try {
      await work();
      dialog.close();
      render();
    } catch (e) {
      error.textContent = e.message;
    } finally {
      save.disabled = false;
    }
  };
  const labels = fields.map(({ key, label, options, value, hint, type = "text", ...props }) => {
    const input = options
      ? h("select", props, options.map(([v, text]) => h("option", { value: v }, text)))
      : h("input", { type, ...props });
    if (type === "checkbox") input.checked = value;
    else if (value !== null && value !== undefined) input.value = value;
    if (type === "number") input.step = props.step ?? "any";
    inputs[key] = input;
    return h("label", {}, label, " ", input, hint && h("span", { className: "muted small" }, hint));
  });
  const read = () => Object.fromEntries(fields.map((f) => {
    const input = inputs[f.key];
    if (f.type === "checkbox") return [f.key, input.checked];
    if (f.type === "number") return [f.key, input.value === "" ? null : Number(input.value)];
    return [f.key, input.value.trim()];
  }));
  const remove = onDelete && h("button", {
    className: "danger", type: "button",
    onclick: () => confirm("Delete this entry?") && run(onDelete),
  }, "Delete");
  dialog.replaceChildren(h("form", {
    onsubmit: (e) => { e.preventDefault(); run(() => onSave(read())); },
  }, h("h2", {}, title), h("div", { className: "fields" }, labels), error,
  h("div", { className: "bar" }, h("div", { className: "actions" }, save,
    h("button", { type: "button", onclick: () => dialog.close() }, "Cancel")), remove)));
  dialog.showModal();
  return inputs;
}

function editAsset(asset) {
  const a = asset ?? { kind: "fund", asset_class: "equity", aliases: [], default_aliases: [] };
  const inputs = openForm(asset ? asset.name : "Add an asset", [
    { key: "name", label: "Name", value: a.name, required: true },
    { key: "ticker", label: "Short code", value: a.ticker, readOnly: Boolean(asset),
      hint: asset ? "Cannot be changed." : "NSE symbol for a stock. Leave empty to use the name." },
    { key: "kind", label: "Type", options: Object.entries(KINDS), value: a.kind },
    { key: "asset_class", label: "Asset class", value: a.asset_class,
      options: [...new Set([...CLASSES, a.asset_class])].map((c) => [c, c]) },
    { key: "units", label: "Units", type: "number", min: 0, value: a.units,
      hint: "For funds and stocks. Valued at the latest price." },
    { key: "invested", label: "Amount invested (₹)", type: "number", min: 0, value: a.invested },
    { key: "value", label: "Current value (₹)", type: "number", min: 0, value: a.value,
      hint: "For anything without a price, or if the price is missing." },
    { key: "weight", label: "Portfolio %", type: "number", min: 0, max: 100,
      value: a.weight === null || a.weight === undefined ? null : Number(a.weight.toFixed(2)),
      hint: "Only used until every asset has a value." },
    { key: "symbol", label: "Yahoo symbol", value: a.symbol, placeholder: a.default_symbol ?? "",
      hint: "Needed for mutual funds, for example 0P0000XXXX.BO." },
    { key: "aliases", label: "Other names in the news", value: a.aliases.join(", "),
      placeholder: a.default_aliases.join(", "), hint: "Separate with commas." },
  ], async (v) => {
    const sameValue = asset && v.value === asset.value;
    state = await call("assets", {
      new: !asset,
      asset: { ...v, ticker: v.ticker || v.name.toUpperCase(), aliases: words(v.aliases),
        value_date: sameValue ? asset.value_date : null },
    });
    say(state.missing.includes(v.ticker || v.name.toUpperCase())
      ? "Saved, but it has no value yet. Enter a current value, or check its Yahoo symbol."
      : "Saved.");
  }, asset && (async () => {
    state = await call("assets/delete", { ticker: asset.ticker });
    say(`Deleted ${asset.name} and its SIPs.`);
  }));
  inputs.kind.addEventListener("change", () => {
    inputs.asset_class.value = CLASS_OF[inputs.kind.value];
  });
}

function editSip(sip) {
  const s = sip ?? { active: true };
  openForm(sip ? "Edit SIP" : "Add a SIP", [
    { key: "ticker", label: "Fund", value: s.ticker,
      options: state.assets.map((a) => [a.ticker, a.name]) },
    { key: "amount", label: "Monthly amount (₹)", type: "number", min: 1, value: s.amount, required: true },
    { key: "day", label: "Day of the month", type: "number", min: 1, max: 31, step: 1,
      value: s.day, required: true, hint: "In shorter months, 31 means the last day." },
    { key: "active", label: "Active", type: "checkbox", value: s.active },
  ], async (v) => {
    state = await call("sips", { ...v, id: s.id ?? null });
    say("Saved.");
  }, sip && (async () => {
    state = await call("sips/delete", { id: sip.id });
    say("Deleted.");
  }));
}

function editStock(stock) {
  const s = stock ?? { aliases: [] };
  openForm(stock ? stock.name : "Watch a stock", [
    { key: "ticker", label: "Symbol", value: s.ticker, required: true, readOnly: Boolean(stock),
      hint: "NSE symbol, or add .BO for BSE." },
    { key: "name", label: "Company name", value: s.name, required: true, minLength: 3 },
    { key: "aliases", label: "Other names in the news", value: s.aliases.join(", "),
      hint: "Separate with commas." },
    { key: "reason", label: "Why you watch it", value: s.reason,
      hint: "Shared with the cloud model, so leave amounts out." },
  ], async (v) => {
    state = await call("watchlist", { ...v, ticker: v.ticker.toUpperCase(), aliases: words(v.aliases) });
    say("Saved.");
  }, stock && (async () => {
    state = await call("watchlist/delete", { ticker: stock.ticker });
    say("Deleted.");
  }));
}

// --- CSV import: choose columns if needed, preview, then save ---

async function startImport(file) {
  const upload = { name: file.name, text: await file.text() };
  try {
    showPreview(upload, await call("import/preview", upload));
  } catch (e) {
    if (e.data?.headers) chooseColumns(upload, e.data);
    else say(e.message);
  }
}

function chooseColumns(upload, { headers, guess }) {
  const labels = {
    name: "Name", ticker: "Symbol", value: "Current value", quantity: "Units",
    price: "Current price or NAV", invested: "Amount invested", asset_class: "Asset class",
  };
  const options = [["", "Not in this file"], ...headers.filter(Boolean).map((x) => [x, x])];
  let shown;
  openForm("Check what each column means. Some are guesses.",
    Object.entries(labels).map(([key, label]) => ({ key, label, options, value: guess[key] ?? "" })),
    async (v) => {
      const columns = Object.fromEntries(Object.entries(v).filter(([, x]) => x));
      shown = await call("import/preview", { ...upload, columns });
      setTimeout(() => showPreview({ ...upload, columns }, shown)); // after this dialog closes
    });
}

function showPreview(upload, preview) {
  const unit = (value, label) => h("label", { className: "choice" },
    h("input", { type: "radio", name: "unit", value, checked: preview.percent === (value === "percent") }),
    ` ${label}`);
  // Each row updates an asset or adds one. Assets that no row updates may have been sold.
  const targets = preview.rows.map((r) => {
    const select = h("select", { "aria-label": `What ${r.name} is`, onchange: () => listAbsent() },
      [["", "Add as new"], ...state.assets.map((a) => [a.ticker, `Update ${a.name}`])]
        .map(([v, text]) => h("option", { value: v }, text)));
    select.value = r.match ?? "";
    return select;
  });
  const boxes = Object.fromEntries(state.assets.map((a) => [a.ticker, h("input", { type: "checkbox" })]));
  const isAbsent = (ticker) => !targets.some((t) => t.value === ticker);
  const absent = h("div");
  const listAbsent = () => {
    const left = state.assets.filter((a) => isAbsent(a.ticker));
    absent.replaceChildren(...(left.length ? [
      h("p", {}, h("strong", {}, "Not in this file. "), "Tick what you no longer own, to delete it:"),
      ...left.map((a) => h("label", { className: "choice" }, boxes[a.ticker], ` ${a.name}`))] : []));
  };
  listAbsent();
  const error = h("p", { className: "error", role: "alert" });
  const form = h("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      const isPercent = new FormData(form).get("unit") === "percent";
      const remove = Object.keys(boxes).filter((x) => boxes[x].checked && isAbsent(x));
      const match = Object.fromEntries(preview.rows.map((row, i) => [row.ticker, targets[i].value])
        .filter(([, ticker]) => ticker));
      try {
        state = await call("import/apply", { ...upload, percent: isPercent, match, remove });
        dialog.close();
        say(isPercent && state.mode === "amounts"
          ? "Imported, but your assets already have rupee values, so these percentages are not used."
          : `Imported ${preview.rows.length} rows.`);
        render();
      } catch (problem) {
        error.textContent = problem.message;
      }
    },
  },
  h("h2", {}, `Import ${upload.name}`),
  h("p", { className: "muted small" }, "Nothing is saved until you choose Import. The file itself is not kept."),
  h("strong", {}, "The value column is in"), unit("rupees", "Rupees"), unit("percent", "Percent of the portfolio"),
  table(["Name", { num: "Units" }, { num: "Value" }, { num: "Invested" }, "Action"], preview.rows.map((r, i) => [
    r.name, { num: number(r.units) }, { num: number(r.value, 2) }, { num: number(r.invested, 2) },
    targets[i],
  ]), "No rows."),
  absent,
  error,
  h("div", { className: "actions" }, h("button", { className: "main", type: "submit" }, "Import"),
    h("button", { type: "button", onclick: () => dialog.close() }, "Cancel")));
  dialog.replaceChildren(form);
  dialog.showModal();
}

// --- pages ---

function heading(title, ...actions) {
  return h("div", { className: "bar" }, h("h1", {}, title), h("div", { className: "actions" }, actions));
}

function missingNote() {
  if (!state.missing.length) return null;
  return h("section", {}, h("strong", {}, `${state.missing.length} of ${state.assets.length} assets have no rupee value yet. `),
    "Until all of them do, the portfolio percentages you entered are used. Missing: ",
    state.missing.map(nameOf).join(", "), ".");
}

function allocation() {
  const actual = {};
  for (const a of state.assets) {
    actual[a.asset_class] = (actual[a.asset_class] ?? 0) + (state.weights[a.ticker] ?? 0);
  }
  const targets = Object.fromEntries(state.targets.filter(([, share]) => share).map(([bucket, share, tolerance]) => {
    const key = bucket.toLowerCase();
    return [key === "equities" ? "equity" : key,
      { share: Number.parseFloat(share), tolerance: Number.parseFloat(tolerance.replace("±", "")) }];
  }));
  const classes = [...new Set([...Object.keys(actual), ...Object.keys(targets)])]
    .sort((a, b) => (actual[b] ?? 0) - (actual[a] ?? 0));
  const rows = classes.map((name) => {
    const share = actual[name] ?? 0;
    const target = Number.isFinite(targets[name]?.share) ? targets[name] : null;
    const fill = h("div", { className: "fill" });
    fill.style.width = `${Math.min(share, 100)}%`;
    const marker = target && h("div", { className: "target" });
    if (marker) marker.style.left = `${target.share}%`;
    const gap = target && share - target.share;
    const tip = `${name}: ${percent(share)}${target ? `, target ${percent(target.share)}` : ""}`;
    return [name, h("div", { className: "track", title: tip }, fill, marker), { num: percent(share) },
      { num: target ? percent(target.share) : "—" }, { num: target ? signed(gap, `${gap.toFixed(1)} pts`) : "—" },
      target ? (Math.abs(gap) > target.tolerance ? "⚠ Outside range" : "✓ In range") : ""];
  });
  return h("section", {}, h("h2", {}, "Allocation"),
    table(["Asset class", "Share of portfolio", { num: "Now" }, { num: "Target" }, { num: "Gap" }, ""],
      rows, "Add your assets to see how they are spread."),
    Object.keys(targets).length ? h("p", { className: "muted small" }, "The vertical line marks your target.")
      : h("p", { className: "muted small" }, "Set targets under Goals & bills to compare."));
}

function sectorExposure() {
  const { sectors, uncovered, stale } = state.exposure;
  const rows = Object.entries(sectors).map(([name, share]) => {
    const fill = h("div", { className: "fill" });
    fill.style.width = `${Math.min(share, 100)}%`;
    return [name, h("div", { className: "track", title: `${name}: ${percent(share)}` }, fill), { num: percent(share) }];
  });
  return h("section", {}, h("h2", {}, "Sectors"),
    table(["Sector", "Share of portfolio", { num: "Now" }], rows,
      "No sector data yet. Choose Update prices under Funds & assets."),
    rows.length > 0 && h("p", { className: "muted small" },
      "Shares inside your funds and shares you own directly. Deposits, bonds, gold and cash are not in any sector."),
    uncovered.length > 0 && h("p", { className: "small" }, `Not covered, no sector data: ${uncovered.join(", ")}.`),
    stale.length > 0 && h("p", { className: "small" }, `Sector data over 45 days old: ${stale.join(", ")}.`));
}

function overview() {
  const valued = state.assets.filter((a) => a.worth !== null);
  const compared = valued.filter((a) => a.invested !== null);
  const gain = sum(compared.map((a) => a.worth - a.invested));
  const cost = sum(compared.map((a) => a.invested));
  const tile = (label, figure, note) => h("section", {}, h("div", { className: "muted" }, label),
    h("div", { className: "figure" }, figure), h("div", { className: "muted small" }, note));
  const status = h("pre", {}, "Loading…");
  call("status").then((x) => { status.textContent = x.text; }, (e) => { status.textContent = e.message; });
  return [
    heading("Overview"),
    h("div", { className: "tiles" },
      tile("Current value", valued.length ? rupees(sum(valued.map((a) => a.worth))) : "—",
        `${valued.length} of ${state.assets.length} assets valued`),
      tile("Invested", compared.length ? rupees(cost) : "—", `Known for ${compared.length} of ${state.assets.length} assets`),
      tile("Gain", compared.length ? signed(gain, rupees(gain)) : "—",
        cost ? `${signed(gain, percent(100 * gain / cost))} of the amount invested` : "Needs a value and an amount invested")),
    missingNote(),
    allocation(),
    sectorExposure(),
    h("div", { className: "columns" },
      h("section", {}, h("h2", {}, "Due in the next 35 days"),
        table(["Date", "Item"], state.upcoming, "Nothing is due.")),
      h("section", {}, h("h2", {}, "Sentinel"), status)),
  ];
}

function assetsPage() {
  const file = h("input", { type: "file", accept: ".csv,text/csv",
    onchange: () => { if (file.files[0]) startImport(file.files[0]); file.value = ""; } });
  const update = h("button", { onclick: async () => {
    update.disabled = true;
    say("Getting the latest prices…");
    try {
      state = await call("refresh", {});
      say(state.no_price.length ? `No price found for: ${state.no_price.map(nameOf).join(", ")}.` : "Prices are up to date.");
      render();
    } catch (e) {
      say(e.message);
      update.disabled = false;
    }
  } }, "Update prices");
  const rows = state.assets.map((a) => {
    const gain = a.worth !== null && a.invested !== null ? a.worth - a.invested : null;
    const dated = a.units !== null && a.price !== null ? a.price_date : a.value_date;
    return [
      h("div", {}, a.name, h("div", { className: "muted small" }, `${KINDS[a.kind]} · ${a.asset_class}`)),
      { num: number(a.units) },
      { num: h("div", {}, rupees(a.worth), dated && h("div", { className: "muted small" }, dated)) },
      { num: rupees(a.invested) }, { num: gain === null ? "—" : signed(gain, rupees(gain)) },
      { num: percent(state.weights[a.ticker]) },
      h("button", { onclick: () => editAsset(a), "aria-label": `Edit ${a.name}` }, "Edit"),
    ];
  });
  return [
    heading("Funds & assets", update, h("label", { className: "button" }, "Import CSV", file),
      h("button", { className: "main", onclick: () => editAsset() }, "Add asset")),
    missingNote(),
    h("section", {}, table(["Name", { num: "Units" }, { num: "Value" }, { num: "Invested" }, { num: "Gain" },
      { num: "Portfolio" }, ""], rows, "No assets yet. Add one, or import a CSV from your broker or fund app.")),
    h("p", { className: "muted small" }, "Amounts stay on this Mac. Only names and percentages reach the cloud model and Telegram."),
  ];
}

function sipsPage() {
  const active = state.sips.filter((s) => s.active);
  const add = h("button", { className: "main", disabled: !state.assets.length, onclick: () => editSip() }, "Add SIP");
  return [
    heading("SIPs", add),
    h("section", {}, table(["Fund", { num: "Monthly amount" }, { num: "Day" }, "Status", ""], state.sips.map((s) => [
      nameOf(s.ticker), { num: rupees(s.amount) }, { num: s.day }, s.active ? "Active" : "Paused",
      h("button", { onclick: () => editSip(s), "aria-label": `Edit SIP in ${nameOf(s.ticker)}` }, "Edit"),
    ]), "No SIPs yet."),
    active.length > 0 && h("p", {}, `Total each month: ${rupees(sum(active.map((s) => s.amount)))}`)),
    h("p", { className: "muted small" }, "Reminders appear in the morning brief up to 3 days ahead, without the amount. Pausing here only stops the reminder. A SIP does not add units by itself; update them under Funds & assets."),
  ];
}

function watchlistPage() {
  return [
    heading("Watchlist", h("button", { className: "main", onclick: () => editStock() }, "Watch a stock")),
    h("section", {}, table(["Company", "Symbol", "Why", "Since", ""], state.watchlist.map((s) => [
      s.name, s.ticker, s.reason || "—", s.created,
      h("button", { onclick: () => editStock(s), "aria-label": `Edit ${s.name}` }, "Edit"),
    ]), "You are not watching any stocks yet.")),
    h("p", { className: "muted small" }, "Sentinel checks news and prices for these every 30 minutes. They follow the daily alert limit and quiet hours."),
  ];
}

function tableEditor(key, title, note, columns) {
  const body = h("tbody");
  const error = h("p", { className: "error", role: "alert" });
  const addRow = (values = columns.map(() => "")) => {
    const inputs = columns.map((c, i) => {
      if (!c.options) return h("input", { "aria-label": c.label, value: values[i], placeholder: c.hint ?? "" });
      const select = h("select", { "aria-label": c.label },
        c.options.map(([v, text]) => h("option", { value: v }, text)));
      select.value = values[i].toLowerCase();
      return select;
    });
    const row = h("tr", {}, inputs.map((i) => h("td", {}, i)),
      h("td", {}, h("button", { type: "button", onclick: () => row.remove() }, "Remove")));
    row.read = () => inputs.map((i) => i.value.trim());
    body.append(row);
  };
  state[key].forEach((r) => addRow(r));
  if (!state[key].length) addRow();
  const save = async () => {
    error.textContent = "";
    const rows = [...body.children].map((r) => r.read()).filter((r) => r.some(Boolean));
    try {
      state = await call(`tables/${key}`, { rows });
      say(`Saved: ${title}.`); // no redraw, so unsaved edits in the other tables survive
    } catch (e) {
      error.textContent = e.message;
    }
  };
  return h("section", {}, h("h2", {}, title), h("p", { className: "muted small" }, note),
    h("div", { className: "scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, columns.map((c) => h("th", {}, c.label)), h("th", {}))), body)),
    error,
    h("div", { className: "actions" }, h("button", { className: "main", onclick: save }, "Save"),
      h("button", { onclick: () => addRow() }, "Add row")));
}

function planPage() {
  const repeats = [["", "Once"], ["monthly", "Monthly"], ["quarterly", "Quarterly"], ["yearly", "Yearly"]];
  return [
    heading("Goals & bills"),
    h("p", { className: "muted" }, "This page is shared with the cloud model, so amounts of money are refused."),
    tableEditor("goals", "Goals", "What your money is for.",
      [{ label: "Goal" }, { label: "Target date" }, { label: "Note" }]),
    tableEditor("targets", "Target allocation", "Use the asset classes of your assets: equity, fixed income, hybrid, gold, cash or other.",
      [{ label: "Asset class" }, { label: "Target %", hint: "60" }, { label: "Allowed drift (points)", hint: "5" }]),
    tableEditor("bills", "Bills and renewals", "Reminders appear in the morning brief from 7 days before.",
      [{ label: "Item" }, { label: "Due", hint: "2027-03-31" }, { label: "Repeats", options: repeats }]),
  ];
}

const PAGES = { overview, assets: assetsPage, sips: sipsPage, watchlist: watchlistPage, plan: planPage };

function render() {
  const name = location.hash.slice(1) in PAGES ? location.hash.slice(1) : "overview";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === `#${name}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  main.replaceChildren(...PAGES[name]().filter(Boolean));
}

window.addEventListener("hashchange", () => { say(""); if (state) render(); });
call("state").then((x) => { state = x; render(); }, (e) => { main.textContent = e.message; });
