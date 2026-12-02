"""House Arrest series: fixed cast in the bible (never offered to other stories), the 30-day plan and template,
scripts written scene by scene with story memory, the kids policy check (structure, length, unsafe words,
another show's terms, repetition) before any voice, Day X titles, release times, season mode (other channels
paused and restored). The AI is replaced by canned answers.
Run: .venv/bin/python -m unittest tests.test_house_arrest -v"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("STUDIO_DATA_DIR", tempfile.mkdtemp(prefix="studio-test-"))
os.environ.setdefault("STUDIO_KEYRING_SERVICE", "yt-automation-studio-tests")
os.environ.setdefault("STUDIO_OFFLINE", "1")

from studio import config, db  # noqa: E402

config.ensure_dirs()
if not (config.FONTS_DIR / "NotoSans-VF.ttf").exists():       # the bundled fonts (reference sheets are drawn)
    import shutil
    shutil.copytree(config.ROOT / "data" / "brand" / "fonts", config.FONTS_DIR, dirs_exist_ok=True)
db.migrate()
from studio import auth, channels, pipeline  # noqa: E402
from studio.creative import characters, house_arrest as ha, kids_policy, screenplay, workflow  # noqa: E402

auth.ensure_default_workspace()
channels.ensure_default()

WORDS = ["दोस्त", "घर", "खेल", "मस्ती", "टास्क", "ताला", "सुबह", "नाश्ता", "हँसी", "टीम", "जीत", "बारी", "गाना",
         "कमरा", "बगीचा", "तारे", "खिलौना", "पहेली", "दौड़", "रंग", "चित्र", "लड्डू", "कहानी", "सपना", "मदद"]
_n = [0]


def _line(speaker: str) -> dict:
    _n[0] += 1
    n = _n[0]
    w = [WORDS[(n * 7 + i * 3) % len(WORDS)] for i in range(10)]
    return {"speaker": speaker, "text": f"अरे {' '.join(w)} सच में {n} बार", "emotion": "happy", "action": ""}


def fake_generate(task, system, prompt, model, max_tokens=0, validate=None, **kw):
    if model is screenplay.Dialogue:
        import re
        scenes = []
        for m in re.finditer(r"characters ([A-Z, ]+):", prompt):
            who = [s.strip() for s in m.group(1).split(",") if s.strip()]
            scenes.append({"lines": [_line(who[i % len(who)]) for i in range(14)]})
        out = model.model_validate({"scenes": scenes})
    elif model is ha.EpisodeMeta:
        out = model.model_validate({"summary": "The kids arrived, shared beds fairly and wait for the captain."})
    else:                                    # policy review
        out = model.model_validate({"passed": True, "problems": []})
    if validate:
        validate(out)
    return out, {"provider": "test", "model": "canned"}


def kids_channel() -> int:
    return channels.create({"name": f"Kids Kahani {os.urandom(2).hex()}", "niche": "kids stories",
                            "language": "Hindi", "workflow": "animated_story", "styles": ["kids"]})


class HouseArrestTest(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(ha.ai, "generate", side_effect=fake_generate)
        self.p.start()
        self.p2 = mock.patch.object(kids_policy.ai, "generate", side_effect=fake_generate)
        self.p2.start()
        self.cid = kids_channel()
        ha.setup(self.cid, start="2026-12-02", release="17:00")

    def tearDown(self):
        self.p.stop()
        self.p2.stop()

    def test_plan_covers_thirty_days_and_votes(self):
        self.assertEqual(sorted(ha.DAYS), list(range(1, 31)))
        self.assertEqual([d for d, x in ha.DAYS.items() if x["vote"]], [7, 14, 21, 28])
        self.assertNotIn("bunty", ha.in_house(15))
        self.assertIn("dev", ha.in_house(22))
        self.assertIn("bunty", ha.in_house(30))           # everyone is back for the finale

    def test_cast_is_fixed_made_for_kids_and_kept_out_of_other_stories(self):
        st = ha.state(self.cid)
        self.assertEqual(len(st["cast"]), len(ha.CAST))
        self.assertEqual(characters.for_channel(self.cid), [])     # not offered to ordinary stories
        taala = characters.get(st["cast"]["taala"])
        self.assertEqual(taala["design"].get("mascot"), "taala_ji")
        self.assertLess(taala["voice"]["pitch"], 1.0)               # deep, heavy voice
        ha.setup(self.cid)                                          # running it again makes no second cast
        self.assertEqual(len(ha.state(self.cid)["cast"]), len(ha.CAST))

    def test_release_time_is_daily_india_time(self):
        self.assertEqual(ha.release_at(self.cid, 1), "2026-12-02T11:30:00Z")
        self.assertEqual(ha.release_at(self.cid, 30), "2026-12-31T11:30:00Z")
        self.assertEqual(ha.episode_title(7), "House Arrest | Day 7 | Pehla Vote")

    def test_script_follows_template_and_passes_policy(self):
        sp = ha.write(self.cid, 1)
        self.assertEqual([s["segment"] for s in sp["scenes"]], [t["segment"] for t in ha.TEMPLATE])
        self.assertGreaterEqual(sp["words"], kids_policy.MIN_WORDS)
        self.assertEqual(sp["thumbnail_text"], "DAY 1")
        res = kids_policy.check_script(sp, self.cid, 1, earlier=[])
        self.assertTrue(res["passed"], res["problems"])

    def test_policy_rejects_other_show_terms_insults_and_personal_data(self):
        sp = ha.write(self.cid, 1)
        sp["scenes"][5]["lines"][0]["text"] = "बिग बॉस के घर जैसा नॉमिनेशन होगा"
        sp["scenes"][6]["lines"][0]["text"] = "तू मोटा है, बेवकूफ"
        sp["scenes"][18]["lines"][0]["text"] = "अपना नाम और स्कूल का नाम कमेंट में लिखो"
        res = kids_policy.check_script(sp, self.cid, 1, earlier=[], use_ai=False)
        self.assertFalse(res["passed"])
        joined = " ".join(res["problems"])
        self.assertIn("copyright", joined)
        self.assertIn("insults", joined)
        self.assertIn("personal details", joined)

    def test_policy_rejects_a_repeat_of_an_earlier_episode_and_short_scripts(self):
        sp = ha.write(self.cid, 2)
        res = kids_policy.check_script(sp, self.cid, 2, earlier=[sp], use_ai=False)
        self.assertIn("own storyline", " ".join(res["problems"]))
        sp["scenes"] = sp["scenes"][:4]
        res = kids_policy.check_script(sp, self.cid, 2, earlier=[], use_ai=False)
        self.assertTrue(any("structure" in p for p in res["problems"]))
        self.assertTrue(any("length" in p for p in res["problems"]))

    def test_hindi_words_match_whole_words_only(self):
        self.assertEqual(kids_policy._hits("चलो डायनासोर बनाते हैं, अभूतपूर्व टावर!", ["डायन", "भूत"]), [])
        self.assertEqual(kids_policy._hits("वहाँ भूत है", ["भूत"]), ["भूत"])
        self.assertEqual(kids_policy._hits("भूतों की कहानी", ["भूत"]), ["भूत"])
        self.assertEqual(kids_policy._hits("सब्सक्राइब नहीं किया तो रोओगे", ["सब्सक्राइब नहीं किया तो"]),
                         ["सब्सक्राइब नहीं किया तो"])

    def test_latin_words_match_whole_words_only(self):
        self.assertEqual(kids_policy._hits("a new skill", ["kill"]), [])
        self.assertEqual(kids_policy._hits("don't kill it", ["kill"]), ["kill"])

    def test_episode_script_stage_saves_memory_and_next_day_waits_for_it(self):
        with mock.patch("studio.worker.enqueue"):
            pid = ha.start(self.cid, 1)
            self.assertEqual(ha.start(self.cid, 1), pid)            # no second Day 1
            self.assertIsNone(ha.next_day(self.cid))                # Day 2 waits for Day 1's memory
            workflow.stage_script(pipeline.load(pid))
            p = pipeline.load(pid)
            self.assertTrue(p["package"]["policy"]["passed"])
            self.assertEqual(p["title"], "House Arrest | Day 1 | Grand Entry!")
            self.assertIn("1", ha.state(self.cid)["memory"])
            self.assertEqual(ha.next_day(self.cid), 2)
            workflow.stage_characters(pipeline.load(pid))
            self.assertEqual(len(pipeline.load(pid)["episode"]["cast"]), len(p["package"]["cast"]))

    def test_policy_failure_rewrites_once_then_stops(self):
        bad = {"passed": False, "problems": ["unkind words or insults: found: पागल"], "checks": []}
        with mock.patch("studio.worker.enqueue"), \
                mock.patch.object(kids_policy, "check_script", return_value=bad) as chk:
            pid = ha.start(self.cid, 1)
            with self.assertRaises(pipeline.NeedsAttention):
                workflow.stage_script(pipeline.load(pid))
            self.assertEqual(chk.call_count, 2)
            self.assertNotIn("1", ha.state(self.cid).get("memory") or {})

    def test_audience_general_by_default_and_switchable(self):
        from studio.youtube import upload
        channels.update(self.cid, {"made_for_kids": True})
        with mock.patch("studio.worker.enqueue"):
            pid = ha.start(self.cid, 4)
        self.assertFalse(upload._made_for_kids(pipeline.load(pid)))       # general audience, even on a kids channel
        ha.set_audience(self.cid, "kids")
        self.assertTrue(upload._made_for_kids(pipeline.load(pid)))
        ha.set_audience(self.cid, "general")

    def test_spooky_words_allowed_for_general_audience_but_not_gore(self):
        sp = ha.write(self.cid, 1)
        sp["scenes"][17]["lines"][0]["text"] = "रात को स्टोर रूम में भूत की आवाज़ आई, या कोई चुड़ैल बनकर डरा रहा है?"
        self.assertTrue(kids_policy.check_script(sp, self.cid, 1, earlier=[], use_ai=False)["passed"])
        sp["scenes"][17]["lines"][1]["text"] = "उसके हाथ में चाकू था और खून बह रहा था"
        res = kids_policy.check_script(sp, self.cid, 1, earlier=[], use_ai=False)
        self.assertIn("violence or gore", " ".join(res["problems"]))
        ha.set_audience(self.cid, "kids")
        sp["scenes"][17]["lines"][1]["text"] = "चलो सो जाते हैं"
        res = kids_policy.check_script(sp, self.cid, 1, earlier=[], use_ai=False)
        self.assertIn("scary content", " ".join(res["problems"]))
        ha.set_audience(self.cid, "general")

    def test_series_episodes_keep_their_release_time(self):
        with mock.patch("studio.worker.enqueue"):
            pid = ha.start(self.cid, 3)
        p = pipeline.load(pid)
        self.assertEqual(pipeline.slot_for(p, channels.get(self.cid)), None if ha.release_at(self.cid, 3) <=
                         db.iso() else ha.release_at(self.cid, 3))

    def test_season_mode_pauses_other_channels_and_restores_them(self):
        other = kids_channel()
        channels.update(other, {"status": "active", "schedule_enabled": True})
        ha.focus(self.cid, True)
        self.assertEqual(channels.get(other)["status"], "paused")
        self.assertEqual(channels.get(self.cid)["status"], "active")
        self.assertFalse(channels.get(self.cid)["schedule_enabled"])
        self.assertTrue(db.q1("SELECT enabled FROM schedules WHERE task_type='house_arrest_tick'")["enabled"])
        ha.focus(self.cid, False)
        self.assertEqual(channels.get(other)["status"], "active")
        self.assertTrue(channels.get(other)["schedule_enabled"])


if __name__ == "__main__":
    unittest.main()
