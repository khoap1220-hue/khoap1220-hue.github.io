/* Public AI Technical Voice Assistant Client (Gemini 4 Live API via Ephemeral Tokens)
 * Zero-Secret: never holds an API key; requests single-use server-locked ephemeral tokens
 * from https://a2a-live-node.khoap1220.workers.dev/api/voice/token.
 * Zero-XSS: strictly uses textContent and DOM creation, never innerHTML on untrusted text.
 */
(function () {
  "use strict";

  var API_BASE = "https://a2a-live-node.khoap1220.workers.dev";
  var TARGET_IN_RATE = 16000;
  var OUT_PCM_RATE = 24000;
  var INACTIVITY_LIMIT_MS = 95000;

  var rootEl = document.getElementById("voice-assistant-root");
  if (!rootEl) return;

  var BRAND = rootEl.getAttribute("data-brand") === "argonmesh" ? "argonmesh" : "khoaphan";
  var DEFAULT_LANG = rootEl.getAttribute("data-default-lang") || "auto";

  var btnStart = document.getElementById("vl-start-btn");
  var btnStop = document.getElementById("vl-stop-btn");
  var btnMute = document.getElementById("vl-mute-btn");
  var langSel = document.getElementById("vl-lang-select");
  var statusDot = document.getElementById("vl-status-dot");
  var statusText = document.getElementById("vl-status-text");
  var timerText = document.getElementById("vl-timer-text");
  var feedEl = document.getElementById("vl-transcript-feed");
  var textForm = document.getElementById("vl-text-form");
  var textInput = document.getElementById("vl-text-input");
  var briefForm = document.getElementById("vl-brief-form");
  var briefStatus = document.getElementById("vl-brief-status");

  var fieldName = document.getElementById("vl-f-name");
  var fieldEmail = document.getElementById("vl-f-email");
  var fieldStack = document.getElementById("vl-f-stack");
  var fieldBudget = document.getElementById("vl-f-budget");
  var fieldSummary = document.getElementById("vl-f-summary");

  var state = {
    active: false,
    muted: false,
    sessionId: "manual",
    ws: null,
    mediaStream: null,
    inAudioCtx: null,
    inSource: null,
    inProcessor: null,
    outAudioCtx: null,
    nextPlayTime: 0,
    scheduledSources: [],
    countdownTimer: null,
    inactivityTimer: null,
    remainingSec: 300,
    transcriptLines: [],
    currentUserBubble: null,
    currentAiBubble: null,
    briefSubmitted: false,
  };

  function setStatus(mode, label) {
    if (statusText) statusText.textContent = label;
    if (statusDot) {
      statusDot.setAttribute("data-state", mode);
    }
  }

  function formatTimer(sec) {
    var s = Math.max(0, Math.floor(sec));
    var mm = String(Math.floor(s / 60)).padStart(2, "0");
    var ss = String(s % 60).padStart(2, "0");
    return mm + ":" + ss;
  }

  function appendBubble(role, text, isDelta) {
    if (!feedEl || !text) return;
    var bubbleRef = role === "user" ? state.currentUserBubble : role === "ai" ? state.currentAiBubble : null;
    if (isDelta && bubbleRef) {
      bubbleRef.textContent += text;
      feedEl.scrollTop = feedEl.scrollHeight;
      return;
    }
    var wrap = document.createElement("div");
    wrap.className = "vl-msg vl-msg-" + role;
    var who = document.createElement("span");
    who.className = "vl-msg-who";
    who.textContent =
      role === "user"
        ? "You"
        : role === "ai"
        ? BRAND === "argonmesh"
          ? "ArgonMesh AI Assistant"
          : "Khoa Phan AI Assistant"
        : "System";
    var body = document.createElement("p");
    body.className = "vl-msg-body";
    body.textContent = text;
    wrap.appendChild(who);
    wrap.appendChild(body);
    feedEl.appendChild(wrap);
    feedEl.scrollTop = feedEl.scrollHeight;
    if (role === "user") {
      state.currentUserBubble = body;
      state.currentAiBubble = null;
    } else if (role === "ai") {
      state.currentAiBubble = body;
      state.currentUserBubble = null;
    } else {
      state.currentUserBubble = null;
      state.currentAiBubble = null;
    }
  }

  function commitTranscriptLine(role, bubble) {
    if (!bubble || !bubble.textContent.trim()) return;
    var prefix = role === "user" ? "Visitor: " : "AI: ";
    state.transcriptLines.push(prefix + bubble.textContent.trim());
    if (state.transcriptLines.length > 80) {
      state.transcriptLines = state.transcriptLines.slice(-80);
    }
  }

  function resetInactivityTimer() {
    if (state.inactivityTimer) clearTimeout(state.inactivityTimer);
    if (!state.active) return;
    state.inactivityTimer = setTimeout(function () {
      appendBubble("system", "Session paused due to inactivity to preserve privacy and quota.");
      stopSession(true);
    }, INACTIVITY_LIMIT_MS);
  }

  function downsampleTo16k(float32Buffer, inputRate) {
    if (inputRate === TARGET_IN_RATE) {
      var outSame = new Int16Array(float32Buffer.length);
      for (var i = 0; i < float32Buffer.length; i++) {
        var s = Math.max(-1, Math.min(1, float32Buffer[i]));
        outSame[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      return outSame;
    }
    var ratio = inputRate / TARGET_IN_RATE;
    var outLen = Math.max(1, Math.floor(float32Buffer.length / ratio));
    var out = new Int16Array(outLen);
    var offsetResult = 0;
    var offsetBuffer = 0;
    while (offsetResult < outLen) {
      var nextOffsetBuffer = Math.min(float32Buffer.length, Math.round((offsetResult + 1) * ratio));
      var accum = 0;
      var count = 0;
      for (var j = offsetBuffer; j < nextOffsetBuffer; j++) {
        accum += float32Buffer[j];
        count++;
      }
      var avg = count > 0 ? accum / count : 0;
      var clamped = Math.max(-1, Math.min(1, avg));
      out[offsetResult] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
      offsetResult++;
      offsetBuffer = nextOffsetBuffer;
    }
    return out;
  }

  function bytesToBase64(uint8Arr) {
    var bin = "";
    var chunkSize = 0x8000;
    for (var i = 0; i < uint8Arr.length; i += chunkSize) {
      var sub = uint8Arr.subarray(i, Math.min(i + chunkSize, uint8Arr.length));
      bin += String.fromCharCode.apply(null, sub);
    }
    return btoa(bin);
  }

  function base64ToInt16(b64) {
    var bin = atob(b64);
    var len = bin.length;
    var bytes = new Uint8Array(len);
    for (var i = 0; i < len; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    return new Int16Array(bytes.buffer, bytes.byteOffset, Math.floor(bytes.byteLength / 2));
  }

  function stopPlaybackQueue() {
    for (var i = 0; i < state.scheduledSources.length; i++) {
      try {
        state.scheduledSources[i].stop();
      } catch (_) {}
    }
    state.scheduledSources = [];
    if (state.outAudioCtx) {
      state.nextPlayTime = state.outAudioCtx.currentTime;
    }
  }

  function enqueuePcm24k(b64Data) {
    if (!state.outAudioCtx) {
      var AC = window.AudioContext || window.webkitAudioContext;
      state.outAudioCtx = new AC({ sampleRate: OUT_PCM_RATE });
      state.nextPlayTime = state.outAudioCtx.currentTime;
    }
    if (state.outAudioCtx.state === "suspended") {
      state.outAudioCtx.resume().catch(function () {});
    }
    var pcm16 = base64ToInt16(b64Data);
    if (!pcm16.length) return;
    var audioBuf = state.outAudioCtx.createBuffer(1, pcm16.length, OUT_PCM_RATE);
    var chData = audioBuf.getChannelData(0);
    for (var i = 0; i < pcm16.length; i++) {
      chData[i] = pcm16[i] / 32768;
    }
    var src = state.outAudioCtx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(state.outAudioCtx.destination);
    var now = state.outAudioCtx.currentTime;
    var startAt = Math.max(now + 0.02, state.nextPlayTime);
    src.start(startAt);
    state.nextPlayTime = startAt + audioBuf.duration;
    state.scheduledSources.push(src);
    src.onended = function () {
      var idx = state.scheduledSources.indexOf(src);
      if (idx >= 0) state.scheduledSources.splice(idx, 1);
    };
  }

  function submitBriefPayload(payload) {
    return fetch(API_BASE + "/api/voice/brief", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).then(function (r) {
      return r.json().then(function (d) {
        return { ok: r.ok && d && d.ok, status: r.status, data: d };
      });
    });
  }

  function handleToolCall(toolCall) {
    var calls = (toolCall && toolCall.functionCalls) || [];
    calls.forEach(function (fc) {
      if (fc.name !== "submit_technical_brief") return;
      var args = fc.args || {};
      if (fieldName && args.contactName) fieldName.value = String(args.contactName);
      if (fieldEmail && args.contactEmail) fieldEmail.value = String(args.contactEmail);
      if (fieldStack && args.techStack) fieldStack.value = String(args.techStack);
      if (fieldBudget && args.budgetTimeline) fieldBudget.value = String(args.budgetTimeline);
      if (fieldSummary && args.projectSummary) fieldSummary.value = String(args.projectSummary);

      var lang = langSel ? langSel.value : DEFAULT_LANG;
      var payload = {
        sessionId: state.sessionId,
        brand: BRAND,
        language: lang,
        contactName: args.contactName || (fieldName ? fieldName.value : ""),
        contactEmail: args.contactEmail || (fieldEmail ? fieldEmail.value : ""),
        techStack: args.techStack || (fieldStack ? fieldStack.value : ""),
        budgetTimeline: args.budgetTimeline || (fieldBudget ? fieldBudget.value : ""),
        projectSummary: args.projectSummary || (fieldSummary ? fieldSummary.value : ""),
        transcript: state.transcriptLines.join("\n").slice(-3800),
      };

      submitBriefPayload(payload)
        .then(function (res) {
          state.briefSubmitted = Boolean(res.ok);
          if (briefStatus) {
            briefStatus.textContent = res.ok
              ? "Đã gửi bản đặc tả kỹ thuật (" + res.data.briefId + ") trực tiếp về cho Khoa Phan."
              : "Không thể tự gửi brief (" + (res.data && res.data.error ? res.data.error : "HTTP " + res.status) + ") — vui lòng bấm nút Gửi bên dưới.";
          }
          if (state.ws && state.ws.readyState === WebSocket.OPEN) {
            state.ws.send(
              JSON.stringify({
                toolResponse: {
                  functionResponses: [
                    {
                      id: fc.id,
                      name: fc.name,
                      response: res.ok
                        ? { ok: true, briefId: res.data.briefId, delivered: true }
                        : { ok: false, error: "Could not deliver brief automatically; ask visitor to submit the form below." },
                    },
                  ],
                },
              })
            );
          }
        })
        .catch(function () {
          if (briefStatus) {
            briefStatus.textContent = "Lỗi kết nối khi gửi brief tự động — vui lòng bấm nút Gửi bên dưới.";
          }
        });
    });
  }

  function handleWsMessage(rawData) {
    var parseText = function (txt) {
      var obj;
      try {
        obj = JSON.parse(txt);
      } catch (_) {
        return;
      }
      if (obj.setupComplete) {
        setStatus("live", BRAND === "argonmesh" ? "Live · Listening (Mic Active)" : "Đang kết nối · Mời bạn nói hoặc gõ câu hỏi");
        var lang = langSel ? langSel.value : DEFAULT_LANG;
        var opener =
          lang === "en" || (lang === "auto" && BRAND === "argonmesh")
            ? "Please greet the visitor briefly in 1 sentence as the AI Technical Assistant and ask what system or issue they want to discuss."
            : "Hãy chào khách ngắn gọn trong 1 câu đúng vai Trợ lý Kỹ thuật AI của Khoa Phan và hỏi khách muốn trao đổi về hệ thống hay dự án nào.";
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
          state.ws.send(JSON.stringify({ realtimeInput: { text: opener } }));
        }
        return;
      }
      if (obj.goAway) {
        appendBubble("system", "Session time limit reached by Gemini Live. Ending cleanly.");
        stopSession(true);
        return;
      }
      if (obj.toolCall) {
        handleToolCall(obj.toolCall);
      }
      var sc = obj.serverContent;
      if (!sc) return;
      if (sc.interrupted) {
        stopPlaybackQueue();
      }
      if (sc.inputTranscription && sc.inputTranscription.text) {
        appendBubble("user", sc.inputTranscription.text, true);
        resetInactivityTimer();
      }
      if (sc.outputTranscription && sc.outputTranscription.text) {
        appendBubble("ai", sc.outputTranscription.text, true);
      }
      if (sc.modelTurn && Array.isArray(sc.modelTurn.parts)) {
        for (var i = 0; i < sc.modelTurn.parts.length; i++) {
          var part = sc.modelTurn.parts[i];
          if (part.inlineData && part.inlineData.data) {
            enqueuePcm24k(part.inlineData.data);
          }
        }
      }
      if (sc.turnComplete) {
        commitTranscriptLine("user", state.currentUserBubble);
        commitTranscriptLine("ai", state.currentAiBubble);
        state.currentUserBubble = null;
        state.currentAiBubble = null;
      }
    };

    if (typeof rawData === "string") {
      parseText(rawData);
    } else if (rawData instanceof Blob) {
      rawData.text().then(parseText);
    }
  }

  function updateControls() {
    if (btnStart) btnStart.disabled = state.active;
    if (btnStop) btnStop.disabled = !state.active;
    if (btnMute) {
      btnMute.disabled = !state.active;
      btnMute.textContent = state.muted ? "Unmute Mic" : "Mute Mic";
    }
    if (textInput) textInput.disabled = !state.active;
  }

  function stopSession(sendStreamEnd) {
    state.active = false;
    if (state.countdownTimer) clearInterval(state.countdownTimer);
    if (state.inactivityTimer) clearTimeout(state.inactivityTimer);
    state.countdownTimer = null;
    state.inactivityTimer = null;
    stopPlaybackQueue();

    if (state.inProcessor) {
      try {
        state.inProcessor.disconnect();
      } catch (_) {}
      state.inProcessor = null;
    }
    if (state.inSource) {
      try {
        state.inSource.disconnect();
      } catch (_) {}
      state.inSource = null;
    }
    if (state.inAudioCtx) {
      try {
        state.inAudioCtx.close();
      } catch (_) {}
      state.inAudioCtx = null;
    }
    if (state.mediaStream) {
      state.mediaStream.getTracks().forEach(function (t) {
        t.stop();
      });
      state.mediaStream = null;
    }
    if (state.ws) {
      try {
        if (sendStreamEnd && state.ws.readyState === WebSocket.OPEN) {
          state.ws.send(JSON.stringify({ realtimeInput: { audioStreamEnd: true } }));
        }
        state.ws.close(1000, "client_stop");
      } catch (_) {}
      state.ws = null;
    }
    setStatus("idle", BRAND === "argonmesh" ? "Ready · Click Start Voice Session" : "Sẵn sàng · Bấm Bắt Đầu Trò Chuyện");
    updateControls();
  }

  function startMicCapture() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      appendBubble("system", "Microphone API unavailable — you can still type live messages below.");
      return Promise.resolve();
    }
    return navigator.mediaDevices
      .getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
      })
      .then(function (stream) {
        state.mediaStream = stream;
        var AC = window.AudioContext || window.webkitAudioContext;
        state.inAudioCtx = new AC();
        state.inSource = state.inAudioCtx.createMediaStreamSource(stream);
        state.inProcessor = state.inAudioCtx.createScriptProcessor(4096, 1, 1);
        state.inProcessor.onaudioprocess = function (ev) {
          if (!state.active || state.muted || !state.ws || state.ws.readyState !== WebSocket.OPEN) return;
          var inputFloat = ev.inputBuffer.getChannelData(0);
          var pcm16 = downsampleTo16k(inputFloat, state.inAudioCtx.sampleRate);
          var b64 = bytesToBase64(new Uint8Array(pcm16.buffer, pcm16.byteOffset, pcm16.byteLength));
          state.ws.send(
            JSON.stringify({
              realtimeInput: {
                audio: {
                  mimeType: "audio/pcm;rate=16000",
                  data: b64,
                },
              },
            })
          );
        };
        state.inSource.connect(state.inProcessor);
        state.inProcessor.connect(state.inAudioCtx.destination);
      })
      .catch(function () {
        appendBubble("system", "Microphone permission denied — continuing in live text + AI voice output mode.");
      });
  }

  function startSession() {
    if (state.active) return;
    setStatus("connecting", BRAND === "argonmesh" ? "Requesting short-lived token..." : "Đang cấp phiên bảo mật ngắn hạn...");
    if (btnStart) btnStart.disabled = true;

    var lang = langSel ? langSel.value : DEFAULT_LANG;
    fetch(API_BASE + "/api/voice/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ brand: BRAND, language: lang }),
    })
      .then(function (resp) {
        return resp.json().then(function (data) {
          if (!resp.ok || !data || !data.ok) {
            throw new Error((data && data.error) || "HTTP " + resp.status);
          }
          return data;
        });
      })
      .then(function (tok) {
        state.sessionId = tok.sessionId || "vses";
        state.remainingSec = Number(tok.maxSessionSeconds || 300);
        if (timerText) timerText.textContent = formatTimer(state.remainingSec);

        return startMicCapture().then(function () {
          var fullWsUrl = tok.wsUrl + "?access_token=" + encodeURIComponent(tok.token);
          var ws = new WebSocket(fullWsUrl);
          state.ws = ws;
          state.active = true;
          state.muted = false;
          updateControls();

          ws.onopen = function () {
            ws.send(JSON.stringify({ setup: { model: tok.model || "models/gemini-4-live" } }));
            resetInactivityTimer();
            state.countdownTimer = setInterval(function () {
              state.remainingSec -= 1;
              if (timerText) timerText.textContent = formatTimer(state.remainingSec);
              if (state.remainingSec <= 0) {
                appendBubble("system", "5-minute session window completed. You can submit or edit the brief below.");
                stopSession(true);
              }
            }, 1000);
          };

          ws.onmessage = function (ev) {
            handleWsMessage(ev.data);
          };

          ws.onerror = function () {
            appendBubble("system", "WebSocket connection error. You can still submit your brief directly using the form below.");
          };

          ws.onclose = function (ev) {
            if (state.active) {
              appendBubble("system", "Live voice session closed (code " + ev.code + ").");
              stopSession(false);
            }
          };
        });
      })
      .catch(function (err) {
        appendBubble("system", "Could not start live voice session: " + err.message);
        stopSession(false);
      });
  }

  if (btnStart) {
    btnStart.addEventListener("click", startSession);
  }
  if (btnStop) {
    btnStop.addEventListener("click", function () {
      stopSession(true);
    });
  }
  if (btnMute) {
    btnMute.addEventListener("click", function () {
      state.muted = !state.muted;
      if (state.muted && state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ realtimeInput: { audioStreamEnd: true } }));
      }
      updateControls();
    });
  }
  if (textForm && textInput) {
    textForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var msg = textInput.value.trim();
      if (!msg || !state.active || !state.ws || state.ws.readyState !== WebSocket.OPEN) return;
      appendBubble("user", msg, false);
      commitTranscriptLine("user", state.currentUserBubble);
      state.currentUserBubble = null;
      state.ws.send(JSON.stringify({ realtimeInput: { text: msg } }));
      textInput.value = "";
      resetInactivityTimer();
    });
  }
  if (briefForm) {
    briefForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var summary = fieldSummary ? fieldSummary.value.trim() : "";
      if (summary.length < 6) {
        if (briefStatus) briefStatus.textContent = "Vui lòng nhập tóm tắt yêu cầu (tối thiểu 6 ký tự).";
        return;
      }
      if (briefStatus) briefStatus.textContent = "Đang gửi bản đặc tả kỹ thuật...";
      submitBriefPayload({
        sessionId: state.sessionId,
        brand: BRAND,
        language: langSel ? langSel.value : DEFAULT_LANG,
        contactName: fieldName ? fieldName.value.trim() : "",
        contactEmail: fieldEmail ? fieldEmail.value.trim() : "",
        techStack: fieldStack ? fieldStack.value.trim() : "",
        budgetTimeline: fieldBudget ? fieldBudget.value.trim() : "",
        projectSummary: summary,
        transcript: state.transcriptLines.join("\n").slice(-3800),
      })
        .then(function (res) {
          if (briefStatus) {
            briefStatus.textContent = res.ok
              ? "Đã tiếp nhận (" + res.data.briefId + ") — Khoa Phan sẽ phản hồi chi tiết bằng văn bản trong 2–4 giờ."
              : "Lỗi gửi: " + ((res.data && res.data.error) || "HTTP " + res.status);
          }
        })
        .catch(function () {
          if (briefStatus) briefStatus.textContent = "Không thể kết nối máy chủ — vui lòng gửi email trực tiếp tới khoa@khoaphan.dev.";
        });
    });
  }

  window.addEventListener("beforeunload", function () {
    if (state.active) stopSession(true);
  });

  updateControls();
})();
