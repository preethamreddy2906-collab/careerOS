import os
import re
import json
import csv
import time
import asyncio
import urllib.parse
import httpx
from dotenv import load_dotenv
from memory_store import LocalMemoryManager
from hiring_agent_wrapper import evaluate_candidate_resume, evaluate_candidate_profile
from ats_scorer import score_resume_against_jd, parse_jd_deterministically
from groq import Groq

# Load environment variables
load_dotenv()

FLAGSHIP_MODEL = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")

# Groq organization quota budgets (configurable via env)
GROQ_OTPM_LIMIT = int(os.getenv("GROQ_OTPM_LIMIT", "1000"))
GROQ_TPM_LIMIT = int(os.getenv("GROQ_TPM_LIMIT", "8000"))
GROQ_SAFE_MAX_OUTPUT_TOKENS = max(200, int(GROQ_OTPM_LIMIT * 0.7))

# Sliding 60s window of (timestamp, reserved_output_tokens) for concurrent quota awareness
_groq_otpm_window: list = []
_groq_budget_lock = asyncio.Lock()
_user_pipeline_locks: dict = {}

# Initialize Groq client if API key is configured
_groq_api_key = os.getenv("GROQ_API_KEY")
groq_client = Groq(api_key=_groq_api_key) if _groq_api_key else None


def _get_user_lock(user_id: str) -> asyncio.Lock:
    lock = _user_pipeline_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_pipeline_locks[user_id] = lock
    return lock


def _estimate_tokens(messages: list) -> int:
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    return max(1, total_chars // 4)


def _is_groq_limit_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(
        marker in msg
        for marker in ("429", "413", "rate_limit_exceeded", "request too large", "otpm", "tpm", "tokens per minute")
    )


async def _reserve_groq_budget(estimated_input_tokens: int, max_tokens: int) -> bool:
    """Validates that the request fits within Groq TPM and 60s sliding OTPM limits."""
    if max_tokens > GROQ_SAFE_MAX_OUTPUT_TOKENS:
        return False
    if estimated_input_tokens + max_tokens > GROQ_TPM_LIMIT:
        return False

    now = time.monotonic()
    async with _groq_budget_lock:
        _groq_otpm_window[:] = [(ts, tok) for ts, tok in _groq_otpm_window if now - ts < 60.0]
        used_output = sum(tok for _, tok in _groq_otpm_window)
        if used_output + max_tokens > GROQ_OTPM_LIMIT:
            return False
        _groq_otpm_window.append((now, max_tokens))
        return True


def update_status(user_id: str, stage: str, details: str = ""):
    """Updates the execution status file for real-time dashboard progress tracking."""
    try:
        os.makedirs("output", exist_ok=True)
        status_path = f"output/{user_id}_status.json"
        with open(status_path, "w") as f:
            json.dump({"stage": stage, "details": details}, f)
    except Exception:
        pass


async def _call_gemini_rest(
    messages: list,
    temperature: float = 0.2,
    max_tokens: int = 4000,
    max_retries: int = 3
) -> str:
    """Calls Google Gemini REST API with exponential backoff for 503/429 errors and safe logging."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    gemini_contents = []
    system_instruction = None
    for m in messages:
        role = m["role"]
        if role == "system":
            system_instruction = {"parts": [{"text": m["content"]}]}
            continue
        if role == "assistant":
            role = "model"
        gemini_contents.append({"role": role, "parts": [{"text": m["content"]}]})

    payload = {
        "contents": gemini_contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens
        }
    }
    if system_instruction:
        payload["systemInstruction"] = system_instruction

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent"
    last_status = None
    last_err = None

    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    url,
                    params={"key": api_key},
                    json=payload,
                    headers={"Content-Type": "application/json"}
                )
            last_status = resp.status_code
            if resp.status_code == 200:
                resp_data = resp.json()
                parts = resp_data["candidates"][0]["content"]["parts"]
                actual_text = "".join(
                    part.get("text", "") for part in parts if not part.get("thought", False)
                )
                return actual_text.strip()

            if resp.status_code in (429, 500, 502, 503, 504):
                wait_s = 2.0 * (2 ** attempt)
                print(
                    f"[Gemini] HTTP {resp.status_code} (attempt {attempt + 1}/{max_retries}). "
                    f"Retrying in {wait_s:.1f}s..."
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(wait_s)
                    continue
                raise RuntimeError(f"Gemini unavailable after {max_retries} attempts (HTTP {resp.status_code}).")

            raise RuntimeError(f"Gemini returned non-retryable HTTP {resp.status_code}.")
        except httpx.RequestError as req_err:
            last_err = type(req_err).__name__
            wait_s = 2.0 * (2 ** attempt)
            print(f"[Gemini] Network error ({last_err}) on attempt {attempt + 1}/{max_retries}. Retrying in {wait_s:.1f}s...")
            if attempt < max_retries - 1:
                await asyncio.sleep(wait_s)
                continue

    raise RuntimeError(f"Gemini fallback failed after {max_retries} attempts (status={last_status}, err={last_err}).")


async def _call_llm_with_fallback(
    messages: list,
    model: str = FLAGSHIP_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 700,
    max_retries: int = 2
) -> str:
    """Queries Groq within OTPM/TPM budget and falls back to Gemini REST API intelligently."""
    last_error = None
    est_input = _estimate_tokens(messages)

    if groq_client is not None:
        can_use_groq = await _reserve_groq_budget(est_input, max_tokens)
        if not can_use_groq:
            print(
                f"[Groq] Skipping call: est_in={est_input}, max_out={max_tokens} "
                f"exceeds OTPM({GROQ_OTPM_LIMIT})/TPM({GROQ_TPM_LIMIT}) budget. Routing to Gemini."
            )
        else:
            target_model = model or FLAGSHIP_MODEL
            for attempt in range(max_retries):
                try:
                    completion = await asyncio.to_thread(
                        groq_client.chat.completions.create,
                        model=target_model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens
                    )
                    return completion.choices[0].message.content.strip()
                except Exception as e:
                    last_error = e
                    if _is_groq_limit_error(e):
                        print(f"[Groq] Token/rate limit reached ({type(e).__name__}); falling back to Gemini immediately.")
                        break
                    print(f"[Groq] Transient error (attempt {attempt + 1}/{max_retries}): {type(e).__name__}")
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))

    try:
        return await _call_gemini_rest(messages=messages, temperature=temperature, max_tokens=max_tokens)
    except Exception as gemini_err:
        if last_error is not None:
            raise RuntimeError(f"Both Groq and Gemini unavailable ({gemini_err})") from gemini_err
        raise


async def safe_groq_only_completion(
    messages: list,
    temperature: float = 0.1,
    max_retries: int = 2,
    max_tokens: int = 550
) -> str:
    """Queries Groq/Gemini for compact JSON/routing tasks within the Groq OTPM budget."""
    return await _call_llm_with_fallback(
        messages=messages,
        model=FLAGSHIP_MODEL,
        temperature=temperature,
        max_tokens=max_tokens,
        max_retries=min(max_retries, 2)
    )


async def safe_groq_completion(
    model: str,
    messages: list,
    temperature: float = 0.2,
    max_retries: int = 2,
    max_tokens: int = 3200
) -> str:
    """Queries LLM for long-form generation (LaTeX/prep), routing over-budget outputs to Gemini."""
    return await _call_llm_with_fallback(
        messages=messages,
        model=model or FLAGSHIP_MODEL,
        temperature=temperature,
        max_tokens=max_tokens,
        max_retries=min(max_retries, 2)
    )

def clean_latex_special_chars(latex_code: str) -> str:
    """Regex-based helper to escape unescaped special characters (&, %, _) in plain LaTeX text."""
    # Escape unescaped '&' (not preceded by backslash and not inside an HTML-like entity or link)
    latex_code = re.sub(r'(?<!\\)&', r'\&', latex_code)
    # Escape unescaped '_'
    latex_code = re.sub(r'(?<!\\)_', r'\_', latex_code)
    # Escape unescaped '%' (only when not preceded by backslash)
    latex_code = re.sub(r'(?<!\\)%', r'\%', latex_code)
    return latex_code

def clean_latex_code(latex: str) -> str:
    """Removes problematic Unicode characters (e.g. U+202F) and converts quotes/dashes to LaTeX standards."""
    replacements = {
        "\u202f": " ",   # narrow no-break space
        "\u200b": "",    # zero-width space
        "\u00a0": " ",   # non-breaking space
        "\u2013": "--",  # en dash
        "\u2014": "---", # em dash
        "\u2018": "'",   # left single quote
        "\u2019": "'",   # right single quote
        "\u201c": "``",  # left double quote
        "\u201d": "''",  # right double quote
        " ": " ",        # visual narrow space U+202F
    }
    for orig, rep in replacements.items():
        latex = latex.replace(orig, rep)
    # Apply defensive escaping for unescaped & / _ / % characters
    latex = clean_latex_special_chars(latex)
    return latex

async def compile_latex_to_pdf_with_log(latex_code: str, output_path: str) -> tuple[bool, str]:
    """Compiles LaTeX code to a PDF using TeXLive.net API.
    Returns (True, success_msg) or (False, compilation_error_log)."""
    latex_code = clean_latex_code(latex_code)
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(
                "https://texlive.net/cgi-bin/latexcgi",
                files={
                    "filename[]": (None, "document.tex"),
                    "filecontents[]": (None, latex_code),
                    "engine": (None, "pdflatex"),
                    "return": (None, "pdf")
                },
                follow_redirects=True
            )
            if resp.status_code == 200 and resp.content.startswith(b"%PDF"):
                with open(output_path, "wb") as f:
                    f.write(resp.content)
                return True, "PDF saved successfully"
            else:
                error_log = ""
                try:
                    error_log = resp.content.decode("utf-8", errors="ignore")
                except Exception:
                    error_log = "Unknown LaTeX compilation error"
                return False, error_log
    except Exception as e:
        return False, str(e)

async def compile_latex_to_pdf(latex_code: str, output_path: str) -> bool:
    """Compiles LaTeX code to a PDF using TeXLive.net API. Returns True on success, False on error."""
    success, _ = await compile_latex_to_pdf_with_log(latex_code, output_path)
    return success

def _extract_json_object(raw_text: str) -> dict:
    """Safely extracts and parses a JSON object from LLM output."""
    text = (raw_text or "").strip()
    if "</think>" in text:
        text = text.split("</think>")[-1].strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"\{[\s\S]*\}", text)
        if match:
            return json.loads(match.group(0))
        raise


async def parse_job_description(jd_text: str) -> dict:
    """Parses JD into compact JSON, with deterministic fallback when LLMs are unavailable."""
    prompt = f"""Extract job details into compact JSON:
{{
  "company": "Company Name",
  "role": "Job Title",
  "skills": ["skill1", "skill2"],
  "location": "Location",
  "type": "Full-time/Internship/Contract",
  "experience_years": 0
}}

JD:
{(jd_text or '')[:3500]}

Return ONLY valid JSON."""
    try:
        res_text = await safe_groq_only_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=300
        )
        parsed = _extract_json_object(res_text)
        if isinstance(parsed, dict) and parsed.get("role"):
            return parsed
    except Exception as e:
        print(f"[JD Parser] LLM unavailable or failed ({type(e).__name__}); using deterministic JD parser.")
    return parse_jd_deterministically(jd_text)


async def evaluate_eligibility(user_id: str, parsed_jd: dict, profile_summary: str) -> dict:
    """Evaluates candidate eligibility with compact JSON and deterministic fallback."""
    prompt = f"""Compare candidate profile vs JD requirements.

Profile:
{(profile_summary or '')[:3500]}

JD:
{json.dumps(parsed_jd)}

Return ONLY compact JSON:
{{
  "match_percentage": 85,
  "status": "Eligible",
  "reason": "1 sentence explanation"
}}"""
    try:
        res_text = await safe_groq_only_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=180
        )
        parsed = _extract_json_object(res_text)
        if isinstance(parsed, dict) and "match_percentage" in parsed:
            return parsed
    except Exception as e:
        print(f"[Eligibility] LLM unavailable or failed ({type(e).__name__}); using deterministic eligibility check.")

    det = score_resume_against_jd(profile_summary, parsed_jd)
    score = det["total_score"]
    status = "Eligible" if score >= 30 else "Reject"
    return {
        "match_percentage": round(score),
        "status": status,
        "reason": f"Deterministic alignment score: {score}/100 ({len(det['matched_skills'])} matched skills)."
    }

async def generate_resume_latex(
    parsed_jd: dict, 
    profile_summary: str, 
    feedback: str, 
    candidate_name: str, 
    candidate_phone: str,
    candidate_email: str, 
    candidate_linkedin: str, 
    candidate_github: str
) -> str:
    """Generates Jake's Resume LaTeX using a one-shot system prompt + lean user message."""
    linkedin_user = candidate_linkedin.split("/in/")[-1].strip("/").split("?")[0] if "/in/" in candidate_linkedin else "linkedin"
    github_user = candidate_github.replace("https://", "").replace("github.com/", "").strip("/")
    feedback_block = f"\n\nATS FEEDBACK FROM PREVIOUS ITERATION (address these in this version):\n{feedback}" if feedback else ""

    # ── ONE-SHOT SYSTEM PROMPT ──────────────────────────────────────────────
    SYSTEM_PROMPT = r"""
You are ResumeGPT — an elite LaTeX resume engineer that produces Jake's Resume format output.
You receive candidate data and a job description, and you output ONE complete, compilation-ready
LaTeX document. Nothing else. No explanation, no markdown fences, no commentary.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 1 — OUTPUT CONTRACT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
• Output starts with \documentclass and ends with \end{document}. Nothing before or after.
• No markdown code fences (no ```latex). Raw LaTeX only.
• The document must compile with pdflatex on the first attempt — zero undefined commands.
• The document must fit on EXACTLY one page (9pt, Jake margins).
• Every special character in TEXT CONTENT must be escaped:
    & → \&    % → \%    $ → \$    # → \#    _ → \_    ~ → \textasciitilde{}
• Do NOT use any non-ASCII Unicode characters inside LaTeX text fields.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 2 — PREAMBLE (copy verbatim, do not alter)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
\documentclass[letterpaper,9pt]{article}

\usepackage{latexsym}
\usepackage[empty]{fullpage}
\usepackage{titlesec}
\usepackage{marvosym}
\usepackage[usenames,dvipsnames]{color}
\usepackage{verbatim}
\usepackage{enumitem}
\usepackage[hidelinks]{hyperref}
\usepackage{fancyhdr}
\usepackage[english]{babel}
\usepackage{tabularx}
\input{glyphtounicode}

\pagestyle{fancy}
\fancyhf{}
\fancyfoot{}
\renewcommand{\headrulewidth}{0pt}
\renewcommand{\footrulewidth}{0pt}

\addtolength{\oddsidemargin}{-0.5in}
\addtolength{\evensidemargin}{-0.5in}
\addtolength{\textwidth}{1in}
\addtolength{\topmargin}{-.7in}
\addtolength{\textheight}{1.4in}

\urlstyle{same}
\raggedbottom
\raggedright
\setlength{\tabcolsep}{0in}

\titleformat{\section}{
  \vspace{-4pt}\scshape\raggedright\large
}{}{0em}{}[\color{black}\titlerule \vspace{-5pt}]

\pdfgentounicode=1

\newcommand{\resumeItem}[1]{
  \item\small{#1 \vspace{-2pt}}
}
\newcommand{\resumeSubheading}[4]{
  \vspace{-2pt}\item
    \begin{tabular*}{0.97\textwidth}[t]{l@{\extracolsep{\fill}}r}
      \textbf{#1} & #2 \\
      \textit{\small#3} & \textit{\small #4} \\
    \end{tabular*}\vspace{-7pt}
}
\newcommand{\resumeSubSubheading}[2]{
    \item
    \begin{tabular*}{0.97\textwidth}{l@{\extracolsep{\fill}}r}
      \textit{\small#1} & \textit{\small #2} \\
    \end{tabular*}\vspace{-7pt}
}
\newcommand{\resumeProjectHeading}[2]{
    \item
    \begin{tabular*}{0.97\textwidth}{l@{\extracolsep{\fill}}r}
      \small#1 & #2 \\
    \end{tabular*}\vspace{-7pt}
}
\newcommand{\resumeSubItem}[1]{\resumeItem{#1}\vspace{-4pt}}
\renewcommand\labelitemii{$\vcenter{\hbox{\tiny$\bullet$}}$}
\newcommand{\resumeSubHeadingListStart}{\begin{itemize}[leftmargin=0.15in, label={}]}
\newcommand{\resumeSubHeadingListEnd}{\end{itemize}}
\newcommand{\resumeItemListStart}{\begin{itemize}}
\newcommand{\resumeItemListEnd}{\end{itemize}\vspace{-5pt}}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 3 — HEADING BLOCK RULE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Use the candidate's SHORT preferred name (first + last only, 2 words max).
The header must be:

\begin{center}
    \textbf{\Huge \scshape <ShortName>} \\ \vspace{1pt}
    \small <phone> $|$ \href{mailto:<email>}{\underline{<email>}} $|$
    \href{<linkedin_url>}{\underline{LinkedIn}} $|$
    \href{<github_url>}{\underline{GitHub}}
\end{center}

Rules:
• Display text for LinkedIn link: the word "LinkedIn" (underlined). NOT the URL.
• Display text for GitHub link: the word "GitHub" (underlined). NOT the URL.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 4 — EDUCATION BLOCK RULE (DYNAMIC COURSEWORK ALIGNMENT)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Use \resumeSubheading with 4 args:
  Arg1 = FULL official university name (no abbreviations)
  Arg2 = City, State/Country
  Arg3 = Full degree + branch. If Minor exists: append "(Minor: <minor>)"
  Arg4 = "Mon YYYY -- Mon YYYY" date range

Add \resumeItemListStart with TWO bullets:
  Bullet 1: "CPI: X.XX/10.0 (after N semesters)" — exact format from profile
  Bullet 2: "Relevant Coursework: <4-6 courses most relevant to the target JD>"
    - Dynamically select courses from the profile that match the JD's specific domain (e.g. prioritize DBMS and Distributed Systems for backend, or Neural Networks for ML roles).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 5 — EXPERIENCE BLOCK RULE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Include an Experience section ONLY if the candidate has real industry/professional experience:
  co-founder role, internship at an external company, full-time employee, freelance contract.
  Academic research assistantships and coursework projects do NOT count.

If experience exists:
  Use \resumeSubheading: Arg1=Company, Arg2=Location, Arg3=Role Title, Arg4=Date range.
  Write EXACTLY 2-3 STAR-method bullets per role.
  Every bullet point must adhere to the Google XYZ Formula: Accomplished [X], as measured by [Y], by doing [Z].
  Begin each bullet with a strong, past-tense engineering verb.

If no real experience exists: OMIT the entire \section{Experience} block.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 6 — PROJECTS BLOCK RULE (DYNAMIC PROJECT SELECTION & GOOGLE XYZ FORMULA)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Count: TOP 3 projects if Experience section is present. TOP 4 if no Experience.
Selection: Choose 3-4 projects from the profile that have the strongest skill overlap with the target JD.
Ordering: List projects in decreasing order of relevance to the target JD (most relevant project first).

Each project uses \resumeProjectHeading with EXACTLY 2 arguments:
  Arg1: \textbf{SHORTNAME -- Descriptive Title} $|$ \emph{Tech1, Tech2, Tech3} $|$ \href{<github_url>}{\underline{GitHub}} (and also $|$ \href{<live_demo_url>}{\underline{Live Demo}} if a deployment/demo link is present in the profile)
  Arg2: Year (e.g. "2025") or Month Year (e.g. "Jan 2025")

Title rules:
  • SHORTNAME = short memorable name, ALL CAPS or Title Case (e.g. ATLAS, NexTrade, PixelForge)
  • Tech stack: at most 4-5 technologies inside \emph{}. Abbreviate if needed.
  • You MUST include the clickable GitHub link (using \href) and if it is deployed, the Live Demo link too in Arg1, formatted exactly as shown above. Escape any special characters in the URLs (e.g. use \_ for underscores in the URL path) so LaTeX compiles flawlessly. Do NOT display raw URLs; always label them as underlined "GitHub" or "Live Demo".

Bullet rules:
  • EVERY project must have EXACTLY 3 bullet points. Count them. 1=fail. 2=fail. 4=fail.
  • Google XYZ Bullet Formula: Each bullet must follow the format: Accomplished [X], as measured by [Y], by doing [Z].
    - Example: Optimized model latency [X] by 40% [Y] through the implementation of TensorRT engine quantization [Z].
    - If no numeric metric is available in the profile, use a technical scale/performance indicator:
      Example: Architected a real-time message consumer [X] to handle asynchronous execution [Y] by deploying a Celery task queue with Redis [Z].
  • Banned Weak Verbs: Never begin a bullet with: helped, assisted, worked on, managed, led, built, created, developed, made, handled.
  • Replacement Strong Verbs: Always begin each bullet with: Architected, Engineered, Optimized, Spearheaded, Refactored, Designed, Deployed, Automated, Streamlined, Integrated.
  • Bullets must be short enough to not overflow the page width. If too long, split or compress.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 7 — TECHNICAL SKILLS BLOCK RULE (JD ALIGNMENT)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Use this exact structure (skip any group with no content from the profile):

\section{Technical Skills}
 \begin{itemize}[leftmargin=0.15in, label={}]
    \small{\item{
     \textbf{Languages}{: ...} \\
     \textbf{AI/ML \& Vision}{: ...} \\
     \textbf{Frameworks \& Libraries}{: ...} \\
     \textbf{Developer Tools}{: ...} \\
     \textbf{Concepts}{: ...}
    }}
 \end{itemize}

Include ONLY technologies explicitly mentioned in the candidate profile. Do not invent skills.
Prioritize listing skills in each category that are explicitly required or preferred by the target JD.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 8 — HONORS & AWARDS BLOCK RULE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ALLOWED — include these if present in the profile:
  ✓ Hackathon placement (e.g. "1st Place -- HackMIT 2025: Built an AI triage assistant...")
  ✓ Competitive programming stats (e.g. "LeetCode: Solved 235+ problems across DS&A topics")
  ✓ Research publications or patents

FORBIDDEN — NEVER include these, even if they appear in the profile:
  ✗ JEE Mains percentile or rank
  ✗ EAMCET rank
  ✗ Any college entrance exam score
  ✗ School board exam grades (10th/12th)

If no allowed achievements exist in the profile, SKIP the entire \section{Honors \& Awards} block.
Use \resumeSubItem for each achievement bullet.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 9 — TRUTH & HALLUCINATION RULES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
• Use ONLY facts, projects, roles, skills, and tools explicitly stated in the candidate profile.
• You may rephrase to use JD keywords (e.g. "built API" → "engineered RESTful backend"), but you must NEVER fabricate metrics, tools, companies, degrees, awards, or technologies.
• You may NOT add placeholder text like [Your Name] or TODO in the output.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SECTION 10 — OVERFULL HBOX PREVENTION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
• If any bullet or heading might overflow the line width, split it or shorten it.
• \resumeProjectHeading titles must be short enough to fit on one line.
• Never put a raw URL as visible text. Always wrap in \href{url}{\underline{Label}}.
"""

    # ── LEAN USER MESSAGE (only variable data) ──────────────────────────────
    user_message = fr"""Generate the resume now using the rules above.

CANDIDATE:
  Name (short preferred): {candidate_name}
  Phone: {candidate_phone}
  Email: {candidate_email}
  LinkedIn URL: {candidate_linkedin}
  GitHub URL: https://{candidate_github}

FULL CANDIDATE PROFILE:
{profile_summary}

TARGET JOB DESCRIPTION:
{json.dumps(parsed_jd, indent=2)}
{feedback_block}

Output the complete LaTeX document now. Start with \documentclass."""

    res_text = await safe_groq_completion(
        model=None,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": user_message}
        ],
        temperature=0.15
    )
    if "</think>" in res_text:
        res_text = res_text.split("</think>")[-1].strip()
    if res_text.startswith("```latex"):
        res_text = res_text[8:]
    elif res_text.startswith("```"):
        res_text = res_text[3:]
    if res_text.endswith("```"):
        res_text = res_text[:-3]
    return clean_latex_code(res_text.strip())


async def generate_prep_and_outreach(
    parsed_jd: dict, 
    profile_summary: str,
    candidate_name: str,
    candidate_phone: str,
    candidate_email: str,
    candidate_linkedin: str,
    candidate_github: str
) -> tuple:
    """Generates outreach messages and interview prep material using GPT-OSS 120b."""
    prep_prompt = f"""
Generate structured Interview Readiness material (using LaTeX format for compiling into a beautiful PDF) based on the candidate's real profile and the job description.

Candidate Details:
- Name: {candidate_name}
- Phone: {candidate_phone}
- Email: {candidate_email}
- LinkedIn: {candidate_linkedin}
- GitHub: {candidate_github}

Candidate Profile:
{profile_summary}

Job Description:
{json.dumps(parsed_jd, indent=2)}

Provide at least 3 behavioral questions using the STAR method (Situation, Task, Action, Result) based on the candidate's real projects, and a tailored Data Structures & Algorithms prep strategy.
Return ONLY valid, compile-ready LaTeX document. No markdown ticks, starting with \\documentclass and ending with \\end{{document}}.
"""
    outreach_prompt = f"""
Generate professional outreach messages for this job application.
You MUST use the candidate's actual details below to populate all signatures, sender names, and contact details. Do NOT output generic bracketed placeholders (like "[Your Name]", "[Your Email]", "[Your LinkedIn]", or "[My Github]"):
- Candidate Name: {candidate_name}
- Candidate Phone: {candidate_phone}
- Candidate Email: {candidate_email}
- Candidate LinkedIn: {candidate_linkedin}
- Candidate GitHub: {candidate_github}

Candidate Profile:
{profile_summary}

Job Description:
{json.dumps(parsed_jd, indent=2)}

Provide two outreach messages in Markdown:
1. LinkedIn connection message (under 300 chars, highly personalized, using candidate details)
2. Cold email to the hiring manager or recruiter (complete email body with greeting, candidate details, signature, and subject line).
"""
    # Run requests
    prep_text = await safe_groq_completion(
        model=FLAGSHIP_MODEL,
        messages=[{"role": "user", "content": prep_prompt}],
        temperature=0.2
    )
    if "</think>" in prep_text:
        prep_text = prep_text.split("</think>")[-1].strip()
    if prep_text.startswith("```latex"):
        prep_text = prep_text[8:]
    elif prep_text.startswith("```"):
        prep_text = prep_text[3:]
    if prep_text.endswith("```"):
        prep_text = prep_text[:-3]
        
    outreach_text = await safe_groq_completion(
        model=FLAGSHIP_MODEL,
        messages=[{"role": "user", "content": outreach_prompt}],
        temperature=0.2
    )
    if "</think>" in outreach_text:
        outreach_text = outreach_text.split("</think>")[-1].strip()
    return clean_latex_code(prep_text.strip()), outreach_text.strip()

def _build_deterministic_resume_latex(
    parsed_jd: dict,
    profile_summary: str,
    candidate_name: str,
    candidate_phone: str,
    candidate_email: str,
    candidate_linkedin: str,
    candidate_github: str
) -> str:
    """Builds a clean, compile-ready LaTeX resume without LLM calls when both providers are unavailable."""
    safe_name = clean_latex_special_chars(candidate_name or "Candidate")
    safe_phone = clean_latex_special_chars(candidate_phone or "")
    safe_email = clean_latex_special_chars(candidate_email or "candidate@example.com")
    linkedin_url = candidate_linkedin if candidate_linkedin.startswith("http") else f"https://{candidate_linkedin}" if candidate_linkedin else "https://linkedin.com"
    github_url = candidate_github if candidate_github.startswith("http") else f"https://{candidate_github}" if candidate_github else "https://github.com"

    # Extract concise skill/project/education lines from profile_summary
    lines = [ln.strip(" -*\t") for ln in (profile_summary or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    skill_lines = [ln for ln in lines if any(k in ln.lower() for k in ("languages:", "frameworks", "tools:", "ai/ml", "concepts:"))][:5]
    bullet_lines = [ln for ln in lines if len(ln) > 25 and ln not in skill_lines][:6]

    skills_tex = "\n    ".join(
        f"\\item{{{clean_latex_special_chars(s[:140])}}} \\\\" for s in (skill_lines or [", ".join(parsed_jd.get("skills", [])[:8]) or "Python, Software Engineering"])
    )
    bullets_tex = "\n      ".join(
        f"\\item\\small{{{clean_latex_special_chars(b[:180])}}}" for b in (bullet_lines or ["Engineered and deployed full-stack software projects aligned with production requirements."])
    )

    return rf"""\documentclass[letterpaper,9pt]{{article}}
\usepackage[empty]{{fullpage}}
\usepackage{{titlesec}}
\usepackage[hidelinks]{{hyperref}}
\usepackage{{enumitem}}
\begin{{document}}
\begin{{center}}
    \textbf{{\Huge \scshape {safe_name}}} \\ \vspace{{2pt}}
    \small {safe_phone} $|$ \href{{mailto:{candidate_email}}}{{\underline{{{safe_email}}}}} $|$
    \href{{{linkedin_url}}}{{\underline{{LinkedIn}}}} $|$
    \href{{{github_url}}}{{\underline{{GitHub}}}}
\end{{center}}

\section{{Technical Skills}}
\begin{{itemize}}[leftmargin=0.15in, label={{}}]
    \small{{{skills_tex}}}
\end{{itemize}}

\section{{Projects \& Experience}}
\begin{{itemize}}[leftmargin=0.15in]
    {bullets_tex}
\end{{itemize}}

\section{{Education}}
\begin{{itemize}}[leftmargin=0.15in, label={{}}]
    \small{{\item{{B.Tech in Computer Science and Engineering}}}}
\end{{itemize}}
\end{{document}}"""


async def get_quick_ats_score(latex_code: str, parsed_jd: dict, jd_text: str = "") -> dict:
    """Deterministic ATS scorer (zero LLM calls). Returns component scores, matched/missing keywords, and improvements."""
    return score_resume_against_jd(latex_code, parsed_jd, jd_text=jd_text)


async def get_ats_improvement_suggestions(
    resume_text: str,
    parsed_jd: dict,
    det_score: dict,
    previous_suggestions: list
) -> dict:
    """Uses compact JSON LLM output (<=500 tokens) for targeted ATS recommendations, with deterministic fallback."""
    fallback = {
        "matched_skills": det_score.get("matched_skills", [])[:10],
        "missing_skills": det_score.get("missing_skills", [])[:8],
        "weak_sections": det_score.get("weak_sections", [])[:4],
        "recommendations": [
            r for r in det_score.get("improvements", [])
            if r not in previous_suggestions
        ][:3] or ["Tighten bullet phrasing to highlight measurable engineering impact."]
    }

    prompt = f"""Analyze ATS gaps and return ONLY compact JSON. Do NOT repeat prior suggestions.

Target Role: {parsed_jd.get('role')} at {parsed_jd.get('company')}
JD Skills: {json.dumps((parsed_jd.get('skills') or [])[:12])}
Deterministic Score: {det_score.get('total_score')}/100
Missing Keywords: {json.dumps(det_score.get('missing_keywords', [])[:10])}
Missing Skills: {json.dumps(det_score.get('missing_skills', [])[:8])}
Weak Sections: {json.dumps(det_score.get('weak_sections', [])[:4])}
Already Tried Suggestions: {json.dumps(previous_suggestions[-6:])}

Resume Snippet:
{(resume_text or '')[:2200]}

Return ONLY valid JSON:
{{
  "matched_skills": ["skill1"],
  "missing_skills": ["skill2"],
  "weak_sections": ["Projects"],
  "recommendations": ["concise factual action 1", "concise factual action 2"]
}}"""
    try:
        res = await safe_groq_only_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=450
        )
        parsed = _extract_json_object(res)
        recs = [
            str(r).strip() for r in (parsed.get("recommendations") or [])
            if str(r).strip() and str(r).strip() not in previous_suggestions
        ]
        return {
            "matched_skills": parsed.get("matched_skills") or fallback["matched_skills"],
            "missing_skills": parsed.get("missing_skills") or fallback["missing_skills"],
            "weak_sections": parsed.get("weak_sections") or fallback["weak_sections"],
            "recommendations": recs[:3] if recs else fallback["recommendations"],
        }
    except Exception as e:
        print(f"[ATS Suggestions] LLM unavailable or malformed JSON ({type(e).__name__}); using deterministic suggestions.")
        return fallback


async def rewrite_resume_sections(
    current_latex: str,
    parsed_jd: dict,
    profile_summary: str,
    suggestions: dict
) -> str:
    """Rewrites only relevant sections of an existing LaTeX resume while preserving all factual data."""
    prompt = f"""You are ResumeGPT. Refine ONLY the relevant sections (Technical Skills, Projects, or Experience bullets) of the LaTeX resume below to address the ATS gaps.

STRICT RULES:
1. Preserve the exact LaTeX preamble, header, contact links, and factual candidate history.
2. NEVER invent technologies, metrics, awards, or experience not present in the Candidate Profile.
3. Keep the document to 1 page and ensure all &, %, $, #, _ in text are escaped.
4. Return ONLY valid LaTeX starting with \\documentclass and ending with \\end{{document}}.

Target JD: {parsed_jd.get('role')} | Skills: {json.dumps((parsed_jd.get('skills') or [])[:12])}
Weak Sections: {json.dumps(suggestions.get('weak_sections', []))}
Missing Skills to Surface (ONLY if factually in profile): {json.dumps(suggestions.get('missing_skills', []))}
Recommendations: {json.dumps(suggestions.get('recommendations', []))}

Candidate Profile Facts:
{(profile_summary or '')[:3500]}

Current LaTeX Resume:
{current_latex}"""
    res_text = await safe_groq_completion(
        model=None,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.15,
        max_tokens=3200
    )
    if "</think>" in res_text:
        res_text = res_text.split("</think>")[-1].strip()
    if res_text.startswith("```latex"):
        res_text = res_text[8:]
    elif res_text.startswith("```"):
        res_text = res_text[3:]
    if res_text.endswith("```"):
        res_text = res_text[:-3]
    return clean_latex_code(res_text.strip())


async def process_job_application(user_id: str, jd_text: str) -> dict:
    """Executes the multi-agent pipeline with per-user concurrency guard and deterministic ATS optimization."""
    lock = _get_user_lock(user_id)
    async with lock:
        return await _process_job_application_impl(user_id, jd_text)


async def _process_job_application_impl(user_id: str, jd_text: str) -> dict:
    """Internal implementation of the multi-agent pipeline."""
    update_status(user_id, "Initializing", "Retrieving candidate career profile and preferences from local memory...")
    mem_mgr = LocalMemoryManager()
    await mem_mgr.initialize_bank()
    
    # 1. Profile & Memory Agent (Local memory recall + preferences)
    memories = await mem_mgr.recall_memories("What are my core skills, experience, and project highlights?", [f"userId:{user_id}"], user_id=user_id)
    profile_summary = "\n".join(memories)
    
    preferences = await mem_mgr.fetch_user_mental_model(user_id)
    profile_summary += f"\nCandidate Preferences & Observations:\n{preferences}"
    
    # Retrieve the full, uncompressed static onboarding document from local memory
    candidate_name = user_id.capitalize()
    candidate_phone = ""
    candidate_email = "candidate@gmail.com"
    candidate_linkedin = ""
    candidate_github = f"github.com/{user_id}"
    
    try:
        text = await mem_mgr.get_profile_document(user_id)
        if text:
            # Prepend the raw, uncompressed onboarding doc so the LLM has complete context (projects, experiences like ASKD, etc.)
            profile_summary = f"RAW CANDIDATE PROFILE DETAILS:\n{text}\n\n---\nAdditional Context:\n" + profile_summary
            
            # Parse contact details using robust regex supporting markdown bold tags
            name_match = re.search(r"-\s*\**Name\**:\s*(.*)", text, re.IGNORECASE)
            email_match = re.search(r"-\s*\**Email\**:\s*(.*)", text, re.IGNORECASE)
            linkedin_match = re.search(r"-\s*\**LinkedIn\**:\s*(.*)", text, re.IGNORECASE)
            github_match = re.search(r"-\s*\**(GitHub|Username)\**:\s*(.*)", text, re.IGNORECASE)
            phone_match = re.search(r"-\s*\**(Phone|Phone Number)\**:\s*(.*)", text, re.IGNORECASE)
            
            if name_match: 
                candidate_name = name_match.group(1).strip()
            if email_match: 
                candidate_email = email_match.group(1).strip()
            if linkedin_match: 
                candidate_linkedin = linkedin_match.group(1).strip()
            if github_match: 
                val = github_match.group(2).strip()
                if "github.com/" in val:
                    val = val.split("github.com/")[-1].strip()
                candidate_github = f"github.com/{val}" if not val.startswith("github.com/") else val
            if phone_match: 
                candidate_phone = phone_match.group(2).strip()
    except Exception as e:
        print(f"Failed to fetch uncompressed onboarding document: {e}")
        

        
    # 2. Job Parser Agent
    update_status(user_id, "Parsing JD", "Extracting key role specifications and skill set keywords...")
    parsed_jd = await parse_job_description(jd_text)
    company = parsed_jd.get("company", "Company").replace(" ", "")
    role = parsed_jd.get("role", "Role").replace(" ", "_").replace("/", "_")
    
    output_dir = f"output/{company}_{role}"
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(f"{output_dir}/cache", exist_ok=True)
    
    # 3. Eligibility Agent
    update_status(user_id, "Evaluating Eligibility", "Assessing candidate eligibility and experience alignment...")
    eligibility = await evaluate_eligibility(user_id, parsed_jd, profile_summary)
    
    # Dynamic logic update: startup or remote preference check
    is_remote = "remote" in parsed_jd.get("location", "").lower()
    is_startup = parsed_jd.get("experience_years", 0) <= 2
    
    # Update memory with behavior event
    apply_event = f"Applied to {parsed_jd.get('role')} at {parsed_jd.get('company')}. Remote: {is_remote}. Startup: {is_startup}."
    await mem_mgr.retain_memory(
        content=apply_event,
        doc_id=f"apply_{company}_{role}",
        context="user_application_activity",
        tags=[f"userId:{user_id}"]
    )
    
    # Trigger refresh of the user mental model
    await mem_mgr.refresh_user_mental_model(user_id)
    
    # Auto-reject total mismatches
    if eligibility.get("status") == "Reject" or eligibility.get("match_percentage", 100) < 30:
        update_status(user_id, "Rejected", f"Auto-rejected due to misalignment. Reason: {eligibility.get('reason')}")
        await mem_mgr.close()
        return {
            "status": "Rejected",
            "eligibility": eligibility,
            "parsed_jd": parsed_jd,
            "reason": eligibility.get("reason", "Auto-rejected due to misalignment.")
        }
        

        
    # Save cache
    with open(f"{output_dir}/cache/githubcache.json", "w") as f:
        json.dump({"profile": profile_summary}, f)
        
    # Run the hiring-agent ResumeEvaluator ONCE on candidate profile to select projects/best skills
    update_status(user_id, "Hiring Agent Profile Check", "Running profile check to select best projects & highlight strengths...")
    profile_eval_data = evaluate_candidate_profile(profile_summary)
    
    # Build initial feedback suggestions from profile evaluation
    feedback = f"Profile suggestions: {', '.join(profile_eval_data.get('improvements', []))}. Deductions to address: {profile_eval_data.get('deductions_reasons', 'none')}"
        
    # 4. Resume Builder + 5. Deterministic ATS Tailoring Loop (max 3 iterations)
    score_threshold = 80.0
    max_loops = 3
    current_loop = 0
    best_score_data = {}
    best_tex = ""
    current_latex = ""
    prev_compiled_score = -1.0
    previous_suggestions = []

    while current_loop < max_loops:
        update_status(user_id, "ATS Optimization", f"Iteration {current_loop + 1}/{max_loops} - Preparing tailored LaTeX Resume...")
        print(f"ATS Optimization Loop {current_loop + 1}/{max_loops}...")

        try:
            if not current_latex:
                latex_resume = await generate_resume_latex(
                    parsed_jd=parsed_jd,
                    profile_summary=profile_summary,
                    feedback=feedback,
                    candidate_name=candidate_name,
                    candidate_phone=candidate_phone,
                    candidate_email=candidate_email,
                    candidate_linkedin=candidate_linkedin,
                    candidate_github=candidate_github
                )
            elif "CRITICAL: LaTeX compilation failed" in feedback:
                latex_resume = await generate_resume_latex(
                    parsed_jd=parsed_jd,
                    profile_summary=profile_summary,
                    feedback=feedback,
                    candidate_name=candidate_name,
                    candidate_phone=candidate_phone,
                    candidate_email=candidate_email,
                    candidate_linkedin=candidate_linkedin,
                    candidate_github=candidate_github
                )
            else:
                latex_resume = await rewrite_resume_sections(
                    current_latex=current_latex,
                    parsed_jd=parsed_jd,
                    profile_summary=profile_summary,
                    suggestions=last_suggestions
                )
        except Exception as gen_err:
            print(f"[Tailoring] LLM resume generation failed ({type(gen_err).__name__}); using deterministic template.")
            if current_latex:
                break
            latex_resume = _build_deterministic_resume_latex(
                parsed_jd=parsed_jd,
                profile_summary=profile_summary,
                candidate_name=candidate_name,
                candidate_phone=candidate_phone,
                candidate_email=candidate_email,
                candidate_linkedin=candidate_linkedin,
                candidate_github=candidate_github
            )

        current_latex = latex_resume

        # Save LaTeX source
        tex_path = f"{output_dir}/resume.tex"
        with open(tex_path, "w", encoding="utf-8") as f:
            f.write(latex_resume)

        update_status(user_id, "ATS Optimization", f"Iteration {current_loop + 1}/{max_loops} - Compiling and validating LaTeX...")
        pdf_path = f"{output_dir}/resume.pdf"
        compile_success, compile_log = await compile_latex_to_pdf_with_log(latex_resume, pdf_path)

        if not compile_success:
            print(f"Loop {current_loop + 1} compilation failed. Error log:")
            err_lines = [line for line in compile_log.splitlines() if line.strip().startswith("!")]
            err_summary = "\n".join(err_lines[:5]) if err_lines else compile_log[-300:]
            print(err_summary)
            feedback = (
                f"CRITICAL: LaTeX compilation failed with the following errors:\n{err_summary}\n\n"
                "Fix these LaTeX syntax errors and escape &, %, _, $, #."
            )
            current_loop += 1
            continue

        update_status(user_id, "ATS Optimization", f"Iteration {current_loop + 1}/{max_loops} - Calculating deterministic ATS score...")
        det_score = await get_quick_ats_score(latex_resume, parsed_jd, jd_text=jd_text)
        ats_score = float(det_score.get("total_score", 0))
        print(f"Loop {current_loop + 1} Deterministic ATS Score: {ats_score}/100 | Components: {det_score.get('components')}")

        score_data = {
            "total_score": round(ats_score, 1),
            "max_score": 100,
            "components": det_score.get("components", {}),
            "matched_keywords": det_score.get("matched_keywords", []),
            "semantic_matched_keywords": det_score.get("semantic_matched_keywords", []),
            "missing_keywords": det_score.get("missing_keywords", []),
            "matched_skills": det_score.get("matched_skills", []),
            "missing_skills": det_score.get("missing_skills", []),
            "weak_sections": det_score.get("weak_sections", []),
            "strengths": profile_eval_data.get("strengths", ["Profile matches JD well"]),
            "improvements": det_score.get("improvements", []),
            "bonus": profile_eval_data.get("bonus", 0),
            "deductions": profile_eval_data.get("deductions", 0),
            "deductions_reasons": profile_eval_data.get("deductions_reasons", ""),
            "raw_evaluation": det_score
        }

        # Keep best-scoring compiled resume
        if ats_score > best_score_data.get("total_score", -1):
            best_score_data = score_data
            best_tex = latex_resume

        # Stop if target score reached
        if ats_score >= score_threshold:
            print("Target ATS score threshold reached!")
            break

        # Stop if score stopped improving compared to previous compiled version
        if prev_compiled_score >= 0 and ats_score <= prev_compiled_score:
            print(f"ATS score stopped improving ({ats_score} <= {prev_compiled_score}); keeping best version ({best_score_data.get('total_score')}).")
            break
        prev_compiled_score = ats_score

        # Generate targeted, non-redundant suggestions for next iteration (if more loops remain)
        if current_loop + 1 < max_loops:
            last_suggestions = await get_ats_improvement_suggestions(
                resume_text=latex_resume,
                parsed_jd=parsed_jd,
                det_score=det_score,
                previous_suggestions=previous_suggestions
            )
            new_recs = last_suggestions.get("recommendations", [])
            previous_suggestions.extend(new_recs)
            feedback = f"ATS Score: {ats_score}/100. Focus on: {'; '.join(new_recs)}"

        current_loop += 1

    if not best_tex:
        print("Warning: All optimized LaTeX runs failed to compile. Using deterministic resume fallback.")
        best_tex = _build_deterministic_resume_latex(
            parsed_jd=parsed_jd,
            profile_summary=profile_summary,
            candidate_name=candidate_name,
            candidate_phone=candidate_phone,
            candidate_email=candidate_email,
            candidate_linkedin=candidate_linkedin,
            candidate_github=candidate_github
        )
        det_fallback = await get_quick_ats_score(best_tex, parsed_jd, jd_text=jd_text)
        best_score_data = {
            "total_score": round(float(det_fallback.get("total_score", 60.0)), 1),
            "max_score": 100,
            "components": det_fallback.get("components", {}),
            "strengths": profile_eval_data.get("strengths", ["Basic profile fallback"]),
            "improvements": det_fallback.get("improvements", ["Compile issues prevented optimization"]),
            "bonus": 0,
            "deductions": 0,
            "deductions_reasons": "",
            "raw_evaluation": det_fallback
        }
        
    # Finalize best resume files
    with open(f"{output_dir}/resume.tex", "w", encoding="utf-8") as f:
        f.write(best_tex)
    await compile_latex_to_pdf(best_tex, f"{output_dir}/resume.pdf")
    
    # Save resume cache
    with open(f"{output_dir}/cache/resumecache.json", "w") as f:
        json.dump(best_score_data, f)
        
    # Save ats_evaluation_summary.csv
    csv_path = f"{output_dir}/ats_evaluation_summary.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Metric", "Value"])
        writer.writerow(["ATS Score", best_score_data.get("total_score")])
        writer.writerow(["Max Possible", best_score_data.get("max_score")])
        writer.writerow(["Bonus Points", best_score_data.get("bonus")])
        writer.writerow(["Deductions", best_score_data.get("deductions")])
        writer.writerow(["Deductions Reasons", best_score_data.get("deductions_reasons")])
        writer.writerow(["Strengths", "; ".join(best_score_data.get("strengths", []))])
        writer.writerow(["Improvements Needed", "; ".join(best_score_data.get("improvements", []))])
        
    # 6. Interview Outreach Agent
    update_status(user_id, "Outreach & Prep", "Generating custom interview readiness PDF and outreach messages...")
    try:
        prep_latex, outreach_md = await generate_prep_and_outreach(
            parsed_jd=parsed_jd,
            profile_summary=profile_summary,
            candidate_name=candidate_name,
            candidate_phone=candidate_phone,
            candidate_email=candidate_email,
            candidate_linkedin=candidate_linkedin,
            candidate_github=candidate_github
        )
    except Exception as prep_err:
        print(f"[Outreach & Prep] LLM unavailable ({type(prep_err).__name__}); using fallback outreach template.")
        prep_latex = rf"""\documentclass[letterpaper,10pt]{{article}}
\usepackage[empty]{{fullpage}}
\begin{{document}}
\section*{{Interview Readiness: {clean_latex_special_chars(parsed_jd.get('role', 'Role'))} at {clean_latex_special_chars(company)}}}
Review core requirements: {clean_latex_special_chars(', '.join((parsed_jd.get('skills') or [])[:10]))}.
Prepare STAR stories for your top projects and practice system design + DSA fundamentals.
\end{{document}}"""
        outreach_md = (
            f"### LinkedIn Connection Note\n"
            f"Hi! I noticed the {parsed_jd.get('role')} opening at {parsed_jd.get('company')}. "
            f"My background in {', '.join((parsed_jd.get('skills') or ['software engineering'])[:3])} aligns closely—would love to connect.\n\n"
            f"### Cold Email\n"
            f"Subject: Application for {parsed_jd.get('role')} - {candidate_name}\n\n"
            f"Hi Hiring Team,\n\nI recently applied for the {parsed_jd.get('role')} role at {parsed_jd.get('company')}. "
            f"You can review my work at {candidate_github}.\n\nBest,\n{candidate_name}\n{candidate_email}\n"
        )
    
    # Save outreach markdown
    with open(f"{output_dir}/outreach_messages.md", "w", encoding="utf-8") as f:
        f.write(outreach_md)
        
    # Save and compile interview readiness PDF with log checking & retry
    prep_tex_path = f"{output_dir}/interview_readiness.tex"
    with open(prep_tex_path, "w", encoding="utf-8") as f:
        f.write(prep_latex)
        
    prep_pdf_path = f"{output_dir}/interview_readiness.pdf"
    prep_success, prep_log = await compile_latex_to_pdf_with_log(prep_latex, prep_pdf_path)
    if not prep_success:
        print("Interview readiness LaTeX failed to compile. Retrying once with error log...")
        err_lines = [line for line in prep_log.splitlines() if line.strip().startswith("!")]
        err_summary = "\n".join(err_lines[:5]) if err_lines else prep_log[-300:]
        
        # Retry once with error log feedback
        retry_prompt = f"""
The previous LaTeX document for Interview Readiness failed to compile with the following error:
{err_summary}

Please fix the LaTeX syntax error and output a corrected, compile-ready LaTeX document.
Return ONLY valid, compile-ready LaTeX, starting with \\documentclass and ending with \\end{{document}}.
"""
        try:
            prep_latex = await safe_groq_completion(
                model=None,
                messages=[
                    {"role": "user", "content": f"Previous prompt context: {profile_summary[:1000]}"},
                    {"role": "user", "content": retry_prompt}
                ],
                temperature=0.1
            )
            if "</think>" in prep_latex:
                prep_latex = prep_latex.split("</think>")[-1].strip()
            if prep_latex.startswith("```latex"):
                prep_latex = prep_latex[8:]
            elif prep_latex.startswith("```"):
                prep_latex = prep_latex[3:]
            if prep_latex.endswith("```"):
                prep_latex = prep_latex[:-3]
            prep_latex = clean_latex_code(prep_latex.strip())
            
            with open(prep_tex_path, "w", encoding="utf-8") as f:
                f.write(prep_latex)
            await compile_latex_to_pdf(prep_latex, prep_pdf_path)
        except Exception as e:
            print("Failed to self-correct interview readiness PDF:", e)
            
    # Save update event in memory
    final_event = f"Successfully generated resume and outreach materials for {company} {parsed_jd.get('role')}. ATS Score: {best_score_data.get('total_score')}."
    await mem_mgr.retain_memory(
        content=final_event,
        doc_id=f"success_{company}_{role}",
        context="pipeline_completion",
        tags=[f"userId:{user_id}"]
    )
    
    await mem_mgr.close()
    
    update_status(user_id, "Completed", f"Optimization complete! Final ATS Score: {best_score_data.get('total_score')}/100")
    return {
        "status": "Success",
        "parsed_jd": parsed_jd,
        "eligibility": eligibility,
        "ats_score": best_score_data.get("total_score"),
        "key_strengths": best_score_data.get("strengths", []),
        "improvements": best_score_data.get("improvements", []),
        "output_dir": output_dir
    }
