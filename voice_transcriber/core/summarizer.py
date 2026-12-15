import os
import json
import re
import time
import logging
from pathlib import Path
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse
import requests

from voice_transcriber.config import DATA_DIR
from voice_transcriber.core.database import get_segments, save_recording_summary

logger = logging.getLogger("voicescribe.summarizer")

DEFAULT_GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GROQ_MODELS = [
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
]
ALLOWED_OLLAMA_HOSTS = {"localhost", "127.0.0.1", "::1"}

CONFIG_FILE = DATA_DIR / "llm_config.json"


def validate_ollama_host(host: str) -> str:
    """Restricts Ollama host to local loopback addresses to prevent SSRF."""
    cleaned = (host or "http://localhost:11434").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in ALLOWED_OLLAMA_HOSTS:
        raise ValueError("Ollama host must be a local loopback URL (localhost or 127.0.0.1).")
    return cleaned


def get_llm_config() -> Dict[str, Any]:
    """Loads persisted LLM provider configuration or falls back to embedded defaults."""
    config = {
        "provider": "groq",
        "groq_api_key": os.getenv("GROQ_API_KEY", DEFAULT_GROQ_API_KEY),
        "groq_model": os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL),
        "gemini_api_key": os.getenv("GEMINI_API_KEY", ""),
        "openai_api_key": os.getenv("OPENAI_API_KEY", ""),
        "ollama_host": os.getenv("OLLAMA_HOST", "http://localhost:11434"),
        "ollama_model": os.getenv("OLLAMA_MODEL", "llama3.2"),
    }
    if CONFIG_FILE.exists():
        try:
            stored = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            config.update(stored)
        except Exception:
            pass
    if not config.get("groq_api_key"):
        config["groq_api_key"] = DEFAULT_GROQ_API_KEY
    if not config.get("groq_model") or config.get("groq_model") == "openai/gpt-oss-120b":
        config["groq_model"] = DEFAULT_GROQ_MODEL
    return config


def save_llm_config(new_config: Dict[str, Any]) -> Dict[str, Any]:
    """Persists LLM provider configuration to disk."""
    current = get_llm_config()
    if new_config.get("ollama_host"):
        new_config = dict(new_config)
        new_config["ollama_host"] = validate_ollama_host(new_config["ollama_host"])
    current.update(new_config)
    CONFIG_FILE.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def check_ollama_status(host: str = "http://localhost:11434") -> Dict[str, Any]:
    """Checks if a local Ollama instance is active and returns available models."""
    try:
        safe_host = validate_ollama_host(host)
        res = requests.get(f"{safe_host}/api/tags", timeout=1.5)
        if res.status_code == 200:
            data = res.json()
            models = [m.get("name") for m in data.get("models", [])]
            return {"connected": True, "models": models}
    except Exception:
        pass
    return {"connected": False, "models": []}


def detect_llm_status() -> Dict[str, Any]:
    """Returns the current connection status of all available LLM providers."""
    cfg = get_llm_config()
    ollama_stat = check_ollama_status(cfg.get("ollama_host", "http://localhost:11434"))

    return {
        "active_provider": cfg.get("provider", "auto"),
        "groq_configured": bool(cfg.get("groq_api_key")),
        "gemini_configured": bool(cfg.get("gemini_api_key")),
        "ollama_connected": ollama_stat["connected"],
        "ollama_models": ollama_stat["models"],
    }


def _merge_speaker_turns(segments: List[Dict[str, Any]]) -> List[str]:
    """Merges consecutive segments by the same speaker into timestamped dialogue blocks."""
    merged = []
    current = None

    for s in segments:
        spk = s.get("speaker_name") or s.get("speaker") or "Speaker"
        text = (s.get("text") or "").strip()
        if not text:
            continue
        start_sec = int(s.get("start_time", 0))

        if current and current["speaker"] == spk:
            current["text"] += " " + text
        else:
            if current:
                merged.append(current)
            current = {"speaker": spk, "start": start_sec, "text": text}

    if current:
        merged.append(current)

    lines = []
    for m in merged:
        hrs = m["start"] // 3600
        mins = (m["start"] % 3600) // 60
        secs = m["start"] % 60
        ts = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"
        lines.append(f"[{ts}] {m['speaker']}: {m['text']}")
    return lines


def format_transcript_for_llm(segments: List[Dict[str, Any]], max_chars: int = 18000) -> str:
    """Formats segments into a clean dialogue script with merged speaker turns."""
    if not segments:
        return ""
    full = "\n\n".join(_merge_speaker_turns(segments))
    if max_chars and len(full) > max_chars:
        half = max_chars // 2
        return full[:half] + "\n\n[... dialogue synthesized for summary budget ...]\n\n" + full[-half:]
    return full


def chunk_transcript_for_llm(segments: List[Dict[str, Any]], chunk_chars: int = 14000) -> List[str]:
    """Splits a long transcript on speaker-turn boundaries so 100% of long recordings are summarized."""
    turns = _merge_speaker_turns(segments)
    if not turns:
        return []

    chunks: List[str] = []
    current_parts: List[str] = []
    current_len = 0

    for turn in turns:
        # Guard against a single huge monologue exceeding chunk_chars
        if len(turn) > chunk_chars:
            if current_parts:
                chunks.append("\n\n".join(current_parts))
                current_parts = []
                current_len = 0
            for start in range(0, len(turn), chunk_chars):
                chunks.append(turn[start : start + chunk_chars])
            continue

        if current_len + len(turn) + 2 > chunk_chars and current_parts:
            chunks.append("\n\n".join(current_parts))
            current_parts = [turn]
            current_len = len(turn)
        else:
            current_parts.append(turn)
            current_len += len(turn) + 2

    if current_parts:
        chunks.append("\n\n".join(current_parts))
    return chunks


CHUNK_MAP_PROMPT = """You are analyzing ONE chronological section of a longer audio recording.
Extract a dense, factual, emoji-free JSON digest of ONLY what happens in this section so it can be combined with other sections later.
Preserve exact names, numbers, decisions, disagreements, ideas, action items, and timestamps ([MM:SS] or [HH:MM:SS]).
Output strictly valid JSON:
{
  "time_range": "start - end timestamp covered in this chunk",
  "summary": "2-3 dense factual paragraphs covering everything important in this section",
  "key_points": ["exact decisions, critiques, metrics, or facts with speaker/timestamp"],
  "ideas": ["proposals or concepts raised in this section"],
  "action_items": ["task | owner | timestamp"],
  "topics": [{"title": "topic title", "start_time": 0, "summary": "brief topic summary"}]
}
"""


SYSTEM_PROMPT = """You are an elite executive intelligence synthesizer, meeting strategist, and lecture note architect.
Your task is to analyze the provided conversation/lecture transcript and generate an exhaustive, deeply detailed, boardroom-ready Executive Dossier in structured JSON.

CRITICAL INSTRUCTIONS:
1. STRICTLY NO EMOJIS anywhere in your output. Maintain a professional, authoritative, analytical, and objective tone.
2. Output MUST strictly be valid JSON without conversational preamble or markdown code fences.
3. EXECUTIVE OVERVIEW REQUIREMENT:
   The "overview" field MUST NOT be short, brief, or superficial. It MUST be an exhaustive, multi-paragraph strategic dossier consisting of 4 to 6 substantial paragraphs, separated by double newlines (\\n\\n):
   - Paragraph 1 (Strategic Thesis & Core Consensus): The primary objective of the session, the overarching strategic context, and the fundamental consensus or conclusion reached by the participants.
   - Paragraph 2 (Problem Context, Background & Market Dynamics): The operational, market, or technical background driving the discussion, core bottlenecks identified, and why this matters now.
   - Paragraph 3 (Core Deliberations & Technical/Operational Mechanics): Detailed breakdown of the technical architectures, operational workflows, systems, or specific proposals analyzed during the conversation.
   - Paragraph 4 (Debates, Divergent Perspectives & Trade-offs): Key tensions, alternative approaches evaluated, disagreements or pushbacks raised by participants, and the explicit rationale for choices made.
   - Paragraph 5 (Risk Matrix, Dependencies & Governance): Potential points of failure, edge cases, regulatory or compliance considerations, resource constraints, and contingency plans discussed.
   - Paragraph 6 (Milestone Trajectory & Forward-Looking Roadmap): Clear operational horizon, target milestones, timeline expectations, and strategic success criteria.
4. GRANULAR FEEDBACK & TAKEAWAYS:
   Provide 6 to 10 distinct, substantive items under "feedback". Each must capture an exact critique, consensus decision, policy constraint, or stakeholder feedback, along with rich speaker attribution and context.
5. STRATEGIC PROPOSALS & BRAINSTORMING VAULT:
   Provide 6 to 10 creative, strategic, or operational concepts under "ideas". Each must feature an articulate title and a detailed multi-sentence description detailing the mechanics and intended impact.
6. ACTION ITEMS:
   Extract all concrete tasks under "action_items" with a clear deliverable task description, specific owner/team, and relevant timestamp (MM:SS).
7. AGENDA CHAPTERS:
   Break down the transcript into chronological chapters under "chapters" with start_time (in seconds) and a comprehensive summary.

JSON SCHEMA:
{
  "overview": "Exhaustive 4-6 paragraph strategic narrative separated by double newlines (\\n\\n). Para 1: Strategic Thesis & Core Consensus.\\n\\nPara 2: Problem Context & Landscape.\\n\\nPara 3: Technical & Operational Mechanics.\\n\\nPara 4: Debates & Trade-offs.\\n\\nPara 5: Risks & Dependencies.\\n\\nPara 6: Forward-Looking Roadmap.",
  "feedback": [
    {
      "point": "Concise, substantive feedback, decision, critique, or consensus point",
      "context": "Context or speaker attribution explaining the feedback"
    }
  ],
  "ideas": [
    {
      "title": "Title of the proposal or brainstormed concept",
      "description": "Comprehensive multi-sentence explanation of the proposal, mechanics, and value"
    }
  ],
  "action_items": [
    {
      "task": "Specific actionable next step or deliverable",
      "owner": "Person, role, or team responsible, or 'Unassigned'",
      "timestamp": "MM:SS timestamp where this was discussed"
    }
  ],
  "chapters": [
    {
      "title": "Chapter or agenda topic title",
      "start_time": 0,
      "summary": "Descriptive summary of this section's core subject matter and progression"
    }
  ]
}
"""


def _extract_json(text: str) -> Dict[str, Any]:
    """Safely extracts JSON from model response even if surrounded by markdown fences."""
    cleaned = text.strip()
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if match:
        cleaned = match.group(1)
    else:
        # Fallback: find first { and last }
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def call_groq(
    api_key: str,
    transcript: str,
    model: Optional[str] = None,
    system_prompt: str = SYSTEM_PROMPT,
    user_prompt: Optional[str] = None,
    max_tokens: int = 3000,
) -> Dict[str, Any]:
    """Generates notes via Groq cloud API with automatic model fallback and connection retry."""
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
        "Connection": "close",
    }

    candidates = []
    if model:
        candidates.append(model)
    for m in GROQ_MODELS:
        if m not in candidates:
            candidates.append(m)

    content_prompt = user_prompt or f"Here is the transcript:\n\n{transcript}\n\nGenerate the structured notes JSON now."
    last_error = None
    for cand in candidates:
        payload = {
            "model": cand,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        for attempt in range(2):
            try:
                res = requests.post(url, json=payload, headers=headers, timeout=60)
                if res.status_code in (400, 404, 429, 500, 502, 503, 504):
                    last_error = f"Model {cand} returned status {res.status_code}: {res.text}"
                    break  # Try next model candidate
                if not res.ok:
                    raise ValueError(f"Groq API error ({res.status_code}): {res.text}")
                data = res.json()
                content = data["choices"][0]["message"]["content"]
                result = _extract_json(content)
                result["used_model"] = cand
                return result
            except Exception as e:
                last_error = f"Model {cand}: {str(e)}"
                if attempt == 0 and ("remote" in str(e).lower() or "connection" in str(e).lower()):
                    time.sleep(1.0)
                    continue
                # Fall through to try next candidate
                break

    raise ValueError(f"All Groq models failed. Last error: {last_error}")


def call_gemini(
    api_key: str,
    transcript: str,
    model: str = DEFAULT_GEMINI_MODEL,
    system_prompt: str = SYSTEM_PROMPT,
    user_prompt: Optional[str] = None,
    max_tokens: int = 3500,
) -> Dict[str, Any]:
    """Generates notes via Google Gemini API."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key.strip()}"
    headers = {"Content-Type": "application/json"}
    content_prompt = user_prompt or f"Here is the transcript:\n\n{transcript}\n\nGenerate the structured notes JSON now."
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"parts": [{"text": content_prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        },
    }
    res = requests.post(url, json=payload, headers=headers, timeout=60)
    if not res.ok:
        raise ValueError(f"Gemini API error ({res.status_code}): {res.text}")
    data = res.json()
    content = data["candidates"][0]["content"]["parts"][0]["text"]
    return _extract_json(content)


def call_ollama(
    host: str,
    model: str,
    transcript: str,
    system_prompt: str = SYSTEM_PROMPT,
    user_prompt: Optional[str] = None,
    max_tokens: int = 3500,
) -> Dict[str, Any]:
    """Generates notes via local Ollama instance."""
    safe_host = validate_ollama_host(host)
    url = f"{safe_host}/api/chat"
    content_prompt = user_prompt or f"Here is the transcript:\n\n{transcript}\n\nGenerate the structured notes JSON now."
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content_prompt},
        ],
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2, "num_predict": max_tokens},
    }
    res = requests.post(url, json=payload, timeout=120)
    if not res.ok:
        raise ValueError(f"Ollama error ({res.status_code}): {res.text}")
    data = res.json()
    content = data["message"]["content"]
    return _extract_json(content)


def _run_provider_call(
    chosen_provider: str,
    cfg: Dict[str, Any],
    api_key: Optional[str],
    text: str,
    system_prompt: str = SYSTEM_PROMPT,
    user_prompt: Optional[str] = None,
    max_tokens: int = 3000,
) -> Dict[str, Any]:
    if chosen_provider == "groq":
        key = api_key or cfg.get("groq_api_key") or DEFAULT_GROQ_API_KEY
        if not key:
            raise ValueError("Groq API key not provided.")
        model = cfg.get("groq_model", DEFAULT_GROQ_MODEL)
        notes = call_groq(key, text, model=model, system_prompt=system_prompt, user_prompt=user_prompt, max_tokens=max_tokens)
        used = notes.get("used_model", model)
        notes["provider_name"] = f"GROQ // {used.upper()}"
        return notes

    if chosen_provider == "gemini":
        key = api_key or cfg.get("gemini_api_key")
        if not key:
            raise ValueError("Gemini API key not provided.")
        model = cfg.get("gemini_model", DEFAULT_GEMINI_MODEL)
        notes = call_gemini(key, text, model=model, system_prompt=system_prompt, user_prompt=user_prompt, max_tokens=max_tokens)
        notes["provider_name"] = f"GEMINI // {model.upper()}"
        return notes

    if chosen_provider == "ollama":
        host = cfg.get("ollama_host", "http://localhost:11434")
        model = cfg.get("ollama_model", "llama3.2")
        notes = call_ollama(host, model, text, system_prompt=system_prompt, user_prompt=user_prompt, max_tokens=max_tokens)
        notes["provider_name"] = f"OLLAMA // {model.upper()}"
        return notes

    raise ValueError(f"Unsupported provider: {chosen_provider}")


def summarize_recording(
    rec_id: str,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Executes the summarization pipeline (with map-reduce chunking for long recordings)
    and persists validated JSON to SQLite without destroying an existing summary on error.
    """
    segments = get_segments(rec_id)
    if not segments:
        raise ValueError("No transcript segments found for this recording.")

    cfg = get_llm_config()
    chosen_provider = provider or cfg.get("provider", "auto")

    # Auto-resolve provider
    if chosen_provider == "auto":
        if api_key:
            if api_key.startswith("gsk_"):
                chosen_provider = "groq"
            elif api_key.startswith("AIza"):
                chosen_provider = "gemini"
            else:
                chosen_provider = "groq"
        elif cfg.get("groq_api_key"):
            chosen_provider = "groq"
        elif cfg.get("gemini_api_key"):
            chosen_provider = "gemini"
        elif check_ollama_status(cfg.get("ollama_host"))["connected"]:
            chosen_provider = "ollama"
        else:
            return {
                "status": "needs_config",
                "message": "No LLM provider configured. Please provide a free Groq or Gemini API key, or launch local Ollama.",
            }

    chunks = chunk_transcript_for_llm(segments, chunk_chars=14000)
    if not chunks:
        raise ValueError("No non-empty transcript dialogue found for this recording.")

    if len(chunks) == 1:
        notes = _run_provider_call(chosen_provider, cfg, api_key, chunks[0])
    else:
        # Map-reduce synthesis: read 100% of long recordings instead of dropping the middle
        logger.info("Running map-reduce summarization for %s across %d chunks", rec_id, len(chunks))
        digests = []
        for idx, chunk in enumerate(chunks, start=1):
            map_prompt = (
                f"This is chronological section {idx} of {len(chunks)} of a long recording.\n\n"
                f"{chunk}\n\nExtract the factual JSON digest for this section now."
            )
            digest = _run_provider_call(
                chosen_provider,
                cfg,
                api_key,
                chunk,
                system_prompt=CHUNK_MAP_PROMPT,
                user_prompt=map_prompt,
                max_tokens=1400,
            )
            digest.pop("provider_name", None)
            digest.pop("used_model", None)
            digests.append({"section": idx, "total_sections": len(chunks), **digest})

        combined = json.dumps(digests, ensure_ascii=False)
        reduce_prompt = (
            f"Below are chronological structured digests covering 100% of a {len(chunks)}-part recording "
            f"(from start to finish with nothing omitted).\n\n{combined}\n\n"
            "Synthesize ALL sections into one unified, exhaustive Executive Dossier JSON now."
        )
        notes = _run_provider_call(
            chosen_provider,
            cfg,
            api_key,
            combined,
            system_prompt=SYSTEM_PROMPT,
            user_prompt=reduce_prompt,
            max_tokens=3500,
        )
        notes["chunks_analyzed"] = len(chunks)

    notes["status"] = "success"
    # Persist in SQLite only after successful generation and JSON validation
    save_recording_summary(rec_id, json.dumps(notes))
    return notes
