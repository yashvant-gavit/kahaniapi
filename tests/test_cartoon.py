import asyncio
import io
import json
import re
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageStat
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import CartoonVideo, Device, utcnow
from app.services import llm as llm_mod
from app.services.cartoon import captions as CAP
from app.services.cartoon import images as IMG
from app.services.cartoon import music as MUS
from app.services.cartoon import pipeline as PIPE
from app.services.cartoon import render as REN
from app.services.cartoon import runner as RUN
from app.services.cartoon import script as SCR
from app.services.cartoon import tts as TTS
from tests.conftest import register

pytestmark = pytest.mark.skipif(not REN.ffmpeg_bin() or not Path("app/assets/fonts").exists(), reason="ffmpeg / fonts not available here")
ADM = {"X-Admin-Key": "adm"}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    s = get_settings()
    for k, v in dict(cartoon_runner="inprocess", cartoon_width=360, cartoon_height=640, cartoon_fps=12, free_cartoons_per_day=1,
                     premium_cartoons_per_day=5, public_base_url="http://t", music_dir=str(tmp_path / "music"), image_provider="fake",
                     tts_provider="fake", cartoon_stale_minutes=20).items():
        monkeypatch.setattr(s, k, v)
    monkeypatch.setattr(IMG, "RETRY_DELAYS", ())
    img, tts = IMG.FakeImages(), TTS.FakeTTS(per_word=0.15)
    IMG.set_image_provider(img)
    TTS.set_tts(tts)
    yield img, tts
    IMG.set_image_provider(None)
    TTS.set_tts(None)


def good_raw(n=4, **over):
    raw = {
        "title": "दोस्ती की तितली", "setting": "A sunny green park in the morning with warm golden light.",
        "characters": [{"id": "c1", "name": "चीनू", "look": "A cheerful 7-year-old boy, slim, big brown eyes, short black spiky hair, bright yellow t-shirt, dark grey shorts"},
                       {"id": "c2", "name": "मीनू", "look": "A cheerful 7-year-old girl, small, hazel eyes, shoulder-length brown hair with a red hairband, red top, navy skirt"}],
        "scenes": [{"narration": f"चीनू और मीनू बगीचे में खेल रहे थे। भाग {i}", "action": f"[c1] and [c2] playing in the park, scene {i}",
                    "characters": ["c1", "c2"], "camera": "zoom_in"} for i in range(1, n + 1)],
    }
    raw.update(over)
    return raw


def parse(raw, lo=4, hi=6):
    return SCR.parse_script(raw, min_scenes=lo, max_scenes=hi)


# ---------- script -------------------------------------------------------------------------------------------------

def test_script_validation():
    sc = parse(good_raw())
    assert len(sc.scenes) == 4 and sc.scenes[0].camera == "zoom_in"
    with pytest.raises(SCR.ScriptError, match="scenes"):
        parse(good_raw(3))
    with pytest.raises(SCR.ScriptError, match="scenes"):
        parse(good_raw(7))
    bad = good_raw()
    bad["characters"][1]["id"] = "c1"
    with pytest.raises(SCR.ScriptError, match="unique"):
        parse(bad)
    bad = good_raw()
    bad["characters"][0]["look"] = "a boy"
    with pytest.raises(SCR.ScriptError, match="detailed look"):
        parse(bad)
    for evil in ("Mickey Mouse and Disney friends", "a boy with a knife and blood", "the Nike logo on his shirt"):
        bad = good_raw()
        bad["scenes"][1]["action"] = evil
        with pytest.raises(SCR.ScriptError, match="disallowed"):
            parse(bad)
    bad = good_raw()
    bad["scenes"][0]["narration"] = "शब्द " * 60
    with pytest.raises(SCR.ScriptError, match="too long"):
        parse(bad)
    bad = good_raw()
    bad["scenes"][2]["narration"] = "तुम बहुत कमीना हो"
    with pytest.raises(SCR.ScriptError, match="children"):
        parse(bad)
    with pytest.raises(SCR.ScriptError, match="missing"):
        parse({"title": "x"})
    odd = good_raw()
    odd["scenes"][0]["camera"], odd["scenes"][1]["characters"] = "spin_wildly", ["c9"]
    sc = parse(odd)
    assert sc.scenes[0].camera in SCR.CAMERAS and sc.scenes[1].characters == ["c1"]  # unknown camera / character are repaired, not fatal


def test_prompts_lock_characters_and_avoid_trademarks():
    sc = parse(good_raw())
    boy = sc.characters[0].look
    solo = good_raw()
    solo["scenes"][1]["characters"], solo["scenes"][1]["action"] = ["c2"], "[c2] looks at a butterfly"
    sc2 = parse(solo)
    for scene in sc.scenes:
        p = SCR.scene_prompt(sc, scene, with_reference=True)
        assert boy in p and sc.characters[1].look in p  # identical, verbatim, in every scene they appear in
        assert "Character 1" in p and "चीनू" not in p  # English labels, no Devanagari names in image prompts
        assert "EXACTLY the same" in p and sc.setting in p and SCR.STYLE in p
    p = SCR.scene_prompt(sc2, sc2.scenes[1], with_reference=False)
    assert boy not in p and sc2.characters[1].look in p and "attached reference" not in p  # only characters present in the scene
    assert "Character 2 looks at a butterfly" in p
    assert not re.search(r"pixar|disney", SCR.STYLE + SCR.character_sheet_prompt(sc), re.I)
    assert "reference sheet" in SCR.character_sheet_prompt(sc)


async def test_write_script_retries_with_feedback():
    seen = []

    class Flaky(llm_mod.FakeLLM):
        async def cartoon_script(self, topic, language, scenes, feedback=None):
            seen.append(feedback)
            return good_raw(2) if feedback is None else good_raw(5)

    llm_mod.set_llm(Flaky())
    sc = await SCR.write_script("दोस्ती", "hi", 5)
    assert len(sc.scenes) == 5 and seen[0] is None and "between 4 and 6" in seen[1]

    class Hopeless(llm_mod.FakeLLM):
        async def cartoon_script(self, *a, **k):
            return {"nope": 1}

    llm_mod.set_llm(Hopeless())
    with pytest.raises(SCR.ScriptError):
        await SCR.write_script("दोस्ती", "hi", 5)


# ---------- captions / music ---------------------------------------------------------------------------------------

def W(t, a, b):
    return TTS.Word(t, a, b)


def test_caption_chunks():
    words = [W("चीनू", 0, .3), W("और", .3, .5), W("मीनू", .5, .8), W("खेल", .8, 1.0), W("रहे", 1.0, 1.2), W("थे।", 1.2, 1.5),
             W("तभी", 1.6, 1.8), W("एक", 1.8, 2.0), W("तितली", 2.0, 2.4), W("दिखी", 4.0, 4.4)]  # a long pause before the last word
    ch = CAP.chunk_words(words, total=5.0)
    assert [c.text for c in ch] == ["चीनू और मीनू खेल रहे थे।", "तभी एक तितली", "दिखी"]
    assert all(a.end <= b.start + 1e-9 for a, b in zip(ch, ch[1:])), "captions never overlap"
    assert ch[1].end <= 2.4 + 0.8 + 1e-9, "a caption does not hang on screen through a long pause"
    assert ch[-1].end <= 5.0 and all(c.end - c.start >= 0.3 for c in ch)
    long = CAP.chunk_words([W(f"शब्द{i}", i * .3, i * .3 + .25) for i in range(14)])
    assert all(len(c.text) <= 40 and len(c.text.split()) <= 6 for c in long) and len(long) >= 3
    assert CAP.chunk_words([]) == []


def test_caption_fallback_without_word_timings_and_png(tmp_path):
    ch = CAP.chunks_for([], "एक दो तीन चार पाँच छह सात आठ नौ दस", 5.0)  # provider gave no timings
    assert len(ch) >= 2 and ch[0].start == 0 and ch[-1].end <= 5.0 + 1e-9
    out = tmp_path / "c.png"
    CAP.render_caption("चीनू और मीनू बगीचे में खेल रहे थे और हँस रहे थे", 720, 1280, out)
    img = Image.open(out)
    assert img.size == (720, 1280) and img.mode == "RGBA"
    bbox = img.getchannel("A").getbbox()
    assert bbox and bbox[0] >= 20 and bbox[2] <= 700 and bbox[1] > 1280 * 0.6  # inside the frame, in the lower part


def test_music_prefers_your_tracks_else_generates_pad(tmp_path):
    ff = REN.ffmpeg_bin()
    assert MUS.pick_track("x") is None
    pad = MUS.music_for(ff, "x", 3.0, tmp_path)
    assert pad.name == "music_pad.wav" and 3.0 <= REN.media_duration(pad) < 5.0
    d = Path(get_settings().music_dir)
    d.mkdir()
    (d / "a.wav").write_bytes(pad.read_bytes())
    (d / "notes.txt").write_text("not music")
    assert MUS.music_for(ff, "x", 3.0, tmp_path) == d / "a.wav"


# ---------- providers ----------------------------------------------------------------------------------------------

REAL_CLIENT = httpx.AsyncClient


def mock_http(monkeypatch, module, handler):
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}))


async def test_gemini_images(monkeypatch):
    import base64

    s = get_settings()
    monkeypatch.setattr(s, "gemini_api_key", "SECRET-KEY")
    seen = []

    def ok(req):
        seen.append((req.url.path, req.headers["x-goog-api-key"], json.loads(req.content)))
        return httpx.Response(200, json={"output_image": {"data": base64.b64encode(b"IMG").decode()}})

    mock_http(monkeypatch, IMG, ok)
    assert await IMG.GeminiImages().generate("a prompt", [b"REF1"]) == b"IMG"
    path, key, body = seen[0]
    assert path == "/v1beta/interactions" and key == "SECRET-KEY" and body["model"] == s.gemini_image_model
    assert body["input"][0] == {"type": "text", "text": "a prompt"} and body["input"][1]["type"] == "image" and base64.b64decode(body["input"][1]["data"]) == b"REF1"
    assert body["response_format"]["aspect_ratio"] == "9:16"

    steps = {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "hi"}, {"type": "image", "data": base64.b64encode(b"IMG2").decode()}]}]}
    mock_http(monkeypatch, IMG, lambda r: httpx.Response(200, json=steps))
    assert await IMG.GeminiImages().generate("p") == b"IMG2"

    mock_http(monkeypatch, IMG, lambda r: httpx.Response(200, json={"steps": []}))
    with pytest.raises(IMG.ImageError, match="no image"):
        await IMG.GeminiImages().generate("p")


async def test_image_retry_and_error_hygiene(monkeypatch):
    import base64

    monkeypatch.setattr(get_settings(), "openai_api_key", "SECRET-KEY")
    monkeypatch.setattr(IMG, "RETRY_DELAYS", (0.0, 0.0))
    n = {"c": 0}

    def flaky(req):
        n["c"] += 1
        return httpx.Response(503) if n["c"] < 3 else httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(b"OK").decode()}]})

    mock_http(monkeypatch, IMG, flaky)
    assert await IMG.OpenAIImages().generate("p") == b"OK" and n["c"] == 3  # 429/5xx are retried

    n["c"] = 0
    mock_http(monkeypatch, IMG, lambda r: (n.__setitem__("c", n["c"] + 1), httpx.Response(401, text="bad key SECRET-KEY"))[1])
    with pytest.raises(IMG.ImageError) as e:
        await IMG.OpenAIImages().generate("secret prompt")
    assert n["c"] == 1 and "SECRET" not in str(e.value) and "secret prompt" not in str(e.value)  # 401 is not retried, nothing leaks
    monkeypatch.setattr(get_settings(), "openai_api_key", "")
    with pytest.raises(IMG.ImageError, match="not set"):
        await IMG.OpenAIImages().generate("p")
    monkeypatch.setattr(get_settings(), "image_provider", "none")
    IMG.set_image_provider(None)
    with pytest.raises(IMG.ImageError):
        IMG.get_image_provider()


async def test_elevenlabs_tts_words_and_request(monkeypatch):
    import base64

    s = get_settings()
    monkeypatch.setattr(s, "elevenlabs_api_key", "xk")
    monkeypatch.setattr(s, "elevenlabs_voice_id", "VOICE1")
    text = "हम चले"
    chars = list(text)
    starts = [i * 0.1 for i in range(len(chars))]
    seen = []

    def h(req):
        seen.append((req.url.path, req.url.params["output_format"], req.headers["xi-api-key"], json.loads(req.content)))
        return httpx.Response(200, json={"audio_base64": base64.b64encode(b"MP3").decode(),
                                         "alignment": {"characters": chars, "character_start_times_seconds": starts, "character_end_times_seconds": [x + .1 for x in starts]}})

    mock_http(monkeypatch, TTS, h)
    sp = await TTS.ElevenLabsTTS().synthesize(text, "hi")
    assert sp.audio == b"MP3" and sp.ext == "mp3" and [w.text for w in sp.words] == ["हम", "चले"]
    assert sp.words[0].start == 0 and abs(sp.words[1].start - 0.3) < 1e-9
    assert seen[0][0] == "/v1/text-to-speech/VOICE1/with-timestamps" and seen[0][2] == "xk" and seen[0][3] == {"text": text, "model_id": "eleven_multilingual_v2"}
    mock_http(monkeypatch, TTS, lambda r: httpx.Response(402))
    with pytest.raises(TTS.TTSError, match="402"):
        await TTS.ElevenLabsTTS().synthesize(text, "hi")
    monkeypatch.setattr(s, "elevenlabs_api_key", "")
    with pytest.raises(TTS.TTSError):
        await TTS.ElevenLabsTTS().synthesize(text, "hi")


def test_spread_words_for_sentence_level_timings():
    ws = TTS.spread_words("एक दो तीन", 1.0, 4.0)
    assert [w.text for w in ws] == ["एक", "दो", "तीन"] and ws[0].start == 1.0 and abs(ws[-1].end - 4.0) < 1e-9
    assert all(a.end <= b.start + 1e-9 for a, b in zip(ws, ws[1:]))


# ---------- pipeline via the API -----------------------------------------------------------------------------------

async def wait_done(client, h, vid, timeout=120):
    stages, last = [], None
    for _ in range(int(timeout / 0.2)):
        last = (await client.get(f"/v1/cartoon/videos/{vid}", headers=h)).json()
        if not stages or stages[-1] != last["stage"]:
            stages.append(last["stage"])
        if last["status"] in ("ready", "failed"):
            return last, stages
        await asyncio.sleep(0.2)
    raise AssertionError(f"job did not finish: {last}")


async def start(client, h, **over):
    body = {"topic": "दो दोस्त और एक खोई हुई तितली", "scenes": 4, **over}
    return await client.post("/v1/cartoon/videos", headers=h, json=body)


def streams(path_or_bytes, tmp_path):
    p = tmp_path / "x.mp4"
    p.write_bytes(path_or_bytes)
    out = subprocess.run([REN.ffmpeg_bin(), "-hide_banner", "-i", str(p)], capture_output=True, text=True).stderr
    return [l.strip() for l in out.splitlines() if "Stream #" in l]


async def test_full_pipeline_end_to_end(client, env, tmp_path, monkeypatch):
    img, tts = env
    s = get_settings()
    monkeypatch.setattr(s, "cartoon_width", 720)
    monkeypatch.setattr(s, "cartoon_height", 1280)
    monkeypatch.setattr(s, "cartoon_fps", 24)
    h = await register(client, "device-cartoon-0001")
    r = await start(client, h)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] in ("queued", "running") and job["video_url"] is None and job["scenes"] == []
    done, stages = await wait_done(client, h, job["id"])
    assert done["status"] == "ready" and done["progress"] == 100 and done["stage"] == "done" and done["error"] is None
    assert [x for x in stages if x in ("script", "images", "voice", "render", "done")][-1] == "done" and "render" in stages or "voice" in stages
    assert done["title"] and len(done["scenes"]) == 4 and all(sc["narration"] for sc in done["scenes"])
    assert done["video_url"].startswith("http://t/media/cartoons/") and done["thumbnail_url"].endswith(".jpg")

    # the MP4: vertical H.264 + AAC, as long as the narration + padding of 4 scenes
    dl = await client.get(done["video_url"].replace("http://t", ""))
    assert dl.status_code == 200 and dl.headers["content-type"] == "video/mp4" and len(dl.content) == done["size_bytes"] > 20_000
    st = streams(dl.content, tmp_path)
    assert any("Video: h264" in x and "720x1280" in x and "24 fps" in x for x in st) and any("Audio: aac" in x for x in st)
    words = sum(len(sc["narration"].split()) for sc in done["scenes"])
    expected = words * 0.15 + 4 * (PIPE.LEAD + PIPE.TAIL)  # FakeTTS: 0.15 s per word (each scene at least 0.8 s)
    assert abs(done["duration_s"] - expected) < 1.5
    th = await client.get(done["thumbnail_url"].replace("http://t", ""))
    assert Image.open(io.BytesIO(th.content)).size == (360, 640)

    # consistency lock: one character sheet first (no reference), then every scene gets the sheet + the verbatim character looks
    assert len(img.calls) == 5 and img.calls[0][1] == 0 and "reference sheet" in img.calls[0][0]
    looks = [c["look"] for c in good_raw()["characters"]]
    for prompt, nrefs in img.calls[1:]:
        assert nrefs == 1 and "EXACTLY the same" in prompt and "Character 1" in prompt and "Character 2" in prompt
    assert len(tts.calls) == 4
    assert not PIPE.work_dir(job["id"]).exists() if False else not PIPE.work_dir(__import__("uuid").UUID(job["id"])).exists()  # work files removed

    # frames: the picture moves (Ken Burns) and a caption is drawn in the lower part while the narration plays
    mp4 = tmp_path / "x.mp4"

    def frame(t):
        out = subprocess.run([REN.ffmpeg_bin(), "-v", "error", "-ss", str(t), "-i", str(mp4), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
                             capture_output=True, check=True).stdout
        return Image.open(io.BytesIO(out)).convert("RGB")

    a, b = frame(0.6), frame(1.4)
    low = (60, 940, 660, 1100)
    assert ImageStat.Stat(a.crop(low).convert("L")).extrema[0][1] > 235, "white caption text visible"
    assert a.tobytes() != b.tobytes()

    # quota: one free video per day
    q = (await client.get("/v1/generate/quota", headers=h)).json()
    assert q["cartoon_free_per_day"] == 1 and q["cartoon_free_left"] == 0 and q["can_generate_cartoon"] is False
    again = await start(client, h)
    assert again.status_code == 429 and again.json()["detail"]["code"] == "quota_exceeded"
    assert [v["id"] for v in (await client.get("/v1/cartoon/videos", headers=h)).json()] == [job["id"]]
    other = await register(client, "device-cartoon-0002")
    assert (await client.get(f"/v1/cartoon/videos/{job['id']}", headers=other)).status_code == 404


async def test_music_is_mixed_in_only_when_asked(client, tmp_path):
    h = await register(client, "device-cartoon-0003")
    await client.post("/v1/admin/daily/generate", headers=ADM, params={"per_mood": 1})  # (just to have content; unrelated)
    results = {}
    for music in (True, False):
        async with db.get_sessionmaker()() as s:
            d = (await s.execute(select(Device).where(Device.device_id == "device-cartoon-0003"))).scalar_one()
            d.bonus_credits = 1
            await s.commit()
        r = await start(client, h, music=music, topic=f"मित्रता की कहानी {music}")
        done, _ = await wait_done(client, h, r.json()["id"])
        assert done["status"] == "ready"
        mp4 = tmp_path / f"m{music}.mp4"
        mp4.write_bytes((await client.get(done["video_url"].replace("http://t", ""))).content)
        tail = subprocess.run([REN.ffmpeg_bin(), "-hide_banner", "-ss", str(done["duration_s"] - 0.65), "-t", "0.4", "-i", str(mp4), "-af", "volumedetect", "-f", "null", "-"],
                              capture_output=True, text=True).stderr  # the last 0.5 s: no narration, only the music (if any)
        results[music] = float(re.search(r"mean_volume:\s*(-?[\d.]+) dB", tail).group(1))
    assert results[False] < -80 and results[True] > results[False] + 6, results


async def test_failure_refunds_then_retry_resumes_without_paying_twice(client, env):
    img, _ = env
    h = await register(client, "device-cartoon-0004")
    real = img.generate
    state = {"n": 0}

    async def dies_on_scene_3(prompt, references=None):
        state["n"] += 1
        if state["n"] == 4:  # call 1 = sheet, 2-3 = scenes 1-2, 4 = scene 3 (scenes run two at a time, so 1-2 finish first)
            raise IMG.ImageError("provider exploded")
        return await real(prompt, references)

    img.generate = dies_on_scene_3
    r = await start(client, h, scenes=4)
    done, _ = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "failed" and done["error"] == "image_failed" and "तस्वीरें" in done["error_message"] and done["video_url"] is None
    assert (await client.get("/v1/generate/quota", headers=h)).json()["cartoon_free_left"] == 1  # refunded
    work = PIPE.work_dir(__import__("uuid").UUID(r.json()["id"]))
    assert (work / "sheet.png").exists() and len(list(work.glob("scene_*.img"))) >= 1  # finished artifacts are kept

    img.generate = real
    img.calls.clear()
    assert (await client.post(f"/v1/cartoon/videos/{r.json()['id']}/retry", headers=h)).status_code == 202
    done, _ = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and done["id"] == r.json()["id"]
    existing = 3 - 1  # at least the sheet + the scenes that had finished are reused
    assert len(img.calls) <= 4 - existing + 1 and not any("reference sheet" in p for p, _ in img.calls), img.calls
    assert (await client.get("/v1/generate/quota", headers=h)).json()["cartoon_free_left"] == 0  # the retry is charged again
    assert (await client.post(f"/v1/cartoon/videos/{r.json()['id']}/retry", headers=h)).status_code == 409  # only failed jobs can be retried


async def test_voice_script_and_render_failures(client, env, monkeypatch):
    img, tts = env
    h = await register(client, "device-cartoon-0005")

    async def boom(text, language):
        raise TTS.TTSError("tts down")

    tts.synthesize = boom
    r = await start(client, h)
    done, _ = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "failed" and done["error"] == "voice_failed"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["cartoon_free_left"] == 1

    class Broken(llm_mod.FakeLLM):
        async def cartoon_script(self, *a, **k):
            raise RuntimeError("llm down")

    llm_mod.set_llm(Broken())
    rr = await start(client, h, topic="एक नई कहानी सुनाओ")
    assert rr.status_code == 202, rr.text
    done, _ = await wait_done(client, h, rr.json()["id"])
    assert done["status"] == "failed" and done["error"] == "script_failed"
    llm_mod.set_llm(llm_mod.FakeLLM())

    def bad_render(*a, **k):
        raise REN.RenderError("ffmpeg exploded")

    monkeypatch.setattr(REN, "scene_clip", bad_render)
    tts.synthesize = TTS.FakeTTS(per_word=0.15).synthesize
    done, _ = await wait_done(client, h, (await start(client, h, topic="तीसरी कहानी का विषय")).json()["id"])
    assert done["status"] == "failed" and done["error"] == "render_failed"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["cartoon_free_left"] == 1


async def test_unavailable_blocked_and_validation(client, monkeypatch):
    h = await register(client, "device-cartoon-0006")
    r = await start(client, h, topic="चीनू की कहानी जो मरना चाहता है")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "support" and "14416" in r.json()["detail"]["message"]
    r = await start(client, h, topic="एक कहानी madarchod के बारे में")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "blocked"
    for bad in ({"scenes": 9}, {"scenes": 2}, {"language": "fr"}, {"topic": "abc"}, {"animation": "magic"}):
        assert (await start(client, h, **bad)).status_code == 422, bad
    assert (await client.post("/v1/cartoon/videos", json={"topic": "कोई विषय है यह"})).status_code == 401
    assert (await client.get("/v1/cartoon/videos/00000000-0000-0000-0000-000000000000", headers=h)).status_code == 404
    assert (await client.get("/v1/generate/quota", headers=h)).json()["cartoon_free_left"] == 1  # nothing above was charged

    IMG.set_image_provider(None)
    monkeypatch.setattr(get_settings(), "image_provider", "gemini")
    monkeypatch.setattr(get_settings(), "gemini_api_key", "")
    r = await start(client, h)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "cartoon_unavailable" and "gemini" not in r.text  # no internals for the user
    assert (await client.get("/v1/generate/quota", headers=h)).json()["cartoon_free_left"] == 1
    health = (await client.get("/v1/admin/cartoon/health", headers=ADM)).json()
    assert health["ready"] is False and any("gemini" in p for p in health["problems"]) and health["image_provider"] == "gemini"
    cfg = (await client.get("/v1/config", headers=h)).json()
    assert cfg["cartoon"]["enabled"] is False and cfg["cartoon"]["scenes_max"] == 6


async def test_i2v_request_falls_back_and_stale_jobs_are_refunded(client):
    h = await register(client, "device-cartoon-0007")
    r = await start(client, h, animation="i2v")
    assert r.json()["animation"] == "i2v"
    done, _ = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and done["animation"] == "kenburns"  # honest about what was used

    # a queued job nobody picked up (worker down / server restarted) is failed + refunded when polled
    async with db.get_sessionmaker()() as s:
        d = (await s.execute(select(Device).where(Device.device_id == "device-cartoon-0007"))).scalar_one()
        job = CartoonVideo(device_id=d.id, topic="पुरानी कहानी", status="running", stage="images", updated_at=utcnow() - timedelta(minutes=30))
        s.add(job)
        await s.flush()
        from app.models import Generation
        s.add(Generation(device_id=d.id, kind="cartoon", input_text=str(job.id), mood="love", outcome="ok"))
        await s.commit()
        jid = job.id
    got = (await client.get(f"/v1/cartoon/videos/{jid}", headers=h)).json()
    assert got["status"] == "failed" and got["error"] == "timeout" and "देर" in got["error_message"]


async def test_runner_falls_back_to_inprocess_when_redis_is_down(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(s, "cartoon_runner", "auto")
    h = await register(client, "device-cartoon-0008")
    t0 = asyncio.get_event_loop().time()
    r = await start(client, h)
    assert r.status_code == 202 and asyncio.get_event_loop().time() - t0 < 8  # does not hang on a dead Redis
    done, _ = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready"  # ran in-process

    monkeypatch.setattr(s, "cartoon_runner", "arq")  # strict mode: no silent fallback, the user gets an error and is refunded
    async with db.get_sessionmaker()() as sess:
        d = (await sess.execute(select(Device).where(Device.device_id == "device-cartoon-0008"))).scalar_one()
        d.bonus_credits = 1
        await sess.commit()
    r = await start(client, h, topic="एक और नई कहानी का विषय")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "cartoon_unavailable"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["bonus_credits"] == 1


async def test_cleanup_old(client):
    h = await register(client, "device-cartoon-0009")
    r = await start(client, h)
    done, _ = await wait_done(client, h, r.json()["id"])
    f = PIPE.out_dir() / Path(done["video_url"]).name
    assert f.exists()
    async with db.get_sessionmaker()() as s:
        j = await s.get(CartoonVideo, __import__("uuid").UUID(done["id"]))
        j.created_at = utcnow() - timedelta(days=get_settings().cartoon_retention_days + 1)
        await s.commit()
    async with db.get_sessionmaker()() as s:
        assert await PIPE.cleanup_old(s) == {"expired": 1}
    assert not f.exists()
    got = (await client.get(f"/v1/cartoon/videos/{done['id']}", headers=h)).json()
    assert got["status"] == "expired" and got["video_url"] is None
