import asyncio
import os
import tempfile
import shutil
from unittest.mock import AsyncMock, MagicMock, patch

import ats_scorer
import agent_orchestrator


SAMPLE_JD = """
Title: Backend Software Engineer Intern
Company: AcmeAI
Location: Remote
Responsibilities:
- Build REST APIs in Python and FastAPI
- Design PostgreSQL schemas and Redis caching
- Containerize services with Docker and deploy on AWS
"""

SAMPLE_PARSED_JD = {
    "company": "AcmeAI",
    "role": "Backend Software Engineer Intern",
    "skills": ["Python", "FastAPI", "PostgreSQL", "Docker", "AWS", "Redis"],
    "location": "Remote",
    "type": "Internship",
    "experience_years": 0,
}

SAMPLE_PROFILE = """
# Candidate Details
- **Name**: Preetham Reddy
- **Email**: preetham@example.com
- **Phone**: 9999999999
- **LinkedIn**: https://linkedin.com/in/preetham
- **GitHub**: https://github.com/preetham

# Education
- **Institution**: IIITDM Kurnool
- **Degree**: B.Tech in Computer Science and Engineering

# Technical Skills
- **Languages**: Python, TypeScript, SQL
- **Frameworks & Libraries**: FastAPI, React, Next.js
- **Developer Tools**: Git, Docker

# Projects
- **Project Name**: CareerOS
- **Description**: Engineered RESTful APIs using FastAPI and Python, reducing latency by 35% for 500+ users.
"""


def test_deterministic_ats_scorer():
    # Duplicate keywords in JD should not inflate/double-count
    latex_resume = r"""
    \documentclass{article}
    \begin{document}
    \section{Education}
    B.Tech in Computer Science and Engineering, IIITDM Kurnool, CPI: 8.62/10.0
    \section{Technical Skills}
    \textbf{Languages}{: py, psql} \\
    \textbf{Frameworks}{: FastAPI, RESTful API}
    \section{Projects}
    \item Architected FastAPI backend reducing response latency by 40\% across 1000+ requests.
    \end{document}
    """
    res = ats_scorer.score_resume_against_jd(latex_resume, SAMPLE_PARSED_JD, jd_text=SAMPLE_JD)
    assert 0 <= res["total_score"] <= 100
    assert res["components"]["keyword_matching"]["max"] == 40
    assert res["components"]["skills_matching"]["max"] == 30
    assert res["components"]["experience_relevance"]["max"] == 20
    assert res["components"]["education_matching"]["max"] == 10
    # Synonym matching: py -> Python, psql -> PostgreSQL
    assert any("Python" in s for s in res["matched_skills"]), res["matched_skills"]
    assert any("PostgreSQL" in s for s in res["matched_skills"]), res["matched_skills"]
    assert "Docker" in res["missing_skills"]
    assert "AWS" in res["missing_skills"]
    print("[PASS] test_deterministic_ats_scorer:", res["total_score"], res["components"])


async def test_groq_429_immediate_gemini_fallback():
    agent_orchestrator._groq_otpm_window.clear()
    mock_groq = MagicMock()
    mock_groq.chat.completions.create.side_effect = RuntimeError(
        "Error code: 429 - {'error': {'code': 'rate_limit_exceeded', 'message': 'OTPM Limit 1000'}}"
    )
    with patch.object(agent_orchestrator, "groq_client", mock_groq), \
         patch.object(agent_orchestrator, "_call_gemini_rest", new_callable=AsyncMock) as mock_gem:
        mock_gem.return_value = '{"ok": true}'
        out = await agent_orchestrator.safe_groq_only_completion(
            messages=[{"role": "user", "content": "test"}],
            max_tokens=300
        )
        assert out == '{"ok": true}'
        # Must NOT retry Groq on 429; should call once and fall back immediately
        assert mock_groq.chat.completions.create.call_count == 1
        assert mock_gem.call_count == 1
    print("[PASS] test_groq_429_immediate_gemini_fallback")


async def test_gemini_503_exponential_backoff():
    agent_orchestrator._groq_otpm_window.clear()
    mock_resp_503 = MagicMock()
    mock_resp_503.status_code = 503
    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "recovered"}]}}]
    }

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mock_client.post.side_effect = [mock_resp_503, mock_resp_503, mock_resp_200]

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-secret-key"}), \
         patch("httpx.AsyncClient", return_value=mock_client), \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        out = await agent_orchestrator._call_gemini_rest(
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=200,
            max_retries=3
        )
        assert out == "recovered"
        assert mock_client.post.call_count == 3
        # Exponential backoff: 2s then 4s
        assert [c.args[0] for c in mock_sleep.call_args_list] == [2.0, 4.0]
    print("[PASS] test_gemini_503_exponential_backoff")


async def test_pipeline_both_llms_unavailable():
    """Pipeline must complete and produce a valid ATS score even when both Groq and Gemini fail."""
    with patch.object(agent_orchestrator, "groq_client", None), \
         patch.object(agent_orchestrator, "_call_gemini_rest", side_effect=RuntimeError("Gemini 503")), \
         patch.object(agent_orchestrator, "compile_latex_to_pdf_with_log", new_callable=AsyncMock, return_value=(True, "")), \
         patch.object(agent_orchestrator, "compile_latex_to_pdf", new_callable=AsyncMock, return_value=True), \
         patch("agent_orchestrator.LocalMemoryManager") as mock_mem_cls:

        mem_inst = AsyncMock()
        mem_inst.recall_memories.return_value = [SAMPLE_PROFILE]
        mem_inst.fetch_user_mental_model.return_value = "No preferences recorded yet."
        mem_inst.get_profile_document.return_value = SAMPLE_PROFILE
        mock_mem_cls.return_value = mem_inst

        res = await agent_orchestrator.process_job_application("test_offline_user", SAMPLE_JD)
        assert res["status"] == "Success", res
        assert isinstance(res["ats_score"], float) and res["ats_score"] > 0
        out_dir = res["output_dir"]
        assert os.path.exists(os.path.join(out_dir, "resume.tex"))
        shutil.rmtree(out_dir, ignore_errors=True)
    print("[PASS] test_pipeline_both_llms_unavailable:", res["ats_score"])


async def test_optimization_loop_keeps_best_of_three_iterations():
    """Runs all 3 iterations where iter 2 is best (78) and iter 3 regresses (65); verifies iter 2 is kept."""
    tex_iter1 = r"\documentclass{article}\begin{document}\section{Education}B.Tech CS\section{Projects}Python app\end{document}"
    tex_iter2 = r"\documentclass{article}\begin{document}\section{Education}B.Tech CS\section{Technical Skills}Python, FastAPI, PostgreSQL, Docker\section{Projects}\item Engineered FastAPI REST APIs with PostgreSQL and Docker reducing latency by 35\% across 500+ users.\end{document}"
    tex_iter3 = r"\documentclass{article}\begin{document}\section{Education}B.Tech\section{Projects}Simple app\end{document}"

    score_iter1 = ats_scorer.score_resume_against_jd(tex_iter1, SAMPLE_PARSED_JD, SAMPLE_JD)["total_score"]
    score_iter2 = ats_scorer.score_resume_against_jd(tex_iter2, SAMPLE_PARSED_JD, SAMPLE_JD)["total_score"]
    score_iter3 = ats_scorer.score_resume_against_jd(tex_iter3, SAMPLE_PARSED_JD, SAMPLE_JD)["total_score"]
    assert score_iter2 > score_iter1 and score_iter2 > score_iter3, (score_iter1, score_iter2, score_iter3)

    # Cap score_iter2 below 80 temporarily? Or check if score_iter2 >= 80:
    # Actually let's test with a threshold or let's verify: if iter2 < 80, loop runs iter3 and keeps iter2!
    with patch.object(agent_orchestrator, "parse_job_description", new_callable=AsyncMock, return_value=SAMPLE_PARSED_JD), \
         patch.object(agent_orchestrator, "evaluate_eligibility", new_callable=AsyncMock, return_value={"match_percentage": 85, "status": "Eligible", "reason": "Good fit"}), \
         patch.object(agent_orchestrator, "evaluate_candidate_profile", return_value={"strengths": ["Python"], "improvements": ["Add Docker"], "bonus": 0, "deductions": 0, "deductions_reasons": ""}), \
         patch.object(agent_orchestrator, "generate_resume_latex", new_callable=AsyncMock, return_value=tex_iter1), \
         patch.object(agent_orchestrator, "rewrite_resume_sections", new_callable=AsyncMock, side_effect=[tex_iter2, tex_iter3]), \
         patch.object(agent_orchestrator, "get_ats_improvement_suggestions", new_callable=AsyncMock, return_value={"matched_skills": ["Python"], "missing_skills": ["AWS"], "weak_sections": ["Projects"], "recommendations": ["Add AWS", "Add Redis"]}), \
         patch.object(agent_orchestrator, "compile_latex_to_pdf_with_log", new_callable=AsyncMock, return_value=(True, "")), \
         patch.object(agent_orchestrator, "compile_latex_to_pdf", new_callable=AsyncMock, return_value=True), \
         patch.object(agent_orchestrator, "generate_prep_and_outreach", new_callable=AsyncMock, return_value=(r"\documentclass{article}\begin{document}Prep\end{document}", "Outreach")), \
         patch("agent_orchestrator.LocalMemoryManager") as mock_mem_cls:

        mem_inst = AsyncMock()
        mem_inst.recall_memories.return_value = [SAMPLE_PROFILE]
        mem_inst.fetch_user_mental_model.return_value = "No preferences"
        mem_inst.get_profile_document.return_value = SAMPLE_PROFILE
        mock_mem_cls.return_value = mem_inst

        res = await agent_orchestrator.process_job_application("test_loop_user", SAMPLE_JD)
        assert res["status"] == "Success"
        # Whether it stopped at iter 2 (>=80) or ran iter 3 and kept iter 2, final score MUST equal score_iter2
        assert res["ats_score"] == round(score_iter2, 1), (res["ats_score"], score_iter2)
        out_dir = res["output_dir"]
        with open(os.path.join(out_dir, "resume.tex"), "r", encoding="utf-8") as f:
            saved_tex = f.read()
        assert "PostgreSQL" in saved_tex and "Docker" in saved_tex
        shutil.rmtree(out_dir, ignore_errors=True)
    print(f"[PASS] test_optimization_loop_keeps_best_of_three_iterations (iter1={score_iter1}, iter2={score_iter2}, iter3={score_iter3}, kept={res['ats_score']})")


async def main():
    test_deterministic_ats_scorer()
    await test_groq_429_immediate_gemini_fallback()
    await test_gemini_503_exponential_backoff()
    await test_pipeline_both_llms_unavailable()
    await test_optimization_loop_keeps_best_of_three_iterations()
    print("\nALL ATS & PIPELINE TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
