import asyncio
import io
import re
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

from app.core import db
from app.core.config import get_settings
from app.models import Device, StylizeJob, utcnow
from app.services.cartoon import images as IMG
from app.services.cartoon import render as CR
from app.services.stylize import pipeline as PIPE
from app.services.stylize import presets, render, validate
from tests.conftest import register

pytestmark = pytest.mark.skipif(not CR.ffmpeg_bin(), reason="ffmpeg not available here")
ADM = {"X-Admin-Key": "adm"}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    s = get_settings()
    for k, v in dict(stylize_runner="inprocess", public_base_url="http://t", image_provider="fake", media_dir=str(tmp_path / "media"),
                     stylize_video_max_frames=20, stylize_video_key_fps=2.0, stylize_output_fps=12, free_stylize_per_day=3,
                     free_stylize_videos_per_day=1, stylize_stale_minutes=30, stylize_max_image_mb=10, stylize_max_video_mb=50).items():
        monkeypatch.setattr(s, k, v)
    monkeypatch.setattr(IMG, "RETRY_DELAYS", ())
    img = IMG.FakeImages()
    IMG.set_image_provider(img)
    yield img
    IMG.set_image_provider(None)


# ---------- media factories ----------------------------------------------------------------------------------------

def jpg(w=800, h=500, exif_orientation=None, gps=False) -> bytes:
    im = Image.linear_gradient("L").resize((w, h)).convert("RGB")
    ex = Image.Exif()
    if exif_orientation:
        ex[0x0112] = exif_orientation
    if gps:
        ex[0x010F] = "SecretPhoneMaker"
        ex.get_ifd(0x8825)[1] = "N"  # a GPS IFD entry
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=ex)
    return buf.getvalue()


def fmt(kind, w=300, h=300) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 90, 40)).save(buf, kind)
    return buf.getvalue()


def make_video(path: Path, seconds=3, size="640x360", ext="mp4", audio=True) -> Path:
    cmd = [CR.ffmpeg_bin(), "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=24:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest" if audio else "-an", str(path.with_suffix("." + ext))]
    subprocess.run(cmd, check=True)
    return path.with_suffix("." + ext)


def streams(data_or_path, tmp_path: Path) -> list[str]:
    p = data_or_path
    if isinstance(data_or_path, bytes):
        p = tmp_path / "probe.mp4"
        p.write_bytes(data_or_path)
    out = subprocess.run([CR.ffmpeg_bin(), "-hide_banner", "-i", str(p)], capture_output=True, text=True).stderr
    return [l.strip() for l in out.splitlines() if "Stream #" in l]


async def post(client, h, data: bytes, name="p.jpg", ctype="image/jpeg", **form):
    form.setdefault("style", "3d_pixar")
    form = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in form.items()}
    return await client.post("/v1/stylize/jobs", headers=h, files={"file": (name, data, ctype)}, data=form)


async def wait_done(client, h, jid, timeout=90):
    last = None
    for _ in range(int(timeout / 0.2)):
        last = (await client.get(f"/v1/stylize/jobs/{jid}", headers=h)).json()
        if last["status"] in ("ready", "failed"):
            return last
        await asyncio.sleep(0.2)
    raise AssertionError(f"job did not finish: {last}")


def stored_files() -> list[str]:
    return sorted(p.name for d in (PIPE.in_dir(), PIPE.out_dir()) if d.is_dir() for p in d.iterdir())


# ---------- validation ---------------------------------------------------------------------------------------------

def test_sniff_uses_bytes_not_names():
    assert validate.sniff(jpg()[:16]) == ("image", "jpg") and validate.sniff(fmt("PNG")[:16]) == ("image", "png") and validate.sniff(fmt("WEBP")[:16]) == ("image", "webp")
    assert validate.sniff(b"\x00\x00\x00\x18ftypmp42" + b"\0" * 8) == ("video", "mp4") and validate.sniff(b"\x00\x00\x00\x14ftypqt  " + b"\0" * 8) == ("video", "mov")
    assert validate.sniff(b"MZ\x90\x00 an exe renamed to .jpg") is None and validate.sniff(b"<html>") is None and validate.sniff(b"") is None


async def test_upload_rejections(client, tmp_path, monkeypatch):
    h = await register(client, "device-style-0001")
    r = await post(client, h, b"MZ\x90\x00" + b"x" * 500, name="virus.jpg")  # name and content-type lie
    assert r.status_code == 415 and r.json()["detail"]["code"] == "unsupported_type"
    r = await post(client, h, jpg()[:600], name="cut.jpg")  # truncated JPEG
    assert r.status_code == 422 and r.json()["detail"]["code"] == "corrupt_file"
    r = await post(client, h, fmt("PNG", 60, 60), name="tiny.png", ctype="image/png")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "too_small"
    r = await post(client, h, b"")
    assert r.status_code in (415, 422)
    monkeypatch.setattr(get_settings(), "stylize_max_image_mb", 1)
    r = await post(client, h, jpg(3000, 2000) + b"\0" * 1_200_000)
    assert r.status_code == 413 and r.json()["detail"]["code"] == "too_large"
    assert stored_files() == [] and not list(PIPE.in_dir().glob("*.part")), "rejected uploads leave nothing on disk"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["stylize_free_left"] == 3, "rejections are never charged"
    assert (await client.post("/v1/stylize/jobs", files={"file": ("a.jpg", jpg(), "image/jpeg")}, data={"style": "3d_pixar"})).status_code == 401


async def test_video_validation(client, tmp_path):
    h = await register(client, "device-style-0002")
    long = make_video(tmp_path / "long", seconds=12, size="320x180")
    r = await post(client, h, long.read_bytes(), "l.mp4", "video/mp4")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "too_long" and "10" in r.json()["detail"]["message"]
    r = await post(client, h, b"\x00\x00\x00\x18ftypmp42" + b"\0" * 400, "bad.mp4", "video/mp4")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "corrupt_file"
    just = make_video(tmp_path / "ok10", seconds=10, size="320x180", audio=False)
    assert validate.inspect_video(just)[2] == pytest.approx(10.0, abs=0.2)  # exactly at the limit is fine
    w, h_, d = validate.inspect_video(make_video(tmp_path / "ok", seconds=2, size="320x180", ext="mov"))
    assert (w, h_) == (320, 180) and 1.8 < d < 2.3
    assert stored_files() == []
    assert (await client.get("/v1/generate/quota", headers=h)).json()["stylize_video_free_left"] == 1


def test_exif_orientation_is_respected(tmp_path):
    p = tmp_path / "rot.jpg"
    p.write_bytes(jpg(400, 200, exif_orientation=6))  # stored 400x200, displayed 200x400
    assert validate.inspect_image(p) == (200, 400)


async def test_style_and_prompt_validation(client, env):
    h = await register(client, "device-style-0003")
    assert [s["key"] for s in (await client.get("/v1/stylize/styles")).json()] == ["3d_pixar", "anime_ghibli", "comic_art", "clay_3d"]
    r = await post(client, h, jpg(), style="oil_painting")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "bad_style"
    for bad in ("make it like Mickey Mouse", "in the style of Disney", "Nike logo on the shirt"):
        r = await post(client, h, jpg(), custom_prompt=bad)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "blocked", bad
    r = await post(client, h, jpg(), custom_prompt="मैं मरना चाहता हूँ")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "support"
    assert (await post(client, h, jpg(), custom_prompt="x" * 300)).status_code == 422
    r = await post(client, h, jpg(), animate=True, name="p.jpg")
    assert r.status_code == 202  # animate is fine for photos
    assert stored_files()  # (one job so far)


async def test_animate_flag_rejected_for_video(client, tmp_path):
    h = await register(client, "device-style-0004")
    v = make_video(tmp_path / "v", seconds=2, size="320x180")
    r = await post(client, h, v.read_bytes(), "v.mp4", "video/mp4", animate=True)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "animate_only_for_photo"
    assert stored_files() == [] and (await client.get("/v1/generate/quota", headers=h)).json()["stylize_video_free_left"] == 1


# ---------- image job ----------------------------------------------------------------------------------------------

async def test_image_job_end_to_end_and_privacy(client, env, tmp_path):
    img = env
    h = await register(client, "device-style-0005")
    original = jpg(800, 500, gps=True)
    r = await post(client, h, original, custom_prompt="warm sunset colours")
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["kind"] == "image" and job["status"] in ("queued", "running") and job["result_url"] is None and job["animate"] is False
    done = await wait_done(client, h, job["id"])
    assert done["status"] == "ready" and done["progress"] == 100 and done["result_kind"] == "image" and done["animation_url"] is None
    assert done["result_url"] == f"http://t/v1/stylize/jobs/{job['id']}/result" and done["original_url"].endswith("/original")

    res = await client.get("/v1/stylize/jobs/" + job["id"] + "/result", headers=h)
    assert res.status_code == 200 and res.headers["content-type"] == "image/png" and res.headers["cache-control"] == "private, no-store"
    assert Image.open(io.BytesIO(res.content)).size == (800, 500), "same shape as the photo"
    before = await client.get(done["original_url"].replace("http://t", ""), headers=h)
    assert before.status_code == 200 and before.content == original and before.headers["content-type"] == "image/jpeg"

    # what the provider received: one clean reference photo, the style look, the user's note, never a trademark; the right aspect ratio
    prompt, nrefs = img.calls[0]
    assert len(img.calls) == 1 and nrefs == 1 and img.aspects[0] == "3:2"
    assert presets.STYLES["3d_pixar"].look in prompt and "warm sunset colours" in prompt and "recognisable" in prompt
    assert not re.search(r"pixar|disney|ghibli|studio", prompt, re.I)
    ref = Image.open(io.BytesIO(img.references[0][0]))
    assert ref.size == (800, 500) and not dict(ref.getexif()), "metadata (EXIF/GPS) is not forwarded"

    # nobody else can see it, and it is not on a public static path
    other = await register(client, "device-style-0006")
    for part in ("", "/original", "/result", "/animation"):
        assert (await client.get(f"/v1/stylize/jobs/{job['id']}{part}", headers=other)).status_code == 404
        assert (await client.get(f"/v1/stylize/jobs/{job['id']}{part}")).status_code == 401
    assert (await client.get(f"/media/stylize_out/{job['id']}.png")).status_code == 404
    assert (await client.get(f"/media/stylize_in/{job['id']}.jpg")).status_code == 404
    assert [j["id"] for j in (await client.get("/v1/stylize/jobs", headers=h)).json()] == [job["id"]]
    assert not PIPE.work_dir(__import__("uuid").UUID(job["id"])).exists()


async def test_each_style_changes_the_prompt(client, env):
    h = await register(client, "device-style-0007")
    s = get_settings()
    s.free_stylize_per_day = 10
    for key in presets.STYLES:
        r = await post(client, h, jpg(300, 300), style=key)
        await wait_done(client, h, r.json()["id"])
    prompts = [p for p, _ in env.calls]
    assert len(set(prompts)) == 4 and all(presets.STYLES[k].look in p for k, p in zip(presets.STYLES, prompts))
    assert not any(re.search(r"pixar|disney|ghibli", p, re.I) for p in prompts)


async def test_image_with_animation_is_a_silent_five_second_mp4(client, env, tmp_path):
    h = await register(client, "device-style-0008")
    r = await post(client, h, jpg(600, 800), animate=True)
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and done["animate"] and done["animation_url"].endswith("/animation")
    mp4 = await client.get(done["animation_url"].replace("http://t", ""), headers=h)
    assert mp4.status_code == 200 and mp4.headers["content-type"] == "video/mp4"
    st = streams(mp4.content, tmp_path)
    assert any("Video: h264" in x and "600x800" in x for x in st) and not any("Audio:" in x for x in st), st  # -an: no audio stream at all
    (tmp_path / "a.mp4").write_bytes(mp4.content)
    assert CR.media_duration(tmp_path / "a.mp4") == pytest.approx(5.0, abs=0.3)
    still = await client.get(done["result_url"].replace("http://t", ""), headers=h)
    assert still.headers["content-type"] == "image/png"


async def test_provider_failure_refunds_and_retry_works(client, env):
    h = await register(client, "device-style-0009")
    real = env.generate

    async def broken(prompt, references=None, aspect=None):
        raise IMG.ImageError("provider exploded")

    env.generate = broken
    r = await post(client, h, jpg())
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "failed" and done["error"] == "style_failed" and "कार्टून" in done["error_message"] and done["result_url"] is None
    assert (await client.get("/v1/generate/quota", headers=h)).json()["stylize_free_left"] == 3  # refunded
    assert (await client.get(f"/v1/stylize/jobs/{r.json()['id']}/result", headers=h)).status_code == 409
    env.generate = real
    assert (await client.post(f"/v1/stylize/jobs/{r.json()['id']}/retry", headers=h)).status_code == 202
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and (await client.get("/v1/generate/quota", headers=h)).json()["stylize_free_left"] == 2
    assert (await client.post(f"/v1/stylize/jobs/{r.json()['id']}/retry", headers=h)).status_code == 409


async def test_garbage_from_provider_is_a_failure(client, env):
    h = await register(client, "device-style-0010")

    async def garbage(prompt, references=None, aspect=None):
        return b"this is not an image"

    env.generate = garbage
    done = await wait_done(client, h, (await post(client, h, jpg())).json()["id"])
    assert done["status"] == "failed" and done["error"] == "style_failed"


async def test_quota_and_unavailable(client, env, monkeypatch):
    h = await register(client, "device-style-0011")
    monkeypatch.setattr(get_settings(), "free_stylize_per_day", 1)
    first = await post(client, h, jpg())
    assert first.status_code == 202
    again = await post(client, h, jpg())
    assert again.status_code == 429 and again.json()["detail"]["code"] == "quota_exceeded"
    assert len(stored_files()) >= 1 and not [f for f in stored_files() if not f.startswith(first.json()["id"])], "the refused upload is not kept"
    await wait_done(client, h, first.json()["id"])

    # a provider that cannot take a photo as input is reported as a setup problem, not silently used
    IMG.set_image_provider(None)
    monkeypatch.setattr(get_settings(), "image_provider", "openai")
    monkeypatch.setattr(get_settings(), "openai_api_key", "k")
    r = await post(client, h, jpg())
    assert r.status_code == 503 and r.json()["detail"]["code"] == "stylize_unavailable" and "openai" not in r.text
    health = (await client.get("/v1/admin/stylize/health", headers=ADM)).json()
    assert health["ready"] is False and any("cannot take a photo" in p for p in health["problems"])
    cfg = (await client.get("/v1/config", headers=h)).json()["stylize"]
    assert cfg["enabled"] is False and cfg["max_video_seconds"] == 10 and cfg["styles"] == list(presets.STYLES)


# ---------- video job ----------------------------------------------------------------------------------------------

async def test_video_job_is_restyled_silent_and_same_shape(client, env, tmp_path):
    img = env
    h = await register(client, "device-style-0012")
    src = make_video(tmp_path / "src", seconds=3, size="640x360")
    assert any("Audio:" in x for x in streams(src, tmp_path)), "test input really has sound"
    r = await post(client, h, src.read_bytes(), "clip.mp4", "video/mp4", style="anime_ghibli")
    assert r.status_code == 202, r.text
    assert r.json()["kind"] == "video" and r.json()["duration_s"] == pytest.approx(3, abs=0.2) and (r.json()["width"], r.json()["height"]) == (640, 360)
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and done["frames_total"] == 6 and done["frames_done"] == 6 and done["result_kind"] == "video" and done["animation_url"] is None

    mp4 = await client.get(done["result_url"].replace("http://t", ""), headers=h)
    assert mp4.headers["content-type"] == "video/mp4"
    st = streams(mp4.content, tmp_path)
    assert any("Video: h264" in x and "640x360" in x and "12 fps" in x for x in st) and not any("Audio:" in x for x in st), st
    (tmp_path / "o.mp4").write_bytes(mp4.content)
    assert CR.media_duration(tmp_path / "o.mp4") == pytest.approx(3.0, abs=0.2)

    # consistency: frame 1 alone first, then every other frame gets (its own photo + the finished frame 1) as references
    assert len(img.calls) == 6 and img.calls[0][1] == 1 and all(n == 2 for _, n in img.calls[1:])
    assert "second attached image" not in img.calls[0][0] and all("second attached image" in p for p, _ in img.calls[1:])
    assert all(presets.STYLES["anime_ghibli"].look in p for p, _ in img.calls) and set(img.aspects) == {"16:9"}
    assert not PIPE.work_dir(__import__("uuid").UUID(r.json()["id"])).exists()
    before = await client.get(done["original_url"].replace("http://t", ""), headers=h)
    assert before.content == src.read_bytes(), "the untouched original (with its sound) stays available as the before"

    q = (await client.get("/v1/generate/quota", headers=h)).json()
    assert q["stylize_video_free_left"] == 0 and q["can_stylize_video"] is False and q["stylize_free_left"] == 3, "photo and video quotas are separate"
    clip2 = await post(client, h, src.read_bytes(), "clip.mp4", "video/mp4")
    assert clip2.status_code == 429


async def test_vertical_phone_video_keeps_its_shape_and_frame_cap(client, env, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "stylize_video_max_frames", 4)
    h = await register(client, "device-style-0013")
    src = make_video(tmp_path / "v", seconds=5, size="360x640", ext="mov", audio=False)
    r = await post(client, h, src.read_bytes(), "v.mov", "video/quicktime")
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and done["frames_total"] == 4 and len(env.calls) == 4  # the cost cap holds
    mp4 = (await client.get(done["result_url"].replace("http://t", ""), headers=h)).content
    assert any("360x640" in x for x in streams(mp4, tmp_path)) and set(env.aspects) == {"9:16"}
    assert (await client.get(done["original_url"].replace("http://t", ""), headers=h)).headers["content-type"] == "video/quicktime"


async def test_video_failure_keeps_finished_frames_for_retry(client, env, tmp_path):
    h = await register(client, "device-style-0014")
    real, n = env.generate, {"c": 0}

    async def flaky(prompt, references=None, aspect=None):
        n["c"] += 1
        if n["c"] == 4:
            raise IMG.ImageError("boom")
        return await real(prompt, references, aspect)

    env.generate = flaky
    src = make_video(tmp_path / "s", seconds=3, size="320x180")
    r = await post(client, h, src.read_bytes(), "s.mp4", "video/mp4")
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "failed" and done["error"] == "style_failed"
    assert (await client.get("/v1/generate/quota", headers=h)).json()["stylize_video_free_left"] == 1
    work = PIPE.work_dir(__import__("uuid").UUID(r.json()["id"]))
    kept = len(list((work / "styled").glob("s*.png")))
    assert kept >= 1

    env.generate, env.calls = real, []
    assert (await client.post(f"/v1/stylize/jobs/{r.json()['id']}/retry", headers=h)).status_code == 202
    done = await wait_done(client, h, r.json()["id"])
    assert done["status"] == "ready" and len(env.calls) == 6 - kept, "only the missing frames are paid for"
    assert all(nrefs == 2 for _, nrefs in env.calls)


# ---------- housekeeping -------------------------------------------------------------------------------------------

async def test_stale_cleanup_and_delete(client, env):
    h = await register(client, "device-style-0015")
    done = await wait_done(client, h, (await post(client, h, jpg(), animate=True)).json()["id"])
    jid = __import__("uuid").UUID(done["id"])
    assert len(stored_files()) == 3  # original + png + mp4

    async with db.get_sessionmaker()() as s:  # a queued job nobody picked up is failed + refunded when polled
        d = (await s.execute(select(Device).where(Device.device_id == "device-style-0015"))).scalar_one()
        stale = StylizeJob(device_id=d.id, kind="image", style="clay_3d", animate=False, input_name="x.jpg", status="running", updated_at=utcnow() - timedelta(minutes=45))
        s.add(stale)
        await s.commit()
        sid = stale.id
    got = (await client.get(f"/v1/stylize/jobs/{sid}", headers=h)).json()
    assert got["status"] == "failed" and got["error"] == "timeout"
    running = StylizeJob(device_id=d.id, kind="image", style="clay_3d", animate=False, input_name="y.jpg", status="running")
    async with db.get_sessionmaker()() as s:
        s.add(running)
        await s.commit()
    assert (await client.delete(f"/v1/stylize/jobs/{running.id}", headers=h)).status_code == 409

    async with db.get_sessionmaker()() as s:  # retention: files of old jobs disappear and the job becomes "expired"
        j = await s.get(StylizeJob, jid)
        j.created_at = utcnow() - timedelta(days=get_settings().stylize_retention_days + 1)
        await s.commit()
    async with db.get_sessionmaker()() as s:
        assert (await PIPE.cleanup_old(s))["expired"] >= 1
    assert stored_files() == []
    got = (await client.get(f"/v1/stylize/jobs/{jid}", headers=h)).json()
    assert got["status"] == "expired" and got["result_url"] is None and got["original_url"] is None
    assert (await client.get(f"/v1/stylize/jobs/{jid}/original", headers=h)).status_code == 404

    d2 = await wait_done(client, h, (await post(client, h, jpg())).json()["id"])  # explicit delete
    assert len(stored_files()) == 2
    assert (await client.delete(f"/v1/stylize/jobs/{d2['id']}", headers=h)).status_code == 204
    assert stored_files() == [] and (await client.get(f"/v1/stylize/jobs/{d2['id']}/result", headers=h)).status_code in (404, 409)


def test_nearest_aspect_and_work_size():
    assert render.nearest_aspect(800, 500) == "3:2" and render.nearest_aspect(1080, 1920) == "9:16" and render.nearest_aspect(1000, 1000) == "1:1"
    assert render.nearest_aspect(3000, 4000) == "3:4" and render.nearest_aspect(1920, 1080) == "16:9"
    assert render.work_size(4000, 3000) == (1280, 960) and render.work_size(641, 361) == (640, 360), "downscaled, always even for H.264"
