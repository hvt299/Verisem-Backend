import asyncio
from typing import Dict, Any, Tuple
from fastapi import UploadFile

from app.services.nlp_engine import extract_text, analyze_cv_text, score_cv, remove_flagged_text
from app.services.vector_engine import compress_cv_data, get_cv_embeddings, get_top_contributing_sentences
from app.services.document_forensics import detect_hidden_text

class AIScoringService:
    
    @staticmethod
    async def process_uploaded_cv(file: UploadFile, content: bytes, filename: str) -> Tuple[str, Dict[str, Any], Any, list]:
        raw_text = await extract_text(file, content)
        
        def run_fraud_check():
            if filename.lower().endswith((".pdf", ".docx")):
                return detect_hidden_text(content, filename)
            return None
            
        fraud_result = await asyncio.to_thread(run_fraud_check)
        
        # What forensics flagged (hidden text, prompt injection) adds no skill and is not embedded.
        analysis_text = remove_flagged_text(raw_text, fraud_result)
        cv_data = await analyze_cv_text(analysis_text)
        
        compressed_text = compress_cv_data(analysis_text, cv_data, cv_data.get("skills", []))
        cv_vector = await get_cv_embeddings(compressed_text)
        
        return raw_text, cv_data, fraud_result, cv_vector

    @staticmethod
    def prepare_and_score_cv(cv_record: dict, jd_data: dict, jd_search_text: str) -> Tuple[Dict[str, Any], list]:
        cv_data_for_scoring = build_scoring_input(cv_record, jd_search_text)
        scoring_result = score_cv(cv_data_for_scoring, jd_data)
        return scoring_result, cv_data_for_scoring["top_sentences"]


def _skill_names(raw_skills) -> list:
    names = []
    for sk in raw_skills or []:
        if isinstance(sk, dict):
            name = sk.get("name") or sk.get("skill") or sk.get("title")
            if name:
                names.append(name.strip())
        elif isinstance(sk, str) and sk.strip():
            names.append(sk.strip())
    return names


def build_scoring_input(cv_doc: dict, jd_search_text: str = "") -> Dict[str, Any]:
    """Single source of truth for the score_cv() input built from a stored CV document.
    Used by apply, self-score, rescore and talent discovery (COR-04)."""
    raw_text = cv_doc.get("raw_text", "")
    info = cv_doc.get("candidate_info") or {}
    return {
        "raw_text": raw_text,
        "word_count": len((raw_text or "").split()),
        "skills": _skill_names(cv_doc.get("extracted_skills", [])),
        "years_of_experience": info.get("years_of_experience", 0),
        "skill_experience": info.get("skill_experience", {}),
        "education_level": info.get("education_level", "Không đề cập"),
        "job_hops": info.get("job_hops", 1),
        "gap_months": info.get("gap_months", 0),
        "languages": info.get("languages") or [],
        "certifications": info.get("certifications") or [],
        "cv_vector": cv_doc.get("cv_vector_ref", []),
        "fraud_analysis": info.get("fraud_analysis", {}),
        "top_sentences": get_top_contributing_sentences(raw_text, jd_search_text),
    }