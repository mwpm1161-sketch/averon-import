"""Decode the finished movie, inspect its timing, and export actual film frames."""
from pathlib import Path
import json
import re
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/"tools"))
import imageio_ffmpeg

ffmpeg=imageio_ffmpeg.get_ffmpeg_exe()
video=ROOT/"WHITE_15s_1080p.mp4"
result=subprocess.run([ffmpeg,"-hide_banner","-i",str(video),"-map","0:v:0","-progress","pipe:1","-nostats","-f","null","NUL"],capture_output=True,text=True,encoding="utf-8",errors="replace")
if result.returncode:raise RuntimeError(result.stderr)
frames=int(re.findall(r"frame=(\d+)",result.stdout)[-1])
duration=re.search(r"Duration: (\d+:\d+:\d+\.\d+)",result.stderr).group(1)
assert frames==900,frames
assert duration=="00:00:15.00",duration
assert "1920x1080" in result.stderr
assert "60 fps" in result.stderr
assert "Audio: aac" in result.stderr
assert "48000 Hz, stereo" in result.stderr

decoded=ROOT/"decoded"
decoded.mkdir(exist_ok=True)
timestamps=[.25,.99,2.2,3.38,4.72,6.03,7.23,8.53,10.18,11.16,12.27,14]
sheet=Image.new("RGB",(1440,1144),(10,14,29))
draw=ImageDraw.Draw(sheet)
f=ImageFont.truetype("C:/Windows/Fonts/consola.ttf",17)
for i,t in enumerate(timestamps):
    output=decoded/f"frame_{i:02d}.jpg"
    cp=subprocess.run([ffmpeg,"-hide_banner","-loglevel","error","-y","-ss",str(t),"-i",str(video),"-frames:v","1","-q:v","2",str(output)],capture_output=True,text=True,encoding="utf-8",errors="replace")
    if cp.returncode:raise RuntimeError(cp.stderr)
    im=Image.open(output).convert("RGB").resize((464,261),Image.Resampling.LANCZOS)
    x=12+(i%3)*480
    y=12+(i//3)*283
    sheet.paste(im,(x,y))
    draw.text((x,y+265),f"{t:05.2f} s",font=f,fill=(139,224,249))
sheet.save(ROOT/"WHITE_verified_frames.jpg",quality=94)

audio=subprocess.run([ffmpeg,"-hide_banner","-i",str(video),"-vn","-af","ebur128=peak=true","-f","null","NUL"],capture_output=True,text=True,encoding="utf-8",errors="replace")
summary=audio.stderr.split("Summary:")[-1]
report={"file":video.name,"duration":duration,"decoded_video_frames":frames,"resolution":"1920x1080","frame_rate":60,"video_codec":"H.264 / yuv420p","audio":"AAC / stereo / 48 kHz","file_size_bytes":video.stat().st_size,"audio_analysis":summary.strip(),"decoded_without_errors":True,"visual_review":"See WHITE_verified_frames.jpg: frames decoded from the completed MP4."}
(ROOT/"verification.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
print(json.dumps(report,ensure_ascii=False,indent=2))
