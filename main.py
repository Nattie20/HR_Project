import os
import random
import smtplib
import time
from email.message import EmailMessage
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, EmailStr

BASE_DIR = Path(__file__).resolve().parent
app = FastAPI(title="Compensation & Verification API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

EXCEL_PATH = os.getenv("EXCEL_PATH", str(BASE_DIR / "salaries.xlsx"))
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin123")

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.office365.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
FROM_EMAIL = os.getenv("FROM_EMAIL", SMTP_USER or "hr@company.com")

TEST_MODE = os.getenv("TEST_MODE", "auto").strip().lower()

OTP_TTL_SECONDS = 300
MAX_OTP_ATTEMPTS = 5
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
        raise FileNotFoundError("Compensation sheet has not been uploaded yet.")

    df = pd.read_excel(EXCEL_PATH)
    df.columns = [str(c).strip().lower() for c in df.columns]
    required_cols = {"email", "salary", "raise_amount", "new_salary"}
    if not required_cols.issubset(set(df.columns)):
        raise ValueError(f"Missing required columns. Found: {list(df.columns)}")

    df["email_clean"] = df["email"].astype(str).str.strip().str.lower()
    return df


def send_email(to_email: str, subject: str, body: str) -> None:
    if is_test_mode():
        print("\n" + "=" * 54, flush=True)
        print(f"[TEST MODE EMAIL] To: {to_email}", flush=True)
        print(f"Subject: {subject}", flush=True)
        print("-" * 54, flush=True)
        print(body.strip(), flush=True)
        print("=" * 54 + "\n", flush=True)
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
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)


@app.get("/")
def serve_employee_portal():
    html_file = BASE_DIR / "index.html"
    if not html_file.exists():
        raise HTTPException(status_code=404, detail="index.html not found.")
    return FileResponse(html_file)


@app.get("/admin")
def serve_admin_portal():
    html_file = BASE_DIR / "admin.html"
    if not html_file.exists():
        raise HTTPException(status_code=404, detail="admin.html not found.")
    return FileResponse(html_file)


@app.post("/admin/upload-excel")
async def upload_excel(
    file: UploadFile = File(...),
    x_admin_token: str | None = Header(default=None),
):
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized admin access.")

    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Please upload a valid .xlsx Excel file.")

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
                detail=f"Missing required columns. Found: {list(df.columns)}",
            )

        clean_emails = df["email"].dropna().astype(str).str.strip()
        valid_rows = int((clean_emails != "").sum())
        os.replace(temp_path, EXCEL_PATH)

        return {
            "message": "Excel file uploaded and activated successfully.",
            "filename": file.filename,
            "employee_rows": valid_rows,
            "columns": list(df.columns),
        }
    except HTTPException:
        raise
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise HTTPException(status_code=500, detail=f"Failed to process Excel file: {e}")


@app.post("/request-otp")
def request_otp(req: EmailRequest):
    email_clean = req.email.strip().lower()

    try:
        df = load_employees_df()
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading compensation data: {e}")

    matched = df[df["email_clean"] == email_clean]
    if matched.empty:
        raise HTTPException(status_code=404, detail="This email address is not registered in the payroll list.")

    code = f"{random.randint(100000, 999999)}"
    otp_store[email_clean] = {
        "code": code,
        "expires_at": time.time() + OTP_TTL_SECONDS,
        "attempts": 0,
    }

    subject = "Your Verification Code - Compensation Statement"
    body = (
        f"Hello,\n\n"
        f"Your 6-digit verification code is: {code}\n"
        f"This code is valid for 5 minutes.\n\n"
        f"If you did not request this code, please ignore this email.\n"
    )

    try:
        send_email(req.email, subject, body)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unable to send verification email: {e}")

    return {"message": "Verification code sent to your email address."}


@app.post("/verify-otp")
def verify_otp(req: VerifyRequest):
    email_clean = req.email.strip().lower()
    record = otp_store.get(email_clean)

    if not record:
        raise HTTPException(status_code=400, detail="No active verification request found. Please request a new code.")

    if time.time() > record["expires_at"]:
        del otp_store[email_clean]
        raise HTTPException(status_code=400, detail="Verification code has expired. Please request a new code.")

    if record["attempts"] >= MAX_OTP_ATTEMPTS:
        del otp_store[email_clean]
        raise HTTPException(status_code=429, detail="Maximum verification attempts exceeded. Request a new code.")

    if req.code.strip() != record["code"]:
        record["attempts"] += 1
        raise HTTPException(status_code=400, detail="Incorrect verification code.")

    del otp_store[email_clean]

    try:
        df = load_employees_df()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading compensation data: {e}")

    matched = df[df["email_clean"] == email_clean]
    if matched.empty:
        raise HTTPException(status_code=404, detail="Employee record not found.")

    row = matched.iloc[0]
    salary = row["salary"]
    raise_amount = row["raise_amount"]
    new_salary = row["new_salary"]

    subject = "Your Compensation & Salary Revision Summary"
    body = (
        f"Hello,\n\n"
        f"Your email address has been verified. Here is your compensation summary:\n"
        f"- Current Salary: {salary}\n"
        f"- Raise Amount: {raise_amount}\n"
        f"- New Salary: {new_salary}\n"
    )

    try:
        send_email(req.email, subject, body)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Verified, but failed to send final email: {e}")

    return {"message": "Verified successfully. Your compensation details have been sent to your email."}