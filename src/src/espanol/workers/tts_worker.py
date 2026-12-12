"""Worker syntezy mowy (Piper). Uruchamiany w środowisku silnika (venv).
Protokół: JSON w jednej linii na stdin -> JSON w jednej linii na stdout."""
import io
import json
import os
import sys
import wave


def _num(req, key):
    v = req.get(key)
    return float(v) if isinstance(v, (int, float)) else None


def main():
    voices_dir = sys.argv[1]
    from piper import PiperVoice, SynthesisConfig
    cache = {}

    def voice(name):
        if name not in cache:
            path = os.path.join(voices_dir, name + ".onnx")
            cache[name] = PiperVoice.load(path)
        return cache[name]

    kokoro = {}

    def kokoro_model(model_dir):
        if model_dir not in kokoro:
            from kokoro_onnx import Kokoro
            kokoro[model_dir] = Kokoro(os.path.join(model_dir, "kokoro-v1.0.onnx"),
                                       os.path.join(model_dir, "voices-v1.0.bin"))
        return kokoro[model_dir]

    def kokoro_wav(req):
        """Kokoro zwraca float32 (24 kHz) — zapis jako 16-bit PCM mono, jak nagrania Piper."""
        import numpy as np
        k = kokoro_model(req["model_dir"])
        samples, rate = k.create(req["text"], voice=req["voice"], speed=float(req.get("speed", 1.0)),
                                 lang=req.get("lang", "es"))
        pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        tmp = req["out"] + ".part"
        with wave.open(tmp, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        os.replace(tmp, req["out"])

    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        try:
            req = json.loads(line)
            if req.get("cmd") == "load" and req.get("engine") == "kokoro":
                k = kokoro_model(req["model_dir"])
                if req.get("warm"):
                    k.create("Hola.", voice="em_alex", speed=1.0, lang="es")
                print(json.dumps({"ok": True}), flush=True)
                continue
            if req.get("engine") == "kokoro":
                kokoro_wav(req)
                print(json.dumps({"ok": True, "path": req["out"]}), flush=True)
                continue
            if req.get("cmd") == "load":          # rozgrzewanie: model do pamięci + jedno przebiegnięcie ONNX
                v = voice(req["voice"])
                if req.get("warm"):
                    with wave.open(io.BytesIO(), "wb") as wf:
                        v.synthesize_wav("Hola.", wf)
                print(json.dumps({"ok": True}), flush=True)
                continue
            v = voice(req["voice"])
            # None = wartość z pliku .onnx.json modelu (Piper 1.8.0 sam ją wtedy bierze)
            cfg = SynthesisConfig(speaker_id=req.get("speaker"), length_scale=_num(req, "length_scale"),
                                  noise_scale=_num(req, "noise_scale"), noise_w_scale=_num(req, "noise_w_scale"))
            tmp = req["out"] + ".part"
            with wave.open(tmp, "wb") as wf:
                v.synthesize_wav(req["text"], wf, syn_config=cfg)
            os.replace(tmp, req["out"])
            print(json.dumps({"ok": True, "path": req["out"]}), flush=True)
        except Exception as e:  # noqa
            print(json.dumps({"ok": False, "error": str(e)}), flush=True)


if __name__ == "__main__":
    main()
