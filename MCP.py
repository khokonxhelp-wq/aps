"""OppsVlog single-file web dashboard, REST API and remote MCP server.

Python backend + HTML + CSS + JavaScript are intentionally kept in this file.
Compatible with the MCP Python SDK 1.x API (pinned in requirements.txt).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel, Field
from PIL import Image, ImageDraw, ImageFont
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# -----------------------------------------------------------------------------
# Configuration and paths
# -----------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "outputs"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
JOBS: dict[str, dict] = {}

PUBLIC_BASE_URL = os.getenv(
    "PUBLIC_BASE_URL",
    "https://" + os.getenv("RENDER_EXTERNAL_HOSTNAME", "mcp-oppsvblog.onrender.com"),
).strip().rstrip("/")
_parsed_public_url = urlparse(PUBLIC_BASE_URL)
_PUBLIC_HOST = _parsed_public_url.hostname or "mcp-oppsvblog.onrender.com"
_PUBLIC_ORIGIN = f"{_parsed_public_url.scheme or 'https'}://{_PUBLIC_HOST}"

# IMPORTANT for MCP SDK 1.30.0:
# transport_security belongs in the FastMCP constructor (v1 API).
# FastMCP.streamable_http_app() takes NO transport_security keyword arguments.
# Avoid private SDK internals entirely.
transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[_PUBLIC_HOST, f"{_PUBLIC_HOST}:*"],
    allowed_origins=[_PUBLIC_ORIGIN],
)

# -----------------------------------------------------------------------------
# Video rendering helpers (Pillow + FFmpeg)
# -----------------------------------------------------------------------------
VIDEO_W, VIDEO_H = 720, 1280


def get_font(size: int):
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def make_card(title: str, subtitle: str, index: int, total: int, style: str, path: Path) -> None:
    palettes = {
        "cinematic": ((10, 14, 32), (35, 60, 100)),
        "neon": ((18, 8, 35), (75, 20, 100)),
        "minimal": ((22, 27, 35), (60, 70, 82)),
        "warm": ((55, 22, 12), (130, 68, 30)),
    }
    top, bottom = palettes.get(style.lower(), palettes["cinematic"])
    img = Image.new("RGB", (VIDEO_W, VIDEO_H))
    pixels = img.load()
    for y in range(VIDEO_H):
        ratio = y / VIDEO_H
        color = tuple(int(top[i] * (1 - ratio) + bottom[i] * ratio) for i in range(3))
        for x in range(VIDEO_W):
            pixels[x, y] = color
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((48, 70, VIDEO_W - 48, VIDEO_H - 70), radius=34,
                           outline=(220, 230, 255), width=2)
    draw.text((78, 110), "OPPSVLOG / VIDEO STORYBOARD", font=get_font(22), fill=(180, 205, 235))
    draw.rounded_rectangle((78, 210, 190, 222), radius=6, fill=(80, 210, 230))
    y = 390
    for line in textwrap.wrap(title, width=19)[:5]:
        draw.text((78, y), line, font=get_font(54), fill=(255, 255, 255), stroke_width=1)
        y += 72
    for line in textwrap.wrap(subtitle, width=35)[:4]:
        draw.text((80, y + 45), line, font=get_font(28), fill=(205, 220, 240))
        y += 45
    draw.text((80, VIDEO_H - 145), f"SCENE {index:02d} / {total:02d}",
              font=get_font(22), fill=(180, 205, 235))
    img.save(path)


def render_video(idea: str, style: str, language: str, duration_seconds: int, output_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is not installed. Check the Render apt package setup.")
    scenes = [
        ("THE BIG IDEA", idea),
        ("WHY IT MATTERS", f"A clear story for {language} viewers. Style: {style}."),
        ("THE KEY MOMENT", "Present the most useful insight with a strong visual beat."),
        ("THE TAKEAWAY", "End with one memorable message. Created with OppsVlog."),
    ]
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        image_paths = []
        for index, (title, subtitle) in enumerate(scenes, 1):
            image_path = temp_path / f"scene{index:02d}.png"
            make_card(title, subtitle, index, len(scenes), style, image_path)
            image_paths.append(image_path)
        concat_file = temp_path / "files.txt"
        seconds = max(2, duration_seconds // len(image_paths))
        concat_file.write_text(
            "".join(f"file '{p.as_posix()}'\nduration {seconds}\n" for p in image_paths)
            + f"file '{image_paths[-1].as_posix()}'\n",
            encoding="utf-8",
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-vf", "fps=24,format=yuv420p,scale=720:1280", "-c:v", "libx264",
            "-preset", "veryfast", "-movflags", "+faststart", "-t", str(duration_seconds),
            str(output_path),
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr[-1500:])


# -----------------------------------------------------------------------------
# Request models and job management
# -----------------------------------------------------------------------------
class VideoRequest(BaseModel):
    idea: str = Field(min_length=5, max_length=1000)
    duration_seconds: int = Field(default=30, ge=10, le=120)
    style: str = Field(default="cinematic", max_length=80)
    language: str = Field(default="Bengali", max_length=40)


def make_job(payload: VideoRequest) -> str:
    job_id = str(uuid4())
    JOBS[job_id] = {
        "id": job_id, "status": "queued", "progress": 0,
        "idea": payload.idea, "style": payload.style, "language": payload.language,
        "duration_seconds": payload.duration_seconds, "video_url": None, "error": None,
    }
    return job_id


async def process_job(job_id: str) -> None:
    job = JOBS.get(job_id)
    if job is None:
        return
    try:
        job["status"] = "processing"
        job["progress"] = 10
        output_file = OUTPUT_DIR / f"{job_id}.mp4"
        await asyncio.to_thread(
            render_video,
            idea=job["idea"], style=job["style"], language=job["language"],
            duration_seconds=job["duration_seconds"], output_path=output_file,
        )
        job["progress"] = 100
        job["status"] = "completed"
        job["video_url"] = f"/outputs/{job_id}.mp4"
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = f"{type(exc).__name__}: {exc}"


# -----------------------------------------------------------------------------
# MCP server and tools (MCP SDK 1.30.0 / v1 API)
# -----------------------------------------------------------------------------
mcp = FastMCP(
    "OppsVlog",
    instructions=(
        "Help users develop video concepts and production-ready plans. "
        "Use create_video_plan for creative direction. Use create_video_job "
        "to render a basic storyboard MP4."
    ),
    stateless_http=True,
    json_response=True,
    host="0.0.0.0",
    transport_security=transport_security,
)


@mcp.tool()
def create_video_plan(
    idea: str,
    audience: str = "General audience",
    platform: str = "YouTube Shorts",
    style: str = "cinematic",
    language: str = "Bengali",
) -> dict:
    """Create a structured video theme and scene outline."""
    clean_idea = (idea or "").strip()
    if len(clean_idea) < 5:
        return {"error": "Please provide a more detailed video idea (at least 5 characters)."}
    return {
        "title": clean_idea[:70],
        "theme": f"{style.title()} storytelling about: {clean_idea}",
        "audience": audience,
        "platform": platform,
        "language": language,
        "format": "9:16 vertical",
        "visual_direction": {
            "graphics": ["bold opening title", "scene labels", "subtle motion-style panels"],
            "design": "high-contrast typography, clean composition, readable safe margins",
            "color_grade": "deep shadows, balanced highlights, cinematic contrast",
            "style": style,
        },
        "scene_outline": [
            {"scene": 1, "purpose": "Hook", "duration": "0-3s", "visual": "Strong title card"},
            {"scene": 2, "purpose": "Context", "duration": "3-10s", "visual": "Main idea and supporting points"},
            {"scene": 3, "purpose": "Payoff", "duration": "10-24s", "visual": "Key takeaway or reveal"},
            {"scene": 4, "purpose": "Close", "duration": "Final seconds", "visual": "Memorable closing card"},
        ],
        "production_note": (
            "This tool renders a designed storyboard, not original AI footage. "
            "Connect a media-generation provider for generated scenes, narration, and music."
        ),
    }


@mcp.tool()
async def create_video_job(
    idea: str,
    duration_seconds: int = 30,
    style: str = "cinematic",
    language: str = "Bengali",
) -> dict:
    """Queue a basic MP4 storyboard render and return its job ID."""
    try:
        payload = VideoRequest(
            idea=idea, duration_seconds=duration_seconds, style=style, language=language
        )
    except Exception as exc:
        return {"error": f"Invalid video request: {exc}"}
    job_id = make_job(payload)
    asyncio.create_task(process_job(job_id))
    return {
        "job_id": job_id,
        "status": "queued",
        "status_endpoint": f"/api/video/jobs/{job_id}",
        "message": "A basic storyboard MP4 is being rendered. Check the status endpoint.",
    }


# -----------------------------------------------------------------------------
# One-file HTML + CSS + JavaScript dashboard
# -----------------------------------------------------------------------------
DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#090d18"><title>OppsVlog MCP Studio</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@400;500;600;700&display=swap');
:root{--bg:#090d18;--panel:#111827;--line:#263249;--text:#f3f6ff;--muted:#a1aec4;--cyan:#77e5e6;--purple:#a78bfa}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 50% -20%,#243451 0,transparent 50%),var(--bg);color:var(--text);font-family:'DM Sans',sans-serif}
.top{height:76px;border-bottom:1px solid #ffffff12;display:flex;align-items:center;justify-content:space-between;padding:0 max(5vw,20px)}
.brand{display:flex;gap:12px;align-items:center}.mark{width:42px;height:42px;border-radius:14px;background:linear-gradient(135deg,var(--cyan),var(--purple));display:grid;place-items:center;color:#101626;font:bold 24px 'Space Grotesk'}
.brand b{display:block;font:700 18px 'Space Grotesk'}.brand small{font-size:9px;letter-spacing:2px;color:var(--muted)}.status{color:var(--muted);font-size:12px}.status i{display:inline-block;width:7px;height:7px;border-radius:50%;background:#67e8a5;margin-right:8px}
main{max-width:1120px;margin:auto;padding:65px 24px}.hero{max-width:760px;margin:0 auto 46px;text-align:center}.eyebrow{font-size:10px;letter-spacing:2.2px;color:var(--cyan);font-weight:700}
.hero h1{font:700 clamp(42px,7vw,76px)/1.02 'Space Grotesk';letter-spacing:-3px;margin:20px 0}.hero h1 em{font-style:normal;background:linear-gradient(90deg,var(--cyan),var(--purple));color:transparent;background-clip:text}
.lead{color:var(--muted);line-height:1.7;max-width:570px;margin:0 auto 28px}.endpoint{display:flex;align-items:center;justify-content:space-between;text-align:left;gap:12px;padding:15px 18px;background:#0d1423;border:1px solid var(--line);border-radius:14px;max-width:650px;margin:auto}
.endpoint small{display:block;color:var(--muted);font-size:9px;letter-spacing:1.5px;margin-bottom:7px}.endpoint code{font-size:12px;color:var(--cyan);overflow-wrap:anywhere}button{cursor:pointer;border:0;border-radius:10px;padding:11px 16px;font-weight:700}.endpoint button{background:#26334a;color:#fff}
.grid{display:grid;grid-template-columns:1.15fr .85fr;gap:18px}.panel{background:linear-gradient(145deg,#141e30,#0e1625);border:1px solid var(--line);border-radius:20px;padding:28px;box-shadow:0 18px 60px #0003}
.panel-head{display:flex;justify-content:space-between}.panel h2{font:600 25px 'Space Grotesk';margin:8px 0 22px}.spark{font-size:28px;color:var(--purple)}label{display:block;color:#dce5f5;font-size:12px;font-weight:600;margin:16px 0}
textarea,select{display:block;width:100%;margin-top:8px;background:#0a1220;border:1px solid #2b3a52;border-radius:10px;color:#fff;padding:13px;font:13px 'DM Sans';outline:none}textarea{min-height:120px;resize:vertical}textarea:focus,select:focus{border-color:var(--cyan)}.fields{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.primary{width:100%;padding:15px;background:linear-gradient(100deg,#70dfe2,#a78bfa);color:#101626;font-size:13px;margin-top:8px}.primary span{float:right;font-size:17px}.muted{color:var(--muted);line-height:1.7;font-size:13px}
.side ol{padding-left:20px;color:#d6e0f1;font-size:13px;line-height:2.1}.tip{background:#0a1220;border:1px solid var(--line);border-radius:12px;padding:16px;margin:22px 0}.tip b{font-size:12px}.tip p{font-size:11px;color:var(--muted);line-height:1.6}.tip code{color:var(--cyan)}.support{color:var(--cyan);font-size:12px;text-decoration:none}
.result{margin-top:18px;padding:14px;border:1px solid var(--line);border-radius:12px;font-size:12px;line-height:1.7;overflow-wrap:anywhere}.result a{color:var(--cyan)}.hidden{display:none}footer{text-align:center;color:#748198;font-size:11px;margin:40px 0 0}
@media(max-width:760px){main{padding:42px 16px}.grid{grid-template-columns:1fr}.panel{padding:21px}.hero h1{letter-spacing:-2px}.endpoint{align-items:flex-start}.fields{grid-template-columns:1fr}}
</style></head>
<body>
<header class="top"><div class="brand"><span class="mark">O</span><div><b>OppsVlog</b><small>MCP VIDEO STUDIO</small></div></div><span class="status"><i></i> Server dashboard</span></header>
<main><section class="hero"><p class="eyebrow">CLAUDE AI · REMOTE MCP</p><h1>Turn an idea into<br><em>a video direction.</em></h1>
<p class="lead">Connect Claude to OppsVlog, create a production plan, and render a basic storyboard MP4.</p>
<div class="endpoint"><div><small>YOUR MCP ENDPOINT</small><code id="endpoint">Loading…</code></div><button id="copyEndpoint" type="button">Copy</button></div></section>
<section class="grid"><article class="panel"><div class="panel-head"><div><p class="eyebrow">01 / CREATE</p><h2>Video storyboard</h2></div><span class="spark">✦</span></div>
<form id="videoForm"><label>Video idea<textarea id="idea" required minlength="5" maxlength="1000" placeholder="যেমন: বাংলাদেশের নদী ও প্রকৃতি নিয়ে ৩০ সেকেন্ডের একটি ভিডিও…"></textarea></label>
<div class="fields"><label>Visual style<select id="style"><option value="cinematic">Cinematic</option><option value="neon">Neon</option><option value="minimal">Minimal</option><option value="warm">Warm</option></select></label>
<label>Language<select id="language"><option>Bengali</option><option>English</option></select></label></div>
<label>Duration<select id="duration"><option value="30">30 seconds</option><option value="45">45 seconds</option><option value="60">60 seconds</option><option value="90">90 seconds</option></select></label>
<button class="primary" id="generateBtn" type="submit">Generate storyboard MP4 <span>↗</span></button></form><div id="jobResult" class="result hidden" aria-live="polite"></div></article>
<article class="panel side"><p class="eyebrow">02 / CONNECT</p><h2>Connect with Claude</h2><p class="muted">In Claude, add a custom remote MCP connector and paste your deployed HTTPS MCP endpoint.</p>
<ol><li>Deploy this project to Render.</li><li>Copy the HTTPS endpoint shown above.</li><li>In Claude settings, add a remote MCP integration.</li><li>Authorize the connection if prompted.</li></ol>
<div class="tip"><b>Available MCP tools</b><p><code>create_video_plan</code> — creative direction and scene plan.</p><p><code>create_video_job</code> — queue a storyboard MP4.</p></div>
<a class="support" href="https://t.me/oppsVlog" target="_blank" rel="noreferrer">Support on Telegram ↗</a></article></section>
<footer>OppsVlog MCP Server · Storyboard rendering only; it does not generate original AI footage.</footer></main>
<script>
(()=>{
 const endpointEl=document.getElementById('endpoint');
 const copyBtn=document.getElementById('copyEndpoint');
 const form=document.getElementById('videoForm');
 const result=document.getElementById('jobResult');
 let mcpUrl=location.origin+'/mcp';
 fetch('/api/config').then(r=>{if(!r.ok)throw new Error('Config unavailable');return r.json()})
  .then(data=>{mcpUrl=data.mcp_endpoint;endpointEl.textContent=mcpUrl})
  .catch(()=>{endpointEl.textContent=mcpUrl});
 copyBtn.addEventListener('click',async()=>{
  try{await navigator.clipboard.writeText(new URL(mcpUrl,location.origin).href);copyBtn.textContent='Copied'}
  catch(e){copyBtn.textContent='Copy failed'}
 });
 form.addEventListener('submit',async event=>{
  event.preventDefault();
  const button=document.getElementById('generateBtn');
  button.disabled=true;result.classList.remove('hidden');result.textContent='Creating your storyboard…';
  const payload={idea:document.getElementById('idea').value,style:document.getElementById('style').value,
   language:document.getElementById('language').value,duration_seconds:Number(document.getElementById('duration').value)};
  try{
   const response=await fetch('/api/video/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
   const job=await response.json();if(!response.ok)throw new Error(job.detail||'Could not create job');
   result.textContent='Job queued. Checking progress…';
   const check=async()=>{
    try{
     const stateResponse=await fetch(job.status_url);const state=await stateResponse.json();
     result.textContent='Status: '+state.status+' · '+state.progress+'%';
     if(state.status==='completed'){
      result.replaceChildren();const strong=document.createElement('b');strong.textContent='Your storyboard video is ready.';
      const br=document.createElement('br');const link=document.createElement('a');link.href=state.video_url;link.target='_blank';link.rel='noreferrer';link.textContent='Open MP4 video ↗';
      result.append(strong,br,link);button.disabled=false;return true;
     }
     if(state.status==='failed'){result.textContent='Render failed: '+(state.error||'Unknown error');button.disabled=false;return true;}
     return false;
    }catch(error){result.textContent='Error: '+error.message;button.disabled=false;return true;}
   };
   const poll=async()=>{const finished=await check();if(!finished)setTimeout(poll,1800)};setTimeout(poll,1200);
  }catch(error){result.textContent='Error: '+error.message;button.disabled=false;}
 });
})();
</script></body></html>"""


# -----------------------------------------------------------------------------
# FastAPI host: dashboard/API routes first, MCP mount last
# -----------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    # A mounted Starlette app's lifespan is not automatically started by FastAPI.
    # Start the MCP session manager explicitly for the host app's lifetime.
    async with mcp.session_manager.run():
        yield


app = FastAPI(
    title="OppsVlog MCP Server",
    version="2.0.0-single-file",
    description="Single-file dashboard, REST API and remote MCP tools for OppsVlog",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[_PUBLIC_ORIGIN],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*", "Mcp-Session-Id", "Mcp-Protocol-Version", "Mcp-Method"],
    expose_headers=["Mcp-Session-Id"],
)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "OppsVlog MCP Server", "version": app.version}


@app.get("/api/config")
async def config():
    return {
        "service": "OppsVlog",
        "mcp_endpoint": f"{PUBLIC_BASE_URL}/mcp",
        "health_endpoint": f"{PUBLIC_BASE_URL}/health",
        "transport": "Streamable HTTP",
    }


@app.post("/api/video/jobs", status_code=202)
async def create_video(payload: VideoRequest, background_tasks: BackgroundTasks):
    job_id = make_job(payload)
    background_tasks.add_task(process_job, job_id)
    return {"job_id": job_id, "status": "queued", "status_url": f"/api/video/jobs/{job_id}"}


@app.get("/api/video/jobs/{job_id}")
async def get_video_job(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(status_code=404, detail="Job not found")
    return JOBS[job_id]


@app.get("/outputs/{filename}")
async def download_video(filename: str):
    if Path(filename).name != filename or not filename.endswith(".mp4"):
        raise HTTPException(status_code=404, detail="Video not found")
    path = OUTPUT_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")
    return FileResponse(path, media_type="video/mp4", filename=filename)


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(DASHBOARD_HTML)


# MCP SDK 1.30.0 public FastMCP method. No args here.
mcp_http_app = mcp.streamable_http_app()
# Keep the MCP mount last: Mount('/') matches every remaining path.
app.mount("/", mcp_http_app)
