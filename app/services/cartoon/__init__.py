"""AI 3D-cartoon short story video pipeline (9:16 MP4).

    script.py     LLM script (characters locked, 4-6 scenes) + validation + image-prompt composition
    images.py     image providers (Gemini / OpenAI) + a fake for tests
    tts.py        voice-over providers (ElevenLabs / edge-tts) with word timings + a fake for tests
    captions.py   word timings -> caption chunks -> transparent PNG layers (Hindi shaping via Pillow/Raqm)
    music.py      royalty-free track from MUSIC_DIR, or a generated soft ambient pad
    render.py     ffmpeg: Ken Burns scene clips, voice + music mix, final MP4
    pipeline.py   resumable orchestrator + job state (what the status endpoint shows)
    runner.py     starts a job on the arq worker, or in-process when Redis is not available
"""
