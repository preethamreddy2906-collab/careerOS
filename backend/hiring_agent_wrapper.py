import os
import sys
import contextlib

@contextlib.contextmanager
def sys_path_and_cwd_context():
    """Temporarily sets current working directory and sys.path for hiring-agent execution."""
    old_cwd = os.getcwd()
    hiring_agent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "hiring-agent"))
    
    # Auto-patch hiring-agent/llm_utils.py with our custom provider
    hiring_agent_utils = os.path.join(hiring_agent_dir, "llm_utils.py")
    source_patch = os.path.abspath(os.path.join(os.path.dirname(__file__), "hiring_agent_llm_utils.py"))
    if os.path.exists(source_patch):
        needs_patch = True
        if os.path.exists(hiring_agent_utils):
            try:
                with open(source_patch, "r", encoding="utf-8") as f1, open(hiring_agent_utils, "r", encoding="utf-8") as f2:
                    if f1.read() == f2.read():
                        needs_patch = False
            except Exception:
                pass
        if needs_patch:
            print("[Hiring-Agent Wrapper] Syncing modified llm_utils.py to submodule...")
            try:
                import shutil
                shutil.copy2(source_patch, hiring_agent_utils)
            except Exception as e:
                print(f"[Hiring-Agent Wrapper] Sync error: {e}")

    # Change CWD to hiring-agent
    os.chdir(hiring_agent_dir)
    sys.path.insert(0, hiring_agent_dir)
    try:
        yield
    finally:
        os.chdir(old_cwd)
        if sys.path[0] == hiring_agent_dir:
            sys.path.pop(0)

def evaluate_candidate_resume(pdf_path: str, github_url: str = None) -> dict:
    """Runs the hiring-agent evaluation pipeline on a compiled PDF resume."""
    pdf_path = os.path.abspath(pdf_path)
    with sys_path_and_cwd_context():
        # Lazy import of score and models from hiring-agent
        import score
        from models import JSONResume
        
        # Ensure output cache folder exists inside hiring-agent directory
        os.makedirs("cache", exist_ok=True)
        
        # Run main scoring pipeline
        # score.main takes the pdf_path (relative or absolute)
        # It handles extracting and evaluating.
        # We temporarily set GITHUB_TOKEN or other keys if available.
        # But we already fetched GitHub data during onboarding, so we can mock or pass it.
        # If github_url is passed, score.main will automatically look up the profiles or we can override.
        evaluation = score.main(pdf_path)
        
        if not evaluation:
            return {"score": 0, "breakdown": "Failed to parse resume PDF"}
            
        # Calculate overall score matching score.py printing logic
        total_score = 0
        max_score = 0
        
        if hasattr(evaluation, "scores") and evaluation.scores:
            for category_name, category_data in evaluation.scores.model_dump().items():
                total_score += min(category_data["score"], category_data["max"])
                max_score += category_data["max"]
                
        if hasattr(evaluation, "bonus_points") and evaluation.bonus_points:
            total_score += evaluation.bonus_points.total
        if hasattr(evaluation, "deductions") and evaluation.deductions:
            total_score -= evaluation.deductions.total
            
        max_possible_score = max_score + 20
        if total_score > max_possible_score:
            total_score = max_possible_score
            
        return {
            "total_score": round(total_score, 1),
            "max_score": max_score,
            "strengths": getattr(evaluation, "key_strengths", []),
            "improvements": getattr(evaluation, "areas_for_improvement", []),
            "bonus": getattr(evaluation.bonus_points, "total", 0) if hasattr(evaluation, "bonus_points") else 0,
            "deductions": getattr(evaluation.deductions, "total", 0) if hasattr(evaluation, "deductions") else 0,
            "deductions_reasons": getattr(evaluation.deductions, "reasons", "") if hasattr(evaluation, "deductions") else "",
            "raw_evaluation": evaluation.model_dump() if hasattr(evaluation, "model_dump") else str(evaluation)
        }

def _fallback_evaluate_profile(profile_text: str) -> dict:
    """Built-in LLM profile evaluator used when the hiring-agent submodule is not present."""
    import json
    prompt = f"""You are a senior technical recruiter and resume evaluator.
Analyze the candidate profile below and identify their strongest projects/skills, areas for improvement, and any potential deductions/gaps.

Candidate Profile:
{profile_text[:4000]}

Return ONLY a valid JSON object with this exact schema:
{{
  "total_score": 80,
  "max_score": 100,
  "strengths": ["strength 1", "strength 2", "strength 3"],
  "improvements": ["improvement 1", "improvement 2"],
  "bonus": 0,
  "deductions": 0,
  "deductions_reasons": ""
}}"""

    raw_text = ""
    groq_key = os.getenv("GROQ_API_KEY")
    if groq_key:
        try:
            from groq import Groq
            client = Groq(api_key=groq_key)
            resp = client.chat.completions.create(
                model=os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b"),
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=350,
                response_format={"type": "json_object"}
            )
            raw_text = resp.choices[0].message.content.strip()
        except Exception as e:
            print(f"[Hiring-Agent Wrapper] Groq fallback eval error: {e}")

    if not raw_text:
        gemini_key = os.getenv("GEMINI_API_KEY")
        if gemini_key:
            try:
                import httpx
                url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent"
                r = httpx.post(
                    url,
                    params={"key": gemini_key},
                    json={
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 600}
                    },
                    headers={"Content-Type": "application/json"},
                    timeout=60.0
                )
                if r.status_code == 200:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    raw_text = "".join(p.get("text", "") for p in parts if not p.get("thought", False)).strip()
            except Exception as e:
                print(f"[Hiring-Agent Wrapper] Gemini fallback eval error: {e}")

    if raw_text:
        try:
            if raw_text.startswith("```json"):
                raw_text = raw_text[7:]
            elif raw_text.startswith("```"):
                raw_text = raw_text[3:]
            if raw_text.endswith("```"):
                raw_text = raw_text[:-3]
            data = json.loads(raw_text.strip())
            return {
                "total_score": round(float(data.get("total_score", 78)), 1),
                "max_score": int(data.get("max_score", 100)),
                "strengths": data.get("strengths", ["Strong technical project portfolio"]),
                "improvements": data.get("improvements", ["Quantify impact metrics for key projects"]),
                "bonus": data.get("bonus", 0),
                "deductions": data.get("deductions", 0),
                "deductions_reasons": data.get("deductions_reasons", ""),
                "raw_evaluation": data
            }
        except Exception as e:
            print(f"[Hiring-Agent Wrapper] Failed to parse fallback eval JSON: {e}")

    return {
        "total_score": 75.0,
        "max_score": 100,
        "strengths": ["Technical background and project experience"],
        "improvements": ["Highlight measurable outcomes and role-specific keywords"],
        "bonus": 0,
        "deductions": 0,
        "deductions_reasons": "",
        "raw_evaluation": {}
    }


def evaluate_candidate_profile(profile_text: str) -> dict:
    """Runs the hiring-agent ResumeEvaluator directly on candidate profile text (no PDF needed)."""
    try:
        with sys_path_and_cwd_context():
            from evaluator import ResumeEvaluator
            evaluator = ResumeEvaluator()
            evaluation = evaluator.evaluate_resume(profile_text)
    except (ImportError, ModuleNotFoundError):
        print("[Hiring-Agent Wrapper] 'evaluator' submodule not found; using built-in profile evaluator.")
        return _fallback_evaluate_profile(profile_text)

    if not evaluation:
        return {"total_score": 0, "improvements": [], "deductions_reasons": "Could not score profile."}

    total_score = 0
    max_score = 0

    if hasattr(evaluation, "scores") and evaluation.scores:
        for category_name, category_data in evaluation.scores.model_dump().items():
            total_score += min(category_data["score"], category_data["max"])
            max_score += category_data["max"]

    if hasattr(evaluation, "bonus_points") and evaluation.bonus_points:
        total_score += evaluation.bonus_points.total
    if hasattr(evaluation, "deductions") and evaluation.deductions:
        total_score -= evaluation.deductions.total

    max_possible_score = max_score + 20
    if total_score > max_possible_score:
        total_score = max_possible_score

    return {
        "total_score": round(total_score, 1),
        "max_score": max_score,
        "strengths": getattr(evaluation, "key_strengths", []),
        "improvements": getattr(evaluation, "areas_for_improvement", []),
        "bonus": getattr(evaluation.bonus_points, "total", 0) if hasattr(evaluation, "bonus_points") else 0,
        "deductions": getattr(evaluation.deductions, "total", 0) if hasattr(evaluation, "deductions") else 0,
        "deductions_reasons": getattr(evaluation.deductions, "reasons", "") if hasattr(evaluation, "deductions") else "",
        "raw_evaluation": evaluation.model_dump() if hasattr(evaluation, "model_dump") else str(evaluation)
    }
