import io
import re
from typing import Dict, List, Optional, Tuple
import logging
from datetime import datetime
import math
import unicodedata

import pdfplumber
import docx
from app.services.docx_utils import docx_plain_text

from fastapi import UploadFile, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.services.vector_engine import calculate_dense_score, calculate_sparse_score
from app.services.llm_service import extract_cv_metrics_with_llm
from app.services.career_timeline import compute_career_metrics
from app.services.pii_redaction import remove_contact_details

from app.repositories.skill_repository import SkillRepository
from app.database.config import get_db, db_instance, Collections
import json

# ==========================================================
# CẤU HÌNH ĐỘNG HỆ THỐNG (MEMORY CACHE)
# ==========================================
GLOBAL_SYSTEM_SETTINGS = {
    "industry_weights": {},
    "action_costs": {},
    "payment_config": {}
}

DEFAULT_SYSTEM_SETTINGS = {
    "industry_weights": {
        "it": (0.50, 0.20, 0.25, 0.05, 0.35),
        "electronics_telecom": (0.45, 0.20, 0.20, 0.15, 0.40),
        "manufacturing": (0.40, 0.20, 0.30, 0.10, 0.45),
        "construction": (0.40, 0.15, 0.30, 0.15, 0.45),
        "energy_agriculture": (0.40, 0.15, 0.25, 0.20, 0.50),
        "sales": (0.30, 0.35, 0.25, 0.10, 0.75),
        "marketing": (0.35, 0.35, 0.20, 0.10, 0.70),
        "customer_service": (0.25, 0.40, 0.25, 0.10, 0.75),
        "retail_lifestyle": (0.25, 0.30, 0.35, 0.10, 0.65),
        "logistics": (0.35, 0.20, 0.30, 0.15, 0.60),
        "hr_admin_legal": (0.35, 0.30, 0.20, 0.15, 0.65),
        "finance": (0.35, 0.20, 0.25, 0.20, 0.45),
        "accounting": (0.40, 0.15, 0.25, 0.20, 0.40),
        "healthcare": (0.35, 0.10, 0.25, 0.30, 0.30),
        "education": (0.30, 0.20, 0.20, 0.30, 0.60),
        "law": (0.30, 0.25, 0.20, 0.25, 0.40),
        "labor": (0.30, 0.10, 0.50, 0.10, 0.50),
        "driver": (0.40, 0.05, 0.45, 0.10, 0.50),
        "design": (0.45, 0.25, 0.20, 0.10, 0.60),
        "consulting": (0.35, 0.30, 0.25, 0.10, 0.55),
        "hospitality": (0.25, 0.35, 0.30, 0.10, 0.70),
        "media_publishing": (0.35, 0.35, 0.20, 0.10, 0.70),
        "realestate": (0.30, 0.35, 0.25, 0.10, 0.75),
        "translation": (0.35, 0.25, 0.20, 0.20, 0.55),
        "other": (0.40, 0.30, 0.20, 0.10, 0.50),
        "default": (0.40, 0.30, 0.20, 0.10, 0.50)
    },
    "action_costs": {
        "REVERSE_MATCHING": 5,            # Săn ứng viên (Giảm giá để dễ Upsell)
        "AI_INTERVIEW_GEN": 2,            # Sinh câu hỏi phỏng vấn
        "HR_PARSE_CV": 0,                 # Upload CV (Chỉ trừ quota)
        "HR_MAP_CV_AI_SCORE": 0,          # Chấm điểm 1 CV (Chỉ trừ quota)
        "HR_MAP_BATCH_CV_AI_SCORE": 0,    # Chấm điểm loạt CV (Chỉ trừ quota)
        "APPLICANT_SELF_SCORE": 0,        # Ứng viên tự chấm (Giới hạn bằng quota 3 lần/ngày)
        "APPLICANT_AI_CV_REVIEW": 1       # Tính năng AI Gợi ý/Sửa lỗi CV
    },
    "payment_config": {
        "bank_id": "MB",
        "account_no": "0123456789",
        "account_name": "CONG TY TNHH VERISEM",
        "template": "compact2"
    }
}

async def refresh_system_settings():
    db = get_db()
    redis = db_instance.redis
    settings = None
    
    if redis:
        try:
            cached = await redis.get("system_settings")
            if cached:
                settings = json.loads(cached)
        except Exception as e:
            logging.error(f"Redis Cache Error: {e}")
    
    if not settings:
        doc = await db[Collections.SYSTEM_SETTINGS].find_one({"setting_type": "global_config"})
        if doc:
            settings = {
                "industry_weights": doc.get("industry_weights", {}),
                "action_costs": doc.get("action_costs", {}),
                "payment_config": doc.get("payment_config", {})
            }
        else:
            logging.warning("WARNING: SYSTEM_SETTINGS trống. Tự động bơm cấu hình mặc định (Auto-Seed)!")
            settings = DEFAULT_SYSTEM_SETTINGS
            await db[Collections.SYSTEM_SETTINGS].insert_one({
                "setting_type": "global_config",
                "industry_weights": settings["industry_weights"],
                "action_costs": settings["action_costs"],
                "payment_config": settings["payment_config"]
            })
            
        if redis:
            await redis.set("system_settings", json.dumps(settings), ex=3600)
                
    GLOBAL_SYSTEM_SETTINGS["industry_weights"] = settings.get("industry_weights", {})
    GLOBAL_SYSTEM_SETTINGS["action_costs"] = settings.get("action_costs", {})
    GLOBAL_SYSTEM_SETTINGS["payment_config"] = settings.get("payment_config", {})
    logging.info("Đã đồng bộ SYSTEM_SETTINGS từ Database/Redis vào Memory.")

INDUSTRY_SKILL_MAP = {}

async def initialize_skill_map():
    global INDUSTRY_SKILL_MAP
    INDUSTRY_SKILL_MAP.clear()

    skills = await SkillRepository.find_many(limit=0)
    INDUSTRY_SKILL_MAP = build_skill_map(skills)
    logger.info(f"AI Engine: Đã tải {len(INDUSTRY_SKILL_MAP['all'])} kỹ năng vào Cache từ MongoDB.")


def build_skill_map(skills) -> Dict[str, Dict[str, List[str]]]:
    """{industry: {canonical: [variants]}} plus "all", from skill documents."""
    merged_map = {}
    for doc in skills:
        ind = doc.get("industry", "other").lower()
        main = doc.get("canonical_name", "").lower()
        aliases = doc.get("aliases", [])
        
        if ind not in merged_map:
            merged_map[ind] = {}
            
        merged_map[ind][main] = list(set([main] + [a.lower() for a in aliases]))
        
    all_skills = {}
    for ind, skill_dict in merged_map.items():
        for main, variants in skill_dict.items():
            if main not in all_skills:
                all_skills[main] = variants
            else:
                all_skills[main] = list(set(all_skills[main]) | set(variants))
                
    merged_map["all"] = all_skills
    return merged_map

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("pdfminer").setLevel(logging.ERROR)

def get_smart_skill_pattern(skill: str) -> str:
    escaped = re.escape(skill)
    if not skill[-1].isalnum():
        return rf"(?:\b|(?<=\s)){escaped}(?=\s|$|[.,;)])"
    if not skill[0].isalnum():
        return rf"(?:^|\s|[.,;(]){escaped}\b"
    return rf"\b{escaped}\b"

async def extract_text(file: UploadFile | str, content: bytes):
    # Accepts an UploadFile or a bare filename. The extension check ignores case (COR-19: "CV.PDF").
    name = (file if isinstance(file, str) else file.filename or "").lower()
    if name.endswith(".pdf"):
        return await run_in_threadpool(extract_text_from_pdf, content)
    elif name.endswith(".docx"):
        return await run_in_threadpool(extract_text_from_docx, content)
    else:
        raise HTTPException(400, "Định dạng file không hỗ trợ (Chỉ nhận PDF/DOCX)")

def extract_text_from_pdf(file_bytes: bytes) -> str:
    text = ""
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for page in pdf.pages:
            t = page.extract_text()
            if t:
                text += t + "\n"
    return text

def extract_text_from_docx(file_bytes: bytes) -> str:
    # Body paragraphs and tables in document order, then headers and footers (COR-20).
    return docx_plain_text(docx.Document(io.BytesIO(file_bytes)))

_skill_index_cache: Tuple = (None, None)


def _skill_index() -> Tuple[Dict[str, set], Dict[str, set]]:
    """variant -> skills that list it, and skill -> industries, from the loaded dictionary."""
    global _skill_index_cache
    if _skill_index_cache[0] is INDUSTRY_SKILL_MAP:
        return _skill_index_cache[1]
    owners, industries = {}, {}
    for ind, skill_map in INDUSTRY_SKILL_MAP.items():
        for main, variants in skill_map.items():
            if ind != "all":
                industries.setdefault(main, set()).add(ind)
            for v in variants:
                owners.setdefault(v, set()).add(main)
    _skill_index_cache = (INDUSTRY_SKILL_MAP, (owners, industries))
    return owners, industries


def _is_ambiguous_alias(variant: str, main: str, owners: Dict[str, set]) -> bool:
    """An alias that is also an everyday word or another skill's name. Found by the audit of the
    stored CVs on 07/12: "model" (pytorch model -> người mẫu), "architect" (AWS Solutions Architect
    -> kiến trúc sư), "assistant" (Research Assistant -> trợ lý), "ats" (a prompt injection ->
    hệ thống quản lý ứng viên), "qc" in a software CV (-> kiểm soát chất lượng in manufacturing),
    "misa" (the accounting software -> misa crm)."""
    if variant == main:
        return False
    if len(variant) <= 3:                     # ai, qc, ats, js
        return True
    if len(owners.get(variant, ())) > 1:      # misa: a skill of its own and an alias of misa crm
        return True
    # one English word for a Vietnamese skill name: model -> người mẫu, architect -> kiến trúc sư
    return " " not in variant and variant.isascii() and not main.isascii()


def _core_industries(skills: set, industries: Dict[str, set]) -> set:
    counts: Dict[str, int] = {}
    for skill in skills:
        for ind in industries.get(skill, ()):
            counts[ind] = counts.get(ind, 0) + 1
    top = max(counts.values(), default=0)
    return {ind for ind, n in counts.items() if n >= max(2, 0.25 * top)}


def extract_skills(text: str, industry: str = "all", check_aliases: bool = True) -> List[str]:
    """Dictionary skills named in the text.

    With check_aliases (the default), contact details are ignored and a skill found only through
    an ambiguous alias (see _is_ambiguous_alias) is kept only when it belongs to an industry of
    the skills found unambiguously, so "model" counts as người mẫu in a fashion CV but not in a
    machine-learning CV."""
    if check_aliases:
        text = remove_contact_details(text)
    text_lower = text.lower()
    found, tentative = set(), set()
    owners, industries = _skill_index()

    target_skill_map = INDUSTRY_SKILL_MAP.get(industry, INDUSTRY_SKILL_MAP.get("all", {}))

    for main, variants in target_skill_map.items():
        only_ambiguous = False
        for v in variants:
            pattern = get_smart_skill_pattern(v)
            if re.search(pattern, text_lower):
                if check_aliases and _is_ambiguous_alias(v, main, owners):
                    only_ambiguous = True
                    continue
                found.add(main)
                break
        else:
            if only_ambiguous:
                tentative.add(main)

    if tentative:
        core = _core_industries(found, industries)
        found |= {s for s in tentative if industries.get(s, set()) & core}
    return sorted(found)


def remove_flagged_text(text: str, fraud_result: Optional[dict]) -> str:
    """The CV text without what forensics flagged (hidden or off-page text, prompt injection,
    keyword stuffing), so that it adds no skill and never reaches the LLM. Each flagged piece
    removes one occurrence: a word hidden in white AND written visibly stays once."""
    for piece in (fraud_result or {}).get("flagged_text") or []:
        tokens = piece.split()
        if not tokens:
            continue
        pattern = r"\s*".join(re.escape(t) for t in tokens)
        text = re.sub(pattern, " ", text, count=1)
    return text

# PDF text extraction sometimes wraps an e-mail address onto the next line
# ("...@gmail.co\nm", "...@gmai\nl.com"). Re-join it only when the part before the
# break is not already a complete address with a common TLD, and the joined result is.
_COMMON_EMAIL_TLDS = {"com", "vn", "net", "org", "edu", "gov", "io", "info", "me", "dev", "ai", "app", "biz", "asia"}
_EMAIL_FULL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}")
_BROKEN_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]*)[ \t]*\r?\n[ \t]*([a-z0-9.-]{1,15})(?=\s|$)")

def _has_common_tld(address: str) -> bool:
    return bool(_EMAIL_FULL_RE.fullmatch(address)) and address.rsplit(".", 1)[-1].lower() in _COMMON_EMAIL_TLDS

def _join_broken_emails(text: str) -> str:
    def fix(m):
        head, tail = m.group(1), m.group(2)
        if _has_common_tld(head) or not _has_common_tld(head + tail):
            return m.group(0)
        return head + tail
    return _BROKEN_EMAIL_RE.sub(fix, text or "")

def extract_basic_info(text: str) -> Dict:
    email = re.search(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b", _join_broken_emails(text))
    phone_match = re.search(r"(?:\+84|0)(?:[ .-]?\d){9,10}", text)
    phone = None
    if phone_match:
        phone = re.sub(r"[ .-]", "", phone_match.group(0))

    return {
        "email": email.group(0) if email else None,
        "phone": phone
    }

def extract_social_links(text: str) -> dict:
    links = {
        "github": None,
        "linkedin": None,
        "portfolio": []
    }

    url_pattern = r'(?:https?:\/\/)?(?:www\.)?[-a-zA-Z0-9@:%._\+~#=]{1,256}\.[a-zA-Z0-9()]{2,6}\b(?:[-a-zA-Z0-9()@:%_\+.~#?&//=]*)'
    matches = re.finditer(url_pattern, text.lower())

    for match in matches:
        url = match.group(0).rstrip('.,;)]')

        if url.endswith(('.js', '.ts', '.php', '.py', '.html', '.css', '.cpp')):
            continue

        if '@' in url and not url.startswith('http'):
            continue
            
        if 'topcv.vn' in url or len(url) < 8:
            continue

        if 'linkedin.com' in url:
            if not links['linkedin']:
                links['linkedin'] = url
        elif 'github.com' in url:
            if not links['github']:
                links['github'] = url
        else:
            if url not in links['portfolio']:
                links['portfolio'].append(url)

    return links

def extract_years_of_experience(text: str) -> Tuple[float, Dict[str, float]]:
    text_lower = text.lower()
    
    pattern1 = r"(\d+(?:\.\d+)?)\s*(?:\+)?\s*(?:năm|years?)\s*(?:kinh nghiệm|kinh nghiem|of experience|experience|exp)"
    pattern2 = r"(?:kinh nghiệm|kinh nghiem|experience|exp).{0,20}?(\d+(?:\.\d+)?)\s*(?:năm|years?)"
    
    yoe_explicit = 0.0
    for pattern in [pattern1, pattern2]:
        matches = re.findall(pattern, text_lower)
        if matches:
            numbers = [float(m) for m in matches]
            yoe_explicit = max(max(numbers), yoe_explicit)

    lines = text_lower.split('\n')
    date_pattern = r"(?:0?[1-9]|1[0-2])?[/.-]?20\d{2}\s*[-–~]?\s*(?:nay|present|hiện tại|(?:0?[1-9]|1[0-2])?[/.-]?20\d{2})"
    
    total_years_inferred = 0.0
    current_year = datetime.now().year
    edu_keywords = ["đại học", "học viện", "cao đẳng", "thạc sĩ", "tiến sĩ", "university", "college", "school", "gpa"]
    
    skill_experience = {} 
    
    for i, line in enumerate(lines):
        matches = re.finditer(date_pattern, line)
        for match in matches:
            is_education = False
            start_check = max(0, i - 2)
            end_check = min(len(lines), i + 3)
            context_text = " ".join(lines[start_check:end_check])
            
            for edu_kw in edu_keywords:
                if edu_kw in context_text:
                    is_education = True
                    break
                    
            if is_education:
                continue
                
            matched_str = match.group(0)
            years = re.findall(r"20\d{2}", matched_str)
            start_year = end_year = 0
            
            if len(years) == 2:
                start_year = int(years[0])
                end_year = int(years[1])
            elif len(years) == 1 and any(w in matched_str for w in ['nay', 'present', 'hiện tại']):
                start_year = int(years[0])
                end_year = current_year
            else:
                continue
                
            if 1950 <= start_year <= end_year <= current_year:
                dur = end_year - start_year
                if dur == 0:
                    dur = 0.5
                
                total_years_inferred += dur
                
                job_context_text = " ".join(lines[max(0, i - 1) : min(len(lines), i + 6)])
                local_skills = extract_skills(job_context_text, check_aliases=False)  # years only count for skills found in the whole CV
                
                for skill in local_skills:
                    skill_experience[skill] = skill_experience.get(skill, 0.0) + dur

    final_total_yoe = max(yoe_explicit, total_years_inferred)
                
    return min(round(final_total_yoe, 1), 40.0), skill_experience

def extract_education_level(text: str) -> str:
    text_lower = text.lower()
    
    education_patterns = {
        "Tiến sĩ (PhD)": r"\b(tiến sĩ|phd|ph\.d|doctorate)\b",
        "Thạc sĩ (Master)": r"\b(thạc sĩ|thac si|master|mba|msc|m\.s|m\.a)\b",
        "Cử nhân/Kỹ sư (Bachelor)": r"\b(cử nhân|cu nhan|kỹ sư|ky su|bachelor|bsc|b\.s|b\.a|engineer)\b",
        "Cao đẳng (College)": r"\b(cao đẳng|cao dang|associate degree|college)\b"
    }

    for level, pattern in education_patterns.items():
        if re.search(pattern, text_lower):
            return level

    return "Không đề cập"

def _rule_based_extraction(text: str):
    """CPU-bound part of the analysis: regular expressions over the whole CV, including one
    pattern per variant of the 2,546-skill dictionary."""
    info = extract_basic_info(text)
    skills = extract_skills(text)
    yoe_regex, skill_experience = extract_years_of_experience(text)
    return info, skills, yoe_regex, skill_experience, extract_education_level(text), extract_social_links(text)


async def analyze_cv_text(text: str) -> Dict:
    # Run in a worker thread so that other requests are served meanwhile (P3, Group 2).
    info, skills, yoe_regex, skill_experience, edu_level_regex, social_links = await run_in_threadpool(_rule_based_extraction, text)

    llm_metrics = await extract_cv_metrics_with_llm(text)
    
    # KẾ HOẠCH B: Nếu LLM sập (is_fallback = True), tin tưởng hoàn toàn vào Regex
    is_fallback = llm_metrics.get("is_fallback", False)
    
    if is_fallback:
        final_yoe = yoe_regex
        final_edu = edu_level_regex
        final_job_hops = 1
        final_gap_months = 0
        candidate_name = None
        current_job_title = None
        languages = []
        certifications = []
    else:
        # LLM chỉ chép mốc thời gian; các chỉ số tính bằng code để cùng một CV luôn ra cùng một kết quả.
        career = compute_career_metrics(llm_metrics.get("work_history") or [],
                                        llm_metrics.get("education_history") or [])
        final_yoe = career["years_of_experience"]
        if final_yoe == 0.0 and yoe_regex > 0.0:
            final_yoe = yoe_regex

        final_edu = llm_metrics.get("education_level", "Không đề cập")
        if final_edu == "Không đề cập" and edu_level_regex != "Không đề cập":
            final_edu = edu_level_regex

        final_job_hops = career["job_hops"]
        final_gap_months = career["gap_months"]
        
        candidate_name = llm_metrics.get("candidate_name")
        current_job_title = llm_metrics.get("current_job_title")
        languages = llm_metrics.get("languages", [])
        certifications = llm_metrics.get("certifications", [])
        
        llm_skills = llm_metrics.get("skills", [])
        for sk in llm_skills:
            s_name = sk.get("name", "").lower()
            s_years = sk.get("years", 0.0)
            if s_name and s_years > 0:
                norm_name = get_normalized_skill(s_name)
                skill_experience[norm_name] = max(skill_experience.get(norm_name, 0.0), s_years)

    return {
        **info,
        "candidate_name": candidate_name,
        "current_job_title": current_job_title,
        "languages": languages,
        "certifications": certifications,
        "skills": skills,
        "skill_count": len(skills),
        "years_of_experience": final_yoe,
        "skill_experience": skill_experience,
        "education_level": final_edu,
        "job_hops": final_job_hops,
        "gap_months": final_gap_months,
        "github": social_links.get("github"),
        "linkedin": social_links.get("linkedin"),
        "portfolio": social_links.get("portfolio", [])
    }

def get_normalized_skill(raw_skill, industry: str = "all") -> str:
    if isinstance(raw_skill, dict):
        raw_skill = raw_skill.get("name") or raw_skill.get("skill") or raw_skill.get("title") or ""
    elif not isinstance(raw_skill, str):
        raw_skill = str(raw_skill or "")
        
    raw_lower = raw_skill.lower().strip()
    if not raw_lower:
        return ""
        
    target_skill_map = INDUSTRY_SKILL_MAP.get(industry, INDUSTRY_SKILL_MAP.get("all", {}))
    
    for root, variants in target_skill_map.items():
        if raw_lower == root or raw_lower in variants:
            return root
    return raw_lower

def verify_skill_context(text: str, skills: list, industry: str = "other") -> dict:
    sentences = re.split(r'(?<=[.!?\n])\s+', text)
    
    general_verbs = ["quản lý", "tham gia", "hỗ trợ", "chịu trách nhiệm", "thực hiện", "phụ trách", "manage", "support"]
    
    industry_verbs = {
        "it": ["phát triển", "xây dựng", "tối ưu", "triển khai", "deploy", "build", "code"],
        
        # Nhóm Kinh doanh / Marketing / Bán lẻ
        "sales": ["đàm phán", "chốt", "tư vấn", "mở rộng", "thuyết phục", "đạt doanh số", "ký kết"],
        "marketing": ["lên ý tưởng", "chạy", "tối ưu ads", "viết", "sáng tạo", "định hướng", "phân tích thị trường"],
        "retail_lifestyle": ["trưng bày", "phục vụ", "chăm sóc", "tư vấn khách hàng", "kiểm kê"],
        
        # Nhóm Tài chính / Kế toán / Thuế
        "accounting": ["hạch toán", "lập báo cáo", "kê khai", "đối chiếu", "quyết toán", "kiểm kê"],
        "finance": ["thẩm định", "giải ngân", "huy động vốn", "định giá", "kiểm soát rủi ro"],
        
        # Nhóm Xây dựng / Sản xuất
        "construction": ["thi công", "giám sát", "bóc tách khối lượng", "nghiệm thu", "thiết kế bản vẽ"],
        "manufacturing": ["vận hành", "bảo trì", "kiểm soát chất lượng", "đóng gói", "sản xuất"],
        
        # Nhóm Sáng tạo / Thiết kế / Media
        "design": ["thiết kế", "vẽ", "dựng hình", "phác thảo", "chỉnh sửa", "retouch"],
        "media_publishing": ["biên tập", "sản xuất", "dẫn chương trình", "thu âm", "lồng tiếng"],
        
        # Nhóm Dịch vụ / Nhà hàng / Khách sạn
        "hospitality": ["đón tiếp", "chuẩn bị", "phục vụ", "pha chế", "đặt phòng", "hướng dẫn"],
        "customer_service": ["tiếp nhận", "giải đáp", "xử lý khiếu nại", "trực tổng đài", "trải nghiệm khách hàng"]
    }
    
    valid_verbs = general_verbs + industry_verbs.get(industry, [])
    
    skill_confidence = {}
    for skill in skills:
        if isinstance(skill, dict):
            skill_name = skill.get("name") or skill.get("skill") or skill.get("title") or ""
        else:
            skill_name = str(skill or "")
            
        skill_name = skill_name.strip()
        if not skill_name:
            continue
            
        norm_name = get_normalized_skill(skill_name, industry)
        confidence = 0.5
        for sentence in sentences:
            sentence_lower = sentence.lower()
            if skill_name.lower() in sentence_lower or (norm_name and norm_name in sentence_lower):
                words = sentence.split()
                if len(words) > 5 and any(verb in sentence_lower for verb in valid_verbs):
                    confidence = 1.0
                    break
        if norm_name:
            skill_confidence[norm_name] = confidence
        skill_confidence[skill_name.lower()] = confidence
        skill_confidence[skill_name] = confidence
    return skill_confidence

def calculate_skill_score(cv_skills: set, cv_skill_exp: dict, cv_yoe: float, jd_required: list, jd_preferred: list, skill_confidence: dict):
    score = 0.0
    total_weight = sum(s.get('weight', 1.0) for s in jd_required) + sum(s.get('weight', 0.5) for s in jd_preferred)
    
    skill_details = []
    missing_required_skills = []
    matched_skills_names = []

    if total_weight == 0:
        return 100.0, [], [], []

    def evaluate_skill(skill_dict, default_weight):
        raw_name = skill_dict.get('name', '')
        weight = skill_dict.get('weight', default_weight)
        req_years = skill_dict.get('min_years', 0)
        norm_name = get_normalized_skill(raw_name)

        confidence = skill_confidence.get(norm_name, 0.5)
        cv_years = cv_skill_exp.get(norm_name, 0.0)

        if norm_name in cv_skills:
            if cv_years == 0.0 and cv_yoe > 0:
                cv_years = cv_yoe * 0.5
            
            if req_years > 0:
                if cv_years >= req_years:
                    bonus = min((cv_years - req_years) * 0.1, 0.2) * weight
                    earned = (weight + bonus) * confidence
                else:
                    ratio = cv_years / req_years
                    earned = (weight * (0.5 + 0.5 * ratio)) * confidence
            else:
                earned = weight * confidence
                
            return earned, raw_name, True, confidence, cv_years
            
        return 0.0, raw_name, False, 0.0, 0.0

    for req in jd_required:
        earned, raw_name, is_matched, conf, y_exp = evaluate_skill(req, 1.0)
        skill_details.append({
            "skill": raw_name, "matched": is_matched, "confidence": conf, "years_experience": y_exp,
            "is_knockout": req.get("is_knockout", False)
        })
        if is_matched:
            score += earned
            matched_skills_names.append(raw_name)
        else:
            missing_required_skills.append(raw_name)

    for pref in jd_preferred:
        earned, raw_name, is_matched, conf, y_exp = evaluate_skill(pref, 0.5)
        skill_details.append({
            "skill": raw_name, "matched": is_matched, "confidence": conf, "years_experience": y_exp,
            "is_knockout": pref.get("is_knockout", False)
        })
        if is_matched:
            score += earned
            matched_skills_names.append(raw_name)

    final_score = (score / total_weight) * 100 if total_weight > 0 else 0
    return min(final_score, 110.0), skill_details, missing_required_skills, matched_skills_names

def calculate_experience_score(cv_yoe: float, jd_min_yoe: float) -> float:
    if jd_min_yoe == 0:
        return 100.0
    if cv_yoe >= jd_min_yoe:
        bonus = min((cv_yoe - jd_min_yoe) * 5, 10) 
        return 100.0 + bonus
    else:
        return round((cv_yoe / jd_min_yoe) * 100, 2)

def calculate_education_score(cv_edu: str, jd_min_edu: str) -> float:
    if not jd_min_edu or jd_min_edu.lower() == "không yêu cầu":
        return 100.0
    edu_ranks = {
        "không đề cập": 0, "chứng chỉ nghề": 1, "trung học phổ thông": 1,
        "trung cấp": 2, "cao đẳng": 3, "cao đẳng (college)": 3,
        "cử nhân": 4, "cử nhân/kỹ sư (bachelor)": 4,
        "thạc sĩ": 5, "thạc sĩ (master)": 5, "tiến sĩ": 6, "tiến sĩ (phd)": 6
    }
    cv_rank = edu_ranks.get(cv_edu.lower().strip(), 0)
    jd_rank = edu_ranks.get(jd_min_edu.lower().strip(), 0)

    if jd_rank == 0 or cv_rank >= jd_rank:
        return 100.0
    return round((cv_rank / jd_rank) * 100, 2)

def calculate_gap_penalty(gap_months: int) -> float:
    if gap_months <= 3:
        return 0.0
    p_max = 25.0
    x_0 = 12.0
    k = 0.4
    return p_max / (1 + math.exp(-k * (gap_months - x_0)))

def calculate_hop_penalty(cv_yoe: float, job_hops: int) -> float:
    if cv_yoe == 0:
        return 0.0
    
    tenure = cv_yoe / max(job_hops, 1)
    if tenure >= 1.2:
        return 0.0
        
    p_max = 20.0
    x_0 = 0.8
    k = -5.0
    return p_max / (1 + math.exp(-k * (tenure - x_0)))

# ==========================================
# LANGUAGE / CERTIFICATION KNOCK-OUT MATCHING
# ==========================================
# Canonical language -> names (vi/en) and certificates that prove it.
LANGUAGE_ALIASES = {
    "english": ["english", "tiếng anh", "anh văn", "anh ngữ", "ielts", "toeic", "toefl", "cambridge english", "pte academic"],
    "japanese": ["japanese", "tiếng nhật", "nhật ngữ", "jlpt", "nat-test"],
    "korean": ["korean", "tiếng hàn", "hàn ngữ", "topik"],
    "chinese": ["chinese", "mandarin", "tiếng trung", "tiếng hoa", "trung văn", "hsk"],
    "french": ["french", "tiếng pháp", "pháp văn", "delf", "dalf"],
    "german": ["german", "tiếng đức", "goethe-zertifikat", "testdaf"],
    "russian": ["russian", "tiếng nga"],
    "spanish": ["spanish", "tiếng tây ban nha", "dele"],
    "thai": ["thai", "tiếng thái"],
    "vietnamese": ["vietnamese", "tiếng việt"],
}
_CERT_STOPWORDS = {"certified", "certification", "certificate", "chứng", "chỉ", "of", "the", "and", "in", "-", ":"}

def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(text or "")).lower()).strip()

def _items_text(items) -> str:
    items = items or []
    return _norm_text(" | ".join(i.get("name", "") if isinstance(i, dict) else str(i) for i in items))

def _has_phrase(phrase: str, text: str) -> bool:
    return bool(phrase) and re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None

def _canonical_languages(text: str) -> set:
    return {canon for canon, aliases in LANGUAGE_ALIASES.items() if any(_has_phrase(a, text) for a in aliases)}

def _language_present(jd_name: str, cv_langs: str, cv_certs: str, cv_text: str) -> bool:
    wanted = _canonical_languages(_norm_text(jd_name))
    evidence = " | ".join((cv_langs, cv_certs, cv_text))
    if not wanted:  # language not in the alias table: fall back to the literal name
        return _has_phrase(_norm_text(jd_name), evidence)
    return wanted <= _canonical_languages(evidence)

def _certification_present(jd_name: str, cv_certs: str, cv_text: str) -> bool:
    name = _norm_text(jd_name)
    if not name:
        return True
    evidence = cv_certs + " | " + cv_text
    base = _norm_text(re.sub(r"\([^)]*\)", " ", name))
    acronyms = [_norm_text(a) for a in re.findall(r"\(([^)]+)\)", name)]
    if any(_has_phrase(p, evidence) for p in [name, base, *acronyms] if p):
        return True
    # Every significant word of the required certificate appears in the CV's certificate list
    tokens = [t for t in re.findall(r"[\w+#.]+", base) if t not in _CERT_STOPWORDS]
    cert_tokens = set(re.findall(r"[\w+#.]+", cv_certs))
    return bool(tokens) and all(t in cert_tokens for t in tokens)

def score_to_tier(total_score: float) -> str:
    """Enterprise tier of a final score (unchanged thresholds, extracted for testing)."""
    if total_score >= 90:
        return "TOP_MATCH"
    if total_score >= 75:
        return "STRONG_MATCH"
    if total_score >= 60:
        return "POTENTIAL_MATCH"
    return "NOT_RECOMMENDED"


def score_cv(cv_data: dict, jd_data: dict) -> dict:
    industry = jd_data.get("industry") or "all"
    
    jd_required_skills = jd_data.get("required_skills", [])
    jd_preferred_skills = jd_data.get("preferred_skills", [])
    jd_min_yoe = jd_data.get("min_yoe", 0)
    jd_education = jd_data.get("education", {})
    jd_min_edu = jd_education.get("min_level", "Không yêu cầu")

    cv_raw_text = cv_data.get("raw_text", "")
    cv_skills_list = cv_data.get("skills", [])
    
    cv_skills = {get_normalized_skill(skill, industry) for skill in cv_skills_list if get_normalized_skill(skill, industry)}

    skill_confidence = verify_skill_context(cv_raw_text, cv_skills_list, industry=industry)

    normalized_skill_exp = {}
    for skill, years in cv_data.get("skill_experience", {}).items():
        norm = get_normalized_skill(skill, industry)
        normalized_skill_exp[norm] = max(normalized_skill_exp.get(norm, 0.0), years)

    cv_skill_exp = normalized_skill_exp
    cv_yoe = cv_data.get("years_of_experience", 0)
    cv_edu = cv_data.get("education_level", "Không đề cập")
    jd_vector = jd_data.get("jd_vector_ref", [])
    cv_vector = cv_data.get("cv_vector", [])

    skill_score, skill_details, missing_required_skills, matched_skills_names = calculate_skill_score(
        cv_skills, cv_skill_exp, cv_yoe, jd_required_skills, jd_preferred_skills, skill_confidence
    )
    experience_score = calculate_experience_score(cv_yoe, jd_min_yoe)
    education_score = calculate_education_score(cv_edu, jd_min_edu)
    
    # ==========================================
    # UX BADGES & SCORE CLAMPING
    # ==========================================
    ux_badges = []
    
    if experience_score > 100.0:
        ux_badges.append({"type": "EXPERIENCE", "label": "Vượt kỳ vọng kinh nghiệm", "color": "purple"})
    if skill_score > 100.0:
        ux_badges.append({"type": "SKILL", "label": "Kỹ năng chuyên sâu", "color": "blue"})
        
    experience_score = min(100.0, experience_score)
    skill_score = min(100.0, skill_score)
    education_score = min(100.0, education_score)

    # ==========================================
    # XỬ LÝ TRỌNG SỐ & ALPHA MATRIX (STRICT DYNAMIC SETTINGS)
    # ==========================================
    industry_code = industry.lower()
    industry_weights = GLOBAL_SYSTEM_SETTINGS.get("industry_weights", {})
    
    matrix = industry_weights.get(industry_code) or industry_weights.get("default")
    if not matrix:
        raise ValueError("Hệ thống chưa được cấu hình trọng số AI (Industry Weights) trong Database. Không thể tính điểm.")
        
    WEIGHT_SKILL, WEIGHT_NLP, WEIGHT_EXP, WEIGHT_EDU, DEFAULT_ALPHA = matrix

    score_weights = jd_data.get("score_weights")
    if score_weights and isinstance(score_weights, dict) and "skills_weight" in score_weights:
        WEIGHT_SKILL = score_weights["skills_weight"]
        WEIGHT_NLP = score_weights["nlp_weight"]
        WEIGHT_EXP = score_weights["experience_weight"]
        WEIGHT_EDU = score_weights["education_weight"]
    
    # ==========================================
    # HYBRID FUSION (BM25 + BGE-M3)
    # ==========================================
    jd_search_text = jd_data.get("jd_search_text", "")
    dense_score = calculate_dense_score(cv_vector, jd_vector, top_k=3)
    sparse_score = calculate_sparse_score(cv_raw_text, jd_search_text)
    
    nlp_score = (DEFAULT_ALPHA * dense_score) + ((1.0 - DEFAULT_ALPHA) * sparse_score)
    nlp_score = min(100.0, nlp_score)

    total_score = (skill_score * WEIGHT_SKILL) + (experience_score * WEIGHT_EXP) + (education_score * WEIGHT_EDU) + (nlp_score * WEIGHT_NLP)

    # ==========================================
    # LOGIC PENALTY MỚI (SIGMOID CURVE)
    # ==========================================
    penalty_score = 0.0
    fraud_analysis = cv_data.get("fraud_analysis") or {}
    if fraud_analysis.get("detected", False):
        penalty_score += fraud_analysis.get("penalty", 30.0)
        ux_badges.append({"type": "WARNING", "label": "Cảnh báo nội dung", "color": "red"})

    job_hops = cv_data.get("job_hops", 1)
    gap_months = cv_data.get("gap_months", 0)
    
    penalty_score += calculate_hop_penalty(cv_yoe, job_hops)
    penalty_score += calculate_gap_penalty(gap_months)
    
    # ==========================================
    # KNOCK-OUT ENGINE
    # ==========================================
    missing_knockouts = []

    for req in jd_required_skills:
        if isinstance(req, dict) and req.get("is_knockout") and req.get("name") in missing_required_skills:
            missing_knockouts.append(req.get("name"))

    cv_langs_text = _items_text(cv_data.get("languages"))
    cv_certs_text = _items_text(cv_data.get("certifications"))
    cv_text_norm = _norm_text(cv_raw_text)

    for lang in jd_data.get("languages", []):
        if isinstance(lang, dict) and lang.get("is_knockout"):
            if not _language_present(lang.get("name", ""), cv_langs_text, cv_certs_text, cv_text_norm):
                missing_knockouts.append(lang.get("name"))

    for cert in jd_data.get("required_certifications", []):
        if isinstance(cert, dict) and cert.get("is_knockout"):
            if not _certification_present(cert.get("name", ""), cv_certs_text, cv_text_norm):
                missing_knockouts.append(cert.get("name"))

    if missing_knockouts:
        penalty_score += 25.0
        ux_badges.append({"type": "KNOCKOUT", "label": f"Thiếu yêu cầu cứng: {', '.join(missing_knockouts[:2])}", "color": "red"})

    total_score = max(0.0, total_score - penalty_score)
    total_score_rounded = round(total_score, 2)
    
    match_tier = score_to_tier(total_score_rounded)

    return {
        "total_score": total_score_rounded,
        "match_tier": match_tier,
        "badges": ux_badges,
        "score_breakdown": {
            "skills_score": round(skill_score, 2),
            "experience_score": round(experience_score, 2),
            "education_score": round(education_score, 2),
            "nlp_score": round(nlp_score, 2),
            "penalty_score": round(penalty_score, 2),
        },
        "skill_details": skill_details,
        "top_contributing_sentences": cv_data.get("top_sentences", []),
        "matched_skills": matched_skills_names 
    }