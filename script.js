// =========================================================
// ACCESSEASE - hands-free voice loop
// tap once -> app speaks -> mic opens by itself -> silence ends the turn
// =========================================================

const API = location.protocol === "file:" ? "http://127.0.0.1:5000" : "";

const NO_SPEECH_MS = 10000;   // nobody spoke -> gentle "I'm still here"
const MAX_RECORD_MS = 30000;

let sessionId = null;
let lang = "ta-IN";
let silenceMs = 2500;
let stream = null, audioCtx = null, analyser = null;
let player = null;
let running = false;
let activeListen = null;      // lets helper text input end the current listen
let errors = 0;

const $ = id => document.getElementById(id);

const LABELS = {
    "ta-IN": { speaking: "பேசுகிறது…", listening: "கேட்கிறது… பேசுங்கள்", thinking: "யோசிக்கிறது… சற்று காத்திருங்கள்" },
    "en-IN": { speaking: "Speaking…", listening: "Listening… please speak", thinking: "Thinking… please wait" },
};

function setState(name) {
    $("orb").className = "orb " + name;
    $("state").textContent = (LABELS[lang] || LABELS["en-IN"])[name] || "";
    if (name !== "listening") $("orb").style.setProperty("--lvl", 0);
}

// ---------------------------------------------------------
// START (needs one user gesture so the browser allows audio)
// ---------------------------------------------------------

async function begin() {
    if (running) return;
    running = true;
    player = new Audio();                       // unlocked by this tap
    player.play().catch(() => {});

    try {
        stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
    } catch (e) {
        running = false;
        alert("Microphone permission is needed. Please allow it in the browser and tap again.\n" +
              "மைக்ரோஃபோன் அனுமதி தேவை.");
        return;
    }

    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    audioCtx.resume();
    analyser = audioCtx.createAnalyser();
    analyser.fftSize = 1024;
    audioCtx.createMediaStreamSource(stream).connect(analyser);

    $("start").hidden = true;
    $("app").hidden = false;
    $("cards").innerHTML = "";
    $("you").textContent = "";
    sessionId = null;
    errors = 0;

    await conversation({ start: true });
}

function endSession() {
    running = false;
    stream?.getTracks().forEach(t => t.stop());
    audioCtx?.close();
    stream = audioCtx = analyser = null;
    setTimeout(() => { $("start").hidden = false; }, 4000);   // tap again for a new conversation
}

// ---------------------------------------------------------
// ONE LOOP: send -> speak reply -> listen -> send ...
// ---------------------------------------------------------

async function conversation(first) {
    let payload = first;
    while (running) {
        let reply;
        try {
            reply = await sendTurn(payload);
            errors = 0;
        } catch (e) {
            console.error(e);
            if (++errors >= 3) {
                showCaption("Connection problem. Please tap the screen to try again.");
                await speakBrowser("Connection problem. Please try again later.");
                return endSession();
            }
            payload = { silence: true };
            await speakBrowser(lang === "ta-IN" ? "இணைப்பில் சிக்கல். மறுபடி முயற்சிக்கிறேன்." : "Connection problem. Trying again.");
            continue;
        }

        sessionId = reply.session_id;
        lang = reply.lang || lang;
        silenceMs = reply.silence_ms || silenceMs;

        if (reply.transcript) $("you").textContent = "You: " + reply.transcript;
        showCaption(reply.reply);
        renderCards(reply);

        setState("speaking");
        await playReply(reply);

        if (reply.done) return endSession();
        if (!running) return;

        const heard = await listen();
        payload = heard.text ? { text: heard.text }
                : heard.blob ? { audio: heard.blob }
                : { silence: true };
    }
}

async function sendTurn({ start, silence, text, audio }) {
    setState("thinking");
    const stopTone = startThinkingTone();
    try {
        const form = new FormData();
        if (sessionId) form.append("session_id", sessionId);
        if (start) form.append("start", "1");
        if (silence) form.append("silence", "1");
        if (text) form.append("text", text);
        if (audio) {
            const ext = (audio.type || "").includes("mp4") ? "mp4" : "webm";
            form.append("audio", audio, "recording." + ext);
        }
        const ctl = new AbortController();
        const killer = setTimeout(() => ctl.abort(), 90000);
        const res = await fetch(API + "/api/turn", { method: "POST", body: form, signal: ctl.signal })
            .finally(() => clearTimeout(killer));
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Request failed");
        return data;
    } finally {
        stopTone();
    }
}

// ---------------------------------------------------------
// SPEAKING
// ---------------------------------------------------------

function playReply(reply) {
    if (!reply.audio) return speakBrowser(reply.reply);   // Sarvam failed -> browser voice
    return new Promise(resolve => {
        const bytes = Uint8Array.from(atob(reply.audio), c => c.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], { type: reply.content_type || "audio/wav" }));
        const finish = () => { URL.revokeObjectURL(url); resolve(); };
        player.onended = finish;
        player.onerror = () => speakBrowser(reply.reply).then(finish);
        player.src = url;
        player.play().catch(() => speakBrowser(reply.reply).then(finish));
    });
}

function speakBrowser(text) {
    return new Promise(resolve => {
        if (!("speechSynthesis" in window)) return resolve();
        const u = new SpeechSynthesisUtterance(text);
        u.lang = lang;
        u.rate = 0.85;
        u.onend = u.onerror = () => resolve();
        speechSynthesis.cancel();
        speechSynthesis.speak(u);
    });
}

// Soft tick while the server works (hospital search can take a few seconds),
// so a blind user knows the app has not frozen.
function startThinkingTone() {
    let stopped = false;
    const timer = setInterval(() => {
        if (stopped || !audioCtx) return;
        const osc = audioCtx.createOscillator(), gain = audioCtx.createGain();
        osc.frequency.value = 520;
        gain.gain.setValueAtTime(0.05, audioCtx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + 0.25);
        osc.connect(gain).connect(audioCtx.destination);
        osc.start();
        osc.stop(audioCtx.currentTime + 0.26);
    }, 1800);
    return () => { stopped = true; clearInterval(timer); };
}

// ---------------------------------------------------------
// LISTENING with voice-activity detection
// Waits `silenceMs` of quiet after speech, so slow speakers are not cut off.
// ---------------------------------------------------------

function listen() {
    return new Promise(resolve => {
        setState("listening");

        const mime = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4"]
            .find(t => window.MediaRecorder && MediaRecorder.isTypeSupported(t));
        const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : {});
        const chunks = [];
        rec.ondataavailable = e => e.data && e.data.size && chunks.push(e.data);

        const buf = new Float32Array(analyser.fftSize);
        const t0 = performance.now();
        let noise = 0, calib = 0, voiceMs = 0, heard = false, lastVoice = t0, done = false, forcedText = null;

        const finish = why => {
            if (done) return;
            done = true;
            clearInterval(timer);
            activeListen = null;
            rec.onstop = () => {
                if (why === "text") resolve({ text: forcedText });
                else if (why === "speech") resolve({ blob: new Blob(chunks, { type: rec.mimeType || "audio/webm" }) });
                else resolve({});
            };
            rec.state !== "inactive" ? rec.stop() : rec.onstop();
        };

        activeListen = text => { forcedText = text; finish("text"); };

        const timer = setInterval(() => {
            analyser.getFloatTimeDomainData(buf);
            let sum = 0;
            for (const v of buf) sum += v * v;
            const rms = Math.sqrt(sum / buf.length);
            const now = performance.now(), elapsed = now - t0;

            $("orb").style.setProperty("--lvl", Math.min(1, rms * 12));

            if (elapsed < 400) {                         // measure room noise first
                noise += rms; calib++;
                return;
            }
            const floor = Math.min(0.03, noise / Math.max(1, calib));
            const threshold = Math.max(0.02, floor * 2.5);

            if (rms > threshold) {
                voiceMs += 50;
                lastVoice = now;
                if (voiceMs >= 250) heard = true;
            } else if (heard && now - lastVoice > silenceMs) {
                finish("speech");
            }
            if (!heard && elapsed > NO_SPEECH_MS) finish("silence");
            if (elapsed > MAX_RECORD_MS) finish(heard ? "speech" : "silence");
        }, 50);

        rec.start(250);
    });
}

// ---------------------------------------------------------
// SCREEN (for sighted helpers; the app never depends on it)
// ---------------------------------------------------------

function showCaption(text) {
    $("caption").textContent = text;
}

function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
}

function safeLink(href, label) {
    try {
        const u = new URL(href);
        if (!["http:", "https:"].includes(u.protocol)) return null;
        const a = el("a", "", label);
        a.href = u.href; a.target = "_blank"; a.rel = "noopener noreferrer";
        return a;
    } catch { return null; }
}

function renderCards(reply) {
    const box = $("cards");
    if (reply.appointment) {
        const a = reply.appointment, c = el("div", "card ok");
        c.append(el("span", "tag", "DEMO APPOINTMENT · " + a.reference),
                 el("h3", "", a.hospital),
                 el("p", "", `${a.name} · ${a.date} · ${a.time}`),
                 el("p", "", "Simulated booking, not a real hospital appointment."));
        box.replaceChildren(c);
    } else if (reply.hospital) {
        const h = reply.hospital, c = el("div", "card");
        c.append(el("span", "tag", (h.hospital_type || "HOSPITAL").toUpperCase()),
                 el("h3", "", h.name),
                 el("p", "", h.address || h.location || ""));
        if (h.phone) c.append(el("p", "", "Phone: " + h.phone));
        const link = h.source_url && safeLink(h.source_url, "View source");
        if (link) c.append(el("p", "").appendChild(link) && link.parentNode);
        box.replaceChildren(c);
    } else if (["emergency", "location", "hospital_type"].includes(reply.stage) && reply.stage === "emergency") {
        const c = el("div", "card");
        c.append(el("span", "tag", "EMERGENCY"), el("h3", "", "Call 108"));
        box.replaceChildren(c);
    }
}

// ---------------------------------------------------------
// WIRING
// ---------------------------------------------------------

$("start").addEventListener("click", begin);
$("start").addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") begin(); });
$("restart").addEventListener("click", () => location.reload());

$("helperText").addEventListener("keydown", e => {
    if (e.key !== "Enter") return;
    const text = e.target.value.trim();
    if (text && activeListen) { activeListen(text); e.target.value = ""; }
});