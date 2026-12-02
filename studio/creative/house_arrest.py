"""House Arrest — a 30-day kids reality-show series on a kids story channel.

Ten cartoon kids live in one house for 30 days; Taala Ji, a talking golden padlock on the front door, is the host
with a deep, dramatic (but kid-friendly) voice. One ~25-minute Hindi episode a day, every episode the same shape
(cold open, title, recap, wake-up chant, morning, task, problem, Dil Ki Baat corner, making it right, lights out,
teaser), one continuous story across the season.

What this module adds to the animated-story workflow (creative/workflow.py, kind 'story'):
  * a fixed cast in the channel's character bible (frozen looks and voices) — the "new cast for every story" rule
    of the kids channel never applies to a series episode;
  * the season plan (DAYS) and the episode template (TEMPLATE);
  * story memory: every episode's summary and last lines are kept and given to the next day's writer;
  * scripts written part by part from the template (or a prepared script from series/house_arrest/dayNN.json);
  * the kids policy check (kids_policy.py) before any voice is made, and again before upload;
  * Day X titles and thumbnails, a fixed daily release time, the season playlist.

Only the generic reality-house format is used (housemates, daily tasks, captaincy, votes, a hidden room, a wildcard,
letters from home, a finale). No other show's name, logo, music, catchphrases, host voice or set look.

Command line (from the studio folder):
  .venv/bin/python -m studio.creative.house_arrest setup  --channel 2 --start 2026-12-02 --release 17:00 \
        [--release-at 2026-12-02T16:30:00Z]     (cast, season mode on, other channels paused, Day 1 queued)
  .venv/bin/python -m studio.creative.house_arrest unfocus --channel 2   (season over: channels back as they were)
  .venv/bin/python -m studio.creative.house_arrest start  --channel 2 --day 1 [--release-at 2026-12-02T16:30:00Z]
  .venv/bin/python -m studio.creative.house_arrest status --channel 2
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .. import ai, channels, db, logs, settings
from . import characters as charmod

SERIES = "house_arrest"
SHOW = "House Arrest"
SHOW_HI = "हाउस अरेस्ट"
SEASON = 1
DAYS_IN_SEASON = 30
EPISODE_MINUTES = 25
MIN_WORDS = 2600                 # ≈ 22+ minutes with the kids' pace, pauses, cards
TARGET_WORDS = 3300
SCRIPTS_DIR = Path(__file__).resolve().parent / "series" / "house_arrest"
IST = timezone(timedelta(hours=5, minutes=30))
HOST = "taala"

# ------------------------------------------------------------------ cast

# voice: Sarvam bulbul speaker (paid, best Hindi), a Kokoro voice for the free fallback, and a pitch/pace that is
# fixed for the whole season so ten kids sound different even when only a few base voices exist.
CAST: list[dict[str, Any]] = [
    {"slug": "chintu", "name": "Chintu", "name_hi": "चिंटू", "role": "Prankster, always laughing",
     "personality": "Funny, cheeky, kind underneath; learns a joke is only funny if everyone laughs.",
     "catchphrase": "अरे यार, मज़ाक था!",
     "design": {"gender": "male", "age": "child", "body": "average", "skin": "medium", "outfit": "orange",
                "outfit2": "blue", "hair": "spiky", "hair_colour": "black", "accessory": "cap"},
     "voice": {"engine": "sarvam", "voice_id": "shubh", "kokoro_id": "hm_psi", "pace": 1.08, "pitch": 1.14}},
    {"slug": "pari", "name": "Pari", "name_hi": "परी", "role": "Bossy, born leader",
     "personality": "Organised, confident, a little bossy; learns to listen, not just lead.",
     "catchphrase": "प्लान मेरा, काम सबका!",
     "design": {"gender": "female", "age": "child", "body": "average", "skin": "light", "outfit": "pink",
                "outfit2": "purple", "hair": "ponytail", "hair_colour": "brown", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "kavya", "kokoro_id": "hf_alpha", "pace": 1.06, "pitch": 1.1}},
    {"slug": "golu", "name": "Golu", "name_hi": "गोलू", "role": "Foodie with a big heart",
     "personality": "Loves food and naps, generous, the house's teddy bear; gives up his share for a friend.",
     "catchphrase": "पहले खाना, फिर गाना!",
     "design": {"gender": "male", "age": "child", "body": "round", "skin": "wheat", "outfit": "yellow",
                "outfit2": "green", "hair": "short", "hair_colour": "black", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "aditya", "kokoro_id": "hm_omega", "pace": 0.98, "pitch": 1.04}},
    {"slug": "meera", "name": "Meera", "name_hi": "मीरा", "role": "Shy artist",
     "personality": "Quiet, kind, draws everything; finds her voice over the season (the underdog).",
     "catchphrase": "मैं... कोशिश करती हूँ।",
     "design": {"gender": "female", "age": "child", "body": "thin", "skin": "medium", "outfit": "purple",
                "outfit2": "cream", "hair": "long", "hair_colour": "black", "accessory": "glasses"},
     "voice": {"engine": "sarvam", "voice_id": "neha", "kokoro_id": "hf_beta", "pace": 0.96, "pitch": 1.14}},
    {"slug": "bunty", "name": "Bunty", "name_hi": "बंटी", "role": "Show-off sports star",
     "personality": "Sporty, loud, competitive; learns to lose well.",
     "catchphrase": "चैंपियन तो मैं ही हूँ!",
     "design": {"gender": "male", "age": "child", "body": "tall", "skin": "light", "outfit": "red",
                "outfit2": "white", "hair": "spiky", "hair_colour": "brown", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "varun", "kokoro_id": "hm_psi", "pace": 1.1, "pitch": 1.08}},
    {"slug": "tara", "name": "Tara", "name_hi": "तारा", "role": "Science whiz",
     "personality": "Curious inventor whose gadgets go wrong in funny ways; learns mistakes are part of trying.",
     "catchphrase": "साइंस से सब पॉसिबल!",
     "design": {"gender": "female", "age": "child", "body": "average", "skin": "wheat", "outfit": "teal",
                "outfit2": "white", "hair": "curly", "hair_colour": "black", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "priya", "kokoro_id": "hf_alpha", "pace": 1.1, "pitch": 1.16}},
    {"slug": "raju", "name": "Raju", "name_hi": "राजू", "role": "Honest village boy",
     "personality": "Simple, honest, strong; new to city ways; shows that simple is strong.",
     "catchphrase": "सच बोलो, दिल खोल के!",
     "design": {"gender": "male", "age": "child", "body": "thin", "skin": "wheat", "outfit": "khaki",
                "outfit2": "brown", "hair": "short", "hair_colour": "black", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "rahul", "kokoro_id": "hm_omega", "pace": 1.0, "pitch": 1.12}},
    {"slug": "zoya", "name": "Zoya", "name_hi": "ज़ोया", "role": "Singer and drama queen",
     "personality": "Sings all the time, loves the spotlight; learns to share it.",
     "catchphrase": "ओह नो, मेरा मोमेंट!",
     "design": {"gender": "female", "age": "child", "body": "average", "skin": "light", "outfit": "saffron",
                "outfit2": "gold", "hair": "bun", "hair_colour": "black", "accessory": "hat"},
     "voice": {"engine": "sarvam", "voice_id": "ritu", "kokoro_id": "hf_beta", "pace": 1.06, "pitch": 1.2}},
    {"slug": "kabir", "name": "Kabir", "name_hi": "कबीर", "role": "Rule-follower, the little lawyer",
     "personality": "Neat, quotes rules for everything; learns rules are for people, not over them.",
     "catchphrase": "रूल नंबर एक...",
     "design": {"gender": "male", "age": "child", "body": "average", "skin": "dark", "outfit": "white",
                "outfit2": "navy", "hair": "short", "hair_colour": "black", "accessory": "tie"},
     "voice": {"engine": "sarvam", "voice_id": "amit", "kokoro_id": "hm_psi", "pace": 1.0, "pitch": 1.16}},
    {"slug": "mishti", "name": "Mishti", "name_hi": "मिष्टी", "role": "Youngest and fearless",
     "personality": "Tiny, brave, quick thinker; proves the smallest can do big things.",
     "catchphrase": "मैं छोटी हूँ, कमज़ोर नहीं!",
     "design": {"gender": "female", "age": "child", "body": "thin", "skin": "dark", "outfit": "green",
                "outfit2": "yellow", "hair": "ponytail", "hair_colour": "black", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "kavya", "kokoro_id": "hf_beta", "pace": 1.12, "pitch": 1.28}},
    {"slug": "dev", "name": "Dev", "name_hi": "देव", "role": "Wildcard (enters on Day 22)",
     "personality": "Confident newcomer who tests everyone, then becomes a friend.",
     "catchphrase": "खेल अब शुरू हुआ है!", "joins": 22,
     "design": {"gender": "male", "age": "child", "body": "average", "skin": "medium", "outfit": "black",
                "outfit2": "gold", "hair": "curly", "hair_colour": "brown", "accessory": "none"},
     "voice": {"engine": "sarvam", "voice_id": "aditya", "kokoro_id": "hm_omega", "pace": 1.04, "pitch": 1.18}},
    {"slug": HOST, "name": "Taala Ji", "name_hi": "ताला जी", "role": "Host: the talking golden padlock on the door",
     "personality": "The house's host. Deep, heavy, dramatic voice with big pauses; strict-sounding but loving and "
                    "funny; never scary, never mean. Announces tasks, recaps, calls kids to the Dil Ki Baat corner.",
     "catchphrase": "खट-खट! ताला जी का ऐलान!",
     "design": {"mascot": "taala_ji"},
     "voice": {"engine": "sarvam", "voice_id": "kabir", "kokoro_id": "hm_omega", "pace": 0.88, "pitch": 0.8}},
]
BY_SLUG = {c["slug"]: c for c in CAST}
KIDS = [c["slug"] for c in CAST if c["slug"] not in (HOST, "dev")]

# who has left the house (and when they come back): day -> slugs away from the house that day
_AWAY = {"raju": (8, 9)}                 # Chhupa Kamra (hidden room) — still on screen, in the hidden room
_OUT = {"bunty": 15, "zoya": 22, "kabir": 29, "dev": 29}     # left after the vote; all return for days 29-30


def in_house(day: int) -> list[str]:
    """Kids living in the house on this day (finale days: everyone is back)."""
    out = []
    for slug in KIDS + ["dev"]:
        c = BY_SLUG[slug]
        if day < c.get("joins", 1):
            continue
        if day < 29 and slug in _OUT and day >= _OUT[slug]:
            continue
        out.append(slug)
    return out


# ------------------------------------------------------------------ the 30-day plan

def _d(title, task, problem, fix, cliff, focus, heart, vote=False):
    return {"title": title, "task": task, "problem": problem, "fix": fix, "cliffhanger": cliff, "focus": focus,
            "heart": heart, "vote": vote}


DAYS: dict[int, dict[str, Any]] = {i + 1: d for i, d in enumerate([
    _d("Grand Entry!", "the kids enter the house one by one; Taala Ji introduces the rules and the Golden Key",
       "everyone wants the big bedroom with the window", "Raju offers to share his bed and the others follow; "
       "they decide bed spots by a fair lucky draw", "Taala Ji: tomorrow comes the first big decision — the captain",
       ["raju", "pari", "bunty"], ["raju", "meera"]),
    _d("Captain Kaun?", "captaincy race: build the tallest block tower in teams of two",
       "Pari and Bunty knock each other's tower while arguing", "the two teams combine blocks and build one giant "
       "tower together", "the towers tie, and Taala Ji brings in a surprise judge", ["pari", "bunty", "tara"],
       ["pari", "bunty"]),
    _d("Chore Chart", "Captain Pari makes a chore chart for the whole house",
       "Golu skips the dishes to finish his snacks", "Golu sees the others tired and does double dishes with a song",
       "Golu's snack box goes missing", ["pari", "golu", "kabir"], ["golu", "pari"]),
    _d("Khazana Hunt", "treasure hunt in the garden with clue cards",
       "the kids accuse each other of taking Golu's snacks without proof", "Kabir reminds everyone that guessing is "
       "not proof; they agree to look for real clues", "a clue points to Chintu", ["chintu", "golu", "kabir"],
       ["chintu", "golu"]),
    _d("Gilhari Ka Raaz", "rehearsals for talent night",
       "Chintu is blamed for the missing snacks", "Chintu proves a squirrel took them; the kids say sorry to him",
       "Meera's drawing for talent night is found torn", ["chintu", "meera", "zoya"], ["chintu", "meera"]),
    _d("Talent Night", "talent night on the garden stage",
       "Zoya takes extra stage time and Meera does not get a turn", "the kids notice Meera's quiet face; Zoya gives "
       "her the last song slot, but Meera is too shy", "Meera writes a note: 'I want to go home'",
       ["zoya", "meera", "mishti"], ["meera", "zoya"]),
    _d("Pehla Vote", "the first vote day: each kid says who should take a short break from the house",
       "a misunderstanding makes most kids vote for Raju", "Raju leaves with a goodbye party and a smile",
       "Raju opens a hidden door — the Chhupa Kamra (hidden room)", ["raju", "kabir", "pari"], ["raju", "kabir"],
       vote=True),
    _d("Do Teams", "two teams, Sooraj and Chanda, for the week", "Raju watches from the hidden room on screens",
       "the kids miss Raju and say kind things about him", "Kabir says something unkind about Raju",
       ["kabir", "raju", "bunty"], ["kabir", "raju"]),
    _d("Laddoo Battle", "team cooking battle: make the tastiest laddoos",
       "laddoos go missing again and the teams stop trusting each other", "both teams agree to share and check "
       "together", "Taala Ji: 'a new member... or an old one?'", ["golu", "tara", "pari"], ["golu", "pari"]),
    _d("Raju Wapas!", "Raju returns from the hidden room", "Raju knows what Kabir said",
       "Raju forgives Kabir; Kabir says sorry for real", "Raju knows who the laddoo thief is", ["raju", "kabir",
                                                                                                "chintu"],
       ["raju", "kabir"]),
    _d("Robot Wala Din", "build a cleaning robot (Tara leads)", "Tara's robot sprays paint everywhere",
       "everyone laughs and helps clean; mistakes are part of trying", "Bunty blames Tara in front of everyone",
       ["tara", "bunty", "mishti"], ["tara", "bunty"]),
    _d("Race Ka Din", "obstacle race in the task arena", "Bunty loses for the first time and sulks",
       "Mishti tells Bunty what losing taught her", "Bunty won't come out of his room", ["bunty", "mishti", "golu"],
       ["bunty", "mishti"]),
    _d("Camping Night", "night camping in the garden", "a storm puts the lights out and Bunty is still sad",
       "Golu brings Bunty food and they tell stories by torchlight", "thunder, and the lights go out", ["golu",
                                                                                                   "bunty", "zoya"],
       ["bunty", "golu"]),
    _d("Doosra Vote", "the second vote day", "Bunty is voted to leave", "Bunty says losing taught him the most "
       "and hugs everyone", "letters from home arrive tomorrow — but not for everyone", ["bunty", "pari", "tara"],
       ["bunty", "tara"], vote=True),
    _d("Ghar Se Chitthi", "letters from home", "some kids get no letter and feel left out",
       "the kids share their letters and feelings", "Meera's envelope is empty", ["meera", "raju", "zoya"],
       ["meera", "raju"]),
    _d("Gift Banao", "make a gift for your family", "Meera thinks no one remembers her",
       "everyone helps Meera write her own letter home", "Chintu plans a 'super prank'", ["meera", "chintu",
                                                                                         "mishti"],
       ["meera", "chintu"]),
    _d("Prank Day", "Chintu's prank day", "the prank ruins Zoya's song recording",
       "Chintu sees Zoya upset and starts to understand", "Zoya stops talking to Chintu", ["chintu", "zoya",
                                                                                         "kabir"],
       ["zoya", "chintu"]),
    _d("Chup Raho Challenge", "silent day: no talking allowed (signs and drawings only)",
       "misunderstandings without words", "the kids learn to read each other's feelings; Chintu draws a sorry card",
       "Chintu breaks the silence to say sorry", ["chintu", "zoya", "meera"], ["chintu", "zoya"]),
    _d("Jugalbandi", "duet singing task", "Zoya and Meera must sing together", "Zoya shares the spotlight",
       "Meera sings solo for the first time", ["zoya", "meera", "tara"], ["meera", "zoya"]),
    _d("Captain Mishti", "captaincy memory game", "Kabir's rule book against Mishti's quick thinking",
       "Kabir admits Mishti played fair", "Mishti becomes the youngest captain", ["mishti", "kabir", "pari"],
       ["mishti", "kabir"]),
    _d("Teesra Vote", "the third vote day", "Zoya is voted to leave", "Zoya sings a goodbye song for everyone",
       "a new kid's suitcase appears at the door", ["zoya", "meera", "golu"], ["zoya", "meera"], vote=True),
    _d("Wildcard Dev", "wildcard Dev enters the house", "Dev challenges everyone and acts too cool",
       "the kids welcome him anyway with a house tour", "Dev says he has a 'golden secret'", ["dev", "chintu",
                                                                                              "pari"],
       ["dev", "pari"]),
    _d("Puzzle Wall", "Golden Key race task 1: the puzzle wall", "Dev and Tara team up, others feel left out",
       "Tara shares the win with the team", "Tara wins key piece 1; Dev is jealous", ["tara", "dev", "raju"],
       ["dev", "tara"]),
    _d("Balance Beam", "Golden Key race task 2: the balance beam", "Golu could win but Mishti slips",
       "Golu gives up his win to help Mishti", "Golu cries happy tears in the Dil Ki Baat corner",
       ["golu", "mishti", "dev"], ["golu", "mishti"]),
    _d("House Quiz", "Golden Key race task 3: the house quiz", "Pari gets an answer by peeking, by accident",
       "Raju wins with honesty", "Pari must decide whether to tell", ["raju", "pari", "kabir"], ["pari", "raju"]),
    _d("Sach Ka Din", "Pari decides", "owning up could cost Pari her key piece", "Pari tells the truth and "
       "everyone claps", "Pari gives back her key piece", ["pari", "raju", "meera"], ["pari", "meera"]),
    _d("Family Call", "video calls with families", "Dev's family call is late", "the kids keep Dev company "
       "until the call comes", "Taala Ji: 'tomorrow, two people will leave'", ["dev", "golu", "tara"],
       ["dev", "golu"]),
    _d("Double Goodbye", "the fourth vote day: two kids leave", "Kabir and Dev leave",
       "Kabir tears up his rule book with a smile and Dev thanks everyone", "seven finalists, one Golden Key",
       ["kabir", "dev", "chintu"], ["kabir", "dev"], vote=True),
    _d("Sab Wapas!", "finale part 1: every ex-housemate comes back", "flashbacks of the best moments",
       "everyone remembers what they learned", "top two: Meera and Raju", ["meera", "raju", "bunty", "zoya"],
       ["meera", "raju"]),
    _d("Grand Finale", "the grand finale", "Meera and Raju wait for the result",
       "Meera wins the Golden Key and shares it with the whole house", "Season 2 is coming soon",
       ["meera", "raju", "pari", "chintu"], ["meera", "raju"]),
])}

# ------------------------------------------------------------------ the episode template

# segment, location, time, mood, words, purpose. Twenty scenes ≈ 3,300 spoken words ≈ 25 minutes with cards.
TEMPLATE: list[dict[str, Any]] = [
    {"segment": "cold_open", "location": "task_arena", "time": "day", "mood": "funny", "words": 110,
     "purpose": "the most exciting moment of TODAY, cut just before the payoff (a promise, never a spoiler)"},
    {"segment": "recap", "location": "living_room", "time": "day", "mood": "calm", "words": 160,
     "purpose": "Taala Ji recaps yesterday dramatically ('कल क्या हुआ...'); kids react in short lines"},
    {"segment": "wake_up", "location": "bedroom", "time": "day", "mood": "happy", "words": 90, "fixed": True,
     "purpose": "the house's wake-up chant (same every day)"},
    {"segment": "morning", "location": "living_room", "time": "day", "mood": "funny", "words": 170,
     "purpose": "breakfast and chores; small jokes; sets up today's mood"},
    {"segment": "morning", "location": "living_room", "time": "day", "mood": "happy", "words": 170,
     "purpose": "housemates chat about yesterday and what today may bring"},
    {"segment": "task", "location": "living_room", "time": "day", "mood": "happy", "words": 170,
     "purpose": "Taala Ji announces today's task with drama; kids react"},
    {"segment": "task", "location": "task_arena", "time": "day", "mood": "funny", "words": 180,
     "purpose": "the kids plan and start the task"},
    {"segment": "task", "location": "task_arena", "time": "day", "mood": "funny", "words": 180,
     "purpose": "the task gets harder; funny moments"},
    {"segment": "task", "location": "garden", "time": "day", "mood": "happy", "words": 180,
     "purpose": "the task's turning point"},
    {"segment": "task", "location": "task_arena", "time": "evening", "mood": "happy", "words": 170,
     "purpose": "the task's result"},
    {"segment": "problem", "location": "living_room", "time": "evening", "mood": "sad", "words": 180,
     "purpose": "today's small problem starts (gentle, no insults)"},
    {"segment": "problem", "location": "garden", "time": "evening", "mood": "sad", "words": 170,
     "purpose": "the problem grows; someone feels hurt"},
    {"segment": "dil_ki_baat", "location": "dil_ki_baat", "time": "evening", "mood": "calm", "words": 160,
     "purpose": "Taala Ji calls the first heart kid to the Dil Ki Baat corner; they speak their feelings to camera"},
    {"segment": "dil_ki_baat", "location": "dil_ki_baat", "time": "evening", "mood": "calm", "words": 160,
     "purpose": "the second heart kid in the Dil Ki Baat corner"},
    {"segment": "making_it_right", "location": "living_room", "time": "evening", "mood": "calm", "words": 180,
     "purpose": "the kids start to fix it themselves"},
    {"segment": "making_it_right", "location": "garden", "time": "evening", "mood": "happy", "words": 180,
     "purpose": "the fix; the lesson is SHOWN by what they do, never lectured"},
    {"segment": "making_it_right", "location": "living_room", "time": "evening", "mood": "happy", "words": 150,
     "purpose": "everyone together again; a warm or funny button"},
    {"segment": "lights_out", "location": "bedroom", "time": "night", "mood": "calm", "words": 150,
     "purpose": "whispered night chat in bed; one warm or funny moment"},
    {"segment": "teaser", "location": "living_room", "time": "night", "mood": "happy", "words": 130,
     "purpose": "the cliffhanger, a peek at tomorrow, Taala Ji says 'कल मिलते हैं, Day N+1 में!' and asks a comment "
                "question like 'आपका फेवरेट कौन है?' (never asks for names, schools or other personal details)"},
]
SEGMENTS = ["cold_open", "recap", "wake_up", "morning", "task", "problem", "dil_ki_baat", "making_it_right",
            "lights_out", "teaser"]
VOTE_SEGMENTS = {"problem": "the vote, kid-style (each kid says who should take a break, kindly)",
                 "making_it_right": "the goodbye party for the kid who leaves; they say what they learned"}

WAKE_UP = [   # the same every day (allowed: a shared intro is not 'repetitive content')
    ("taala", "खट-खट! ताला जी का ऐलान! सुबह हो गई, हाउस अरेस्ट के सितारों... उठ जाओ!", "shout"),
    ("chintu", "उठो उठो, नाचो गाओ, आज का दिन बड़ा बनाओ!", "happy"),
    ("pari", "बिस्तर ठीक, दाँत साफ़, आज नहीं कोई माफ़!", "laugh"),
    ("golu", "पहले खाना, फिर गाना! पर आज पहले गाना...", "laugh"),
    ("mishti", "हम हैं घर के सितारे, सबसे प्यारे, सबसे न्यारे!", "happy"),
    ("taala", "शाबाश! अब सब मिलकर... हाउस अरेस्ट!", "shout"),
]

GENERAL_RULES = (
    "AUDIENCE RULES (must follow): a family / general audience (not made for kids, no age restriction). The cast "
    "are cartoon kids, so keep it family-friendly. Spooky fun IS welcome to grab attention: a night-time ghost "
    "story (भूत), someone dressed as a witch (चुड़ैल / डायन), strange noises, a 'haunted' store room, a monster "
    "costume — scary-funny and suspenseful, usually ending in a reveal or a laugh. NOT allowed: gore, blood, "
    "injuries, weapons, real violence, deaths, self-harm, swearing, insults about body or skin, romance between the "
    "kids, brands, real people, dangerous stunts viewers could copy. Never ask viewers for personal details. Never "
    "guilt-trip viewers into watching, liking or subscribing. Fights end in a make-up within a day or two.\n")
HOUSE_RULES = (
    "KID-SAFE RULES (must follow): audience is children 4-12. No insults, name-calling, body or skin jokes, "
    "bullying, threats, violence, scary content, ghosts, weapons, blood, romance, brands, real people, dangerous "
    "stunts kids could copy, or adults shouting at kids. Small fights only, solved by the kids with kindness "
    "within the episode (or by the next day). Never ask viewers for personal details (name, school, address, "
    "phone). Never guilt-trip or scare viewers into watching, liking or subscribing. Cliffhangers create curiosity, "
    "never fear. Show the lesson through actions; no lecture lines like 'आज हमने सीखा'.\n"
    "ORIGINALITY RULES: this is an ORIGINAL show. Never mention or quote any other TV show, reality show, host, "
    "film, song or brand. Use only our own names: House Arrest, Taala Ji, Dil Ki Baat corner (दिल की बात कोना), "
    "Chhupa Kamra (छुपा कमरा), Golden Key (गोल्डन की). Do not use the words nomination, eviction or confession room.")


def audience(channel_id: int) -> str:
    """'general' (not made for kids, no age restriction; spooky moments allowed) or 'kids' (Made for Kids)."""
    return state(channel_id).get("audience") or "general"


def rules(channel_id: int) -> str:
    if audience(channel_id) == "kids":
        return HOUSE_RULES
    return GENERAL_RULES + HOUSE_RULES[HOUSE_RULES.index("ORIGINALITY RULES"):]


def set_audience(channel_id: int, aud: str) -> dict[str, Any]:
    """Switch the series' audience; episodes not uploaded yet follow the new setting."""
    if aud not in ("general", "kids"):
        raise ValueError("audience must be general or kids")
    st = state(channel_id)
    st["audience"] = aud
    _save_state(channel_id, st)
    n = 0
    for r in db.q("SELECT id, request FROM productions WHERE channel_id=? AND youtube_video_id IS NULL AND "
                  "json_extract(request,'$.series.name')=?", (channel_id, SERIES)):
        plan = db.loads(r["request"], {}) or {}
        plan["made_for_kids"] = aud == "kids"
        db.update("productions", r["id"], {"request": json.dumps(plan, ensure_ascii=False)})
        n += 1
    logs.event("info", "creative", f"{SHOW}: audience set to {aud} ({n} episode(s) not uploaded yet updated)")
    return {"audience": aud, "episodes_updated": n}


def bible_text(day: int) -> str:
    present = set(in_house(day)) | {HOST}
    rows = []
    for c in CAST:
        if c["slug"] not in present and c["slug"] not in _AWAY:
            continue
        rows.append(f"{c['slug'].upper()} = {c['name']} ({c['name_hi']}): {c['role']}. {c['personality']} "
                    f"Catchphrase: \"{c['catchphrase']}\"")
    return "\n".join(rows)


# ------------------------------------------------------------------ series state

def _key(channel_id: int) -> str:
    return f"series.{SERIES}.{channel_id}"


def state(channel_id: int) -> dict[str, Any]:
    return settings.get(_key(channel_id)) or {}


def _save_state(channel_id: int, st: dict[str, Any]) -> None:
    settings.set(_key(channel_id), st)


def setup(channel_id: int, *, start: str | None = None, release: str = "17:00") -> dict[str, Any]:
    """Create (once) the cast in the channel's bible and the series record. Safe to run again."""
    ch = channels.get(channel_id)
    if not ch:
        raise ValueError("channel not found")
    st = state(channel_id)
    ids = dict(st.get("cast") or {})
    for c in CAST:
        cid = ids.get(c["slug"])
        if cid and charmod.get(int(cid)):
            continue
        cid = charmod.create(channel_id, c["name"], c["design"], role=f"{SHOW}: {c['role']}",
                             personality=c["personality"], catchphrases=[c["catchphrase"]], voice=c["voice"],
                             status="series")
        ids[c["slug"]] = cid
    st.update({"cast": ids, "start": st.get("start") or start or date.today().isoformat(),
               "release": st.get("release") or release, "memory": st.get("memory") or {},
               "episodes": st.get("episodes") or {}})
    if start:
        st["start"] = start
    _save_state(channel_id, st)
    st.setdefault("audience", "general")
    _save_state(channel_id, st)
    return st


def keys(channel_id: int) -> dict[str, str]:
    """slug -> bible character key (C<id>)."""
    return {slug: f"C{cid}" for slug, cid in (state(channel_id).get("cast") or {}).items()}


def release_at(channel_id: int, day: int) -> str:
    """UTC ISO time the episode for `day` goes public (the series' daily release time, India time)."""
    st = state(channel_id)
    over = (st.get("release_overrides") or {}).get(str(day))
    if over:
        return over
    start = date.fromisoformat(st.get("start") or date.today().isoformat())
    hh, mm = (int(x) for x in (st.get("release") or "17:00").split(":"))
    local = datetime(start.year, start.month, start.day, hh, mm, tzinfo=IST) + timedelta(days=day - 1)
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def episode_title(day: int, sub: str | None = None) -> str:
    sub = sub or DAYS[day]["title"]
    return f"{SHOW} | Day {day} | {sub}"[:100]


# ------------------------------------------------------------------ writing

class EpisodeMeta(BaseModel):
    summary: str = Field(..., min_length=40, max_length=900)


def _memory_text(channel_id: int, day: int) -> str:
    mem = state(channel_id).get("memory") or {}
    parts = []
    for d in range(1, day):
        m = mem.get(str(d))
        parts.append(f"Day {d}: " + ((m or {}).get("summary") or
                                     f"{DAYS[d]['task']}; {DAYS[d]['problem']}; {DAYS[d]['fix']}; "
                                     f"ended with: {DAYS[d]['cliffhanger']}"))
    last = (mem.get(str(day - 1)) or {}).get("last_lines") or []
    return ("STORY SO FAR:\n" + "\n".join(parts[-10:]) if parts else "STORY SO FAR: this is Day 1.") + \
        ("\nYESTERDAY'S LAST LINES: " + " / ".join(last) if last else "")


def scene_plan(day: int) -> list[dict[str, Any]]:
    """The twenty scenes of a day: template slots filled with that day's task, problem, fix and cast."""
    plan = DAYS[day]
    kids = in_house(day)
    focus = [k for k in plan["focus"] if k in kids or day >= 29] or kids[:3]
    heart = plan["heart"]
    out = []
    others = [k for k in kids if k not in focus]
    for i, slot in enumerate(TEMPLATE):
        seg = slot["segment"]
        purpose = slot["purpose"]
        if plan["vote"] and seg in VOTE_SEGMENTS:
            purpose = VOTE_SEGMENTS[seg]
        who: list[str]
        if seg == "wake_up":
            who = [HOST, "chintu", "pari", "golu", "mishti"]
            who = [w for w in who if w == HOST or w in kids] or [HOST]
        elif seg == "dil_ki_baat":
            kid = heart[0] if i == 12 else heart[-1]
            who = [HOST, kid]
        elif seg in ("recap", "teaser"):
            who = [HOST] + focus[:2]
        elif seg == "task" and i == 5:
            who = [HOST] + focus[:3]
        else:
            rot = others[(i * 2) % max(1, len(others)):][:1] if others else []
            who = (focus[:3] + rot)[:4]
        directive = {
            "cold_open": f"tease today's task ({plan['task']}) at its most exciting moment",
            "recap": "recap yesterday" if day > 1 else "welcome viewers to the brand-new show and the house",
            "morning": "morning in the house before the task",
            "task": f"today's task: {plan['task']}",
            "problem": f"today's problem: {plan['problem']}",
            "dil_ki_baat": "feelings about today's problem",
            "making_it_right": f"how they fix it: {plan['fix']}",
            "lights_out": "night chat; hint at the cliffhanger",
            "teaser": f"cliffhanger: {plan['cliffhanger']}",
            "wake_up": "wake-up chant",
        }[seg]
        out.append({**slot, "purpose": purpose, "directive": directive, "who": who})
    return out


def _check_lines(lines: list[dict[str, Any]], allowed: set[str]) -> list[str]:
    from . import screenplay
    problems = []
    for ln in lines:
        if ln["speaker"] not in allowed:
            problems.append(f"unknown speaker {ln['speaker']}")
            break
    text = " ".join(ln["text"] for ln in lines)
    if screenplay._devanagari_ratio(text) < 0.6:
        problems.append("dialogue must be in Devanagari script")
    return problems


def write(channel_id: int, day: int, *, feedback: str = "") -> dict[str, Any]:
    """The day's screenplay: a prepared script when there is one, else written scene by scene from the template."""
    prepared = SCRIPTS_DIR / f"day{day:02d}.json"
    k = keys(channel_id)
    if prepared.exists() and not feedback:
        return from_prepared(json.loads(prepared.read_text(encoding="utf-8")), k, day)
    from . import screenplay
    ch = channels.get(channel_id)
    plan = DAYS[day]
    scenes = scene_plan(day)
    head = (f"SHOW: {SHOW} (हाउस अरेस्ट), Season {SEASON}, Day {day} of {DAYS_IN_SEASON} — an ORIGINAL 2D cartoon "
            f"reality show for kids on the channel '{ch['name']}'. Ten kids live in one house for 30 days; Taala Ji "
            "(the talking golden padlock on the front door, deep dramatic voice, loving and funny) is the host.\n"
            f"CAST (keys and personalities):\n{bible_text(day)}\n{rules(channel_id)}\n"
            f"TODAY (Day {day}, '{plan['title']}'): task = {plan['task']}; problem = {plan['problem']}; "
            f"fix = {plan['fix']}; end on the cliffhanger = {plan['cliffhanger']}.\n"
            + _memory_text(channel_id, day) + "\n"
            + (f"FIX THESE POLICY PROBLEMS FROM THE LAST DRAFT: {feedback}\n" if feedback else "")
            + screenplay._lang_rules("Hindi") + "\n")
    out: list[dict[str, Any]] = []
    i = 0
    while i < len(scenes):
        if scenes[i].get("fixed"):
            out.append(_wake_up_scene(scenes[i], k, day))
            i += 1
            continue
        chunk = [scenes[i]] + ([scenes[i + 1]] if i + 1 < len(scenes) and not scenes[i + 1].get("fixed") else [])
        allowed = {s.upper() for sc in chunk for s in sc["who"]}
        prev = out[-1]["lines"][-3:] if out else []
        prompt = (head + (f"LAST LINES SO FAR: {' / '.join(p['text'] for p in prev)}\n" if prev else "")
                  + f"\nWrite the dialogue for these {len(chunk)} scene(s) of today's episode:\n"
                  + "\n".join(f"Scene {i + j + 1} [{sc['segment']}] at {sc['location']} ({sc['time']}, mood "
                              f"{sc['mood']}), characters {', '.join(s.upper() for s in sc['who'])}: "
                              f"{sc['directive']} — {sc['purpose']}. About {sc['words']} spoken words "
                              f"(10-16 lines)." for j, sc in enumerate(chunk))
                  + "\nSpeaker keys are the UPPERCASE slugs above (TAALA is Taala Ji). Short lines (max ~22 words), "
                    "each with speaker, text, emotion and a short action. Give each kid their own way of talking "
                    "and use catchphrases now and then (not in every scene).")

        def check(dlg: "screenplay.Dialogue", chunk=chunk, allowed=allowed, strict: bool = True) -> None:
            problems = []
            if len(dlg.scenes) != len(chunk):
                problems.append(f"return exactly {len(chunk)} scenes")
            for sc, want in zip(dlg.scenes, chunk):
                problems += _check_lines([ln.model_dump() for ln in sc.lines], allowed)
                words = sum(len(ln.text.split()) for ln in sc.lines)
                if strict and words < 0.6 * want["words"]:
                    problems.append(f"scene too short ({words} words; write about {want['words']})")
            if problems:
                raise ValueError("; ".join(problems[:6]))

        system = ("You write dialogue for an original Hindi cartoon reality show for kids. Output one JSON object "
                  "matching the schema. No markdown.")
        try:
            dlg, _ = ai.generate("script", system, prompt, screenplay.Dialogue, max_tokens=6000, validate=check)
        except ai.AllProvidersFailed as e:
            if "too short" not in str(e):
                raise
            # a short scene must not cost the episode; the policy check still enforces the episode's length
            dlg, _ = ai.generate("script", system, prompt, screenplay.Dialogue, max_tokens=6000,
                                 validate=lambda d, chunk=chunk, allowed=allowed: check(d, chunk, allowed, False))
        for sc, slot in zip(dlg.scenes, chunk):
            out.append(_scene(slot, [{**ln.model_dump(), "speaker": k[ln.speaker.lower()]} for ln in sc.lines],
                              k, day))
        i += len(chunk)
    return _package(out, day, k)


def _scene(slot: dict[str, Any], lines: list[dict[str, Any]], k: dict[str, str], day: int) -> dict[str, Any]:
    chars = [k[s] for s in slot["who"] if s in k]
    for ln in lines:
        if ln["speaker"] not in chars and ln["speaker"] != charmod.NARRATOR_KEY:
            chars.append(ln["speaker"])
    return {"segment": slot["segment"], "location": slot["location"], "time": slot["time"], "mood": slot["mood"],
            "characters": chars[:4], "summary": f"Day {day} — {slot['segment']}: {slot['directive']}"[:400],
            "lines": lines}


def _wake_up_scene(slot: dict[str, Any], k: dict[str, str], day: int) -> dict[str, Any]:
    kids = set(in_house(day))
    lines = [{"speaker": k[s], "text": t, "emotion": e, "action": "dances"} for s, t, e in WAKE_UP
             if s == HOST or s in kids]
    return _scene({**slot, "who": [HOST] + [s for s, _, _ in WAKE_UP if s in kids][:3]}, lines, k, day)


def _package(scenes: list[dict[str, Any]], day: int, k: dict[str, str], title: str | None = None,
             description: str | None = None) -> dict[str, Any]:
    plan = DAYS[day]
    cast = sorted({c for s in scenes for c in s["characters"]} |
                  {ln["speaker"] for s in scenes for ln in s["lines"]} - {charmod.NARRATOR_KEY})
    desc = description or (
        f"{SHOW_HI} — दिन {day}! आज का टास्क: {plan['title']}. दस दोस्त, एक घर, तीस दिन — और ताला जी का हर रोज़ "
        f"नया ऐलान। हर दिन एक नई कहानी, एक नई दोस्ती।\n"
        f"House Arrest Season {SEASON}, Day {day} of {DAYS_IN_SEASON} — an original cartoon series for kids. "
        "New episode every day.")
    return {"title": episode_title(day, title), "logline": f"Day {day}: {plan['task']} — {plan['problem']}.",
            "cast": cast, "new_characters": [], "scenes": scenes, "thumbnail_text": f"DAY {day}",
            "description": desc, "tags": ["House Arrest", "हाउस अरेस्ट", "kids cartoon", "Hindi cartoon",
                                          "cartoon for kids", "kids story", f"Day {day}", "बच्चों की कहानी",
                                          "Taala Ji", "kids series"],
            "series": {"name": SERIES, "season": SEASON, "day": day},
            "words": sum(len(ln["text"].split()) for s in scenes for ln in s["lines"]),
            "generated_by": {"provider": "series", "model": "house_arrest"}}


def from_prepared(data: dict[str, Any], k: dict[str, str], day: int) -> dict[str, Any]:
    """A prepared script file: {"title": ..., "scenes": [{"segment","location","time","mood","lines":
    [[slug, text, emotion, action?], ...]}]}. Slugs become the bible keys."""
    scenes = []
    for sc in data["scenes"]:
        if sc.get("segment") == "wake_up" and not sc.get("lines"):
            scenes.append(_wake_up_scene({**TEMPLATE[2]}, k, day))
            continue
        lines = [{"speaker": k[row[0]], "text": row[1], "emotion": row[2] if len(row) > 2 else "neutral",
                  "action": row[3] if len(row) > 3 else ""} for row in sc["lines"]]
        who = list(dict.fromkeys(sc.get("who") or [row[0] for row in sc["lines"]]))
        slot = {"segment": sc["segment"], "location": sc["location"], "time": sc.get("time", "day"),
                "mood": sc.get("mood", "happy"), "who": who, "directive": sc.get("summary", sc["segment"])}
        scenes.append(_scene(slot, lines, k, day))
    return _package(scenes, day, k, data.get("title"), data.get("description"))


def remember(channel_id: int, day: int, sp: dict[str, Any]) -> None:
    """Save the day's summary and last lines for tomorrow's writer."""
    text = "\n".join(f"[{s.get('segment')}] " + " ".join(ln["text"] for ln in s["lines"]) for s in sp["scenes"])
    try:
        meta, _ = ai.generate("script", "Summarise a kids' cartoon episode for the writer of the next episode. "
                              "Output JSON.", f"Summarise Day {day} of House Arrest in 4-6 short English sentences: "
                              "who did what, who feels what, what is unresolved, and the cliffhanger.\n\n"
                              + text[:12000], EpisodeMeta, max_tokens=800)
        summary = meta.summary
    except Exception:                                    # the plan row is a good enough memory
        p = DAYS[day]
        summary = f"{p['task']}; {p['problem']}; {p['fix']}; cliffhanger: {p['cliffhanger']}"
    names = {f"C{cid}": BY_SLUG[slug]["name"] for slug, cid in (state(channel_id).get("cast") or {}).items()}
    last = [f"{names.get(ln['speaker'], ln['speaker'])}: {ln['text']}" for ln in sp["scenes"][-1]["lines"][-3:]]
    st = state(channel_id)
    st.setdefault("memory", {})[str(day)] = {"summary": summary, "last_lines": last, "title": sp["title"]}
    _save_state(channel_id, st)


# ------------------------------------------------------------------ production

def start(channel_id: int, day: int, *, release: str | None = None) -> int:
    """Queue Day `day` as an animated-story production (episode + Shorts)."""
    from . import workflow
    if day not in DAYS:
        raise ValueError(f"day must be 1-{DAYS_IN_SEASON}")
    st = state(channel_id)
    if not st.get("cast"):
        st = setup(channel_id)
    existing = (st.get("episodes") or {}).get(str(day))
    if existing:
        row = db.q1("SELECT id, status FROM productions WHERE id=?", (existing,))
        if row and row["status"] not in ("rejected", "failed"):
            return row["id"]
    if release:
        st.setdefault("release_overrides", {})[str(day)] = release
        _save_state(channel_id, st)
    plan = {"request": f"{SHOW} Day {day}", "content_type": "kids", "format": "both", "language": "Hindi",
            "long_minutes": EPISODE_MINUTES, "short_seconds": 50, "tone": "cheerful, warm, funny",
            "use_cast": True, "decided_by": "series", "series": {"name": SERIES, "day": day, "season": SEASON},
            "release_at": release_at(channel_id, day), "made_for_kids": audience(channel_id) == "kids"}
    pid = workflow.create(channel_id, plan["request"], actor="series", plan=plan,
                          scheduled_for=f"{SERIES}-day{day}")
    db.update("productions", pid, {"title": episode_title(day)})
    st = state(channel_id)
    st.setdefault("episodes", {})[str(day)] = pid
    _save_state(channel_id, st)
    logs.event("info", "creative", f"{SHOW} Day {day} queued (goes public {release_at(channel_id, day)} UTC)",
               production_id=pid)
    return pid


def next_day(channel_id: int) -> int | None:
    """The next day to make: in order, and only once the previous day's script is written (story memory)."""
    st = state(channel_id)
    eps = st.get("episodes") or {}
    for d in range(1, DAYS_IN_SEASON + 1):
        pid = eps.get(str(d))
        row = db.q1("SELECT status, stage FROM productions WHERE id=?", (pid,)) if pid else None
        if not row or row["status"] in ("rejected", "failed"):
            prev = (st.get("memory") or {}).get(str(d - 1))
            return d if d == 1 or prev else None
    return None


def buffer(channel_id: int) -> int:
    """Finished or in-production episodes that have not gone public yet."""
    now = db.iso()
    n = 0
    for d, pid in (state(channel_id).get("episodes") or {}).items():
        row = db.q1("SELECT status FROM productions WHERE id=?", (pid,))
        if row and row["status"] not in ("rejected", "failed") and release_at(channel_id, int(d)) > now:
            n += 1
    return n


def keep_ahead(channel_id: int, ahead: int = 7) -> dict[str, Any]:
    """Daily job: keep `ahead` episodes made before they are due; warn when the buffer runs low."""
    made = []
    while buffer(channel_id) < ahead:
        d = next_day(channel_id)
        if not d:
            break
        made.append({"day": d, "production_id": start(channel_id, d)})
        break                                          # one at a time: tomorrow's writer needs today's memory
    left = buffer(channel_id)
    if left < 3:
        logs.event("warning", "creative", f"{SHOW}: only {left} episode(s) ready ahead of release")
    return {"queued": made, "buffer": left}


def series_of(p: dict[str, Any]) -> dict[str, Any] | None:
    plan = db.loads(p.get("request"), {}) or {}
    s = plan.get("series")
    return s if isinstance(s, dict) and s.get("name") == SERIES else None


def status(channel_id: int) -> dict[str, Any]:
    st = state(channel_id)
    rows = []
    for d in range(1, DAYS_IN_SEASON + 1):
        pid = (st.get("episodes") or {}).get(str(d))
        row = db.q1("SELECT id, status, stage, title FROM productions WHERE id=?", (pid,)) if pid else None
        rows.append({"day": d, "title": DAYS[d]["title"], "release_utc": release_at(channel_id, d),
                     "production": dict(row) if row else None})
    return {"start": st.get("start"), "release": st.get("release"), "episodes": rows}


# ------------------------------------------------------------------ focus mode and the daily job

SCHEDULE = {"name": "House Arrest: keep the next episodes made (one at a time, in order)",
            "task_type": "house_arrest_tick", "kind": "interval", "interval_minutes": 20}


def focus(channel_id: int, on: bool = True) -> dict[str, Any]:
    """Season mode: every other channel is paused and this channel's own daily videos and trending remakes stop,
    so the Mac works only on House Arrest. Switching it off restores what each channel had before."""
    from .. import scheduler
    from . import remake
    st = state(channel_id)
    if on:
        before = st.get("focus_before") or {}
        for ch in channels.all_channels():
            if str(ch["id"]) not in before:
                before[str(ch["id"])] = {"status": ch["status"], "schedule_enabled": bool(ch.get("schedule_enabled")),
                                         "trend_remake": bool((ch.get("meta") or {}).get("trend_remake"))}
            if ch["id"] == channel_id:
                channels.update(channel_id, {"schedule_enabled": False, "status": "active"}, actor="house_arrest")
                if (ch.get("meta") or {}).get("trend_remake"):
                    remake.enable(channel_id, False, actor="house_arrest")
            elif ch["status"] == "active":
                channels.update(ch["id"], {"status": "paused"}, actor="house_arrest")
        st["focus_before"], st["focus"] = before, True
    else:
        for cid, b in (st.get("focus_before") or {}).items():
            if not channels.get(int(cid)):
                continue
            restore = {"schedule_enabled": b["schedule_enabled"]}
            if b["status"] in ("active", "paused"):
                restore["status"] = b["status"]
            channels.update(int(cid), restore, actor="house_arrest")
            if b.get("trend_remake"):
                try:
                    remake.enable(int(cid), True, actor="house_arrest")
                except ValueError:
                    pass
        st["focus_before"], st["focus"] = {}, False
    _save_state(channel_id, st)
    scheduler.sync_channels()
    ensure_schedule(enabled=on)
    logs.event("info", "creative", f"{SHOW} season mode {'on: other channels paused' if on else 'off: restored'}")
    return {"focus": on, "channels": {cid: b for cid, b in st.get("focus_before", {}).items()}}


def ensure_schedule(enabled: bool = True) -> int:
    from .. import scheduler
    row = db.q1("SELECT id FROM schedules WHERE task_type=?", (SCHEDULE["task_type"],))
    if row:
        db.update("schedules", row["id"], {"enabled": int(enabled)})
        return row["id"]
    s = {**SCHEDULE, "payload": "{}", "time_of_day": None, "days": None, "enabled": int(enabled),
         "created_at": db.iso()}
    s["next_run_at"] = scheduler.next_run(s)
    return db.insert("schedules", s)


def series_channels() -> list[int]:
    return [int(r["key"].rsplit(".", 1)[1]) for r in db.q("SELECT key FROM settings WHERE key LIKE ?",
                                                          (f"series.{SERIES}.%",))]


def tick() -> dict[str, Any]:
    from .. import ops
    if ops.stopped():
        return {"skipped": "emergency stop is on"}
    out = {}
    for cid in series_channels():
        ch = channels.get(cid)
        if not ch or ch["status"] != "active" or not state(cid).get("cast"):
            continue
        out[cid] = keep_ahead(cid)
    return out


def _register() -> None:
    from .. import worker

    @worker.handler("house_arrest_tick")
    def _tick(payload: dict[str, Any], task: dict[str, Any]) -> Any:
        return tick()


_register()


def kids_channel_id() -> int:
    """The series' channel when none is named: the one already running it, else the only kids story channel."""
    running = series_channels()
    if running:
        return running[0]
    kids = [c for c in channels.all_channels() if c.get("status") in ("active", "paused") and
            (c.get("made_for_kids") or "kids" in channels.styles(c))]
    if len(kids) != 1:
        raise SystemExit("Name the channel with --channel N. Channels: " +
                         ", ".join(f"{c['id']}={c['name']}" for c in channels.all_channels()))
    return kids[0]["id"]


def _main() -> None:
    from .. import bootstrap  # noqa: F401  (database, settings, workers' handlers)
    ap = argparse.ArgumentParser(prog="house_arrest")
    ap.add_argument("cmd", choices=["setup", "start", "status", "check", "focus", "unfocus", "audience", "retry"])
    ap.add_argument("--audience", choices=["general", "kids"], default="general")
    ap.add_argument("--channel", type=int, help="studio channel id (default: the kids channel)")
    ap.add_argument("--day", type=int, default=1)
    ap.add_argument("--start", help="Day 1 date, YYYY-MM-DD")
    ap.add_argument("--release", default="17:00", help="daily release time, India time (HH:MM)")
    ap.add_argument("--release-at", help="this day's release time, UTC ISO (e.g. 2026-12-02T16:30:00Z)")
    a = ap.parse_args()
    if not a.channel:
        a.channel = kids_channel_id()
    if a.cmd == "setup":
        setup(a.channel, start=a.start, release=a.release)
        print(json.dumps(focus(a.channel, True), indent=2))
        print(f"Day 1 production: {start(a.channel, 1, release=a.release_at)}")
    elif a.cmd == "audience":
        print(json.dumps(set_audience(a.channel, a.audience), indent=2))
    elif a.cmd == "retry":                     # write the day's script again (after a failed policy check)
        from .. import pipeline
        pid = (state(a.channel).get("episodes") or {}).get(str(a.day))
        if not pid:
            raise SystemExit(f"Day {a.day} has not been started")
        pipeline.reset_to_stage(int(pid), "script")
        print(f"Day {a.day} (production {pid}) is writing its script again")
    elif a.cmd in ("focus", "unfocus"):
        print(json.dumps(focus(a.channel, a.cmd == "focus"), indent=2))
    elif a.cmd == "start":
        print(start(a.channel, a.day, release=a.release_at))
    elif a.cmd == "check":
        from . import kids_policy
        sp = write(a.channel, a.day)
        print(json.dumps(kids_policy.check_script(sp, a.channel, a.day, use_ai=False), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(status(a.channel), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _main()
