/* Smart Space share page, encrypted mode (BE-71, M14): the other device talks to the PC over a WebRTC data channel.
 *
 * The page is served over HTTPS by the PC's own connection server, made reachable through a Cloudflare tunnel. The
 * connection server only introduces the two devices (WebSocket signaling); the files go device to device over the
 * data channel, which is always encrypted (DTLS). The secret key is in the link fragment (#k=...), which browsers
 * never send to any server. Both sides prove they know it inside the encrypted channel, bound to the DTLS
 * fingerprints each side really sees (spec section 13), so nobody in the middle can read or change anything.
 *
 * Protocol (spec section 14): 1 MiB pieces, each with its SHA-256, sent as a JSON header plus binary frames of at
 * most 16 KB. Downloads keep verified pieces in IndexedDB, so a reload or a dropped connection continues where it
 * stopped. Uploads read one piece at a time from the picked file.
 *
 * Everything the PC sends (file names, PC name) goes into the page with textContent only, never as HTML.
 * Nothing is logged: no key, token, name or byte leaves this page except over the encrypted channel.
 */
(function () {
  "use strict";

  var SLUG = location.pathname.split("/")[2] || "";
  var PIECE = 1024 * 1024;
  var FRAME = 16 * 1024;
  var BUFFER_HIGH = 4 * 1024 * 1024;
  var BUFFER_LOW = 1024 * 1024;
  var WINDOW = 4;                         // pieces in flight per upload
  var PING_MS = 10000;                    // {"t":"ping"} on the channel
  var SILENCE_MS = 30000;                 // nothing from the PC this long: the connection is gone
  var WS_PING_MS = 20000;                 // the connection server closes sockets idle for 60 s
  var SETUP_MS = 30000;                   // joined, but no open channel after this long: try again
  var RETRY_DELAYS_S = [2, 4, 8, 16, 30];
  var DISCONNECTED_MS = 5000;             // "disconnected" this long (e.g. the phone changed networks): reconnect
  var LIST_BUDGET = 14 * 1024;            // a control message stays well within 16 KB
  var STORE = "ss-rtc:" + SLUG;           // sessionStorage: key, rejoin and resume tokens (this tab only)
  var UPLOADS = "ss-rtc-up:" + SLUG;      // localStorage: upload id -> "name|size|lastModified" (resume after reload)
  var FORCE_RELAY = /(?:^\?|&)relay=1(?:&|$)/.test(location.search);

  // ---- tiny helpers ---------------------------------------------------------------------------------------------
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  var current = "loading";
  function show(screen) {
    var all = document.querySelectorAll(".screen");
    for (var i = 0; i < all.length; i++) all[i].hidden = all[i].id !== "s-" + screen;
    current = screen;
  }
  function setText(id, text) {
    var n = $(id);
    if (!n) return;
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
  function pieceCount(size) { return Math.ceil(size / PIECE); }
  function pieceLen(size, p) { return Math.min(PIECE, size - p * PIECE); }
  function toRanges(list) {
    var sorted = list.slice().sort(function (a, b) { return a - b; });
    var out = [];
    sorted.forEach(function (p) {
      var last = out[out.length - 1];
      if (last && p === last[1] + 1) last[1] = p;
      else if (!last || p > last[1]) out.push([p, p]);
    });
    return out;
  }
  function fromRanges(ranges) {
    var set = {};
    (ranges || []).forEach(function (r) { for (var p = r[0]; p <= r[1]; p++) set[p] = true; });
    return set;
  }
  function hex(buf) {
    var b = new Uint8Array(buf), s = "";
    for (var i = 0; i < b.length; i++) s += (b[i] < 16 ? "0" : "") + b[i].toString(16);
    return s;
  }
  function b64(buf) {
    var b = new Uint8Array(buf), s = "";
    for (var i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
    return btoa(s);
  }
  // Browsers give crypto.subtle only to https pages. A Same Wi-Fi link is the PC's own address over plain http
  // (http://192.168.x.y:port), so there the page uses this SHA-256 and HMAC (FIPS 180-4, RFC 2104) instead. The data
  // channel is DTLS-encrypted either way; these only check the key and the pieces.
  var SUBTLE = !!(window.crypto && crypto.subtle && window.isSecureContext !== false);
  var K256 = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
  /** SHA-256 of a Uint8Array, as a Uint8Array(32). */
  function sha256Bytes(msg) {
    var n = msg.length, total = ((n + 9 + 63) >> 6) << 6;
    var m = new Uint8Array(total);
    m.set(msg);
    m[n] = 0x80;
    var bits = n * 8, dv = new DataView(m.buffer);
    dv.setUint32(total - 8, Math.floor(bits / 0x100000000));
    dv.setUint32(total - 4, bits >>> 0);
    var h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
    var w = new Uint32Array(64);
    for (var off = 0; off < total; off += 64) {
      var i;
      for (i = 0; i < 16; i++) w[i] = dv.getUint32(off + i * 4);
      for (i = 16; i < 64; i++) {
        var x = w[i - 15], y = w[i - 2];
        var s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
        var s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
      }
      var a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
      for (i = 0; i < 64; i++) {
        var S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        var t1 = (k + S1 + ((e & f) ^ (~e & g)) + K256[i] + w[i]) | 0;
        var S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        var t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
        k = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
      }
      h[0] = (h[0] + a) | 0; h[1] = (h[1] + b) | 0; h[2] = (h[2] + c) | 0; h[3] = (h[3] + d) | 0;
      h[4] = (h[4] + e) | 0; h[5] = (h[5] + f) | 0; h[6] = (h[6] + g) | 0; h[7] = (h[7] + k) | 0;
    }
    var out = new Uint8Array(32), odv = new DataView(out.buffer);
    for (var j = 0; j < 8; j++) odv.setUint32(j * 4, h[j]);
    return out;
  }
  /** HMAC-SHA-256 (RFC 2104) of two Uint8Arrays. */
  function hmacBytes(key, msg) {
    if (key.length > 64) key = sha256Bytes(key);
    var ipad = new Uint8Array(64 + msg.length), opad = new Uint8Array(64 + 32);
    for (var i = 0; i < 64; i++) {
      var kb = i < key.length ? key[i] : 0;
      ipad[i] = kb ^ 0x36;
      opad[i] = kb ^ 0x5c;
    }
    ipad.set(msg, 64);
    opad.set(sha256Bytes(ipad), 64);
    return sha256Bytes(opad);
  }
  function sha256(buf) {
    if (SUBTLE) return crypto.subtle.digest("SHA-256", buf).then(hex);
    return Promise.resolve(hex(sha256Bytes(new Uint8Array(buf)).buffer));
  }
  /** Constant-time comparison of two strings. */
  function sameText(a, b) {
    if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
    var d = 0;
    for (var i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
    return d === 0;
  }
  /** Every a=fingerprint line as one canonical text: "<algorithm> <VALUE>", sorted, joined by "," (the PC does the
   *  same, see share_anywhere.fingerprint). All lines, so nobody can slip in a fingerprint of their own. */
  function fingerprint(sdp) {
    var lines = (sdp || "").split(/\r?\n/), seen = {}, out = [];
    for (var i = 0; i < lines.length; i++) {
      var l = lines[i].trim();
      if (l.toLowerCase().indexOf("a=fingerprint:") !== 0) continue;
      var parts = l.slice(l.indexOf(":") + 1).trim().split(/\s+/);
      if (parts.length !== 2) continue;
      var v = parts[0].toLowerCase() + " " + parts[1].toUpperCase();
      if (!seen[v]) { seen[v] = true; out.push(v); }
    }
    out.sort();
    return out.length ? out.join(",") : null;
  }
  function mac(key, who, fpPc, fpBrowser) {
    var enc = new TextEncoder();
    if (!SUBTLE) {
      return Promise.resolve(b64(hmacBytes(enc.encode(key), enc.encode("ss-auth-v1|" + who + "|" + fpPc + "|" + fpBrowser)).buffer));
    }
    return crypto.subtle.importKey("raw", enc.encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"])
      .then(function (k) { return crypto.subtle.sign("HMAC", k, enc.encode("ss-auth-v1|" + who + "|" + fpPc + "|" + fpBrowser)); })
      .then(b64);
  }
  function deviceLabel() {
    var ua = navigator.userAgent || "";
    var m = /\(Linux; Android [^;]*; ([^;)]+)/.exec(ua);
    if (m && m[1] && !/^K$/.test(m[1])) return m[1].trim().slice(0, 40);
    if (/iPhone/.test(ua)) return "iPhone";
    if (/iPad/.test(ua)) return "iPad";
    if (/Android/.test(ua)) return "Android phone";
    if (/Windows/.test(ua)) return "Windows PC";
    if (/Macintosh/.test(ua)) return "Mac";
    if (/Linux/.test(ua)) return "Linux PC";
    return "Browser";
  }

  // ---- this tab's secrets (sessionStorage: gone when the tab closes) -----------------------------------------
  function loadState() {
    try { return JSON.parse(sessionStorage.getItem(STORE) || "{}") || {}; } catch (_) { return {}; }
  }
  var saved = loadState();
  function saveState() {
    try { sessionStorage.setItem(STORE, JSON.stringify(saved)); } catch (_) { /* private mode: no resume */ }
  }
  function forgetState() {
    try { sessionStorage.removeItem(STORE); localStorage.removeItem(UPLOADS); } catch (_) { /* ignore */ }
  }
  function uploadMap() {
    try { return JSON.parse(localStorage.getItem(UPLOADS) || "{}") || {}; } catch (_) { return {}; }
  }
  function uploadMapSet(u, key) {
    try {
      var m = uploadMap();
      if (key) m[u] = key; else delete m[u];
      localStorage.setItem(UPLOADS, JSON.stringify(m));
    } catch (_) { /* ignore */ }
  }

  // The key: from the fragment (then removed from the address bar), else from this tab after a reload.
  (function () {
    var m = /(?:^#|&)k=([^&]+)/.exec(location.hash || "");
    if (m) {
      try { saved.key = decodeURIComponent(m[1]); } catch (_) { /* keep the old one */ }
      saveState();
      try { history.replaceState(null, "", location.pathname + location.search); } catch (_) { /* ignore */ }
    }
  })();

  // ---- IndexedDB: verified download pieces, so a reload or a drop continues -----------------------------------
  var memPieces = {};  // fallback when IndexedDB isn't available (private windows): resume only without a reload
  var dbp = new Promise(function (resolve) {
    try {
      var req = indexedDB.open("smartspace-share", 1);
      req.onupgradeneeded = function () { req.result.createObjectStore("pieces"); };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = req.onblocked = function () { resolve(null); };
    } catch (_) { resolve(null); }
  });
  function pkey(f, p) { return SLUG + "|" + f + "|" + p; }
  function tx(mode, fn) {
    return dbp.then(function (db) {
      if (!db) {
        var o = fn(null);
        return o && o.result !== undefined ? o.result : o;
      }
      return new Promise(function (resolve, reject) {
        var t = db.transaction("pieces", mode);
        var out = fn(t.objectStore("pieces"));
        t.oncomplete = function () { resolve(out && out.result !== undefined ? out.result : out); };
        t.onerror = t.onabort = function () { reject(t.error || new Error("storage")); };
      });
    });
  }
  function putPiece(f, p, blob) {
    return tx("readwrite", function (s) {
      if (!s) { memPieces[pkey(f, p)] = blob; return null; }
      s.put(blob, pkey(f, p));
      return null;
    });
  }
  function getPiece(f, p) {
    return tx("readonly", function (s) {
      if (!s) return { result: memPieces[pkey(f, p)] };
      return s.get(pkey(f, p));
    });
  }
  function havePieces(f, pieces) {
    return tx("readonly", function (s) {
      if (!s) return { result: Object.keys(memPieces) };
      return s.getAllKeys();
    }).then(function (keys) {
      var prefix = SLUG + "|" + f + "|", out = [];
      (keys || []).forEach(function (k) {
        if (typeof k === "string" && k.indexOf(prefix) === 0) {
          var p = parseInt(k.slice(prefix.length), 10);
          if (p >= 0 && p < pieces) out.push(p);
        }
      });
      return out;
    }, function () { return []; });
  }
  function dropPieces(f) {
    return tx("readwrite", function (s) {
      var prefix = SLUG + "|" + (f === undefined ? "" : f + "|");
      if (!s) {
        Object.keys(memPieces).forEach(function (k) { if (k.indexOf(prefix) === 0) delete memPieces[k]; });
        return null;
      }
      var lo = prefix, hi = prefix + "￿";
      s.delete(IDBKeyRange.bound(lo, hi));
      return null;
    }).catch(function () { /* ignore */ });
  }

  // ---- ended screens -----------------------------------------------------------------------------------------
  var ended = false;
  var ENDINGS = {
    expired: ["This link has expired", "Ask for a new link on the PC."],
    stopped: ["Sharing was stopped on the PC", "You can close this page."],
    denied: ["The PC said no", "Ask the person at the PC to share again."],
    used: ["Already opened somewhere else", "This link works on one device only. Ask for a new link on the PC."],
    badkey: ["This link isn't complete", "Open the full link you were sent, or ask for a new one."],
    unsafe: ["The connection couldn't be verified", "For your safety nothing was sent. Ask for a new link on the PC."],
    locked: ["This link is closed", "Too many tries. Start a new share on the PC."],
    busy: ["Too many tries", "Wait a bit, then open the link again."],
    unsupported: ["This browser can't do this", "Open the link in a current Chrome, Edge, Firefox or Safari."]
  };
  function end(kind) {
    if (ended) return;
    ended = true;
    teardown();
    clearInterval(pingTimer);
    if (kind !== "busy") { forgetState(); dropPieces(); }
    var e = ENDINGS[kind] || ENDINGS.stopped;
    $("ended-title").textContent = e[0];
    $("ended-text").textContent = e[1];
    $("conn").hidden = true;
    show("ended");
  }

  // ---- the connection: signaling socket + peer connection + data channel --------------------------------------
  var ws = null, pc = null, ch = null, iceServers = [];
  var offerSdp = null;          // the PC's offer exactly as received (browsers re-write remoteDescription)
  var ready = false;            // authenticated on the current channel
  var lastRx = 0;
  var pingTimer = null;
  var wsPinger = null;
  var setupTimer = null;
  var generation = 0;           // bumps on every (re)connect; late events from an old connection are ignored
  var reconnecting = false;
  var attempts = 0;
  var info = { pc_name: "", direction: "", peer_status: "" };

  function teardown() {
    ready = false;
    piece = null;
    authWait = null;
    clearTimeout(setupTimer);
    clearInterval(wsPinger);
    var w = ws, p = pc;
    ws = pc = ch = null;
    try { if (w) w.close(); } catch (_) { /* ignore */ }
    try { if (p) p.close(); } catch (_) { /* ignore */ }
  }

  function connect() {
    if (ended) return;
    var gen = ++generation;
    teardown();
    var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws/join/" + encodeURIComponent(SLUG)
      + (saved.rejoin ? "?rejoin=" + encodeURIComponent(saved.rejoin) : "");
    var sock;
    try { sock = new WebSocket(url); } catch (_) { return dropped(gen); }
    ws = sock;
    sock.onopen = function () {
      wsPinger = setInterval(function () { wsSend(sock, { t: "ping" }); }, WS_PING_MS);
    };
    sock.onmessage = function (ev) {
      if (gen !== generation) return;
      var msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }
      if (!msg || typeof msg !== "object") return;
      onSignal(gen, sock, msg);
    };
    sock.onclose = function () {
      // A connected data channel lives on without the signaling socket; before that, the attempt is over.
      if (gen === generation && !ready && !ended) dropped(gen);
    };
    setupTimer = setTimeout(function () { if (gen === generation && !ready) dropped(gen); }, SETUP_MS);
  }
  function wsSend(sock, msg) {
    try { if (sock && sock.readyState === 1) sock.send(JSON.stringify(msg)); } catch (_) { /* ignore */ }
  }

  function onSignal(gen, sock, msg) {
    if (msg.t === "joined") {
      if (typeof msg.rejoin === "string") { saved.rejoin = msg.rejoin; saveState(); }
    } else if (msg.t === "ice") {
      iceServers = Array.isArray(msg.iceServers) ? msg.iceServers : [];
    } else if (msg.t === "signal" && msg.data && msg.data.type === "offer" && typeof msg.data.sdp === "string") {
      answer(gen, sock, msg.data.sdp);
    } else if (msg.t === "error") {
      var code = msg.code;
      if (code === "already_used") return end("used");
      if (code === "expired") return end("expired");
      if (code === "closed" || code === "not_found") return end("stopped");
      if (code === "busy") return end("busy");
      if (code === "host_offline") return offline(gen);
    }
  }

  function answer(gen, sock, sdp) {
    if (pc) { try { pc.close(); } catch (_) { /* ignore */ } }
    var conf = { iceServers: iceServers };
    if (FORCE_RELAY) conf.iceTransportPolicy = "relay";
    var peer;
    try { peer = new RTCPeerConnection(conf); } catch (_) { return end("unsupported"); }
    pc = peer;
    offerSdp = sdp;
    peer.onicecandidate = function (e) {
      if (gen !== generation || !e.candidate) return;
      wsSend(sock, { t: "signal", data: { candidate: e.candidate.candidate, sdpMid: e.candidate.sdpMid,
        sdpMLineIndex: e.candidate.sdpMLineIndex } });
    };
    peer.ondatachannel = function (e) {
      if (gen !== generation) return;
      ch = e.channel;
      ch.binaryType = "arraybuffer";
      ch.bufferedAmountLowThreshold = BUFFER_LOW;
      ch.onmessage = function (ev) { if (gen === generation) incoming(ev.data); };
      ch.onopen = function () { if (gen === generation) authenticate(gen); };
      ch.onclose = function () { if (gen === generation) dropped(gen); };
      if (ch.readyState === "open") authenticate(gen);
    };
    var lostTimer = null;
    peer.onconnectionstatechange = function () {
      if (gen !== generation) return;
      var st = peer.connectionState;
      clearTimeout(lostTimer);
      if (st === "failed") dropped(gen);
      // A new network never brings the old path back: don't wait 30 s of silence for it.
      else if (st === "disconnected") lostTimer = setTimeout(function () { dropped(gen); }, DISCONNECTED_MS);
    };
    peer.setRemoteDescription({ type: "offer", sdp: sdp })
      .then(function () { return peer.createAnswer(); })
      .then(function (a) { return peer.setLocalDescription(a); })
      .then(function () {
        if (gen !== generation) return;
        wsSend(sock, { t: "signal", data: { type: "answer", sdp: peer.localDescription.sdp } });
      })
      .catch(function () { if (gen === generation) dropped(gen); });
  }

  function chSend(msg) {
    if (ch && ch.readyState === "open") ch.send(typeof msg === "string" ? msg : JSON.stringify(msg));
  }

  function authenticate(gen) {
    if (!saved.key) return end("badkey");
    var fpPc = fingerprint(offerSdp);
    var fpMe = fingerprint(pc && pc.localDescription && pc.localDescription.sdp);
    if (!fpPc || !fpMe) return dropped(gen);
    mac(saved.key, "browser", fpPc, fpMe).then(function (m) {
      if (gen !== generation) return;
      var msg = { t: "auth", v: 1, label: deviceLabel(), mac: m };
      if (saved.resume) msg.resume_token = saved.resume;
      authWait = { gen: gen, fpPc: fpPc, fpMe: fpMe };
      lastRx = Date.now();
      chSend(msg);
    });
  }
  var authWait = null;

  function onAuthReply(msg) {
    var w = authWait;
    authWait = null;
    if (!w || w.gen !== generation) return Promise.resolve();
    if (msg.t === "auth_fail") { saved.resume = null; saveState(); return Promise.resolve(end("badkey")); }
    if (msg.t === "error") {
      if (msg.code === "already_used") return Promise.resolve(end("used"));
      if (msg.code === "denied") return Promise.resolve(end("denied"));
      if (msg.code === "expired") return Promise.resolve(end("expired"));
      return Promise.resolve(end("stopped"));
    }
    if (msg.t !== "auth_ok") return Promise.resolve(dropped(w.gen));
    return mac(saved.key, "pc", w.fpPc, w.fpMe).then(function (expected) {
      if (!sameText(expected, msg.mac)) return end("unsafe");  // not the real PC: stop before anything moves
      if (w.gen !== generation) return;
      ready = true;
      attempts = 0;
      backFromLost();
      clearTimeout(setupTimer);
      saved.resume = typeof msg.resume_token === "string" ? msg.resume_token : saved.resume;
      saveState();
      info.pc_name = typeof msg.pc_name === "string" ? msg.pc_name : "the PC";
      info.direction = msg.direction === "receive" ? "receive" : "send";
      $("pc-name").textContent = info.pc_name;
      $("pc-name").hidden = false;
      $("waiting-text").textContent = "Check Smart Space on " + info.pc_name + " and click Allow.";
      reportConnection(w.gen);
      setStatus(msg.peer_status);
      if (info.direction === "send") resumeDownloads();
    });
  }

  function reportConnection(gen) {
    if (!pc || !pc.getStats) return;
    setTimeout(function () {
      if (gen !== generation || !pc) return;
      pc.getStats().then(function (stats) {
        var pairId = null, pairs = {}, cands = {};
        stats.forEach(function (s) {
          if (s.type === "transport" && s.selectedCandidatePairId) pairId = s.selectedCandidatePairId;
          if (s.type === "candidate-pair") pairs[s.id] = s;
          if (s.type === "local-candidate" || s.type === "remote-candidate") cands[s.id] = s;
        });
        var pair = pairId ? pairs[pairId] : null;
        if (!pair) {
          Object.keys(pairs).forEach(function (id) {
            var p = pairs[id];
            if (!pair && p.state === "succeeded" && (p.nominated || p.selected)) pair = p;
          });
        }
        if (!pair) return;
        var l = cands[pair.localCandidateId] || {}, r = cands[pair.remoteCandidateId] || {};
        var relay = l.candidateType === "relay" || r.candidateType === "relay";
        chSend({ t: "conn", type: relay ? "relay" : "direct" });
        var chip = $("conn");
        chip.textContent = relay ? "Through a relay · encrypted" : "Connected directly · encrypted";
        chip.hidden = false;
      }).catch(function () { /* no stats: no chip */ });
    }, 500);
  }

  function setStatus(status) {
    info.peer_status = status;
    if (status === "denied") return end("denied");
    // receive: the device picks files at once; accepting them on the PC also lets the device in (one approval)
    if (status !== "allowed" && info.direction === "send") { show("waiting"); return; }
    if (info.direction === "send") show("send");
    else { $("receive-title").textContent = "Send files to " + (info.pc_name || "the PC"); show("receive"); }
  }

  // ---- drops and reconnects: 2, 4, 8, 16, then every 30 s ----------------------------------------------------
  function dropped(gen) {
    if (ended || gen !== generation || reconnecting) return;
    reconnecting = true;
    var wasReady = ready;
    teardown();
    flights.forEach(function (fl) { fl.reset(); });
    if (wasReady || current !== "loading") showLost();
    var wait = RETRY_DELAYS_S[Math.min(attempts, RETRY_DELAYS_S.length - 1)];
    attempts++;
    if (attempts > 3) $("lost-hint").hidden = false;
    countdown(wait).then(function () {
      reconnecting = false;
      if (!ended) connect();
    });
  }
  var screenBeforeLost = null;
  function showLost() {
    if (current !== "lost") screenBeforeLost = current;
    $("lost-where").textContent = "Keep this page open and the internet on.";
    show("lost");
  }
  function offline(gen) {
    // The PC isn't connected right now (asleep, or the app is closed). Keep trying.
    $("lost-title").textContent = (info.pc_name || "The PC") + " is offline";
    showLost();
    dropped(gen);
  }
  var skipWait = null;
  function countdown(seconds) {
    var left = seconds;
    return new Promise(function (resolve) {
      var timer = null;
      skipWait = function () { left = 0; clearTimeout(timer); tick(); };
      function tick() {
        var n = $("lost-next");
        if (n) n.textContent = left > 0 ? "(in " + left + " s)" : "";
        if (left <= 0) { skipWait = null; return resolve(); }
        left--;
        timer = setTimeout(tick, 1000);
      }
      tick();
    });
  }
  // Back online (often on another network): try now instead of after the back-off, and rebuild a connection
  // that still looks alive but runs over the network that is gone.
  window.addEventListener("online", function () {
    if (ended) return;
    if (skipWait) skipWait();
    else if (ready) dropped(generation);
  });
  function backFromLost() {
    $("lost-title").textContent = "Connection lost";
    $("lost-hint").hidden = true;
  }

  // keep-alive on the channel; silence means the connection is gone
  pingTimer = setInterval(function () {
    if (!ready || !ch) return;
    if (Date.now() - lastRx > SILENCE_MS) return dropped(generation);
    chSend({ t: "ping" });
  }, PING_MS);

  // ---- incoming messages, in order (hashing and storage are async) -------------------------------------------
  var inbox = Promise.resolve();
  var piece = null;      // the piece being received: {f, p, len, sha256, parts: [], got}
  function incoming(data) {
    lastRx = Date.now();
    if (typeof data !== "string") {
      // file bytes: collect them synchronously, hand the whole piece to the queue
      if (!piece) return;
      var buf = data instanceof ArrayBuffer ? data : null;
      if (!buf) return;
      piece.parts.push(buf);
      piece.got += buf.byteLength;
      if (piece.got >= piece.len) {
        var done = piece;
        piece = null;
        inbox = inbox.then(function () { return finishPiece(done); }).catch(function () { /* keep going */ });
      }
      return;
    }
    var msg;
    try { msg = JSON.parse(data); } catch (_) { return; }
    if (!msg || typeof msg !== "object") return;
    if (msg.t === "piece" && typeof msg.f === "number") {
      piece = { f: msg.f, p: msg.p, len: msg.len, sha256: msg.sha256, parts: [], got: 0 };
      if (!(msg.len > 0)) piece = null;
      return;
    }
    inbox = inbox.then(function () { return control(msg); }).catch(function () { /* keep going */ });
  }

  function control(msg) {
    if (authWait) return onAuthReply(msg);
    if (!ready) return;
    if (current === "lost") { backFromLost(); show(screenBeforeLost || "waiting"); }
    switch (msg.t) {
      case "pong": return;
      case "status": return setStatus(msg.peer_status);
      case "files": return onFiles(msg);
      case "file_done":
        if (typeof msg.f === "number") return onFileDone(msg.f);
        if (typeof msg.u === "string") return onUploadDone(msg.u);
        return;
      case "error":
        if (typeof msg.f === "number") return onFileError(msg.f, msg.code);
        if (typeof msg.u === "string") return onUploadError(msg.u, msg.code);
        return onOfferError(msg.code);
      case "offered": return onOffered(msg.offer);
      case "accepted": return onAccepted(msg);
      case "declined": return onDeclined(msg.offer);
      case "have": case "bad":
        if (typeof msg.u === "string") return onUploadAck(msg);
        return;
    }
  }

  // ---- receiving files from the PC (send sessions) -----------------------------------------------------------
  var files = {};         // f -> {f, name, size, pieces, row, meta, bar, btn, status, have: {}}
  var filesParts = [];
  var active = null;      // f being downloaded
  var queue = [];         // f waiting for their turn

  function onFiles(msg) {
    filesParts = filesParts.concat(Array.isArray(msg.files) ? msg.files : []);
    if (msg.more === true) return;
    var list = filesParts;
    filesParts = [];
    var seen = {};
    list.forEach(function (x) {
      if (!x || typeof x.f !== "number" || typeof x.name !== "string" || typeof x.size !== "number") return;
      seen[x.f] = true;
      if (!files[x.f]) files[x.f] = { f: x.f, name: x.name, size: x.size, pieces: x.pieces, status: "ready" };
    });
    Object.keys(files).forEach(function (k) {
      var it = files[k];
      if (!seen[it.f] && it.status !== "done") { it.status = "gone"; }
    });
    renderFiles();
    if (current !== "send") show("send");
  }

  function renderFiles() {
    var list = $("send-list");
    list.textContent = "";
    var all = Object.keys(files).map(function (k) { return files[k]; }).filter(function (x) { return x.status !== "gone"; });
    all.sort(function (a, b) { return a.f - b.f; });
    all.forEach(function (it) {
      var li = el("li", "file");
      li.appendChild(el("span", "name", it.name));
      it.meta = el("span", "meta", fmtSize(it.size));
      li.appendChild(it.meta);
      it.btn = el("button", "btn small side", "Download");
      it.btn.type = "button";
      it.btn.addEventListener("click", function () { startDownload(it.f); });
      li.appendChild(it.btn);
      it.bar = el("progress");
      it.bar.max = Math.max(1, it.pieces);
      it.bar.value = 0;
      it.bar.hidden = true;
      li.appendChild(it.bar);
      it.row = li;
      list.appendChild(li);
      paintFile(it, it.status === "downloading" || it.status === "queued" ? progressText(it)
        : it.status === "done" ? fmtSize(it.size) + " · Saved" : undefined);
    });
    $("send-title").textContent = all.length === 1 ? "1 file from " + info.pc_name : all.length + " files from " + info.pc_name;
    $("send-empty").hidden = all.length > 0;
    $("download-all").hidden = all.length < 2;
  }

  function paintFile(it, text) {
    if (!it.row) return;
    it.row.classList.toggle("done", it.status === "done");
    it.row.classList.toggle("failed", it.status === "failed");
    it.bar.hidden = !(it.status === "downloading" || it.status === "queued");
    it.btn.hidden = it.status === "downloading" || it.status === "queued";
    it.btn.textContent = it.status === "done" ? "Save again" : it.status === "failed" ? "Try again" : "Download";
    if (text !== undefined) it.meta.textContent = text;
  }

  $("download-all").addEventListener("click", function () {
    Object.keys(files).forEach(function (k) {
      var it = files[k];
      if (it.status === "ready" || it.status === "failed") startDownload(it.f);
    });
  });

  function startDownload(f) {
    var it = files[f];
    if (!it) return;
    if (it.status === "done") return save(it);
    if (it.status === "downloading" || it.status === "queued") return;
    it.status = "queued";
    paintFile(it, "Waiting…");
    queue.push(f);
    pump();
  }

  function pump() {
    if (active !== null || !ready) return;
    var f = queue.shift();
    if (f === undefined) return;
    var it = files[f];
    if (!it || it.status !== "queued") return pump();
    active = f;
    checkSpace(it).then(function (ok) {
      if (!ok) {
        active = null;
        it.status = "failed";
        paintFile(it, "Too big for this browser's storage");
        return pump();
      }
      return havePieces(f, it.pieces).then(function (have) {
        it.have = {};
        have.forEach(function (p) { it.have[p] = true; });
        it.status = "downloading";
        it.bar.value = have.length;
        paintFile(it, progressText(it));
        chSend({ t: "want", f: f, have: toRanges(have) });
      });
    });
  }

  function resumeDownloads() {
    // After a reconnect: ask again for the file that was running (the PC sends only the missing pieces).
    if (active !== null) {
      var it = files[active];
      if (it && it.status === "downloading") { it.status = "queued"; queue.unshift(active); }
      active = null;
    }
    pump();
  }

  function checkSpace(it) {
    if (!navigator.storage || !navigator.storage.estimate) return Promise.resolve(true);
    return navigator.storage.estimate().then(function (e) {
      if (!e || !e.quota) return true;
      return e.quota - (e.usage || 0) > it.size * 1.1;
    }, function () { return true; });
  }

  function progressText(it) {
    var got = Object.keys(it.have || {}).length;
    var bytes = Math.min(it.size, got * PIECE);
    var pct = it.pieces ? Math.floor(100 * got / it.pieces) : 100;
    return fmtSize(bytes) + " of " + fmtSize(it.size) + " · " + pct + "%";
  }

  function finishPiece(pc_) {
    var it = files[pc_.f];
    var blob = new Blob(pc_.parts);
    if (!it || pc_.got !== pc_.len) { chSend({ t: "bad", f: pc_.f, p: pc_.p }); return; }
    return blob.arrayBuffer().then(sha256).then(function (h) {
      if (h !== pc_.sha256) { chSend({ t: "bad", f: pc_.f, p: pc_.p }); return; }
      return putPiece(pc_.f, pc_.p, blob).then(function () {
        it.have = it.have || {};
        it.have[pc_.p] = true;
        chSend({ t: "have", f: pc_.f, p: pc_.p });
        it.bar.value = Object.keys(it.have).length;
        it.meta.textContent = progressText(it);
      }, function () {
        it.status = "failed";
        paintFile(it, "This browser has no space left for this file");
      });
    });
  }

  function onFileDone(f) {
    var it = files[f];
    if (!it) return;
    var parts = [];
    var chain = Promise.resolve();
    for (var p = 0; p < it.pieces; p++) {
      (function (p) {
        chain = chain.then(function () { return getPiece(f, p); }).then(function (b) { parts[p] = b; });
      })(p);
    }
    return chain.then(function () {
      if (parts.some(function (b) { return !b; }) && it.size > 0) {
        it.status = "failed";
        paintFile(it, "Some parts are missing. Try again.");
      } else {
        it.blob = new Blob(parts, { type: "application/octet-stream" });
        it.status = "done";
        paintFile(it, fmtSize(it.size) + " · Saved");
        save(it);
        dropPieces(f);
      }
      if (active === f) { active = null; pump(); }
    });
  }

  function save(it) {
    if (!it.blob) return;
    var url = URL.createObjectURL(it.blob);
    var a = document.createElement("a");
    a.href = url;
    a.setAttribute("download", it.name);
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { a.remove(); URL.revokeObjectURL(url); }, 60000);
  }

  function onFileError(f, code) {
    var it = files[f];
    if (!it) return;
    it.status = code === "not_allowed" ? "ready" : "failed";
    var why = code === "file_changed" ? "This file changed on the PC. Ask them to share it again."
      : code === "file_not_found" ? "This file is no longer shared."
      : code === "not_allowed" ? "Wait until the PC allows this device."
      : "Couldn't download this file.";
    paintFile(it, why);
    dropPieces(f);
    if (active === f) { active = null; pump(); }
  }

  // ---- sending files to the PC (receive sessions) ------------------------------------------------------------
  var items = [];          // {file, key, status, offer, u, f, pieces, acked: {}, row, meta, bar}
  var offerWait = null;    // the offer waiting for the PC's answer: {id|null, items}
  var acceptedParts = {};  // offer id -> uploads so far (an accepted message can come in parts)
  var flights = [];        // running uploads (their in-flight pieces are reset on a drop)
  var sending = false;

  function itemKey(f) { return f.name + "|" + f.size + "|" + (f.lastModified || 0); }

  $("pick").addEventListener("change", function () {
    var picked = Array.prototype.slice.call(this.files || []);
    this.value = "";
    if (!picked.length) return;
    picked.forEach(function (f) {
      var key = itemKey(f);
      // the same file picked again after a reload: it continues its upload
      var waiting = items.filter(function (it) { return it.status === "repick" && it.key === key; })[0];
      if (waiting) {
        waiting.file = f;
        waiting.status = "queued";
        paintItem(waiting, "Ready to continue");
        return;
      }
      if (items.some(function (it) { return it.key === key && it.status !== "done" && it.status !== "failed"; })) return;
      var it = { file: f, key: key, status: "picked", acked: {} };
      items.push(it);
      addItemRow(it);
    });
    setText("receive-error", "");
    updateReceiveButtons();
    runUploads();
  });

  function addItemRow(it) {
    var row = el("li", "file");
    row.appendChild(el("span", "name", it.file ? it.file.name : it.name));
    it.meta = el("span", "meta", fmtSize(it.file ? it.file.size : it.size));
    row.appendChild(it.meta);
    it.bar = el("progress");
    it.bar.max = 1;
    it.bar.value = 0;
    it.bar.hidden = true;
    row.appendChild(it.bar);
    it.row = row;
    $("receive-list").appendChild(row);
  }
  function paintItem(it, text) {
    if (!it.row) return;
    it.row.classList.toggle("done", it.status === "done");
    it.row.classList.toggle("failed", it.status === "failed" || it.status === "declined");
    it.bar.hidden = !(it.status === "uploading" || it.status === "queued");
    var size = it.file ? it.file.size : it.size;
    if (it.pieces) {
      it.bar.max = it.pieces;
      it.bar.value = Object.keys(it.acked).length;
    }
    it.meta.textContent = text !== undefined ? text : fmtSize(size);
  }
  function updateReceiveButtons() {
    var busy = sending || !!offerWait;
    var picked = items.filter(function (it) { return it.status === "picked"; });
    $("send-btn").hidden = !picked.length || busy;
    $("send-btn").textContent = picked.length > 1 ? "Send " + picked.length + " files" : "Send";
    $("clear-btn").hidden = busy || !items.length;
    $("pick-label").classList.toggle("busy", !!offerWait);
    $("pick").disabled = !!offerWait;
  }
  $("clear-btn").addEventListener("click", function () {
    if (sending || offerWait) return;
    items = items.filter(function (it) { return it.status === "repick"; });
    $("receive-list").textContent = "";
    items.forEach(addItemRow);
    setText("receive-status", "");
    setText("receive-error", "");
    updateReceiveButtons();
  });

  $("send-btn").addEventListener("click", function () {
    if (!ready) return;
    var toOffer = items.filter(function (it) { return it.status === "picked"; });
    if (!toOffer.length) return;
    if (toOffer.length > 500) return setText("receive-error", "Send at most 500 files at a time.");
    setText("receive-error", "");
    offerWait = { id: null, items: toOffer };
    toOffer.forEach(function (it) { it.status = "offered"; paintItem(it, "Waiting for the PC…"); });
    var entries = toOffer.map(function (it) {
      return { name: it.file.name, size: it.file.size, last_modified: it.file.lastModified || null };
    });
    splitList({ t: "offer" }, "files", entries).forEach(chSend);
    setText("receive-status", "Waiting for " + info.pc_name + " to accept…");
    updateReceiveButtons();
  });

  function splitList(base, key, entries) {
    var out = [], batch = [], size = 0;
    entries.forEach(function (e) {
      var n = JSON.stringify(e).length + 1;
      if (batch.length && size + n > LIST_BUDGET) {
        var m = JSON.parse(JSON.stringify(base)); m[key] = batch; m.more = true; out.push(m);
        batch = []; size = 0;
      }
      batch.push(e);
      size += n;
    });
    var last = JSON.parse(JSON.stringify(base)); last[key] = batch; out.push(last);
    return out;
  }

  function onOffered(id) {
    if (offerWait && !offerWait.id) offerWait.id = id;
  }

  function onOfferError(code) {
    if (!offerWait) return;
    offerWait.items.forEach(function (it) { it.status = "picked"; paintItem(it); });
    offerWait = null;
    setText("receive-status", "");
    setText("receive-error", code === "disk_full" ? "There is not enough space on the PC for these files."
      : code === "offer_pending" ? "Wait until the PC answers the files you already sent."
      : "The PC couldn't take these files.");
    updateReceiveButtons();
  }

  function onAccepted(msg) {
    var id = msg.offer;
    acceptedParts[id] = (acceptedParts[id] || []).concat(Array.isArray(msg.uploads) ? msg.uploads : []);
    if (msg.more === true) return;
    var ups = acceptedParts[id];
    delete acceptedParts[id];
    var mine = offerWait && (offerWait.id === id || !offerWait.id) ? offerWait.items : null;
    if (mine) { offerWait = null; setText("receive-status", ""); }
    var map = uploadMap();
    ups.forEach(function (u) {
      if (!u || typeof u.u !== "string") return;
      var it = items.filter(function (x) { return x.u === u.u; })[0];
      if (!it && mine && typeof u.f === "number") it = mine[u.f];
      if (!it) {
        // after a reload: the PC remembers this upload; the file must be picked again to continue
        if (u.done) return;
        var key = map[u.u];
        if (!key) return;
        var parts = key.split("|");
        it = { name: parts.slice(0, -2).join("|"), size: parseInt(parts[parts.length - 2], 10) || 0, key: key,
               status: "repick", acked: {} };
        items.push(it);
        addItemRow(it);
      }
      it.u = u.u;
      it.offer = id;
      it.pieces = u.pieces;
      uploadMapSet(u.u, it.key);
      if (u.done) {
        it.status = "done";
        uploadMapSet(u.u, null);
        return paintItem(it, fmtSize(it.file ? it.file.size : it.size) + " · Sent");
      }
      it.acked = fromRanges(u.have);
      if (it.status === "repick") return paintItem(it, "Choose this file again to continue");
      if (it.status !== "uploading") it.status = "queued";
      paintItem(it, "Waiting to send…");
    });
    if (items.some(function (x) { return x.status === "repick"; })) {
      setText("receive-status", "Choose the same files again to continue sending.");
    }
    updateReceiveButtons();
    runUploads();
  }

  function onDeclined(id) {
    var mine = offerWait && (offerWait.id === id || !offerWait.id) ? offerWait.items : [];
    offerWait = null;
    mine.forEach(function (it) { it.status = "declined"; paintItem(it, "Not accepted"); });
    setText("receive-status", "");
    setText("receive-error", "The PC didn't accept these files.");
    updateReceiveButtons();
  }

  function runUploads() {
    if (sending || !ready) return;
    var it = items.filter(function (x) { return x.status === "queued" && x.file && x.u; })[0];
    if (!it) {
      var sent = items.filter(function (x) { return x.status === "done"; }).length;
      var failed = items.filter(function (x) { return x.status === "failed"; }).length;
      // each file row already says "Sent ✓"; the summary only adds something for several files or a failure
      if (failed) setText("receive-status", sent + " sent, " + failed + " failed");
      else setText("receive-status", sent > 1 ? "All " + sent + " files sent ✓" : "");
      updateReceiveButtons();
      return;
    }
    sending = true;
    setText("receive-status", "Sending… keep this page open.");
    updateReceiveButtons();
    uploadItem(it).then(function () {
      sending = false;
      runUploads();
    }, function () {
      sending = false;
      if (ready) runUploads();
      else updateReceiveButtons();
    });
  }

  /** One accepted file: send the pieces the PC doesn't have, at most WINDOW unacknowledged. */
  function uploadItem(it) {
    it.status = "uploading";
    paintItem(it, uploadText(it));
    var fl = {
      it: it, flight: {}, todo: [], bad: {}, wake: null, gone: false,
      reset: function () { this.flight = {}; this.gone = true; if (this.wake) this.wake(); },
      notify: function () { if (this.wake) { var w = this.wake; this.wake = null; w(); } }
    };
    for (var p = 0; p < it.pieces; p++) if (!it.acked[p]) fl.todo.push(p);
    flights.push(fl);
    function waitEvent() { return new Promise(function (r) { fl.wake = r; }); }
    function loop() {
      if (ended) return Promise.reject(new Error("ended"));
      if (fl.gone) return Promise.reject(new Error("dropped"));
      if (it.status === "done" || it.status === "failed") return Promise.resolve();
      if (Object.keys(it.acked).length >= it.pieces && it.pieces > 0) return waitEvent().then(loop);
      if (fl.todo.length && Object.keys(fl.flight).length < WINDOW) {
        var p = fl.todo.shift();
        if (it.acked[p]) return loop();
        fl.flight[p] = true;
        return sendPiece(it, p).then(loop);
      }
      return waitEvent().then(loop);
    }
    it._fl = fl;
    return loop().then(function () {
      flights.splice(flights.indexOf(fl), 1);
    }, function (e) {
      flights.splice(flights.indexOf(fl), 1);
      if (it.status === "uploading") { it.status = "queued"; paintItem(it, "Waiting for the connection…"); }
      throw e;
    });
  }

  function sendPiece(it, p) {
    var start = p * PIECE, len = pieceLen(it.file.size, p);
    return it.file.slice(start, start + len).arrayBuffer().then(function (buf) {
      return sha256(buf).then(function (h) {
        if (!ch || ch.readyState !== "open" || !ready) throw new Error("dropped");
        chSend({ t: "piece", u: it.u, p: p, len: buf.byteLength, sha256: h });
        var off = 0;
        function next() {
          if (!ch || ch.readyState !== "open") return Promise.reject(new Error("dropped"));
          while (off < buf.byteLength) {
            if (ch.bufferedAmount > BUFFER_HIGH) {
              return new Promise(function (r) {
                var c = ch;
                var t = setTimeout(r, 2000);
                c.onbufferedamountlow = function () { clearTimeout(t); c.onbufferedamountlow = null; r(); };
              }).then(next);
            }
            ch.send(buf.slice(off, Math.min(off + FRAME, buf.byteLength)));
            off += FRAME;
          }
          return Promise.resolve();
        }
        return next();
      });
    });
  }

  function onUploadAck(msg) {
    var it = items.filter(function (x) { return x.u === msg.u; })[0];
    if (!it || !it._fl) return;
    var fl = it._fl, p = msg.p;
    delete fl.flight[p];
    if (msg.t === "have") {
      it.acked[p] = true;
      paintItem(it, uploadText(it));
    } else {
      fl.bad[p] = (fl.bad[p] || 0) + 1;
      fl.todo.unshift(p);
    }
    fl.notify();
  }

  function onUploadDone(u) {
    var it = items.filter(function (x) { return x.u === u; })[0];
    if (!it) return;
    it.status = "done";
    uploadMapSet(u, null);
    paintItem(it, fmtSize(it.file ? it.file.size : it.size) + " · Sent ✓");
    if (it._fl) it._fl.notify();
  }

  function onUploadError(u, code) {
    var it = items.filter(function (x) { return x.u === u; })[0];
    if (!it) return;
    it.status = "failed";
    uploadMapSet(u, null);
    paintItem(it, code === "disk_full" ? "The PC's disk is full" : code === "unknown_upload" ? "The PC cancelled this file"
      : "Couldn't send this file");
    if (it._fl) it._fl.notify();
  }

  function uploadText(it) {
    var size = it.file ? it.file.size : it.size;
    var got = Object.keys(it.acked).length;
    var bytes = Math.min(size, got * PIECE);
    var pct = it.pieces ? Math.floor(100 * got / it.pieces) : 100;
    return fmtSize(bytes) + " of " + fmtSize(size) + " · " + pct + "%";
  }

  window.addEventListener("beforeunload", function (e) {
    if (!ended && (sending || active !== null)) { e.preventDefault(); e.returnValue = ""; }
  });

  // ---- start ---------------------------------------------------------------------------------------------------
  if (!window.RTCPeerConnection || !window.WebSocket || !window.TextEncoder) {
    end("unsupported");
  } else if (!saved.key) {
    end("badkey");
  } else {
    $("loading-text").textContent = "Connecting securely…";
    connect();
  }
})();
