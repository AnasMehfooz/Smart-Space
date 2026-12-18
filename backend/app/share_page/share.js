/* Smart Space share page (BE-70, BE-71). Runs on the phone or other PC, in any browser.
 *
 * Two layers:
 *   - a transport, which talks to the PC. Same Wi-Fi: HttpTransport (fetch/XHR to /s/{slug}/... on the PC).
 *     Anywhere: RtcTransport (a WebRTC data channel, introduced by the connection server, which serves this page
 *     with data-anywhere on <html>). Both have the same methods, so the screens below don't change.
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

  // ---- transport: Part B, Anywhere (spec sections 13 to 15) ---------------------------------------------
  // The page comes from the connection server, which marks it with data-anywhere. It joins the room over a
  // WebSocket, answers the PC's WebRTC offer, and then everything goes over the encrypted data channel "ss":
  // first the mutual HMAC check bound to both DTLS fingerprints, then JSON control messages and binary pieces.
  // The connection server only ever sees the room messages, never the key (it is in the #fragment), file names
  // or file contents. Same methods as HttpTransport, so the screens don't change.
  var PIECE = 1024 * 1024;                  // files move in 1 MiB pieces, each with its SHA-256
  var FRAME = 16 * 1024;                    // binary frames of at most 16 KB (safe on every browser)
  var BUFFER_HIGH = 4 * 1024 * 1024;        // pause sending above this, go on at bufferedamountlow
  var BUFFER_LOW = 1024 * 1024;
  var LIST_BUDGET = 14 * 1024;              // an offer message stays well within 16 KB
  var CONNECT_TIMEOUT_MS = 25000;
  var PING_MS = 10000;                      // keep-alive; no message for SILENCE_MS counts as a drop
  var SILENCE_MS = 30000;
  var PIECE_TIMEOUT_MS = 60000;
  var UPLOAD_WINDOW = 4;                    // pieces sent and not yet acknowledged (as the PC does when sending)
  var MAX_RESENDS = 3;                      // the PC fails a piece that arrives broken more often than this
  var IDB_MAX_AGE_MS = 24 * 3600 * 1000;    // pieces of an unfinished download are kept a day (resume after reload)
  var TERMINAL = { expired: [410, "SHARE_EXPIRED"], locked: [423, "SHARE_LOCKED"], code_locked: [423, "SHARE_LOCKED"],
    closed: [404, "NOT_FOUND"], not_found: [404, "NOT_FOUND"], already_used: [409, "SHARE_ALREADY_USED"],
    denied: [403, "DENIED"] };

  var DEBUG = /(?:^\?|&)debug=1(?:&|$)/.test(location.search);
  /** ?debug=1: what the transport does, in the console (never the key, MACs or file contents). */
  function dbg() { if (DEBUG) console.log.apply(console, ["[ss]"].concat([].slice.call(arguments))); }
  function rtcError(code) {
    var t = TERMINAL[code];
    return t ? new ShareError(t[0], t[1], code) : null;
  }
  function utf8(s) { return new TextEncoder().encode(s); }
  function b64(buf) {
    var bytes = new Uint8Array(buf), s = "";
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s);
  }
  function hex(buf) {
    var bytes = new Uint8Array(buf), s = "";
    for (var i = 0; i < bytes.length; i++) s += (bytes[i] < 16 ? "0" : "") + bytes[i].toString(16);
    return s;
  }
  /** Constant-time comparison of two strings (the PC's MAC with the one we expect). */
  function sameText(a, b) {
    if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
    var diff = 0;
    for (var i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
    return diff === 0;
  }
  /** The fingerprint of an SDP, upper case with colons, read like the PC does (fingerprint() in
   *  share_anywhere.py). The authentication is bound to it, so it must be the one the browser checks the DTLS
   *  certificate against: exactly one a=fingerprint line, and it is sha-256. Otherwise null (the page then refuses
   *  the connection), because someone could have added or swapped a line the browser would use instead. */
  function fingerprintOf(sdp) {
    var found = String(sdp || "").split(/\r?\n/).map(function (l) { return l.trim(); })
      .filter(function (l) { return l.toLowerCase().indexOf("a=fingerprint:") === 0; });
    var distinct = found.filter(function (l, i) { return found.indexOf(l) === i; });
    if (distinct.length !== 1 || distinct[0].toLowerCase().indexOf("a=fingerprint:sha-256 ") !== 0) return null;
    return distinct[0].slice(distinct[0].indexOf(" ") + 1).trim().toUpperCase();
  }
  function ranges(set) {
    var out = [], list = Array.from(set).sort(function (a, b) { return a - b; });
    list.forEach(function (p) {
      var last = out[out.length - 1];
      if (last && p === last[1] + 1) last[1] = p; else out.push([p, p]);
    });
    return out;
  }
  function firstMissing(set) { var p = 0; while (set.has(p)) p++; return p; }
  function deviceLabel() {
    var ua = navigator.userAgent || "";
    if (/iPhone/.test(ua)) return "iPhone";
    if (/iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return "iPad";
    if (/Android/.test(ua)) return /Mobile/.test(ua) ? "Android phone" : "Android tablet";
    if (/Windows/.test(ua)) return "Windows PC";
    if (/Macintosh/.test(ua)) return "Mac";
    if (/Linux/.test(ua)) return "Linux PC";
    return "Browser";
  }
  function session(name) {
    return {
      get: function () { try { return sessionStorage.getItem(name); } catch (_) { return null; } },
      set: function (v) { try { if (v) sessionStorage.setItem(name, v); else sessionStorage.removeItem(name); } catch (_) { /* ignore */ } }
    };
  }

  /** Verified pieces of files being downloaded, in IndexedDB (memory if it isn't available), so a download
   *  continues after a reload. Key: "<slug>|<file>|<piece>". */
  function PieceStore(slug) {
    this.slug = slug;
    this.mem = {};
    this.db = null;
    var self = this;
    this.ready = new Promise(function (resolve) {
      try {
        var req = indexedDB.open("smartspace-share", 1);
        req.onupgradeneeded = function () { req.result.createObjectStore("pieces"); };
        req.onsuccess = function () { self.db = req.result; resolve(); self._sweep(); };
        req.onerror = req.onblocked = function () { resolve(); };
      } catch (_) { resolve(); }
    });
  }
  PieceStore.prototype._key = function (f, p) { return this.slug + "|" + f + "|" + p; };
  PieceStore.prototype._tx = function (mode, work) {
    var db = this.db;
    return new Promise(function (resolve, reject) {
      var tx = db.transaction("pieces", mode), store = tx.objectStore("pieces"), out = { value: undefined };
      work(store, out);
      tx.oncomplete = function () { resolve(out.value); };
      tx.onerror = tx.onabort = function () { reject(tx.error || new Error("idb")); };
    });
  };
  PieceStore.prototype._sweep = function () {
    var cutoff = Date.now() - IDB_MAX_AGE_MS;
    this._tx("readwrite", function (store) {
      store.openCursor().onsuccess = function (e) {
        var c = e.target.result;
        if (!c) return;
        if (!c.value || c.value.t < cutoff) c.delete();
        c.continue();
      };
    }).catch(function () { /* ignore */ });
  };
  /** The piece numbers already stored for file f. */
  PieceStore.prototype.have = function (f) {
    var self = this, prefix = this.slug + "|" + f + "|";
    return this.ready.then(function () {
      if (!self.db) {
        return new Set(Object.keys(self.mem).filter(function (k) { return k.indexOf(prefix) === 0; })
          .map(function (k) { return parseInt(k.slice(prefix.length), 10); }));
      }
      return self._tx("readonly", function (store, out) {
        store.getAllKeys(IDBKeyRange.bound(prefix, prefix + "￿")).onsuccess = function (e) {
          out.value = new Set(e.target.result.map(function (k) { return parseInt(String(k).slice(prefix.length), 10); }));
        };
      });
    });
  };
  PieceStore.prototype.put = function (f, p, blob) {
    var self = this, key = this._key(f, p);
    return this.ready.then(function () {
      if (!self.db) { self.mem[key] = blob; return; }
      return self._tx("readwrite", function (store) { store.put({ b: blob, t: Date.now() }, key); });
    });
  };
  /** All pieces of file f, in order (undefined where one is missing). */
  PieceStore.prototype.all = function (f, count) {
    var self = this;
    return this.ready.then(function () {
      if (!self.db) {
        var list = [];
        for (var p = 0; p < count; p++) list.push(self.mem[self._key(f, p)]);
        return list;
      }
      return self._tx("readonly", function (store, out) {
        out.value = new Array(count);
        for (var q = 0; q < count; q++) {
          (function (i) {
            store.get(self._key(f, i)).onsuccess = function (e) { out.value[i] = e.target.result && e.target.result.b; };
          })(q);
        }
      });
    });
  };
  /** Drop file f's pieces; with no f, every piece of this share. */
  PieceStore.prototype.drop = function (f) {
    var self = this, prefix = this.slug + "|" + (f === undefined ? "" : f + "|");
    return this.ready.then(function () {
      if (!self.db) {
        Object.keys(self.mem).forEach(function (k) { if (k.indexOf(prefix) === 0) delete self.mem[k]; });
        return;
      }
      return self._tx("readwrite", function (store) { store.delete(IDBKeyRange.bound(prefix, prefix + "￿")); });
    }).catch(function () { /* ignore */ });
  };

  function RtcTransport(slug) {
    this.slug = slug;
    this.chunk = PIECE;                     // uploadItem sends one piece per putChunk
    this.resumesDownloads = true;           // after a drop, a download continues where it stopped
    this.key = null;
    this.resume = session("ss-resume:" + slug);
    this.rejoin = session("ss-rejoin:" + slug);
    this.savedKey = session("ss-key:" + slug);
    this.relay = /(?:^\?|&)relay=1(?:&|$)/.test(location.search);
    this.info = { pc_name: "", direction: "", peer_status: "" };
    this.files = [];
    this.filesIn = [];
    this.offers = {};
    this.uploads = {};
    this.downloads = {};
    this.waiters = [];
    this.ws = null;
    this.pc = null;
    this.ch = null;
    this.ready = false;
    this.connecting = null;
    this.offline = false;                   // the last try found the PC offline (shown on "Connection lost")
    this.connType = "";
    this.dead = null;                       // a ShareError once the share is over
    this.cur = null;                        // the piece whose bytes are arriving
    this.lastRx = 0;
    this.pinger = null;
    this.onEnded = null;                    // set by the page: the share ended while connected
    this.onChange = null;                   // set by the page: something the screens show changed
    this.onConn = null;                     // set by the page: "direct" or "relay"
    this.pieces = new PieceStore(slug);
  }

  // -- connecting and authenticating ------------------------------------------------------------------------
  RtcTransport.prototype.connect = function () {
    if (this.dead) return Promise.reject(this.dead);
    if (this.ready) return Promise.resolve();
    if (!this.connecting) {
      var self = this;
      this.connecting = this._open().then(function () { self.connecting = null; }, function (e) {
        self.connecting = null;
        self._teardown();
        throw e;
      });
    }
    return this.connecting;
  };
  RtcTransport.prototype._open = function () {
    var self = this;
    if (!this.key) return Promise.reject(new ShareError(401, "NO_KEY"));
    if (!window.RTCPeerConnection || !window.crypto || !crypto.subtle) {
      return Promise.reject(new ShareError(501, "UNSUPPORTED"));
    }
    return new Promise(function (resolve, reject) {
      var done = false;
      function fail(err) { if (!done) { done = true; clearTimeout(timer); dbg("connect failed", err.code, err.message); reject(err); } }
      function ok() { if (!done) { done = true; clearTimeout(timer); resolve(); } }
      var timer = setTimeout(function () { fail(networkError()); }, CONNECT_TIMEOUT_MS);
      self._fail = fail;
      self._ok = ok;
      var base = (location.protocol === "https:" ? "wss://" : "ws://") + location.host;
      var rejoin = self.rejoin.get();
      var ws;
      try {
        ws = new WebSocket(base + "/ws/join/" + encodeURIComponent(self.slug)
          + (rejoin ? "?rejoin=" + encodeURIComponent(rejoin) : ""));
      } catch (_) { return fail(networkError()); }
      self.ws = ws;
      self.iceServers = [];
      ws.onmessage = function (e) { self._onRoom(e.data); };
      ws.onerror = function () { /* onclose follows */ };
      ws.onclose = function () {
        if (self.ws !== ws) return;
        self.ws = null;
        if (!self.ready) fail(networkError());
        // once the channel is open the room socket isn't needed any more: the PC and this page talk directly
      };
    });
  };
  RtcTransport.prototype._onRoom = function (raw) {
    var self = this, msg;
    try { msg = JSON.parse(raw); } catch (_) { return; }
    if (!msg || typeof msg !== "object") return;
    dbg("room", msg.t, msg.code || "");
    if (msg.t === "joined") {
      this.offline = false;
      if (typeof msg.rejoin === "string") this.rejoin.set(msg.rejoin);
    } else if (msg.t === "ice") {
      this.iceServers = Array.isArray(msg.iceServers) ? msg.iceServers : [];
    } else if (msg.t === "error") {
      var err = rtcError(msg.code);
      if (msg.code === "host_offline") this.offline = true;
      if (err) {
        if (this.ready) this._end(err); else this._fail(err);
      } else if (!this.ready) {
        var net = networkError();
        net.offline = msg.code === "host_offline";
        this._fail(net);  // host_offline, busy, too many joins: try again later
      }
    } else if (msg.t === "signal" && msg.data && msg.data.type === "offer" && typeof msg.data.sdp === "string") {
      this._answer(msg.data).catch(function () { self._fail(networkError()); });
    }
  };
  RtcTransport.prototype._sendRoom = function (msg) {
    if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(msg));
  };
  RtcTransport.prototype._answer = function (offer) {
    var self = this;
    if (this.pc) { try { this.pc.close(); } catch (_) { /* ignore */ } }
    var cfg = { iceServers: this.iceServers };
    if (this.relay) cfg.iceTransportPolicy = "relay";  // ?relay=1: test the TURN path
    var pc = new RTCPeerConnection(cfg);
    this.pc = pc;
    pc.onicecandidate = function (e) {
      if (e.candidate && e.candidate.candidate) self._sendRoom({ t: "signal", data: e.candidate.toJSON() });
    };
    pc.oniceconnectionstatechange = function () {
      if (self.pc === pc && (pc.iceConnectionState === "failed" || pc.iceConnectionState === "closed")) self._dropped();
    };
    pc.ondatachannel = function (e) { self._channel(e.channel); };
    return pc.setRemoteDescription(offer).then(function () {
      return pc.createAnswer();
    }).then(function (answer) {
      return pc.setLocalDescription(answer);
    }).then(function () {
      self._sendRoom({ t: "signal", data: { type: "answer", sdp: pc.localDescription.sdp } });
    });
  };
  RtcTransport.prototype._channel = function (ch) {
    var self = this;
    if (ch.label !== "ss") return;
    this.ch = ch;
    ch.binaryType = "arraybuffer";
    ch.bufferedAmountLowThreshold = BUFFER_LOW;
    ch.onmessage = function (e) { if (self.ch === ch) self._onMessage(e.data); };
    ch.onclose = function () { if (self.ch === ch) self._dropped(); };
    if (ch.readyState === "open") this._auth(); else ch.onopen = function () { self._auth(); };
  };
  RtcTransport.prototype._mac = function (who, fpPc, fpBrowser) {
    return crypto.subtle.importKey("raw", utf8(this.key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"])
      .then(function (k) {
        return crypto.subtle.sign("HMAC", k, utf8("ss-auth-v1|" + who + "|" + fpPc + "|" + fpBrowser));
      }).then(b64);
  };
  RtcTransport.prototype._auth = function () {
    var self = this, pc = this.pc, ch = this.ch;
    function stale() { return self.pc !== pc || self.ch !== ch; }  // torn down meanwhile: a newer try owns _ok/_fail
    var fpPc = fingerprintOf(pc.remoteDescription && pc.remoteDescription.sdp);
    var fpBrowser = fingerprintOf(pc.localDescription && pc.localDescription.sdp);
    dbg("channel open", !!fpPc, !!fpBrowser);
    if (!fpPc || !fpBrowser) return this._fail(new ShareError(401, "AUTH_FAIL"));  // can't bind the check: refuse
    this._mac("browser", fpPc, fpBrowser).then(function (mac) {
      if (stale()) return;
      var msg = { t: "auth", v: 1, label: deviceLabel(), mac: mac };
      var token = self.resume.get();
      if (token) msg.resume_token = token;
      self._wait(function (m) {
        return m.t === "auth_ok" || m.t === "auth_fail" || (m.t === "error" && m.f === undefined && m.u === undefined);
      }, CONNECT_TIMEOUT_MS).then(function (m) {
        if (stale()) return;
        if (m.t === "auth_fail") return self._fail(new ShareError(401, "AUTH_FAIL"));
        if (m.t === "error") {
          var err = rtcError(m.code) || networkError();
          if (m.code === "denied") self.resume.set(null);
          return self._fail(err);
        }
        return self._mac("pc", fpPc, fpBrowser).then(function (expected) {
          if (stale()) return;
          if (!sameText(expected, m.mac)) return self._fail(new ShareError(401, "AUTH_FAIL"));  // not the real PC
          if (typeof m.resume_token === "string") self.resume.set(m.resume_token);
          self.info = { pc_name: String(m.pc_name || ""), direction: m.direction === "receive" ? "receive" : "send",
            peer_status: String(m.peer_status || "") };
          self.ready = true;
          self.offline = false;
          self.lastRx = Date.now();
          self._startPing();
          self._ok();
          self._detectConn();
        });
      }, function (e) { if (!stale()) self._fail(e); });
      self._send(msg);
    }, function () { if (!stale()) self._fail(new ShareError(501, "UNSUPPORTED")); });
  };
  /** Direct or through the relay (spec section 14): read the selected candidate pair and tell the PC. */
  RtcTransport.prototype._detectConn = function () {
    var self = this, pc = this.pc;
    if (!pc || !pc.getStats) return;
    pc.getStats().then(function (stats) {
      var pair = null, byId = {};
      stats.forEach(function (r) { byId[r.id] = r; });
      stats.forEach(function (r) {
        if (r.type === "transport" && r.selectedCandidatePairId) pair = byId[r.selectedCandidatePairId];
      });
      if (!pair) stats.forEach(function (r) { if (r.type === "candidate-pair" && r.nominated && r.state === "succeeded") pair = pair || r; });
      if (!pair) return;
      var local = byId[pair.localCandidateId] || {}, remote = byId[pair.remoteCandidateId] || {};
      var type = local.candidateType === "relay" || remote.candidateType === "relay" ? "relay" : "direct";
      self.connType = type;
      self._send({ t: "conn", type: type });
      if (self.onConn) self.onConn(type);
    }).catch(function () { /* the chip just stays hidden */ });
  };
  RtcTransport.prototype._startPing = function () {
    var self = this;
    clearInterval(this.pinger);
    this.pinger = setInterval(function () {
      if (!self.ready) return;
      if (Date.now() - self.lastRx > SILENCE_MS) return self._dropped();  // the PC went quiet: reconnect
      self._send({ t: "ping" });
      self._sendRoom({ t: "ping" });  // keeps the room socket open, so "closed"/"expired" reach this page at once
    }, PING_MS);
  };
  RtcTransport.prototype._send = function (msg) {
    if (this.ch && this.ch.readyState === "open") this.ch.send(JSON.stringify(msg));
  };
  RtcTransport.prototype._teardown = function () {
    clearInterval(this.pinger);
    this.ready = false;
    this.cur = null;
    this.filesIn = [];                      // a list cut off by the drop: the PC sends it whole again
    this.pieceChain = null;                 // sends of the old channel fail below; new ones don't wait for them
    var drains = this.drains || [];
    this.drains = [];
    drains.forEach(function (go) { go(); });  // pc.close() fires no "close" on the channel: settle them here
    var ch = this.ch, pc = this.pc, ws = this.ws;
    this.ch = this.pc = this.ws = null;
    try { if (ch) ch.close(); } catch (_) { /* ignore */ }
    try { if (pc) pc.close(); } catch (_) { /* ignore */ }
    try { if (ws) ws.close(); } catch (_) { /* ignore */ }
    var waiters = this.waiters;
    this.waiters = [];
    waiters.forEach(function (w) { clearTimeout(w.timer); w.reject(networkError()); });
    var uploads = this.uploads;
    Object.keys(uploads).forEach(function (k) { uploads[k].inflight = {}; });
    var downloads = this.downloads;
    this.downloads = {};
    Object.keys(downloads).forEach(function (f) { downloads[f].reject(networkError()); });
  };
  /** The connection dropped: everything waiting fails with a network error; the page's "Connection lost"
   *  loop calls state() again, which joins the room again and resumes with the resume_token. */
  RtcTransport.prototype._dropped = function () {
    dbg("dropped", new Error().stack);
    var wasConnecting = !this.ready && this._fail;
    this._teardown();
    if (wasConnecting) this._fail(networkError());
  };
  RtcTransport.prototype._end = function (err) {
    if (this.dead) return;
    this.dead = err;
    this._teardown();
    this.forget(err.status === 410 || err.status === 404 || err.code === "DENIED");
    if (this.onEnded) this.onEnded(err);
  };
  /** The page ended: drop this tab's saved key and tokens. over: the share itself is over (stopped, expired,
   *  denied), so the downloaded pieces go too; they are shared by all tabs, and another tab may still use them
   *  when only this one was turned away (used, locked, bad link). */
  RtcTransport.prototype.forget = function (over) {
    this.resume.set(null);
    this.rejoin.set(null);
    this.savedKey.set(null);
    if (over) this.pieces.drop();
  };
  /** Resolve with the first control message match(msg) accepts; reject on timeout or a drop. */
  RtcTransport.prototype._wait = function (match, ms) {
    var self = this;
    return new Promise(function (resolve, reject) {
      var w = { match: match, resolve: resolve, reject: reject, timer: null };
      w.timer = setTimeout(function () {
        self.waiters = self.waiters.filter(function (x) { return x !== w; });
        self._dropped();  // no answer in time: treat it as a lost connection
        reject(networkError());
      }, ms);
      self.waiters.push(w);
    });
  };

  // -- incoming messages ------------------------------------------------------------------------------------
  RtcTransport.prototype._onMessage = function (data) {
    this.lastRx = Date.now();
    if (typeof data !== "string") return this._bytes(data);
    var m;
    try { m = JSON.parse(data); } catch (_) { return; }
    if (!m || typeof m !== "object") return;
    var t = m.t, self = this;
    dbg("channel", t, m.code || "");
    if (t === "status") {
      this.info.peer_status = String(m.peer_status || "");
      if (m.peer_status === "denied") return this._end(new ShareError(403, "DENIED"));
    } else if (t === "files") {
      if (Array.isArray(m.files)) this.filesIn = this.filesIn.concat(m.files);
      if (!m.more) {
        this.files = this.filesIn.filter(function (f) { return f && typeof f.f === "number"; }).map(function (f) {
          return { index: f.f, name: String(f.name || ""), size_bytes: f.size || 0, pieces: f.pieces || 0 };
        });
        this.filesIn = [];
      }
    } else if (t === "offered" && typeof m.offer === "string") {
      if (!this.offers[m.offer]) this.offers[m.offer] = { offer_id: m.offer, status: "waiting_approval" };
    } else if (t === "accepted" && typeof m.offer === "string") {
      this.offers[m.offer] = { offer_id: m.offer, status: "allowed" };
      (m.uploads || []).forEach(function (u) {
        if (!u || typeof u.u !== "string") return;
        var have = new Set();
        (u.have || []).forEach(function (r) { for (var p = r[0]; p <= r[1]; p++) have.add(p); });
        var old = self.uploads[u.u];
        self.uploads[u.u] = { upload_id: u.u, offer_id: m.offer, f: u.f, size_bytes: u.size || 0, pieces: u.pieces || 0,
          have: have, status: u.done || (old && old.status === "done") ? "done" : "uploading",
          inflight: {}, tries: {}, err: null };
      });
    } else if (t === "declined" && typeof m.offer === "string") {
      this.offers[m.offer] = { offer_id: m.offer, status: "denied" };
    } else if (t === "piece" && typeof m.f === "number") {
      this.cur = { f: m.f, p: m.p, len: m.len, sha: m.sha256, parts: [], got: 0 };
      if (!(m.len > 0)) this.cur = null;
    } else if (typeof m.u === "string" && (t === "have" || t === "bad" || t === "error")) {
      this._uploadReply(m);
    } else if (t === "file_done" && typeof m.u === "string" && this.uploads[m.u]) {
      this.uploads[m.u].status = "done";
    } else if (t === "file_done" && typeof m.f === "number" && this.downloads[m.f]) {
      this.downloads[m.f].finish();
    } else if (t === "error" && typeof m.f === "number" && this.downloads[m.f]) {
      this.downloads[m.f].reject(this._fileError(m.code));
    } else if (t === "error" && m.f === undefined && m.u === undefined && rtcError(m.code)) {
      return this._end(rtcError(m.code));
    }
    for (var i = 0; i < this.waiters.length; i++) {
      var w = this.waiters[i];
      if (w.match(m)) {
        this.waiters.splice(i, 1);
        clearTimeout(w.timer);
        w.resolve(m);
        break;
      }
    }
    if (this.onChange) this.onChange();
  };
  RtcTransport.prototype._fileError = function (code) {
    if (code === "file_changed") return new ShareError(409, "FILE_CHANGED", code);
    if (code === "file_not_found") return new ShareError(404, "FILE_NOT_FOUND", code);
    if (code === "not_allowed") return new ShareError(403, "NOT_ALLOWED_YET", code);
    return new ShareError(500, "TRANSFER_FAILED", code || "");
  };
  /** Bytes of the piece being downloaded; a complete piece is checked, stored, and acknowledged. */
  RtcTransport.prototype._bytes = function (buf) {
    var cur = this.cur;
    if (!cur) return;
    cur.parts.push(buf);
    cur.got += buf.byteLength;
    if (cur.got < cur.len) return;
    this.cur = null;
    var dl = this.downloads[cur.f];
    if (!dl || cur.got !== cur.len) return this._send({ t: "bad", f: cur.f, p: cur.p });
    dl.piece(cur);
  };

  // -- the page's methods (same as HttpTransport) -------------------------------------------------------------
  RtcTransport.prototype.state = function () {
    var self = this;
    return this.connect().then(function () {
      var uploads = Object.keys(self.uploads).map(function (k) { return self.uploads[k]; })
        .sort(function (a, b) { return a.offer_id === b.offer_id ? a.f - b.f : a.offer_id < b.offer_id ? -1 : 1; })
        .map(function (u) { return self._uploadInfo(u); });
      return { pc_name: self.info.pc_name, direction: self.info.direction, peer_status: self.info.peer_status,
        files: self.files.slice(), offers: Object.keys(self.offers).map(function (k) { return self.offers[k]; }),
        uploads: uploads };
    });
  };
  RtcTransport.prototype.auth = function (creds) {
    var self = this;
    if (creds && creds.key) { this.key = creds.key; this.savedKey.set(creds.key); }
    return this.connect().then(function () {
      return { peer_status: self.info.peer_status, pc_name: self.info.pc_name, direction: self.info.direction };
    });
  };
  RtcTransport.prototype._uploadInfo = function (u) {
    var received = u.status === "done" ? u.size_bytes : Math.min(u.size_bytes, firstMissing(u.have) * PIECE);
    return { upload_id: u.upload_id, offer_id: u.offer_id, index: u.f, received: received, size_bytes: u.size_bytes,
      status: u.status };
  };
  RtcTransport.prototype.offer = function (files) {
    var self = this;
    return this.connect().then(function () {
      var batch = [], size = 0, msgs = [];
      files.forEach(function (f) {
        var item = { name: f.name, size: f.size_bytes, last_modified: f.last_modified };
        var n = JSON.stringify(item).length + 1;
        if (batch.length && size + n > LIST_BUDGET) { msgs.push(batch); batch = []; size = 0; }
        batch.push(item);
        size += n;
      });
      msgs.push(batch);
      var answer = self._wait(function (m) {
        return m.t === "offered" || (m.t === "error" && m.f === undefined && m.u === undefined);
      }, 30000);
      msgs.forEach(function (b, i) {
        var msg = { t: "offer", files: b };
        if (i < msgs.length - 1) msg.more = true;
        self._send(msg);
      });
      return answer.then(function (m) {
        if (m.t === "offered") return { offer_id: m.offer, status: "waiting_approval" };
        var code = { disk_full: "DISK_FULL", offer_pending: "OFFER_PENDING" }[m.code] || "VALIDATION_ERROR";
        throw new ShareError(code === "DISK_FULL" ? 507 : 409, code, "");
      });
    });
  };
  /** After a reconnect the PC sends "accepted" again with what it already has; give it a moment to arrive. */
  RtcTransport.prototype._findUpload = function (id) {
    var self = this, deadline = Date.now() + 3000;
    return this.connect().then(function check() {
      if (self.uploads[id]) return self.uploads[id];
      if (Date.now() > deadline) throw new ShareError(404, "NOT_FOUND", "Unknown upload");
      return sleep(100).then(check);
    });
  };
  RtcTransport.prototype.uploadStatus = function (id) {
    var self = this;
    return this._findUpload(id).then(function (u) { return self._uploadInfo(u); });
  };
  /** Wait until the channel's buffer is low again; settles on a drop too (the caller then sees the channel gone). */
  RtcTransport.prototype._drain = function () {
    var self = this, ch = this.ch;
    if (!ch || ch.bufferedAmount <= BUFFER_HIGH) return Promise.resolve();
    return new Promise(function (resolve) {
      var done = false;
      function go() {
        if (done) return;
        done = true;
        ch.removeEventListener("bufferedamountlow", go);
        ch.removeEventListener("close", go);
        self.drains = (self.drains || []).filter(function (x) { return x !== go; });
        resolve();
      }
      ch.addEventListener("bufferedamountlow", go);
      ch.addEventListener("close", go);
      self.drains = (self.drains || []).concat([go]);
    });
  };
  /** Send one piece: SHA-256, the JSON header, then 16 KB binary frames with back-pressure. One piece at a time
   *  (a resend waits for the piece being sent), so a header is always followed by its own bytes. */
  RtcTransport.prototype._sendPiece = function (id, p, buf) {
    var self = this;
    var run = (this.pieceChain || Promise.resolve()).then(function () { return self._sendPieceNow(id, p, buf); });
    this.pieceChain = run.catch(function () { /* the next piece still goes */ });
    return run;
  };
  RtcTransport.prototype._sendPieceNow = function (id, p, buf) {
    var self = this, ch = this.ch;
    return crypto.subtle.digest("SHA-256", buf).then(function (digest) {
      if (!self.ready || self.ch !== ch) throw networkError();
      self._send({ t: "piece", u: id, p: p, len: buf.byteLength, sha256: hex(digest) });
      var sent = 0;
      function frames() {
        if (sent >= buf.byteLength) return Promise.resolve();
        return self._drain().then(function () {
          if (!self.ready || self.ch !== ch) throw networkError();
          while (sent < buf.byteLength && ch.bufferedAmount <= BUFFER_HIGH) {
            var end = Math.min(sent + FRAME, buf.byteLength);
            ch.send(buf.slice(sent, end));
            sent = end;
          }
          return frames();
        });
      }
      return frames();
    });
  };
  /** Wait until ok(u) is true, the upload failed, or the connection dropped. Gives up after ms without progress
   *  (no "have" and the send buffer not shrinking), so a slow uplink with megabytes still queued isn't a drop. */
  RtcTransport.prototype._until = function (u, ok, ms) {
    var self = this, ch = this.ch, last = Date.now(), haveN = u.have.size, buffered = ch ? ch.bufferedAmount : 0;
    return new Promise(function (resolve, reject) {
      (function check() {
        if (u.err) return reject(u.err);
        if (!self.ready || self.ch !== ch) return reject(networkError());
        if (ok(u)) return resolve();
        var now = Date.now();
        if (u.have.size !== haveN || ch.bufferedAmount < buffered) last = now;
        haveN = u.have.size;
        buffered = ch.bufferedAmount;
        if (now - last > ms) { self._dropped(); return reject(networkError()); }
        setTimeout(check, 15);
      })();
    });
  };
  /** One piece of an accepted file (offset is a multiple of PIECE). Up to UPLOAD_WINDOW pieces are in flight: this
   *  resolves once the piece is sent, the PC's "have" comes later ("bad": the piece is sent again, at most
   *  MAX_RESENDS times). The last piece waits until every piece is acknowledged and the PC said file_done. */
  RtcTransport.prototype.putChunk = function (id, offset, buf, crc, onProgress) {
    var self = this;
    if (!this.ready) return Promise.reject(networkError());
    var u = this.uploads[id];
    if (!u) return Promise.reject(new ShareError(404, "NOT_FOUND", "Unknown upload"));
    if (u.err) return Promise.reject(u.err);
    function result() {
      return u.status === "done" ? { received: u.size_bytes, size_bytes: u.size_bytes, status: "done" }
        : self._uploadInfo(u);
    }
    function untilDone() {
      return self._until(u, function (x) { return x.status === "done"; }, PIECE_TIMEOUT_MS).then(result);
    }
    if (u.size_bytes === 0 || u.status === "done") return untilDone();  // the PC finishes empty files itself
    var p = Math.floor(offset / PIECE);
    var last = offset + buf.byteLength >= u.size_bytes;
    if (u.have.has(p)) return last ? untilDone() : Promise.resolve({ received: offset + buf.byteLength,
      size_bytes: u.size_bytes, status: "uploading" });
    return this._until(u, function (x) { return Object.keys(x.inflight).length < UPLOAD_WINDOW; }, PIECE_TIMEOUT_MS)
      .then(function () {
        u.inflight[p] = buf;
        return self._sendPiece(id, p, buf);
      }).then(function () {
        if (onProgress) onProgress(buf.byteLength);
        if (last) return untilDone();
        return { received: offset + buf.byteLength, size_bytes: u.size_bytes, status: "uploading" };
      });
  };
  /** have / bad / error for an upload's pieces (the window above). */
  RtcTransport.prototype._uploadReply = function (m) {
    var u = this.uploads[m.u];
    if (!u) return;
    if (m.t === "have" && typeof m.p === "number") {
      delete u.inflight[m.p];
      u.have.add(m.p);
    } else if (m.t === "bad" && typeof m.p === "number" && u.inflight[m.p]) {
      u.tries[m.p] = (u.tries[m.p] || 0) + 1;
      if (u.tries[m.p] > MAX_RESENDS) u.err = new ShareError(500, "TRANSFER_FAILED", "bad");
      else this._sendPiece(m.u, m.p, u.inflight[m.p]).catch(function () { /* a drop: the page reconnects */ });
    } else if (m.t === "error") {
      u.err = this._uploadError(m.code);
    }
  };
  RtcTransport.prototype._uploadError = function (code) {
    if (code === "disk_full") return new ShareError(507, "DISK_FULL", code);
    if (code === "unknown_upload") return new ShareError(404, "NOT_FOUND", code);
    return new ShareError(500, "TRANSFER_FAILED", code || "");
  };
  RtcTransport.prototype.checkFile = function (index) {
    var self = this;
    return this.connect().then(function () {
      if (self.info.peer_status !== "allowed") throw new ShareError(403, "NOT_ALLOWED_YET");
      if (!self.files.some(function (f) { return f.index === index; })) throw new ShareError(404, "FILE_NOT_FOUND");
      return true;
    });
  };
  /** Download one file into IndexedDB piece by piece (asking only for the pieces it doesn't have yet), then save
   *  it with an <a download> link. onProgress(bytes). Resolves when the browser got the whole file. */
  RtcTransport.prototype.download = function (file, onProgress) {
    var self = this, f = file.index, count = file.pieces;
    if (!this.ready) return Promise.reject(networkError());
    if (this.downloads[f]) return Promise.reject(new ShareError(409, "BUSY"));
    return this.pieces.have(f).then(function (have) {
      have.forEach(function (p) { if (p >= count) have.delete(p); });
      return self._quotaOk(file.size_bytes - have.size * PIECE).then(function () { return have; });
    }).then(function (have) {
      if (!self.ready) throw networkError();
      return new Promise(function (resolve, reject) {
        var settled = false, writes = Promise.resolve();
        function bytes() { return Math.min(file.size_bytes, have.size * PIECE); }
        var dl = {
          piece: function (cur) {
            var blob = new Blob(cur.parts);
            writes = writes.then(function () {
              return blob.arrayBuffer().then(function (ab) { return crypto.subtle.digest("SHA-256", ab); });
            }).then(function (digest) {
              if (hex(digest) !== cur.sha) return self._send({ t: "bad", f: f, p: cur.p });
              return self.pieces.put(f, cur.p, blob).then(function () {
                have.add(cur.p);
                self._send({ t: "have", f: f, p: cur.p });
                if (onProgress) onProgress(bytes());
              });
            }).catch(function () { self._send({ t: "bad", f: f, p: cur.p }); });
          },
          finish: function () {
            writes.then(function () { return self.pieces.all(f, count); }).then(function (parts) {
              if (parts.some(function (b) { return !b; })) throw new ShareError(500, "TRANSFER_FAILED", "missing");
              save(new Blob(parts, { type: "application/octet-stream" }), file.name);
              self.pieces.drop(f);  // a Blob is a snapshot: the save still reads it after the records are gone
              done(null);
            }).catch(function (e) { done(e); });
          },
          reject: function (e) { done(e); }
        };
        function done(err) {
          if (settled) return;
          settled = true;
          if (self.downloads[f] === dl) delete self.downloads[f];
          if (err && err.code !== "NETWORK") self.pieces.drop(f);  // a drop keeps them: the download resumes
          if (err) reject(err); else resolve(true);
        }
        self.downloads[f] = dl;
        if (onProgress) onProgress(bytes());
        self._send({ t: "want", f: f, have: ranges(have) });
      });
    });
  };
  RtcTransport.prototype._quotaOk = function (need) {
    if (!navigator.storage || !navigator.storage.estimate || need <= 0) return Promise.resolve();
    return navigator.storage.estimate().then(function (e) {
      if (typeof e.quota === "number" && e.quota - (e.usage || 0) < need) throw new ShareError(507, "TOO_BIG");
    }, function () { /* unknown: try anyway */ });
  };
  function save(blob, name) {
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.setAttribute("download", name);
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { a.remove(); URL.revokeObjectURL(url); }, 60000);
  }

  var ANYWHERE = document.documentElement.getAttribute("data-anywhere") === "1";
  var T = ANYWHERE ? new RtcTransport(SLUG) : new HttpTransport(SLUG);
  if (DEBUG) window.ssTransport = T;  // for testing in the console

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
    used: ["Already opened somewhere else", "This link is in use on another device. Ask for a new share on the PC."],
    badlink: ["This link didn't work", "Ask the person at the PC for a new link."],
    unsupported: ["This browser can't do this", "Open the link in a current Chrome, Safari, Firefox or Edge."]
  };
  function end(kind) {
    if (ended) return;
    ended = true;
    clearTimeout(pollTimer);
    storeClear();
    if (T.forget) T.forget(kind === "stopped" || kind === "expired" || kind === "denied");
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
    if (err.code === "DENIED") { end("denied"); return true; }
    if (err.code === "AUTH_FAIL" || err.code === "NO_KEY") { end("badlink"); return true; }
    if (err.code === "UNSUPPORTED") { end("unsupported"); return true; }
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
    lostTitle();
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
          lostTitle();
          if (err.network) return tryOnce();
          if (endFor(err)) throw err;
          show(screenBeforeLost || "loading");
          return null;
        });
      });
    }
    return tryOnce();
  }
  function lostTitle() {
    var offline = ANYWHERE && T.offline;
    $("lost-title").textContent = offline ? (info.pc_name || "The PC") + " is offline" : "Connection lost";
    $("lost-where").textContent = ANYWHERE
      ? (offline ? "It may be asleep or switched off. This page connects again when it is back."
        : "Keep this page open. Check this device's internet connection.")
      : "Keep this page open. Make sure this device is on the same Wi-Fi as the PC.";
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
    rowOf(meta).classList.remove("failed");
    return T.checkFile(f.index).then(function () {
      return T.download(f, function (bytes) {  // Anywhere: the bytes come through this page
        var pct = f.size_bytes ? Math.floor(100 * bytes / f.size_bytes) : 100;
        meta.textContent = fmtSize(bytes) + " of " + fmtSize(f.size_bytes) + " · " + pct + "%";
      });
    }).then(function () {
      meta.textContent = fmtSize(f.size_bytes) + (T.resumesDownloads ? " · Downloaded ✓" : " · Download started");
      btn.textContent = "Again";
      btn.disabled = false;
    }, function (err) {
      btn.disabled = false;
      if (err.network) {
        return waitOnline().then(function () {
          if (T.resumesDownloads && !ended) return downloadOne(f, btn, meta);  // continues with the pieces it has
        }, function () { /* ended */ });
      }
      if (endFor(err)) return;
      if (err.code === "FILE_CHANGED") meta.textContent = "This file changed on the PC. Ask them to share it again.";
      else if (err.code === "FILE_NOT_FOUND") meta.textContent = "This file is no longer shared.";
      else if (err.code === "TOO_BIG") meta.textContent = "This file is too big for this browser's storage.";
      else if (err.code === "BUSY") { meta.textContent = fmtSize(f.size_bytes) + " · Already downloading"; return; }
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
  /** The upload for the file at position idx of an offer. Anywhere names each upload's index (failed ones are
   *  left out of its list); on the same Wi-Fi every upload of the offer is listed, in order. */
  function uploadAt(ups, idx) {
    if (ups.some(function (u) { return typeof u.index === "number"; })) {
      return ups.filter(function (u) { return u.index === idx; })[0];
    }
    return ups[idx];
  }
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
          ? uploadAt((st.uploads || []).filter(function (u) { return u.offer_id === offer.offer_id; }), idx) : null;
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
      var u = uploadAt(ups, typeof it.offerIndex === "number" ? it.offerIndex : i);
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
      var endAt = Math.min(off + (T.chunk || CHUNK), size);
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
  if (ANYWHERE) {
    qrKey = qrKey || T.savedKey.get();  // after a reload: the same tab keeps the key (sessionStorage only)
    T.onEnded = function (err) { if (!endFor(err)) end("stopped"); };
    var quick = null;
    T.onChange = function () {  // the PC pushes changes: show them now instead of at the next poll
      if (quick || ended) return;
      quick = setTimeout(function () { quick = null; if (!ended && current !== "lost") poll(); }, 150);
    };
    T.onConn = function (type) {
      var chip = $("conn-chip");
      chip.textContent = type === "relay" ? "Connected through a relay · slower, still encrypted"
        : "Connected directly · encrypted";
      chip.classList.toggle("relay", type === "relay");
      chip.hidden = false;
    };
  }
  function start() {
    if (ANYWHERE && !qrKey) return end("badlink");  // the key is only in the link; there is no code to type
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
