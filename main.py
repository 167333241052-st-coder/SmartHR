import io
import os
import json
import re
import datetime
import urllib.parse
import asyncio
import threading
import secrets
import string
import shutil
from typing import Optional, Union

import fitz         # PyMuPDF
import pymysql
import pytesseract
from PIL import Image, ImageEnhance
from fastapi import FastAPI, Request, HTTPException, Header, BackgroundTasks, Cookie, Response, Depends
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from groq import Groq

from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError, LineBotApiError
from linebot.models import (
    MessageEvent, FileMessage, TextMessage, TextSendMessage, 
    FlexSendMessage, QuickReply, QuickReplyButton, MessageAction
)
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
# =========================================================
# Configuration & Initialization
# =========================================================

UPLOAD_DIR = "uploaded_resumes"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# ตรวจสอบพาธ Tesseract ตามระบบปฏิบัติการ
TESSERACT_PATH = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
if os.path.exists(TESSERACT_PATH):
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_PATH
elif shutil.which("tesseract"):
    pytesseract.pytesseract.tesseract_cmd = shutil.which("tesseract")

app = FastAPI(title="Smart HR Recruitment & Onboarding System")

BASE_URL = os.getenv("BASE_URL", "https://quarters-deepness-bulldozer.ngrok-free.dev")

app.mount("/resumes", StaticFiles(directory=UPLOAD_DIR), name="resumes")

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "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")
client_groq = Groq(api_key=GROQ_API_KEY)

LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "7OoJQUZZBG6NjVwUBzlhvGCNaWF0YR7jQfwe4Vc25es/uXIDRXArykmQV7sUn8lke8xPPQ9bVYXxOlwVkO6zKnMPvr5L91A5h9Nglf6Ms+cw+g0DkLd1s5NJqDTfx1yL3JC5FXIAZNfpeXfAbEBesQdB04t89/1O/w1cDnyilFU=")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "37da8c52700770c1b2cfb4222f199855")

line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "user": os.getenv("DB_USER", "root"),
    "password": os.getenv("DB_PASS", ""),
    "database": os.getenv("DB_NAME", "hr_db"),
    "charset": "utf8mb4",
    "connect_timeout": 5,
    "cursorclass": pymysql.cursors.DictCursor
}

def get_db_connection():
    return pymysql.connect(**DB_CONFIG)

JOB_POSITIONS = [
    "Software Engineer",
    "Data Analyst",
    "HR Specialist",
    "Digital Marketing",
    "Sales Executive",
    "Designer"
]

HR_USER_IDS = [
    "U436955c730a2c266c97982947b4e37cf", ## Ryu
  ##"Ua9a090a8a15bf554342dd853751ba689", ## Ya
  ##"U42b1d12afee47397c3c09262d9e375a7", ## Moo
]

USER_SESSIONS = {}
CHAT_MODES = {}         # เก็บสถานะ 'bot' หรือ 'human' รายผู้ใช้
HR_CHAT_TARGETS = {}    # เก็บสถานะ HR ที่กำลังคุยสดกับผู้สมัคร {hr_line_id: candidate_line_id}

SEARCH_GUIDE_TEXT = (
    "📂 ไม่พบข้อมูลผู้สมัครที่ตรงเงื่อนไข\n\n"
    "💡 **ตัวอย่างคำค้นหาสำหรับ HR:**\n"
    "• ประสบการณ์ น้อยกว่า 2 ปี\n"
    "• ต้องการคนเขียน Python\n"
    "• จบ มหาวิทยาลัยเกษตรศาสตร์\n"
    "• หาโปรแกรมเมอร์ Python ประสบการณ์น้อยกว่า 2 ปี"
)

GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "llama3-8b-8192"
]

# =========================================================
# Helper Functions & Access Control
# =========================================================

def check_and_deactivate_job_position(cursor, position_id: int):
    """ตรวจสอบจำนวนผู้สมัครที่เข้าสู่สถานะ 'ทดลองงาน' หรือ 'พนักงานประจำ' หากเท่ากับหรือเกินจำนวนอัตราที่รับ (vacancies) ให้ปิดประกาศอัตโนมัติ"""
    if not position_id:
        return
    cursor.execute("""
        SELECT COUNT(*) as hired_count 
        FROM applications 
        WHERE position_id = %s AND status IN ('ทดลองงาน', 'พนักงานประจำ', 'รายงานตัวเรียบร้อยแล้ว')
    """, (position_id,))
    res = cursor.fetchone()
    hired_count = res['hired_count'] if res else 0

    cursor.execute("SELECT vacancies FROM job_positions WHERE position_id = %s", (position_id,))
    pos = cursor.fetchone()
    
    if pos and hired_count >= (pos.get('vacancies') or 1):
        cursor.execute("UPDATE job_positions SET is_active = FALSE WHERE position_id = %s", (position_id,))
        print(f"🔒 ปิดประกาศรับสมัครงานอัตโนมัติ (Position ID: {position_id}) เนื่องจากผู้สมัครผ่านเข้าสู่ช่วงทดลองงานครบตามจำนวนอัตราแล้ว")

def verify_hr_access(hr_session: Optional[str] = Cookie(None)):
    """ Fast API Dependency ตรวจสอบ Cookie Session จาก MySQL """
    if not hr_session:
        raise HTTPException(
            status_code=401, 
            detail="กรุณาเข้าสู่ระบบก่อนเข้าถึงข้อมูล"
        )
    
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT line_user_id FROM hr_sessions WHERE session_token = %s AND expires_at > NOW()",
                (hr_session,)
            )
            session = cursor.fetchone()
            if not session:
                raise HTTPException(
                    status_code=401, 
                    detail="Session หมดอายุ หรือไม่พบการเข้าสู่ระบบ"
                )
            
            line_user_id = session['line_user_id']
            if line_user_id not in HR_USER_IDS:
                raise HTTPException(
                    status_code=403, 
                    detail="⛔ ขออภัย คุณไม่มีสิทธิ์เข้าถึงระบบจัดการ HR"
                )
            
            return line_user_id
    finally:
        conn.close()

def parse_float_safe(val, default=0.0):
    try:
        cleaned = re.sub(r'[^0-9.]', '', str(val))
        return float(cleaned) if cleaned else default
    except Exception:
        return default

def generate_credentials(candidate_id: int, phone: Optional[str] = None):
    clean_phone = re.sub(r'\D', '', phone) if phone else ""
    if clean_phone and len(clean_phone) >= 4:
        username = f"emp_{clean_phone[-4:]}{candidate_id}"
    else:
        username = f"user_{candidate_id:04d}"
    
    chars = string.ascii_letters + string.digits
    password = ''.join(secrets.choice(chars) for _ in range(6))
    return username, password

def generate_hr_one_time_login(line_user_id: str) -> tuple:
    """สร้าง Username/Password ชั่วคราว อายุ 15 นาที สำหรับ HR"""
    username = f"hr_{secrets.randbelow(8999) + 1000}"
    password = ''.join(secrets.choice(string.digits) for _ in range(6))
    from zoneinfo import ZoneInfo
    expires_at = datetime.datetime.now(ZoneInfo("Asia/Bangkok")) + datetime.timedelta(minutes=15)
    
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE hr_one_time_tokens SET is_used = TRUE WHERE line_user_id = %s AND is_used = FALSE", (line_user_id,))
            cursor.execute(
                "INSERT INTO hr_one_time_tokens (line_user_id, username, password, expires_at) VALUES (%s, %s, %s, %s)",
                (line_user_id, username, password, expires_at)
            )
        conn.commit()
    finally:
        conn.close()
        
    return username, password, expires_at

def call_groq_safe(messages, json_mode=True):
    for model_name in GROQ_MODELS:
        try:
            kwargs = {
                "messages": messages,
                "model": model_name,
                "temperature": 0.0,
                "seed": 42
            }
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}

            response = client_groq.chat.completions.create(**kwargs)
            return response.choices[0].message.content
        except Exception as e:
            err_str = str(e)
            if "429" in err_str or "rate_limit" in err_str or "Limit" in err_str:
                print(f"⚠️ Model {model_name} hit Rate Limit, falling back to next model...")
                continue
            else:
                raise e
    raise Exception("❌ โมเดล Groq ทุกตัวติด Rate Limit ชั่วคราว กรุณาลองใหม่อีกครั้งในภายหลัง")


def init_db():
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            # ตารางแผนก (Departments)
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS departments (
                department_id INT AUTO_INCREMENT PRIMARY KEY,
                department_name VARCHAR(255) UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            default_depts = ["เทคนิค", "จัดเก็บพิเศษ", "ไอที", "ทรัพยากรบุคคล", "การตลาด", "บัญชีและการเงิน"]
            for dept in default_depts:
                cursor.execute("""
                INSERT INTO departments (department_name) 
                VALUES (%s) 
                ON DUPLICATE KEY UPDATE department_name=VALUES(department_name);
                """, (dept,))

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS hr_one_time_tokens (
                    token_id INT AUTO_INCREMENT PRIMARY KEY,
                    line_user_id VARCHAR(100) NOT NULL,
                    username VARCHAR(50) UNIQUE NOT NULL,
                    password VARCHAR(50) NOT NULL,
                    is_used BOOLEAN DEFAULT FALSE,
                    expires_at DATETIME NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_auth (username, password, is_used)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS hr_sessions (
                    session_token VARCHAR(255) PRIMARY KEY,
                    line_user_id VARCHAR(100) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at DATETIME NOT NULL,
                    INDEX idx_session (session_token, expires_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS candidates (
                candidate_id INT AUTO_INCREMENT PRIMARY KEY,
                line_user_id VARCHAR(100) UNIQUE NOT NULL,
                full_name VARCHAR(255) NOT NULL,
                email VARCHAR(255),
                phone VARCHAR(50),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                INDEX idx_line_user_id (line_user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS job_positions (
                position_id INT AUTO_INCREMENT PRIMARY KEY,
                position_name VARCHAR(255) UNIQUE NOT NULL,
                department VARCHAR(255) DEFAULT NULL,
                vacancies INT DEFAULT 1,
                description TEXT DEFAULT NULL,
                contact TEXT DEFAULT NULL,
                qualifications TEXT DEFAULT NULL,
                salary_range VARCHAR(100) DEFAULT NULL,
                location VARCHAR(255) DEFAULT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            for col_def in [
                "department VARCHAR(255) DEFAULT NULL",
                "vacancies INT DEFAULT 1",
                "description TEXT DEFAULT NULL",
                "contact TEXT DEFAULT NULL",
                "qualifications TEXT DEFAULT NULL",
                "salary_range VARCHAR(100) DEFAULT NULL",
                "location VARCHAR(255) DEFAULT NULL"
            ]:
                try:
                    cursor.execute(f"ALTER TABLE job_positions ADD COLUMN {col_def};")
                except Exception:
                    pass

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                application_id INT AUTO_INCREMENT PRIMARY KEY,
                candidate_id INT NOT NULL,
                position_id INT NOT NULL,
                skills TEXT,
                experience_years FLOAT DEFAULT 0,
                pdf_url TEXT,
                portfolio_url TEXT,
                match_score VARCHAR(50),
                fit_analysis TEXT,
                recommended_position TEXT,
                status VARCHAR(100) DEFAULT 'รอเรียกสัมภาษณ์',
                reporting_date DATE DEFAULT NULL,
                probation_salary DECIMAL(10,2) DEFAULT 0.00,
                permanent_salary DECIMAL(10,2) DEFAULT 0.00,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE,
                FOREIGN KEY (position_id) REFERENCES job_positions(position_id) ON DELETE RESTRICT,
                INDEX idx_status (status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            try:
                cursor.execute("ALTER TABLE applications ADD COLUMN probation_salary DECIMAL(10,2) DEFAULT 0.00 AFTER reporting_date;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE applications ADD COLUMN permanent_salary DECIMAL(10,2) DEFAULT 0.00 AFTER probation_salary;")
            except Exception:
                pass

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS work_histories (
                history_id INT AUTO_INCREMENT PRIMARY KEY,
                candidate_id INT NOT NULL,
                company_name VARCHAR(255),
                position VARCHAR(255),
                duration VARCHAR(100),
                description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS interview_schedules (
                schedule_id INT AUTO_INCREMENT PRIMARY KEY,
                application_id INT NOT NULL,
                interview_date DATE,
                interview_time TIME,
                location TEXT,
                interviewers TEXT,
                notes TEXT,
                status VARCHAR(50) DEFAULT 'ส่งนัดหมายสัมภาษณ์แล้ว',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (application_id) REFERENCES applications(application_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS evaluations (
                evaluation_id INT AUTO_INCREMENT PRIMARY KEY,
                application_id INT NOT NULL,
                evaluator_name VARCHAR(255) NOT NULL,
                role VARCHAR(100),
                eval_stage ENUM('INTERVIEW', 'PROBATION') DEFAULT 'INTERVIEW',
                score FLOAT DEFAULT 0.0,
                status VARCHAR(100),
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (application_id) REFERENCES applications(application_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS interview_evaluations (
                interview_eval_id INT AUTO_INCREMENT PRIMARY KEY,
                evaluation_id INT NOT NULL,
                score_job_knowledge FLOAT DEFAULT 0.0,
                score_problem_solving FLOAT DEFAULT 0.0,
                score_communication FLOAT DEFAULT 0.0,
                score_culture_fit FLOAT DEFAULT 0.0,
                score_adaptability FLOAT DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (evaluation_id) REFERENCES evaluations(evaluation_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS probation_evaluations (
                probation_eval_id INT AUTO_INCREMENT PRIMARY KEY,
                evaluation_id INT NOT NULL,
                score_work_quality FLOAT DEFAULT 0.0,
                score_productivity FLOAT DEFAULT 0.0,
                score_attendance FLOAT DEFAULT 0.0,
                score_teamwork FLOAT DEFAULT 0.0,
                score_learning_agility FLOAT DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (evaluation_id) REFERENCES evaluations(evaluation_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS candidate_onboardings (
                onboarding_id INT AUTO_INCREMENT PRIMARY KEY,
                application_id INT UNIQUE NOT NULL,
                id_card_number VARCHAR(20),
                address TEXT,
                emergency_contact VARCHAR(255),
                bank_name VARCHAR(100),
                bank_account VARCHAR(100),
                reporting_status VARCHAR(50) DEFAULT 'ยังไม่รายงานตัว',
                reported_at DATETIME DEFAULT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (application_id) REFERENCES applications(application_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                emp_db_id INT AUTO_INCREMENT PRIMARY KEY,
                employee_id VARCHAR(50) UNIQUE DEFAULT NULL,
                application_id INT UNIQUE NOT NULL,
                candidate_id INT NOT NULL,
                username VARCHAR(100) UNIQUE NOT NULL,
                password VARCHAR(255) NOT NULL,
                employment_status VARCHAR(50) DEFAULT 'ทดลองงาน',
                probation_score FLOAT DEFAULT NULL,
                probation_comment TEXT DEFAULT NULL,
                hired_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (application_id) REFERENCES applications(application_id) ON DELETE CASCADE,
                FOREIGN KEY (candidate_id) REFERENCES candidates(candidate_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            for pos in JOB_POSITIONS:
                cursor.execute("""
                INSERT INTO job_positions (position_name)
                VALUES (%s)
                ON DUPLICATE KEY UPDATE position_name=VALUES(position_name);
                """, (pos,))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"⚠️ DB Init Warning: {e}")

init_db()


def extract_text_from_pdf(content: bytes) -> str:
    extracted_text = ""
    try:
        doc = fitz.open(stream=content, filetype="pdf")
        for page in doc:
            blocks = page.get_text("blocks")
            blocks.sort(key=lambda b: (b[1], b[0]))
            for b in blocks:
                if b[4].strip():
                    extracted_text += b[4].strip() + "\n"
        
        extracted_text = extracted_text.strip()

        if len(extracted_text) < 50:
            ocr_text = ""
            for page in doc:
                try:
                    pix = page.get_pixmap(dpi=200, colorspace=fitz.csGRAY)
                    img = Image.open(io.BytesIO(pix.tobytes("png")))
                    enhancer = ImageEnhance.Contrast(img)
                    img_contrast = enhancer.enhance(2.0)
                    
                    custom_config = r'--oem 3 --psm 3'
                    text_page = pytesseract.image_to_string(img_contrast, lang='tha+eng', config=custom_config)
                    ocr_text += text_page + "\n"
                except Exception as ocr_err:
                    print(f"⚠️ OCR Single Page Error: {ocr_err}")
                
            extracted_text = ocr_text.strip()
    except Exception as err:
        print(f"⚠️ Text Extraction Error: {err}")
    return extracted_text


def verify_candidate_documents(resume_text: str, portfolio_text: str = "") -> dict:
    if not resume_text or len(resume_text.strip()) < 30:
        return {
            "is_resume_valid": False,
            "is_portfolio_valid": False,
            "resume_name": "N/A",
            "portfolio_name": "N/A",
            "is_name_matched": False,
            "is_passed": False,
            "rejection_reason": "ไฟล์ Resume อ่านข้อความไม่ได้ หรือมีข้อมูลน้อยเกินไป"
        }

    system_prompt = """
# ROLE & GOAL
You are an expert **AI HR Compliance & Document Verification Auditor**.
Your sole task is to rigorously verify the authenticity, classification, and name alignment of candidate documents ("Resume" and optional "Portfolio").

---

# EVALUATION PROTOCOL & RULES

### 1. Resume Validation (`is_resume_valid`)
- **MUST contain:** Personal details, work experience, education, skills, or contact info.
- **INVALID if:** Invoices, contracts, academic slide decks, research papers, general articles, receipts, or non-CV documents.

### 2. Portfolio Validation (`is_portfolio_valid`)
- **If Portfolio text is provided:** MUST be an actual work portfolio (Project Case Studies, Code Repositories, Design Showcase, Screenshots of built systems).
- **INVALID if:** Candidate re-uploaded their Resume/CV, academic papers, class lecture slides, invoices, or non-portfolio docs.
- **If Portfolio is missing/empty:** Set `is_portfolio_valid = true` (Optional document policy).

### 3. Name Consistency & Transliteration (`is_name_matched`)
- Extract candidate name from Resume (`resume_name`) and Portfolio (`portfolio_name`).
- **Matching Rules:**
  - Exact match (Thai vs Thai, Eng vs Eng) -> `true`
  - Transliteration match (e.g., "สมชาย เข็มกลัด" vs "Somchai Khemglad") -> `true`
  - Slight typo/spelling variation -> `true`
  - Completely different names or different persons -> `false`
  - If Portfolio is missing/N/A -> `is_name_matched = true`

### 4. Overall Decision (`is_passed`)
- `is_passed = true` ONLY WHEN `is_resume_valid AND is_portfolio_valid AND is_name_matched` are ALL `true`.
- If any rule fails, set `is_passed = false` and articulate the exact failure point in `rejection_reason`.

---

# EDGE CASE & NOISE HANDLING
- **OCR/PDF Noise:** Ignore garbled characters, random line breaks, or minor typos caused by PDF text extraction.
- **Missing Names:** If candidate name cannot be identified due to severe text corruption, flag `is_resume_valid = false` with clear reason.

---

# OUTPUT FORMAT (STRICT JSON ONLY)
Respond strictly with a single valid JSON object. Do NOT wrap in markdown block quotes (no ```json ... ```) and do NOT add conversational prose.

JSON Schema:
{
  "thinking_process": "Brief step-by-step reasoning explaining how each rule was evaluated.",
  "resume_name": "Extracted name from Resume or 'N/A'",
  "portfolio_name": "Extracted name from Portfolio or 'N/A'",
  "is_resume_valid": true | false,
  "is_portfolio_valid": true | false,
  "is_name_matched": true | false,
  "is_passed": true | false,
  "rejection_reason": "Clear explanation of approval or rejection cause"
}
"""

    user_prompt = f"""
--- ข้อความจากเอกสาร Resume ---
{resume_text[:3000]}

--- ข้อความจากเอกสาร Portfolio ---
{portfolio_text[:3000] if portfolio_text else "ไม่ได้แนบ Portfolio"}
"""

    try:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]
        result_json_str = call_groq_safe(messages, json_mode=True)
        result_data = json.loads(result_json_str)
        return result_data

    except Exception as e:
        print(f"⚠️ Document Verification Error: {e}")
        return {
            "is_resume_valid": True,
            "is_portfolio_valid": True,
            "resume_name": "N/A",
            "portfolio_name": "N/A",
            "is_name_matched": True,
            "is_passed": False,
            "rejection_reason": f"เกิดข้อผิดพลาดในการตรวจสอบเอกสาร: {str(e)}"
        }


def validate_document_type(text: str, expected_type: str) -> bool:
    if not text or len(text.strip()) < 30:
        return False

    if expected_type == "resume":
        prompt = f"""
คุณคือ AI ผู้เชี่ยวชาญด้านการตรวจสอบเอกสารสมัครงาน (Resume Verification Agent)
กรุณาวิเคราะห์ข้อความที่สกัดมาจากเอกสารด้านล่างนี้ว่า ใช่เอกสารประเภท "Resume / CV / ประวัติส่วนตัวและการทำงาน" หรือไม่

ตอบกลับในรูปแบบ JSON เท่านั้น:
{{
    "is_valid": true หรือ false,
    "reason": "เหตุผลสั้นๆ"
}}

--- ข้อความเอกสาร ---
{text[:3000]}
"""
    elif expected_type == "portfolio":
        prompt = f"""
คุณคือ AI ผู้เชี่ยวชาญด้านการตรวจสอบเอกสารแสดงผลงาน (Portfolio Verification Agent)
กรุณาวิเคราะห์ข้อความที่สกัดมาจากเอกสารด้านล่างนี้ว่า ใช่เอกสารประเภท "Portfolio / แฟ้มสะสมผลงาน / รวบรวมชิ้นงานโปรเจกต์" จริงๆ หรือไม่

ตอบกลับในรูปแบบ JSON เท่านั้น:
{{
    "is_valid": true หรือ false,
    "reason": "เหตุผลสั้นๆ"
}}

--- ข้อความเอกสาร ---
{text[:3000]}
"""
    else:
        return False

    try:
        messages = [
            {"role": "system", "content": "You output JSON only."},
            {"role": "user", "content": prompt}
        ]
        result_text = call_groq_safe(messages, json_mode=True)
        data = json.loads(result_text)
        return bool(data.get("is_valid", False))
    except Exception as e:
        print(f"⚠️ Document Validation Error ({expected_type}): {e}")
        return False


def calculate_experience_years(work_history):
    current_yr = datetime.datetime.now().year
    start_years = []
    end_years = []
    has_present = False

    if not isinstance(work_history, list):
        return 0.0

    for item in work_history:
        if not isinstance(item, dict):
            continue

        s_val = str(item.get("start_year", "")).strip()
        e_val = str(item.get("end_year", "")).strip()
        d_val = str(item.get("duration", "")).strip()

        combined_text = f"{e_val} {d_val}".lower()
        if any(kw in combined_text for kw in ["ปัจจุบัน", "present", "now", "current", "until now"]):
            has_present = True

        s_nums = re.findall(r'\b\d{4}\b', s_val)
        if s_nums:
            yr = int(s_nums[0])
            if yr >= 2400: yr -= 543
            if 1970 <= yr <= current_yr:
                start_years.append(yr)

        e_nums = re.findall(r'\b\d{4}\b', e_val)
        if e_nums:
            yr = int(e_nums[0])
            if yr >= 2400: yr -= 543
            if 1970 <= yr <= current_yr:
                end_years.append(yr)

    if not start_years:
        return 0.0

    earliest_start = min(start_years)
    latest_end = current_yr if has_present else (max(end_years) if end_years else max(start_years))

    diff = latest_end - earliest_start
    return float(round(diff, 1)) if diff > 0 else 1.0


def send_line_announcement_message(line_user_id: str, full_name: str, applied_pos: str, final_status: str, reporting_date: Optional[str] = None, employee_id: Optional[str] = None):
    if not line_user_id:
        return

    try:
        if final_status == "พนักงานประจำ":
            emp_text = f"\n🆔 **รหัสพนักงาน:** {employee_id}" if employee_id else ""
            line_msg = (
                f"🎉 **ประกาศผลการประเมินการทดลองงาน!**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **เรียนคุณ:** {full_name}\n"
                f"💼 **ตำแหน่ง:** {applied_pos}{emp_text}\n\n"
                f"ขอแสดงความยินดีด้วยครับ! คุณผ่านเกณฑ์การประเมินทดลองงานและได้รับการปรับสถานะเป็น **'พนักงานประจำ'** เรียบร้อยแล้วครับ 👏✨"
            )
        elif final_status in ["ไม่ผ่านการทดลองงาน", "ไม่ผ่านทดลองงาน"]:
            line_msg = (
                f"🔴 **ประกาศผลการประเมินการทดลองงาน**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **เรียนคุณ:** {full_name}\n"
                f"💼 **ตำแหน่ง:** {applied_pos}\n\n"
                f"ทางบริษัทฯ ขอแจ้งผลการประเมินว่าคุณยัง **ไม่ผ่านเกณฑ์การทดลองงาน** ในตำแหน่งดังกล่าว\n"
                f"ขอขอบคุณสำหรับความตั้งใจในการทำงานร่วมกันครับ"
            )
        elif final_status in ["ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", "รับเข้าทำงาน"]:
            rep_text = f"\n📅 **กำหนดการวันเริ่มงาน / รายงานตัว:** {reporting_date}" if reporting_date else ""
            line_msg = (
                f"🎉 **ประกาศผลการคัดเลือก - ผ่านการสัมภาษณ์!**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **เรียนคุณ:** {full_name}\n"
                f"💼 **ตำแหน่ง:** {applied_pos}\n\n"
                f"ขอแสดงความยินดีด้วยครับ! คุณได้รับการคัดเลือกให้เข้าร่วมงานในตำแหน่ง {applied_pos}{rep_text}\n\n"
                f"💡 **กรุณาพิมพ์คำว่า 'รายงานตัว' เข้ามาในแชทนี้ เพื่อรับรหัสผ่านและลิงก์เข้าสู่ระบบรายงานตัวครับ**"
            )
        elif final_status == "ตัวสำรอง":
            line_msg = (
                f"🟣 **ประกาศผลการคัดเลือก - รายชื่อตัวสำรอง**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **เรียนคุณ:** {full_name}\n"
                f"💼 **ตำแหน่ง:** {applied_pos}\n\n"
                f"ทางบริษัทฯ ขอแจ้งว่าท่านได้รับการคัดเลือกให้อยู่ในลำดับ **'ตัวสำรอง'**\n"
                f"หากมีการเปิดรับอัตราเพิ่มเติม ทางบริษัทฯ จะติดต่อท่านเป็นลำดับแรกครับ"
            )
        elif final_status in ["ไม่ผ่านการคัดเลือก", "ไม่ผ่านสัมภาษณ์", "ไม่ผ่าน"]:
            line_msg = (
                f"🔴 **ประกาศผลการคัดเลือก**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **เรียนคุณ:** {full_name}\n"
                f"💼 **ตำแหน่ง:** {applied_pos}\n\n"
                f"ทางบริษัทฯ ขอขอบคุณอย่างยิ่งที่ท่านให้ความสนใจและเข้าร่วมการคัดเลือกกับเรา\n"
                f"เนื่องจากตำแหน่งดังกล่าวมีผู้สมัครจำนวนมาก ทางบริษัทฯ จึงขอเก็บประวัติของท่านไว้พิจารณาในโอกาสถัดไปครับ"
            )
        else:
            line_msg = (
                f"📢 **อัปเดตสถานะการสมัครงาน**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **เรียนคุณ:** {full_name}\n"
                f"💼 **ตำแหน่ง:** {applied_pos}\n"
                f"📌 **สถานะล่าสุด:** {final_status}"
            )

        line_bot_api.push_message(line_user_id, TextSendMessage(text=line_msg))
    except Exception as line_err:
        print(f"⚠️ LINE Push Notification Error: {line_err}")


# =========================================================
# FastAPI Routes & Webhooks
# =========================================================

@app.get("/")
def home():
    return {"status": "OK", "message": "LINE Webhook & HR Reporting Server is running!"}


@app.post("/callback")
async def callback(request: Request, background_tasks: BackgroundTasks, x_line_signature: str = Header(None)):
    body = await request.body()
    body_str = body.decode('utf-8')

    try:
        handler.handle(body_str, x_line_signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    except Exception as e:
        print(f"Webhook Exception: {e}")

    return 'OK'


@handler.add(MessageEvent, message=FileMessage)
def handle_file_message(event):
    message_id = event.message.id
    line_user_id = event.source.user_id

    if CHAT_MODES.get(line_user_id) == "human":
        return
    
    session = USER_SESSIONS.get(line_user_id)
    if not session or "step" not in session:
        reply_msg = "⚠️ กรุณาพิมพ์คำว่า 'สมัครงาน' เพื่อเริ่มขั้นตอนการสมัครงานก่อนครับ"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
        return

    step = session.get("step")

    try:
        message_content = line_bot_api.get_message_content(message_id)
        file_bytes = message_content.content 

        if step == "WAITING_RESUME":
            extracted_text = extract_text_from_pdf(file_bytes)
            
            is_valid_resume = validate_document_type(extracted_text, "resume")
            if not is_valid_resume:
                reply_msg = (
                    "❌ **ไฟล์ที่คุณส่งมาไม่ใช่ Resume / CV ครับ**\n\n"
                    "⚠️ กรุณาตรวจสอบและแนบไฟล์ **Resume (PDF)** ที่มีข้อมูลประวัติการทำงาน การศึกษา และทักษะความสามารถใหม่อีกครั้งครับ"
                )
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
                return

            session["resume_bytes"] = file_bytes
            session["resume_text"] = extracted_text
            session["step"] = "WAITING_PORTFOLIO_OPTION"

            quick_reply = QuickReply(items=[
                QuickReplyButton(action=MessageAction(label="📎 ส่ง Portfolio", text="ส่ง Portfolio")),
                QuickReplyButton(action=MessageAction(label="⏩ ข้าม (ไม่ส่ง)", text="ข้ามการส่ง Portfolio"))
            ])
            
            reply_msg = (
                "✅ **ได้รับไฟล์ Resume เรียบร้อยแล้วครับ**\n\n"
                "📂 **คุณต้องการส่งไฟล์ Portfolio (ผลงาน) เพิ่มเติมหรือไม่?**\n"
                "(สามารถกดเลือกปุ่มด้านล่างได้เลยครับ)"
            )
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg, quick_reply=quick_reply))
            return

        elif step == "WAITING_PORTFOLIO_FILE":
            extracted_portfolio_text = extract_text_from_pdf(file_bytes)
            
            is_valid_portfolio = validate_document_type(extracted_portfolio_text, "portfolio")
            if not is_valid_portfolio:
                quick_reply = QuickReply(items=[
                    QuickReplyButton(action=MessageAction(label="⏩ ข้าม (ไม่ส่ง)", text="ข้ามการส่ง Portfolio"))
                ])
                reply_msg = (
                    "❌ **ไฟล์ที่คุณส่งมาไม่ใช่ Portfolio / แฟ้มสะสมผลงานครับ**\n\n"
                    "⚠️ ระบบตรวจพบว่าไฟล์นี้เป็น Resume, เอกสารอ่านทั่วไป หรือไม่ใช่ไฟล์รวบรวมชิ้นงาน/โปรเจกต์จริง\n"
                    "กรุณาส่งไฟล์ **Portfolio (PDF)** ที่มีรายละเอียดผลงาน/โปรเจกต์ใหม่อีกครั้ง\n"
                    "หรือหากไม่ต้องการส่ง Portfolio ให้กดปุ่ม **'ข้าม (ไม่ส่ง)'** ด้านล่างได้เลยครับ"
                )
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg, quick_reply=quick_reply))
                return

            session["portfolio_bytes"] = file_bytes
            session["portfolio_text"] = extracted_portfolio_text

            line_bot_api.reply_message(
                event.reply_token, 
                TextSendMessage(text="⏳ ระบบกำลังประมวลผลข้อมูลเอกสารของคุณด้วย AI กรุณารอสักครู่...")
            )
            
            threading.Thread(target=process_and_finalize_application, args=(line_user_id,), daemon=True).start()
            return

    except Exception as e:
        print(f"Error handling file: {e}")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"❌ เกิดข้อผิดพลาดในการประมวลผลไฟล์: {str(e)}"))


def process_and_finalize_application(line_user_id):
    session = USER_SESSIONS.get(line_user_id)
    if not session:
        return

    applied_position = session.get("position")
    resume_text = session.get("resume_text", "")
    portfolio_text = session.get("portfolio_text", "")
    resume_bytes = session.get("resume_bytes")
    portfolio_bytes = session.get("portfolio_bytes")

    conn = None
    try:
        verification = verify_candidate_documents(resume_text, portfolio_text)
        if not verification.get("is_passed", False):
            reason = verification.get("rejection_reason", "เอกสารไม่ผ่านการตรวจสอบความถูกต้อง")
            rejection_msg = (
                f"❌ **ขออภัยครับ การสมัครของคุณไม่ผ่านการตรวจสอบเอกสาร**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📌 **สาเหตุการปฏิเสธ:** {reason}\n\n"
                f"💡 **ข้อแนะนำ:** กรุณาตรวจสอบว่าไฟล์ Resume และ Portfolio เป็นเอกสารของตัวท่านเอง และแนบไฟล์ที่ถูกต้องอีกครั้งโดยพิมพ์คำว่า **'สมัครงาน'** ครับ"
            )
            try:
                line_bot_api.push_message(line_user_id, TextSendMessage(text=rejection_msg))
            except Exception as line_err:
                print(f"⚠️ LINE Push Error (Rejection): {line_err}")

            USER_SESSIONS.pop(line_user_id, None)
            return

        email_match = re.findall(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', resume_text)
        backup_email = email_match[0] if email_match else "N/A"

        phone_match = re.findall(r'(?:(?:\+?66)|0)[-.\s]?\d{1,2}[-.\s]?\d{3}[-.\s]?\d{3,4}|\d{3}[-.\s]?\d{4}', resume_text)
        backup_phone = phone_match[0] if phone_match else "N/A"

        # ดึงตำแหน่งงานทั้งหมดที่เปิดรับใน DB ไปให้ AI ใช้เป็นฐานประเมิน
        conn_job = get_db_connection()
        try:
            with conn_job.cursor() as cursor_job:
                cursor_job.execute("SELECT position_name FROM job_positions WHERE is_active = TRUE")
                db_jobs = [r['position_name'] for r in cursor_job.fetchall() if r.get('position_name')]
                available_jobs_str = ", ".join(db_jobs) if db_jobs else ", ".join(JOB_POSITIONS)
        finally:
            conn_job.close()

        system_prompt = f"""
คุณคือ Senior HR Auditor & Talent Assessment Specialist หน้าที่ของคุณคือวิเคราะห์ข้อมูลผู้สมัคร (Resume และ Portfolio) เปรียบเทียบกับ "ตำแหน่งที่สมัคร [{applied_position}]" และตำแหน่งอื่นๆ ในระบบบริษัท โดยอิงตามหลักการ Person-Job (P-J) Fit และ KSAO Framework

---

# 🚨 [กฎเหล็กการแนะนำตำแหน่งงาน (Strict Position Recommendation Rules)]
1. รายชื่อตำแหน่งงานทั้งหมดที่มีเปิดรับในระบบบริษัท ได้แก่:
   👉 [{available_jobs_str}]
2. คุณต้องเลือกแนะนำตำแหน่งงาน **เฉพาะจากรายชื่อตำแหน่งงานในระบบบริษัทด้านบนนี้เท่านั้น** (⚠️ ห้ามแต่งชื่อตำแหน่งขึ้นมาเอง หรือนำชื่อตำแหน่งภายนอก/ตลาดโลกมาตอบเด็ดขาด!)
3. **การจัดอันดับตำแหน่งรอง (Runner-up Ranking):** 
   - ให้ประเมิน % ความเหมาะสมของตำแหน่งอื่นๆ ที่เหลือในระบบบริษัท
   - **ต้องคัดเลือกอันดับรองลงมาที่ได้คะแนนสูงสุดมาตอบเสมอ แม้คะแนนจะน้อย** (เช่น ได้เพียง 10% หรือ 15% ก็ให้ดึงมาตอบในอันดับที่ 2 และ 3)
4. **กฎจำนวนตำแหน่งแบบ Dynamic (Dynamic Count Rule):**
   - หากในระบบเปิดรับ [{available_jobs_str}] รวมทั้งหมดเพียง 1 หรือ 2 ตำแหน่ง ให้แนะนำ **เท่าจำนวนตำแหน่งที่มีจริงในระบบเท่านั้น** (ห้ามสร้างตำแหน่งหลอกขึ้นมาให้ครบ 3 อันดับ)

---

# 🚨 [กฎเหล็กการคำนวณคะแนน (Strict Mathematical Rule)]
ประเมินคะแนนย่อยใน 4 มิติดังนี้:
1. Technical KSAO Alignment (เต็ม 40 คะแนน)
2. Experience & Performance Impact (เต็ม 30 คะแนน)
3. Portfolio Execution Quality (เต็ม 20 คะแนน) (หากไม่ได้แนบให้ 0 คะแนน)
4. Adaptability & Potential Fit (เต็ม 10 คะแนน)

- ค่า "match_score" จะต้องเท่ากับ **"ผลรวมของคะแนนย่อยทั้ง 4 ข้อรวมกันจริง ๆ"** เสมอ + "%" (ห้ามสุ่มตัวเลข หรือใส่ตัวเลขที่ไม่ตรงกับผลรวมเด็ดขาด)
- ตัวอย่างการคำนวณ: 0/40 + 0/30 + 0/20 + 2/10 = 2 -> match_score ต้องระบุเป็น "2%" เท่านั้น! (ห้ามใส่ 20%)

---

# [ตอบกลับเป็น JSON เท่านั้น]
{{
    "full_name": "<ระบุชื่อ-นามสกุลจากเอกสาร ถ้าไม่พบใส่ N/A>",
    "email": "<ระบุอีเมล ถ้าไม่พบใส่ N/A>",
    "phone": "<ระบุเบอร์โทรศัพท์ ถ้าไม่พบใส่ N/A>",
    "skills": "<สรุปรายการ Hard Skills, Tools, Frameworks และเทคโนโลยีที่พบ>",
    "work_history": [
        {{
            "company_name": "<ชื่อบริษัท/องค์กร>",
            "position": "<ตำแหน่งงาน>",
            "start_year": "<ปีที่เริ่ม>",
            "end_year": "<ปีที่สิ้นสุด หรือ ปัจจุบัน>",
            "duration": "<ระยะเวลา>",
            "description": "<สรุปหน้าที่ความรับผิดชอบและผลงานเชิงตัวเลข>"
        }}
    ],
    "match_score": "<ผลรวมคะแนนจริงจากทั้ง 4 ข้อ เช่น 2%>",
    "fit_analysis": "• คะแนนตาม KPI Breakdown:\\n  - Technical KSAO (40%): <คะแนนที่ได้/40> | <เหตุผลประเมิน>\\n  - Performance Impact (30%): <คะแนนที่ได้/30> | <เหตุผลประเมิน>\\n  - Portfolio Quality (20%): <คะแนนที่ได้/20> | <วิเคราะห์ชิ้นงานหรือระบุว่าไม่ได้แนบ>\\n  - Potential Fit (10%): <คะแนนที่ได้/10> | <เหตุผลประเมิน>\\n• ช่องว่างทางทักษะ (Skill Gap) ที่ยังขาด: <ระบุทักษะ critical ที่ยังขาด>\\n• บทสรุปการประเมิน (P-J Fit Summary): <สรุปภาพรวมความเหมาะสมตามหลักวิชาการ>",
    "recommended_positions": [
        "1. <เลือกเฉพาะจาก [{available_jobs_str}]> (ความเหมาะสม <คำนวณ % ใหม่ตามทักษะ KSAO>%) - <ระบุเหตุผลประเมินจากทักษะและผลงานจริง>",
        "2. <เลือกเฉพาะจาก [{available_jobs_str}] (ถ้ามี)> (ความเหมาะสม <คำนวณ % ใหม่ตามทักษะ KSAO>%) - <ระบุเหตุผลประเมินจากทักษะและผลงานจริง>",
        "3. <เลือกเฉพาะจาก [{available_jobs_str}] (ถ้ามี)> (ความเหมาะสม <คำนวณ % ใหม่ตามทักษะ KSAO>%) - <ระบุเหตุผลประเมินจากทักษะและผลงานจริง>"
    ]
}}
"""

        user_prompt = f"""
🎯 ตำแหน่งที่ผู้สมัครเลือกลงสมัคร: {applied_position}

--- เอกสารผู้สมัคร (Candidate Data) ---
[ข้อความเรซูเม่ (Resume)]:
{resume_text}

[ข้อความพอร์ตโฟลิโอ (Portfolio)]:
{portfolio_text if portfolio_text else "ไม่มีการแนบ Portfolio"}
"""

        messages = [
            {"role": "system", "content": system_prompt.replace("{applied_position}", applied_position)},
            {"role": "user", "content": user_prompt}
        ]
        
        json_resp_text = call_groq_safe(messages, json_mode=True)
        data = json.loads(json_resp_text)

        full_name = str(data.get("full_name", "N/A")).strip()
        email = str(data.get("email", "N/A")).strip()
        if "@" not in email and backup_email != "N/A":
            email = backup_email

        phone = str(data.get("phone", "N/A")).strip()
        if phone == "N/A" and backup_phone != "N/A":
            phone = backup_phone

        skills_raw = data.get("skills", "N/A")
        if isinstance(skills_raw, list):
            skills = ", ".join([
                str(x.get("name", x.get("skill", x))) if isinstance(x, dict) else str(x)
                for x in skills_raw
            ])
        else:
            skills = str(skills_raw).strip()
        
        work_history = data.get("work_history", [])
        if not isinstance(work_history, list):
            work_history = []

        match_score = str(data.get("match_score", "N/A")).strip()

        fit_raw = data.get("fit_analysis", "ไม่มีบทวิเคราะห์")
        if isinstance(fit_raw, dict):
            fit_analysis = "\n".join([f"• {k}: {v}" for k, v in fit_raw.items()])
        elif isinstance(fit_raw, list):
            fit_analysis = "\n".join([
                f"• {x.get('description', x)}" if isinstance(x, dict) else f"• {x}"
                for x in fit_raw
            ])
        else:
            fit_analysis = str(fit_raw).strip()

        rec_pos_data = data.get("recommended_positions", data.get("recommended_position", "N/A"))
        if isinstance(rec_pos_data, list):
            rec_list = []
            for item in rec_pos_data[:3]:
                if isinstance(item, dict):
                    pos_text = item.get("position") or item.get("title") or item.get("name") or str(item)
                    rec_list.append(str(pos_text))
                else:
                    rec_list.append(str(item))
            recommended_position = "\n".join(rec_list)
        else:
            recommended_position = str(rec_pos_data).strip()

        experience_years = calculate_experience_years(work_history)

        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute("SET NAMES utf8mb4;")
            
            cursor.execute("SELECT candidate_id FROM candidates WHERE line_user_id = %s", (line_user_id,))
            cand_row = cursor.fetchone()
            if cand_row:
                candidate_id = cand_row['candidate_id']
                cursor.execute(
                    "UPDATE candidates SET full_name = %s, email = %s, phone = %s WHERE candidate_id = %s",
                    (full_name, email, phone, candidate_id)
                )
            else:
                cursor.execute(
                    "INSERT INTO candidates (line_user_id, full_name, email, phone) VALUES (%s, %s, %s, %s)",
                    (line_user_id, full_name, email, phone)
                )
                candidate_id = cursor.lastrowid

            cursor.execute("SELECT position_id FROM job_positions WHERE position_name = %s", (applied_position,))
            pos_row = cursor.fetchone()
            if pos_row:
                position_id = pos_row['position_id']
            else:
                cursor.execute("INSERT INTO job_positions (position_name) VALUES (%s)", (applied_position,))
                position_id = cursor.lastrowid

            sql_app = """
            INSERT INTO applications (candidate_id, position_id, skills, experience_years, match_score, fit_analysis, recommended_position, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'รอเรียกสัมภาษณ์')
            """
            cursor.execute(sql_app, (candidate_id, position_id, skills, experience_years, match_score, fit_analysis, recommended_position))
            application_id = cursor.lastrowid

            if work_history:
                sql_work = """
                INSERT INTO work_histories (candidate_id, company_name, position, duration, description)
                VALUES (%s, %s, %s, %s, %s)
                """
                for item in work_history:
                    if isinstance(item, dict):
                        cursor.execute(sql_work, (
                            candidate_id,
                            str(item.get("company_name", "-")),
                            str(item.get("position", "-")),
                            str(item.get("duration", "-")),
                            str(item.get("description", "-"))
                        ))

        clean_pos = re.sub(r'[\\/*?:"<>|\n\r\t]', "", applied_position).replace(" ", "_")
        clean_name = re.sub(r'[\\/*?:"<>|\n\r\t]', "", full_name).replace(" ", "_")
        if not clean_name or clean_name in ["N/A", "ไม่ระบุ"]:
            clean_name = f"ไม่ระบุชื่อ_{line_user_id[:6]}"

        candidate_folder_name = f"{application_id:03d}_{clean_name}"
        candidate_dir = os.path.join(UPLOAD_DIR, clean_pos, candidate_folder_name)
        os.makedirs(candidate_dir, exist_ok=True)

        resume_filename = f"Resume_{clean_name}.pdf"
        resume_filepath = os.path.join(candidate_dir, resume_filename)
        with open(resume_filepath, "wb") as f:
            f.write(resume_bytes)

        rel_resume_url = f"{clean_pos}/{candidate_folder_name}/{resume_filename}"

        rel_portfolio_url = ""
        if portfolio_bytes:
            portfolio_filename = f"Portfolio_{clean_name}.pdf"
            portfolio_filepath = os.path.join(candidate_dir, portfolio_filename)
            with open(portfolio_filepath, "wb") as f:
                f.write(portfolio_bytes)
            rel_portfolio_url = f"{clean_pos}/{candidate_folder_name}/{portfolio_filename}"

        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE applications SET pdf_url = %s, portfolio_url = %s WHERE application_id = %s",
                (rel_resume_url, rel_portfolio_url, application_id)
            )
        conn.commit()

        USER_SESSIONS.pop(line_user_id, None)

        encoded_resume_path = urllib.parse.quote(rel_resume_url, safe='/')
        pdf_full_url = f"{BASE_URL}/resumes/{encoded_resume_path}"

        if rel_portfolio_url:
            encoded_portfolio_path = urllib.parse.quote(rel_portfolio_url, safe='/')
            portfolio_full_url = f"{BASE_URL}/resumes/{encoded_portfolio_path}"
            portfolio_status_text = f"🔗 **ไฟล์ Portfolio:** {portfolio_full_url}\n"
        else:
            portfolio_status_text = ""

        reply_msg = (
            f"✅ **บันทึกการสมัครเรียบร้อยแล้ว**\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📌 **ตำแหน่งที่สมัคร:** {applied_position}\n"
            f"👤 **ผู้สมัคร:** {full_name} (ใบสมัครที่ {application_id})\n"
            f"📞 **ติดต่อ:** {phone} | {email}\n"
            f"⏳ **ประสบการณ์:** {experience_years} ปี\n"
            f"🛠️ **ทักษะ/การศึกษา:** {skills}\n\n"
            f"📊 **ประเมินความเหมาะสมกับตำแหน่งที่สมัคร ({match_score}):**\n"
            f"{fit_analysis}\n\n"
            f"🌐 **ตำแหน่งงานในบริษัทที่เหมาะกับความสามารถของคุณ:**\n"
            f"{recommended_position}\n\n"
            f"🔗 **ไฟล์เรซูเม่:** {pdf_full_url}\n"
            f"{portfolio_status_text}\n"
            f"💡 *คุณสามารถพิมพ์คำว่า 'ดูผลคะแนน' เพื่อเช็คสถานะการประเมินย้อนหลังได้ตลอดเวลาครับ*"
        )
        
        try:
            line_bot_api.push_message(line_user_id, TextSendMessage(text=reply_msg))
        except Exception as line_err:
            print(f"⚠️ LINE Push Error (Success Notification): {line_err}")

    except Exception as e:
        print(f"Processing Error: {e}")
        try:
            line_bot_api.push_message(
                line_user_id, 
                TextSendMessage(text=f"❌ เกิดข้อผิดพลาดในการประมวลผล: {str(e)}")
            )
        except Exception as push_err:
            print(f"⚠️ Failed to send error notification via LINE: {push_err}")
    finally:
        if conn:
            conn.close()


@handler.add(MessageEvent, message=TextMessage)
def handle_text_message(event):
    user_id = event.source.user_id
    user_text = event.message.text.strip()
    is_hr = user_id in HR_USER_IDS

    # =========================================================
    # 1. ระบบควบคุมสำหรับ HR ในแชท LINE (Stealth Relay System)
    # =========================================================
    if is_hr:
        if user_text.startswith(("#done", "#close", "#finish")):
            parts = user_text.split(maxsplit=2)
            target_cand_id = None
            farewell_msg = ""

            current_target = HR_CHAT_TARGETS.get(user_id)

            if len(parts) >= 2 and parts[1].startswith("U") and len(parts[1]) > 20:
                target_cand_id = parts[1].strip()
                farewell_msg = parts[2].strip() if len(parts) > 2 else "ขอบคุณสำหรับข้อมูลครับ หากมีข้อสงสัยเพิ่มเติม สามารถสอบถามผ่านระบบได้ตลอดเวลาครับ 😊"
            elif current_target:
                target_cand_id = current_target
                farewell_msg = parts[1].strip() if len(parts) >= 2 else "ขอบคุณสำหรับข้อมูลครับ หากมีข้อสงสัยเพิ่มเติม สามารถสอบถามผ่านระบบได้ตลอดเวลาครับ 😊"

            if not target_cand_id:
                reply_msg = "⚠️ กรุณาระบุ User ID ผู้สมัคร หรือเข้าโหมดคุยสดก่อนสั่งจบการสนทนาครับ\nตัวอย่าง: `#done U123456... ขอบคุณที่ติดต่อครับ`"
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
                return

            CHAT_MODES[target_cand_id] = "bot"
            HR_CHAT_TARGETS.pop(user_id, None)

            try:
                line_bot_api.push_message(target_cand_id, TextSendMessage(text=farewell_msg))
                hr_reply = f"✅ **จบการสนทนาเรียบร้อยแล้ว**\n• สลับกลับโหมดบอทอัตโนมัติให้ผู้สมัครเรียบร้อย\n• ส่งข้อความส่งท้ายถึงผู้สมัครแล้ว"
            except Exception as e:
                hr_reply = f"❌ เกิดข้อผิดพลาดในการส่งข้อความ: {str(e)}"

            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=hr_reply))
            return

        if user_text.startswith("#chat"):
            parts = user_text.split()
            if len(parts) > 1:
                target_cand_id = parts[1].strip()
                HR_CHAT_TARGETS[user_id] = target_cand_id
                reply_msg = (
                    f"💬 **เชื่อมต่อแชทกับผู้สมัครเรียบร้อยแล้ว** (`{target_cand_id}`)\n\n"
                    f"ข้อความที่คุณพิมพ์หลังจากนี้จะส่งตรงถึงผู้สมัครทันที\n"
                    f"💡 เมื่อคุยเสร็จให้พิมพ์: `#done ข้อความส่งท้าย` เพื่อส่งข้อความปิดท้ายและคืนระบบให้บอท"
                )
            else:
                reply_msg = "⚠️ กรุณาระบุ User ID ผู้สมัคร เช่น `#chat U123456789...`"
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
            return

        if user_id in HR_CHAT_TARGETS and not user_text.startswith(("#", "/")):
            target_cand_id = HR_CHAT_TARGETS[user_id]
            try:
                line_bot_api.push_message(target_cand_id, TextSendMessage(text=user_text))
            except Exception as e:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"❌ ส่งข้อความหาผู้สมัครไม่สำเร็จ: {str(e)}"))
            return

    # =========================================================
    # 2. ฝั่งผู้สมัครพิมพ์ขอ "ติดต่อผู้ดูแล"
    # =========================================================
    if user_text in ["ติดต่อผู้ดูแล", "ติดต่อเจ้าหน้าที่", "ติดต่อแอดมิน", "คุยกับคน", "admin", "human"]:
        CHAT_MODES[user_id] = "human"
        reply_msg = (
            "👩‍💼 **เชื่อมต่อเจ้าหน้าที่ HR เรียบร้อยแล้วครับ**\n\n"
            "ขณะนี้ระบบบอทอัตโนมัติถูกระงับชั่วคราว เจ้าหน้าที่ผู้ดูแลกำลังจะเข้ามาตอบข้อความของคุณทางแชทนี้ กรุณารอสักครู่ครับ..."
        )
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))

        for hr_id in HR_USER_IDS:
            try:
                line_bot_api.push_message(
                    hr_id,
                    TextSendMessage(
                        text=f"🔔 **แจ้งเตือนผู้สมัครขอติดต่อแอดมิน!**\n"
                             f"━━━━━━━━━━━━━━━━━━\n"
                             f"👤 **User ID:** `{user_id}`\n"
                             f"💬 **ข้อความล่าสุด:** \"{user_text}\"\n\n"
                             f"💡 **วิธีตอบกลับทางแชทนี้:**\n"
                             f"1️⃣ พิมพ์ `#chat {user_id}` เพื่อเริ่มคุยสด\n"
                             f"2️⃣ เมื่อคุยเสร็จ พิมพ์ `#done ข้อความส่งท้าย` เพื่อเปิดบอทคืนให้ผู้สมัคร"
                    )
                )
            except Exception as e:
                print(f"⚠️ Failed to notify HR {hr_id}: {e}")
        return

    if CHAT_MODES.get(user_id) == "human":
        forwarded = False
        for hr_id, target in list(HR_CHAT_TARGETS.items()):
            if target == user_id:
                try:
                    line_bot_api.push_message(
                        hr_id,
                        TextSendMessage(text=f"💬 **[ผู้สมัครตอบกลับ]:**\n{user_text}")
                    )
                    forwarded = True
                except Exception as e:
                    print(f"⚠️ Forward error: {e}")
        
        if not forwarded:
            for hr_id in HR_USER_IDS:
                try:
                    line_bot_api.push_message(
                        hr_id,
                        TextSendMessage(text=f"💬 **[ข้อความจากผู้สมัคร {user_id}]:**\n{user_text}\n\n💡 พิมพ์ `#chat {user_id}` เพื่อเริ่มตอบแชทนี้")
                    )
                except Exception as e:
                    print(f"⚠️ Push error: {e}")
        return

    session = USER_SESSIONS.get(user_id)
    
    if session and session.get("step") in ["WAITING_PORTFOLIO_OPTION", "WAITING_PORTFOLIO_FILE"]:
        if user_text == "ส่ง Portfolio":
            session["step"] = "WAITING_PORTFOLIO_FILE"
            reply_text = (
                "📎 **กรุณาส่งไฟล์ Portfolio (PDF) เข้ามาในแชทได้เลยครับ**\n\n"
                "💡 *หากคุณเปลี่ยนใจไม่ต้องการส่งแล้ว สามารถพิมพ์คำว่า **'ข้าม'** หรือ **'ไม่ส่ง'** เพื่อเข้าสู่ขั้นตอนถัดไปได้เลยครับ*"
            )
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return
            
        elif user_text in ["ข้ามการส่ง Portfolio", "ข้าม", "ไม่ส่ง", "ไม่ส่ง Portfolio", "skip", "Skip"]:
            line_bot_api.reply_message(
                event.reply_token, 
                TextSendMessage(text="⏳ ระบบกำลังประมวลผลข้อมูลเอกสารของคุณด้วย AI กรุณารอสักครู่...")
            )
            threading.Thread(target=process_and_finalize_application, args=(user_id,), daemon=True).start()
            return

    if user_text.lower() in ["รายงานตัว", "รายงานตัวเข้าทำงาน", "ระบบรายงานตัว", "link รายงานตัว", "ลิ้งรายงานตัว", "ลิงก์รายงานตัว"]:
        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                cursor.execute("SET NAMES utf8mb4;")
                cursor.execute(
                    """
                    SELECT a.application_id, a.candidate_id, a.status, a.reporting_date,
                           c.full_name, c.phone, j.position_name as applied_position,
                           e.username, e.password, e.employee_id,
                           co.reporting_status
                    FROM applications a
                    JOIN candidates c ON a.candidate_id = c.candidate_id
                    JOIN job_positions j ON a.position_id = j.position_id
                    LEFT JOIN employees e ON a.application_id = e.application_id
                    LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
                    WHERE c.line_user_id = %s 
                    ORDER BY a.application_id DESC LIMIT 1
                    """,
                    (user_id,)
                )
                cand = cursor.fetchone()

            if not cand:
                reply_msg = (
                    "❌ **ไม่พบประวัติการสมัครงานของคุณในระบบ**\n\n"
                    "หากคุณต้องการสมัครงาน กรุณาพิมพ์คำว่า **'สมัครงาน'** เพื่อเริ่มสมัครได้เลยครับ"
                )
            else:
                cand_status = cand.get("status", "")
                allowed_statuses = ["ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", "รับเข้าทำงาน", "พนักงานประจำ", "รายงานตัวเรียบร้อยแล้ว", "ทดลองงาน"]
                
                if cand_status not in allowed_statuses and cand.get("reporting_status") != "รายงานตัวเรียบร้อยแล้ว":
                    reply_msg = (
                        f"⛔ **ขออภัยครับ คุณยังไม่มีสิทธิ์เข้าใช้งานหน้ารายงานตัว**\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"👤 **ผู้สมัคร:** {cand.get('full_name')}\n"
                        f"💼 **ตำแหน่ง:** {cand.get('applied_position')}\n"
                        f"📌 **สถานะปัจจุบัน:** {cand_status}\n\n"
                        f"💡 *ระบบรายงานตัวสงวนสิทธิ์เฉพาะผู้สมัครที่มีสถานะ **'ผ่านสัมภาษณ์'** เท่านั้นครับ*"
                    )
                else:
                    app_id = cand['application_id']
                    cand_id = cand['candidate_id']
                    username = cand.get('username')
                    password = cand.get('password')

                    if not username or not password:
                        username, password = generate_credentials(cand_id, cand.get('phone'))
                        with conn.cursor() as cursor:
                            cursor.execute(
                                """
                                INSERT INTO employees (application_id, candidate_id, username, password, employment_status)
                                VALUES (%s, %s, %s, %s, 'ทดลองงาน')
                                ON DUPLICATE KEY UPDATE application_id=VALUES(application_id), username=VALUES(username), password=VALUES(password)
                                """,
                                (app_id, cand_id, username, password)
                            )
                        conn.commit()

                    reporting_url = f"{BASE_URL}/reporting"
                    rep_status = cand.get('reporting_status', 'ยังไม่รายงานตัว')
                    emp_text = f"🆔 **รหัสพนักงาน:** `{cand.get('employee_id')}`\n" if cand.get('employee_id') else ""

                    reply_msg = (
                        f"🎉 **ระบบรายงานตัวสำหรับผู้ผ่านการสัมภาษณ์**\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"👤 **เรียนคุณ:** {cand.get('full_name')}\n"
                        f"{emp_text}"
                        f"💼 **ตำแหน่ง:** {cand.get('applied_position')}\n"
                        f"📅 **กำหนดการเริ่มงาน/รายงานตัว:** {cand.get('reporting_date') or 'รอระบุ'}\n"
                        f"📌 **สถานะรายงานตัว:** {rep_status}\n\n"
                        f"🔐 **ข้อมูล Username/Password สำหรับเข้าสู่ระบบ:**\n"
                        f"👤 **Username:** `{username}`\n"
                        f"🔑 **Password:** `{password}`\n\n"
                        f"🌐 **เข้าใช้งานหน้ารายงานตัวได้ที่ลิงก์ด้านล่าง:**\n"
                        f"🔗 {reporting_url}\n\n"
                        f"⚠️ *หมายเหตุ: กรุณาอย่าเปิดเผยรหัสผ่านนี้แก่ผู้อื่น*"
                    )

            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
        except Exception as e:
            print(f"❌ Reporting Request Error: {e}")
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="❌ เกิดข้อผิดพลาดในการดึงข้อมูลรายงานตัว กรุณาลองใหม่อีกครั้งครับ"))
        finally:
            if conn:
                conn.close()
        return

    if user_text.lower() in ["แก้ไขข้อมูลส่วนตัว", "ข้อมูลส่วนตัว", "แก้ไขโปรไฟล์", "edit profile"]:
        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                cursor.execute("SET NAMES utf8mb4;")
                cursor.execute(
                    """
                    SELECT e.username, e.password, e.employee_id, e.employment_status,
                           c.full_name, j.position_name as applied_position
                    FROM employees e
                    JOIN candidates c ON e.candidate_id = c.candidate_id
                    JOIN applications a ON e.application_id = a.application_id
                    JOIN job_positions j ON a.position_id = j.position_id
                    WHERE c.line_user_id = %s 
                    ORDER BY e.emp_db_id DESC LIMIT 1
                    """,
                    (user_id,)
                )
                emp = cursor.fetchone()

            if not emp:
                reply_msg = (
                    "❌ **ไม่พบข้อมูลพนักงานของคุณในระบบ**\n\n"
                    "หากคุณเป็นพนักงานใหม่ กรุณาพิมพ์คำว่า **'รายงานตัว'** เพื่อกรอกข้อมูลรายงานตัวก่อนครับ"
                )
            else:
                emp_status = emp.get("employment_status", "")
                allowed_statuses = ["ทดลองงาน", "พนักงานประจำ"]
                
                if emp_status not in allowed_statuses:
                    reply_msg = (
                        f"⛔ **ขออภัยครับ สถานะของคุณไม่อยู่ในเงื่อนไขแก้ไขข้อมูล**\n"
                        f"📌 สถานะปัจจุบัน: {emp_status}"
                    )
                else:
                    profile_url = f"{BASE_URL}/employee/profile"
                    emp_id_text = f"🆔 **รหัสพนักงาน:** `{emp.get('employee_id')}`\n" if emp.get('employee_id') else ""

                    reply_msg = (
                        f"👤 **ระบบแก้ไขข้อมูลส่วนตัวพนักงาน**\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"👤 **คุณ:** {emp.get('full_name')}\n"
                        f"{emp_id_text}"
                        f"💼 **ตำแหน่ง:** {emp.get('applied_position')}\n"
                        f"📌 **สถานะ:** {emp_status}\n\n"
                        f"🔐 **ข้อมูลสำหรับเข้าสู่ระบบ:**\n"
                        f"👤 **Username:** `{emp.get('username')}`\n"
                        f"🔑 **Password:** `{emp.get('password')}`\n\n"
                        f"🌐 **กดลิงก์ด้านล่างเพื่อเข้าสู่หน้าแก้ไขข้อมูลส่วนตัว:**\n"
                        f"🔗 {profile_url}\n\n"
                        f"⚠️ *หมายเหตุ: สามารถแก้ไขเบอร์โทร, ที่อยู่, ธนาคาร และรหัสผ่านได้ด้วยตนเองครับ*"
                    )

            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
        except Exception as e:
            print(f"❌ Edit Profile Link Request Error: {e}")
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="❌ เกิดข้อผิดพลาด กรุณาลองใหม่อีกครั้งครับ"))
        finally:
            if conn:
                conn.close()
        return

    # =========================================================
    # คำสั่ง: สมัครงาน (กรองเฉพาะตำแหน่งที่ is_active = TRUE สำหรับ LINE OA เท่านั้น)
    # =========================================================
    if user_text.lower() == "สมัครงาน":
        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                cursor.execute("SET NAMES utf8mb4;")
                # 1. ตรวจสอบว่าผู้สมัครคนนี้มีรายการสมัครที่ค้างอยู่หรือไม่
                cursor.execute(
                    """
                    SELECT a.status, c.full_name, j.position_name as applied_position 
                    FROM applications a
                    JOIN candidates c ON a.candidate_id = c.candidate_id
                    JOIN job_positions j ON a.position_id = j.position_id
                    WHERE c.line_user_id = %s 
                    ORDER BY a.application_id DESC LIMIT 1
                    """,
                    (user_id,)
                )
                existing_candidate = cursor.fetchone()

                allowed_reapply_statuses = ["ไม่ผ่านการคัดเลือก", "ไม่ผ่านสัมภาษณ์", "ไม่ผ่าน", "ไม่ผ่านการทดลองงาน"]

                if existing_candidate:
                    current_status = existing_candidate.get("status", "")
                    if current_status not in allowed_reapply_statuses:
                        reply_msg = (
                            f"⛔ **ท่านมีรายการสมัครงานอยู่ในระบบแล้ว**\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"👤 **ผู้สมัคร:** {existing_candidate.get('full_name', 'ไม่ระบุ')}\n"
                            f"💼 **ตำแหน่งที่สมัคร:** {existing_candidate.get('applied_position', '-')}\n"
                            f"📌 **สถานะปัจจุบัน:** {current_status}\n\n"
                            f"⚠️ ระบบไม่อนุญาตให้สมัครซ้ำซ้อนได้จนกว่าสถานะการคัดเลือกของคุณจะเป็น **'ไม่ผ่านการคัดเลือก'** , **'ไม่ผ่านการทดลองงาน'** หรือ **'ลาออก'** ครับ\n"
                            f"💡 *สามารถพิมพ์คำว่า **'ดูผลคะแนน'** เพื่อเช็คสถานะปัจจุบันของคุณได้ครับ*"
                        )
                        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
                        return

                # 2. ดึงเฉพาะตำแหน่งงานที่เปิดรับ (is_active = TRUE) สำหรับแสดงใน LINE OA
                cursor.execute("SELECT position_name FROM job_positions WHERE is_active = TRUE ORDER BY position_id DESC")
                active_positions = [row['position_name'] for row in cursor.fetchall() if row.get('position_name')]

        except Exception as e:
            print(f"❌ Check Duplicate Application Error: {e}")
            active_positions = []
        finally:
            if conn:
                conn.close()

        if not active_positions:
            reply_text = "😔 ขออภัยครับ ขณะนี้ยังไม่มีตำแหน่งงานที่เปิดรับสมัคร"
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return

        quick_reply_buttons = [
            QuickReplyButton(action=MessageAction(label=pos, text=f"เลือกตำแหน่ง: {pos}")) for pos in active_positions
        ]
        quick_reply = QuickReply(items=quick_reply_buttons)
        
        USER_SESSIONS[user_id] = {"step": "WAITING_POSITION"}
        reply_text = "💼 กรุณาเลือกตำแหน่งงานที่ต้องการสมัครครับ:"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text, quick_reply=quick_reply))
        return

    # =========================================================
    # คำสั่ง: เลือกตำแหน่งงาน
    # =========================================================
    if user_text.startswith("เลือกตำแหน่ง: "):
        session = USER_SESSIONS.get(user_id)
        if not session or session.get("step") != "WAITING_POSITION":
            reply_text = "⚠️ กรุณาพิมพ์คำว่า 'สมัครงาน' เพื่อให้ระบบตรวจสอบประวัติก่อนเลือกตำแหน่งครับ"
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
            return

        selected_pos = user_text.replace("เลือกตำแหน่ง: ", "").strip()
        
        # ตรวจสอบกับฐานข้อมูล MySQL ว่าตำแหน่งที่เลือกเปิดรับอยู่จริงหรือไม่ (is_active = TRUE)
        conn = get_db_connection()
        valid_pos = None
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT position_name FROM job_positions WHERE position_name = %s AND is_active = TRUE", (selected_pos,))
                valid_pos = cursor.fetchone()
        finally:
            conn.close()
        
        if valid_pos:
            USER_SESSIONS[user_id] = {
                "step": "WAITING_RESUME",
                "position": selected_pos
            }
            reply_text = (
                f"📌 คุณเลือกตำแหน่ง: **{selected_pos}**\n\n"
                f"📄 **ขั้นตอนถัดไป:** กรุณาส่งไฟล์เรซูเม่ (PDF) มาในแชทนี้ได้เลยครับ"
            )
        else:
            reply_text = "❌ ไม่พบตำแหน่งงานดังกล่าว หรือตำแหน่งนี้ปิดรับสมัครแล้ว พิมพ์ 'สมัครงาน' เพื่อเลือกใหม่อีกครั้งครับ"

        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text))
        return

    if user_text.lower() in ["ดูผลคะแนน", "เช็คสถานะ", "ดูผลการสมัคร", "สถานะการสมัคร", "เช็คผล"]:
        conn = None
        try:
            conn = get_db_connection()
            with conn.cursor() as cursor:
                cursor.execute("SET NAMES utf8mb4;")
                cursor.execute(
                    """
                    SELECT a.application_id, a.candidate_id, a.status, a.match_score, a.fit_analysis, a.reporting_date,
                           c.full_name, j.position_name as applied_position,
                           e.employee_id, e.probation_score,
                           (SELECT AVG(score) FROM evaluations WHERE application_id = a.application_id AND eval_stage = 'INTERVIEW') as interview_score,
                           (SELECT COUNT(*) FROM evaluations WHERE application_id = a.application_id AND eval_stage = 'INTERVIEW') as evaluator_count
                    FROM applications a
                    JOIN candidates c ON a.candidate_id = c.candidate_id
                    JOIN job_positions j ON a.position_id = j.position_id
                    LEFT JOIN employees e ON a.application_id = e.application_id
                    WHERE c.line_user_id = %s 
                    ORDER BY a.application_id DESC LIMIT 1
                    """,
                    (user_id,)
                )
                candidate = cursor.fetchone()

            if not candidate:
                reply_msg = (
                    "📂 **ไม่พบประวัติการสมัครงานของคุณในระบบ**\n\n"
                    "หากคุณต้องการสมัครงาน กรุณาพิมพ์คำว่า **'สมัครงาน'** เพื่อเริ่มเลือกตำแหน่งและส่งเรซูเม่ได้เลยครับ!"
                )
            else:
                cand_status = candidate.get('status', 'รอเรียกสัมภาษณ์')
                interview_score = candidate.get('interview_score')
                probation_score = candidate.get('probation_score')
                evaluator_count = candidate.get('evaluator_count', 0)
                reporting_date = candidate.get('reporting_date')
                emp_id = candidate.get('employee_id')

                if interview_score is not None and evaluator_count > 0:
                    score_text = f"{float(interview_score):.2f} / 100 คะแนน (เฉลี่ยจากกรรมการ {evaluator_count} ท่าน)"
                elif interview_score is not None:
                    score_text = f"{float(interview_score):.2f} / 100 คะแนน"
                else:
                    score_text = "ยังไม่มีการลงคะแนนสัมภาษณ์"

                prob_score_text = f"{float(probation_score):.2f} / 100 คะแนน" if probation_score is not None else "อยู่ระหว่างการทดลองงาน"

                reporting_text = ""
                if cand_status in ["ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", "รับเข้าทำงาน", "พนักงานประจำ", "รายงานตัวเรียบร้อยแล้ว", "ทดลองงาน"] and reporting_date:
                    try:
                        r_date_str = str(reporting_date)
                        dt = datetime.datetime.strptime(r_date_str, "%Y-%m-%d")
                        thai_months = ["", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
                        formatted_date = f"{dt.day} {thai_months[dt.month]} {dt.year + 543}"
                    except Exception:
                        formatted_date = str(reporting_date)
                    
                    reporting_text = f"\n📅 **วันเริ่มทดลองงาน / รายงานตัว:** {formatted_date}"

                emp_text = f"🆔 **รหัสพนักงาน:** {emp_id}\n" if emp_id else ""

                reply_msg = (
                    f"📋 **ผลการประเมินการสมัครงาน**\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"👤 **ผู้สมัคร:** {candidate.get('full_name', 'ไม่ระบุ')}\n"
                    f"{emp_text}"
                    f"💼 **ตำแหน่งที่สมัคร:** {candidate.get('applied_position', '-')}\n"
                    f"📌 **สถานะปัจจุบัน:** {cand_status}{reporting_text}\n\n"
                    f"📊 **คะแนนวิเคราะห์ AI (Match Score):** {candidate.get('match_score', '0%')}\n"
                    f"🎯 **คะแนนสัมภาษณ์เฉลี่ย:** {score_text}\n"
                    f"📝 **คะแนนทดลองงาน:** {prob_score_text}\n\n"
                    f"💡 **วิเคราะห์โดย AI (Fit Analysis):**\n"
                    f"{candidate.get('fit_analysis', '-')}\n"
                )

            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
        finally:
            if conn:
                conn.close()
        return

    if user_text.lower() in ["dashboard", "แดชบอร์ด", "ดูแดชบอร์ด", "เว็บ hr", "ขอรหัสผ่าน", "login"]:
        if is_hr:
            try:
                username, password, expires_at = generate_hr_one_time_login(user_id)
                login_url = f"{BASE_URL}/login"
                
                exp_time_str = f"{expires_at.strftime('%H:%M')} น."
                
                reply_msg = (
                    f"🔐 **รหัสผ่านเข้าใช้งาน HR Dashboard (ใช้ได้ครั้งเดียว)**\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"👤 **Username:** `{username}`\n"
                    f"🔑 **Password:** `{password}`\n\n"
                    f"⏳ **หมดอายุเวลา:** {exp_time_str} (หรือเมื่อเข้าสู่ระบบสำเร็จ)\n"
                    f"🔗 **เข้าสู่ระบบได้ที่:** {login_url}\n\n"
                    f"⚠️ *หมายเหตุ: รหัสนี้จะใช้งานได้เพียงครั้งเดียวเท่านั้น เพื่อความปลอดภัย*"
                )
            except Exception as db_err:
                print(f"❌ HR One-Time Login DB Error: {db_err}")
                reply_msg = (
                    f"❌ **เกิดข้อผิดพลาดในระบบฐานข้อมูล:**\n{str(db_err)}\n\n"
                    f"⚠️ กรุณาตรวจสอบว่าเซิร์ฟเวอร์ MySQL กำลังทำงานอยู่ และตาราง hr_one_time_tokens ถูกสร้างขึ้นแล้ว"
                )
        else:
            reply_msg = "⛔ **ขออภัย:** คุณไม่มีสิทธิ์เข้าถึงส่วนนี้ (เฉพาะผู้ดูแลระบบและ HR เท่านั้น)\n\nหากต้องการสมัครงาน กรุณาพิมพ์คำว่า **'สมัครงาน'** หรือพิมพ์ **'ดูผลคะแนน'** เพื่อเช็คสถานะของคุณได้เลยครับ"
        
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
        return

    if is_hr:
        conn = None
        try:
            filter_prompt = f"""
            คุณคือ AI ช่วยสกัดเงื่อนไขการค้นหาผู้สมัครงานจากข้อความ HR: "{user_text}"

            ตอบเป็น JSON เท่านั้น:
            {{
                "is_search": true/false,
                "min_experience": 0,
                "max_experience": 0,
                "skill": "ชื่อทักษะหรือตำแหน่ง (ถ้ามี ใส่ N/A ถ้าไม่มี)",
                "education": "สถาบันการศึกษา (ถ้ามี ใส่ N/A ถ้าไม่มี)"
            }}
            """

            messages = [
                {"role": "system", "content": "You output JSON only."},
                {"role": "user", "content": filter_prompt}
            ]
            
            res_json = call_groq_safe(messages, json_mode=True)
            search_criteria = json.loads(res_json)
            
            is_search = search_criteria.get("is_search", False)
            min_exp = parse_float_safe(search_criteria.get("min_experience", 0))
            max_exp = parse_float_safe(search_criteria.get("max_experience", 0))
            target_skill = str(search_criteria.get("skill", "N/A")).strip()
            target_edu = str(search_criteria.get("education", "N/A")).strip()

            if not is_search and min_exp == 0 and max_exp == 0 and target_skill == "N/A" and target_edu == "N/A":
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=SEARCH_GUIDE_TEXT))
                return

            sql = """
            SELECT a.application_id, a.candidate_id, c.full_name, c.email, c.phone,
                   j.position_name as applied_position, a.experience_years, a.skills,
                   a.match_score, a.fit_analysis, a.recommended_position, a.pdf_url, a.portfolio_url,
                   e.employee_id
            FROM applications a
            JOIN candidates c ON a.candidate_id = c.candidate_id
            JOIN job_positions j ON a.position_id = j.position_id
            LEFT JOIN employees e ON a.application_id = e.application_id
            WHERE 1=1
            """
            params = []

            if min_exp > 0 and max_exp == min_exp:
                sql += " AND a.experience_years = %s"
                params.append(min_exp)
            else:
                if min_exp > 0:
                    sql += " AND a.experience_years >= %s"
                    params.append(min_exp)
                if max_exp > 0:
                    sql += " AND a.experience_years <= %s"
                    params.append(max_exp)

            if target_skill != "N/A" and target_skill != "":
                sql += " AND (a.skills LIKE %s OR j.position_name LIKE %s OR a.recommended_position LIKE %s)"
                params.append(f"%{target_skill}%")
                params.append(f"%{target_skill}%")
                params.append(f"%{target_skill}%")

            if target_edu != "N/A" and target_edu != "":
                sql += " AND (a.skills LIKE %s OR c.full_name LIKE %s)"
                params.append(f"%{target_edu}%")
                params.append(f"%{target_edu}%")

            sql += " ORDER BY a.experience_years DESC LIMIT 5"

            conn = get_db_connection()
            with conn.cursor() as cursor:
                cursor.execute("SET NAMES utf8mb4;")
                cursor.execute(sql, tuple(params))
                candidates = cursor.fetchall()

            if not candidates:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=SEARCH_GUIDE_TEXT))
            else:
                reply_text = f"🎯 **พบผู้สมัคร ({len(candidates)} ราย)**\n"
                reply_text += "━━━━━━━━━━━━━━━━━━\n"
                
                for idx, c in enumerate(candidates, 1):
                    emp_str = f" [รหัส: {c.get('employee_id')}]" if c.get('employee_id') else ""
                    reply_text += f"**{idx}. {c.get('full_name', 'ไม่ระบุ')}**{emp_str} ({c.get('experience_years', 0)} ปี)\n"
                    reply_text += f"• ตำแหน่ง: {c.get('applied_position', '-')}\n"
                    reply_text += f"• Match Score: {c.get('match_score', 'N/A')}\n"
                    reply_text += f"• ติดต่อ: {c.get('phone', '-')} | {c.get('email', '-')}\n"
                    
                    raw_pdf = c.get('pdf_url')
                    pdf_link = f"{BASE_URL}/resumes/{urllib.parse.quote(raw_pdf, safe='/')}" if raw_pdf else "ไม่มีไฟล์"
                    reply_text += f"🔗 เรซูเม่: {pdf_link}\n"

                    raw_port = c.get('portfolio_url')
                    if raw_port:
                        port_link = f"{BASE_URL}/resumes/{urllib.parse.quote(raw_port, safe='/')}"
                        reply_text += f"🎨 พอร์ตโฟลิโอ: {port_link}\n"
                        
                    reply_text += "-------------------\n"

                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_text.strip()))

        except Exception as e:
            print(f"❌ Search Exception: {e}")
            line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text=f"❌ เกิดข้อผิดพลาดในการเชื่อมต่อ กรุณาลองใหม่อีกครั้งครับ\n\n{SEARCH_GUIDE_TEXT}")
            )
        finally:
            if conn:
                conn.close()
        return

    default_msg = (
        "สวัสดีครับ 👋 คุณสามารถใช้บริการสั่งงานได้ดังนี้:\n\n"
        "1️⃣ พิมพ์ **'สมัครงาน'** เพื่อส่งเรซูเม่สมัครงาน\n"
        "2️⃣ พิมพ์ **'ดูผลคะแนน'** เพื่อเช็คสถานะและคะแนนประเมินของคุณ\n"
        "3️⃣ พิมพ์ **'รายงานตัว'** เพื่อเข้าสู่ระบบรายงานตัว (สำหรับผู้ผ่านสัมภาษณ์)\n"
        "4️⃣ พิมพ์ **'ติดต่อผู้ดูแล'** เพื่อสลับโหมดพูดคุยกับเจ้าหน้าที่โดยตรง"
    )
    line_bot_api.reply_message(event.reply_token, TextSendMessage(text=default_msg))


# =========================================================
# REST API & HR Web Dashboard Services
# =========================================================

class HRLoginData(BaseModel):
    username: str
    password: str

class EvaluationData(BaseModel):
    evaluator_name: Optional[str] = "กรรมการ/HR"
    role: Optional[str] = "กรรมการ"
    score: Optional[Union[float, int]] = 0.0
    score_job_knowledge: Optional[Union[float, int]] = Field(0.0, alias="scoreJobKnowledge")
    score_problem_solving: Optional[Union[float, int]] = Field(0.0, alias="scoreProblemSolving")
    score_communication: Optional[Union[float, int]] = Field(0.0, alias="scoreCommunication")
    score_culture_fit: Optional[Union[float, int]] = Field(0.0, alias="scoreCultureFit")
    score_adaptability: Optional[Union[float, int]] = Field(0.0, alias="scoreAdaptability")
    notes: Optional[str] = ""
    status: Optional[str] = "รอเรียกสัมภาษณ์"
    reporting_date: Optional[str] = None
    probation_salary: Optional[Union[float, int]] = Field(0.0, alias="probationSalary")
    permanent_salary: Optional[Union[float, int]] = Field(0.0, alias="permanentSalary")
    announce_immediately: Optional[bool] = False

    class Config:
        populate_by_name = True

class ProbationData(BaseModel):
    evaluator_name: Optional[str] = "ผู้ประเมินทดลองงาน"
    role: Optional[str] = "ผู้บังคับบัญชา"
    probation_score: Optional[Union[float, int]] = 0.0
    score_work_quality: Optional[Union[float, int]] = Field(0.0, alias="scoreWorkQuality")
    score_productivity: Optional[Union[float, int]] = Field(0.0, alias="scoreProductivity")
    score_attendance: Optional[Union[float, int]] = Field(0.0, alias="scoreAttendance")
    score_teamwork: Optional[Union[float, int]] = Field(0.0, alias="scoreTeamwork")
    score_learning_agility: Optional[Union[float, int]] = Field(0.0, alias="scoreLearningAgility")
    notes: Optional[str] = ""

    class Config:
        populate_by_name = True

class StatusUpdateData(BaseModel):
    status: Optional[str] = None
    reporting_date: Optional[str] = None

class ScheduleData(BaseModel):
    interview_date: Optional[str] = ""
    interview_time: Optional[str] = ""
    location: Optional[str] = ""
    interviewers: Optional[str] = ""
    notes: Optional[str] = ""
    status: Optional[str] = "ส่งนัดหมายสัมภาษณ์แล้ว"

class AnnounceData(BaseModel):
    status: Optional[str] = None
    reporting_date: Optional[str] = None
    probation_salary: Optional[Union[float, int]] = 0.0
    permanent_salary: Optional[Union[float, int]] = 0.0

class JobAnnouncementData(BaseModel):
    title: str
    department: Optional[str] = ""
    vacancies: Optional[int] = 1
    salary: Optional[str] = "ตามตกลง"
    location: Optional[str] = ""
    qualifications: Optional[str] = ""
    description: Optional[str] = ""
    contact: Optional[str] = ""
    send_line_oa: Optional[bool] = True

class ReportingLoginData(BaseModel):
    username: str
    password: str

class ReportingSubmitData(BaseModel):
    candidate_id: int
    username: str
    password: str
    id_card_number: Optional[str] = ""
    address: Optional[str] = ""
    emergency_contact: Optional[str] = ""
    bank_name: Optional[str] = ""
    bank_account: Optional[str] = ""

class OnboardingCheckData(BaseModel):
    candidate_id: int


# =========================================================
# Job Announcement View & PDF Download Routes
# =========================================================

@app.get("/jobs/announcement/{job_id}", response_class=HTMLResponse)
def render_job_announcement_pdf(job_id: int):
    """หน้าเว็บแสดงใบประกาศรับสมัครงาน ปรับแก้ CSS บังคับสี กรอบ และแนวตั้งตอนพิมพ์/บันทึก PDF"""
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT position_name, department, vacancies, salary_range, location, qualifications, description, contact, created_at
                FROM job_positions WHERE position_id = %s
            """, (job_id,))
            job = cursor.fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="ไม่พบข้อมูลประกาศงาน")
    finally:
        conn.close()

    job_title = job['position_name'] or 'ชื่อตำแหน่งงาน'
    department = job['department'] or '-'
    vacancies = job['vacancies'] if job['vacancies'] is not None else 1
    salary = job['salary_range'] if (job['salary_range'] and job['salary_range'].strip()) else 'ตามตกลง'
    location = job['location'] or '-'
    qualifications = job['qualifications'] or '-'
    description = job['description'] or '-'
    contact = job['contact'] or 'สแกน QR Code ด้านข้างเพื่อสมัครผ่าน LINE OA'

    html_content = f"""<!DOCTYPE html>
<html lang="th">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>เปิดรับสมัครงาน - {job_title}</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Sarabun:wght@300;400;500;600;700;800&display=swap');
        
        * {{
            -webkit-print-color-adjust: exact !important;
            print-color-adjust: exact !important;
        }}
        
        body {{
            font-family: 'Sarabun', sans-serif;
            background-color: #f1f5f9;
        }}

        .poster-paper {{
            background: #ffffff !important;
            border: 6px solid #1e293b !important;
            border-radius: 12px !important;
            padding: 2rem !important;
            box-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.1);
        }}

        @page {{
            size: A4 portrait;
            margin: 1cm;
        }}

        @media print {{
            .no-print {{ display: none !important; }}
            body {{
                background: white !important;
                padding: 0 !important;
                margin: 0 !important;
            }}
            .poster-paper {{
                border: 6px solid #1e293b !important;
                box-shadow: none !important;
                width: 100% !important;
                max-width: 100% !important;
                padding: 1.5rem !important;
                page-break-inside: avoid;
            }}
            .badge-red {{
                background-color: #f43f5e !important;
                color: #ffffff !important;
            }}
            .footer-dark {{
                background-color: #1e293b !important;
                color: #ffffff !important;
            }}
        }}
    </style>
</head>
<body class="p-4 sm:p-8 min-h-screen flex flex-col items-center justify-center">

    <div class="max-w-2xl w-full space-y-4">
        <div class="flex justify-end gap-2 no-print">
            <button onclick="window.print()" class="px-4 py-2 bg-indigo-600 hover:bg-indigo-700 text-white rounded-lg text-xs font-bold transition flex items-center gap-2 shadow">
                <i class="fa-solid fa-print"></i> พิมพ์ / ดาวน์โหลดใบประกาศ (PDF)
            </button>
        </div>

        <div class="poster-paper" id="posterArea">
            <div class="text-center border-b-2 border-dashed border-slate-300 pb-4">
                <h1 class="text-3xl font-extrabold text-slate-900 tracking-wider">Little pig speak non stop</h1>
                <span class="inline-block bg-rose-500 badge-red text-white px-4 py-1 rounded-full text-xs font-bold mt-2">เปิดรับสมัครงาน</span>
            </div>

            <div class="my-4 space-y-3">
                <div class="text-2xl font-bold text-indigo-600">{job_title}</div>
                <div class="text-sm font-semibold text-slate-600">
                    แผนก: <span class="text-slate-800">{department}</span> | รับจำนวน: <span class="text-indigo-600">{vacancies}</span> อัตรา
                </div>

                <div class="pt-2">
                    <h4 class="text-xs font-bold text-slate-700 uppercase">อัตราเงินเดือน</h4>
                    <p class="text-sm text-slate-600 font-medium">{salary}</p>
                </div>

                <div>
                    <h4 class="text-xs font-bold text-slate-700 uppercase">สถานที่ปฏิบัติงาน</h4>
                    <p class="text-sm text-slate-600 font-medium">{location}</p>
                </div>

                <div>
                    <h4 class="text-xs font-bold text-slate-700 uppercase">คุณสมบัติ</h4>
                    <p class="text-xs text-slate-600 whitespace-pre-line leading-relaxed">{qualifications}</p>
                </div>

                <div>
                    <h4 class="text-xs font-bold text-slate-700 uppercase">รายละเอียดงาน</h4>
                    <p class="text-xs text-slate-600 whitespace-pre-line leading-relaxed">{description}</p>
                </div>
            </div>

            <div class="bg-slate-800 footer-dark text-white p-4 rounded-xl flex items-center justify-between gap-4 shadow-sm">
                <div class="space-y-1 text-left flex-1">
                    <strong class="text-indigo-200 text-xs sm:text-sm block">สนใจสมัครหรือสอบถามเพิ่มเติม:</strong>
                    <div class="text-xs font-medium text-slate-200 leading-relaxed whitespace-pre-line">
                        {contact}
                    </div>
                </div>
                
                <div class="shrink-0 text-center bg-white p-2 rounded-lg shadow-md border border-slate-200">
                    <img src="https://api.qrserver.com/v1/create-qr-code/?size=200x200&data=https://line.me/R/ti/p/@129xxjio" alt="สแกนผ่าน LINE" class="w-20 h-20 sm:w-24 sm:h-24 object-contain mx-auto rounded">
                    <span class="text-[10px] font-bold text-emerald-700 block mt-1"><i class="fa-brands fa-line text-emerald-500"></i> สแกนผ่าน LINE</span>
                </div>
            </div>
        </div>
    </div>

</body>
</html>"""
    return HTMLResponse(content=html_content)


# =========================================================
# HR Departments & Job Announcement API Endpoints
# =========================================================

@app.get("/api/departments")
def get_departments_list():
    """ ดึงข้อมูลรายการแผนกทั้งหมดจากตาราง departments โดยตรง """
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT department_id, department_name FROM departments ORDER BY department_name ASC")
            departments = cursor.fetchall()
            return departments
    finally:
        conn.close()


@app.get("/api/jobs/announcements")
def get_job_announcements(status: Optional[str] = "active"):
    """ ดึงรายการประกาศงานที่เปิดรับสมัคร พร้อมแนบ URL ลิงก์ใบประกาศ PDF """
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            sql = """
            SELECT position_id as id, position_name as title, position_name as job_title,
                   department, vacancies, salary_range as salary, location,
                   qualifications, description, contact, is_active,
                   DATE_FORMAT(created_at, '%%Y-%%m-%%d') as created_at
            FROM job_positions
            """
            if status == "active":
                sql += " WHERE is_active = TRUE"
            sql += " ORDER BY position_id DESC"
            cursor.execute(sql)
            jobs = cursor.fetchall()
            
            for job in jobs:
                pdf_link = f"{BASE_URL}/jobs/announcement/{job['id']}"
                job["pdf_url"] = pdf_link
                job["announcement_url"] = pdf_link
                
            return jobs
    finally:
        conn.close()


@app.post("/api/jobs/announcement")
def create_job_announcement(data: JobAnnouncementData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            dept_name = data.department.strip() if data.department else ""
            
            if dept_name:
                cursor.execute("""
                INSERT INTO departments (department_name) 
                VALUES (%s) 
                ON DUPLICATE KEY UPDATE department_name=VALUES(department_name);
                """, (dept_name,))

            sql = """
            INSERT INTO job_positions (position_name, department, vacancies, salary_range, location, qualifications, description, contact, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE)
            ON DUPLICATE KEY UPDATE
                department=VALUES(department),
                vacancies=VALUES(vacancies),
                salary_range=VALUES(salary_range),
                location=VALUES(location),
                qualifications=VALUES(qualifications),
                description=VALUES(description),
                contact=VALUES(contact),
                is_active=TRUE
            """
            cursor.execute(sql, (
                data.title.strip(),
                dept_name,
                data.vacancies or 1,
                data.salary.strip() or "ตามตกลง",
                data.location.strip(),
                data.qualifications.strip(),
                data.description.strip(),
                data.contact.strip()
            ))
            job_id = cursor.lastrowid
        conn.commit()

        if data.send_line_oa:
            pdf_view_url = f"{BASE_URL}/jobs/announcement/{job_id}"
            
            flex_message = FlexSendMessage(
                alt_text=f"📢 เปิดรับสมัครงานใหม่: {data.title}",
                contents={
                    "type": "bubble",
                    "body": {
                        "type": "box",
                        "layout": "vertical",
                        "contents": [
                            {"type": "text", "text": "📢 เปิดรับสมัครงานใหม่", "weight": "bold", "color": "#1DB446", "size": "sm"},
                            {"type": "text", "text": data.title, "weight": "bold", "size": "xl", "margin": "md"},
                            {"type": "text", "text": f"แผนก: {data.department or '-'} ({data.vacancies} อัตรา)", "size": "xs", "color": "#888888", "margin": "xs"},
                            {"type": "text", "text": f"เงินเดือน: {data.salary}", "size": "sm", "margin": "sm"}
                        ]
                    },
                    "footer": {
                        "type": "box",
                        "layout": "vertical",
                        "contents": [
                            {
                                "type": "button",
                                "action": {
                                    "type": "uri",
                                    "label": "📄 โหลดใบประกาศรับสมัคร (PDF)",
                                    "uri": pdf_view_url
                                },
                                "style": "primary",
                                "color": "#5A42EC"
                            }
                        ]
                    }
                }
            )
            
            for hr_id in HR_USER_IDS:
                try:
                    line_bot_api.push_message(hr_id, flex_message)
                except Exception as line_err:
                    print(f"⚠️ LINE Announcement Flex Push Error: {line_err}")

        return {
            "status": "success",
            "message": "สร้างประกาศรับสมัครงานและส่ง Flex Message เข้า LINE เรียบร้อยแล้ว",
            "job_id": job_id
        }
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"เกิดข้อผิดพลาดในการบันทึกประกาศงาน: {str(e)}")
    finally:
        conn.close()


# =========================================================
# HR Authentication Services (Login / Logout)
# =========================================================

@app.get("/login", response_class=HTMLResponse)
def render_login_page():
    if os.path.exists("login.html"):
        with open("login.html", "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>ไม่พบไฟล์ login.html ใน Directory เดียวกับ app.py</h1>"


@app.post("/api/hr/login")
def hr_login_api(data: HRLoginData, response: Response):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT token_id, line_user_id 
                FROM hr_one_time_tokens 
                WHERE username = %s AND password = %s AND is_used = FALSE AND expires_at > NOW()
                """,
                (data.username.strip(), data.password.strip())
            )
            token = cursor.fetchone()
            
            if not token:
                raise HTTPException(status_code=401, detail="Username/Password ไม่ถูกต้อง หรือ รหัสหมดอายุ/ถูกใช้งานไปแล้ว")
            
            line_user_id = token['line_user_id']
            if line_user_id not in HR_USER_IDS:
                raise HTTPException(status_code=403, detail="⛔ LINE User ID ของคุณไม่มีสิทธิ์เข้าใช้งานระบบ HR Dashboard")

            cursor.execute("UPDATE hr_one_time_tokens SET is_used = TRUE WHERE token_id = %s", (token['token_id'],))

            session_token = secrets.token_hex(32)
            expires_at = datetime.datetime.now() + datetime.timedelta(hours=12)

            cursor.execute(
                "INSERT INTO hr_sessions (session_token, line_user_id, expires_at) VALUES (%s, %s, %s)",
                (session_token, line_user_id, expires_at)
            )
            conn.commit()

            response.set_cookie(
                key="hr_session", 
                value=session_token, 
                max_age=43200, # 12 ชั่วโมง
                httponly=True
            )
            
            return {"status": "success", "message": "เข้าสู่ระบบสำเร็จ"}
    finally:
        conn.close()


@app.post("/api/hr/logout")
def hr_logout_api(response: Response, hr_session: Optional[str] = Cookie(None)):
    if hr_session:
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("DELETE FROM hr_sessions WHERE session_token = %s", (hr_session,))
            conn.commit()
        finally:
            conn.close()
            
    response.delete_cookie("hr_session")
    return {"status": "success", "message": "ออกจากระบบเรียบร้อยแล้ว"}


@app.get("/dashboard", response_class=HTMLResponse)
def render_dashboard(hr_session: Optional[str] = Cookie(None)):
    if not hr_session:
        return RedirectResponse(url="/login", status_code=302)
        
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT line_user_id FROM hr_sessions WHERE session_token = %s AND expires_at > NOW()",
                (hr_session,)
            )
            session = cursor.fetchone()
            if not session or session['line_user_id'] not in HR_USER_IDS:
                return RedirectResponse(url="/login", status_code=302)
    finally:
        conn.close()

    if os.path.exists("dashboard.html"):
        with open("dashboard.html", "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>ไม่พบไฟล์ dashboard.html ใน Directory เดียวกับ app.py</h1>"


# =========================================================
# Onboarding & Reporting Portal Services
# =========================================================

@app.post("/onboarding-check")
def check_onboarding_status(data: OnboardingCheckData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, a.status, a.reporting_date,
                       c.full_name, c.email, c.phone, c.line_user_id,
                       j.position_name as applied_position,
                       co.reporting_status, co.id_card_number, co.address, co.emergency_contact, co.bank_name, co.bank_account
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
                WHERE c.candidate_id = %s OR a.application_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (data.candidate_id, data.candidate_id)
            )
            cand = cursor.fetchone()

        if not cand:
            raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้สมัครในระบบ")

        allowed_statuses = ["ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", "รับเข้าทำงาน", "พนักงานประจำ", "รายงานตัวเรียบร้อยแล้ว", "ทดลองงาน"]
        if cand.get("status") not in allowed_statuses and cand.get("reporting_status") != "รายงานตัวเรียบร้อยแล้ว":
            raise HTTPException(
                status_code=403, 
                detail=f"ท่านยังไม่มีสิทธิ์เข้าใช้งานหน้ารายงานตัว (สถานะปัจจุบัน: {cand.get('status')})"
            )

        return {
            "status": "success",
            "candidate": cand
        }
    finally:
        conn.close()


@app.post("/report")
def submit_onboarding_report(data: ReportingSubmitData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, a.position_id, a.status, a.reporting_date,
                       c.line_user_id, c.full_name, j.position_name as applied_position,
                       co.reporting_status
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
                WHERE c.candidate_id = %s OR a.application_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (data.candidate_id, data.candidate_id)
            )
            candidate = cursor.fetchone()

            if not candidate:
                raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้สมัคร")

            allowed_statuses = [
                "ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", 
                "รับเข้าทำงาน", "พนักงานประจำ", "ส่งนัดหมายสัมภาษณ์แล้ว", "ทดลองงาน"
            ]
            if candidate.get("status") not in allowed_statuses and candidate.get("reporting_status") != "รายงานตัวเรียบร้อยแล้ว":
                raise HTTPException(status_code=403, detail=f"ท่านไม่มีสิทธิ์รายงานตัว (สถานะปัจจุบัน: {candidate.get('status')})")

            now_dt = datetime.datetime.now()
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            today_date_str = now_dt.strftime("%Y-%m-%d")

            app_id = candidate.get("application_id")
            pos_id = candidate.get("position_id")
            reporting_date_to_save = candidate.get("reporting_date") or today_date_str

            cursor.execute(
                """
                INSERT INTO candidate_onboardings (application_id, id_card_number, address, emergency_contact, bank_name, bank_account, reporting_status, reported_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'รายงานตัวเรียบร้อยแล้ว', %s)
                ON DUPLICATE KEY UPDATE 
                    id_card_number=VALUES(id_card_number),
                    address=VALUES(address),
                    emergency_contact=VALUES(emergency_contact),
                    bank_name=VALUES(bank_name),
                    bank_account=VALUES(bank_account),
                    reporting_status='รายงานตัวเรียบร้อยแล้ว',
                    reported_at=VALUES(reported_at)
                """,
                (
                    app_id,
                    data.id_card_number.strip(),
                    data.address.strip(),
                    data.emergency_contact.strip(),
                    data.bank_name.strip(),
                    data.bank_account.strip(),
                    now_str
                )
            )

            cursor.execute(
                "UPDATE applications SET status = 'ทดลองงาน', reporting_date = %s WHERE application_id = %s",
                (reporting_date_to_save, app_id)
            )

            # 🔒 ตรวจสอบจำนวนผู้สมัครที่เข้าสู่สถานะทดลองงาน หากครบอัตราแล้วให้ปิดประกาศงานอัตโนมัติ
            if pos_id:
                check_and_deactivate_job_position(cursor, pos_id)

        conn.commit()

        line_user_id = candidate.get('line_user_id')
        if line_user_id:
            try:
                line_msg = (
                    f"✅ **ยืนยันการบันทึกข้อมูลรายงานตัวเรียบร้อยแล้ว!**\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"👤 **ผู้สมัคร:** {candidate.get('full_name')}\n"
                    f"💼 **ตำแหน่ง:** {candidate.get('applied_position')}\n"
                    f"📅 **วันที่รายงานตัว:** {reporting_date_to_save}\n"
                    f"📌 **สถานะใหม่:** ทดลองงาน\n"
                    f"🕒 **เวลาที่บันทึก:** {now_str}\n\n"
                    f"ทางทีมงาน HR ได้รับข้อมูลการรายงานตัวของท่านเรียบร้อยแล้ว แล้วพบกันในวันเริ่มงานครับ! 🎉"
                )
                line_bot_api.push_message(line_user_id, TextSendMessage(text=line_msg))
            except Exception as line_err:
                print(f"⚠️ LINE Notification Error on Reporting: {line_err}")

        return {
            "status": "success",
            "message": "บันทึกข้อมูลการรายงานตัวเรียบร้อยแล้ว (สถานะปรับเป็นทดลองงาน)",
            "reporting_date": reporting_date_to_save
        }
    finally:
        conn.close()


@app.get("/reporting", response_class=HTMLResponse)
def render_reporting_page():
    html_content = """<!DOCTYPE html>
<html lang="th">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>ระบบรายงานตัวเข้าทำงาน (Candidate Onboarding)</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Sarabun:wght@300;400;500;600;700&display=swap');
        body { font-family: 'Sarabun', sans-serif; }
    </style>
</head>
<body class="bg-slate-100 text-slate-800 min-h-screen flex flex-col justify-between">

    <header class="bg-indigo-900 text-white shadow-md">
        <div class="max-w-4xl mx-auto px-6 py-4 flex items-center justify-between">
            <div class="flex items-center space-x-3">
                <i class="fa-solid fa-user-check text-2xl text-emerald-400"></i>
                <div>
                    <h1 class="text-xl font-bold tracking-wide">ระบบรายงานตัวเข้าทำงาน</h1>
                    <p class="text-xs text-indigo-200">Candidate Onboarding Portal (เฉพาะผู้ผ่านสัมภาษณ์)</p>
                </div>
            </div>
            <span class="bg-emerald-500/20 border border-emerald-400 text-emerald-300 text-xs px-3 py-1 rounded-full font-semibold">
                <i class="fa-solid fa-shield-halved mr-1"></i> เฉพาะผู้ผ่านสัมภาษณ์
            </span>
        </div>
    </header>

    <main class="max-w-2xl mx-auto w-full p-4 my-8 flex-grow">
        <div id="loginCard" class="bg-white rounded-2xl shadow-xl border border-slate-200 p-8 space-y-6">
            <div class="text-center space-y-2">
                <div class="inline-flex p-4 bg-indigo-50 text-indigo-600 rounded-full mb-2">
                    <i class="fa-solid fa-lock text-3xl"></i>
                </div>
                <h2 class="text-2xl font-bold text-slate-800">เข้าสู่ระบบรายงานตัว</h2>
                <p class="text-xs text-slate-500">กรุณากรอก Username และ Password ที่ได้รับจากระบบ LINE OA</p>
            </div>

            <div id="loginError" class="hidden p-3 bg-red-50 border border-red-200 text-red-700 text-xs rounded-lg font-semibold flex items-center gap-2">
                <i class="fa-solid fa-circle-exclamation text-red-500 text-base"></i>
                <span id="loginErrorText">ข้อมูลเข้าสู่ระบบไม่ถูกต้อง</span>
            </div>

            <form onsubmit="handleLogin(event)" class="space-y-4">
                <div>
                    <label class="block text-xs font-bold text-slate-600 uppercase mb-1">
                        <i class="fa-solid fa-user text-indigo-600 mr-1"></i> Username
                    </label>
                    <input type="text" id="inputUsername" required placeholder="เช่น emp_12341" class="w-full border border-slate-300 rounded-lg p-3 text-sm font-semibold focus:ring-2 focus:ring-indigo-500 outline-none">
                </div>

                <div>
                    <label class="block text-xs font-bold text-slate-600 uppercase mb-1">
                        <i class="fa-solid fa-key text-indigo-600 mr-1"></i> Password
                    </label>
                    <input type="password" id="inputPassword" required placeholder="รหัสผ่าน 6 หลัก" class="w-full border border-slate-300 rounded-lg p-3 text-sm font-semibold focus:ring-2 focus:ring-indigo-500 outline-none">
                </div>

                <button type="submit" id="btnLogin" class="w-full bg-indigo-600 hover:bg-indigo-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition flex items-center justify-center gap-2">
                    <i class="fa-solid fa-right-to-bracket"></i> เข้าสู่ระบบ
                </button>
            </form>
        </div>

        <div id="reportingCard" class="hidden bg-white rounded-2xl shadow-xl border border-slate-200 p-8 space-y-6">
            <div class="flex justify-between items-start border-b border-slate-100 pb-4">
                <div>
                    <span class="text-xs font-bold text-indigo-600 uppercase tracking-wider">Candidate Profile</span>
                    <h2 id="candFullName" class="text-2xl font-bold text-slate-800">-</h2>
                    <p id="candAppliedPos" class="text-sm font-semibold text-emerald-600">-</p>
                </div>
                <span id="candReportBadge" class="px-3 py-1 bg-amber-100 text-amber-800 border border-amber-200 text-xs font-bold rounded-full">
                    ⏳ ยังไม่ได้รายงานตัว
                </span>
            </div>

            <div class="grid grid-cols-2 gap-3 bg-slate-50 p-4 rounded-xl text-xs text-slate-700 border border-slate-200">
                <div><strong>📧 อีเมล:</strong> <span id="candEmail">-</span></div>
                <div><strong>📞 เบอร์โทร:</strong> <span id="candPhone">-</span></div>
                <div class="col-span-2"><strong>📅 กำหนดการรายงานตัว:</strong> <span id="candReportDate" class="text-indigo-700 font-bold">-</span></div>
                <div id="divEmpId" class="col-span-2 hidden"><strong>🆔 รหัสพนักงาน:</strong> <span id="candEmpId" class="text-emerald-700 font-bold">-</span></div>
            </div>

            <form id="reportingForm" onsubmit="handleReportingSubmit(event)" class="space-y-4">
                <h3 class="font-bold text-slate-800 text-sm border-b border-slate-100 pb-2 flex items-center gap-2">
                    <i class="fa-solid fa-file-pen text-indigo-600"></i> กรอกข้อมูลสำหรับการรายงานตัวเข้าทำงาน
                </h3>

                <div>
                    <label class="block text-xs font-bold text-slate-600 mb-1">เลขประจำตัวประชาชน (13 หลัก) <span class="text-red-500">*</span></label>
                    <input type="text" id="inputIdCard" maxlength="13" required placeholder="เช่น 1100200300400" class="w-full border border-slate-300 rounded-lg p-2.5 text-sm font-semibold focus:ring-2 focus:ring-indigo-500">
                </div>

                <div>
                    <label class="block text-xs font-bold text-slate-600 mb-1">ที่อยู่ปัจจุบัน <span class="text-red-500">*</span></label>
                    <textarea id="inputAddress" rows="3" required placeholder="บ้านเลขที่, ถนน, แขวง/ตำบล, เขต/อำเภอ, จังหวัด, รหัสไปรษณีย์" class="w-full border border-slate-300 rounded-lg p-2.5 text-sm focus:ring-2 focus:ring-indigo-500"></textarea>
                </div>

                <div>
                    <label class="block text-xs font-bold text-slate-600 mb-1">บุคคลที่ติดต่อได้กรณีฉุกเฉิน (ชื่อ-นามสกุล, ความสัมพันธ์, เบอร์โทร) <span class="text-red-500">*</span></label>
                    <input type="text" id="inputEmergency" required placeholder="เช่น นางสมศรี (มารดา) 081-999-8888" class="w-full border border-slate-300 rounded-lg p-2.5 text-sm focus:ring-2 focus:ring-indigo-500">
                </div>

                <div class="grid grid-cols-2 gap-3">
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">ชื่อธนาคาร <span class="text-red-500">*</span></label>
                        <select id="selectBankName" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm font-semibold focus:ring-2 focus:ring-indigo-500">
                            <option value="">-- เลือกธนาคาร --</option>
                            <option value="ธนาคารกสิกรไทย">ธนาคารกสิกรไทย (KBANK)</option>
                            <option value="ธนาคารไทยพาณิชย์">ธนาคารไทยพาณิชย์ (SCB)</option>
                            <option value="ธนาคารกรุงเทพ">ธนาคารกรุงเทพ (BBL)</option>
                            <option value="ธนาคารกรุงไทย">ธนาคารกรุงไทย (KTB)</option>
                            <option value="ธนาคารกรุงศรีอยุธยา">ธนาคารกรุงศรีอยุธยา (BAY)</option>
                            <option value="ธนาคารทหารไทยธนชาต">ธนาคารทหารไทยธนชาต (ttb)</option>
                            <option value="อื่นๆ">อื่นๆ</option>
                        </select>
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">เลขที่บัญชีธนาคาร <span class="text-red-500">*</span></label>
                        <input type="text" id="inputBankAccount" required placeholder="เช่น 123-4-56789-0" class="w-full border border-slate-300 rounded-lg p-2.5 text-sm font-semibold focus:ring-2 focus:ring-indigo-500">
                    </div>
                </div>

                <button type="submit" id="btnSubmitReport" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition flex items-center justify-center gap-2">
                    <i class="fa-solid fa-paper-plane"></i> ยืนยันการส่งข้อมูลรายงานตัว
                </button>
            </form>
        </div>

        <div id="successCard" class="hidden bg-white rounded-2xl shadow-xl border border-emerald-100 p-8 text-center space-y-4">
            <div class="inline-flex p-4 bg-emerald-100 text-emerald-600 rounded-full">
                <i class="fa-solid fa-circle-check text-4xl"></i>
            </div>
            <h2 class="text-2xl font-bold text-slate-800">บันทึกข้อมูลรายงานตัวสำเร็จ!</h2>
            <p class="text-sm text-slate-600">ขอบคุณสำหรับการกรอกข้อมูลรายงานตัว ระบบได้ทำการปรับสถานะของคุณเป็น "ทดลองงาน" เรียบร้อยแล้ว</p>
            <div class="pt-2">
                <span class="inline-block px-4 py-2 bg-emerald-50 border border-emerald-200 text-emerald-800 rounded-lg font-bold text-xs">
                    <i class="fa-solid fa-check-double mr-1"></i> สถานะปัจจุบัน: ทดลองงาน
                </span>
            </div>
        </div>

    </main>

    <footer class="bg-slate-900 text-slate-400 text-center text-xs py-4">
        Smart HR Recruitment & Candidate Onboarding System &copy; 2026
    </footer>

    <script>
        let currentCandidate = null;
        let isSubmitting = false;

        async function handleLogin(e) {
            e.preventDefault();
            const username = document.getElementById('inputUsername').value.trim();
            const password = document.getElementById('inputPassword').value.trim();
            const errorDiv = document.getElementById('loginError');
            const errorText = document.getElementById('loginErrorText');

            errorDiv.classList.add('hidden');

            try {
                const res = await fetch('/api/reporting/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ username, password })
                });

                const data = await res.json();
                if (!res.ok) {
                    errorText.innerText = data.detail || 'เข้าสู่ระบบไม่สำเร็จ';
                    errorDiv.classList.remove('hidden');
                    return;
                }

                currentCandidate = data.candidate;
                showReportingForm();
            } catch (err) {
                errorText.innerText = 'เกิดข้อผิดพลาดในการเชื่อมต่อเครือข่าย';
                errorDiv.classList.remove('hidden');
            }
        }

        function showReportingForm() {
            document.getElementById('loginCard').classList.add('hidden');
            document.getElementById('reportingCard').classList.remove('hidden');

            document.getElementById('candFullName').innerText = currentCandidate.full_name || '-';
            document.getElementById('candAppliedPos').innerText = `ตำแหน่ง: ${currentCandidate.applied_position || '-'}`;
            document.getElementById('candEmail').innerText = currentCandidate.email || '-';
            document.getElementById('candPhone').innerText = currentCandidate.phone || '-';
            document.getElementById('candReportDate').innerText = currentCandidate.reporting_date || 'ตามนัดหมายบริษัท';

            if (currentCandidate.employee_id) {
                document.getElementById('divEmpId').classList.remove('hidden');
                document.getElementById('candEmpId').innerText = currentCandidate.employee_id;
            }

            if (currentCandidate.id_card_number) document.getElementById('inputIdCard').value = currentCandidate.id_card_number;
            if (currentCandidate.address) document.getElementById('inputAddress').value = currentCandidate.address;
            if (currentCandidate.emergency_contact) document.getElementById('inputEmergency').value = currentCandidate.emergency_contact;
            if (currentCandidate.bank_name) document.getElementById('selectBankName').value = currentCandidate.bank_name;
            if (currentCandidate.bank_account) document.getElementById('inputBankAccount').value = currentCandidate.bank_account;

            if (currentCandidate.reporting_status === 'รายงานตัวเรียบร้อยแล้ว' || currentCandidate.status === 'ทดลองงาน') {
                document.getElementById('reportingCard').classList.add('hidden');
                document.getElementById('successCard').classList.remove('hidden');
            }
        }

        async function handleReportingSubmit(e) {
            e.preventDefault();

            if (!currentCandidate || isSubmitting) return;
            isSubmitting = true;

            const btn = document.getElementById('btnSubmitReport');
            const formElements = document.querySelectorAll('#reportingForm input, #reportingForm select, #reportingForm textarea, #btnSubmitReport');

            formElements.forEach(el => el.disabled = true);
            btn.className = 'w-full bg-slate-400 text-white font-bold py-3.5 rounded-lg shadow-lg cursor-not-allowed flex items-center justify-center gap-2';
            btn.innerHTML = '<i class="fa-solid fa-spinner animate-spin"></i> กำลังบันทึกข้อมูล...';

            const payload = {
                candidate_id: currentCandidate.candidate_id,
                username: currentCandidate.username,
                password: currentCandidate.password,
                id_card_number: document.getElementById('inputIdCard').value.trim(),
                address: document.getElementById('inputAddress').value.trim(),
                emergency_contact: document.getElementById('inputEmergency').value.trim(),
                bank_name: document.getElementById('selectBankName').value.trim(),
                bank_account: document.getElementById('inputBankAccount').value.trim()
            };

            try {
                const res = await fetch('/api/reporting/submit', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });

                const data = await res.json();
                if (!res.ok) {
                    alert('เกิดข้อผิดพลาด: ' + (data.detail || 'ไม่สามารถบันทึกข้อมูลได้'));
                    
                    isSubmitting = false;
                    formElements.forEach(el => el.disabled = false);
                    btn.className = 'w-full bg-emerald-600 hover:bg-emerald-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition flex items-center justify-center gap-2';
                    btn.innerHTML = '<i class="fa-solid fa-paper-plane"></i> ยืนยันการส่งข้อมูลรายงานตัว';
                    return;
                }

                document.getElementById('reportingCard').classList.add('hidden');
                document.getElementById('successCard').classList.remove('hidden');
            } catch (err) {
                alert('เกิดข้อผิดพลาดในการเชื่อมต่อเครือข่าย');
                
                isSubmitting = false;
                formElements.forEach(el => el.disabled = false);
                btn.className = 'w-full bg-emerald-600 hover:bg-emerald-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition flex items-center justify-center gap-2';
                btn.innerHTML = '<i class="fa-solid fa-paper-plane"></i> ยืนยันการส่งข้อมูลรายงานตัว';
            }
        }
    </script>
</body>
</html>"""
    return HTMLResponse(content=html_content)


@app.post("/api/reporting/login")
def candidate_reporting_login(data: ReportingLoginData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, a.status, a.reporting_date,
                       c.line_user_id, c.full_name, c.email, c.phone,
                       j.position_name as applied_position,
                       e.username, e.password, e.employee_id,
                       co.id_card_number, co.address, co.emergency_contact, co.bank_name, co.bank_account, co.reporting_status, co.reported_at
                FROM employees e
                JOIN applications a ON e.application_id = a.application_id
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
                WHERE e.username = %s AND e.password = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (data.username.strip(), data.password.strip())
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=401, detail="Username หรือ Password ไม่ถูกต้อง")

            allowed_statuses = ["ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", "รับเข้าทำงาน", "พนักงานประจำ", "รายงานตัวเรียบร้อยแล้ว", "ทดลองงาน"]
            if candidate.get("status") not in allowed_statuses and candidate.get("reporting_status") != "รายงานตัวเรียบร้อยแล้ว":
                raise HTTPException(
                    status_code=403, 
                    detail="ขออภัย เฉพาะผู้สมัครที่มีสถานะ 'ผ่านสัมภาษณ์' เท่านั้นที่มีสิทธิ์เข้าใช้งานหน้ารายงานตัว"
                )

            return {
                "status": "success",
                "candidate": candidate
            }
    finally:
        conn.close()


@app.post("/api/reporting/submit")
def candidate_reporting_submit(data: ReportingSubmitData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, a.position_id, a.status, a.reporting_date,
                       c.line_user_id, c.full_name, j.position_name as applied_position,
                       co.reporting_status
                FROM employees e
                JOIN applications a ON e.application_id = a.application_id
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
                WHERE (c.candidate_id = %s OR a.application_id = %s) AND e.username = %s AND e.password = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (data.candidate_id, data.candidate_id, data.username.strip(), data.password.strip())
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=401, detail="การยืนยันตัวตนไม่ถูกต้อง")

            allowed_statuses = [
                "ผ่านการสัมภาษณ์", "ผ่านสัมภาษณ์", "ผ่าน", 
                "รับเข้าทำงาน", "พนักงานประจำ", "ส่งนัดหมายสัมภาษณ์แล้ว", "ทดลองงาน"
            ]
            if candidate.get("status") not in allowed_statuses and candidate.get("reporting_status") != "รายงานตัวเรียบร้อยแล้ว":
                raise HTTPException(status_code=403, detail=f"ท่านไม่มีสิทธิ์รายงานตัว (สถานะปัจจุบัน: {candidate.get('status')})")

            now_dt = datetime.datetime.now()
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            today_date_str = now_dt.strftime("%Y-%m-%d")

            app_id = candidate.get("application_id")
            pos_id = candidate.get("position_id")
            reporting_date_to_save = candidate.get("reporting_date") or today_date_str

            cursor.execute(
                """
                INSERT INTO candidate_onboardings (application_id, id_card_number, address, emergency_contact, bank_name, bank_account, reporting_status, reported_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'รายงานตัวเรียบร้อยแล้ว', %s)
                ON DUPLICATE KEY UPDATE 
                    id_card_number=VALUES(id_card_number),
                    address=VALUES(address),
                    emergency_contact=VALUES(emergency_contact),
                    bank_name=VALUES(bank_name),
                    bank_account=VALUES(bank_account),
                    reporting_status='รายงานตัวเรียบร้อยแล้ว',
                    reported_at=VALUES(reported_at)
                """,
                (
                    app_id,
                    data.id_card_number.strip(),
                    data.address.strip(),
                    data.emergency_contact.strip(),
                    data.bank_name.strip(),
                    data.bank_account.strip(),
                    now_str
                )
            )

            cursor.execute(
                "UPDATE applications SET status = 'ทดลองงาน', reporting_date = %s WHERE application_id = %s",
                (reporting_date_to_save, app_id)
            )

            # 🔒 ตรวจสอบจำนวนผู้สมัครที่เข้าสู่สถานะทดลองงาน หากครบอัตราแล้วให้ปิดประกาศงานอัตโนมัติ
            if pos_id:
                check_and_deactivate_job_position(cursor, pos_id)

        conn.commit()

        line_user_id = candidate.get('line_user_id')
        if line_user_id:
            try:
                line_msg = (
                    f"✅ **ยืนยันการบันทึกข้อมูลรายงานตัวเรียบร้อยแล้ว!**\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"👤 **ผู้สมัคร:** {candidate.get('full_name')}\n"
                    f"💼 **ตำแหน่ง:** {candidate.get('applied_position')}\n"
                    f"📅 **วันที่รายงานตัว:** {reporting_date_to_save}\n"
                    f"📌 **สถานะใหม่:** ทดลองงาน\n"
                    f"🕒 **เวลาที่บันทึก:** {now_str}\n\n"
                    f"ทางทีมงาน HR ได้รับข้อมูลการรายงานตัวของท่านเรียบร้อยแล้ว แล้วพบกันในวันเริ่มงานครับ! 🎉"
                )
                line_bot_api.push_message(line_user_id, TextSendMessage(text=line_msg))
            except Exception as line_err:
                print(f"⚠️ LINE Notification Error on Reporting: {line_err}")

        return {
            "status": "success",
            "message": "บันทึกข้อมูลการรายงานตัวเรียบร้อยแล้ว (สถานะปรับเป็นทดลองงาน)",
            "reporting_date": reporting_date_to_save
        }
    finally:
        conn.close()


@app.get("/api/positions")
def get_positions():
    """ ดึงทุกตำแหน่งงานในระบบ (ทั้ง active และ inactive) เพื่อให้ HR ใช้กรองข้อมูลผู้สมัครย้อนหลังใน Dashboard ได้ครบถ้วน """
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT position_name FROM job_positions ORDER BY position_name ASC")
            rows = cursor.fetchall()
    finally:
        conn.close()
    
    db_positions = [r['position_name'] for r in rows if r.get('position_name')]
    combined = sorted(list(set(JOB_POSITIONS + db_positions)))
    return combined


@app.get("/api/candidates", dependencies=[Depends(verify_hr_access)])
def get_candidate_list(position: Optional[str] = None):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            sql = """
            SELECT a.application_id as candidate_id, a.application_id, a.candidate_id as real_candidate_id,
                   c.full_name, c.email, c.phone, j.position_name as applied_position, a.status,
                   a.match_score, a.fit_analysis, a.recommended_position, a.reporting_date,
                   a.probation_salary, a.permanent_salary, a.pdf_url, a.portfolio_url,
                   s.interview_date, s.interview_time, s.location, s.interviewers,
                   e.employee_id, e.username, e.password, e.probation_score, e.probation_comment,
                   co.reporting_status,
                   (SELECT AVG(score) FROM evaluations WHERE application_id = a.application_id AND eval_stage = 'INTERVIEW') as interview_score,
                   (SELECT notes FROM evaluations WHERE application_id = a.application_id AND eval_stage = 'INTERVIEW' ORDER BY evaluation_id DESC LIMIT 1) as interview_comment
            FROM applications a
            JOIN candidates c ON a.candidate_id = c.candidate_id
            JOIN job_positions j ON a.position_id = j.position_id
            LEFT JOIN interview_schedules s ON a.application_id = s.application_id
            LEFT JOIN employees e ON a.application_id = e.application_id
            LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
            """
            params = []
            if position and position != "ALL":
                sql += " WHERE j.position_name = %s"
                params.append(position)

            sql += " ORDER BY a.application_id ASC"
            cursor.execute(sql, tuple(params))
            candidates = cursor.fetchall()
    finally:
        conn.close()
    
    for c in candidates:
        if c.get('pdf_url'):
            c['resume_url'] = f"{BASE_URL}/resumes/{urllib.parse.quote(c['pdf_url'], safe='/')}"
        else:
            c['resume_url'] = None
            
        if c.get('portfolio_url'):
            c['portfolio_url'] = f"{BASE_URL}/resumes/{urllib.parse.quote(c['portfolio_url'], safe='/')}"
        else:
            c['portfolio_url'] = None

        c['portfolio_comment_page3'] = c.get('interview_comment') or ""
        c['portfolio_comment_page4'] = c.get('probation_comment') or c.get('interview_comment') or ""
            
    return candidates


@app.get("/api/candidates/summary", dependencies=[Depends(verify_hr_access)])
def get_candidates_summary(position: Optional[str] = None):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            sql = """
            SELECT a.application_id as candidate_id, a.application_id, a.candidate_id as real_candidate_id,
                   c.full_name, c.email, c.phone, j.position_name as applied_position, a.experience_years,
                   a.skills, a.match_score, a.fit_analysis, a.recommended_position, a.status, a.reporting_date,
                   a.probation_salary, a.permanent_salary, a.pdf_url, a.portfolio_url,
                   e.employee_id, e.username, e.password, e.probation_score, e.probation_comment,
                   co.reporting_status, co.id_card_number, co.address, co.emergency_contact, co.bank_name, co.bank_account,
                   (SELECT AVG(score) FROM evaluations WHERE application_id = a.application_id AND eval_stage = 'INTERVIEW') as interview_score,
                   (SELECT notes FROM evaluations WHERE application_id = a.application_id AND eval_stage = 'INTERVIEW' ORDER BY evaluation_id DESC LIMIT 1) as interview_comment
            FROM applications a
            JOIN candidates c ON a.candidate_id = c.candidate_id
            JOIN job_positions j ON a.position_id = j.position_id
            LEFT JOIN employees e ON a.application_id = e.application_id
            LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
            """
            params = []
            if position and position != "ALL":
                sql += " WHERE j.position_name = %s"
                params.append(position)
                
            sql += " ORDER BY a.application_id ASC"
            cursor.execute(sql, tuple(params))
            summary_list = cursor.fetchall()

            for c in summary_list:
                cursor.execute(
                    """
                    SELECT e.evaluation_id, e.evaluator_name, e.role, e.eval_stage, e.score, e.status, e.notes, e.created_at,
                           ie.score_job_knowledge, ie.score_problem_solving, ie.score_communication, ie.score_culture_fit, ie.score_adaptability,
                           pe.score_work_quality, pe.score_productivity, pe.score_attendance, pe.score_teamwork, pe.score_learning_agility
                    FROM evaluations e
                    LEFT JOIN interview_evaluations ie ON e.evaluation_id = ie.evaluation_id
                    LEFT JOIN probation_evaluations pe ON e.evaluation_id = pe.evaluation_id
                    WHERE e.application_id = %s 
                    ORDER BY e.created_at ASC
                    """,
                    (c['application_id'],)
                )
                c['evaluations'] = cursor.fetchall()
                c['portfolio_comment_page3'] = c.get('interview_comment') or ""
                c['portfolio_comment_page4'] = c.get('probation_comment') or c.get('interview_comment') or ""
    finally:
        conn.close()

    return summary_list


@app.get("/api/candidates/{candidate_id}", dependencies=[Depends(verify_hr_access)])
def get_candidate_detail(candidate_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            sql = """
            SELECT a.application_id as candidate_id, a.application_id, a.candidate_id as real_candidate_id,
                   c.full_name, c.email, c.phone, c.line_user_id, j.position_name as applied_position, a.experience_years,
                   a.skills, a.match_score, a.fit_analysis, a.recommended_position, a.status, a.reporting_date,
                   a.probation_salary, a.permanent_salary, a.pdf_url, a.portfolio_url,
                   s.interview_date, s.interview_time, s.location, s.interviewers,
                   e.employee_id, e.username, e.password, e.probation_score, e.probation_comment,
                   co.reporting_status, co.id_card_number, co.address, co.emergency_contact, co.bank_name, co.bank_account
            FROM applications a
            JOIN candidates c ON a.candidate_id = c.candidate_id
            JOIN job_positions j ON a.position_id = j.position_id
            LEFT JOIN interview_schedules s ON a.application_id = s.application_id
            LEFT JOIN employees e ON a.application_id = e.application_id
            LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
            WHERE a.application_id = %s OR a.candidate_id = %s
            ORDER BY a.application_id DESC LIMIT 1
            """
            cursor.execute(sql, (candidate_id, candidate_id))
            candidate = cursor.fetchone()
            
            if not candidate:
                raise HTTPException(status_code=404, detail="Candidate not found")
                
            cursor.execute("SELECT company_name, position, duration, description FROM work_histories WHERE candidate_id = %s", (candidate['real_candidate_id'],))
            candidate['work_history'] = cursor.fetchall()
            
            cursor.execute(
                """
                SELECT e.evaluation_id, e.evaluator_name, e.role, e.eval_stage, e.score, e.status, e.notes, e.created_at,
                       ie.score_job_knowledge, ie.score_problem_solving, ie.score_communication, ie.score_culture_fit, ie.score_adaptability,
                       pe.score_work_quality, pe.score_productivity, pe.score_attendance, pe.score_teamwork, pe.score_learning_agility
                FROM evaluations e
                LEFT JOIN interview_evaluations ie ON e.evaluation_id = ie.evaluation_id
                LEFT JOIN probation_evaluations pe ON e.evaluation_id = pe.evaluation_id
                WHERE e.application_id = %s 
                ORDER BY e.created_at ASC
                """, 
                (candidate['application_id'],)
            )
            candidate['evaluations'] = cursor.fetchall()

            candidate['portfolio_comment_page3'] = candidate.get('interview_comment') or ""
            candidate['portfolio_comment_page4'] = candidate.get('probation_comment') or candidate.get('interview_comment') or ""
    finally:
        conn.close()

    return candidate


@app.post("/api/candidates/{candidate_id}/status", dependencies=[Depends(verify_hr_access)])
@app.put("/api/candidates/{candidate_id}/status", dependencies=[Depends(verify_hr_access)])
def update_candidate_status(candidate_id: int, data: StatusUpdateData):
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.position_id, c.line_user_id, c.full_name, j.position_name as applied_position, a.reporting_date 
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                WHERE a.application_id = %s OR a.candidate_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (candidate_id, candidate_id)
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้สมัคร")

            app_id = candidate["application_id"]
            pos_id = candidate.get("position_id")
            new_status = data.status or "รอเรียกสัมภาษณ์"
            rep_date = data.reporting_date or candidate.get("reporting_date")

            cursor.execute(
                "UPDATE applications SET status = %s, reporting_date = %s WHERE application_id = %s",
                (new_status, rep_date, app_id)
            )

            # 🔒 ปิดประกาศรับสมัครอัตโนมัติหาก HR เปลี่ยนสถานะเป็นทดลองงาน หรือ พนักงานประจำ ครบตามโควต้า
            if new_status in ["ทดลองงาน", "พนักงานประจำ", "รายงานตัวเรียบร้อยแล้ว"] and pos_id:
                check_and_deactivate_job_position(cursor, pos_id)

        conn.commit()

        send_line_announcement_message(
            line_user_id=candidate.get('line_user_id'),
            full_name=candidate.get('full_name', 'ผู้สมัคร'),
            applied_pos=candidate.get('applied_position', 'ไม่ระบุ'),
            final_status=new_status,
            reporting_date=rep_date
        )

        return {
            "status": "success",
            "message": f"อัปเดตสถานะเป็น '{new_status}' เรียบร้อยแล้ว",
            "new_status": new_status,
            "reporting_date": rep_date
        }
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        print(f"❌ Status Update Error: {e}")
        raise HTTPException(status_code=500, detail=f"เกิดข้อผิดพลาดในการอัปเดตสถานะ: {str(e)}")
    finally:
        if conn:
            conn.close()


@app.post("/api/candidates/{candidate_id}/schedule", dependencies=[Depends(verify_hr_access)])
def schedule_candidate_interview(candidate_id: int, data: ScheduleData):
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, c.line_user_id, c.full_name, j.position_name as applied_position 
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                WHERE a.application_id = %s OR a.candidate_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (candidate_id, candidate_id)
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้สมัคร")

            app_id = candidate["application_id"]
            
            cursor.execute(
                """
                INSERT INTO interview_schedules (application_id, interview_date, interview_time, location, interviewers, notes, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE 
                    interview_date=VALUES(interview_date),
                    interview_time=VALUES(interview_time),
                    location=VALUES(location),
                    interviewers=VALUES(interviewers),
                    notes=VALUES(notes),
                    status=VALUES(status)
                """,
                (
                    app_id,
                    data.interview_date,
                    data.interview_time,
                    data.location,
                    data.interviewers,
                    data.notes,
                    data.status or "ส่งนัดหมายสัมภาษณ์แล้ว"
                )
            )

            cursor.execute("UPDATE applications SET status = %s WHERE application_id = %s", (data.status or "ส่งนัดหมายสัมภาษณ์แล้ว", app_id))

        conn.commit()

        line_user_id = candidate.get('line_user_id')
        if line_user_id:
            try:
                line_msg = (
                    f"📅 **ประกาศแจ้งนัดหมายสัมภาษณ์งาน**\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"👤 **เรียนคุณ:** {candidate.get('full_name')}\n"
                    f"💼 **ตำแหน่งที่สมัคร:** {candidate.get('applied_position')}\n\n"
                    f"🗓️ **วันที่นัดหมาย:** {data.interview_date}\n"
                    f"⏰ **เวลา:** {data.interview_time} น.\n"
                    f"📍 **สถานที่/ช่องทาง:** {data.location or 'จะแจ้งรายละเอียดให้ทราบอีกครั้ง'}\n"
                    f"👥 **ผู้สัมภาษณ์:** {data.interviewers or '-'}\n"
                )
                if data.notes:
                    line_msg += f"\n📝 **สิ่งที่ต้องเตรียม / ข้อแนะนำ:**\n{data.notes}\n"
                
                line_msg += "\n✨ กรุณาเตรียมตัวให้พร้อมสำหรับการสัมภาษณ์ตามวันและเวลาดังกล่าว ขอให้ท่านโชคดีครับ!"

                line_bot_api.push_message(line_user_id, TextSendMessage(text=line_msg))
            except Exception as line_err:
                print(f"⚠️ LINE Push Notification Error: {line_err}")

        return {
            "status": "success",
            "message": f"บันทึกวันสัมภาษณ์และส่งข้อความประกาศถึงคุณ {candidate.get('full_name')} ผ่าน LINE OA เรียบร้อยแล้ว"
        }
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        print(f"❌ Schedule Save Error: {e}")
        raise HTTPException(status_code=500, detail=f"เกิดข้อผิดพลาดในการบันทึก: {str(e)}")
    finally:
        if conn:
            conn.close()


@app.post("/api/candidates/{candidate_id}/evaluate", dependencies=[Depends(verify_hr_access)])
def save_evaluation(candidate_id: int, data: EvaluationData):
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, c.line_user_id, c.full_name, c.phone, 
                       j.position_name as applied_position, a.status, a.reporting_date,
                       a.probation_salary, a.permanent_salary,
                       e.username, e.password
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN employees e ON a.application_id = e.application_id
                WHERE a.application_id = %s OR a.candidate_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (candidate_id, candidate_id)
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้สมัคร")

            app_id = candidate["application_id"]
            real_cand_id = candidate["candidate_id"]

            announced_statuses = ['ผ่านการสัมภาษณ์', 'ตัวสำรอง', 'ไม่ผ่านสัมภาษณ์', 'ไม่ผ่านการคัดเลือก', 'ผ่าน', 'ไม่ผ่าน', 'รับเข้าทำงาน', 'พนักงานประจำ', 'ไม่ผ่านการทดลองงาน', 'รายงานตัวเรียบร้อยแล้ว', 'ทดลองงาน']
            if candidate.get("status") in announced_statuses:
                raise HTTPException(
                    status_code=400, 
                    detail="ผู้สมัครคนนี้ถูกประกาศผลเรียบร้อยแล้ว ไม่สามารถลงคะแนนประเมินเพิ่มได้"
                )

            cursor.execute(
                "SELECT COUNT(*) as eval_count FROM evaluations WHERE application_id = %s AND eval_stage = 'INTERVIEW'",
                (app_id,)
            )
            count_res = cursor.fetchone()
            eval_count = count_res['eval_count'] if count_res else 0

            if eval_count >= 3:
                raise HTTPException(
                    status_code=400, 
                    detail="ผู้สมัครรายนี้มีผู้ประเมินครบ 3 ท่านแล้ว ไม่สามารถลงคะแนนเพิ่มได้"
                )

            k3 = float(data.score_job_knowledge or 0.0)
            ps = float(data.score_problem_solving or 0.0)
            cm = float(data.score_communication or 0.0)
            cf = float(data.score_culture_fit or 0.0)
            ad = float(data.score_adaptability or 0.0)

            score_val = float(data.score) if data.score is not None else 0.0
            kpi_sum = k3 + ps + cm + cf + ad
            
            if score_val == 0.0 and kpi_sum > 0:
                if kpi_sum <= 25:
                    score_val = kpi_sum * 4
                else:
                    score_val = kpi_sum

            notes_val = data.notes or ""

            sql_eval = """
            INSERT INTO evaluations (application_id, evaluator_name, role, eval_stage, score, status, notes)
            VALUES (%s, %s, %s, 'INTERVIEW', %s, %s, %s)
            """
            cursor.execute(sql_eval, (
                app_id, 
                data.evaluator_name or "กรรมการ/HR", 
                data.role or "กรรมการ",
                score_val,
                data.status or "รอเรียกสัมภาษณ์",
                notes_val
            ))
            
            evaluation_id = cursor.lastrowid

            sql_detail = """
            INSERT INTO interview_evaluations (evaluation_id, score_job_knowledge, score_problem_solving, score_communication, score_culture_fit, score_adaptability)
            VALUES (%s, %s, %s, %s, %s, %s)
            """
            cursor.execute(sql_detail, (evaluation_id, k3, ps, cm, cf, ad))

            cursor.execute(
                "SELECT COUNT(*) as current_count, AVG(score) as avg_score FROM evaluations WHERE application_id = %s AND eval_stage = 'INTERVIEW'",
                (app_id,)
            )
            eval_stat = cursor.fetchone()
            total_eval_count = eval_stat['current_count'] if eval_stat else 1
            avg_score = float(eval_stat['avg_score']) if eval_stat and eval_stat['avg_score'] is not None else score_val

            rep_date = data.reporting_date if (data.reporting_date and data.reporting_date.strip() != "") else candidate.get('reporting_date')
            
            old_prob_sal = float(candidate.get('probation_salary') or 0.0)
            old_perm_sal = float(candidate.get('permanent_salary') or 0.0)

            prob_sal = float(data.probation_salary) if (data.probation_salary is not None and float(data.probation_salary) > 0) else old_prob_sal
            perm_sal = float(data.permanent_salary) if (data.permanent_salary is not None and float(data.permanent_salary) > 0) else old_perm_sal

            auto_announced = False
            final_status = candidate.get('status', 'รอเรียกสัมภาษณ์')

            if total_eval_count >= 3 or data.announce_immediately:
                if avg_score >= 80:
                    final_status = "ผ่านการสัมภาษณ์"
                elif avg_score >= 65:
                    final_status = "ตัวสำรอง"
                else:
                    final_status = "ไม่ผ่านการคัดเลือก"

                un = candidate.get('username')
                pw = candidate.get('password')
                if final_status in ["ผ่านการสัมภาษณ์", "ผ่าน"] and (not un or not pw):
                    un, pw = generate_credentials(real_cand_id, candidate.get('phone'))
                    cursor.execute(
                        """
                        INSERT INTO employees (application_id, candidate_id, username, password, employment_status)
                        VALUES (%s, %s, %s, %s, 'ทดลองงาน')
                        ON DUPLICATE KEY UPDATE application_id=VALUES(application_id), username=VALUES(username), password=VALUES(password)
                        """,
                        (app_id, real_cand_id, un, pw)
                    )

                cursor.execute(
                    "UPDATE applications SET status = %s, reporting_date = %s, probation_salary = %s, permanent_salary = %s WHERE application_id = %s",
                    (final_status, rep_date, prob_sal, perm_sal, app_id)
                )
                auto_announced = True
            else:
                cursor.execute(
                    "UPDATE applications SET reporting_date = %s, probation_salary = %s, permanent_salary = %s WHERE application_id = %s",
                    (rep_date, prob_sal, perm_sal, app_id)
                )

        conn.commit()

        if auto_announced:
            send_line_announcement_message(
                line_user_id=candidate.get('line_user_id'),
                full_name=candidate.get('full_name', 'ผู้สมัคร'),
                applied_pos=candidate.get('applied_position', 'ไม่ระบุ'),
                final_status=final_status,
                reporting_date=rep_date
            )

        return {
            "status": "success", 
            "message": "บันทึกผลการประเมินสัมภาษณ์เรียบร้อยแล้ว", 
            "evaluation_id": evaluation_id,
            "evaluator_count": total_eval_count,
            "average_score": round(avg_score, 2),
            "final_status": final_status,
            "auto_announced": auto_announced,
            "reporting_date": rep_date
        }
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        print(f"❌ Evaluation Save Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            conn.close()


@app.post("/api/candidates/{candidate_id}/probation", dependencies=[Depends(verify_hr_access)])
def save_probation_evaluation(candidate_id: int, data: ProbationData):
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, a.position_id, c.line_user_id, c.full_name, 
                       j.position_name as applied_position, a.status,
                       co.reporting_status, e.employee_id
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN candidate_onboardings co ON a.application_id = co.application_id
                LEFT JOIN employees e ON a.application_id = e.application_id
                WHERE a.application_id = %s OR a.candidate_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (candidate_id, candidate_id)
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้สมัคร")

            app_id = candidate["application_id"]
            real_cand_id = candidate["candidate_id"]
            pos_id = candidate.get("position_id")

            if candidate.get("reporting_status") != "รายงานตัวเรียบร้อยแล้ว" and candidate.get("status") not in ["รายงานตัวเรียบร้อยแล้ว", "ทดลองงาน"]:
                raise HTTPException(
                    status_code=400, 
                    detail=f"ขั้นตอนรายงานตัวต้องมาก่อนขั้นตอนการประเมินทดลองงาน (ผู้สมัครคนนี้ยังไม่ได้ทำเรื่องรายงานตัว สถานะรายงานตัวปัจจุบัน: {candidate.get('reporting_status', 'ยังไม่รายงานตัว')})"
                )

            wq = float(data.score_work_quality or 0.0)
            pr = float(data.score_productivity or 0.0)
            at = float(data.score_attendance or 0.0)
            tw = float(data.score_teamwork or 0.0)
            la = float(data.score_learning_agility or 0.0)

            score_val = float(data.probation_score) if data.probation_score is not None else 0.0
            kpi_sum = wq + pr + at + tw + la

            if score_val == 0.0 and kpi_sum > 0:
                if kpi_sum <= 25:
                    score_val = kpi_sum * 4
                else:
                    score_val = kpi_sum

            notes_val = data.notes.strip() if (data.notes and data.notes.strip()) else ""

            emp_id = candidate.get("employee_id")
            if score_val > 65:
                final_status = "พนักงานประจำ"
                if not emp_id:
                    now_dt = datetime.datetime.now()
                    current_year = now_dt.strftime('%Y')
                    prefix = f"EMP{current_year}"

                    cursor.execute(
                        "SELECT employee_id FROM employees WHERE employee_id LIKE %s ORDER BY employee_id DESC LIMIT 1",
                        (f"{prefix}%",)
                    )
                    last_emp = cursor.fetchone()

                    if last_emp and last_emp.get("employee_id"):
                        last_number = int(last_emp["employee_id"].replace(prefix, ""))
                        next_number = last_number + 1
                    else:
                        next_number = 1
                    emp_id = f"{prefix}{next_number:04d}"
            else:
                final_status = "ไม่ผ่านการทดลองงาน"

            cursor.execute(
                """
                INSERT INTO evaluations (application_id, evaluator_name, role, eval_stage, score, status, notes)
                VALUES (%s, %s, %s, 'PROBATION', %s, %s, %s)
                """,
                (
                    app_id, 
                    data.evaluator_name or "ผู้ประเมินทดลองงาน", 
                    data.role or "ผู้บังคับบัญชา",
                    score_val,
                    final_status,
                    f"[ประเมินทดลองงาน] {notes_val}"
                )
            )
            evaluation_id = cursor.lastrowid

            cursor.execute(
                """
                INSERT INTO probation_evaluations (evaluation_id, score_work_quality, score_productivity, score_attendance, score_teamwork, score_learning_agility)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (evaluation_id, wq, pr, at, tw, la)
            )

            cursor.execute(
                """
                UPDATE employees 
                SET probation_score = %s, probation_comment = %s, employment_status = %s, employee_id = %s
                WHERE application_id = %s
                """,
                (score_val, notes_val, final_status, emp_id, app_id)
            )

            cursor.execute("UPDATE applications SET status = %s WHERE application_id = %s", (final_status, app_id))

            # 🔒 เช็คปิดประกาศรับสมัครงาน
            if pos_id:
                check_and_deactivate_job_position(cursor, pos_id)

        conn.commit()

        send_line_announcement_message(
            line_user_id=candidate.get('line_user_id'),
            full_name=candidate.get('full_name', 'ผู้สมัคร'),
            applied_pos=candidate.get('applied_position', 'ไม่ระบุ'),
            final_status=final_status,
            employee_id=emp_id
        )

        return {
            "status": "success", 
            "message": "บันทึกผลการประเมินทดลองงานเรียบร้อยแล้ว", 
            "evaluation_id": evaluation_id,
            "probation_score": score_val,
            "final_status": final_status,
            "employee_id": emp_id,
            "probation_comment": notes_val
        }
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        print(f"❌ Probation Save Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            conn.close()


@app.post("/api/candidates/{candidate_id}/announce", dependencies=[Depends(verify_hr_access)])
def announce_candidate_result(candidate_id: int, data: Optional[AnnounceData] = None):
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.application_id, a.candidate_id, a.position_id, c.line_user_id, c.full_name, c.phone,
                       j.position_name as applied_position, a.status, a.reporting_date,
                       a.probation_salary, a.permanent_salary,
                       e.username, e.password
                FROM applications a
                JOIN candidates c ON a.candidate_id = c.candidate_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN employees e ON a.application_id = e.application_id
                WHERE a.application_id = %s OR a.candidate_id = %s
                ORDER BY a.application_id DESC LIMIT 1
                """,
                (candidate_id, candidate_id)
            )
            candidate = cursor.fetchone()
            if not candidate:
                raise HTTPException(status_code=404, detail="Candidate not found")

            app_id = candidate["application_id"]
            real_cand_id = candidate["candidate_id"]
            pos_id = candidate.get("position_id")

            final_reporting_date = candidate.get('reporting_date')
            if data and data.reporting_date:
                final_reporting_date = data.reporting_date

            old_prob_sal = float(candidate.get('probation_salary') or 0.0)
            old_perm_sal = float(candidate.get('permanent_salary') or 0.0)

            prob_sal = float(data.probation_salary) if (data and data.probation_salary is not None and float(data.probation_salary) > 0) else old_prob_sal
            perm_sal = float(data.permanent_salary) if (data and data.permanent_salary is not None and float(data.permanent_salary) > 0) else old_perm_sal

            if data and data.status:
                final_status = data.status
            else:
                cursor.execute(
                    "SELECT COUNT(*) as current_count, AVG(score) as avg_score FROM evaluations WHERE application_id = %s AND eval_stage = 'INTERVIEW'",
                    (app_id,)
                )
                eval_stat = cursor.fetchone()
                avg_score = float(eval_stat['avg_score']) if eval_stat and eval_stat['avg_score'] is not None else 0.0

                if avg_score >= 80:
                    final_status = "ผ่านการสัมภาษณ์"
                elif avg_score >= 65:
                    final_status = "ตัวสำรอง"
                else:
                    final_status = "ไม่ผ่านการคัดเลือก"

            un = candidate.get('username')
            pw = candidate.get('password')
            if final_status in ["ผ่านการสัมภาษณ์", "ผ่าน"] and (not un or not pw):
                un, pw = generate_credentials(real_cand_id, candidate.get('phone'))
                cursor.execute(
                    """
                    INSERT INTO employees (application_id, candidate_id, username, password, employment_status)
                    VALUES (%s, %s, %s, %s, 'ทดลองงาน')
                    ON DUPLICATE KEY UPDATE application_id=VALUES(application_id), username=VALUES(username), password=VALUES(password)
                    """,
                    (app_id, real_cand_id, un, pw)
                )

            cursor.execute(
                "UPDATE applications SET status = %s, reporting_date = %s, probation_salary = %s, permanent_salary = %s WHERE application_id = %s", 
                (final_status, final_reporting_date, prob_sal, perm_sal, app_id)
            )

            # 🔒 ตรวจสอบสถานะและสั่งปิดประกาศหากเป็นสถานะทดลองงาน/พนักงานประจำ
            if final_status in ["ทดลองงาน", "พนักงานประจำ", "รายงานตัวเรียบร้อยแล้ว"] and pos_id:
                check_and_deactivate_job_position(cursor, pos_id)

        conn.commit()

        send_line_announcement_message(
            line_user_id=candidate.get('line_user_id'),
            full_name=candidate.get('full_name', 'ผู้สมัคร'),
            applied_pos=candidate.get('applied_position', 'ไม่ระบุ'),
            final_status=final_status,
            reporting_date=final_reporting_date
        )

        return {
            "status": "success",
            "message": "ประกาศผลและส่งข้อความแจ้งเตือนผู้สมัครทาง LINE OA เรียบร้อยแล้ว",
            "final_status": final_status,
            "reporting_date": final_reporting_date
        }
    except HTTPException as http_ex:
        raise http_ex
    except Exception as e:
        print(f"❌ Announce Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            conn.close()

# =========================================================
# Employee Profile Edit Portal Models & Routes
# =========================================================

class EmployeeProfileLoginData(BaseModel):
    username: str
    password: str

class EmployeeProfileUpdateData(BaseModel):
    emp_db_id: int
    candidate_id: int
    application_id: int
    phone: str
    email: str
    address: str
    emergency_contact: str
    bank_name: str
    bank_account: str
    new_username: Optional[str] = ""
    new_password: Optional[str] = ""


@app.post("/api/employee/profile/login")
def employee_profile_login(data: EmployeeProfileLoginData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT e.emp_db_id, e.employee_id, e.candidate_id, e.application_id,
                       e.username, e.password, e.employment_status,
                       c.full_name, c.phone, c.email,
                       j.position_name as applied_position,
                       co.address, co.emergency_contact, co.bank_name, co.bank_account
                FROM employees e
                JOIN candidates c ON e.candidate_id = c.candidate_id
                JOIN applications a ON e.application_id = a.application_id
                JOIN job_positions j ON a.position_id = j.position_id
                LEFT JOIN candidate_onboardings co ON e.application_id = co.application_id
                WHERE e.username = %s AND e.password = %s
                ORDER BY e.emp_db_id DESC LIMIT 1
                """,
                (data.username.strip(), data.password.strip())
            )
            emp = cursor.fetchone()
            if not emp:
                raise HTTPException(status_code=401, detail="Username หรือ Password ไม่ถูกต้อง")

            return {
                "status": "success",
                "employee": emp
            }
    finally:
        conn.close()


@app.post("/api/employee/profile/update")
def employee_profile_update(data: EmployeeProfileUpdateData):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE candidates SET phone = %s, email = %s WHERE candidate_id = %s",
                (data.phone.strip(), data.email.strip(), data.candidate_id)
            )

            cursor.execute(
                """
                INSERT INTO candidate_onboardings (application_id, address, emergency_contact, bank_name, bank_account)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE 
                    address=VALUES(address),
                    emergency_contact=VALUES(emergency_contact),
                    bank_name=VALUES(bank_name),
                    bank_account=VALUES(bank_account)
                """,
                (data.application_id, data.address.strip(), data.emergency_contact.strip(), data.bank_name.strip(), data.bank_account.strip())
            )

            if data.new_username and data.new_username.strip():
                cursor.execute(
                    "UPDATE employees SET username = %s WHERE emp_db_id = %s",
                    (data.new_username.strip(), data.emp_db_id)
                )

            if data.new_password and data.new_password.strip():
                cursor.execute(
                    "UPDATE employees SET password = %s WHERE emp_db_id = %s",
                    (data.new_password.strip(), data.emp_db_id)
                )

        conn.commit()
        return {"status": "success", "message": "อัปเดตข้อมูลส่วนตัวเรียบร้อยแล้ว!"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"เกิดข้อผิดพลาดในการบันทึกข้อมูล: {str(e)}")
    finally:
        conn.close()


@app.get("/employee/profile", response_class=HTMLResponse)
def render_employee_profile_page():
    html_content = """<!DOCTYPE html>
<html lang="th">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>ระบบแก้ไขข้อมูลส่วนตัวพนักงาน</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Sarabun:wght@300;400;500;600;700&display=swap');
        body { font-family: 'Sarabun', sans-serif; }
    </style>
</head>
<body class="bg-slate-100 text-slate-800 min-h-screen flex flex-col justify-between">

    <header class="bg-indigo-900 text-white shadow-md">
        <div class="max-w-4xl mx-auto px-6 py-4 flex items-center justify-between">
            <div class="flex items-center space-x-3">
                <i class="fa-solid fa-id-card text-2xl text-amber-400"></i>
                <div>
                    <h1 class="text-xl font-bold tracking-wide">แก้ไขข้อมูลส่วนตัวพนักงาน</h1>
                    <p class="text-xs text-indigo-200">Employee Profile Portal</p>
                </div>
            </div>
            <button id="btnLogout" onclick="location.reload()" class="hidden bg-red-500/20 hover:bg-red-500/30 border border-red-400 text-red-200 text-xs px-3 py-1.5 rounded-lg transition">
                <i class="fa-solid fa-right-from-bracket mr-1"></i> ออกจากระบบ
            </button>
        </div>
    </header>

    <main class="max-w-2xl mx-auto w-full p-4 my-8 flex-grow">
        <!-- LOGIN CARD -->
        <div id="loginCard" class="bg-white rounded-2xl shadow-xl border border-slate-200 p-8 space-y-6">
            <div class="text-center space-y-2">
                <div class="inline-flex p-4 bg-indigo-50 text-indigo-600 rounded-full mb-2">
                    <i class="fa-solid fa-user-lock text-3xl"></i>
                </div>
                <h2 class="text-2xl font-bold text-slate-800">เข้าสู่ระบบพนักงาน</h2>
                <p class="text-xs text-slate-500">กรุณากรอก Username และ Password ของคุณ</p>
            </div>

            <div id="loginError" class="hidden p-3 bg-red-50 border border-red-200 text-red-700 text-xs rounded-lg font-semibold flex items-center gap-2">
                <i class="fa-solid fa-circle-exclamation text-red-500 text-base"></i>
                <span id="loginErrorText">ข้อมูลเข้าสู่ระบบไม่ถูกต้อง</span>
            </div>

            <form onsubmit="handleLogin(event)" class="space-y-4">
                <div>
                    <label class="block text-xs font-bold text-slate-600 uppercase mb-1">Username</label>
                    <input type="text" id="inputUsername" required class="w-full border border-slate-300 rounded-lg p-3 text-sm font-semibold focus:ring-2 focus:ring-indigo-500 outline-none">
                </div>
                <div>
                    <label class="block text-xs font-bold text-slate-600 uppercase mb-1">Password</label>
                    <input type="password" id="inputPassword" required class="w-full border border-slate-300 rounded-lg p-3 text-sm font-semibold focus:ring-2 focus:ring-indigo-500 outline-none">
                </div>
                <button type="submit" class="w-full bg-indigo-600 hover:bg-indigo-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition">
                    เข้าสู่ระบบ
                </button>
            </form>
        </div>

        <!-- PROFILE EDIT CARD -->
        <div id="profileCard" class="hidden bg-white rounded-2xl shadow-xl border border-slate-200 p-8 space-y-6">
            
            <!-- SUCCESS ALERT BANNER -->
            <div id="successAlert" class="hidden p-4 bg-emerald-50 border border-emerald-200 text-emerald-800 rounded-xl font-semibold flex items-center justify-between shadow-sm">
                <div class="flex items-center gap-3">
                    <div class="bg-emerald-500 text-white p-2 rounded-full flex items-center justify-center w-8 h-8">
                        <i class="fa-solid fa-check text-sm"></i>
                    </div>
                    <div>
                        <h4 class="font-bold text-sm text-emerald-900">บันทึกข้อมูลเรียบร้อยแล้ว!</h4>
                        <p class="text-xs text-emerald-600 font-normal">ข้อมูลส่วนตัวของคุณถูกอัปเดตลงในระบบเรียบร้อยแล้วครับ</p>
                    </div>
                </div>
                <button onclick="document.getElementById('successAlert').classList.add('hidden')" class="text-emerald-500 hover:text-emerald-700 p-1">
                    <i class="fa-solid fa-xmark text-lg"></i>
                </button>
            </div>

            <!-- Readonly info -->
            <div class="bg-slate-50 p-4 rounded-xl border border-slate-200 space-y-2 text-xs">
                <div class="flex justify-between">
                    <span class="font-bold text-slate-500">🔒 รหัสพนักงาน:</span>
                    <span id="txtEmpId" class="font-bold text-indigo-600">-</span>
                </div>
                <div class="flex justify-between">
                    <span class="font-bold text-slate-500">🔒 ชื่อ-นามสกุล:</span>
                    <span id="txtFullName" class="font-bold text-slate-800">-</span>
                </div>
                <div class="flex justify-between">
                    <span class="font-bold text-slate-500">🔒 ตำแหน่ง:</span>
                    <span id="txtPosition" class="font-bold text-slate-800">-</span>
                </div>
                <div class="flex justify-between">
                    <span class="font-bold text-slate-500">🔒 สถานะ:</span>
                    <span id="txtStatus" class="font-bold text-emerald-600">-</span>
                </div>
                <div class="flex justify-between pt-1 border-t border-slate-200">
                    <span class="font-bold text-slate-500">🔑 รหัสผ่านปัจจุบัน (เดิม):</span>
                    <span id="txtOldPassword" class="font-bold text-amber-600">-</span>
                </div>
            </div>

            <form onsubmit="handleUpdate(event)" class="space-y-4">
                <h3 class="font-bold text-slate-800 text-sm border-b pb-2 text-indigo-600">✏️ ข้อมูลการติดต่อ</h3>
                <div class="grid grid-cols-2 gap-3">
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">เบอร์โทรศัพท์</label>
                        <input type="text" id="inputPhone" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">อีเมล</label>
                        <input type="email" id="inputEmail" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm">
                    </div>
                </div>
                <div>
                    <label class="block text-xs font-bold text-slate-600 mb-1">ที่อยู่ปัจจุบัน</label>
                    <textarea id="inputAddress" rows="2" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm"></textarea>
                </div>

                <h3 class="font-bold text-slate-800 text-sm border-b pb-2 text-indigo-600 pt-2">✏️ ข้อมูลผู้ติดต่อฉุกเฉิน & ธนาคาร</h3>
                <div>
                    <label class="block text-xs font-bold text-slate-600 mb-1">ผู้ติดต่อฉุกเฉิน</label>
                    <input type="text" id="inputEmergency" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm">
                </div>
                <div class="grid grid-cols-2 gap-3">
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">ชื่อธนาคาร</label>
                        <input type="text" id="inputBankName" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">เลขที่บัญชี</label>
                        <input type="text" id="inputBankAccount" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm">
                    </div>
                </div>

                <h3 class="font-bold text-slate-800 text-sm border-b pb-2 text-amber-600 pt-2">🔑 บัญชีผู้ใช้งาน & เปลี่ยนรหัสผ่าน</h3>
                <div>
                    <label class="block text-xs font-bold text-slate-600 mb-1">Username (ชื่อผู้ใช้งาน)</label>
                    <input type="text" id="inputNewUsername" required class="w-full border border-slate-300 rounded-lg p-2.5 text-sm font-semibold bg-amber-50/30">
                </div>
                
                <div class="grid grid-cols-2 gap-3">
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">รหัสผ่านใหม่ (หากไม่เปลี่ยนให้เว้นว่าง)</label>
                        <div class="relative">
                            <input type="password" id="inputNewPassword" placeholder="รหัสผ่านใหม่" class="w-full border border-slate-300 rounded-lg p-2.5 pr-10 text-sm">
                            <button type="button" onclick="togglePasswordVisibility('inputNewPassword', 'iconEye1')" class="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600">
                                <i id="iconEye1" class="fa-solid fa-eye"></i>
                            </button>
                        </div>
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-600 mb-1">ยืนยันรหัสผ่านใหม่</label>
                        <div class="relative">
                            <input type="password" id="inputConfirmPassword" placeholder="ยืนยันรหัสผ่านใหม่" class="w-full border border-slate-300 rounded-lg p-2.5 pr-10 text-sm">
                            <button type="button" onclick="togglePasswordVisibility('inputConfirmPassword', 'iconEye2')" class="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600">
                                <i id="iconEye2" class="fa-solid fa-eye"></i>
                            </button>
                        </div>
                    </div>
                </div>

                <button type="submit" id="btnUpdate" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition flex items-center justify-center gap-2">
                    <i class="fa-solid fa-floppy-disk"></i> บันทึกการเปลี่ยนแปลง
                </button>
            </form>
        </div>
    </main>

    <footer class="bg-slate-900 text-slate-400 text-center text-xs py-4">
        Smart HR Recruitment & Employee Portal &copy; 2026
    </footer>

    <script>
        let currentEmp = null;

        function togglePasswordVisibility(inputId, iconId) {
            const input = document.getElementById(inputId);
            const icon = document.getElementById(iconId);
            if (input.type === 'password') {
                input.type = 'text';
                icon.classList.remove('fa-eye');
                icon.classList.add('fa-eye-slash');
            } else {
                input.type = 'password';
                icon.classList.remove('fa-eye-slash');
                icon.classList.add('fa-eye');
            }
        }

        async function handleLogin(e) {
            e.preventDefault();
            const username = document.getElementById('inputUsername').value.trim();
            const password = document.getElementById('inputPassword').value.trim();

            const res = await fetch('/api/employee/profile/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username, password })
            });

            const data = await res.json();
            if (!res.ok) {
                document.getElementById('loginErrorText').innerText = data.detail || 'เข้าสู่ระบบไม่สำเร็จ';
                document.getElementById('loginError').classList.remove('hidden');
                return;
            }

            currentEmp = data.employee;
            showProfileForm();
        }

        function showProfileForm() {
            document.getElementById('loginCard').classList.add('hidden');
            document.getElementById('profileCard').classList.remove('hidden');
            document.getElementById('btnLogout').classList.remove('hidden');

            document.getElementById('txtEmpId').innerText = currentEmp.employee_id || '-';
            document.getElementById('txtFullName').innerText = currentEmp.full_name || '-';
            document.getElementById('txtPosition').innerText = currentEmp.applied_position || '-';
            document.getElementById('txtStatus').innerText = currentEmp.employment_status || '-';
            document.getElementById('txtOldPassword').innerText = currentEmp.password || '-';

            document.getElementById('inputPhone').value = currentEmp.phone || '';
            document.getElementById('inputEmail').value = currentEmp.email || '';
            document.getElementById('inputAddress').value = currentEmp.address || '';
            document.getElementById('inputEmergency').value = currentEmp.emergency_contact || '';
            document.getElementById('inputBankName').value = currentEmp.bank_name || '';
            document.getElementById('inputBankAccount').value = currentEmp.bank_account || '';
            document.getElementById('inputNewUsername').value = currentEmp.username || '';
        }

        async function handleUpdate(e) {
            e.preventDefault();
            
            const newPassword = document.getElementById('inputNewPassword').value.trim();
            const confirmPassword = document.getElementById('inputConfirmPassword').value.trim();

            if (newPassword !== confirmPassword) {
                alert('❌ รหัสผ่านใหม่และรหัสผ่านยืนยันไม่ตรงกัน กรุณาตรวจสอบอีกครั้งครับ');
                document.getElementById('inputConfirmPassword').focus();
                return;
            }

            const btn = document.getElementById('btnUpdate');
            const alertDiv = document.getElementById('successAlert');
            
            alertDiv.classList.add('hidden');
            
            btn.disabled = true;
            btn.className = 'w-full bg-slate-400 text-white font-bold py-3.5 rounded-lg shadow-lg cursor-not-allowed flex items-center justify-center gap-2';
            btn.innerHTML = '<i class="fa-solid fa-spinner animate-spin"></i> กำลังบันทึกข้อมูล...';

            const payload = {
                emp_db_id: currentEmp.emp_db_id,
                candidate_id: currentEmp.candidate_id,
                application_id: currentEmp.application_id,
                phone: document.getElementById('inputPhone').value.trim(),
                email: document.getElementById('inputEmail').value.trim(),
                address: document.getElementById('inputAddress').value.trim(),
                emergency_contact: document.getElementById('inputEmergency').value.trim(),
                bank_name: document.getElementById('inputBankName').value.trim(),
                bank_account: document.getElementById('inputBankAccount').value.trim(),
                new_username: document.getElementById('inputNewUsername').value.trim(),
                new_password: newPassword
            };

            try {
                const res = await fetch('/api/employee/profile/update', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });

                const data = await res.json();
                if (res.ok) {
                    alertDiv.classList.remove('hidden');
                    alertDiv.scrollIntoView({ behavior: 'smooth', block: 'center' });

                    if (payload.new_username) {
                        currentEmp.username = payload.new_username;
                    }
                    if (newPassword) {
                        currentEmp.password = newPassword;
                        document.getElementById('txtOldPassword').innerText = newPassword;
                    }

                    document.getElementById('inputNewPassword').value = '';
                    document.getElementById('inputConfirmPassword').value = '';
                } else {
                    alert('❌ เกิดข้อผิดพลาด: ' + (data.detail || 'ไม่สามารถบันทึกข้อมูลได้'));
                }
            } catch (err) {
                alert('❌ เกิดข้อผิดพลาดในการเชื่อมต่อเครือข่าย');
            } finally {
                btn.disabled = false;
                btn.className = 'w-full bg-emerald-600 hover:bg-emerald-700 text-white font-bold py-3.5 rounded-lg shadow-lg transition flex items-center justify-center gap-2';
                btn.innerHTML = '<i class="fa-solid fa-floppy-disk"></i> บันทึกการเปลี่ยนแปลง';
            }
        }
    </script>
</body>
</html>"""
    return HTMLResponse(content=html_content)
