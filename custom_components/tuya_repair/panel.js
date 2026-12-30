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
  form { padding: 4px 16px 16px; display: grid; gap: 14px; max-width: 420px; }
  form.wide { max-width: none; }
  label { display: grid; gap: 4px; font-size: 14px; }
  label.check { grid-template-columns: 24px 1fr; align-items: start; font-size: 16px; line-height: 24px; }
  label.check input { width: 20px; height: 20px; margin: 2px 0; accent-color: var(--primary-color, #0277bd); }
  label.check .note { grid-column: 2; margin: 0; }
  input.text { font: inherit; font-size: 16px; min-height: 44px; box-sizing: border-box; width: 100%; padding: 0 12px;
    border: 1px solid var(--divider-color, #9e9e9e); border-radius: 8px; color: inherit;
    background: var(--primary-background-color, #fafafa); }
  input:focus-visible { outline: 2px solid var(--primary-color, #0277bd); outline-offset: 1px; }
  .bar { display: flex; align-items: center; justify-content: space-between; padding: 8px 16px 8px 0; }
  .bar h2 { padding: 0 16px; }
  .field { display: grid; gap: 4px; max-width: 420px; }
  .secret { position: relative; }
  .secret input.text { padding-right: 76px; }
  .secret button { position: absolute; right: 2px; top: 2px; border: 0; padding: 0 14px; border-radius: 8px; }
  h3 { font-size: 15px; font-weight: 500; margin: 8px 0 0; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; }
  .menu { border: 0; padding: 0 8px; font-size: 22px; }
`;

function countdown(until) {
  const left = Math.ceil((until - Date.now()) / 1000);
  if (left <= 0) return "Starting…";
  if (left > 90) return `Re-adding in ${Math.ceil(left / 60)} minutes.`;
  return `Re-adding in ${left} second${left === 1 ? "" : "s"}.`;
}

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
    this._typed = {};
    this._shown = {};
    this._settings = false;
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._subscribe();
  }

  connectedCallback() {
    this._clock = setInterval(() => {
      for (const node of this._root.querySelectorAll("[data-until]")) {
        node.textContent = countdown(Number(node.dataset.until));
      }
    }, 250);
    if (this._hass) this._subscribe();
    this._render();
  }

  disconnectedCallback() {
    clearInterval(this._clock);
    if (this._stop) this._stop.then((stop) => stop(), () => {});
    this._stop = null;
  }

  _subscribe() {
    if (this._stop || !this.isConnected) return;
    this._stop = this._hass.connection.subscribeMessage(
      (event) => {
        const now = Date.now();
        for (const account of event.accounts) {
          for (const device of [...account.nearby, ...account.devices, ...account.routines.flatMap((r) => r.devices)]) {
            device.until = device.starts_in == null ? null : now + device.starts_in * 1000;
          }
        }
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

  // Fields keep what was typed when the page redraws.
  _text(id, label, value, props = {}) {
    const input = el("input", { className: "text", type: "text", value: this._typed[id] ?? value ?? "", ...props });
    input.id = id;
    input.dataset.id = id;
    input.oninput = () => { this._typed[id] = input.value; };
    const name = el("label", { htmlFor: id, textContent: label });
    if (props.type !== "password") return el("div", { className: "field" }, name, input);
    const toggle = el("button", { type: "button" });
    toggle.dataset.id = `${id}-show`;
    const update = () => {
      input.type = this._shown[id] ? "text" : "password";
      toggle.textContent = this._shown[id] ? "Hide" : "Show";
      toggle.ariaLabel = `${toggle.textContent} the characters`;
    };
    toggle.onclick = () => { this._shown[id] = !this._shown[id]; update(); };
    update();
    return el("div", { className: "field" }, name, el("div", { className: "secret" }, input, toggle));
  }

  _check(id, label, value, note) {
    const input = el("input", { type: "checkbox", checked: this._typed[id] ?? value });
    input.dataset.id = id;
    input.onchange = () => { this._typed[id] = input.checked; };
    return el("label", { className: "check" }, input, el("span", { textContent: label }),
      note ? el("span", { className: "note", textContent: note }) : null);
  }

  _form(id, label, account, action, data, done, fields, extra = [], className = "") {
    const button = this._button(id, label, account, action, {}, done);
    button.type = "submit";
    button.onclick = null;
    const form = el("form", { className }, ...fields, el("div", { className: "actions" }, button, ...extra));
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (button.disabled) return;
      const value = (field) => form.querySelector(`[data-id="${CSS.escape(field)}"]`)?.value ?? "";
      if (await this._act(id, account, action, data(value), done)) {
        this._typed = {};
        this._shown = {};
        this._settings = false;
        this._render();
      }
    };
    return form;
  }

  _signIn(account) {
    return el("section", {}, el("h2", { textContent: "Sign in to Smart Life" }),
      this._form("sign-in", "Sign in", account, "sign_in",
        (value) => ({ country_code: value("country"), username: value("username"), password: value("password") }),
        "Signed in.", [
          el("div", { className: "note", textContent: "Your password is sent to Tuya and is not stored." }),
          this._text("country", "Country code", account.country_code,
            { required: true, inputMode: "tel", pattern: "\\s*\\+?[0-9]{1,4}\\s*", placeholder: "1", autocomplete: "tel-country-code" }),
          this._text("username", "Email or phone number", account.username, { required: true, autocomplete: "username" }),
          this._text("password", "Password", "", { required: true, type: "password", autocomplete: "current-password" }),
          el("div", { className: "note", textContent:
            "If you use Google or Apple to sign in, set a password in the Smart Life app first." }),
        ]));
  }

  _wifi(account) {
    return el("section", {}, el("h2", { textContent: "WiFi for your devices" }),
      this._form("wifi", "Save", account, "settings",
        (value) => ({ settings: { ssid: value("ssid"), wifi_password: value("wifi-password") } }), "Saved.", [
          el("div", { className: "note", textContent: "Sent to removed devices over Bluetooth so they can reconnect." }),
          this._text("ssid", "WiFi name (2.4 GHz)", "", { required: true, maxLength: 32, autocomplete: "off" }),
          this._text("wifi-password", "WiFi password", "", { type: "password", maxLength: 64, autocomplete: "off" }),
        ]));
  }

  _settingsForm(account) {
    const own = account.devices.filter((device) => device.key && !device.sub);
    const checked = (id, value) => this._typed[id] ?? value;
    const out = this._button("sign-out", "Sign out", account, "sign_out", {}, "Signed out.");
    const signOut = out.onclick;
    out.onclick = () => { this._settings = false; this._typed = {}; this._shown = {}; signOut(); };
    const cancel = el("button", { type: "button", textContent: "Cancel" });
    cancel.onclick = () => { this._settings = false; this._typed = {}; this._shown = {}; this._render(); };
    return el("section", {}, el("h2", { textContent: "Settings" }),
      this._form("save", "Save", account, "settings", (value) => {
        const settings = {
          ssid: value("ssid"),
          repair_scenes: checked("repair", account.settings.repair_scenes),
          allow_plaintext: checked("plain", account.settings.allow_plaintext),
          excluded: own.filter((d) => !checked(`auto-${d.key}`, d.automatic)).map((d) => d.key),
        };
        if (value("wifi-password") || settings.ssid !== account.settings.ssid) {
          settings.wifi_password = value("wifi-password");
        }
        return { settings };
      }, "Saved.", [
        el("h3", { textContent: "Re-add automatically" }),
        ...(own.length ? own.map((d) => this._check(`auto-${d.key}`, d.name, d.automatic))
          : [el("div", { className: "note", textContent: "No devices." })]),
        el("h3", { textContent: "Routines" }),
        this._check("repair", "Repair automatically", account.settings.repair_scenes),
        el("h3", { textContent: "WiFi" }),
        this._text("ssid", "WiFi name (2.4 GHz)", account.settings.ssid, { required: true, maxLength: 32, autocomplete: "off" }),
        this._text("wifi-password", "WiFi password", "",
          { type: "password", maxLength: 64, autocomplete: "off", placeholder: "Unchanged" }),
        this._check("plain", "Allow unencrypted Bluetooth setup", account.settings.allow_plaintext,
          "Sends the WiFi password unencrypted to devices that don't support encrypted setup."),
        el("h3", { textContent: "Smart Life account" }),
        el("div", { className: "note", textContent: account.username }),
        el("div", { className: "actions" }, out),
      ], [cancel], "wide"));
  }

  async _act(id, account, action, data, done) {
    let worked = true;
    this._working = id;
    this._message = null;
    this._render();
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "tuya_repair/act", entry_id: account.entry_id, action, ...data,
      });
      this._message = { text: result.text || done };
    } catch (err) {
      worked = false;
      this._message = { bad: true, text: err.message || String(err) };
    }
    this._working = null;
    this._render();
    return worked;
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

  _until(account, device) {
    if (!device.until || account.status in BUSY) return null;
    const node = el("span", { textContent: countdown(device.until) });
    node.dataset.until = device.until;
    return node;
  }

  _row(name, note, ...rest) {
    const notes = [note].flat().filter(Boolean);
    return el("div", { className: "row" },
      el("div", { className: "main" }, name, notes.length ? el("div", { className: "note" }, ...notes) : null),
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
    return this._row(device.name, [note, note ? " " : "", this._until(account, device)], this._state(DEVICE[device.state]), show
      ? this._button(`readd-${device.key}`, "Re-add", account, "readd", { key: device.key }, `${device.name} is back.`)
      : null);
  }

  _nearby(account, device) {
    return this._row("New Tuya device nearby",
      [`Not on your account. ${device.maybe ? `Could be ${device.maybe}. ` : ""}Adding it shares your WiFi details with it. Signal: ${device.signal} dBm. `,
        this._until(account, device)],
      this._state(["warn", "In pairing mode"]),
      this._button(`readd-${device.key}`, "It's mine, add it", account, "readd", { key: device.key }, "The device was added."));
  }

  _fix(account, routine, device) {
    const id = `fix-${routine.id}-${device.id}`;
    if (device.waiting) {
      return el("div", { className: "fix" },
        el("span", { className: "note" }, `${device.name} was removed and is in pairing mode. `, this._until(account, device)),
        this._button(id, "Re-add and repair", account, "readd", { key: device.waiting }, `${device.name} is back.`));
    }
    const near = account.nearby.filter((other) => other.maybe === device.name);
    const fits = [...(near.length === 1 ? [{ id: "", key: near[0].key, name: "New Tuya device nearby" }] : []), ...device.fits]
      .map((fit) => ({ ...fit, value: fit.key ? `add ${fit.key}` : fit.id }));
    if (!fits.length) {
      return el("div", { className: "fix note", textContent:
        `${device.name} was removed. Repaired when it is back.` });
    }
    const chosen = this._choices[id] || (fits.length === 1 || fits[0].key ? fits[0].value : "");
    const select = el("select", { ariaLabel: `Replacement for ${device.name}` },
      el("option", { value: "", textContent: "Choose a device" }),
      ...fits.map((fit) => el("option", { value: fit.value, textContent: fit.name })));
    select.dataset.id = `${id}-select`;
    select.value = chosen;
    select.onchange = () => { this._choices[id] = select.value; this._render(); };
    const add = fits.find((fit) => fit.key && fit.value === chosen);
    const button = add
      ? this._button(id, "Add and repair", account, "readd", { key: add.key, old_id: device.id }, "Repaired.")
      : this._button(id, "Repair", account, "replace", { old_id: device.id, new_id: chosen }, "Repaired.");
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
    if (!account.signed_in) return [this._signIn(account)];
    if (!account.settings.ssid) return [this._wifi(account)];
    if (this._settings) return [this._settingsForm(account)];
    const parts = [];
    if (account.refused.length) {
      parts.push(el("section", { className: "alert" }, el("strong", { textContent: "Problem with Tuya" }),
        ...account.refused.map((text) => el("div", { textContent: text }))));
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
        "Checks that routines can be repaired, using a temporary scene. Your devices and routines are not affected.",
        this._button("test", "Test", account, "test", {}, "")));
    }
    const log = this._section("Log", account.log.map((e) => this._event(e)), "Nothing yet.");
    if (account.log.length) {
      const title = log.querySelector("h2");
      const bar = el("div", { className: "bar" });
      title.replaceWith(bar);
      bar.append(title, this._button("clear-log", "Clear", account, "clear_log", {}, "Log cleared."));
    }
    parts.push(routines, log);
    return parts;
  }

  _render() {
    const active = this._root.activeElement;
    const focused = active?.dataset?.id;
    const cursor = active?.className === "text" ? [active.selectionStart, active.selectionEnd] : null;
    const header = el("header", {});
    if (this._hass && (this.narrow || this._hass.dockedSidebar === "always_hidden")) {
      const menu = el("button", { className: "menu", textContent: "☰", ariaLabel: "Open the sidebar" });
      menu.onclick = () => this.dispatchEvent(new Event("hass-toggle-menu", { bubbles: true, composed: true }));
      header.append(menu);
    }
    header.append(el("h1", { textContent: "Tuya Repair" }));
    const accounts = this._accounts || [];
    for (const account of accounts) {
      if (!account.signed_in || !account.settings.ssid || this._settings) continue;
      const settings = el("button", { type: "button", textContent: "Settings" });
      settings.dataset.id = "settings";
      settings.onclick = () => { this._settings = true; this._message = null; this._render(); };
      header.append(this._button("refresh", "Check now", account, "refresh", {}, "Up to date."), settings);
    }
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
    const again = focused && this._root.querySelector(`[data-id="${CSS.escape(focused)}"]`);
    if (again) again.focus();
    if (again && cursor) again.setSelectionRange(...cursor);
  }
}

if (!customElements.get("tuya-repair-panel")) customElements.define("tuya-repair-panel", TuyaRepairPanel);
