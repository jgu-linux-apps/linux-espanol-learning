"""Silniki mowy: synteza (Piper) i rozpoznawanie (faster-whisper),
instalowane przy pierwszym uruchomieniu do ~/.local/share/linux-espanol-learning."""
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request

from .paths import VENV, VOICES, MODELS, TTS_CACHE, HERE
from .i18n import _  # noqa: E402

PIPER_VERSION = "1.8.0"
SLOW_FACTOR = 1.35   # 🐢 „wolniej”: ok. 74% wybranego tempa
SLOW_MAX = 1.4       # górna granica — powyżej Piper „przeciąga” samogłoski
WHISPER_VERSION = "1.2.1"

# Domyślne wartości Piper 1.8.0 (piper/config.py), gdy model ich nie podaje w "inference".
PIPER_DEFAULTS = {"noise_scale": 0.667, "noise_w": 0.8, "length_scale": 1.0}

# Cisza wokół nagrań. Pierwsze (lub samodzielne) nagranie ma dłuższy wstęp, bo karta dźwiękowa
# „budzi się” i ucina początek. Kolejne zdania jednej wypowiedzi: krótki wstęp + krótki ogon +
# przerwa odtwarzacza ≈ 0,3 s ciszy (wcześniej ≈ 0,72 s).
LEAD_FIRST = 0.35
LEAD_NEXT = 0.08
TAIL = 0.25          # samodzielne nagranie (🔊, lekcje)
TAIL_SENTENCE = 0.15  # zdanie w wypowiedzi Paco
PLAYER_GAP = 0.07    # przerwa w odtwarzaczu między zdaniami (s)
EDGE_KEEP = 0.05     # tyle własnej ciszy modelu zostaje na brzegach (wybrzmienie)
EDGE_THRESHOLD = 300  # próg „ciszy” (16-bit, ≈ -40 dBFS)
PART_GAP = 0.3       # pauza między wariantami „el tío / la tía”
CACHE_VERSION = "v3"
# eSpeak NG: "es" = Spanish_(Spain) (roa/es); "es-es" wybrałby głosy MBROLA, często niezainstalowane
ESPEAK_VOICE = "es"

VOICE_FILES = {
    "m": ("es_ES-davefx-medium", "es/es_ES/davefx/medium"),
    "f": ("es_ES-sharvard-medium", "es/es_ES/sharvard/medium"),
}
# dodatkowe głosy Piper (pobierane na żądanie z Ustawień): klucz -> (plik, ścieżka, opis)
EXTRA_VOICES = {
    "es_carlfm": ("es_ES-carlfm-x_low", "es/es_ES/carlfm/x_low", _("Męski — Hiszpania (carlfm, lekki)")),
    "es_mls1": ("es_ES-mls_10246-low", "es/es_ES/mls_10246/low", _("Hiszpania (mls_10246)")),
    "es_mls2": ("es_ES-mls_9972-low", "es/es_ES/mls_9972/low", _("Hiszpania (mls_9972)")),
    "mx_ald": ("es_MX-ald-medium", "es/es_MX/ald/medium", _("Męski — Meksyk (ald)")),
    "mx_claude": ("es_MX-claude-high", "es/es_MX/claude/high", _("Żeński — Meksyk (claude, wysoka jakość)")),
}
VOICE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/{path}/{name}{ext}?download=true"

# Kokoro-82M (Apache 2.0) — naturalniejszy głos, uruchamiany przez onnxruntime jak Piper.
# Fonemy z eSpeak NG "es" (Hiszpania). Pliki modelu: wydanie kokoro-onnx (model hexgrad/Kokoro-82M v1.0).
KOKORO_VERSION = "0.4.7"
KOKORO_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/{}"
KOKORO_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")
KOKORO_VOICES = {"kokoro_alex": ("em_alex", _("Męski — Kokoro, naturalny (alex)"))}
DEFAULT_VOICE = "kokoro_alex"   # gdy użytkownik nie wybrał głosu; bez Kokoro — davefx

WHISPER_SIZES = {
    "base": (_("Szybki"), _("ok. 150 MB")),
    "small": (_("Dokładny"), _("ok. 470 MB")),
    "medium": (_("Bardzo dokładny (zalecana karta NVIDIA)"), _("ok. 1,5 GB")),
}

VENV_PY = os.path.join(VENV, "bin", "python")


# ------------------------------------------------------------------ sprzęt
def hardware():
    cores = os.cpu_count() or 2
    ram = 0
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    ram = int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    gpus = []
    vendors = {"0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel"}
    for p in glob.glob("/sys/class/drm/card[0-9]/device/vendor"):
        try:
            v = open(p).read().strip()
            gpus.append(vendors.get(v, v))
        except OSError:
            pass
    gpus = sorted(set(gpus))
    cpu = ""
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    nvidia_driver = shutil.which("nvidia-smi") is not None
    return dict(cores=cores, ram=round(ram, 1), gpus=gpus, cpu=cpu, nvidia=("NVIDIA" in gpus and nvidia_driver))


def recommend(hw):
    if hw["cores"] >= 6 and hw["ram"] >= 12:
        return "small"
    if hw["cores"] >= 4 and hw["ram"] >= 7:
        return "small" if hw["cores"] >= 8 else "base"
    return "base"


def meets_minimum(hw):
    problems = []
    if hw["cores"] < 4:
        problems.append(f"procesor ma {hw['cores']} rdzenie (minimum 4)")
    if hw["ram"] and hw["ram"] < 7.5:
        problems.append(_('pamięć RAM: {} GB (minimum 8 GB)').format(hw['ram']))
    return problems


# ------------------------------------------------------------------ stan
def engine_installed():
    if not os.path.exists(VENV_PY):
        return False
    return os.path.exists(os.path.join(VENV, ".ok"))


def voices_installed():
    """Czy jest choć jeden podstawowy głos Piper (davefx lub sharvard) — brak jednego nie wyłącza Pipera."""
    return any(voice_available(k) for k in VOICE_FILES)


def all_voices_installed():
    """Czy oba podstawowe głosy są na dysku (instalator dociąga brakujący)."""
    return all(voice_available(k) for k in VOICE_FILES)


def kokoro_dir():
    return os.path.join(VOICES, "kokoro")


def kokoro_ready():
    """Pakiet kokoro-onnx w środowisku silnika i oba pliki modelu na dysku."""
    return (os.path.exists(os.path.join(VENV, ".kokoro-ok")) and
            all(os.path.exists(os.path.join(kokoro_dir(), f)) for f in KOKORO_FILES))


def is_kokoro(key):
    return key in KOKORO_VOICES


def chosen_voice(db):
    """Głos z ustawień; bez wyboru — Kokoro, jeśli jest, inaczej davefx."""
    key = db.get("voice")
    if key:
        return key
    return DEFAULT_VOICE if kokoro_ready() else "m"


def switch_to_kokoro_once(db):
    """Jednorazowo (na profil) przełącza głos na Kokoro, gdy jest zainstalowany — także gdy wcześniej
    wybrano głos Piper. Poprzedni wybór zostaje w "voice_before_kokoro"; później decyduje użytkownik."""
    if not kokoro_ready() or db.get("kokoro_switched"):
        return False
    db.set("kokoro_switched", True)
    old = db.get("voice")
    if old and not is_kokoro(old):
        db.set("voice_before_kokoro", old)
    db.set("voice", DEFAULT_VOICE)
    return True


def pick_voice(key):
    """Głos, który naprawdę zabrzmi: wybrany, a gdy go brak — podstawowy Piper, Kokoro, potem dodatkowy Piper.
    None, gdy nie ma żadnego głosu."""
    for k in [key] + list(VOICE_FILES) + list(KOKORO_VOICES) + list(EXTRA_VOICES):
        if (k in VOICE_FILES or k in EXTRA_VOICES or k in KOKORO_VOICES) and voice_available(k):
            return k
    return None


def voice_params(name):
    """Parametry syntezy z pliku .onnx.json modelu (sekcja "inference"), jak czyta je Piper 1.8.0."""
    p = dict(PIPER_DEFAULTS)
    try:
        with open(os.path.join(VOICES, name + ".onnx.json")) as f:
            inf = json.load(f).get("inference") or {}
        for k in p:
            if isinstance(inf.get(k), (int, float)):
                p[k] = float(inf[k])
    except (OSError, ValueError):
        pass
    return p


def speaker_for(name, key):
    try:
        with open(os.path.join(VOICES, name + ".onnx.json")) as f:
            m = json.load(f).get("speaker_id_map") or {}
    except (OSError, ValueError):
        return None
    if not m:
        return None
    return m.get("F" if key == "f" else "M", 0)


def speed_for(base, slow):
    """length_scale z ustawienia użytkownika; 🐢 wolniej, ale nie ponad SLOW_MAX i nie szybciej niż ustawienie."""
    base = float(base)
    if not slow:
        return round(base, 3)
    return round(max(base, min(SLOW_MAX, base * SLOW_FACTOR)), 3)


def sentence_padding(index):
    """Cisza (lead, tail) dla zdania nr index (od 0) w wypowiedzi Paco."""
    return dict(lead=LEAD_FIRST if index == 0 else LEAD_NEXT, tail=TAIL_SENTENCE)


# ------------------------------------------------------------------ tekst
_ABBR = {
    "sr.": "señor", "sra.": "señora", "srta.": "señorita", "sres.": "señores",
    "dr.": "doctor", "dra.": "doctora", "ud.": "usted", "uds.": "ustedes", "vd.": "usted", "vds.": "ustedes",
    "d.": "don", "dña.": "doña", "prof.": "profesor", "profa.": "profesora",
    "etc.": "etcétera", "núm.": "número", "pág.": "página", "tel.": "teléfono", "avda.": "avenida",
    "c/": "calle", "aprox.": "aproximadamente",
}
# skróty, po których kropka NIE kończy zdania (SentenceStream)
ABBREVIATIONS = {k[:-1] for k in _ABBR if k.endswith(".")} | {"p", "ej", "ee", "uu"}
_MULTI_ABBR = [(r"\bp\.\s?ej\.", "por ejemplo"), (r"\bEE\.\s?UU\.", "Estados Unidos"),
               (r"\ba\.\s?m\.", "de la mañana"), (r"\bp\.\s?m\.", "de la tarde")]


def _is_emoji(ch):
    import unicodedata
    o = ord(ch)
    return (unicodedata.category(ch) in ("So", "Cs", "Co") or 0x1F000 <= o <= 0x1FAFF or 0x2600 <= o <= 0x27BF
            or o in (0x200D, 0x20E3) or 0xFE00 <= o <= 0xFE0F)


def clean_for_tts(text):
    """Lekkie przygotowanie tekstu do syntezy: bez emoji, Markdown, zbędnych cudzysłowów i nawiasów;
    skróty i symbole słownie. Treść i znaczenie zostają bez zmian."""
    import re
    t = "".join(" " if _is_emoji(c) else c for c in text)
    t = re.sub(r"`+", "", t)
    t = re.sub(r"(\*\*|__|\*|~~)(.+?)\1", r"\2", t)        # **pogrubienie**, *kursywa*, ~~skreślenie~~
    t = re.sub(r"(?m)^\s*(#+|[-*•]|\d+[.)])\s+", "", t)     # nagłówki, punktory, listy numerowane
    t = t.replace("*", " ").replace("_", " ")
    t = re.sub(r"[\"“”„«»]", "", t)                         # cudzysłowy (apostrof zostaje)
    t = re.sub(r"\s*[(\[]\s*([^)\]]*?)\s*[)\]]\s*", lambda m: f", {m.group(1)}, " if m.group(1) else " ", t)
    for pat, rep in _MULTI_ABBR:
        t = re.sub(pat, rep, t, flags=re.I)

    def abbr(m):
        w = m.group(0)
        rep = _ABBR.get(w.lower())
        if rep is None:
            return w
        return rep[0].upper() + rep[1:] if w[0].isupper() and m.start() == 0 else rep
    t = re.sub(r"(?<![\w.])(?:[A-Za-zÁÉÍÓÚÑáéíóúñ]+\.|c/)", abbr, t)
    t = re.sub(r"(\d)\s?%", r"\1 por ciento", t)
    t = re.sub(r"(\d)\s?€", r"\1 euros", t)
    t = re.sub(r"€\s?(\d+)", r"\1 euros", t)
    t = re.sub(r"(\d)\.(\d{3})\b", r"\1\2", t)               # 1.500 -> 1500 (separator tysięcy)
    t = re.sub(r"\.{3,}", "…", t)
    t = re.sub(r"([!?¡¿])\1+", r"\1", t)                    # !!! -> !
    t = re.sub(r"\s+([,.;:!?…])", r"\1", t)
    t = re.sub(r"([¡¿])\s+", r"\1", t)
    t = re.sub(r",\s*([,.;:!?…])", r"\1", t)                # „, .” po nawiasie na końcu
    t = re.sub(r"^\s*[,;:]\s*", "", t)
    t = re.sub(r"\s{2,}", " ", t).strip()
    return t or text.strip()


def voice_info(key):
    """(nazwa pliku, ścieżka w repozytorium) dla dowolnego głosu."""
    if key in VOICE_FILES:
        return VOICE_FILES[key]
    e = EXTRA_VOICES.get(key)
    return (e[0], e[1]) if e else VOICE_FILES["m"]


def voice_available(key):
    if is_kokoro(key):
        return kokoro_ready()
    return os.path.exists(os.path.join(VOICES, voice_info(key)[0] + ".onnx"))


def install_kokoro(progress, log=None):
    """Instaluje pakiet kokoro-onnx w środowisku silnika i pobiera model (ok. 355 MB). Blokujące."""
    if not os.path.exists(os.path.join(VENV, ".kokoro-ok")):
        p = subprocess.run([VENV_PY, "-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off",
                            f"kokoro-onnx=={KOKORO_VERSION}"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True)
        if log:
            for line in p.stdout.splitlines()[-5:]:
                log("  " + line[-160:])
        if p.returncode != 0:
            raise RuntimeError(_('polecenie zakończyło się błędem ({})').format(p.returncode))
        open(os.path.join(VENV, ".kokoro-ok"), "w").write("ok")
    progress(0.1)
    os.makedirs(kokoro_dir(), exist_ok=True)
    for i, f in enumerate(KOKORO_FILES):
        dest = os.path.join(kokoro_dir(), f)
        if os.path.exists(dest):
            continue
        if log:
            log(f"  {f}")
        tmp = dest + ".part"
        req = urllib.request.Request(KOKORO_URL.format(f), headers={"User-Agent": "linux-espanol-learning"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if total:
                    progress(0.1 + 0.9 * (i + got / total) / len(KOKORO_FILES))
        os.replace(tmp, dest)
    progress(1.0)


def download_voice(key, progress, done):
    """Pobiera dodatkowy głos w tle. progress(frac), done(ok, komunikat)."""
    def work():
        try:
            if is_kokoro(key):
                install_kokoro(progress)
                done(True, "")
                return
            name, path = voice_info(key)
            os.makedirs(VOICES, exist_ok=True)
            for i, ext in enumerate((".onnx.json", ".onnx")):
                dest = os.path.join(VOICES, name + ext)
                if os.path.exists(dest):
                    continue
                url = VOICE_URL.format(path=path, name=name, ext=ext)
                tmp = dest + ".part"
                req = urllib.request.Request(url, headers={"User-Agent": "linux-espanol-learning"})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        chunk = r.read(1 << 16)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if total:
                            progress((i + got / total) / 2)
                os.replace(tmp, dest)
            done(True, "")
        except Exception as e:  # noqa
            done(False, str(e))
    threading.Thread(target=work, daemon=True).start()


def whisper_ready(size):
    return os.path.exists(os.path.join(MODELS, f".ok-{size}"))


# ------------------------------------------------------------------ instalacja
class Setup:
    """Instalacja komponentów w tle. log(text), progress(frac 0..1 lub None), done(ok, msg)."""

    def __init__(self, size, cuda, log, progress, done):
        self.size, self.cuda = size, cuda
        self.log, self.progress, self.done = log, progress, done
        self.cancelled = False

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _sh(self, args, env=None):
        self.log("$ " + " ".join(os.path.basename(a) if i == 0 else a for i, a in enumerate(args)))
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        for line in p.stdout:
            line = line.rstrip()
            if line:
                self.log("  " + line[-160:])
        if p.wait() != 0:
            raise RuntimeError(_('polecenie zakończyło się błędem ({})').format(p.returncode))

    def _run(self):
        try:
            if not engine_installed():
                self.log(_("Krok 1/3: przygotowanie silnika mowy (Piper + Whisper)…"))
                self.progress(0.05)
                if not os.path.exists(VENV_PY):
                    self._sh([sys.executable, "-m", "venv", VENV])
                pip = [VENV_PY, "-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off"]
                self._sh(pip + ["--upgrade", "pip"])
                self.progress(0.15)
                self._sh(pip + [f"piper-tts=={PIPER_VERSION}", f"faster-whisper=={WHISPER_VERSION}"])
                open(os.path.join(VENV, ".ok"), "w").write("ok")
            if self.cuda and not glob.glob(os.path.join(VENV, "lib", "python*", "site-packages", "nvidia", "cudnn")):
                self.log(_("Pobieranie bibliotek CUDA dla karty NVIDIA (ok. 1 GB)…"))
                self._sh([VENV_PY, "-m", "pip", "install", "--disable-pip-version-check", "--progress-bar", "off",
                          "nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"])
            self.progress(0.4)
            self.log(_("Krok 2/3: pobieranie głosów hiszpańskich (Hiszpania)…"))
            os.makedirs(VOICES, exist_ok=True)
            items = list(VOICE_FILES.values())
            for i, (name, path) in enumerate(items):
                for ext in (".onnx.json", ".onnx"):
                    dest = os.path.join(VOICES, name + ext)
                    if os.path.exists(dest):
                        continue
                    url = VOICE_URL.format(path=path, name=name, ext=ext)
                    self.log(f"  {name}{ext}")
                    self._download(url, dest, 0.4 + 0.2 * i / len(items), 0.2 / len(items))
            if not kokoro_ready():
                self.log(_("Pobieranie naturalnego głosu Kokoro (ok. 355 MB)…"))
                install_kokoro(lambda f: self.progress(0.5 + 0.1 * f), self.log)
            self.progress(0.6)
            if whisper_ready(self.size):
                self.progress(1.0)
                self.log(_("Wszystko gotowe. ¡Vamos!"))
                self.done(True, "")
                return
            self.log(_('Krok 3/3: pobieranie modelu rozpoznawania mowy „{}” ({})… to może chwilę potrwać.').format(self.size, WHISPER_SIZES[self.size][1]))
            os.makedirs(MODELS, exist_ok=True)
            env = engine_env(self.cuda)
            code = ("import sys; from faster_whisper.utils import download_model; "
                    f"download_model({self.size!r}, cache_dir={MODELS!r}); print('gotowe')")
            self._sh([VENV_PY, "-c", code], env=env)
            open(os.path.join(MODELS, f".ok-{self.size}"), "w").write("ok")
            self.progress(1.0)
            self.log(_("Wszystko gotowe. ¡Vamos!"))
            self.done(True, "")
        except Exception as e:  # noqa
            self.log(_('BŁĄD: {}').format(e))
            self.done(False, str(e))

    def _download(self, url, dest, base, span):
        tmp = dest + ".part"
        req = urllib.request.Request(url, headers={"User-Agent": "linux-espanol-learning"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if total:
                    self.progress(base + span * got / total)
        os.replace(tmp, dest)


def engine_env(cuda=False):
    env = dict(os.environ)
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    env["HF_HUB_VERBOSITY"] = "error"
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    env["HF_HOME"] = os.path.join(MODELS, "hf")
    if cuda:
        libs = glob.glob(os.path.join(VENV, "lib", "python*", "site-packages", "nvidia", "*", "lib"))
        env["LD_LIBRARY_PATH"] = ":".join(libs + [env.get("LD_LIBRARY_PATH", "")])
    return env


_SUFFIX = {"a": "o", "as": "os", "o": "a", "os": "as"}


def speech_parts(text):
    """Warianty do przeczytania osobno: „el tío / la tía” -> ["el tío", "la tía"], „él/ella” -> ["él", "ella"],
    „nosotros/as” -> ["nosotros", "nosotras"]. Ukośnik nie jest czytany — między wariantami jest pauza."""
    import re

    def expand(m):
        w, suf = m.group(1), m.group(2)
        other = _SUFFIX[suf.lower()]
        if w.lower().endswith(other) and len(w) > len(other) + 1:
            return f"{w} / {w[:-len(other)]}{suf}"
        return m.group(0)
    t = re.sub(r"(\w+)/(as|os|a|o)\b", expand, text)
    parts = [p.strip() for p in re.split(r"(?<!\d)\s*[/\\]\s*(?!\d)", t)]
    return [p for p in parts if p] or [text.strip()]


def join_wavs(paths, out, gap=0.15, trim=False):
    """Skleja pliki WAV (te same parametry) z krótką ciszą między nimi."""
    import wave
    params, chunks = None, []
    for p in paths:
        with wave.open(p, "rb") as w:
            params = params or w.getparams()
            data = w.readframes(w.getnframes())
            chunks.append(trim_silence(data, params) if trim else data)
    frame = params.sampwidth * params.nchannels
    silence = b"\0" * (int(params.framerate * gap) * frame)
    with wave.open(out + ".part", "wb") as w:
        w.setparams(params)
        w.writeframes(silence.join(chunks))
    os.replace(out + ".part", out)


def trim_silence(data, params, keep=EDGE_KEEP, threshold=EDGE_THRESHOLD):
    """Obcina ciszę, którą model sam dodaje na początku i końcu (davefx: ok. 0,25 s z każdej strony),
    zostawiając keep sekund naturalnego wybrzmienia. Środek nagrania bez zmian. Tylko 16-bit PCM."""
    import array
    if params.sampwidth != 2 or not data:
        return data
    a = array.array("h", data[:len(data) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    ch = params.nchannels
    win = max(ch, int(params.framerate * 0.01) * ch)
    loud = [i for i in range(0, len(a), win) if max(abs(x) for x in a[i:i + win]) >= threshold]
    if not loud:
        return data
    k = int(params.framerate * keep) * ch
    start = max(0, loud[0] - k) // ch * ch
    end = min(len(a), loud[-1] + win + k) // ch * ch
    return data[start * 2:end * 2]


def pad_wav(path, lead=0.35, tail=0.25, out=None, trim=False):
    """Dodaje ciszę na początku i końcu nagrania — karta dźwiękowa „budzi się” przez
    ułamek sekundy i bez tego ucina początek krótkich słów (np. „¡Hola!”).
    out=None nadpisuje plik; inaczej zapisuje kopię z ciszą (oryginał zostaje)."""
    import wave
    dest = out or path
    try:
        with wave.open(path, "rb") as w:
            params, data = w.getparams(), w.readframes(w.getnframes())
        frame = params.sampwidth * params.nchannels
        if trim:
            data = trim_silence(data, params)
        with wave.open(dest + ".pad", "wb") as w:
            w.setparams(params)
            w.writeframes(b"\0" * (int(params.framerate * lead) * frame) + data +
                          b"\0" * (int(params.framerate * tail) * frame))
        os.replace(dest + ".pad", dest)
    except Exception:  # noqa
        if out and not os.path.exists(out):
            shutil.copyfile(path, out)


# ------------------------------------------------------------------ workery
class Worker:
    def __init__(self, args, env=None):
        self.args, self.env = args, env
        self.proc = None
        self.lock = threading.Lock()
        self.warning = None

    def _ensure(self):
        if self.proc and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(self.args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, env=self.env, bufsize=1)
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(_("silnik mowy nie uruchomił się"))
            msg = json.loads(line)
            if msg.get("warning"):
                self.warning = msg["warning"]
            if msg.get("ready"):
                break

    def request(self, obj):
        with self.lock:
            self._ensure()
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                self.proc = None
                raise RuntimeError(_("silnik mowy przerwał pracę"))
            return json.loads(line)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class Speech:
    """Fasada używana przez interfejs."""

    def __init__(self, db):
        self.db = db
        self._tts = None
        self._stt = None
        self._stt_key = None
        self.engine = None          # silnik ostatniego nagrania: "piper" albo "espeak"
        self.on_fallback = None     # wołane raz, gdy zamiast Pipera mówi eSpeak NG
        self._fallback_told = False

    # ---- synteza ----
    def piper_ready(self):
        """Czy działa silnik neuronowy (Piper lub Kokoro) z choć jednym głosem."""
        return engine_installed() and (voices_installed() or kokoro_ready())

    def tts_available(self):
        return self.piper_ready() or shutil.which("espeak-ng") is not None

    def active_engine(self):
        """Silnik, który zabrzmi przy następnej syntezie: "kokoro", "piper", "espeak" albo None."""
        if self.piper_ready():
            return "kokoro" if is_kokoro(pick_voice(chosen_voice(self.db))) else "piper"
        return "espeak" if shutil.which("espeak-ng") else None

    def _worker(self):
        if self._tts is None:
            self._tts = Worker([VENV_PY, os.path.join(HERE, "workers", "tts_worker.py"), VOICES], engine_env())
        return self._tts

    def preload_tts(self):
        """Uruchamia worker Piper i ładuje wybrany głos w tle (bez plików audio)."""
        if not self.piper_ready():
            return
        key = pick_voice(chosen_voice(self.db))
        if key is None:
            return
        req = ({"cmd": "load", "engine": "kokoro", "model_dir": kokoro_dir(), "warm": True} if is_kokoro(key)
               else {"cmd": "load", "voice": voice_info(key)[0], "warm": True})
        threading.Thread(target=lambda: self._safe(lambda: self._worker().request(req)), daemon=True).start()

    def synth(self, text, slow=False, lead=LEAD_FIRST, tail=TAIL):
        """Zwraca ścieżkę do pliku WAV (z pamięci podręcznej), z ciszą lead/tail (sekundy) wokół mowy.
        Surowe nagranie i wersja z ciszą mają osobne klucze, więc zdanie „pierwsze” i „kolejne”
        nigdy nie podmienią się w cache."""
        raw = self._synth_raw(text, slow)
        if raw.endswith(".espeak.wav"):
            return raw
        out = raw[:-len(".raw.wav")] + f".{int(round(lead * 1000))}-{int(round(tail * 1000))}.wav"
        if not os.path.exists(out):
            pad_wav(raw, lead, tail, out=out, trim=True)
        return out

    def _synth_raw(self, text, slow):
        """Nagranie bez dodanej ciszy. Klucz cache = wersja + silnik + model + mówca + parametry + tekst."""
        parts = speech_parts(text)
        voice_key = pick_voice(chosen_voice(self.db)) if self.piper_ready() else None
        if len(parts) > 1:                      # „el tío / la tía”: każdy wariant osobno, z pauzą
            subs = [self._synth_raw(p, slow) for p in parts]
            ext = ".raw.wav" if voice_key is not None else ".espeak.wav"
            h = hashlib.sha1("|".join([CACHE_VERSION, "join", str(PART_GAP)] + subs).encode()).hexdigest()[:20]
            out = os.path.join(TTS_CACHE, h + ext)
            if not os.path.exists(out):
                join_wavs(subs, out, gap=PART_GAP, trim=True)
            return out
        say = clean_for_tts(parts[0])
        if say and say[-1] not in ".!?…":
            say += "."  # pełne zdanie = stabilniejsza intonacja
        os.makedirs(TTS_CACHE, exist_ok=True)
        if voice_key is not None and is_kokoro(voice_key):
            self.engine = "kokoro"
            kv = KOKORO_VOICES[voice_key][0]
            speed = round(1.0 / speed_for(self.db.get("tts_scale", 1.0), slow), 3)   # Kokoro: >1 = szybciej
            h = hashlib.sha1("|".join(map(str, (CACHE_VERSION, "kokoro", KOKORO_VERSION, KOKORO_FILES[0], kv,
                                                speed, say))).encode()).hexdigest()[:20]
            out = os.path.join(TTS_CACHE, h + ".raw.wav")
            if os.path.exists(out):
                return out
            r = self._worker().request({"engine": "kokoro", "model_dir": kokoro_dir(), "text": say, "voice": kv,
                                        "speed": speed, "lang": "es", "out": out})
            if not r.get("ok"):
                raise RuntimeError(r.get("error"))
            return out
        if voice_key is not None:
            self.engine = "piper"
            name = voice_info(voice_key)[0]
            spk = speaker_for(name, voice_key)
            p = voice_params(name)
            length = round(p["length_scale"] * speed_for(self.db.get("tts_scale", 1.0), slow), 3)
            h = hashlib.sha1("|".join(map(str, (CACHE_VERSION, "piper", PIPER_VERSION, name, spk, length,
                                                p["noise_scale"], p["noise_w"], say))).encode()).hexdigest()[:20]
            out = os.path.join(TTS_CACHE, h + ".raw.wav")
            if os.path.exists(out):
                return out
            r = self._worker().request({"text": say, "voice": name, "speaker": spk, "length_scale": length,
                                        "noise_scale": p["noise_scale"], "noise_w_scale": p["noise_w"],
                                        "out": out})
            if not r.get("ok"):
                raise RuntimeError(r.get("error"))
            return out
        if shutil.which("espeak-ng"):
            self.engine = "espeak"
            if self.on_fallback and not self._fallback_told:
                self._fallback_told = True
                self._safe(self.on_fallback)
            rate = "120" if slow else "150"
            h = hashlib.sha1(f"{CACHE_VERSION}|espeak|{ESPEAK_VOICE}|{rate}|{say}".encode()).hexdigest()[:20]
            out = os.path.join(TTS_CACHE, h + ".espeak.wav")
            if not os.path.exists(out):
                subprocess.run(["espeak-ng", "-v", ESPEAK_VOICE, "-s", rate, "-w", out + ".part", say], check=True)
                os.replace(out + ".part", out)
            return out
        raise RuntimeError(_("Brak silnika mowy — dokończ instalację komponentów w Ustawieniach."))

    # ---- rozpoznawanie ----
    def stt_available(self):
        size = self.db.get("whisper", "small")
        return engine_installed() and whisper_ready(size)

    def transcribe(self, wav, prompt=None):
        size = self.db.get("whisper", "small")
        cuda = bool(self.db.get("cuda", False))
        key = (size, cuda)
        if self._stt is None or self._stt_key != key:
            if self._stt:
                self._stt.stop()
            self._stt = Worker([VENV_PY, os.path.join(HERE, "workers", "stt_worker.py"), MODELS, size,
                                "cuda" if cuda else "cpu"], engine_env(cuda))
            self._stt_key = key
        r = self._stt.request({"path": wav, "prompt": prompt} if prompt else {"path": wav})
        if not r.get("ok"):
            raise RuntimeError(r.get("error"))
        return r

    def preload_stt(self):
        if self.stt_available():
            threading.Thread(target=lambda: self._safe(lambda: self._ping()), daemon=True).start()

    def _ping(self):
        size = self.db.get("whisper", "small")
        cuda = bool(self.db.get("cuda", False))
        if self._stt is None:
            self._stt = Worker([VENV_PY, os.path.join(HERE, "workers", "stt_worker.py"), MODELS, size,
                                "cuda" if cuda else "cpu"], engine_env(cuda))
            self._stt_key = (size, cuda)
        self._stt.request({"cmd": "ping"})

    @staticmethod
    def _safe(fn):
        try:
            fn()
        except Exception:  # noqa
            pass

    def shutdown(self):
        for w in (self._tts, self._stt):
            if w:
                w.stop()
