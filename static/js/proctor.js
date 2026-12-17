// ExamDesk mobile exam: camera proctoring.
//
// Runs only on a camera-proctored (mobile) exam page. It turns on the front camera,
// runs MediaPipe Face Landmarker on this phone (self-hosted WebAssembly, ~5 frames a
// second), and reports what it sees as proctoring events with a confidence and a
// duration. It also uploads a small JPEG every few seconds and at each violation.
//
// It never decides anything: the server turns events into violations with its own
// thresholds (settings.PROCTOR_RULES) and the college's lockout policy. Events and
// snapshots queue while the phone is offline and are retried; a dropped connection
// is never reported as a violation. No video or audio leaves the phone.
//
// Talks to exam.js with DOM events: it listens to "exam:state" / "exam:violation" and
// dispatches "proctor:state" (server replies to apply) and "proctor:ready".
(function () {
  "use strict";

  var root = document.getElementById("exam");
  if (!root || root.getAttribute("data-mobile") !== "1") return;
  var CFG = {};
  try { CFG = JSON.parse(root.getAttribute("data-proctor") || "{}"); } catch (e) { CFG = {}; }
  var RULES = CFG.rules || {};
  var FPS = Math.min(10, Math.max(1, CFG.fps || 5));
  var HEARTBEAT_MS = (CFG.heartbeat || 10) * 1000;
  var SNAPSHOT_MS = (CFG.snapshot || 30) * 1000;
  var MAX_SIDE = CFG.max_side || 320;
  var csrf = document.querySelector('meta[name="csrf-token"]').getAttribute("content");
  var EVENTS_KEY = "examdesk-proctor-events";
  var $ = function (id) { return document.getElementById(id); };

  // Face-tracking thresholds, measured from the student's own baseline (taken at the face check),
  // so holding the phone low or glancing down at the screen is normal, not "looking away".
  var YAW_DEG = 28, PITCH_DEG = 25, GAZE = 0.16, EYES_CLOSED = 0.1;
  var FAR = 0.16, CLOSE = 0.8, DARK = 45;
  var GAP_MS = 800;          // a condition must be absent this long before an episode ends
  var CHECK_HOLD_MS = 1500;  // the face check must hold this long

  var P = {
    stream: null, track: null, cameraState: "off", tracking: "loading", landmarker: null,
    consent: false, ready: false, checking: false, finished: false, status: "in_progress",
    violations: null, baseline: null, portrait: false, lastSnapshot: 0, light: 255, frame: 0,
    checkSince: 0, samples: [], restarting: false
  };
  var CLIENT = (function () {
    var a = "abcdefghijkmnpqrstuvwxyz23456789", out = "";
    var bytes = new Uint8Array(16);
    (window.crypto || window.msCrypto).getRandomValues(bytes);
    for (var i = 0; i < 16; i++) out += a[bytes[i] % a.length];
    return out;
  })();
  var seq = 0;
  var queue = loadQueue();
  var snapQueue = [];
  var sending = false, snapSending = false, backoffUntil = 0, failures = 0;

  function loadQueue() {
    try { var q = JSON.parse(localStorage.getItem(EVENTS_KEY) || "[]"); return Array.isArray(q) ? q.slice(-200) : []; } catch (e) { return []; }
  }
  function saveQueue() {
    try { localStorage.setItem(EVENTS_KEY, JSON.stringify(queue.slice(-200))); } catch (e) { /* storage blocked */ }
  }
  function coarse() { return !!(window.matchMedia && window.matchMedia("(pointer: coarse)").matches); }
  function isPortrait() {
    if (window.screen && screen.orientation && screen.orientation.type) return screen.orientation.type.indexOf("portrait") === 0;
    return window.innerHeight >= window.innerWidth;
  }
  function visible() { return document.visibilityState !== "hidden"; }

  // ------------------------------------------------------------------ face tracking (MediaPipe, self-hosted)
  function loadTracker() {
    var V = window.Vision;
    if (!V || !V.FaceLandmarker || typeof WebAssembly !== "object") return Promise.reject(new Error("no wasm"));
    var fileset = { wasmLoaderPath: root.getAttribute("data-mp-loader"), wasmBinaryPath: root.getAttribute("data-mp-wasm") };
    var options = function (delegate) {
      return {
        baseOptions: { modelAssetPath: root.getAttribute("data-mp-model"), delegate: delegate },
        runningMode: "VIDEO", numFaces: 2,
        minFaceDetectionConfidence: 0.5, minFacePresenceConfidence: 0.5, minTrackingConfidence: 0.5,
        outputFaceBlendshapes: false, outputFacialTransformationMatrixes: true
      };
    };
    return V.FaceLandmarker.createFromOptions(fileset, options("GPU"))
      .catch(function () { return V.FaceLandmarker.createFromOptions(fileset, options("CPU")); });
  }
  var trackerTimeout = setTimeout(function () { if (P.tracking === "loading") trackingUnavailable("timed out loading"); }, 90000);
  function trackingUnavailable(why) {
    if (P.tracking === "unavailable") return;
    P.tracking = "unavailable";
    clearTimeout(trackerTimeout);
    emit("tracking_unavailable", 0, 0, String(why || "").slice(0, 80));
    paintCheck();
    heartbeat();
  }
  loadTracker().then(function (lm) {
    P.landmarker = lm;
    P.tracking = "on";
    clearTimeout(trackerTimeout);
    paintCheck();
    heartbeat();
  }).catch(function (e) { trackingUnavailable(e && e.message); });

  function poseOf(matrix) {
    // 4x4 transform; read as row-major. Angles are only compared with the student's own
    // baseline, so the axis convention does not matter.
    var d = matrix && matrix.data;
    if (!d || d.length < 16) return null;
    var r02 = d[2], r12 = d[6], r22 = d[10];
    return { yaw: Math.atan2(r02, r22) * 180 / Math.PI, pitch: Math.asin(Math.max(-1, Math.min(1, -r12))) * 180 / Math.PI };
  }
  function eyeOf(lm, a, b, top, bottom, iris) {
    var p1 = lm[a], p2 = lm[b], t = lm[top], u = lm[bottom], c = lm[iris];
    if (!p1 || !p2 || !t || !u || !c) return null;
    var width = Math.abs(p2.x - p1.x);
    if (width < 1e-4) return null;
    return { h: (c.x - Math.min(p1.x, p2.x)) / width, open: Math.abs(u.y - t.y) / width };
  }
  function analyse(res) {
    var faces = (res && res.faceLandmarks) || [];
    var out = { faces: faces.length, size: 0, pose: null, gaze: null, open: true };
    if (!faces.length) return out;
    var best = 0, bestW = -1;
    faces.forEach(function (lm, i) {
      var minX = 1, maxX = 0;
      for (var k = 0; k < lm.length; k += 8) { if (lm[k].x < minX) minX = lm[k].x; if (lm[k].x > maxX) maxX = lm[k].x; }
      if (maxX - minX > bestW) { bestW = maxX - minX; best = i; }
    });
    var lm = faces[best];
    out.size = bestW;
    out.pose = poseOf(res.facialTransformationMatrixes && res.facialTransformationMatrixes[best]);
    if (lm.length >= 478) {
      var a = eyeOf(lm, 33, 133, 159, 145, 468), b = eyeOf(lm, 362, 263, 386, 374, 473);
      if (a && b) { out.gaze = (a.h + b.h) / 2; out.open = (a.open + b.open) / 2 > EYES_CLOSED; }
    }
    return out;
  }
  function awayScore(f) {
    if (!P.baseline || f.faces < 1) return 0;
    var m = 0;
    if (f.pose && P.baseline.pose) {
      m = Math.max(m, Math.abs(f.pose.yaw - P.baseline.pose.yaw) / YAW_DEG, Math.abs(f.pose.pitch - P.baseline.pose.pitch) / PITCH_DEG);
    }
    if (f.open && f.gaze !== null && P.baseline.gaze !== null) m = Math.max(m, Math.abs(f.gaze - P.baseline.gaze) / GAZE);
    if (m < 1) return 0;
    return Math.min(1, 0.6 + 0.4 * Math.min(1, (m - 1) / 0.5));
  }

  // Brightness of a tiny copy of the frame (every few frames; cheap).
  var lightCanvas = document.createElement("canvas");
  lightCanvas.width = 24; lightCanvas.height = 18;
  function measureLight(video) {
    try {
      var ctx = lightCanvas.getContext("2d", { willReadFrequently: true });
      ctx.drawImage(video, 0, 0, 24, 18);
      var px = ctx.getImageData(0, 0, 24, 18).data, sum = 0;
      for (var i = 0; i < px.length; i += 4) sum += 0.299 * px[i] + 0.587 * px[i + 1] + 0.114 * px[i + 2];
      P.light = sum / (px.length / 4);
    } catch (e) { P.light = 255; }
  }

  // ------------------------------------------------------------------ episodes -> events
  // An episode starts when a condition appears and ends once it has been absent for GAP_MS.
  // It is reported once: as soon as it reaches the rule's violation length, or when it ends
  // if it lasted at least report_ms. Confidence = share of frames that met the condition x
  // the mean detector score on those frames.
  function Tracker(kind) { this.kind = kind; this.reset(); }
  Tracker.prototype.reset = function () { this.active = false; this.reported = false; this.start = 0; this.last = 0; this.frames = 0; this.hits = 0; this.score = 0; };
  Tracker.prototype.update = function (on, score, now) {
    var rule = RULES[this.kind] || {};
    if (on) {
      if (!this.active) { this.active = true; this.reported = false; this.start = now; this.frames = 0; this.hits = 0; this.score = 0; }
      this.last = now;
    }
    if (!this.active) return;
    this.frames++;
    if (on) { this.hits++; this.score += (score || 1); }
    var duration = this.last - this.start;
    var conf = this.hits ? (this.hits / this.frames) * (this.score / this.hits) : 0;
    if (!this.reported && rule.violation_ms !== null && rule.violation_ms !== undefined && duration >= rule.violation_ms) {
      this.reported = true;
      emit(this.kind, duration, conf);
      snapshot("event", this.kind);
    }
    if (!on && now - this.last > GAP_MS) {
      if (!this.reported && duration >= (rule.report_ms || 0) && duration > 0) emit(this.kind, duration, conf);
      this.reset();
    }
  };
  var trackers = {};
  ["no_face", "multiple_faces", "looking_away", "face_too_far", "face_too_close", "poor_light", "orientation", "camera_muted"].forEach(function (k) {
    trackers[k] = new Tracker(k);
  });
  function resetTrackers() { Object.keys(trackers).forEach(function (k) { trackers[k].reset(); }); }

  function emit(kind, duration, confidence, detail) {
    if (P.finished) return;
    seq += 1;
    queue.push({
      client: CLIENT, seq: seq, kind: kind, duration_ms: Math.max(0, Math.round(duration || 0)),
      confidence: Math.round(Math.max(0, Math.min(1, confidence || 0)) * 1000) / 1000, at: Date.now(), detail: detail || ""
    });
    saveQueue();
    setTimeout(send, 250);
  }

  // ------------------------------------------------------------------ network (queued, idempotent, never a violation)
  function post(url, body, isForm) {
    var headers = { "X-CSRFToken": csrf };
    if (!isForm) headers["Content-Type"] = "application/json";
    return fetch(url, {
      method: "POST", credentials: "same-origin", cache: "no-store", headers: headers,
      body: isForm ? body : JSON.stringify(body), keepalive: !isForm && !visible()
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { j._status = r.status; return j; });
    });
  }
  function payload() {
    var body = { camera: P.cameraState, client: CLIENT };
    if (P.tracking !== "loading") body.tracking = P.tracking;
    return body;
  }
  function send(extra) {
    if (P.finished) return Promise.resolve(null);
    if (sending || Date.now() < backoffUntil) return Promise.resolve(null);
    var head = queue.length ? queue[0].client : CLIENT;
    var batch = queue.filter(function (e) { return e.client === head; }).slice(0, 20);
    var body = payload();
    body.client = head;
    body.events = batch.map(function (e) {
      return { seq: e.seq, kind: e.kind, duration_ms: e.duration_ms, confidence: e.confidence, age_ms: Math.max(0, Date.now() - e.at), detail: e.detail };
    });
    if (extra) Object.keys(extra).forEach(function (k) { body[k] = extra[k]; });
    sending = true;
    return post("/exam/api/proctor/", body).then(function (res) {
      sending = false;
      if (res._status === 401 || res._status === 404) { P.finished = true; return res; }
      if (res._status === 409) { stopAll(); return res; }
      if (res._status === 429) { backoffUntil = Date.now() + 30000; return res; }
      if (res._status === 400 && res.error === "bad_event") {
        // Never retry a batch the server refuses as malformed.
        var bad = {}; batch.forEach(function (e) { bad[e.client + ":" + e.seq] = true; });
        queue = queue.filter(function (e) { return !bad[e.client + ":" + e.seq]; });
        saveQueue();
        return res;
      }
      if (!res.ok && res.status === undefined) { failures++; backoffUntil = Date.now() + Math.min(15000, 1000 * failures); return res; }
      failures = 0;
      var done = {};
      (res.accepted || []).forEach(function (s) { done[head + ":" + s] = true; });
      queue = queue.filter(function (e) { return !done[e.client + ":" + e.seq]; });
      saveQueue();
      document.dispatchEvent(new CustomEvent("proctor:state", { detail: res }));
      if (queue.length) setTimeout(send, 200);
      return res;
    }).catch(function () {
      sending = false;
      failures++;
      backoffUntil = Date.now() + Math.min(15000, 1000 * failures);
      return null;
    });
  }
  function heartbeat() { if (P.stream || P.cameraState !== "off") send(); }
  // An explicit request (consent, face check) waits for any heartbeat already in flight.
  function sendSoon(extra, tries) {
    tries = tries === undefined ? 50 : tries;
    if (sending && tries > 0) return new Promise(function (r) { setTimeout(r, 100); }).then(function () { return sendSoon(extra, tries - 1); });
    backoffUntil = 0;
    return send(extra);
  }
  setInterval(function () { if (!P.finished && (P.stream || queue.length)) send(); }, HEARTBEAT_MS);
  window.addEventListener("online", function () { backoffUntil = 0; send(); sendSnapshots(); });

  // ------------------------------------------------------------------ snapshots
  function activeVideo() {
    var big = $("cam-preview");
    return big && !$("ov-camera").hidden ? big : $("selfview");
  }
  function snapshot(reason, kind) {
    if (P.finished || !P.stream || !P.consent && !P.ready) return;
    var video = activeVideo();
    if (!video || !video.videoWidth) return;
    var scale = Math.min(1, MAX_SIDE / Math.max(video.videoWidth, video.videoHeight));
    var c = document.createElement("canvas");
    c.width = Math.round(video.videoWidth * scale);
    c.height = Math.round(video.videoHeight * scale);
    try { c.getContext("2d").drawImage(video, 0, 0, c.width, c.height); } catch (e) { return; }
    var at = Date.now();
    if (!c.toBlob) return;
    c.toBlob(function (blob) {
      if (!blob) return;
      snapQueue.push({ blob: blob, reason: reason, kind: kind || "", at: at });
      // Keep the queue small on a slow connection: drop the oldest periodic photo first.
      while (snapQueue.length > 8) {
        var i = snapQueue.findIndex(function (s) { return s.reason === "periodic"; });
        snapQueue.splice(i >= 0 ? i : 0, 1);
      }
      sendSnapshots();
    }, "image/jpeg", 0.6);
    if (reason === "periodic" || reason === "check") P.lastSnapshot = at;
  }
  function sendSnapshots() {
    if (snapSending || !snapQueue.length || P.finished) return;
    var s = snapQueue[0];
    var form = new FormData();
    form.append("image", s.blob, "snapshot.jpg");
    form.append("reason", s.reason);
    form.append("kind", s.kind);
    form.append("age_ms", String(Math.max(0, Date.now() - s.at)));
    snapSending = true;
    post("/exam/api/snapshot/", form, true).then(function (res) {
      snapSending = false;
      if (res._status === 429) { setTimeout(sendSnapshots, 15000); return; }
      if (res._status === 409 || res._status === 401) { snapQueue = []; return; }
      snapQueue.shift();  // stored, or refused as invalid: never retried forever
      if (snapQueue.length) setTimeout(sendSnapshots, 500);
    }).catch(function () { snapSending = false; setTimeout(sendSnapshots, 5000); });
  }

  // ------------------------------------------------------------------ camera
  var CAMERA_ERRORS = {
    NotAllowedError: "Camera permission was refused. Allow the camera for this site (tap the icon next to the address, then Camera: Allow), then reload this page.",
    SecurityError: "Camera permission was refused. Allow the camera for this site in the browser settings, then reload this page.",
    NotFoundError: "No front camera was found on this device.",
    OverconstrainedError: "The front camera could not be opened.",
    NotReadableError: "Another app is using the camera. Close it (video calls, camera app) and try again.",
    AbortError: "The camera could not be started. Try again."
  };
  function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      return Promise.reject({ name: "Unsupported", message: "This browser cannot use the camera here. Use Chrome on Android or Safari on iPhone, and open the exam over https." });
    }
    return navigator.mediaDevices.getUserMedia({
      audio: false,
      video: { facingMode: "user", width: { ideal: 640 }, height: { ideal: 480 }, frameRate: { ideal: 15, max: 30 } }
    }).then(function (stream) {
      if (P.stream) P.stream.getTracks().forEach(function (t) { t.stop(); });
      P.stream = stream;
      P.track = stream.getVideoTracks()[0];
      P.cameraState = "on";
      ["cam-preview", "selfview"].forEach(function (id) {
        var v = $(id);
        if (!v) return;
        v.srcObject = stream;
        var p = v.play();
        if (p && p.catch) p.catch(function () { /* autoplay of a muted inline video; retried on the next tap */ });
      });
      P.track.addEventListener("ended", onTrackEnded);
      P.track.addEventListener("mute", paintSelf);
      P.track.addEventListener("unmute", paintSelf);
      paintSelf();
      return stream;
    });
  }
  function cameraMessage(err) {
    return CAMERA_ERRORS[err && err.name] || (err && err.message) || "The camera could not be started.";
  }
  function onTrackEnded() {
    if (P.finished) return;
    P.cameraState = "off";
    paintSelf();
    if (!visible()) return;  // try again when the student comes back (leaving the app is reported by exam.js)
    restartCamera(true);
  }
  function restartCamera(report) {
    if (P.restarting || P.finished) return;
    P.restarting = true;
    startCamera().then(function () {
      P.restarting = false;
      $("ov-camlost").hidden = true;
      heartbeat();
    }).catch(function (err) {
      P.restarting = false;
      P.cameraState = err && (err.name === "NotAllowedError" || err.name === "SecurityError") ? "denied" : "off";
      if (report && P.ready) emit("camera_ended", 0, 1, (err && err.name) || "ended");
      showCameraLost(cameraMessage(err));
      heartbeat();
    });
  }
  function showCameraLost(message) {
    if (!P.ready || P.finished) return;
    $("camlost-error").textContent = message || "";
    $("ov-camlost").hidden = false;
  }
  $("camlost-btn").addEventListener("click", function () {
    $("camlost-error").textContent = "";
    startCamera().then(function () { $("ov-camlost").hidden = true; heartbeat(); })
      .catch(function (err) { $("camlost-error").textContent = cameraMessage(err); });
  });
  function stopAll() {
    P.finished = true;
    if (P.stream) P.stream.getTracks().forEach(function (t) { t.stop(); });
    P.stream = null;
    P.cameraState = "off";
    $("ov-camlost").hidden = true;
    $("ov-rotate").hidden = true;
    try { localStorage.removeItem(EVENTS_KEY); } catch (e) { /* ignore */ }
    paintSelf();
  }

  // ------------------------------------------------------------------ frame loop
  function tick() {
    if (P.finished) return;
    setTimeout(tick, Math.round(1000 / FPS));
    var video = activeVideo();
    var now = Date.now();
    if (!P.stream || !video || video.readyState < 2 || !video.videoWidth || !visible()) return;
    var muted = !!(P.track && (P.track.muted || P.track.readyState === "ended"));
    if (P.ready) trackers.camera_muted.update(muted, 1, now);
    if (muted) return;
    P.frame++;
    if (P.frame % 5 === 1) measureLight(video);
    var f = null;
    if (P.landmarker) {
      try { f = analyse(P.landmarker.detectForVideo(video, performance.now())); } catch (e) { f = null; }
    }
    var dark = P.light < DARK;
    if (!P.ready) { checkFrame(f, dark, now); return; }
    // Proctoring proper: one tracker per condition.
    var landscape = P.portrait && coarse() && !isPortrait();
    trackers.orientation.update(landscape, 1, now);
    $("ov-rotate").hidden = !landscape || P.status === "submitted";
    if (!f) return;
    trackers.no_face.update(f.faces === 0, 1, now);
    trackers.multiple_faces.update(f.faces >= 2, 1, now);
    var away = awayScore(f);
    trackers.looking_away.update(away > 0, away, now);
    trackers.face_too_far.update(f.faces === 1 && f.size > 0 && f.size < FAR, 1, now);
    trackers.face_too_close.update(f.faces === 1 && f.size > CLOSE, 1, now);
    trackers.poor_light.update(dark, 1, now);
    paintSelf(f.faces === 1 && !away ? "ok" : "warn");
    if (now - P.lastSnapshot >= SNAPSHOT_MS) snapshot("periodic");
  }
  setTimeout(tick, 500);

  // ------------------------------------------------------------------ the camera check (before the exam)
  function status(id, ok, text) {
    var el = $(id);
    if (!el) return;
    el.textContent = text;
    el.className = "status " + (ok === true ? "ok" : ok === false ? "danger" : "muted");
  }
  var lastCheck = { faces: null, dark: false, size: 0 };
  function checkFrame(f, dark, now) {
    var needPortrait = coarse();
    var portraitOk = !needPortrait || isPortrait();
    var faceOk, sizeOk;
    if (P.tracking === "on" && f) {
      faceOk = f.faces === 1;
      sizeOk = f.faces !== 1 || (f.size >= FAR && f.size <= CLOSE);
      lastCheck = { faces: f.faces, dark: dark, size: f.size };
    } else {
      faceOk = P.tracking === "unavailable";
      sizeOk = true;
      lastCheck = { faces: null, dark: dark, size: 0 };
    }
    var ok = faceOk && sizeOk && !dark && portraitOk;
    if (ok) {
      if (!P.checkSince) { P.checkSince = now; P.samples = []; }
      if (f && f.pose) P.samples.push(f);
    } else { P.checkSince = 0; P.samples = []; }
    paintCheck(now);
  }
  function paintCheck(now) {
    now = now || Date.now();
    var on = !!P.stream && P.cameraState === "on";
    status("cc-camera", on ? true : (P.cameraState === "denied" ? false : null), on ? "On" : (P.cameraState === "denied" ? "Blocked" : "Off"));
    var stage = $("cam-stage"), msg = $("cam-msg");
    var portraitRow = $("cc-portrait-row");
    portraitRow.hidden = !coarse();
    if (!on) { stage.setAttribute("data-state", "off"); msg.textContent = "Your camera is off"; status("cc-face", null, "Waiting"); status("cc-light", null, "Waiting"); status("cc-portrait", null, "Waiting"); return; }
    status("cc-portrait", isPortrait(), isPortrait() ? "Ready" : "Turn the phone upright");
    if (P.tracking === "loading") { status("cc-face", null, "Loading face tracking"); }
    else if (P.tracking === "unavailable") { status("cc-face", null, "Unavailable"); }
    else if (lastCheck.faces === 0) status("cc-face", false, "No face found");
    else if (lastCheck.faces > 1) status("cc-face", false, "More than one face");
    else if (lastCheck.faces === 1) status("cc-face", true, "Ready");
    var light = lastCheck.dark ? [false, "Too dark: face a light"] :
      (lastCheck.faces === 1 && lastCheck.size < FAR ? [false, "Move closer"] :
      (lastCheck.faces === 1 && lastCheck.size > CLOSE ? [false, "Move back a little"] : [true, "Ready"]));
    status("cc-light", light[0], light[1]);
    var held = P.checkSince && now - P.checkSince >= CHECK_HOLD_MS;
    var passing = !!P.checkSince;
    stage.setAttribute("data-state", passing ? "ok" : "bad");
    msg.textContent = P.tracking === "loading" ? "Loading face tracking…" : passing ? (held ? "Looks good" : "Hold still…") : "Centre your face in the oval";
    var btn = $("cam-btn");
    if (!P.checking) {
      btn.textContent = "Continue";
      btn.disabled = !held;
    }
  }
  function paintSelf(state) {
    var box = $("selfview-box");
    var on = !!P.stream && P.cameraState === "on" && !(P.track && P.track.muted);
    if (box) box.setAttribute("data-state", on ? (state || "ok") : "off");
    var trust = $("trust-cam");
    if (trust) {
      trust.classList.toggle("no", !on);
      trust.querySelector("span").textContent = on ? (P.tracking === "unavailable" ? "On (no tracking)" : "On") : "Off";
    }
    var chk = $("chk-cam");
    if (chk) status("chk-cam", on, on ? "On" : "Off: turn it on");
  }

  var consentRow = $("consent-row"), consentBox = $("consent-box"), camBtn = $("cam-btn");
  var consentShown = null;
  function paintConsent() {
    if (consentShown !== P.consent) {
      // Already agreed (a reload): keep the notice available but folded away.
      consentShown = P.consent;
      var details = document.querySelector("#ov-camera .consent");
      if (details) details.open = !P.consent;
    }
    consentRow.hidden = P.consent;
    if (!P.stream) {
      camBtn.textContent = "Turn on camera";
      camBtn.disabled = !(P.consent || consentBox.checked);
    }
  }
  consentBox.addEventListener("change", paintConsent);
  camBtn.addEventListener("click", function () {
    $("cam-error").textContent = "";
    if (!P.stream) {
      if (!(P.consent || consentBox.checked)) return;
      camBtn.disabled = true;
      startCamera().then(function () {
        sendSoon({ consent: P.consent || consentBox.checked });
        paintCheck();
      }).catch(function (err) {
        P.cameraState = err && (err.name === "NotAllowedError" || err.name === "SecurityError") ? "denied" : "unavailable";
        camBtn.disabled = false;
        $("cam-error").textContent = cameraMessage(err);
        paintCheck();
        sendSoon({ consent: P.consent || consentBox.checked });
      });
      return;
    }
    // Continue: record the baseline pose and tell the server the check passed.
    if (camBtn.disabled) return;
    P.checking = true;
    camBtn.disabled = true;
    camBtn.textContent = "Saving…";
    var baseline = { pose: null, gaze: null };
    if (P.samples.length) {
      var yaw = 0, pitch = 0, gaze = 0, gn = 0;
      P.samples.forEach(function (s) { yaw += s.pose.yaw; pitch += s.pose.pitch; if (s.gaze !== null) { gaze += s.gaze; gn++; } });
      baseline.pose = { yaw: yaw / P.samples.length, pitch: pitch / P.samples.length };
      baseline.gaze = gn ? gaze / gn : null;
    }
    sendSoon({ consent: P.consent || consentBox.checked, check: true }).then(function (res) {
      P.checking = false;
      if (!res || !res.camera_ready) {
        camBtn.disabled = false;
        camBtn.textContent = "Continue";
        $("cam-error").textContent = res && res.message ? res.message : "Could not reach ExamDesk. Check your connection and try again.";
        return;
      }
      P.baseline = baseline;
      P.portrait = coarse() && isPortrait();
      P.ready = true;
      resetTrackers();
      snapshot("check");
      document.dispatchEvent(new CustomEvent("proctor:ready"));
    });
  });

  // ------------------------------------------------------------------ touch: long-press, selection, context menu
  var press = null, lastLongPress = 0, lastSelect = 0;
  document.addEventListener("touchstart", function (e) {
    if (e.touches.length !== 1) { press = null; return; }
    var t = e.touches[0];
    press = { x: t.clientX, y: t.clientY, at: Date.now() };
    var mine = press;
    setTimeout(function () {
      if (press === mine && P.ready) {
        lastLongPress = Date.now();
        emit("long_press", lastLongPress - mine.at, 1);
      }
    }, (RULES.long_press && RULES.long_press.report_ms) || 600);
  }, { passive: true });
  document.addEventListener("touchmove", function (e) {
    if (!press || !e.touches.length) return;
    var t = e.touches[0];
    if (Math.abs(t.clientX - press.x) > 10 || Math.abs(t.clientY - press.y) > 10) press = null;
  }, { passive: true });
  ["touchend", "touchcancel"].forEach(function (type) { document.addEventListener(type, function () { press = null; }, { passive: true }); });
  document.addEventListener("contextmenu", function () {
    if (P.ready && Date.now() - lastLongPress > 1500) emit("context_menu", 0, 1);
  });
  document.addEventListener("selectstart", function (e) {
    var t = e.target;
    if (t && t.closest && t.closest("input, textarea")) return;
    if (P.ready && Date.now() - lastSelect > 1000) { lastSelect = Date.now(); emit("selection", 0, 1); }
  });

  // ------------------------------------------------------------------ visibility and orientation
  document.addEventListener("visibilitychange", function () {
    resetTrackers();  // time away is reported by exam.js as leaving the app, not as camera events
    if (visible() && P.ready && !P.finished) {
      if (!P.track || P.track.readyState === "ended") restartCamera(true);
      else heartbeat();
    }
  });

  // ------------------------------------------------------------------ from exam.js
  document.addEventListener("exam:state", function (e) {
    var s = e.detail || {};
    if (typeof s.camera_consent === "boolean") { P.consent = s.camera_consent; paintConsent(); }
    if (s.status === "submitted") return stopAll();
    if (P.status === "locked" && s.status === "in_progress") resetTrackers();  // unlocked: start fresh episodes
    P.status = s.status || P.status;
    if (typeof s.violations === "number") {
      if (P.violations !== null && s.violations > P.violations) snapshot("violation");
      P.violations = s.violations;
    }
  });
  document.addEventListener("exam:violation", function (e) {
    var kind = e.detail && e.detail.kind;
    if (P.ready) setTimeout(function () { snapshot("violation", kind); }, 150);
  });
  document.addEventListener("exam:camera-needed", function () {
    if (!P.stream || (P.track && P.track.readyState === "ended")) restartCamera(false);
    else { backoffUntil = 0; send(); }
  });
  window.ExamDeskProctor = { ready: function () { return P.ready; } };
  paintConsent();
  paintCheck();
})();
