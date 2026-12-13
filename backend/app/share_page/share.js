/* Smart Space share page (BE-70). Runs on the phone or other PC, in any browser, with no internet.
 *
 * Two layers:
 *   - a transport, which talks to the PC. Part A: HttpTransport (fetch/XHR to /s/{slug}/...). Part B adds an
 *     RtcTransport (WebRTC data channel) with the same methods, so the screens below don't change.
 *   - the screens and their state machine: code -> waiting -> send list | receive -> ended, plus "connection lost".
 *
 * Everything the PC sends (file names, PC name) goes into the page with textContent only, never as HTML.
 */
(function () {
  "use strict";

  var SLUG = (location.pathname.split("/")[2] || "");
  var CHUNK = 4 * 1024 * 1024;             // the server takes up to 4 MB (+64 KB) per PUT
  var POLL_WAITING_MS = 1500;              // while waiting for Allow
  var POLL_IDLE_MS = 3000;                 // otherwise (file list changes, the share ending)
  var RETRY_DELAYS_S = [2, 4, 8, 16, 30];  // "Connection lost. Trying again…", then every 30 s
  var DOWNLOAD_GAP_MS = 1200;              // "Download all" starts the files one after another
  var STORE_KEY = "ss-share:" + SLUG;      // {name|size|lastModified -> upload_id} to resume after a reload

  // ---- errors ------------------------------------------------------------------------------------------
  function ShareError(status, code, message, details) {
    this.status = status;            // HTTP status, 0 = no connection
    this.code = code || "";          // the backend's error.code (WRONG_CODE, SHARE_EXPIRED, ...)
    this.message = message || "";
    this.details = details || {};
    this.network = status === 0;
  }
  ShareError.prototype = Object.create(Error.prototype);

  function errorFrom(status, body) {
    var e = body && body.error ? body.error : {};
    return new ShareError(status, e.code, e.message, e.details);
  }
  function networkError() { return new ShareError(0, "NETWORK", "Connection lost"); }

  // ---- transport: Part A, plain HTTP on the same Wi-Fi --------------------------------------------------
  function HttpTransport(slug) {
    this.base = "/s/" + encodeURIComponent(slug);
  }
  HttpTransport.prototype._json = function (method, path, body) {
    var opts = { method: method, credentials: "same-origin", cache: "no-store", headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(this.base + path, opts).then(function (r) {
      if (r.status === 204) return null;
      return r.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (_) { data = null; }
        if (!r.ok) throw errorFrom(r.status, data);
        return data;
      });
    }, function () { throw networkError(); });
  };
  /** {pc_name, direction, peer_status, files?, offers?, uploads?} */
  HttpTransport.prototype.state = function () { return this._json("GET", "/state"); };
  /** {code} or {key} -> {peer_status, pc_name, direction}; sets the device cookie */
  HttpTransport.prototype.auth = function (creds) { return this._json("POST", "/auth", creds); };
  /** [{name, size_bytes, last_modified}] -> {offer_id, status} */
  HttpTransport.prototype.offer = function (files) { return this._json("POST", "/offer", { files: files }); };
  /** -> {received, size_bytes, status} */
  HttpTransport.prototype.uploadStatus = function (id) {
    return this._json("GET", "/uploads/" + encodeURIComponent(id));
  };
  /** One chunk at exactly `offset`. onProgress(bytesOfThisChunkSent). -> {received, size_bytes, status} */
  HttpTransport.prototype.putChunk = function (id, offset, buf, crc, onProgress) {
    var url = this.base + "/uploads/" + encodeURIComponent(id) + "?offset=" + offset;
    return new Promise(function (resolve, reject) {
      var x = new XMLHttpRequest();
      x.open("PUT", url);
      x.setRequestHeader("Content-Type", "application/octet-stream");
      if (crc) x.setRequestHeader("X-Chunk-CRC32", crc);
      x.timeout = 120000;
      if (x.upload && onProgress) {
        x.upload.onprogress = function (e) { if (e.lengthComputable) onProgress(e.loaded); };
      }
      x.onload = function () {
        var data = null;
        try { data = x.responseText ? JSON.parse(x.responseText) : null; } catch (_) { data = null; }
        if (x.status >= 200 && x.status < 300) resolve(data);
        else if (x.status === 0) reject(networkError());
        else reject(errorFrom(x.status, data));
      };
      x.onerror = x.ontimeout = x.onabort = function () { reject(networkError()); };
      x.send(buf);
    });
  };
  /** Check a shared file is still downloadable (no transfer is counted for this). */
  HttpTransport.prototype.checkFile = function (index) {
    return fetch(this.base + "/files/" + index, { method: "HEAD", credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        if (r.ok) return true;
        var code = r.status === 409 ? "FILE_CHANGED" : r.status === 404 ? "FILE_NOT_FOUND" : "";
        throw new ShareError(r.status, code, "");
      }, function () { throw networkError(); });
  };
  /** Let the browser download it (its own download manager resumes with Range). */
  HttpTransport.prototype.download = function (file) {
    var a = document.createElement("a");
    a.href = this.base + "/files/" + file.index;
    a.setAttribute("download", file.name);
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { a.remove(); }, 1000);
  };

  // Part B: if (location.protocol === "https:") -> new RtcTransport(slug, key). Same methods.
  var T = new HttpTransport(SLUG);

  // ---- small helpers -----------------------------------------------------------------------------------
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function show(screen) {
    var all = document.querySelectorAll(".screen");
    for (var i = 0; i < all.length; i++) all[i].hidden = all[i].id !== "s-" + screen;
    current = screen;
  }
  function setText(id, text) {
    var n = $(id);
    n.textContent = text || "";
    n.hidden = !text;
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function fmtSize(n) {
    if (n < 1024) return n + " B";
    var units = ["KB", "MB", "GB", "TB"], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
    return (n >= 100 ? n.toFixed(0) : n >= 10 ? n.toFixed(1) : n.toFixed(2)).replace(/\.0+$/, "") + " " + units[i];
  }
  function store() {
    try { return JSON.parse(localStorage.getItem(STORE_KEY) || "{}") || {}; } catch (_) { return {}; }
  }
  function storeSet(key, uploadId) {
    try {
      var s = store();
      if (uploadId) s[key] = uploadId; else delete s[key];
      localStorage.setItem(STORE_KEY, JSON.stringify(s));
    } catch (_) { /* private mode: no resume after a reload */ }
  }
  function storeClear() { try { localStorage.removeItem(STORE_KEY); } catch (_) { /* ignore */ } }

  var CRC_TABLE = (function () {
    var t = new Uint32Array(256);
    for (var n = 0; n < 256; n++) {
      var c = n;
      for (var k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
      t[n] = c >>> 0;
    }
    return t;
  })();
  /** CRC-32 as 8 hex digits (crypto.subtle isn't available on plain http://, so no SHA-256 here). */
  function crc32(bytes) {
    var c = 0xFFFFFFFF;
    for (var i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
    return ((c ^ 0xFFFFFFFF) >>> 0).toString(16).padStart(8, "0");
  }

  // ---- state ---------------------------------------------------------------------------------------------
  var current = "loading";
  var ended = false;
  var info = { pc_name: "", direction: "", peer_status: "" };
  var pollTimer = null;
  var reconnecting = null;
  var screenBeforeLost = null;

  // ---- ended screens -------------------------------------------------------------------------------------
  var ENDINGS = {
    expired: ["This link has expired", "Ask for a new share on the PC."],
    denied: ["The PC said no", "Ask the person at the PC to share again."],
    locked: ["Too many wrong codes", "This link is closed. Start a new share on the PC."],
    stopped: ["Sharing was stopped on the PC", "You can close this page."],
    used: ["This link is already in use", "It is open on another device. Ask for a new share on the PC."]
  };
  function end(kind) {
    if (ended) return;
    ended = true;
    clearTimeout(pollTimer);
    storeClear();
    var e = ENDINGS[kind] || ENDINGS.stopped;
    $("ended-title").textContent = e[0];
    $("ended-text").textContent = e[1];
    show("ended");
  }
  /** The share is over for errors like these; returns true if it ended the page. */
  function endFor(err) {
    if (err.status === 410) { end("expired"); return true; }
    if (err.status === 423) { end("locked"); return true; }
    if (err.status === 404 && (err.code === "NOT_FOUND" || err.code === "SHARE_SESSION_NOT_FOUND" || !err.code)) {
      end("stopped"); return true;
    }
    if (err.code === "SHARE_ALREADY_USED") { end("used"); return true; }
    return false;
  }

  // ---- connection lost: retry 2, 4, 8, 16, then every 30 s ---------------------------------------------
  function waitOnline() {
    if (!reconnecting) {
      reconnecting = reconnect().then(function (v) { reconnecting = null; return v; },
        function (e) { reconnecting = null; throw e; });
    }
    return reconnecting;
  }
  function reconnect() {
    if (current !== "lost") screenBeforeLost = current;
    show("lost");
    $("lost-hint").hidden = true;
    var attempt = 0;
    function tryOnce() {
      var wait = RETRY_DELAYS_S[Math.min(attempt, RETRY_DELAYS_S.length - 1)];
      attempt++;
      if (attempt > 3) $("lost-hint").hidden = false;  // about 15 s without the PC: it may have stopped sharing
      return countdown(wait).then(function () {
        return T.state().then(function (st) {
          show(screenBeforeLost || "loading");
          return st;
        }, function (err) {
          if (err.network) return tryOnce();
          if (endFor(err)) throw err;
          show(screenBeforeLost || "loading");
          return null;
        });
      });
    }
    return tryOnce();
  }
  function countdown(seconds) {
    var left = seconds;
    return new Promise(function (resolve) {
      (function tick() {
        $("lost-next").textContent = left > 0 ? "(in " + left + " s)" : "";
        if (left <= 0) return resolve();
        left--;
        setTimeout(tick, 1000);
      })();
    });
  }

  // ---- polling /state --------------------------------------------------------------------------------------
  function schedulePoll(ms) {
    clearTimeout(pollTimer);
    if (!ended) pollTimer = setTimeout(poll, ms);
  }
  function poll() {
    if (ended) return;
    T.state().then(function (st) {
      render(st);
    }, function (err) {
      if (err.network) return waitOnline().then(function (st) { if (st) render(st); else schedulePoll(POLL_IDLE_MS); },
        function () { /* ended */ });
      if (endFor(err)) return;
      if (err.code === "NOT_ALLOWED_YET") return showCode("");  // the device cookie is gone
      schedulePoll(POLL_IDLE_MS);
    });
  }

  function render(st) {
    if (ended || !st) return;
    info = st;
    if (st.pc_name) {
      $("pc-name").textContent = st.pc_name;
      $("pc-name").hidden = false;
      $("waiting-text").textContent = "Check Smart Space on " + st.pc_name + " and click Allow.";
    }
    if (st.peer_status === "denied") return end("denied");
    if (st.direction === "send") {
      if (st.peer_status !== "allowed") {
        show("waiting");
        return schedulePoll(POLL_WAITING_MS);
      }
      renderSend(st.files || []);
      show("send");
      return schedulePoll(POLL_IDLE_MS);
    }
    renderReceive(st);
    show("receive");
    schedulePoll(receive.waitingOffer ? POLL_WAITING_MS : POLL_IDLE_MS);
  }

  // ---- 1. code entry -------------------------------------------------------------------------------------------
  var digits = Array.prototype.slice.call(document.querySelectorAll("#digits input"));
  function codeValue() { return digits.map(function (d) { return d.value; }).join(""); }
  function updateSubmit() { $("code-submit").disabled = codeValue().length !== 6; }
  function fillFrom(i, text) {
    var only = (text || "").replace(/\D/g, "");
    for (var k = 0; k < only.length && i + k < 6; k++) digits[i + k].value = only[k];
    var next = Math.min(i + only.length, 5);
    digits[next].focus();
    updateSubmit();
    if (codeValue().length === 6) submitCode();
  }
  digits.forEach(function (d, i) {
    d.addEventListener("input", function () {
      $("digits").classList.remove("bad");
      var v = d.value.replace(/\D/g, "");
      if (v.length > 1) { d.value = ""; return fillFrom(i, v); }
      d.value = v;
      if (v && i < 5) digits[i + 1].focus();
      updateSubmit();
      if (codeValue().length === 6) submitCode();
    });
    d.addEventListener("keydown", function (e) {
      if (e.key === "Backspace" && !d.value && i > 0) { digits[i - 1].value = ""; digits[i - 1].focus(); updateSubmit(); }
      else if (e.key === "ArrowLeft" && i > 0) digits[i - 1].focus();
      else if (e.key === "ArrowRight" && i < 5) digits[i + 1].focus();
    });
    d.addEventListener("paste", function (e) {
      var text = (e.clipboardData || window.clipboardData).getData("text");
      e.preventDefault();
      fillFrom(i, text);
    });
    d.addEventListener("focus", function () { d.select(); });
  });
  $("code-form").addEventListener("submit", function (e) { e.preventDefault(); submitCode(); });

  var submitting = false;
  function submitCode() {
    var code = codeValue();
    if (submitting || code.length !== 6) return;
    submitting = true;
    $("code-submit").disabled = true;
    digits.forEach(function (d) { d.disabled = true; });
    T.auth({ code: code }).then(function (res) {
      submitting = false;
      afterAuth(res);
    }, function (err) {
      submitting = false;
      digits.forEach(function (d) { d.disabled = false; });
      if (err.network) return waitOnline().then(function () { showCode(""); }, function () { /* ended */ });
      if (endFor(err)) return;
      if (err.code === "WRONG_CODE") {
        var n = err.details.attempts_left;
        showCode(typeof n === "number" ? "Wrong code, " + n + (n === 1 ? " try" : " tries") + " left" : "Wrong code");
        $("digits").classList.add("bad");
        return;
      }
      showCode(err.code === "VALIDATION_ERROR" ? "Enter the 6 digits." : "Something went wrong. Try again.");
    });
  }
  function showCode(message) {
    digits.forEach(function (d) { d.value = ""; d.disabled = false; });
    updateSubmit();
    setText("code-error", message);
    show("code");
    setTimeout(function () { digits[0].focus(); }, 0);
  }
  function afterAuth(res) {
    if (res && res.pc_name) render({ pc_name: res.pc_name, direction: res.direction, peer_status: res.peer_status });
    poll();
  }

  // ---- 3. send session: download list --------------------------------------------------------------------
  var sendKey = "";
  var sendFiles = [];
  function renderSend(files) {
    var key = files.map(function (f) { return f.index + ":" + f.size_bytes; }).join(",");
    if (key === sendKey) return;
    sendKey = key;
    sendFiles = files;
    var list = $("send-list");
    list.textContent = "";
    files.forEach(function (f) {
      var li = el("li", "file");
      li.appendChild(el("span", "name", f.name));
      var meta = el("span", "meta", fmtSize(f.size_bytes));
      li.appendChild(meta);
      var btn = el("button", "btn small side", "Download");
      btn.type = "button";
      btn.addEventListener("click", function () { downloadOne(f, btn, meta); });
      li.appendChild(btn);
      list.appendChild(li);
      f._btn = btn;
      f._meta = meta;
    });
    $("send-title").textContent = files.length === 1 ? "1 file from the PC" : files.length + " files from the PC";
    $("send-empty").hidden = files.length > 0;
    $("download-all").hidden = files.length < 2;
  }
  function downloadOne(f, btn, meta) {
    setText("send-error", "");
    btn.disabled = true;
    return T.checkFile(f.index).then(function () {
      T.download(f);
      meta.textContent = fmtSize(f.size_bytes) + " · Download started";
      btn.textContent = "Again";
      btn.disabled = false;
    }, function (err) {
      btn.disabled = false;
      if (err.network) return waitOnline().catch(function () { /* ended */ });
      if (endFor(err)) return;
      if (err.code === "FILE_CHANGED") meta.textContent = "This file changed on the PC. Ask them to share it again.";
      else if (err.code === "FILE_NOT_FOUND") meta.textContent = "This file is no longer shared.";
      else if (err.status === 403) meta.textContent = "Wait until the PC allows this device.";
      else meta.textContent = "Couldn't download this file.";
      rowOf(meta).classList.add("failed");
    });
  }
  function rowOf(node) { return node.closest("li"); }
  $("download-all").addEventListener("click", function () {
    var btn = this;
    btn.disabled = true;
    var files = sendFiles.slice();
    var chain = Promise.resolve();
    files.forEach(function (f, i) {
      chain = chain.then(function () {
        if (ended) return;
        return downloadOne(f, f._btn, f._meta).then(function () { if (i < files.length - 1) return sleep(DOWNLOAD_GAP_MS); });
      });
    });
    chain.then(function () { btn.disabled = false; });
  });

  // ---- 4. receive session: pick, offer, wait for Accept, upload in chunks ------------------------------
  var receive = { items: [], waitingOffer: null, running: false };
  function itemKey(f) { return f.name + "|" + f.size + "|" + (f.lastModified || 0); }

  $("pick").addEventListener("change", function () {
    var picked = Array.prototype.slice.call(this.files || []);
    this.value = "";
    if (!picked.length) return;
    if (receive.items.length && receive.items.every(isFinished)) clearItems();
    var saved = store();
    picked.forEach(function (f) {
      var key = itemKey(f);
      if (receive.items.some(function (it) { return it.key === key && !isFinished(it); })) return;
      var it = { file: f, key: key, status: "picked", received: 0, uploadId: saved[key] || null, offerId: null };
      receive.items.push(it);
      addRow(it);
      if (it.uploadId) checkResume(it);
    });
    setText("receive-error", "");
    updateReceiveButtons();
  });
  /** After a page reload: the same file picked again continues where it stopped, or rejoins the offer that is
   *  still waiting for the PC (saved as "offer:<offer_id>:<index>"). */
  function checkResume(it) {
    var ref = /^offer:([^:]+):(\d+)$/.exec(it.uploadId || "");
    if (ref) {
      it.uploadId = null;
      return T.state().then(function (st) {
        var offer = (st.offers || []).filter(function (o) { return o.offer_id === ref[1]; })[0];
        var idx = parseInt(ref[2], 10);
        if (offer && offer.status === "waiting_approval") {
          it.status = "offered";
          it.offerId = offer.offer_id;
          it.offerIndex = idx;
          if (!receive.waitingOffer) receive.waitingOffer = { id: offer.offer_id, items: [] };
          if (receive.waitingOffer.id === offer.offer_id) receive.waitingOffer.items.push(it);
          updateRow(it, "Waiting for the PC…");
          setText("receive-status", "Waiting for the PC to accept…");
          updateReceiveButtons();
          return schedulePoll(300);
        }
        var up = offer && offer.status === "allowed"
          ? (st.uploads || []).filter(function (u) { return u.offer_id === offer.offer_id; })[idx] : null;
        if (!up) { dropResume(it); return updateReceiveButtons(); }
        it.uploadId = up.upload_id;
        storeSet(it.key, up.upload_id);
        checkResume(it);
      }, function () { dropResume(it); updateReceiveButtons(); });
    }
    T.uploadStatus(it.uploadId).then(function (s) {
      if (s && s.status !== "done" && s.status !== "failed" && s.status !== "cancelled" && s.size_bytes === it.file.size) {
        it.received = s.received || 0;
        it.status = "ready";
        updateRow(it, "Ready to continue at " + Math.floor(100 * it.received / Math.max(1, it.file.size)) + "%");
      } else {
        dropResume(it);
      }
      updateReceiveButtons();
    }, function () { dropResume(it); updateReceiveButtons(); });
  }
  function dropResume(it) {
    storeSet(it.key, null);
    it.uploadId = null;
    it.received = 0;
    if (it.status === "ready") it.status = "picked";
    updateRow(it);
  }
  function isFinished(it) { return it.status === "done" || it.status === "failed" || it.status === "denied"; }

  function addRow(it) {
    var row = el("li", "file");
    row.appendChild(el("span", "name", it.file.name));
    it.meta = el("span", "meta", fmtSize(it.file.size));
    row.appendChild(it.meta);
    it.bar = el("progress");
    it.bar.max = 1;
    it.bar.value = 0;
    it.bar.hidden = true;
    row.appendChild(it.bar);
    it.row = row;
    $("receive-list").appendChild(row);
  }
  function updateRow(it, text) {
    if (!it.row) return;
    it.row.classList.toggle("done", it.status === "done");
    it.row.classList.toggle("failed", it.status === "failed" || it.status === "denied");
    it.meta.textContent = text || fmtSize(it.file.size);
    it.bar.hidden = !(it.status === "uploading" || it.status === "queued");
    if (it.file.size > 0) {
      it.bar.max = it.file.size;
      it.bar.value = Math.min(it.received, it.file.size);
    }
  }
  function clearItems() {
    receive.items = [];
    $("receive-list").textContent = "";
    setText("receive-status", "");
    setText("receive-error", "");
    updateReceiveButtons();
  }
  $("clear-btn").addEventListener("click", function () { if (!receive.running && !receive.waitingOffer) clearItems(); });

  function updateReceiveButtons() {
    var busy = receive.running || !!receive.waitingOffer;
    var pending = receive.items.filter(function (it) { return it.status === "picked" || it.status === "ready"; });
    $("send-btn").hidden = !pending.length || busy;
    $("send-btn").textContent = pending.length > 1 ? "Send " + pending.length + " files" : "Send";
    $("clear-btn").hidden = busy || !receive.items.length;
    $("pick-label").classList.toggle("busy", busy);
    $("pick").disabled = busy;
  }

  $("send-btn").addEventListener("click", function () {
    var toOffer = receive.items.filter(function (it) { return it.status === "picked"; });
    var toResume = receive.items.filter(function (it) { return it.status === "ready"; });
    setText("receive-error", "");
    toResume.forEach(function (it) { it.status = "queued"; updateRow(it, "Waiting to send…"); });
    if (!toOffer.length) { updateReceiveButtons(); return runUploads(); }
    if (toOffer.length > 500) { setText("receive-error", "Send at most 500 files at a time."); return; }
    $("send-btn").hidden = true;
    var files = toOffer.map(function (it) {
      return { name: it.file.name, size_bytes: it.file.size, last_modified: it.file.lastModified || null };
    });
    T.offer(files).then(function (res) {
      receive.waitingOffer = { id: res.offer_id, items: toOffer };
      toOffer.forEach(function (it, i) {
        it.status = "offered";
        it.offerId = res.offer_id;
        it.offerIndex = i;
        storeSet(it.key, "offer:" + res.offer_id + ":" + i);  // a reload can pick the waiting offer up again
        updateRow(it, "Waiting for the PC…");
      });
      setText("receive-status", "Waiting for the PC to accept…");
      updateReceiveButtons();
      schedulePoll(300);
    }, function (err) {
      updateReceiveButtons();
      if (err.network) return waitOnline().catch(function () { /* ended */ });
      if (endFor(err)) return;
      if (err.code === "DISK_FULL") return setText("receive-error", "There is not enough space on the PC for these files.");
      if (err.code === "OFFER_PENDING") {
        return setText("receive-error", "Wait until the PC answers the files you already sent, then send these.");
      }
      if (err.code === "PAYLOAD_TOO_LARGE") return setText("receive-error", "Too many files at once. Send fewer files.");
      setText("receive-error", err.message || "The PC couldn't take these files.");
    });
  });

  function renderReceive(st) {
    $("receive-title").textContent = "Send files to " + (st.pc_name || "the PC");
    var w = receive.waitingOffer;
    if (!w) return updateReceiveButtons();
    var offer = (st.offers || []).filter(function (o) { return o.offer_id === w.id; })[0];
    if (!offer || offer.status === "waiting_approval") return;
    receive.waitingOffer = null;
    if (offer.status !== "allowed") {
      w.items.forEach(function (it) { it.status = "denied"; storeSet(it.key, null); updateRow(it, "Not accepted"); });
      setText("receive-status", "");
      setText("receive-error", "The PC didn't accept these files.");
      return updateReceiveButtons();
    }
    var ups = (st.uploads || []).filter(function (u) { return u.offer_id === w.id; });
    w.items.forEach(function (it, i) {
      var u = ups[typeof it.offerIndex === "number" ? it.offerIndex : i];
      if (!u) { it.status = "failed"; return updateRow(it, "The PC couldn't take this file"); }
      it.uploadId = u.upload_id;
      it.received = u.received || 0;
      it.status = "queued";
      storeSet(it.key, u.upload_id);
      updateRow(it, "Waiting to send…");
    });
    runUploads();
  }

  function runUploads() {
    if (receive.running) return;
    receive.running = true;
    setText("receive-status", "Sending… keep this page open.");
    updateReceiveButtons();
    (function next() {
      var it = receive.items.filter(function (x) { return x.status === "queued"; })[0];
      if (!it || ended) {
        receive.running = false;
        var sent = receive.items.filter(function (x) { return x.status === "done"; }).length;
        var failed = receive.items.filter(function (x) { return x.status === "failed"; }).length;
        setText("receive-status", ended ? "" : failed ? sent + " sent, " + failed + " failed" : "Sent ✓");
        updateReceiveButtons();
        return;
      }
      uploadItem(it).then(next, function () { next(); });
    })();
  }

  function uploadItem(it) {
    var size = it.file.size;
    var crcRetries = 0;
    it.status = "uploading";
    updateRow(it, progressText(it));
    function step() {
      if (ended) return Promise.reject(new ShareError(410, "ENDED"));
      var off = it.received;
      var endAt = Math.min(off + CHUNK, size);
      return it.file.slice(off, endAt).arrayBuffer().then(function (buf) {
        var crc = crc32(new Uint8Array(buf));
        return T.putChunk(it.uploadId, off, buf, crc, function (sent) {
          it.bar.value = Math.min(off + sent, size);
          it.meta.textContent = progressText(it, off + sent);
        });
      }).then(function (res) {
        it.received = res && typeof res.received === "number" ? res.received : endAt;
        if ((res && res.status === "done") || (size === 0)) return finish();
        updateRow(it, progressText(it));
        return step();
      }, function (err) {
        if (err.code === "UPLOAD_OFFSET_MISMATCH" && typeof err.details.received === "number") {
          it.received = err.details.received;    // the PC has more or fewer bytes: continue from there
          return step();
        }
        if (err.status === 422 && typeof err.details.received === "number" && crcRetries < 3) {
          crcRetries++;                         // the chunk arrived damaged: send it again
          it.received = err.details.received;
          return step();
        }
        if (err.network) {
          return waitOnline().then(function () {
            return T.uploadStatus(it.uploadId).then(function (s) {
              it.received = s.received || 0;
              if (s.status === "done") return finish();
              return step();
            });
          }).catch(function (e2) { return fail(e2); });
        }
        return fail(err);
      });
    }
    function finish() {
      it.status = "done";
      it.received = size;
      storeSet(it.key, null);
      updateRow(it, fmtSize(size) + " · Sent ✓");
    }
    function fail(err) {
      if (err.status === 404) {
        // 404 is also "unknown upload": only end the page if the share itself is gone
        return T.state().then(function () { markFailed(err); }, function (e2) {
          if (!endFor(e2)) markFailed(err);
        }).then(function () { throw err; });
      }
      if (endFor(err)) throw err;
      markFailed(err);
      throw err;
    }
    function markFailed(err) {
      it.status = "failed";
      storeSet(it.key, null);
      var why = err.code === "DISK_FULL" ? "The PC's disk is full" : err.status === 404 ? "The PC cancelled this file"
        : "Couldn't send this file";
      updateRow(it, why);
    }
    return step();
  }
  function progressText(it, bytes) {
    var b = bytes === undefined ? it.received : bytes;
    var pct = it.file.size ? Math.floor(100 * b / it.file.size) : 100;
    return fmtSize(b) + " of " + fmtSize(it.file.size) + " · " + pct + "%";
  }

  window.addEventListener("beforeunload", function (e) {
    if (receive.running && !ended) { e.preventDefault(); e.returnValue = ""; }
  });

  // ---- start ------------------------------------------------------------------------------------------------
  var m = /(?:^#|&)k=([^&]+)/.exec(location.hash || "");
  var qrKey = null;
  if (m) {
    // The QR key: never sent to the server in the URL (fragments aren't), and gone from the address bar now.
    try { qrKey = decodeURIComponent(m[1]); } catch (_) { qrKey = null; }
    try { history.replaceState(null, "", location.pathname + location.search); } catch (_) { /* ignore */ }
  }
  function start() {
    if (qrKey) {
      return T.auth({ key: qrKey }).then(function (res) { qrKey = null; afterAuth(res); }, function (err) {
        if (err.network) return waitOnline().then(function () { start(); }, function () { /* ended */ });
        qrKey = null;
        if (endFor(err)) return;
        showCode(err.code === "WRONG_CODE" ? "This QR code didn't work. Enter the code instead." : "");
      });
    }
    T.state().then(render, function (err) {
      if (err.network) return waitOnline().then(function (st) { if (st) render(st); else showCode(""); },
        function () { /* ended */ });
      if (endFor(err)) return;
      showCode("");
    });
  }
  start();
})();
