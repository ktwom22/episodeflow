from email.message import EmailMessage
import os
from pathlib import Path
import re
import shutil
import smtplib
from types import SimpleNamespace
from typing import Optional
from urllib.parse import quote
import uuid
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import stripe

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=True)

from auth import (
    append_custom_clip_to_episode,
    authenticate_user,
    create_session_token,
    decode_session_token,
    get_episode_by_id,
    get_user_by_id,
    get_user_episodes,
    init_db,
    register_user,
    save_episode_pack,
    save_feedback,
    verify_checkout_and_upgrade,
)
from clipper import _to_seconds, extract_video_clips, is_video_file, slice_single_clip
from downloader import (
    download_audio_from_url,
    download_video_from_url,
    fetch_youtube_transcript,
)
from transcribe import transcribe_audio
from formatter import generate_assets

init_db()

UPLOAD_DIR = BASE_DIR / "uploads"
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR)))
STATIC_DIR = DATA_DIR / "static" if os.getenv("DATA_DIR") else BASE_DIR / "static"
CLIPS_DIR = STATIC_DIR / "clips"
SOURCES_DIR = STATIC_DIR / "sources"
UPLOAD_DIR.mkdir(exist_ok=True)
CLIPS_DIR.mkdir(parents=True, exist_ok=True)
SOURCES_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="EpisodeFlow — Podcast & Video Repurposer")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

DEFAULT_STYLE = (
    "Write in a sharp, conversational, no-fluff tone. Use short paragraphs, "
    "bold key takeaways, and bullet points for actionable insights."
)
COOKIE_NAME = "ef_session"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days


def _current_user(request: Request) -> Optional[dict]:
    token = request.cookies.get(COOKIE_NAME, "")
    user_id = decode_session_token(token)
    if not user_id:
        return None
    return get_user_by_id(user_id)


def _attach_session_cookie(response: RedirectResponse, user_id: int) -> RedirectResponse:
    response.set_cookie(
        key=COOKIE_NAME,
        value=create_session_token(user_id),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return response


def _half_newsletter(markdown_text: str) -> str:
    """Truncates a newsletter cleanly at ~50% of its paragraphs for Free tier users."""
    paragraphs = [p for p in markdown_text.split("\n\n") if p.strip()]
    if len(paragraphs) <= 2:
        half_chars = max(180, len(markdown_text) // 2)
        return markdown_text[:half_chars].rsplit(" ", 1)[0] + "..."
    keep = max(2, len(paragraphs) // 2)
    return "\n\n".join(paragraphs[:keep])


def _send_contact_email(
    sender_email: str,
    category: str,
    message: str,
    user_id: Optional[int] = None,
) -> bool:
    receiver = os.getenv("CONTACT_RECEIVER_EMAIL", "ktwom22@gmail.com").strip()
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "").strip()

    if not smtp_user or not smtp_password:
        print(f"[FEEDBACK EMAIL SKIPPED - SMTP not configured] From: {sender_email} | {message}")
        return False

    msg = EmailMessage()
    msg["Subject"] = f"[EpisodeFlow {category}] New message from {sender_email}"
    msg["From"] = smtp_user
    msg["To"] = receiver
    msg["Reply-To"] = sender_email
    msg.set_content(
        f"New contact form submission on EpisodeFlow:\n\n"
        f"From: {sender_email}\n"
        f"User ID: {user_id or 'Guest (Not Logged In)'}\n"
        f"Category: {category}\n\n"
        f"Message:\n{message}\n"
    )

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.starttls()
            server.login(smtp_user, smtp_password)
            server.send_message(msg)
        print(f"[FEEDBACK EMAIL SENT] Delivered to {receiver} from {sender_email}")
        return True
    except Exception as e:
        print(f"[FEEDBACK EMAIL ERROR] {type(e).__name__}: {e}")
        return False


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt(request: Request):
    base_url = str(request.base_url).rstrip("/")
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /static/sources/\n"
        "Disallow: /uploads/\n\n"
        "# Explicitly allow AI search & citation crawlers\n"
        "User-agent: GPTBot\n"
        "Allow: /\n\n"
        "User-agent: ChatGPT-User\n"
        "Allow: /\n\n"
        "User-agent: ClaudeBot\n"
        "Allow: /\n\n"
        "User-agent: PerplexityBot\n"
        "Allow: /\n\n"
        "User-agent: Google-Extended\n"
        "Allow: /\n\n"
        f"Sitemap: {base_url}/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
async def sitemap_xml(request: Request):
    base_url = str(request.base_url).rstrip("/")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>{base_url}/</loc>
    <changefreq>weekly</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>{base_url}/llms.txt</loc>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>
</urlset>"""
    return Response(content=xml, media_type="application/xml")


@app.get("/llms.txt", response_class=PlainTextResponse)
async def llms_txt(request: Request):
    base_url = str(request.base_url).rstrip("/")
    return f"""# EpisodeFlow
> AI podcast and video content repurposing studio that turns one audio or video episode into voice-matched newsletter drafts, sentence-snapped MP4 clips with optional burned-in captions, YouTube chapters, and social pull-quotes.

## Core Capabilities
- [Creator Dashboard]({base_url}/#studio): Upload `.mp4`, `.mov`, `.mp3`, `.wav`, or paste a YouTube link to transcribe with word-level Whisper timestamps and generate multi-format content packs.
- [Interactive Full-Episode Clip Studio]({base_url}/#studio): Scrub full episodes, mark exact playhead start/end points, and slice custom MP4 clips with optional burned-in social captions.
- [Plans & Pricing]({base_url}/#pricing): Free Starter ($0/forever: 1 auto-sliced MP4 clip, newsletter preview, full YouTube chapters, 5 social quotes) and Pro Studio ($29/month: up to 5 auto-sliced MP4 clips, 3 full voice-matched newsletter drafts, and unlimited custom clip slicing).
- [Technical Architecture]({base_url}/#tech): Word-level Faster-Whisper acoustic alignment paired with frame-accurate FFmpeg H.264/AAC rendering.
"""


@app.post("/signup")
async def signup(email: str = Form(...), password: str = Form(...)):
    user, err = register_user(email, password)
    if err or not user:
        return RedirectResponse(url=f"/?auth_error={quote(err or 'Signup failed')}#studio", status_code=303)
    resp = RedirectResponse(url="/?banner=Account+created!+Your+dashboard+is+ready.#studio", status_code=303)
    return _attach_session_cookie(resp, user["id"])


@app.post("/login")
async def login(email: str = Form(...), password: str = Form(...)):
    user = authenticate_user(email, password)
    if not user:
        return RedirectResponse(url="/?auth_error=Invalid+email+or+password.#studio", status_code=303)
    resp = RedirectResponse(url="/?banner=Welcome+back!#studio", status_code=303)
    return _attach_session_cookie(resp, user["id"])


@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/#studio", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.post("/feedback")
async def submit_feedback(
    request: Request,
    email: str = Form(...),
    category: str = Form(default="General Feedback"),
    message: str = Form(...),
):
    user = _current_user(request)
    clean_email = email.strip()
    clean_msg = message.strip()
    if not clean_email or "@" not in clean_email or not clean_msg:
        return RedirectResponse(
            url="/?feedback_msg=Please+enter+a+valid+email+and+message.#contact",
            status_code=303,
        )

    uid = user["id"] if user else None
    save_feedback(
        email=clean_email,
        category=category,
        message=clean_msg,
        user_id=uid,
    )
    _send_contact_email(
        sender_email=clean_email,
        category=category,
        message=clean_msg,
        user_id=uid,
    )

    return RedirectResponse(
        url="/?feedback_msg=Thanks!+Your+message+has+been+sent+to+our+team.#contact",
        status_code=303,
    )


@app.get("/checkout")
async def checkout(request: Request):
    user = _current_user(request)
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    price_id = os.getenv("STRIPE_PRICE_ID", "").strip()

    if not stripe.api_key or "your-stripe" in stripe.api_key:
        print("[STRIPE ERROR] STRIPE_SECRET_KEY is missing or still a placeholder in .env")
        return RedirectResponse(
            url="/?error=Set+your+real+STRIPE_SECRET_KEY+in+repurpose-mvp/.env#studio",
            status_code=303,
        )

    base_url = str(request.base_url).rstrip("/")

    if price_id and price_id.startswith("price_") and "your-" not in price_id:
        line_items = [{"price": price_id, "quantity": 1}]
    else:
        line_items = [
            {
                "price_data": {
                    "currency": "usd",
                    "product_data": {"name": "EpisodeFlow Pro Studio"},
                    "unit_amount": 2900,
                    "recurring": {"interval": "month"},
                },
                "quantity": 1,
            }
        ]

    session_kwargs = {
        "mode": "subscription",
        "line_items": line_items,
        "success_url": f"{base_url}/success?session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base_url}/#pricing",
    }
    if user:
        session_kwargs["client_reference_id"] = str(user["id"])
        session_kwargs["customer_email"] = user["email"]

    try:
        session = stripe.checkout.Session.create(**session_kwargs)
        print(f"[STRIPE] Redirecting to Checkout: {session.url}")
        return RedirectResponse(url=session.url, status_code=303)
    except Exception as e:
        print(f"[STRIPE ERROR] {e}")
        return RedirectResponse(url=f"/?error={quote(str(e))}#studio", status_code=303)


@app.get("/success")
async def stripe_success(request: Request, session_id: str = ""):
    user = _current_user(request)
    upgraded_user = verify_checkout_and_upgrade(session_id, fallback_user_id=user["id"] if user else None)
    if upgraded_user:
        resp = RedirectResponse(
            url="/?banner=Pro+Studio+unlocked!+Up+to+5+clips,+3+newsletter+drafts,+and+Interactive+Clip+Studio+are+now+active.#studio",
            status_code=303,
        )
        return _attach_session_cookie(resp, upgraded_user["id"])
    return RedirectResponse(
        url="/?error=Could+not+confirm+Stripe+checkout+session.+Make+sure+you+are+logged+in.#studio",
        status_code=303,
    )


@app.post("/episodes/{episode_id}/clip")
async def create_custom_clip(
    request: Request,
    episode_id: int,
    start_time: str = Form(...),
    end_time: str = Form(...),
    clip_title: str = Form(default="Custom Highlight Clip"),
    burn_captions: Optional[str] = Form(default=None),
):
    user = _current_user(request)
    if not user:
        return RedirectResponse(url="/?auth_error=Log+in+to+create+custom+clips.#studio", status_code=303)
    if not user["is_pro"]:
        return RedirectResponse(
            url=f"/?episode_id={episode_id}&error=Interactive+Clip+Studio+is+a+Pro+feature.+Upgrade+to+unlock.#studio",
            status_code=303,
        )

    ep = get_episode_by_id(episode_id, user["id"])
    if not ep or not ep.get("source_video_path"):
        return RedirectResponse(
            url=f"/?episode_id={episode_id}&error=Source+video+is+not+available+for+this+episode.#studio",
            status_code=303,
        )

    source_file = STATIC_DIR.parent / ep["source_video_path"].lstrip("/")
    if not source_file.exists():
        return RedirectResponse(
            url=f"/?episode_id={episode_id}&error=Source+video+file+was+not+found+on+disk.#studio",
            status_code=303,
        )

    try:
        start_sec = _to_seconds(start_time)
        end_sec = _to_seconds(end_time)
    except Exception:
        return RedirectResponse(
            url=f"/?episode_id={episode_id}&error=Invalid+timestamp+format.+Use+MM:SS+(e.g.+02:15).#studio",
            status_code=303,
        )

    if end_sec <= start_sec + 1.5:
        return RedirectResponse(
            url=f"/?episode_id={episode_id}&error=End+time+must+be+at+least+2+seconds+after+start+time.#studio",
            status_code=303,
        )

    new_clip = slice_single_clip(
        video_path=str(source_file),
        start_sec=start_sec,
        end_sec=end_sec,
        title=clip_title.strip() or "Custom Highlight Clip",
        hook=f"Custom clip ({start_time.strip()} - {end_time.strip()})",
        output_dir=CLIPS_DIR,
        prefix="custom",
        burn_captions=bool(burn_captions),
        segments=ep.get("segments", []),
    )
    if not new_clip:
        return RedirectResponse(
            url=f"/?episode_id={episode_id}&error=FFmpeg+could+not+slice+that+timestamp+range.#studio",
            status_code=303,
        )

    append_custom_clip_to_episode(episode_id, user["id"], new_clip)
    return RedirectResponse(
        url=f"/?episode_id={episode_id}&banner=Custom+MP4+clip+sliced+and+saved+to+your+dashboard!#studio",
        status_code=303,
    )


@app.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    episode_id: Optional[int] = None,
    banner: str = "",
    error: str = "",
    auth_error: str = "",
    feedback_msg: str = "",
):
    user = _current_user(request)
    saved_episodes = get_user_episodes(user["id"]) if user else []
    result = None
    video_clips = []
    source_video_url = None
    is_truncated_free = False

    if user and episode_id:
        ep = get_episode_by_id(episode_id, user["id"])
        if ep:
            result = SimpleNamespace(
                newsletter_drafts=[SimpleNamespace(**d) for d in ep["newsletter_drafts"]],
                youtube_chapters=[SimpleNamespace(**c) for c in ep["youtube_chapters"]],
                social_quotes=ep["social_quotes"],
                video_clips=[],
            )
            video_clips = ep["video_clips"]
            source_video_url = ep["source_video_path"]
            is_truncated_free = ep["is_truncated_free"]

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "user": user,
            "is_pro": bool(user and user["is_pro"]),
            "saved_episodes": saved_episodes,
            "active_episode_id": episode_id,
            "result": result,
            "video_clips": video_clips,
            "source_video_url": source_video_url,
            "is_truncated_free": is_truncated_free,
            "style_samples": DEFAULT_STYLE,
            "banner_msg": banner or None,
            "error": error or None,
            "auth_error": auth_error or None,
            "feedback_msg": feedback_msg or None,
        },
    )


@app.post("/process", response_class=HTMLResponse)
async def process_media(
    request: Request,
    media_url: str = Form(default=""),
    media_file: Optional[UploadFile] = File(default=None),
    style_samples: str = Form(default=""),
    burn_captions: Optional[str] = Form(default=None),
):
    user = _current_user(request)
    is_pro = bool(user and user["is_pro"])
    saved_episodes = get_user_episodes(user["id"]) if user else []
    captions_enabled = bool(burn_captions)

    base_context = {
        "user": user,
        "is_pro": is_pro,
        "saved_episodes": saved_episodes,
        "style_samples": style_samples or DEFAULT_STYLE,
    }

    media_path = None
    persisted_source_url = None
    clip_notice = None
    episode_title = "Untitled Episode"

    try:
        transcript = None
        segment_map = {}
        raw_segments = []

        if media_file and media_file.filename:
            episode_title = Path(media_file.filename).stem
            ext = Path(media_file.filename).suffix or ".mp3"
            temp_path = UPLOAD_DIR / f"upload_{uuid.uuid4().hex[:8]}{ext}"
            with open(temp_path, "wb") as buffer:
                shutil.copyfileobj(media_file.file, buffer)
            media_path = str(temp_path)
            transcript, segment_map, raw_segments = transcribe_audio(media_path, model_size="base")
        elif media_url.strip():
            clean_url = media_url.strip()
            episode_title = clean_url
            try:
                media_path = download_video_from_url(clean_url)
            except Exception as vid_err:
                clean_vid_err = re.sub(r"\x1b\[[0-9;]*m", "", str(vid_err))
                clip_notice = f"Video stream unavailable for slicing ({clean_vid_err})."

            if media_path:
                transcript, segment_map, raw_segments = transcribe_audio(media_path, model_size="base")
            else:
                yt_data = fetch_youtube_transcript(clean_url)
                if yt_data:
                    transcript, segment_map, raw_segments = yt_data
                else:
                    media_path = download_audio_from_url(clean_url)
                    transcript, segment_map, raw_segments = transcribe_audio(media_path, model_size="base")
        else:
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                context={
                    **base_context,
                    "error": "Drop an audio/video file or paste a YouTube link to generate your assets.",
                },
            )

        samples_to_use = style_samples.strip() or DEFAULT_STYLE
        raw_result = generate_assets(transcript, samples_to_use)

        max_clips_allowed = 5 if is_pro else 1
        is_truncated_free = not is_pro

        shaped_drafts = []
        if is_pro:
            shaped_drafts = [d.model_dump() for d in raw_result.newsletter_drafts[:3]]
        elif raw_result.newsletter_drafts:
            first_draft = raw_result.newsletter_drafts[0]
            shaped_drafts = [
                {
                    "angle_name": first_draft.angle_name,
                    "subject_line": first_draft.subject_line,
                    "newsletter_markdown": _half_newsletter(first_draft.newsletter_markdown),
                }
            ]

        if shaped_drafts:
            episode_title = shaped_drafts[0]["subject_line"] or episode_title

        video_clips = []
        if media_path and is_video_file(media_path) and raw_result.video_clips:
            video_clips = extract_video_clips(
                media_path,
                raw_result.video_clips,
                CLIPS_DIR,
                segment_map=segment_map,
                max_clips=max_clips_allowed,
                burn_captions=captions_enabled,
                segments=raw_segments,
            )
            if not video_clips:
                clip_notice = "FFmpeg could not slice the MP4 clips. Verify FFmpeg is installed on your system."
            elif not is_pro:
                clip_notice = "Free tier includes 1 auto-sliced MP4 clip. Upgrade to Pro ($29/mo) to auto-slice up to 5 clips and use the Interactive Clip Studio."

            if user:
                src_ext = Path(media_path).suffix or ".mp4"
                saved_src_name = f"src_{user['id']}_{uuid.uuid4().hex[:8]}{src_ext}"
                saved_src_dest = SOURCES_DIR / saved_src_name
                shutil.copy2(media_path, saved_src_dest)
                persisted_source_url = f"/static/sources/{saved_src_name}"

        result_ns = SimpleNamespace(
            newsletter_drafts=[SimpleNamespace(**d) for d in shaped_drafts],
            youtube_chapters=raw_result.youtube_chapters,
            social_quotes=raw_result.social_quotes,
            video_clips=raw_result.video_clips,
        )

        active_episode_id = None
        if user:
            active_episode_id = save_episode_pack(
                user_id=user["id"],
                title=episode_title,
                newsletter_drafts=shaped_drafts,
                youtube_chapters=[c.model_dump() for c in raw_result.youtube_chapters],
                social_quotes=raw_result.social_quotes,
                video_clips=video_clips,
                segments=raw_segments,
                source_video_path=persisted_source_url,
                is_truncated_free=is_truncated_free,
            )
            saved_episodes = get_user_episodes(user["id"])

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                **base_context,
                "saved_episodes": saved_episodes,
                "active_episode_id": active_episode_id,
                "result": result_ns,
                "video_clips": video_clips,
                "source_video_url": persisted_source_url,
                "is_truncated_free": is_truncated_free,
                "clip_notice": clip_notice,
                "style_samples": samples_to_use,
                "banner_msg": "Saved to your Creator Dashboard!" if user else None,
            },
        )

    except Exception as e:
        clean_err = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        if "page needs to be reloaded" in clean_err or "Sign in to confirm" in clean_err:
            clean_err = (
                "YouTube restricted automated access on that specific video URL. "
                "Drop the .mp4 or .mp3 file into the upload zone instead—it works 100% of the time."
            )
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                **base_context,
                "error": clean_err,
            },
        )
    finally:
        if media_path and Path(media_path).exists():
            Path(media_path).unlink()


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("app:app", host=host, port=port, reload=True)