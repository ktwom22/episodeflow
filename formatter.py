import os
from typing import List
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel

load_dotenv()
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))


class Chapter(BaseModel):
    timestamp: str
    title: str


class VideoClip(BaseModel):
    title: str
    start_segment_id: str
    end_segment_id: str
    start_time: str
    end_time: str
    hook: str


class NewsletterDraft(BaseModel):
    angle_name: str
    subject_line: str
    newsletter_markdown: str


class RepurposedContent(BaseModel):
    newsletter_drafts: List[NewsletterDraft]
    youtube_chapters: List[Chapter]
    social_quotes: List[str]
    video_clips: List[VideoClip]


def generate_assets(transcript: str, style_samples: str) -> RepurposedContent:
    system_prompt = (
        "You are an expert ghostwriter and short-form video producer for podcasters. "
        "Analyze the provided style samples and mirror the creator's exact tone, "
        "sentence rhythm, formatting habits, and greeting/sign-off style.\n\n"
        "CRITICAL EDITING RULES:\n"
        "1. Fix obvious speech-to-text phonetic misspellings of well-known people, teams, "
        "or brands.\n"
        "2. Do NOT guess or invent social handles, URLs, or sponsor links unless they "
        "explicitly appear in the transcript or style samples.\n"
        "3. Preserve exact numbers and context accurately.\n"
        "4. Never include bracketed placeholders like [Your Name].\n"
        "5. For newsletter_drafts, write 3 distinct, complete newsletter variations in the creator's voice: "
        "(1) 'Story & Key Takeaways', (2) 'Tactical Playbook', and (3) 'Quick-Hit Digest'. "
        "Each must have its own compelling subject_line and full newsletter_markdown.\n"
        "6. For social_quotes, return 5 punchy standalone insights without surrounding quotation marks.\n"
        "7. Each transcript line starts with an ID like [S0014 | 02:15 -> 02:21]. "
        "For video_clips, select 5 self-contained, high-retention moments (35 to 75 seconds long). "
        "Set start_segment_id to the exact segment ID where a new topic, question, or story begins, "
        "and set end_segment_id to the exact segment ID where a complete concluding sentence finishes "
        "(ends with '.', '!', or '?'). Never pick an end_segment_id that leaves a sentence unfinished."
    )

    user_prompt = f"""
### CREATOR STYLE SAMPLES (Mirror this voice and structure):
{style_samples}

### INDEXED TIMESTAMPED TRANSCRIPT:
{transcript}

Turn this episode into:
1. Three distinct newsletter drafts (each with angle_name, subject_line, and full newsletter_markdown).
2. Clean YouTube chapter timestamps (starting at 00:00).
3. Five standalone, punchy quotes from the guest or host.
4. Five viral short-form video clip segments (35–75 seconds each) anchored to exact start_segment_id and end_segment_id boundaries.
"""

    response = client.beta.chat.completions.parse(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        response_format=RepurposedContent,
    )
    return response.choices[0].message.parsed