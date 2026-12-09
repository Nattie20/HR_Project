import os
import random
import smtplib
import time
from email.message import EmailMessage

import pandas as pd
from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr

app = FastAPI(title="Salary Lookup & Verification")

# في الإنتاج الداخلي على شبكة الشركة حدد الدومين أو الـ IP الفعلي بدلاً من "*"
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

EXCEL_PATH = os.getenv("EXCEL_PATH", "salaries.xlsx")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin123")

# إعدادات إيميل الشركة (Microsoft 365)
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.office365.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
FROM_EMAIL = os.getenv("FROM_EMAIL", SMTP_USER or "hr@company.com")

# لو بيانات SMTP مش متسجلة هيشتغل تلقائياً في وضع التجربة ويطبع الرسائل في التيرمنال
TEST_MODE = os.getenv("TEST_MODE", "auto").strip().lower()

OTP_TTL_SECONDS = 300  # صلاحية الكود 5 دقائق
MAX_OTP_ATTEMPTS = 5

# تخزين مؤقت لأكواد التحقق في الذاكرة (شغّلي السيرفر بـ 1 worker)
otp_store: dict[str, dict] = {}


class EmailRequest(BaseModel):
    email: EmailStr


class VerifyRequest(BaseModel):
    email: EmailStr
    code: str


def is_test_mode() -> bool:
    if TEST_MODE in {"1", "true", "yes"}:
        return True
    if TEST_MODE in {"0", "false", "no"}:
        return False
    return not (SMTP_USER and SMTP_PASSWORD)


def load_employees_df() -> pd.DataFrame:
    if not os.path.exists(EXCEL_PATH):
        raise FileNotFoundError("ملف المرتبات غير مرفوع بعد. ارفعي ملف .xlsx من صفحة الأدمن أولاً.")

    df = pd.read_excel(EXCEL_PATH)
    df.columns = [str(c).strip().lower() for c in df.columns]
    required_cols = {"email", "salary", "raise_amount", "new_salary"}
    if not required_cols.issubset(set(df.columns)):
        raise ValueError(f"الأعمدة المطلوبة غير مكتملة. المتاح: {list(df.columns)}")

    df["email_clean"] = df["email"].astype(str).str.strip().str.lower()
    return df


def send_email(to_email: str, subject: str, body: str) -> None:
    if is_test_mode():
        print("\n" + "=" * 54)
        print(f"[TEST MODE EMAIL] To: {to_email}")
        print(f"Subject: {subject}")
        print("-" * 54)
        print(body.strip())
        print("=" * 54 + "\n")
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = FROM_EMAIL
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        if SMTP_USER and SMTP_PASSWORD:
            server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)


@app.post("/admin/upload-excel")
async def upload_excel(
    file: UploadFile = File(...),
    x_admin_token: str | None = Header(default=None),
):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="غير مصرح بالدخول.")

    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="يرجى رفع ملف إكسيل بصيغة .xlsx")

    content = await file.read()
    temp_path = f"{EXCEL_PATH}.tmp"

    try:
        with open(temp_path, "wb") as f:
            f.write(content)

        df = pd.read_excel(temp_path)
        df.columns = [str(c).strip().lower() for c in df.columns]
        required_cols = {"email", "salary", "raise_amount", "new_salary"}
        if not required_cols.issubset(set(df.columns)):
            os.remove(temp_path)
            raise HTTPException(
                status_code=400,
                detail=f"الأعمدة المطلوبة غير مكتملة. المتاح: {list(df.columns)}",
            )

        clean_emails = df["email"].dropna().astype(str).str.strip()
        valid_rows = int((clean_emails != "").sum())
        os.replace(temp_path, EXCEL_PATH)

        return {
            "message": "تم رفع وتفعيل ملف الإكسيل بنجاح.",
            "filename": file.filename,
            "employee_rows": valid_rows,
            "columns": list(df.columns),
        }
    except HTTPException:
        raise
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise HTTPException(status_code=500, detail=f"تعذر معالجة ملف الإكسيل: {e}")


@app.post("/request-otp")
def request_otp(req: EmailRequest):
    email_clean = req.email.strip().lower()

    try:
        df = load_employees_df()
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"خطأ في قراءة ملف البيانات: {e}")

    matched = df[df["email_clean"] == email_clean]
    if matched.empty:
        raise HTTPException(status_code=404, detail="هذا البريد الإلكتروني غير مسجل في القائمة.")

    code = f"{random.randint(100000, 999999)}"
    otp_store[email_clean] = {
        "code": code,
        "expires_at": time.time() + OTP_TTL_SECONDS,
        "attempts": 0,
    }

    subject = "رمز التحقق - استعلام بيانات المرتب"
    body = (
        f"مرحباً،\n\n"
        f"رمز التحقق الخاص بك هو: {code}\n"
        f"هذا الرمز صالح لمدة 5 دقائق فقط.\n"
        f"إذا لم تقم بطلب هذه الخدمة، يرجى تجاهل هذه الرسالة.\n"
    )

    try:
        send_email(req.email, subject, body)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"تعذر إرسال رمز التحقق عبر البريد: {e}")

    return {"message": "تم إرسال رمز التحقق إلى بريدك الإلكتروني."}


@app.post("/verify-otp")
def verify_otp(req: VerifyRequest):
    email_clean = req.email.strip().lower()
    record = otp_store.get(email_clean)

    if not record:
        raise HTTPException(status_code=400, detail="لا يوجد طلب تحقق نشط لهذا البريد. اطلب رمزاً جديداً.")

    if time.time() > record["expires_at"]:
        del otp_store[email_clean]
        raise HTTPException(status_code=400, detail="انتهت صلاحية رمز التحقق. اطلب رمزاً جديداً.")

    if record["attempts"] >= MAX_OTP_ATTEMPTS:
        del otp_store[email_clean]
        raise HTTPException(status_code=429, detail="تم تجاوز الحد الأقصى للمحاولات. اطلب رمزاً جديداً.")

    if req.code.strip() != record["code"]:
        record["attempts"] += 1
        raise HTTPException(status_code=400, detail="رمز التحقق غير صحيح.")

    # الكود صحيح -> نحذفه حتى لا يُستخدم مرة أخرى
    del otp_store[email_clean]

    try:
        df = load_employees_df()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"خطأ في قراءة ملف البيانات: {e}")

    matched = df[df["email_clean"] == email_clean]
    if matched.empty:
        raise HTTPException(status_code=404, detail="تعذر العثور على بيانات الموظف.")

    row = matched.iloc[0]
    salary = row["salary"]
    raise_amount = row["raise_amount"]
    new_salary = row["new_salary"]

    subject = "تفاصيل المرتب والزيادة الجديدة"
    body = (
        f"مرحباً،\n\n"
        f"تم التحقق من بريدك الإلكتروني بنجاح. إليك تفاصيل بياناتك:\n"
        f"- المرتب الحالي: {salary}\n"
        f"- قيمة الزيادة: {raise_amount}\n"
        f"- المرتب بعد الزيادة: {new_salary}\n"
    )

    try:
        send_email(req.email, subject, body)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"تم التحقق ولكن تعذر إرسال الإيميل النهائي: {e}")

    return {"message": "تم التحقق بنجاح وإرسال تفاصيل المرتب إلى بريدك الإلكتروني."}