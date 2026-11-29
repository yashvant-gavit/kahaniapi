"""Photo / short video -> cartoon restyling.

presets.py   style presets + the prompt that keeps the person recognisable
validate.py  upload checks (streamed to disk, size cap, magic bytes, decode test, duration cap)
render.py    ffmpeg / Pillow steps (frames in, blended silent MP4 out, Ken Burns clip, all with -an)
pipeline.py  resumable job: restyle -> (animate | encode); refund on failure; retention cleanup
runner.py    arq worker if Redis answers, else an in-process task
"""
