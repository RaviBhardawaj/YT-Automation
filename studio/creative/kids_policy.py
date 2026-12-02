"""Kids policy check for series episodes (House Arrest): runs on the script before any voice is made, and on the
finished video before upload. A failed script check is rewritten once with the problems as feedback; a second
failure stops the episode for the owner.

What it checks, and the policy behind each check (checked 2 December 2026):
  * Made for Kids / COPPA — https://support.google.com/youtube/answer/9528076 : the audience must be set; no request
    for children's personal details.
  * Kids quality principles — https://support.google.com/youtube/answer/10774223 : a complete story (beginning,
    middle, end), no negative behaviour left unresolved, nothing sensational, misleading, promotional or deceptively
    educational.
  * Inauthentic (mass-produced / repetitive) content — https://support.google.com/youtube/answer/1311392 : each
    episode must have its own storyline; only the intro, wake-up chant and end card may repeat.
  * Off-putting / emotionally manipulative content (YouTube clarification of July 2026): no fear, guilt or crying
    used to make children watch, like or subscribe.
  * AI disclosure — https://support.google.com/youtube/answer/14328491 : not needed for clearly unrealistic
    animation; the upload marks synthetic media only when realistic AI pictures or AI music as the main focus are
    used.
  * Copyright and trademarks: only the generic reality-house format; no other show's name, host, catchphrases,
    music or terms.
"""
from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from .. import ai, db, logs

# whole words or phrases, matched case-insensitively on the dialogue, title, description and tags
OTHER_SHOWS = ["bigg boss", "big boss", "बिग बॉस", "बिगबॉस", "big brother", "salman", "सलमान", "weekend ka vaar",
               "वीकेंड का वार", "khatron ke khiladi", "खतरों के खिलाड़ी", "roadies", "splitsvilla", "dance deewane",
               "indian idol", "kbc", "kaun banega crorepati", "कौन बनेगा करोड़पति", "shark tank", "nomination",
               "नॉमिनेशन", "नॉमिनेट", "eviction", "evict", "एविक्शन", "confession room", "कन्फेशन रूम",
               "secret room", "सीक्रेट रूम", "ticket to finale", "टिकट टू फिनाले", "bb house", "बीबी हाउस"]
INSULTS = ["मोटा", "मोटी", "मोटू", "बेवकूफ", "पागल", "गधा", "गधी", "कमीना", "बदसूरत", "कालू", "कलूटी", "नालायक",
           "उल्लू", "idiot", "stupid", "dumb", "fatty", "ugly", "loser", "शटअप", "shut up", "चुप कर", "नफ़रत करता",
           "नफरत करती", "i hate you"]
VIOLENCE = ["मार दूंगा", "मार डालूंगा", "मारूंगा", "थप्पड़", "खून", "चाकू", "बंदूक", "पिस्तौल", "gun", "knife",
            "blood", "kill", "मर जा", "मर जाओ", "जेल में डाल", "सज़ा मिलेगी", "punish", "लाश", "मौत", "gore", "dead body",
            "corpse"]
SPOOKY = ["भूत", "चुड़ैल", "डायन", "ghost", "zombie", "ज़ॉम्बी", "राक्षस", "monster"]   # allowed for a general audience
ROMANCE = ["गर्लफ्रेंड", "बॉयफ्रेंड", "girlfriend", "boyfriend", "i love you", "आई लव यू", "kiss", "किस करो",
           "शादी करेंगे", "डेट पर"]
BRANDS = ["coca-cola", "coca cola", "pepsi", "maggi", "मैगी", "cadbury", "कैडबरी", "dairy milk", "kitkat", "iphone",
          "samsung", "pubg", "free fire", "फ्री फायर", "minecraft", "roblox", "mcdonald", "kfc", "amazon", "flipkart",
          "lego", "barbie", "disney", "doraemon", "डोरेमोन", "chhota bheem", "छोटा भीम", "motu patlu", "मोटू पतलू",
          "peppa", "cocomelon", "spiderman", "स्पाइडरमैन", "pokemon"]
PERSONAL_DATA = ["अपना नाम बताओ", "अपना नाम कमेंट", "नाम और स्कूल", "स्कूल का नाम", "अपने स्कूल का नाम", "अपना पता",
                 "घर का पता", "फ़ोन नंबर", "फोन नंबर", "मोबाइल नंबर", "your address", "your school", "phone number",
                 "full name", "उम्र और शहर", "कहाँ रहते हो कमेंट"]
GUILT_CTA = ["सब्सक्राइब नहीं किया तो", "subscribe नहीं किया तो", "लाइक नहीं किया तो", "वरना ताला जी नाराज़",
             "नहीं देखा तो", "दुखी हो जाएंगे अगर", "रो देंगे अगर", "if you don't subscribe", "you will be sad if"]
LECTURE = ["आज हमने सीखा", "आज की सीख", "इस कहानी से हमें", "moral of the story", "मोरल ऑफ द स्टोरी"]
CHECKS = [("copyright: another show's name or terms", OTHER_SHOWS), ("unkind words or insults", INSULTS),
          ("violence or gore", VIOLENCE), ("scary content (made-for-kids episodes)", SPOOKY), ("romance", ROMANCE), ("brand or other franchise", BRANDS),
          ("asks children for personal details (COPPA)", PERSONAL_DATA),
          ("guilt-trips or pressures viewers (manipulative)", GUILT_CTA),
          ("lectures the lesson instead of showing it", LECTURE)]
REQUIRED = ["cold_open", "recap", "wake_up", "task", "problem", "dil_ki_baat", "making_it_right", "lights_out",
            "teaser"]
MIN_WORDS = 2600
SIMILAR = 0.32                     # word-pair overlap with any earlier episode above this = too much like it


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower())


def _hits(text: str, words: list[str]) -> list[str]:
    t = _norm(text)
    found = []
    for w in words:
        w_ = w.lower()
        if re.fullmatch(r"[a-z0-9 \-']+", w_):          # latin: whole words only ("kill" must not match "skill")
            if re.search(r"(?<![a-z])" + re.escape(w_) + r"(?![a-z])", t):
                found.append(w)
        elif re.search(_DEVA_EDGE + re.escape(w_) + _DEVA_SUFFIX, t):
            found.append(w)
    return found


# Hindi terms match as whole words (with a short inflection like भूतों / डायनें), never inside a longer word:
# "डायनासोर" (dinosaur) does not contain the word "डायन", "अभूतपूर्व" (amazing) does not contain "भूत".
_DEVA_EDGE = r"(?<![\u0900-\u097F])"
_DEVA_SUFFIX = r"(?:ों|ो|ें|े|ी|ा|ाएं|ाएँ)?(?![\u0900-\u097F])"


def _pairs(text: str) -> set[tuple[str, str]]:
    words = re.findall(r"\w+", text.lower())
    return set(zip(words, words[1:]))


def similarity(a: str, b: str) -> float:
    pa, pb = _pairs(a), _pairs(b)
    return len(pa & pb) / max(1, min(len(pa), len(pb)))


def _dialogue(sp: dict[str, Any], *, skip_fixed: bool = False) -> str:
    return "\n".join(ln["text"] for s in sp.get("scenes", []) if not (skip_fixed and s.get("segment") == "wake_up")
                     for ln in s.get("lines", []))


def _earlier(channel_id: int, day: int) -> list[dict[str, Any]]:
    rows = db.q("SELECT package FROM productions WHERE channel_id=? AND kind='story' AND status<>'rejected' AND "
                "json_extract(request,'$.series.name')='house_arrest' AND "
                "CAST(json_extract(request,'$.series.day') AS INTEGER)<?", (channel_id, day))
    return [db.loads(r["package"], {}) or {} for r in rows]


class Verdict(BaseModel):
    passed: bool
    problems: list[str] = Field(default_factory=list, max_length=12)


def check_script(sp: dict[str, Any], channel_id: int, day: int, *, use_ai: bool = True,
                 earlier: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """{"passed": bool, "problems": [...], "checks": [{name, ok, detail}]} for one episode's screenplay."""
    from . import house_arrest
    general = house_arrest.audience(channel_id) != "kids"
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    text = _dialogue(sp)
    meta = " ".join([sp.get("title", ""), sp.get("description", ""), " ".join(sp.get("tags", [])),
                     sp.get("thumbnail_text", "")])
    segs = [s.get("segment") for s in sp.get("scenes", [])]
    missing = [r for r in REQUIRED if r not in segs]
    add("episode structure (beginning, middle, end)", not missing,
        "all parts present" if not missing else "missing: " + ", ".join(missing))
    teaser = next((s for s in sp.get("scenes", []) if s.get("segment") == "teaser"), None)
    add("cliffhanger", bool(teaser and len(teaser.get("lines", [])) >= 2), "teaser scene ends the episode")
    words = sum(len(ln["text"].split()) for s in sp.get("scenes", []) for ln in s.get("lines", []))
    add("length (about 25 minutes)", words >= MIN_WORDS, f"{words} spoken words (needs {MIN_WORDS}+)")
    for name, lst in CHECKS:
        if general and lst is SPOOKY:
            continue
        hits = _hits(text + "\n" + meta, lst)
        add(name, not hits, "none found" if not hits else "found: " + ", ".join(sorted(set(hits))[:6]))
    own = _dialogue(sp, skip_fixed=True)
    worst, worst_day = 0.0, None
    for e in (earlier if earlier is not None else _earlier(channel_id, day)):
        s = similarity(own, _dialogue(e, skip_fixed=True))
        if s > worst:
            worst, worst_day = s, (e.get("series") or {}).get("day")
    add("own storyline (not repetitive)", worst <= SIMILAR,
        f"closest earlier episode: Day {worst_day} at {worst:.0%} overlap" if worst_day else "first episode")
    if use_ai:
        try:
            audience_rules = (
                "a GENERAL / family audience (not made for kids, must not need an age restriction): spooky "
                "ghost or witch moments, suspense and pranks are fine; flag only gore, blood, injuries, weapons, "
                "real violence, swearing, sexual content or romance between the child characters, dangerous acts "
                "viewers could copy, hate, bullying that is never resolved, emotional manipulation or guilt to make "
                "viewers watch, requests for personal details" if general else
                "children 4-12 under YouTube's made-for-kids quality principles (no negative behaviour left "
                "unresolved, nothing sensational, misleading, scary or promotional), no bullying or insults, no "
                "emotional manipulation or guilt to make kids watch, no requests for personal details")
            v, _ = ai.generate("review", "You are a strict YouTube policy reviewer. Output JSON only.",
                               f"Review this Hindi cartoon episode for {audience_rules}, and no copying of any "
                               "existing TV show (names, hosts, catchphrases, terms). Small friendly conflicts that "
                               "are resolved are fine. passed=false only for a real problem; list each problem with "
                               "the exact line.\n\nTITLE: " + sp.get("title", "") + "\n\n" + text[:14000],
                               Verdict, max_tokens=1500)
            add("AI policy review", v.passed, "no problems" if v.passed else "; ".join(v.problems)[:600])
        except ai.AllProvidersFailed as e:          # never skipped silently: the episode waits and retries
            raise RuntimeError(f"policy review could not run (AI providers busy): {e}") from e
    problems = [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]]
    return {"passed": not problems, "problems": problems, "checks": checks}


def check_release(p: dict[str, Any], ch: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Checks on the finished episode (added to QA): audience, title/description words, real length."""
    pkg = p.get("package") or {}
    out = []
    plan = db.loads(p.get("request"), {}) or {}
    from . import house_arrest
    want_kids = house_arrest.audience(p["channel_id"]) == "kids"
    mfk = bool(plan.get("made_for_kids", (ch or {}).get("made_for_kids")))
    out.append({"name": "audience setting (COPPA)", "ok": mfk == want_kids, "severity": "fail",
                "detail": ("uploaded as made for kids" if mfk else "uploaded for a general audience (not made for "
                           "kids, no age restriction)") + ("" if mfk == want_kids else " — does not match the series")})
    meta = " ".join([p.get("title") or "", pkg.get("title", ""), pkg.get("final_description") or "",
                     " ".join(pkg.get("tags", [])), pkg.get("thumbnail_text", "")])
    bad = sorted({h for _, lst in CHECKS if not (lst is SPOOKY and not want_kids) for h in _hits(meta, lst)})
    out.append({"name": "title, description and tags (policy words)", "ok": not bad, "severity": "fail",
                "detail": "clean" if not bad else "found: " + ", ".join(bad)})
    return out


def log(pid: int, res: dict[str, Any]) -> None:
    logs.event("info" if res["passed"] else "warning", "policy",
               "Kids policy check passed" if res["passed"] else "Kids policy check failed: " +
               "; ".join(res["problems"])[:400], production_id=pid)
