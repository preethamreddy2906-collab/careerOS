import re
from typing import Dict, List, Set, Tuple

# Canonical skill -> known aliases/synonyms (all lowercase)
SKILL_SYNONYMS: Dict[str, Set[str]] = {
    "python": {"python", "py", "python3"},
    "javascript": {"javascript", "js", "ecmascript", "es6"},
    "typescript": {"typescript", "ts"},
    "react": {"react", "reactjs", "react.js"},
    "next.js": {"next.js", "nextjs", "next"},
    "node.js": {"node.js", "nodejs", "node"},
    "express": {"express", "expressjs", "express.js"},
    "fastapi": {"fastapi"},
    "django": {"django"},
    "flask": {"flask"},
    "sql": {"sql", "mysql", "postgresql", "postgres", "sqlite", "tsql", "pl/sql"},
    "postgresql": {"postgresql", "postgres", "psql"},
    "mongodb": {"mongodb", "mongo"},
    "redis": {"redis"},
    "docker": {"docker", "containerization", "containers"},
    "kubernetes": {"kubernetes", "k8s"},
    "aws": {"aws", "amazon web services", "ec2", "s3", "lambda"},
    "gcp": {"gcp", "google cloud", "google cloud platform"},
    "azure": {"azure", "microsoft azure"},
    "git": {"git", "github", "gitlab", "version control"},
    "ci/cd": {"ci/cd", "cicd", "github actions", "jenkins", "gitlab ci"},
    "machine learning": {"machine learning", "ml", "scikit-learn", "sklearn"},
    "deep learning": {"deep learning", "dl", "neural networks"},
    "pytorch": {"pytorch", "torch"},
    "tensorflow": {"tensorflow", "tf", "keras"},
    "nlp": {"nlp", "natural language processing", "llm", "llms", "transformers"},
    "computer vision": {"computer vision", "cv", "opencv", "yolo"},
    "rest api": {"rest api", "restful", "rest", "restful api", "apis"},
    "graphql": {"graphql"},
    "c++": {"c++", "cpp"},
    "c": {"c"},
    "java": {"java"},
    "go": {"go", "golang"},
    "rust": {"rust"},
    "linux": {"linux", "unix", "bash", "shell"},
    "ros": {"ros", "ros2", "robot operating system"},
    "tailwind css": {"tailwind", "tailwindcss", "tailwind css"},
    "html": {"html", "html5"},
    "css": {"css", "css3"},
    "pandas": {"pandas"},
    "numpy": {"numpy"},
    "spark": {"spark", "pyspark", "apache spark"},
    "kafka": {"kafka", "apache kafka"},
    "terraform": {"terraform", "iac"},
}

# Build reverse lookup: alias -> canonical
_ALIAS_TO_CANONICAL: Dict[str, str] = {}
for canonical, aliases in SKILL_SYNONYMS.items():
    _ALIAS_TO_CANONICAL[canonical] = canonical
    for alias in aliases:
        _ALIAS_TO_CANONICAL[alias] = canonical

STOPWORDS: Set[str] = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for", "of",
    "with", "by", "from", "as", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could", "should",
    "may", "might", "must", "can", "this", "that", "these", "those", "we", "you",
    "our", "your", "they", "their", "it", "its", "about", "into", "over", "after",
    "under", "between", "through", "during", "before", "above", "below", "up",
    "down", "out", "off", "all", "each", "every", "both", "few", "more", "most",
    "other", "some", "such", "no", "nor", "not", "only", "own", "same", "so",
    "than", "too", "very", "just", "also", "well", "using", "used", "use", "work",
    "working", "experience", "ability", "strong", "knowledge", "skills", "skill",
    "team", "role", "position", "company", "candidate", "requirements", "required",
    "preferred", "qualifications", "responsibilities", "including", "related",
    "build", "building", "develop", "developing", "design", "designing", "etc",
}

ACTION_VERBS: Set[str] = {
    "architected", "engineered", "optimized", "spearheaded", "refactored",
    "designed", "deployed", "automated", "streamlined", "integrated",
    "implemented", "developed", "built", "created", "reduced", "improved",
    "increased", "led", "managed", "launched", "scaled", "accelerated",
}

EDUCATION_TERMS: Set[str] = {
    "b.tech", "btech", "b.e", "b.s", "bs", "bachelor", "bachelors",
    "m.tech", "mtech", "m.s", "ms", "master", "masters", "phd", "doctorate",
    "computer science", "software engineering", "information technology",
    "electrical engineering", "robotics", "data science", "artificial intelligence",
    "university", "institute", "college", "cgpa", "cpi", "gpa", "degree",
}


def strip_latex(text: str) -> str:
    """Converts LaTeX markup into clean plain text for accurate keyword/section matching."""
    if not text:
        return ""
    cleaned = text
    # Remove comments
    cleaned = re.sub(r"(?<!\\)%.*", " ", cleaned)
    # Replace \href{url}{label} with label
    cleaned = re.sub(r"\\href\{[^}]*\}\{([^}]*)\}", r" \1 ", cleaned)
    # Remove common formatting commands while keeping inner text
    cleaned = re.sub(r"\\(?:textbf|textit|emph|underline|small|large|Huge|scshape|section|resumeSubheading|resumeProjectHeading|resumeItem|resumeSubItem)\b", " ", cleaned)
    # Remove remaining LaTeX commands
    cleaned = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?", " ", cleaned)
    # Unescape LaTeX special characters
    for esc, char in [(r"\&", "&"), (r"\%", "%"), (r"\$", "$"), (r"\#", "#"), (r"\_", "_")]:
        cleaned = cleaned.replace(esc, char)
    cleaned = re.sub(r"[{}]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def normalize_text(text: str) -> str:
    """Strips LaTeX if present, lowercases, and normalizes whitespace."""
    plain = strip_latex(text) if ("\\documentclass" in text or "\\section" in text or "\\resume" in text) else text
    return re.sub(r"\s+", " ", plain.lower()).strip()


def _contains_term(normalized_text: str, term: str) -> bool:
    """Checks for a whole-word/phrase match in normalized text."""
    t = term.lower().strip()
    if not t:
        return False
    # Handle symbols like c++, c#, node.js, next.js
    escaped = re.escape(t)
    pattern = rf"(?<![a-z0-9]){escaped}(?![a-z0-9])"
    return re.search(pattern, normalized_text) is not None


def _match_with_synonyms(normalized_resume: str, term: str) -> str:
    """Returns 'exact', 'semantic', or 'none'."""
    t = term.lower().strip()
    if not t:
        return "none"
    if _contains_term(normalized_resume, t):
        return "exact"
    canonical = _ALIAS_TO_CANONICAL.get(t)
    if canonical:
        aliases = SKILL_SYNONYMS.get(canonical, set()) | {canonical}
        for alias in aliases:
            if alias != t and _contains_term(normalized_resume, alias):
                return "semantic"
    return "none"


def extract_jd_keywords(jd_text: str, parsed_jd: dict) -> List[str]:
    """Extracts deduplicated technical/domain keywords from JD text and parsed JD."""
    seen: Set[str] = set()
    keywords: List[str] = []

    def add_kw(raw: str):
        k = raw.strip().lower()
        canonical = _ALIAS_TO_CANONICAL.get(k, k)
        if not k or len(k) < 2 or k in STOPWORDS or canonical in seen:
            return
        seen.add(canonical)
        keywords.append(raw.strip())

    for skill in parsed_jd.get("skills", []) or []:
        if isinstance(skill, str):
            add_kw(skill)

    norm_jd = normalize_text(jd_text or "")
    # Match known multi-word & single-word technical terms first
    for canonical, aliases in SKILL_SYNONYMS.items():
        if canonical in seen:
            continue
        if _contains_term(norm_jd, canonical) or any(_contains_term(norm_jd, a) for a in aliases):
            add_kw(canonical)

    # Also extract capitalized/technical tokens from raw JD text (e.g. FastAPI, LangChain, Redis)
    raw_tokens = re.findall(r"\b[A-Za-z][A-Za-z0-9+#./-]{1,24}\b", jd_text or "")
    for tok in raw_tokens:
        low = tok.lower().strip(".,;:/-")
        if len(low) < 3 or low in STOPWORDS:
            continue
        # Prioritize tokens that look technical (mixed case, digits, symbols, or >= 5 chars)
        if any(c.isupper() for c in tok[1:]) or any(c in tok for c in "+#./") or low in _ALIAS_TO_CANONICAL:
            add_kw(tok.strip(".,;:/-"))

    return keywords[:35]


def parse_jd_deterministically(jd_text: str) -> dict:
    """Deterministic fallback JD parser when LLMs are unavailable."""
    lines = [ln.strip() for ln in (jd_text or "").splitlines() if ln.strip()]
    company = "Company"
    role = "Software Engineer"
    location = "Remote"
    job_type = "Full-time"
    exp_years = 0

    for ln in lines[:10]:
        low = ln.lower()
        if low.startswith("company:"):
            company = ln.split(":", 1)[1].strip() or company
        elif low.startswith("title:") or low.startswith("role:"):
            role = ln.split(":", 1)[1].strip() or role
        elif low.startswith("location:"):
            location = ln.split(":", 1)[1].strip() or location

    norm = normalize_text(jd_text)
    if "intern" in norm or "co-op" in norm:
        job_type = "Internship"

    exp_match = re.search(r"(\d+)\s*\+?\s*years?", norm)
    if exp_match:
        try:
            exp_years = int(exp_match.group(1))
        except ValueError:
            exp_years = 0

    skills: List[str] = []
    seen: Set[str] = set()
    for canonical, aliases in SKILL_SYNONYMS.items():
        if canonical in seen:
            continue
        if _contains_term(norm, canonical) or any(_contains_term(norm, a) for a in aliases):
            seen.add(canonical)
            skills.append(canonical.title() if len(canonical) > 3 else canonical.upper())

    return {
        "company": company,
        "role": role,
        "skills": skills[:15],
        "location": location,
        "type": job_type,
        "experience_years": exp_years,
    }


def _identify_weak_sections(resume_text: str, norm_resume: str) -> List[str]:
    weak: List[str] = []
    if not re.search(r"(?:\\section\{experience\}|\bexperience\b)", norm_resume):
        weak.append("Experience")
    if not re.search(r"(?:\\section\{projects\}|\bprojects\b)", norm_resume):
        weak.append("Projects")
    if not re.search(r"(?:\\section\{technical skills\}|\bskills\b)", norm_resume):
        weak.append("Technical Skills")
    if not re.search(r"(?:\\section\{education\}|\beducation\b)", norm_resume):
        weak.append("Education")

    # Check bullet quantification (metrics like %, ms, x, +, numbers)
    metrics_count = len(re.findall(r"\b\d+(?:\.\d+)?\s*(?:%|ms|s|x|\+|k|m|users|requests)\b", norm_resume))
    if metrics_count < 2 and "Projects" not in weak:
        weak.append("Projects (needs more measurable impact metrics)")

    verb_hits = sum(1 for v in ACTION_VERBS if _contains_term(norm_resume, v))
    if verb_hits < 3:
        weak.append("Action Verbs / Bullet Impact")

    return weak


def score_resume_against_jd(
    resume_text: str,
    parsed_jd: dict,
    jd_text: str = ""
) -> Dict:
    """
    Deterministic, explainable ATS scorer (0-100) with zero LLM dependency.
    Weights:
      - Keyword matching: 40%
      - Skills matching: 30%
      - Experience relevance: 20%
      - Education matching: 10%
    """
    norm_resume = normalize_text(resume_text or "")
    combined_jd_text = jd_text or " ".join([
        str(parsed_jd.get("role", "")),
        str(parsed_jd.get("company", "")),
        " ".join(parsed_jd.get("skills", []) or []),
    ])

    # 1. Keyword Matching (40%)
    jd_keywords = extract_jd_keywords(combined_jd_text, parsed_jd)
    matched_keywords: List[str] = []
    semantic_matched_keywords: List[str] = []
    missing_keywords: List[str] = []

    kw_points = 0.0
    for kw in jd_keywords:
        match_type = _match_with_synonyms(norm_resume, kw)
        if match_type == "exact":
            matched_keywords.append(kw)
            kw_points += 1.0
        elif match_type == "semantic":
            semantic_matched_keywords.append(kw)
            kw_points += 0.85
        else:
            missing_keywords.append(kw)

    kw_ratio = (kw_points / len(jd_keywords)) if jd_keywords else 0.75
    keyword_score = round(min(40.0, kw_ratio * 40.0), 1)

    # 2. Skills Matching (30%)
    raw_skills = [s for s in (parsed_jd.get("skills", []) or []) if isinstance(s, str) and s.strip()]
    # Deduplicate skills by canonical key
    dedup_skills: List[str] = []
    seen_skills: Set[str] = set()
    for s in raw_skills:
        canon = _ALIAS_TO_CANONICAL.get(s.lower().strip(), s.lower().strip())
        if canon not in seen_skills:
            seen_skills.add(canon)
            dedup_skills.append(s.strip())

    matched_skills: List[str] = []
    missing_skills: List[str] = []
    skill_points = 0.0
    for sk in dedup_skills:
        match_type = _match_with_synonyms(norm_resume, sk)
        if match_type == "exact":
            matched_skills.append(sk)
            skill_points += 1.0
        elif match_type == "semantic":
            matched_skills.append(f"{sk} (related)")
            skill_points += 0.85
        else:
            missing_skills.append(sk)

    skill_ratio = (skill_points / len(dedup_skills)) if dedup_skills else kw_ratio
    skills_score = round(min(30.0, skill_ratio * 30.0), 1)

    # 3. Experience Relevance (20%)
    exp_score = 0.0
    # Role title word overlap (up to 6 pts)
    role_words = [
        w for w in re.findall(r"[a-z0-9]+", str(parsed_jd.get("role", "")).lower())
        if w not in STOPWORDS and len(w) > 2
    ]
    if role_words:
        role_hits = sum(1 for w in set(role_words) if _contains_term(norm_resume, w))
        exp_score += 6.0 * (role_hits / len(set(role_words)))
    else:
        exp_score += 4.0

    # Presence of projects/experience sections (up to 6 pts)
    if "projects" in norm_resume:
        exp_score += 3.5
    if "experience" in norm_resume:
        exp_score += 2.5

    # Action verbs & quantified impact (up to 8 pts)
    verb_hits = sum(1 for v in ACTION_VERBS if _contains_term(norm_resume, v))
    metrics_hits = len(re.findall(r"\b\d+(?:\.\d+)?\s*(?:%|ms|s|x|\+|k|m|users|requests)\b", norm_resume))
    exp_score += min(4.0, verb_hits * 0.8)
    exp_score += min(4.0, metrics_hits * 1.0)
    experience_score = round(min(20.0, exp_score), 1)

    # 4. Education Matching (10%)
    edu_hits = sum(1 for term in EDUCATION_TERMS if _contains_term(norm_resume, term))
    if edu_hits >= 3:
        education_score = 10.0
    elif edu_hits == 2:
        education_score = 8.0
    elif edu_hits == 1:
        education_score = 6.0
    else:
        education_score = 3.0

    total_score = round(min(100.0, keyword_score + skills_score + experience_score + education_score), 1)
    weak_sections = _identify_weak_sections(resume_text or "", norm_resume)

    improvements: List[str] = []
    if missing_skills:
        improvements.append(
            f"Integrate factual experience with missing JD skills if present in your background: {', '.join(missing_skills[:5])}"
        )
    elif missing_keywords:
        improvements.append(
            f"Align terminology with missing JD keywords where truthful: {', '.join(missing_keywords[:5])}"
        )
    if weak_sections:
        improvements.append(f"Strengthen sections: {', '.join(weak_sections[:3])}")
    if not improvements:
        improvements.append("Tighten bullet phrasing to mirror target JD terminology.")

    return {
        "total_score": total_score,
        "max_score": 100,
        "components": {
            "keyword_matching": {"score": keyword_score, "max": 40},
            "skills_matching": {"score": skills_score, "max": 30},
            "experience_relevance": {"score": experience_score, "max": 20},
            "education_matching": {"score": education_score, "max": 10},
        },
        "matched_keywords": matched_keywords,
        "semantic_matched_keywords": semantic_matched_keywords,
        "missing_keywords": missing_keywords,
        "matched_skills": matched_skills,
        "missing_skills": missing_skills,
        "weak_sections": weak_sections,
        "improvements": improvements,
    }
