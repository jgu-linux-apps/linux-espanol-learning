"""Synteza mowy bez Pipera i GTK: dostępność głosów, fallback eSpeak, parametry, tempo, tekst, cache, przerwy."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import wave
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from espanol import speech  # noqa: E402
from espanol.bot import SentenceStream  # noqa: E402

RATE = 22050


def write_wav(path, seconds, rate=RATE):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(rate * seconds))


def duration(path):
    with wave.open(path, "rb") as w:
        return w.getnframes() / w.getframerate()


class DB(dict):
    def get(self, k, d=None):
        return super().get(k, d)


class FakeWorker:
    """Udaje worker Piper: zapisuje 1 s „mowy” i zapamiętuje żądania."""

    def __init__(self):
        self.requests = []

    def request(self, obj):
        self.requests.append(obj)
        if "out" in obj:
            write_wav(obj["out"], 1.0)
        return {"ok": True}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.voices = os.path.join(self.tmp, "voices")
        self.cache = os.path.join(self.tmp, "cache")
        os.makedirs(self.voices)
        os.makedirs(self.cache)
        self.patches = [mock.patch.object(speech, "VOICES", self.voices),
                        mock.patch.object(speech, "TTS_CACHE", self.cache),
                        mock.patch.object(speech, "engine_installed", lambda: True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp)

    def add_voice(self, key, inference=None, speakers=None):
        name = speech.voice_info(key)[0]
        open(os.path.join(self.voices, name + ".onnx"), "wb").close()
        cfg = {"inference": inference if inference is not None else
               {"noise_scale": 0.5, "length_scale": 1.0, "noise_w": 0.333}}
        if speakers:
            cfg["speaker_id_map"] = speakers
        with open(os.path.join(self.voices, name + ".onnx.json"), "w") as f:
            json.dump(cfg, f)

    def speech(self, **db):
        sp = speech.Speech(DB(**db))
        sp._tts = FakeWorker()
        return sp


class VoiceAvailability(Base):
    def test_single_voice_keeps_piper(self):
        self.add_voice("m")                      # sharvard brak
        self.assertTrue(speech.voices_installed())
        self.assertFalse(speech.all_voices_installed())
        self.assertEqual(speech.pick_voice("f"), "m")
        sp = self.speech(voice="f")
        sp.synth("Hola")
        self.assertEqual(sp.engine, "piper")
        self.assertEqual(sp._tts.requests[0]["voice"], "es_ES-davefx-medium")

    def test_only_female_voice(self):
        self.add_voice("f", speakers={"M": 0, "F": 1})
        self.assertEqual(speech.pick_voice("m"), "f")

    def test_no_voices(self):
        self.assertFalse(speech.voices_installed())
        self.assertIsNone(speech.pick_voice("m"))
        with mock.patch.object(speech.shutil, "which", lambda _n: None):
            sp = self.speech()
            self.assertFalse(sp.tts_available())
            self.assertIsNone(sp.active_engine())
            with self.assertRaises(RuntimeError):
                sp.synth("Hola")

    def test_espeak_fallback_only_without_piper_voices(self):
        calls, told = [], []

        def run(args, check):
            calls.append(args)
            write_wav(args[args.index("-w") + 1], 0.5)
        with mock.patch.object(speech.shutil, "which", lambda _n: "/usr/bin/espeak-ng"), \
                mock.patch.object(speech.subprocess, "run", run):
            sp = self.speech()
            sp.on_fallback = lambda: told.append(1)
            self.assertEqual(sp.active_engine(), "espeak")
            sp.synth("Hola")
            sp.synth("Adiós")
            self.assertEqual(sp.engine, "espeak")
            self.assertEqual(calls[0][:3], ["espeak-ng", "-v", "es"])   # Spanish_(Spain)
            self.assertEqual(told, [1])                                 # komunikat tylko raz
            self.add_voice("m")
            self.assertEqual(sp.active_engine(), "piper")


class Params(Base):
    def test_params_from_model_config(self):
        self.add_voice("m")
        self.assertEqual(speech.voice_params("es_ES-davefx-medium"),
                         {"noise_scale": 0.5, "noise_w": 0.333, "length_scale": 1.0})
        sp = self.speech(voice="m")
        sp.synth("Hola")
        r = sp._tts.requests[0]
        self.assertEqual((r["noise_scale"], r["noise_w_scale"], r["length_scale"]), (0.5, 0.333, 1.0))

    def test_missing_params_use_piper_defaults(self):
        self.add_voice("es_carlfm", inference={})
        self.assertEqual(speech.voice_params("es_ES-carlfm-x_low"), speech.PIPER_DEFAULTS)
        self.assertEqual(speech.voice_params("nie-ma-takiego"), speech.PIPER_DEFAULTS)

    def test_sharvard_speaker(self):
        self.add_voice("f", speakers={"M": 0, "F": 1})
        sp = self.speech(voice="f")
        sp.synth("Hola")
        self.assertEqual(sp._tts.requests[0]["speaker"], 1)


class Tempo(unittest.TestCase):
    def test_normal_keeps_user_setting(self):
        for base in (0.85, 1.0, 1.15, 1.3):
            self.assertEqual(speech.speed_for(base, False), base)

    def test_slow_capped(self):
        self.assertEqual(speech.speed_for(1.0, True), 1.35)
        self.assertEqual(speech.speed_for(1.3, True), speech.SLOW_MAX)
        self.assertLessEqual(speech.SLOW_MAX, 1.4)

    def test_slow_never_faster_than_setting(self):
        self.assertEqual(speech.speed_for(1.5, True), 1.5)


class ShortPhrases(Base):
    def test_no_extra_slowdown_for_short_phrases(self):
        self.add_voice("m")
        sp = self.speech(voice="m", tts_scale=1.0)
        sp.synth("la biblioteca")
        sp.synth("Vivo en Madrid con mi familia")
        self.assertEqual([r["length_scale"] for r in sp._tts.requests], [1.0, 1.0])


class CleanText(unittest.TestCase):
    def c(self, t):
        return speech.clean_for_tts(t)

    def test_emoji_and_markdown(self):
        self.assertEqual(self.c("¡Hola! 😀 **Muy** bien 👍🏽"), "¡Hola! Muy bien")
        self.assertEqual(self.c("*Vale*, `ok`"), "Vale, ok")
        self.assertEqual(self.c("- Tengo un perro"), "Tengo un perro")

    def test_quotes_and_brackets(self):
        self.assertEqual(self.c('Se dice "gracias" (thank you).'), "Se dice gracias, thank you.")
        self.assertEqual(self.c("Me llamo «Paco»."), "Me llamo Paco.")
        self.assertEqual(self.c("No pasa nada (de verdad), tranquilo."), "No pasa nada, de verdad, tranquilo.")

    def test_abbreviations(self):
        self.assertEqual(self.c("El Sr. García y la Sra. López."), "El señor García y la señora López.")
        self.assertEqual(self.c("Ud. es muy amable."), "Usted es muy amable.")
        self.assertEqual(self.c("Frutas, p. ej. manzanas."), "Frutas, por ejemplo manzanas.")
        self.assertEqual(self.c("Vivo en EE. UU."), "Vivo en Estados Unidos")

    def test_numbers_and_symbols(self):
        self.assertEqual(self.c("Cuesta 1.500 €."), "Cuesta 1500 euros.")
        self.assertEqual(self.c("El 20 % de la clase."), "El 20 por ciento de la clase.")
        self.assertEqual(self.c("Son las 10:30."), "Son las 10:30.")

    def test_punctuation(self):
        self.assertEqual(self.c("¡¡Hola!!! ¿Qué tal??"), "¡Hola! ¿Qué tal?")
        self.assertEqual(self.c("Pues..."), "Pues…")

    def test_meaning_kept(self):
        for t in ("¿Y tú, dónde vives?", "Me gusta el café.", "L'Hospitalet está cerca."):
            self.assertEqual(self.c(t), t)

    def test_never_empty(self):
        self.assertEqual(self.c("👍"), "👍")


class Stream(unittest.TestCase):
    def run_stream(self, *chunks):
        ss, out = SentenceStream(), []
        for ch in chunks:
            out += ss.feed(ch)
        return out + ss.finish()

    def test_abbreviation_does_not_split(self):
        self.assertEqual(self.run_stream("<es>El Sr. García trabaja aquí. ¿Y tú?</es>"),
                         ["El Sr. García trabaja aquí.", "¿Y tú?"])

    def test_streamed_in_pieces(self):
        self.assertEqual(self.run_stream("<es>Hola. La Dra. ", "Ruiz es simpática. ¿Vale?</es>"),
                         ["Hola.", "La Dra. Ruiz es simpática.", "¿Vale?"])

    def test_example_and_initials(self):
        self.assertEqual(self.run_stream("<es>Come fruta, p. ej. manzanas. J. López vive aquí.</es>"),
                         ["Come fruta, p. ej. manzanas.", "J. López vive aquí."])

    def test_normal_sentences_still_split(self):
        self.assertEqual(self.run_stream("<es>Vivo en Madrid. Me gusta mucho. ¿Y a ti?</es>"),
                         ["Vivo en Madrid.", "Me gusta mucho.", "¿Y a ti?"])


class CacheAndPauses(Base):
    def test_first_and_next_sentence_are_separate_files(self):
        self.add_voice("m")
        sp = self.speech(voice="m")
        first = sp.synth("Hola.", **speech.sentence_padding(0))
        nxt = sp.synth("Hola.", **speech.sentence_padding(1))
        alone = sp.synth("Hola.")
        self.assertEqual(len(sp._tts.requests), 1)        # jedna synteza, trzy warianty ciszy
        self.assertEqual(len({first, nxt, alone}), 3)
        self.assertAlmostEqual(duration(first), 1.0 + speech.LEAD_FIRST + speech.TAIL_SENTENCE, places=2)
        self.assertAlmostEqual(duration(nxt), 1.0 + speech.LEAD_NEXT + speech.TAIL_SENTENCE, places=2)
        self.assertAlmostEqual(duration(alone), 1.0 + speech.LEAD_FIRST + speech.TAIL, places=2)
        # ponowne użycie z cache: ten sam plik, ta sama długość, bez nowej syntezy
        self.assertEqual(sp.synth("Hola.", **speech.sentence_padding(0)), first)
        self.assertAlmostEqual(duration(first), 1.0 + speech.LEAD_FIRST + speech.TAIL_SENTENCE, places=2)
        self.assertEqual(len(sp._tts.requests), 1)

    def test_cache_key_depends_on_parameters(self):
        self.add_voice("m")
        self.add_voice("f", speakers={"M": 0, "F": 1})
        a = self.speech(voice="m").synth("Hola.")
        b = self.speech(voice="f").synth("Hola.")
        c = self.speech(voice="m", tts_scale=1.15).synth("Hola.")
        d = self.speech(voice="m").synth("Hola.", slow=True)
        self.assertEqual(len({a, b, c, d}), 4)
        self.assertTrue(all(os.path.basename(p).count(".") == 2 for p in (a, b, c, d)))

    def test_old_cache_untouched(self):
        old = os.path.join(self.cache, "abc.wav")
        write_wav(old, 0.2)
        self.add_voice("m")
        self.speech(voice="m").synth("Hola.")
        self.assertTrue(os.path.exists(old))

    def test_gap_between_sentences(self):
        gap = speech.TAIL_SENTENCE + speech.PLAYER_GAP + speech.LEAD_NEXT
        self.assertGreaterEqual(gap, 0.28)
        self.assertLessEqual(gap, 0.4)
        self.assertGreaterEqual(speech.LEAD_FIRST, 0.3)    # pierwsze zdanie nie ucina „¡Hola!”

    def test_variants_joined_once(self):
        self.add_voice("m")
        sp = self.speech(voice="m")
        out = sp.synth("el tío / la tía")
        self.assertEqual([r["text"] for r in sp._tts.requests], ["el tío.", "la tía."])
        self.assertAlmostEqual(duration(out), 2.0 + speech.PART_GAP + speech.LEAD_FIRST + speech.TAIL, places=2)


class KokoroEngine(Base):
    def add_kokoro(self):
        d = os.path.join(self.voices, "kokoro")
        os.makedirs(d, exist_ok=True)
        for f in speech.KOKORO_FILES:
            open(os.path.join(d, f), "wb").close()
        self.patches.append(mock.patch.object(speech, "VENV", self.tmp))
        self.patches[-1].start()
        open(os.path.join(self.tmp, ".kokoro-ok"), "w").close()

    def test_default_voice_is_kokoro_when_installed(self):
        self.add_voice("m")
        self.assertEqual(speech.chosen_voice(DB()), "m")
        self.add_kokoro()
        self.assertEqual(speech.chosen_voice(DB()), "kokoro_alex")
        self.assertEqual(speech.chosen_voice(DB(voice="f")), "f")      # wybór użytkownika zostaje

    def test_kokoro_request_and_speed(self):
        self.add_kokoro()
        sp = self.speech(tts_scale=1.0)
        self.assertEqual(sp.active_engine(), "kokoro")
        sp.synth("Bien, bien")
        sp.synth("Bien, bien", slow=True)
        r1, r2 = sp._tts.requests
        self.assertEqual((r1["engine"], r1["voice"], r1["lang"], r1["speed"]), ("kokoro", "em_alex", "es", 1.0))
        self.assertEqual(r1["text"], "Bien, bien.")
        self.assertAlmostEqual(r2["speed"], round(1 / 1.35, 3))
        self.assertEqual(sp.engine, "kokoro")

    def test_kokoro_and_piper_cache_separate(self):
        self.add_voice("m")
        self.add_kokoro()
        a = self.speech().synth("Hola.")
        b = self.speech(voice="m").synth("Hola.")
        self.assertNotEqual(a, b)

    def test_missing_kokoro_falls_back_to_piper(self):
        self.add_voice("m")
        sp = self.speech(voice="kokoro_alex")
        sp.synth("Hola")
        self.assertEqual(sp.engine, "piper")
        self.assertEqual(sp._tts.requests[0]["voice"], "es_ES-davefx-medium")

    def test_switch_to_kokoro_once(self):
        db = DB(voice="es_carlfm")
        db.set = db.__setitem__
        self.assertFalse(speech.switch_to_kokoro_once(db))        # bez Kokoro nic nie zmienia
        self.assertEqual(db["voice"], "es_carlfm")
        self.add_kokoro()
        self.assertTrue(speech.switch_to_kokoro_once(db))
        self.assertEqual((db["voice"], db["voice_before_kokoro"]), ("kokoro_alex", "es_carlfm"))
        db["voice"] = "f"                                          # późniejszy wybór użytkownika zostaje
        self.assertFalse(speech.switch_to_kokoro_once(db))
        self.assertEqual(db["voice"], "f")

    def test_preload_kokoro(self):
        self.add_kokoro()
        sp = self.speech()
        with mock.patch.object(speech.threading, "Thread") as th:
            sp.preload_tts()
            th.call_args.kwargs["target"]()
        self.assertEqual(sp._tts.requests[0]["engine"], "kokoro")
        self.assertEqual(sp._tts.requests[0]["cmd"], "load")


class Trim(unittest.TestCase):
    def test_trims_edges_keeps_middle(self):
        import array
        tmp = tempfile.mkdtemp()
        p = os.path.join(tmp, "a.wav")
        loud, quiet = array.array("h", [5000, -5000] * (RATE // 4)), array.array("h", [0] * (RATE // 2))
        with wave.open(p, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes((quiet + loud + quiet + loud + quiet).tobytes())   # 0,5 cisza | 0,5 | 0,5 | 0,5 | 0,5
        out = os.path.join(tmp, "b.wav")
        speech.pad_wav(p, 0.1, 0.1, out=out, trim=True)
        # 0,5+0,5+0,5 mowy i pauzy w środku + 2×0,05 wybrzmienia + 2×0,1 ciszy
        self.assertAlmostEqual(duration(out), 1.5 + 2 * speech.EDGE_KEEP + 0.2, delta=0.02)
        self.assertAlmostEqual(duration(p), 2.5, places=2)                    # surowy plik bez zmian
        shutil.rmtree(tmp)


class Onset(unittest.TestCase):
    """Początek wypowiedzi („Es”, „Hola”, „Sí”…): przycinanie nie może zjeść cichego narastania głoski."""

    def test_soft_attack_survives_trim_and_pad(self):
        import array
        rate = 24000
        # 0,25 s ciszy modelu, potem 60 ms cichego narastania (jak „e” albo „s”), potem głośna mowa
        quiet = array.array("h", [0] * int(rate * 0.25))
        attack = array.array("h", [int(20 + 300 * i / (rate * 0.06)) * (1 if i % 2 else -1)
                                   for i in range(int(rate * 0.06))])
        loud = array.array("h", [8000 * (1 if i % 2 else -1) for i in range(int(rate * 0.3))])
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        src, out = os.path.join(d, "a.wav"), os.path.join(d, "b.wav")
        with wave.open(src, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes((quiet + attack + loud).tobytes())
        for lead in (speech.LEAD_FIRST, speech.LEAD_NEXT):
            speech.pad_wav(src, lead=lead, tail=0.15, out=out, trim=True)
            with wave.open(out) as w:
                got = array.array("h", w.readframes(w.getnframes()))
            first = next(i for i, x in enumerate(got) if x)
            self.assertGreaterEqual(first, int(rate * lead))           # cisza lead na miejscu
            self.assertEqual(list(got[first:first + 50]), list(attack[:50]))  # pierwsza głoska w całości
            self.assertEqual(sum(1 for x in got if abs(x) >= 20), len(attack) + len(loud))


class Warmup(Base):
    def test_preload_loads_voice_without_audio(self):
        self.add_voice("f", speakers={"M": 0, "F": 1})
        sp = self.speech(voice="f")
        with mock.patch.object(speech.threading, "Thread") as th:
            sp.preload_tts()
            th.call_args.kwargs["target"]()
        self.assertEqual(sp._tts.requests, [{"cmd": "load", "voice": "es_ES-sharvard-medium", "warm": True}])
        self.assertEqual(os.listdir(self.cache), [])

    def test_no_preload_without_piper(self):
        sp = self.speech()
        with mock.patch.object(speech.threading, "Thread") as th:
            sp.preload_tts()
        th.assert_not_called()


if __name__ == "__main__":
    unittest.main()
