/* Cliente web del POS. ES5 estricto: debe correr en Chrome 70+ sobre Windows 7. */
(function () {
  "use strict";

  var LATE_MS = 2 * 60 * 1000;
  var FRESH_MS = 2 * 60 * 1000;
  var SESSION_EXPIRED_TEXT = "Tu sesión venció. Entra de nuevo para seguir viendo los avisos.";

  var isAgentUrl = /[?&]audio=agente(&|$)/.test(window.location.search);
  var soundKey = isAgentUrl ? "nequipos.sound.agente" : "nequipos.sound";
  var SUMMARY_HIDDEN_KEY = "nequipos.summary.hidden";
  var METRICS_OPEN_KEY = "nequipos.summary.metrics";

  var state = {
    user: null,
    session: 0,
    requiresSetup: false,
    socket: null,
    online: null,
    soundMode: readSoundMode(),
    clockOffset: 0,
    lastPongAt: 0,
    heartbeatTimer: null,
    tickTimer: null,
    reloadTimer: null,
    dayKey: "",
    hero: null,
    known: {},
    listLoaded: false,
    hadOutage: false,
    loadSeq: 0,
    announced: {},
    late: {},
    playSeq: 0,
    blocked: null,
    missedTimer: null,
    summaryHidden: readFlag(SUMMARY_HIDDEN_KEY),
    metricsOpen: readFlag(METRICS_OPEN_KEY),
    kioskAutologinAvailable: false
  };

  function el(id) {
    return document.getElementById(id);
  }

  function show(id, visible) {
    if (visible) {
      el(id).classList.remove("hidden");
    } else {
      el(id).classList.add("hidden");
    }
  }

  // Solo escribe si cambia: evita que las regiones aria-live se repitan
  function setText(id, text) {
    var node = el(id);
    if (node.textContent !== text) node.textContent = text;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function make(tag, text, className) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  // Sin provider (servidor anterior) el aviso es de Nequi
  function formatProviderLabel(p) {
    var code = String(p || "NEQUI").toUpperCase();
    if (code === "DAVIPLATA") return "DaviPlata";
    if (code === "NEQUI") return "Nequi";
    return code;
  }

  function createProviderBadge(p) {
    var label = formatProviderLabel(p);
    var css = label === "DaviPlata" ? " tag-daviplata" : label === "Nequi" ? " tag-nequi" : "";
    return make("span", label, "tag provider-tag" + css);
  }

  function walletCell(item) {
    var td = make("td");
    td.appendChild(createProviderBadge(item.provider));
    td.appendChild(document.createTextNode(String(item.account_alias || "")));
    return td;
  }

  function formatCOP(val) {
    var num = parseFloat(val || 0);
    return "$" + num.toLocaleString("es-CO", { minimumFractionDigits: 0, maximumFractionDigits: 0 });
  }

  function parseUtcDate(isoStr) {
    if (!isoStr) return null;
    // Chrome 70 no garantiza más de 3 decimales: recorta los microsegundos
    var s = String(isoStr).trim().replace(/\.(\d{3})\d+/, ".$1");
    if (!/(Z|[+-]\d{2}:?\d{2})$/i.test(s)) {
      s = s + "Z";
    }
    var d = new Date(s);
    return isNaN(d.getTime()) ? null : d;
  }

  function formatLocalTime(isoStr) {
    var d = parseUtcDate(isoStr);
    if (!d) return String(isoStr || "").slice(11, 19);
    try {
      return d.toLocaleTimeString("es-CO", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: true
      });
    } catch (e) {
      return d.toTimeString().slice(0, 8);
    }
  }

  function formatLocalDateTime(isoStr) {
    var d = parseUtcDate(isoStr);
    if (!d) return String(isoStr || "");
    try {
      return d.toLocaleString("es-CO", {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: true
      });
    } catch (e) {
      return d.toLocaleString();
    }
  }

  function localDayKey() {
    var d = new Date();
    return d.getFullYear() + "-" + (d.getMonth() + 1) + "-" + d.getDate();
  }

  function apiRequest(method, url, body, callback) {
    var xhr = new XMLHttpRequest();
    var session = state.session;
    var hadUser = Boolean(state.user);
    xhr.open(method, url, true);
    xhr.withCredentials = true;
    xhr.timeout = url.indexOf("/api/admin/") === 0 ? 120000 : 15000;
    if (body !== null) {
      xhr.setRequestHeader("Content-Type", "application/json");
    }
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      // Respuesta de una sesión que ya terminó: no debe tocar la pantalla actual
      if (session !== state.session) return;
      if (xhr.status === 401 && hadUser && state.user) {
        expireSession();
        return;
      }
      var parsed = null;
      try {
        parsed = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch (e) {
        parsed = null;
      }
      callback(xhr.status, parsed, xhr);
    };
    xhr.send(body !== null ? JSON.stringify(body) : null);
  }

  function formatApiError(data, fallback) {
    if (!data || !data.detail) {
      return fallback;
    }
    if (typeof data.detail === "string") {
      return data.detail;
    }
    if (Object.prototype.toString.call(data.detail) === "[object Array]" && data.detail.length > 0) {
      var msgs = [];
      for (var i = 0; i < data.detail.length; i++) {
        var item = data.detail[i];
        if (item && item.msg) {
          msgs.push(item.msg);
        }
      }
      if (msgs.length > 0) {
        return msgs.join(" · ");
      }
    }
    return fallback;
  }

  /* ---------- Conexión ---------- */

  function setNetworkStatus(online, text) {
    state.online = online;
    el("heartbeat-dot").className =
      "status-dot " + (online === null ? "status-pending" : online ? "status-online" : "status-offline");
    setText("heartbeat-label", text || (online === null ? "Conectando al servidor..." : online ? "En línea" : "Desconectado"));
    show("offline-strip", online === false);
    if (online === false) {
      if (state.listLoaded) state.hadOutage = true;
      show("health-strip", false);
    }
    renderHero();
  }

  function applyServerStatus(data) {
    if (!data) return;
    var serverTime = parseUtcDate(data.server_time);
    if (serverTime) {
      state.clockOffset = serverTime.getTime() - Date.now();
    }
    var warnings = data.health_warnings || [];
    var level = data.nequi_health_state;
    var visible = level === "warning" || level === "critical" || warnings.length > 0;
    var strip = el("health-strip");
    strip.className = "strip " + (level === "critical" ? "strip-danger" : "strip-warning");
    setText(
      "health-strip",
      warnings.length ? warnings.join(" · ") : "Revisa el teléfono que recibe los avisos de Nequi."
    );
    show("health-strip", visible);
  }

  function startPolling() {
    show("polling-strip", true);
    setNetworkStatus(null);
    var poll = function () {
      apiRequest("GET", "/api/health", null, function (status, data, xhr) {
        if (status !== 200) {
          setNetworkStatus(false);
          return;
        }
        applyServerStatus(data);
        if (!data || !data.server_time) {
          var header = Date.parse(xhr.getResponseHeader("Date") || "");
          if (!isNaN(header)) state.clockOffset = header - Date.now();
        }
        setNetworkStatus(true);
        loadTodayDeposits();
      });
    };
    poll();
    state.heartbeatTimer = setInterval(poll, 5000);
  }

  function startRealtime() {
    if (typeof window.io !== "function") {
      startPolling();
      return;
    }
    setNetworkStatus(null);

    var socket = window.io({
      transports: ["websocket", "polling"],
      reconnection: true,
      reconnectionDelay: 1000,
      reconnectionDelayMax: 30000
    });
    state.socket = socket;

    function ping() {
      socket.emit("heartbeat_ping", { ts: Date.now() }, function (ack) {
        if (state.socket === socket && ack && ack.status === "ok") {
          state.lastPongAt = Date.now();
          applyServerStatus(ack);
          setNetworkStatus(true);
        }
      });
    }

    socket.on("connect", function () {
      state.lastPongAt = Date.now();
      setNetworkStatus(true);
      ping();
      // Recupera lo que haya llegado mientras no había conexión
      loadTodayDeposits();
    });

    socket.on("disconnect", function () {
      setNetworkStatus(false, "Desconectado · reintentando");
    });

    socket.on("connect_error", function (err) {
      setNetworkStatus(false);
      if (!err || err.message !== "unauthorized") return;
      // El servidor rechazó la sesión y la biblioteca ya no reintenta sola.
      // Si de verdad venció, el 401 de /api/auth/me lleva al login.
      apiRequest("GET", "/api/auth/me", null, function () {
        setTimeout(function () {
          if (state.socket === socket) socket.connect();
        }, 5000);
      });
    });

    socket.on("new_deposit", function (tx) {
      if (state.socket === socket) handleIncomingDeposit(tx);
    });

    socket.on("deposit_audio_ready", function (msg) {
      if (state.socket === socket) handleAudioReady(msg);
    });

    state.heartbeatTimer = setInterval(function () {
      if (!socket.connected) {
        setNetworkStatus(false, "Desconectado · reintentando");
        return;
      }
      ping();
      if (Date.now() - state.lastPongAt > 12000) {
        setNetworkStatus(false, "El servidor no responde");
      }
    }, 5000);
  }

  function tick() {
    if (localDayKey() !== state.dayKey) {
      state.dayKey = localDayKey();
      state.hero = null;
      state.known = {};
      state.listLoaded = false;
      loadTodayDeposits();
    }
    renderHero();
  }

  /* ---------- Sonido ---------- */

  function readSoundMode() {
    var saved = null;
    try {
      saved = window.localStorage.getItem(soundKey);
    } catch (e) {
      saved = null;
    }
    if (saved === "browser" || saved === "agent" || saved === "mute") return saved;
    return isAgentUrl ? "agent" : "browser";
  }

  function saveSoundMode(mode) {
    state.soundMode = mode;
    try {
      window.localStorage.setItem(soundKey, mode);
    } catch (e) {
      /* Sin almacenamiento: vale solo mientras la página siga abierta */
    }
    if (mode !== "browser") stopSound();
  }

  function stopSound() {
    state.playSeq += 1;
    state.blocked = null;
    show("audio-blocked-strip", false);
    try {
      el("pos-audio-player").pause();
      if (window.speechSynthesis) window.speechSynthesis.cancel();
    } catch (e) {
      /* nada que detener */
    }
  }

  function speakBrowserSpanishFallback(phrase) {
    if (!phrase || typeof window.speechSynthesis === "undefined") {
      return;
    }
    try {
      window.speechSynthesis.cancel();
      var utterance = new window.SpeechSynthesisUtterance(phrase);
      var voices = window.speechSynthesis.getVoices() || [];
      var selected = null;
      var i;
      // 1. Priorizar voz femenina colombiana
      for (i = 0; i < voices.length; i++) {
        var lang = (voices[i].lang || "").toLowerCase();
        var name = (voices[i].name || "").toLowerCase();
        if (lang.indexOf("es-co") === 0 && (name.indexOf("salome") !== -1 || name.indexOf("female") !== -1 || name.indexOf("mujer") !== -1)) {
          selected = voices[i];
          break;
        }
      }
      // 2. Cualquier voz colombiana o femenina en español
      if (!selected) {
        for (i = 0; i < voices.length; i++) {
          var l2 = (voices[i].lang || "").toLowerCase();
          var n2 = (voices[i].name || "").toLowerCase();
          if (l2.indexOf("es-co") === 0 || (l2.indexOf("es") === 0 && (n2.indexOf("sabina") !== -1 || n2.indexOf("helena") !== -1 || n2.indexOf("paulina") !== -1 || n2.indexOf("dalia") !== -1 || n2.indexOf("elvira") !== -1 || n2.indexOf("google español") !== -1))) {
            selected = voices[i];
            break;
          }
        }
      }
      // 3. Cualquier voz en español
      if (!selected) {
        for (i = 0; i < voices.length; i++) {
          if ((voices[i].lang || "").toLowerCase().indexOf("es") === 0) {
            selected = voices[i];
            break;
          }
        }
      }
      if (selected) {
        utterance.voice = selected;
      }
      utterance.lang = "es-CO";
      utterance.rate = 0.96;
      window.speechSynthesis.speak(utterance);
    } catch (e) {
      /* Ignorar si el navegador no soporta speechSynthesis */
    }
  }

  // Reproduce una URL; si el archivo falla lee la frase, y si el navegador lo bloquea lo avisa
  function playSound(url, phrase) {
    state.playSeq += 1;
    var seq = state.playSeq;
    if (!url) {
      speakBrowserSpanishFallback(phrase);
      return;
    }
    var player = el("pos-audio-player");
    player.onended = null;
    var failed = function (err) {
      // Un aviso posterior reemplazó a este: no es un fallo
      if (seq !== state.playSeq) return;
      if (err && err.name === "NotAllowedError") {
        state.blocked = { url: url, phrase: phrase, at: Date.now() };
        show("audio-blocked-strip", true);
      } else {
        speakBrowserSpanishFallback(phrase);
      }
    };
    try {
      player.src = url.indexOf("data:") === 0 ? url : url + "?t=" + Date.now();
      var promise = player.play();
      if (promise && typeof promise.then === "function") {
        promise.then(function () {
          state.blocked = null;
          show("audio-blocked-strip", false);
        }, failed);
      }
    } catch (e) {
      failed(e);
    }
  }

  // Pitido corto generado aquí mismo, para probar el sonido sin pedir nada al servidor
  function beepDataUri() {
    var rate = 8000;
    var samples = 2000;
    function le(value, bytes) {
      var out = "";
      for (var b = 0; b < bytes; b++) {
        out += String.fromCharCode((value >> (8 * b)) & 255);
      }
      return out;
    }
    var data = "";
    for (var i = 0; i < samples; i++) {
      data += String.fromCharCode(128 + Math.round(60 * Math.sin((2 * Math.PI * 880 * i) / rate)));
    }
    var header = "RIFF" + le(36 + samples, 4) + "WAVEfmt " + le(16, 4) + le(1, 2) + le(1, 2) +
      le(rate, 4) + le(rate, 4) + le(1, 2) + le(8, 2) + "data" + le(samples, 4);
    return "data:audio/wav;base64," + window.btoa(header + data);
  }

  // id 0 es un aviso de prueba: nunca se deduplica
  function announce(id, url, phrase) {
    if (id) {
      if (state.announced[id]) return;
      state.announced[id] = true;
    }
    if (state.soundMode === "browser") {
      playSound(url, phrase);
    }
  }

  function isLate(tx) {
    var captured = parseUtcDate(tx.captured_at);
    var received = parseUtcDate(tx.received_at);
    return Boolean(captured && received && received.getTime() - captured.getTime() > LATE_MS);
  }

  function isTestNotice(tx) {
    return tx.is_test === true || tx.source === "MANUAL_TEST";
  }

  function handleIncomingDeposit(tx) {
    if (!tx) return;
    var id = tx.id;
    if (id) {
      state.known[id] = true;
      if (isLate(tx)) state.late[id] = true;
    }
    state.hero = tx;
    renderHero();

    if (tx.tts_enabled === false || state.soundMode !== "browser" || (id && state.late[id])) {
      // Queda marcado para que no suene después
      if (id) state.announced[id] = true;
    } else if (!(tx.tts_pending === true && !tx.audio_url)) {
      announce(id, tx.audio_url, tx.tts_phrase);
    }
    loadTodayDeposits();
  }

  function handleAudioReady(msg) {
    if (!msg || msg.tts_enabled === false || state.soundMode !== "browser") return;
    if (msg.id && state.late[msg.id]) return;
    announce(msg.id, msg.fallback_browser === true ? null : msg.audio_url, msg.tts_phrase);
  }

  /* ---------- Último aviso ---------- */

  function channelList(item) {
    var list = item.confirmed_channels && item.confirmed_channels.length
      ? item.confirmed_channels
      : (item.source ? [item.source] : []);
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var c = String(list[i] || "").toUpperCase();
      if (c === "ANDROID_NOTIFICATION") out.push({ label: "Push", css: "is-info is-light" });
      else if (c === "ANDROID_SMS") out.push({ label: "SMS", css: "" });
      else if (c === "EMAIL_IMAP") out.push({ label: "Email", css: "tag-email" });
      else if (c === "MANUAL_TEST") out.push({ label: "PRUEBA", css: "is-warning" });
      else if (c) out.push({ label: c, css: "" });
    }
    return out;
  }

  function fillBadges(node, item) {
    var channels = channelList(item);
    clearNode(node);
    for (var i = 0; i < channels.length; i++) {
      node.appendChild(make("span", channels[i].label, "tag " + channels[i].css));
    }
  }

  function formatAge(ms) {
    var seconds = Math.max(0, Math.floor(ms / 1000));
    if (seconds < 60) return "hace " + seconds + " s";
    var minutes = Math.floor(seconds / 60);
    if (minutes < 60) return "hace " + minutes + " min";
    return "hace " + Math.floor(minutes / 60) + " h " + (minutes % 60) + " min";
  }

  function renderHero() {
    var tx = state.hero;
    var kind = "idle";
    var title = "Esperando avisos de Nequi";
    var age = "";
    if (!tx && state.listLoaded) title = "Todavía no hay avisos hoy.";
    if (tx) {
      var captured = parseUtcDate(tx.captured_at);
      var ms = captured ? Date.now() + state.clockOffset - captured.getTime() : null;
      var ageText = ms === null ? "" : formatAge(ms);
      if (isTestNotice(tx)) {
        kind = "test";
        title = "PRUEBA · No es un pago";
        age = ageText;
      } else if (isLate(tx)) {
        kind = "late";
        title = "Llegó tarde: este aviso es de las " + formatLocalTime(tx.captured_at);
        age = ageText;
      } else if (ms !== null && ms < FRESH_MS) {
        kind = "ok";
        title = "AVISO DE PAGO";
        age = ageText;
      } else {
        kind = "old";
        title = "Aviso anterior";
        age = ageText ? "· " + ageText : "";
      }
    }
    el("hero").className = "hero-notice hero-" + kind + (state.online === false ? " hero-offline" : "");
    setText("hero-title", title);
    setText("hero-age", age);
    setText("hero-amount", tx ? formatCOP(tx.amount_cop) : "");
    show("hero-amount", Boolean(tx));
    setText("hero-sender", tx ? String(tx.sender_name || "") : "");
    setText("hero-meta", tx ? formatLocalTime(tx.captured_at) + " · " + tx.account_alias : "");
    if (tx) {
      var wallet = formatProviderLabel(tx.provider);
      setText("hero-note", "Es un aviso de " + wallet + ", no el saldo. En montos altos, confirma en la app de " + wallet + ".");
    }
    show("hero-note", Boolean(tx) && kind !== "test");
    var badgeKey = tx
      ? formatProviderLabel(tx.provider) + "|" + channelList(tx).map(function (c) { return c.label; }).join()
      : "";
    if (el("hero-badges").getAttribute("data-key") !== badgeKey) {
      el("hero-badges").setAttribute("data-key", badgeKey);
      if (tx) {
        fillBadges(el("hero-badges"), tx);
        el("hero-badges").insertBefore(createProviderBadge(tx.provider), el("hero-badges").firstChild);
      } else {
        clearNode(el("hero-badges"));
      }
    }
  }

  function receivedMs(tx) {
    var d = parseUtcDate(tx.received_at);
    return d ? d.getTime() : 0;
  }

  // Pone al día el hero con la lista sin reproducir voz
  function syncFromList(items) {
    var missed = [];
    var sameAsHero = null;
    var i;
    for (i = 0; i < items.length; i++) {
      var item = items[i];
      if (isLate(item)) state.late[item.id] = true;
      if (!state.known[item.id]) {
        state.known[item.id] = true;
        missed.push(item);
      }
      if (state.hero && state.hero.id === item.id) sameAsHero = item;
    }
    if (!state.listLoaded) {
      if (!state.hero && items.length) state.hero = items[0];
      state.listLoaded = true;
    } else {
      var newest = null;
      for (i = 0; i < missed.length; i++) {
        if (!newest || receivedMs(missed[i]) > receivedMs(newest)) newest = missed[i];
      }
      if (newest && (!state.hero || receivedMs(newest) >= receivedMs(state.hero))) {
        state.hero = newest;
      } else if (sameAsHero) {
        state.hero = sameAsHero;
      }
      if (state.hadOutage && missed.length) showMissed(missed.length);
    }
    state.hadOutage = false;
    renderHero();
  }

  function showMissed(count) {
    setText(
      "missed-strip",
      count === 1
        ? "Llegó 1 aviso mientras no había conexión."
        : "Llegaron " + count + " avisos mientras no había conexión."
    );
    show("missed-strip", true);
    clearTimeout(state.missedTimer);
    state.missedTimer = setTimeout(function () { show("missed-strip", false); }, 20000);
  }

  function emptyRow(tbody, columns, text) {
    var tr = document.createElement("tr");
    var td = make("td", text, "empty-cell");
    td.colSpan = columns;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  /* ---------- Resumen del día ---------- */

  function readFlag(key) {
    try {
      return window.localStorage.getItem(key) === "1";
    } catch (e) {
      return false;
    }
  }

  function saveFlag(key, value) {
    try {
      window.localStorage.setItem(key, value ? "1" : "0");
    } catch (e) {
      /* Sin almacenamiento: vale solo mientras la página siga abierta */
    }
  }

  function hasValue(val) {
    return val !== null && val !== undefined;
  }

  function moneyOrDash(val) {
    return hasValue(val) ? formatCOP(val) : "—";
  }

  function applySummaryToggles() {
    var summaryButton = el("btn-toggle-summary");
    show("day-summary-body", !state.summaryHidden);
    summaryButton.textContent = state.summaryHidden ? "Mostrar resumen del día" : "Ocultar resumen";
    summaryButton.setAttribute("aria-expanded", state.summaryHidden ? "false" : "true");
    var metricsButton = el("btn-toggle-metrics");
    show("day-summary-details", state.metricsOpen && !metricsButton.classList.contains("hidden"));
    metricsButton.textContent = state.metricsOpen ? "Ocultar métricas" : "Ver más métricas";
    metricsButton.setAttribute("aria-expanded", state.metricsOpen ? "true" : "false");
  }

  function kpiColumn(label, value, note, isMain) {
    var column = make("div", null, isMain ? "column is-full" : "column");
    column.appendChild(make("p", label, "muted"));
    column.appendChild(make("p", value, isMain ? "kpi-value kpi-main" : "kpi-value"));
    if (note) column.appendChild(make("p", note, "muted"));
    return column;
  }

  function metricsTable(headers, rows) {
    var container = make("div", null, "table-container");
    var table = make("table", null, "table is-fullwidth is-narrow");
    var headRow = table.appendChild(make("thead")).appendChild(make("tr"));
    var i;
    var j;
    for (i = 0; i < headers.length; i++) {
      headRow.appendChild(make("th", headers[i], i ? "has-text-right" : ""));
    }
    var tbody = table.appendChild(make("tbody"));
    for (i = 0; i < rows.length; i++) {
      var tr = tbody.appendChild(make("tr", null, rows[i].className));
      for (j = 0; j < rows[i].cells.length; j++) {
        var cell = rows[i].cells[j];
        var isNode = Boolean(cell && cell.nodeType);
        var td = tr.appendChild(make("td", isNode ? null : cell, j ? "has-text-right" : ""));
        if (isNode) td.appendChild(cell);
      }
      if (rows[i].tag) {
        tr.firstChild.appendChild(make("span", rows[i].tag, "tag is-warning peak-tag"));
      }
    }
    container.appendChild(table);
    return container;
  }

  function metricsPanel(title, content, note) {
    var column = make("div", null, "column is-half-desktop");
    column.appendChild(make("h3", title, "label"));
    column.appendChild(content);
    if (note) column.appendChild(make("p", note, "muted"));
    return column;
  }

  function renderMetricsDetails(node, metrics) {
    var i;
    var accounts = metrics.by_account || [];
    var accountRows = [];
    for (i = 0; i < accounts.length; i++) {
      accountRows.push({
        cells: [accounts[i].account_alias, String(accounts[i].count), formatCOP(accounts[i].total_cop)]
      });
    }

    var providers = metrics.by_provider || [];
    var providerRows = [];
    for (i = 0; i < providers.length; i++) {
      providerRows.push({
        cells: [createProviderBadge(providers[i].provider), String(providers[i].count), formatCOP(providers[i].total_cop)]
      });
    }

    var channels = metrics.by_channel || {};
    var channelRows = [
      { cells: ["Push", String(channels.push || 0)] },
      { cells: ["SMS", String(channels.sms || 0)] },
      { cells: ["Email", String(channels.email || 0)] }
    ];

    var hours = metrics.hourly_totals || [];
    var peak = -1;
    for (i = 0; i < hours.length; i++) {
      if (peak < 0 || parseFloat(hours[i].total_cop) > parseFloat(hours[peak].total_cop)) peak = i;
    }
    var hourRows = [];
    for (i = 0; i < hours.length; i++) {
      var hour = (hours[i].hour < 10 ? "0" : "") + hours[i].hour + ":00";
      hourRows.push({
        cells: [hour, String(hours[i].count), formatCOP(hours[i].total_cop)],
        className: i === peak ? "peak-row" : "",
        tag: i === peak ? "Hora pico" : ""
      });
    }

    var columns = make("div", null, "columns is-desktop is-multiline");
    columns.appendChild(metricsPanel(
      "Por billetera",
      providerRows.length
        ? metricsTable(["Billetera", "Pagos", "Total"], providerRows)
        : make("p", "Sin datos por billetera.", "muted")
    ));
    columns.appendChild(metricsPanel("Por cuenta", metricsTable(["Cuenta", "Pagos", "Total"], accountRows)));
    columns.appendChild(metricsPanel(
      "Avisos confirmados por canal",
      metricsTable(["Canal", "Avisos"], channelRows),
      "Un mismo pago puede llegar por varios canales y cuenta en cada uno."
    ));
    columns.appendChild(metricsPanel("Actividad por hora", metricsTable(["Hora", "Pagos", "Total"], hourRows)));
    node.appendChild(columns);
  }

  function hideDaySummary() {
    show("day-summary", false);
    clearNode(el("day-summary-kpis"));
    clearNode(el("day-summary-details"));
  }

  // El servidor manda total_cop = null cuando esta sesión no puede ver las ventas
  function renderDaySummary(data) {
    if (!hasValue(data.total_cop)) {
      hideDaySummary();
      return;
    }
    var metrics = data.metrics;
    var sales = metrics && hasValue(metrics.sales_total_cop) ? metrics.sales_total_cop : data.total_cop;
    var count = metrics && hasValue(metrics.deposit_count) ? metrics.deposit_count : data.count;
    var empty = count === 0;

    var kpis = el("day-summary-kpis");
    clearNode(kpis);
    var columns = make("div", null, "columns is-multiline");
    columns.appendChild(kpiColumn("Ventas del día", formatCOP(sales), "No incluye avisos de prueba.", true));
    columns.appendChild(kpiColumn("Pagos hoy", String(count)));
    if (metrics && !empty) {
      columns.appendChild(kpiColumn("Ticket promedio", moneyOrDash(metrics.average_ticket_cop)));
      columns.appendChild(kpiColumn("Mayor pago", moneyOrDash(metrics.max_deposit_cop)));
      columns.appendChild(kpiColumn("Menor pago", moneyOrDash(metrics.min_deposit_cop)));
      columns.appendChild(kpiColumn(
        "Último aviso",
        metrics.last_deposit_at ? formatLocalTime(metrics.last_deposit_at) : "—"
      ));
    }
    kpis.appendChild(columns);

    var details = el("day-summary-details");
    clearNode(details);
    if (metrics && !empty) renderMetricsDetails(details, metrics);
    show("day-summary-empty", empty);
    show("btn-toggle-metrics", Boolean(metrics) && !empty);
    applySummaryToggles();
    show("day-summary", true);
  }

  function loadTodayDeposits() {
    if (!state.user) return;
    state.loadSeq += 1;
    var seq = state.loadSeq;
    apiRequest("GET", "/api/deposits/today", null, function (status, data) {
      // Una respuesta vieja no debe pisar a una más nueva
      if (seq !== state.loadSeq) return;
      if (status !== 200 || !data || !data.items) {
        show("load-error-strip", true);
        return;
      }
      show("load-error-strip", false);
      setText("today-date-label", data.date);
      renderDaySummary(data);
      var tbody = el("today-tbody");
      clearNode(tbody);
      if (data.items.length === 0) {
        emptyRow(tbody, 5, "Todavía no hay avisos hoy.");
      }
      for (var i = 0; i < data.items.length; i++) {
        var item = data.items[i];
        var tr = document.createElement("tr");
        tr.appendChild(make("td", formatLocalTime(item.captured_at)));
        tr.appendChild(make("td", formatCOP(item.amount_cop), "cell-money"));
        // Remitente y cuenta vienen de fuera: siempre como texto
        tr.appendChild(make("td", item.sender_name));
        tr.appendChild(walletCell(item));
        var badges = make("span", null, "tags");
        fillBadges(badges, item);
        tr.appendChild(make("td")).appendChild(badges);
        tbody.appendChild(tr);
      }
      syncFromList(data.items);
    });
  }

  /* ---------- Administración ---------- */

  function loadAdminPanel() {
    apiRequest("GET", "/api/admin/voices", null, function (vStatus, voices) {
      if (vStatus === 200 && voices) {
        var select = el("cfg-tts-voice");
        var currentVal = select.value;
        clearNode(select);
        for (var i = 0; i < voices.length; i++) {
          var opt = make("option", voices[i].label);
          opt.value = voices[i].id;
          select.appendChild(opt);
        }
        if (currentVal) {
          select.value = currentVal;
        }
      }
      apiRequest("GET", "/api/admin/config", null, function (status, cfg) {
        if (status === 200 && cfg) {
          el("cfg-ip").textContent = cfg.lan_ip;
          el("cfg-port").textContent = String(cfg.server_port);
          el("cfg-token").textContent = cfg.api_token;
          el("cfg-pos-code").textContent = cfg.pos_client_code;
          el("cfg-version").textContent = cfg.app_version || "1.0.0";
          el("cfg-repo").textContent = cfg.github_repo || "";
          el("cfg-repo-input").value = cfg.github_repo || "";
          el("cfg-auto-update").checked = Boolean(cfg.auto_update_enabled);
          if (cfg.tts_voice) el("cfg-tts-voice").value = cfg.tts_voice;
          el("cfg-tts-enabled").checked = Boolean(cfg.tts_enabled);
          el("cfg-cashier-totals").checked = Boolean(cfg.cashier_can_view_totals);
          el("cfg-cashier-totals").disabled = false;
          el("cfg-kiosk-autologin").checked = Boolean(cfg.kiosk_autologin_enabled);
          el("cfg-kiosk-autologin").disabled = false;
        }
      });
    });
    apiRequest("GET", "/api/admin/config/qr", null, function (status, qr) {
      if (status === 200 && qr) {
        el("qr-image").src = qr.qr_image_base64;
      }
    });
    loadDevices();
    loadUsers();
    loadAccounts();
  }

  function loadDevices() {
    apiRequest("GET", "/api/admin/devices", null, function (status, data) {
      var summary = el("android-devices-summary");
      if (status !== 200 || !data) {
        summary.textContent = "No se pudo consultar el estado de los teléfonos.";
        summary.style.color = "#991b1b";
        return;
      }
      summary.textContent = data.overall_text + " · Terminales POS conectadas: " + data.active_pos_clients;
      summary.style.color =
        data.overall_state === "listening" ? "#166534" : data.overall_state === "warning" ? "#92400e" : "#991b1b";
      var list = el("android-devices-list");
      clearNode(list);
      if (!data.android_devices || data.android_devices.length === 0) {
        list.appendChild(make("li", "Sin teléfonos Android enlazados todavía."));
        return;
      }
      for (var i = 0; i < data.android_devices.length; i++) {
        var dev = data.android_devices[i];
        list.appendChild(make(
          "li",
          dev.account_alias + " · " + dev.device_model + " (" + dev.ip_address + ") · " +
            dev.status_label + " · hace " + dev.seconds_since_seen + "s"
        ));
      }
    });
  }

  function passwordForm(user) {
    var form = make("form", null, "password-form hidden");
    var input = make("input", null, "input is-small");
    input.type = "password";
    input.required = true;
    input.autocomplete = "new-password";
    input.id = "reset-pass-" + user.id;
    var label = make("label", "Nueva contraseña de " + user.username + " (mín. 6)", "label is-small");
    label.htmlFor = input.id;
    var save = make("button", "Guardar", "button is-small is-primary");
    save.type = "submit";
    form.appendChild(label);
    form.appendChild(input);
    form.appendChild(save);
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var fb = el("cashier-feedback");
      apiRequest("PATCH", "/api/admin/users/" + user.id + "/password", { new_password: input.value }, function (status, data) {
        if (status === 200) {
          input.value = "";
          form.classList.add("hidden");
          fb.textContent = "Contraseña cambiada para " + user.username + ".";
        } else {
          fb.textContent = formatApiError(data, "No se pudo cambiar la contraseña.");
        }
      });
    });
    return form;
  }

  function userRow(u) {
    var li = make("li", null, "user-row");
    li.appendChild(make(
      "span",
      u.username + " (" + u.role + ") - " + u.full_name + " [" + (u.is_active ? "Activo" : "Inactivo") + "]"
    ));
    var actions = make("span", null, "user-actions");
    var reset = make("button", "Cambiar contraseña", "button is-small");
    reset.type = "button";
    var toggle = make("button", u.is_active ? "Desactivar" : "Activar", "button is-small");
    toggle.type = "button";
    var form = passwordForm(u);
    reset.addEventListener("click", function () {
      form.classList.toggle("hidden");
    });
    toggle.addEventListener("click", function () {
      if (u.is_active && !window.confirm("¿Desactivar a " + u.username + "? No podrá entrar hasta que lo actives de nuevo.")) {
        return;
      }
      apiRequest("PATCH", "/api/admin/users/" + u.id + "/status?is_active=" + !u.is_active, null, function (status, data) {
        if (status === 200) {
          el("cashier-feedback").textContent = "";
          loadUsers();
        } else {
          el("cashier-feedback").textContent = formatApiError(data, "No se pudo cambiar el estado del usuario.");
        }
      });
    });
    actions.appendChild(reset);
    actions.appendChild(toggle);
    li.appendChild(actions);
    li.appendChild(form);
    return li;
  }

  function loadUsers() {
    apiRequest("GET", "/api/admin/users", null, function (status, users) {
      if (status !== 200 || !users) return;
      var list = el("users-list");
      clearNode(list);
      for (var i = 0; i < users.length; i++) {
        list.appendChild(userRow(users[i]));
      }
    });
  }

  function loadAccounts() {
    apiRequest("GET", "/api/admin/accounts", null, function (status, accs) {
      if (status !== 200 || !accs) return;
      var list = el("accounts-list");
      clearNode(list);
      for (var i = 0; i < accs.length; i++) {
        list.appendChild(make("li", accs[i].alias + " · " + accs[i].phone_number + " (" + accs[i].device_label + ")"));
      }
    });
  }

  /* ---------- Sesión ---------- */

  function selectTab(name) {
    var tabs = document.querySelectorAll(".tab-btn");
    for (var i = 0; i < tabs.length; i++) {
      var active = tabs[i].getAttribute("data-tab") === name;
      tabs[i].setAttribute("aria-selected", active ? "true" : "false");
      tabs[i].parentNode.classList.toggle("is-active", active);
      show("tab-" + tabs[i].getAttribute("data-tab"), active);
    }
  }

  function renderAuthenticatedView(user) {
    state.session += 1;
    state.user = user;
    state.hero = null;
    state.known = {};
    state.announced = {};
    state.late = {};
    state.listLoaded = false;
    state.hadOutage = false;
    state.dayKey = localDayKey();

    show("view-auth", false);
    show("view-pos", true);
    show("topbar-session", true);
    show("auth-notice", false);
    el("auth-password").value = "";
    el("session-user-label").textContent = user.full_name + " (" + user.role + ")";
    el("sound-mode").value = state.soundMode;

    var adminEls = document.querySelectorAll(".admin-only");
    for (var i = 0; i < adminEls.length; i++) {
      adminEls[i].classList.toggle("hidden", user.role !== "ADMIN");
    }
    selectTab("monitor");
    hideDaySummary();

    startRealtime();
    loadTodayDeposits();
    state.tickTimer = setInterval(tick, 15000);
    state.reloadTimer = setInterval(loadTodayDeposits, 60000);
    if (user.role === "ADMIN") {
      loadAdminPanel();
    }
  }

  function showLogin() {
    show("view-pos", false);
    show("topbar-session", false);
    show("view-auth", true);
  }

  function expireSession() {
    state.session += 1;
    state.user = null;
    clearInterval(state.heartbeatTimer);
    clearInterval(state.tickTimer);
    clearInterval(state.reloadTimer);
    clearTimeout(state.missedTimer);
    var socket = state.socket;
    state.socket = null;
    if (socket) socket.disconnect();
    stopSound();
    state.hero = null;
    state.listLoaded = false;

    // Que no queden datos de la sesión anterior a la vista
    var ids = ["today-tbody", "history-tbody", "users-list", "accounts-list", "android-devices-list", "hero-badges"];
    for (var i = 0; i < ids.length; i++) {
      clearNode(el(ids[i]));
    }
    var texts = ["cfg-token", "cfg-pos-code", "display-feedback", "session-user-label",
      "token-feedback", "voice-status-msg", "update-status-box", "cashier-feedback", "account-feedback", "history-feedback"];
    for (var j = 0; j < texts.length; j++) {
      el(texts[j]).textContent = "";
    }
    el("qr-image").removeAttribute("src");
    el("cfg-cashier-totals").checked = false;
    el("cfg-cashier-totals").disabled = true;
    el("cfg-kiosk-autologin").checked = false;
    el("cfg-kiosk-autologin").disabled = true;
    el("kiosk-pos-code").value = "";
    hideDaySummary();
    var strips = ["polling-strip", "health-strip", "missed-strip", "load-error-strip", "btn-install-update"];
    for (var k = 0; k < strips.length; k++) {
      show(strips[k], false);
    }
    show("field-remember", !state.requiresSetup);
    show("kiosk-login-box", !state.requiresSetup && state.kioskAutologinAvailable);
    setNetworkStatus(false);
    showLogin();
    el("auth-notice").textContent = SESSION_EXPIRED_TEXT;
    show("auth-notice", true);
  }

  function consumeAutologinHash() {
    var hash = window.location.hash || "";
    var match = hash.match(/^#autologin=([^&]+)/);
    if (!match) return "";
    try {
      if (window.history && window.history.replaceState) {
        window.history.replaceState(null, "", window.location.pathname + window.location.search);
      } else {
        window.location.hash = "";
      }
    } catch (e) {
      /* Ignorar si el navegador restringe history */
    }
    try {
      return decodeURIComponent(match[1]).trim();
    } catch (e2) {
      return match[1].trim();
    }
  }

  function checkSessionOrSetup() {
    var pendingKioskCode = consumeAutologinHash();
    apiRequest("GET", "/api/auth/status", null, function (status, data) {
      state.kioskAutologinAvailable = Boolean(data && data.kiosk_autologin_enabled);
      if (status === 200 && data && data.requires_initial_setup) {
        state.requiresSetup = true;
        el("auth-title").textContent = "Configuración Inicial de Administrador";
        el("auth-subtitle").textContent = "No hay usuarios registrados. Crea la cuenta principal (contraseña de 8 o más caracteres).";
        show("field-fullname", true);
        show("field-remember", false);
        show("kiosk-login-box", false);
        el("auth-submit").textContent = "Crear Administrador";
        setNetworkStatus(true);
        showLogin();
        return;
      }
      show("field-remember", true);
      show("kiosk-login-box", state.kioskAutologinAvailable);

      apiRequest("GET", "/api/auth/me", null, function (meStatus, user) {
        if (meStatus === 200 && user) {
          renderAuthenticatedView(user);
        } else if (pendingKioskCode) {
          apiRequest("POST", "/api/auth/kiosk-login", { pos_code: pendingKioskCode }, function (kStatus, kData) {
            if (kStatus === 200 && kData && kData.user) {
              setNetworkStatus(true);
              show("auth-notice", false);
              renderAuthenticatedView(kData.user);
            } else {
              setNetworkStatus(kStatus === 401 || kStatus === 403);
              showLogin();
              el("auth-notice").textContent = formatApiError(kData, "No se pudo iniciar sesión automática de caja.");
              show("auth-notice", true);
            }
          });
        } else {
          setNetworkStatus(meStatus === 401);
          showLogin();
        }
      });
    });
  }

  /* ---------- Eventos ---------- */

  el("auth-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var endpoint = state.requiresSetup ? "/api/auth/setup" : "/api/auth/login";
    var payload = {
      username: el("auth-username").value.trim(),
      password: el("auth-password").value
    };
    if (state.requiresSetup) {
      payload.full_name = el("auth-fullname").value.trim();
    } else {
      payload.remember_me = Boolean(el("auth-remember").checked);
    }
    apiRequest("POST", endpoint, payload, function (status, data) {
      if (status >= 200 && status < 300 && data && data.user) {
        state.requiresSetup = false;
        show("auth-error", false);
        renderAuthenticatedView(data.user);
      } else {
        el("auth-error").textContent = formatApiError(data, "Error de autenticación.");
        show("auth-error", true);
      }
    });
  });

  el("kiosk-login-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var code = el("kiosk-pos-code").value.trim();
    if (!code) {
      el("auth-error").textContent = "Ingresa el Código de caja.";
      show("auth-error", true);
      return;
    }
    show("auth-error", false);
    apiRequest("POST", "/api/auth/kiosk-login", { pos_code: code }, function (status, data) {
      if (status === 200 && data && data.user) {
        el("kiosk-pos-code").value = "";
        show("auth-error", false);
        show("auth-notice", false);
        renderAuthenticatedView(data.user);
      } else {
        el("auth-error").textContent = formatApiError(data, "No se pudo entrar con ese Código de caja.");
        show("auth-error", true);
      }
    });
  });

  el("btn-logout").addEventListener("click", function () {
    apiRequest("POST", "/api/auth/logout", {}, function () {
      window.location.reload();
    });
  });

  el("sound-mode").addEventListener("change", function () {
    saveSoundMode(el("sound-mode").value);
  });

  el("btn-local-sound").addEventListener("click", function () {
    var button = el("btn-local-sound");
    // Prueba local: no pasa por el servidor, así que no suena en otras cajas
    playSound(beepDataUri(), "Prueba de sonido");
    var player = el("pos-audio-player");
    player.onended = function () {
      player.onended = null;
      speakBrowserSpanishFallback("Prueba de sonido");
    };
    button.blur();
  });

  el("audio-blocked-strip").addEventListener("click", function () {
    var blocked = state.blocked;
    state.blocked = null;
    show("audio-blocked-strip", false);
    if (blocked && Date.now() - blocked.at < FRESH_MS) {
      playSound(blocked.url, blocked.phrase);
    } else {
      playSound(beepDataUri(), "");
    }
  });

  var tabBtns = document.querySelectorAll(".tab-btn");
  for (var i = 0; i < tabBtns.length; i++) {
    tabBtns[i].addEventListener("click", function (ev) {
      ev.preventDefault();
      selectTab(ev.currentTarget.getAttribute("data-tab"));
    });
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && state.user) {
      tick();
      loadTodayDeposits();
    }
  });

  el("btn-rotate-token").addEventListener("click", function () {
    if (!window.confirm("¿Cambiar el token? Todos los teléfonos y cajas dejarán de recibir avisos hasta vincularlos de nuevo.")) {
      return;
    }
    apiRequest("POST", "/api/admin/config/rotate-token", {}, function (status, data) {
      if (status === 200) {
        el("token-feedback").textContent = "Token cambiado. Vuelve a vincular los teléfonos y cajas.";
        loadAdminPanel();
      } else {
        el("token-feedback").textContent = formatApiError(data, "No se pudo cambiar el token.");
      }
    });
  });

  el("btn-test-sound").addEventListener("click", function () {
    var box = el("token-feedback");
    box.textContent = "Enviando aviso de prueba...";
    apiRequest("POST", "/api/admin/test-sound?amount=50000", {}, function (status, payload) {
      if (status !== 200 || !payload) {
        box.textContent = "No se pudo enviar el aviso de prueba.";
        return;
      }
      box.textContent = "Aviso de prueba enviado a las cajas. " + (payload.audio_url
        ? "Voz: " + (payload.tts_voice || "es-CO-SalomeNeural") + "."
        : "Sin audio del servidor; se usa la voz del navegador.");
      // Sin tiempo real el aviso no vuelve por el socket
      if (!state.socket || !state.socket.connected) {
        handleIncomingDeposit(payload);
      }
    });
  });

  el("btn-save-voice").addEventListener("click", function () {
    var msgBox = el("voice-status-msg");
    msgBox.textContent = "Guardando configuración de voz...";
    apiRequest(
      "PUT",
      "/api/admin/config",
      { tts_enabled: el("cfg-tts-enabled").checked, tts_voice: el("cfg-tts-voice").value },
      function (status, updated) {
        msgBox.textContent = status === 200 && updated
          ? "Voz guardada (" + updated.tts_voice + "). Pulsa Probar Sonido para verificar."
          : "Error guardando configuración de voz.";
      }
    );
  });

  el("btn-toggle-summary").addEventListener("click", function () {
    state.summaryHidden = !state.summaryHidden;
    saveFlag(SUMMARY_HIDDEN_KEY, state.summaryHidden);
    applySummaryToggles();
  });

  el("btn-toggle-metrics").addEventListener("click", function () {
    state.metricsOpen = !state.metricsOpen;
    saveFlag(METRICS_OPEN_KEY, state.metricsOpen);
    applySummaryToggles();
  });

  function saveDisplaySettings(changedEl, prevChecked) {
    var totalsBox = el("cfg-cashier-totals");
    var kioskBox = el("cfg-kiosk-autologin");
    var msg = el("display-feedback");
    totalsBox.disabled = true;
    kioskBox.disabled = true;
    msg.textContent = "Guardando...";
    apiRequest(
      "PUT",
      "/api/admin/display-settings",
      {
        cashier_can_view_totals: Boolean(totalsBox.checked),
        kiosk_autologin_enabled: Boolean(kioskBox.checked)
      },
      function (status, data) {
        totalsBox.disabled = false;
        kioskBox.disabled = false;
        if (status === 200 && data) {
          totalsBox.checked = Boolean(data.cashier_can_view_totals);
          if (hasValue(data.kiosk_autologin_enabled)) {
            kioskBox.checked = Boolean(data.kiosk_autologin_enabled);
            state.kioskAutologinAvailable = Boolean(data.kiosk_autologin_enabled);
          }
          msg.textContent =
            "Guardado · Ventas visibles: " + (totalsBox.checked ? "Sí" : "No") +
            " · Autologin de cajas: " + (kioskBox.checked ? "Activo" : "Desactivado") + ".";
        } else {
          changedEl.checked = prevChecked;
          msg.textContent = formatApiError(data, "No se pudo guardar. Inténtalo de nuevo.");
        }
      }
    );
  }

  el("cfg-cashier-totals").addEventListener("change", function () {
    var box = el("cfg-cashier-totals");
    saveDisplaySettings(box, !box.checked);
  });

  el("cfg-kiosk-autologin").addEventListener("change", function () {
    var box = el("cfg-kiosk-autologin");
    saveDisplaySettings(box, !box.checked);
  });

  el("btn-save-repo").addEventListener("click", function () {
    var box = el("update-status-box");
    var repoVal = el("cfg-repo-input").value.trim();
    if (!repoVal) {
      box.textContent = "Ingresa tu repositorio con formato usuario/repositorio.";
      return;
    }
    box.textContent = "Guardando repositorio...";
    apiRequest(
      "PUT",
      "/api/admin/config",
      { github_repo: repoVal, auto_update_enabled: el("cfg-auto-update").checked },
      function (status, updated) {
        if (status === 200 && updated) {
          el("cfg-repo").textContent = updated.github_repo;
          el("cfg-repo-input").value = updated.github_repo;
          box.textContent = "Repositorio guardado (" + updated.github_repo + "). Ahora pulsa Comprobar Actualizaciones.";
        } else {
          box.textContent = "Error al guardar el repositorio.";
        }
      }
    );
  });

  el("btn-check-updates").addEventListener("click", function () {
    var box = el("update-status-box");
    var repoVal = el("cfg-repo-input").value.trim();
    box.textContent = "Comparando versión instalada contra el repositorio...";

    var runCheck = function () {
      apiRequest("GET", "/api/admin/updates/check", null, function (status, data) {
        if (status === 200 && data) {
          box.textContent = data.message;
          show("btn-install-update", Boolean(data.update_available));
        } else {
          box.textContent = "Error al comprobar actualizaciones.";
        }
      });
    };

    if (repoVal && repoVal !== el("cfg-repo").textContent) {
      apiRequest(
        "PUT",
        "/api/admin/config",
        { github_repo: repoVal, auto_update_enabled: el("cfg-auto-update").checked },
        function (status, updated) {
          if (status === 200 && updated) {
            el("cfg-repo").textContent = updated.github_repo;
          }
          runCheck();
        }
      );
    } else {
      runCheck();
    }
  });

  el("btn-install-update").addEventListener("click", function () {
    var box = el("update-status-box");
    var button = el("btn-install-update");
    if (!window.confirm("El servidor se reiniciará. Durante ese tiempo no se anunciarán pagos. ¿Continuar?")) {
      return;
    }
    button.disabled = true;
    box.textContent = "Descargando y aplicando la actualización...";
    apiRequest("POST", "/api/admin/updates/install", {}, function (status, data) {
      if (status >= 200 && status < 300) {
        box.textContent = (data && data.message) || "Actualización programada. Reiniciando servidor...";
      } else {
        button.disabled = false;
        box.textContent = formatApiError(data, "No se pudo aplicar la actualización.");
      }
    });
  });

  function historyRange() {
    var s = el("filter-start").value;
    var e = el("filter-end").value;
    var fb = el("history-feedback");
    if (!s || !e) {
      fb.textContent = "Elige la fecha inicial y la fecha final.";
      return null;
    }
    if (s > e) {
      fb.textContent = "La fecha inicial es posterior a la final.";
      return null;
    }
    fb.textContent = "";
    return "start_date=" + encodeURIComponent(s) + "&end_date=" + encodeURIComponent(e);
  }

  el("btn-search-history").addEventListener("click", function () {
    var range = historyRange();
    if (!range) return;
    el("history-feedback").textContent = "Consultando...";
    apiRequest("GET", "/api/deposits/history?" + range, null, function (status, rows) {
      var tbody = el("history-tbody");
      clearNode(tbody);
      if (status !== 200 || !rows) {
        el("history-feedback").textContent = formatApiError(rows, "No se pudo consultar el servidor. Inténtalo de nuevo.");
        return;
      }
      el("history-feedback").textContent = "";
      if (rows.length === 0) {
        emptyRow(tbody, 5, "Sin registros en el rango seleccionado.");
        return;
      }
      for (var i = 0; i < rows.length; i++) {
        var tr = document.createElement("tr");
        tr.appendChild(make("td", formatLocalDateTime(rows[i].captured_at)));
        tr.appendChild(walletCell(rows[i]));
        tr.appendChild(make("td", rows[i].sender_name));
        tr.appendChild(make("td")).appendChild(make("code", String(rows[i].idempotency_hash || "").slice(0, 12)));
        tr.appendChild(make("td", formatCOP(rows[i].amount_cop), "cell-money"));
        tbody.appendChild(tr);
      }
    });
  });

  el("btn-export-csv").addEventListener("click", function () {
    var range = historyRange();
    if (!range) return;
    // La descarga navega fuera de XHR: comprobar antes que la sesión y el servidor respondan
    apiRequest("GET", "/api/auth/me", null, function (status) {
      if (status === 200) {
        window.location.href = "/api/deposits/export?" + range;
      } else {
        el("history-feedback").textContent = "No se pudo exportar: el servidor no responde.";
      }
    });
  });

  el("btn-refresh-devices").addEventListener("click", loadDevices);

  el("form-new-cashier").addEventListener("submit", function (e) {
    e.preventDefault();
    var fb = el("cashier-feedback");
    fb.textContent = "Creando usuario...";
    apiRequest("POST", "/api/admin/users", {
      username: el("cashier-user").value.trim(),
      full_name: el("cashier-name").value.trim(),
      password: el("cashier-pass").value,
      role: el("cashier-role").value
    }, function (status, data) {
      if (status === 201) {
        el("form-new-cashier").reset();
        fb.textContent = "Usuario creado correctamente.";
        loadUsers();
      } else {
        fb.textContent = formatApiError(data, "No se pudo crear el usuario (mínimo 6 caracteres en contraseña y usuario sin espacios).");
      }
    });
  });

  el("form-new-account").addEventListener("submit", function (e) {
    e.preventDefault();
    var fb = el("account-feedback");
    fb.textContent = "Registrando cuenta...";
    apiRequest("POST", "/api/admin/accounts", {
      alias: el("acc-alias").value.trim(),
      phone_number: el("acc-phone").value.trim(),
      device_label: el("acc-device").value.trim()
    }, function (status, data) {
      if (status === 201) {
        el("form-new-account").reset();
        fb.textContent = "Cuenta Nequi registrada correctamente.";
        loadAccounts();
      } else {
        fb.textContent = formatApiError(data, "No se pudo registrar la cuenta (verifica los campos).");
      }
    });
  });

  checkSessionOrSetup();
})();
