// The Tuya Repair page. Plain JavaScript, so there is nothing to build.

const STYLE = `
  :host { display: block; min-height: 100vh; background: var(--primary-background-color, #fafafa);
    color: var(--primary-text-color, #212121); font-family: var(--ha-font-family-body, Roboto, sans-serif); }
  header { display: flex; align-items: center; gap: 12px; padding: 0 16px; min-height: 56px;
    background: var(--app-header-background-color, #03a9f4); color: var(--app-header-text-color, #fff); }
  h1 { font-size: 20px; font-weight: 400; margin: 0; flex: 1; }
  main { max-width: 860px; margin: 0 auto; padding: 16px; }
  section { background: var(--card-background-color, #fff); border-radius: 12px; margin-bottom: 16px;
    border: 1px solid var(--divider-color, #e0e0e0); overflow: hidden; }
  h2 { font-size: 18px; font-weight: 500; margin: 0; padding: 16px 16px 8px; }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 12px 16px;
    border-top: 1px solid var(--divider-color, #e0e0e0); }
  .main { flex: 1 1 240px; min-width: 0; overflow-wrap: anywhere; }
  .note { color: var(--secondary-text-color, #616161); font-size: 14px; line-height: 1.4; margin-top: 2px; }
  .empty { padding: 0 16px 16px; }
  .state { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; white-space: nowrap; }
  .state::before { content: ""; width: 10px; height: 10px; border-radius: 50%; background: currentColor; }
  .good { color: var(--success-color, #2e7d32); }
  .idle { color: var(--secondary-text-color, #616161); }
  .warn { color: var(--warning-color, #b26a00); }
  .bad { color: var(--error-color, #c62828); }
  button, select { font: inherit; font-size: 14px; min-height: 40px; border-radius: 20px; padding: 0 16px; }
  button { cursor: pointer; border: 1px solid var(--primary-color, #03a9f4); background: transparent;
    color: var(--primary-color, #0277bd); }
  header button { border-color: currentColor; color: inherit; }
  button:disabled { opacity: .5; cursor: default; }
  button:focus-visible, select:focus-visible { outline: 2px solid var(--primary-color, #0277bd); outline-offset: 2px; }
  select { max-width: 100%; border: 1px solid var(--divider-color, #bdbdbd); color: inherit;
    background: var(--card-background-color, #fff); }
  .fix { flex: 1 1 100%; display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .alert { padding: 12px 16px; border-left: 4px solid var(--error-color, #c62828); line-height: 1.5; }
  .alert.info { border-color: var(--primary-color, #0277bd); }
  time { color: var(--secondary-text-color, #616161); font-size: 14px; flex: 0 0 150px; }
  .menu { border: 0; padding: 0 8px; font-size: 22px; }
`;

const DEVICE = { online: ["good", "Online"], offline: ["warn", "Offline"], removed: ["bad", "Removed"] };
const BUSY = { pairing: "Pairing over Bluetooth", joining: "Joining WiFi", repairing: "Repairing routines" };

// Names come from the account, so they are only ever set as text.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((child) => child !== null && child !== undefined && child !== ""));
  return node;
}

class TuyaRepairPanel extends HTMLElement {
  constructor() {
    super();
    this._root = this.attachShadow({ mode: "open" });
    this._accounts = null;
    this._message = null;
    this._working = null;
    this._choices = {};
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._subscribe();
  }

  connectedCallback() {
    if (this._hass) this._subscribe();
    this._render();
  }

  disconnectedCallback() {
    if (this._stop) this._stop.then((stop) => stop(), () => {});
    this._stop = null;
  }

  _subscribe() {
    if (this._stop || !this.isConnected) return;
    this._stop = this._hass.connection.subscribeMessage(
      (event) => {
        this._accounts = event.accounts;
        this._render();
      },
      { type: "tuya_repair/subscribe" },
    );
    this._stop.catch((err) => {
      this._message = { bad: true, text: `Could not load: ${err.message || err}` };
      this._render();
    });
  }

  async _act(id, account, action, data, done) {
    this._working = id;
    this._message = null;
    this._render();
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "tuya_repair/act", entry_id: account.entry_id, action, ...data,
      });
      this._message = { text: result.text || done };
    } catch (err) {
      this._message = { bad: true, text: err.message || String(err) };
    }
    this._working = null;
    this._render();
  }

  _button(id, label, account, action, data, done) {
    const button = el("button", { type: "button", textContent: this._working === id ? "Working…" : label });
    button.dataset.id = id;
    button.disabled = this._working !== null || account.status in BUSY;
    button.onclick = () => this._act(id, account, action, data, done);
    return button;
  }

  _state([kind, text]) {
    return el("span", { className: `state ${kind}`, textContent: text });
  }

  _row(name, note, ...rest) {
    return el("div", { className: "row" },
      el("div", { className: "main" }, name, note ? el("div", { className: "note", textContent: note }) : null),
      ...rest);
  }

  _section(title, rows, empty) {
    return el("section", {}, el("h2", { textContent: title }),
      ...(rows.length ? rows : [el("div", { className: "note empty", textContent: empty })]));
  }

  _device(account, device) {
    let note = "";
    if (device.waiting) note = "In pairing mode.";
    else if (!device.key) note = "Used by routines only.";
    else if (device.sub) note = "Connects through a hub.";
    else if (device.state === "removed") note = "Not in pairing mode.";
    if (device.key && !device.automatic && !device.sub) note = `Excluded. ${note}`;
    const show = device.key && !device.sub && (device.state === "removed" || device.waiting);
    return this._row(device.name, note, this._state(DEVICE[device.state]), show
      ? this._button(`readd-${device.key}`, "Re-add", account, "readd", { key: device.key }, `${device.name} is back.`)
      : null);
  }

  _nearby(account, device) {
    return this._row("New Tuya device nearby",
      `Not on your account. Adding it shares your WiFi details with it. Signal: ${device.signal} dBm.`,
      this._state(["warn", "In pairing mode"]),
      this._button(`readd-${device.key}`, "It's mine, add it", account, "readd", { key: device.key }, "The device was added."));
  }

  _fix(account, routine, device) {
    const id = `fix-${routine.id}-${device.id}`;
    if (!device.fits.length) {
      return el("div", { className: "fix note", textContent:
        `${device.name} was removed. Repaired when it is back.` });
    }
    const chosen = this._choices[id] || (device.fits.length === 1 ? device.fits[0].id : "");
    const select = el("select", { ariaLabel: `Replacement for ${device.name}` },
      el("option", { value: "", textContent: "Choose a device" }),
      ...device.fits.map((fit) => el("option", { value: fit.id, textContent: fit.name })));
    select.dataset.id = `${id}-select`;
    select.value = chosen;
    select.onchange = () => { this._choices[id] = select.value; this._render(); };
    const button = this._button(id, "Repair", account, "replace", { old_id: device.id, new_id: chosen },
      "Repaired.");
    button.disabled = button.disabled || !chosen;
    return el("div", { className: "fix" },
      el("span", { className: "note", textContent: `${device.name} was removed. Replace with:` }),
      select, button);
  }

  _routine(account, routine) {
    const kind = routine.type === "scene" ? "Tap-to-run" : "Automation";
    const uses = routine.devices.map((d) => (d.state === "online" ? d.name : `${d.name} (${d.state})`));
    let state = ["good", "On"];
    if (routine.type === "scene") state = ["good", "Ready"];
    else if (routine.status === "disable") state = ["idle", "Off"];
    else if (routine.status !== "enable") state = ["warn", routine.status || "Unknown"];
    const removed = routine.devices.filter((d) => d.state === "removed");
    if (removed.length) state = ["bad", "Needs repair"];
    else if (routine.devices.some((d) => d.state === "offline")) state = ["warn", "Device offline"];
    const off = removed.length && routine.status === "disable" ? " Switched off." : "";
    return this._row(routine.name, `${kind}${uses.length ? `. Uses ${uses.join(", ")}.` : "."}${off}`,
      this._state(state), ...removed.map((device) => this._fix(account, routine, device)));
  }

  _event(entry) {
    const when = new Date(entry.time * 1000);
    const text = when.toLocaleString(this._hass?.locale?.language, { dateStyle: "medium", timeStyle: "short" });
    return el("div", { className: "row" }, el("time", { dateTime: when.toISOString(), textContent: text }),
      el("div", { className: entry.ok ? "main" : "main bad", textContent: entry.text }));
  }

  _account(account) {
    const parts = [];
    if (account.refused.length) {
      parts.push(el("section", { className: "alert" }, el("strong", { textContent: "Not allowed by Tuya" }),
        ...account.refused.map((text) => el("div", { textContent: text }))));
    }
    if (!account.wifi) {
      parts.push(el("section", { className: "alert", textContent:
        "No WiFi set. Enter it under Settings > Devices & services > Tuya Repair > Configure." }));
    }
    if (account.status in BUSY) {
      parts.push(el("section", { className: "alert info", textContent: `${BUSY[account.status]}: ${account.detail || ""}` }));
    }
    parts.push(this._section("Devices", [
      ...account.nearby.map((d) => this._nearby(account, d)),
      ...account.devices.map((d) => this._device(account, d)),
    ], account.checked ? "No devices." : "Loading…"));
    const routines = this._section("Routines", account.routines.map((r) => this._routine(account, r)),
      account.checked ? "No routines." : "Loading…");
    if (account.routines.length) {
      routines.append(this._row("Test routine repair",
        "Creates, changes and deletes a scene without running it.",
        this._button("test", "Test", account, "test", {}, "")));
    }
    parts.push(routines, this._section("Log", account.log.map((e) => this._event(e)),
      "Nothing yet."));
    return parts;
  }

  _render() {
    const focused = this._root.activeElement?.dataset?.id;
    const header = el("header", {});
    if (this._hass && (this.narrow || this._hass.dockedSidebar === "always_hidden")) {
      const menu = el("button", { className: "menu", textContent: "☰", ariaLabel: "Open the sidebar" });
      menu.onclick = () => this.dispatchEvent(new Event("hass-toggle-menu", { bubbles: true, composed: true }));
      header.append(menu);
    }
    header.append(el("h1", { textContent: "Tuya Repair" }));
    const accounts = this._accounts || [];
    for (const account of accounts) header.append(this._button("refresh", "Check now", account, "refresh", {}, "Up to date."));
    const main = el("main", {});
    if (this._message) {
      const box = el("section", { className: this._message.bad ? "alert" : "alert info", textContent: this._message.text });
      box.setAttribute("role", "status");
      main.append(box);
    }
    if (!this._accounts) main.append(el("p", { textContent: "Loading…" }));
    else if (!accounts.length) main.append(el("p", { textContent: "Tuya Repair is restarting. Reload the page." }));
    for (const account of accounts) main.append(...this._account(account));
    this._root.replaceChildren(el("style", { textContent: STYLE }), header, main);
    if (focused) this._root.querySelector(`[data-id="${CSS.escape(focused)}"]`)?.focus();
  }
}

if (!customElements.get("tuya-repair-panel")) customElements.define("tuya-repair-panel", TuyaRepairPanel);
