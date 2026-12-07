import hashlib
import io
import os
import re
import smtplib
import sqlite3
import time
import unicodedata
from email import encoders
from email.header import Header
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import streamlit as st
from google import genai
from google.genai import errors, types
from PIL import Image, ImageOps
from pydantic import BaseModel
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

st.set_page_config(page_title="Shinhan Finance - Master 6 Portal", page_icon="🔹", layout="centered")

AI_MAX_WIDTH = 800
COMPANY_MAX_WIDTH = 1200
TIMEOUT_MS = 90000
MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
RETRY_CODES = {429, 500, 502, 503, 504}

# Các mục tài liệu (mỗi mục thành 1 file PDF đính kèm mail)
DANH_MUC = ["1. CCCD", "2. Ảnh chụp KH", "3. Lương", "4. Map", "5. VNEID", "6. VSSID", "7. Khác"]
MUC_CONG_TY = "8. Thông tin công ty"
MUC_AI = ["1. CCCD", "5. VNEID"]  # các mục AI đọc để lấy thông tin khách hàng


def load_local_config() -> dict:
    """Đọc file cau_hinh.toml (hoặc secrets.toml) nằm cùng thư mục với app: KEY = "value"."""
    base = os.path.dirname(os.path.abspath(__file__))
    cfg = {}
    for fname in ("cau_hinh.toml", "secrets.toml"):
        path = os.path.join(base, fname)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'").strip()
    return cfg


LOCAL_CFG = load_local_config()


def get_secret(name: str, default: str = "") -> str:
    # Thứ tự ưu tiên: Streamlit Secrets (khi deploy) > file cau_hinh.toml > biến môi trường
    try:
        v = st.secrets.get(name, "")
    except Exception:
        v = ""
    v = v or LOCAL_CFG.get(name, "") or os.getenv(name, default)
    if name == "MY_PASSWORD":
        v = v.replace(" ", "")  # mật khẩu ứng dụng Gmail: bỏ khoảng trắng
    return v


MY_EMAIL = get_secret("MY_EMAIL")
MY_PASSWORD = get_secret("MY_PASSWORD")  # Mật khẩu ứng dụng Gmail (App Password)
RECEIVER_EMAIL = get_secret("RECEIVER_EMAIL")
GEMINI_KEY = get_secret("GEMINI_API_KEY")

st.markdown("""
    <style>
    .stButton>button { background-color: #004686; color: white; width: 100%; border-radius: 8px; font-weight: bold; padding: 10px; }
    .stTextInput>div>div>input, .stTextArea>div>div>textarea { border-radius: 8px; }
    </style>
""", unsafe_allow_html=True)


# ----------------------------- Schema AI -----------------------------
class HoSo(BaseModel):
    ho_ten: str = ""
    ngay_sinh: str = ""
    so_cccd: str = ""
    sdt_kh: str = ""
    ngay_cap_cccd: str = ""
    ngay_het_han_cccd: str = ""
    dia_chi_hien_tai: str = ""
    dia_chi_ho_khau: str = ""
    ten_cong_ty: str = ""
    mst_cong_ty: str = ""
    dia_chi_cong_ty: str = ""


PROMPT_BASE = """Bạn là hệ thống OCR hồ sơ vay tại Việt Nam. Trích xuất chính xác, không bịa.
Trường nào không có thì để chuỗi rỗng. Ngày định dạng dd/mm/yyyy.

ẢNH KHÁCH HÀNG (CCCD mặt trước, CCCD mặt sau, VNeID thông tin cá nhân, VNeID thông tin cư trú):
- ho_ten: viết HOA có dấu như trên CCCD.
- ngay_cap_cccd: ngày ở mặt sau CCCD (cạnh Cục trưởng Cục Cảnh sát QLHC về TTXH).
- ngay_het_han_cccd: "Có giá trị đến" ở mặt trước.
- dia_chi_ho_khau: "Nơi thường trú" trên ảnh VNeID (thông tin cá nhân hoặc thông tin cư trú), ghép đủ các dòng.
  KHÔNG lấy địa chỉ từ CCCD vì CCCD ghi đơn vị hành chính cũ; chỉ dùng địa chỉ VNeID. Nếu không có ảnh VNeID thì để rỗng.
- dia_chi_hien_tai: "Nơi ở hiện tại" trên VNeID thông tin cư trú.
- sdt_kh: số điện thoại trên VNeID thông tin cá nhân.
"""
PROMPT_COMPANY = """
ẢNH CÔNG TY (ảnh ĐẦU TIÊN, trang tra cứu thông tin thuế doanh nghiệp):
- ten_cong_ty: tên doanh nghiệp, viết HOA đúng như ảnh.
- mst_cong_ty: Mã số thuế, chép đúng từng chữ số (có thể có đuôi -001...).
- dia_chi_cong_ty: nội dung dòng "Địa chỉ Thuế", chép nguyên văn.
"""
PROMPT_NO_COMPANY = "\nKhông có ảnh công ty: để trống ten_cong_ty, mst_cong_ty, dia_chi_cong_ty.\n"


# ----------------------------- Xử lý ảnh / PDF -----------------------------
def strip_accents(s: str) -> str:
    s = s.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def safe_name(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", strip_accents(s)).strip("_")
    return s or "KhachHang"


def open_rgb(raw: bytes) -> Image.Image:
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
    return img.convert("RGB")


def to_jpeg(raw: bytes, max_side: int, quality: int, by_width: bool = False) -> bytes:
    img = open_rgb(raw)
    if by_width:
        if img.width > max_side:
            img = img.resize((max_side, int(img.height * max_side / img.width)), Image.LANCZOS)
    elif max(img.size) > max_side:
        r = max_side / max(img.size)
        img = img.resize((int(img.width * r), int(img.height * r)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def build_pdf(images: List[bytes]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    a4_w, a4_h = A4
    margin = 20
    for raw in images:
        reader = ImageReader(io.BytesIO(to_jpeg(raw, 1600, 60)))
        w, h = reader.getSize()
        ratio = min((a4_w - 2 * margin) / w, (a4_h - 2 * margin) / h)
        fw, fh = w * ratio, h * ratio
        c.drawImage(reader, (a4_w - fw) / 2, (a4_h - fh) / 2, width=fw, height=fh)
        c.showPage()
    c.save()
    return buf.getvalue()


# ----------------------------- Gemini -----------------------------
@st.cache_resource(show_spinner=False)
def make_client(key: str):
    # Giữ client sống suốt phiên để SDK không đóng kết nối giữa chừng
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=TIMEOUT_MS))


def extract(key: str, model: str, company_img: Optional[bytes], images: List[bytes]) -> HoSo:
    parts = []
    if company_img:
        parts.append("ẢNH CÔNG TY (tra cứu thuế):")
        parts.append(types.Part.from_bytes(data=company_img, mime_type="image/jpeg"))
    parts.append("ẢNH KHÁCH HÀNG:")
    parts += [types.Part.from_bytes(data=b, mime_type="image/jpeg") for b in images]
    prompt = PROMPT_BASE + (PROMPT_COMPANY if company_img else PROMPT_NO_COMPANY)
    client = make_client(key)
    cfg = types.GenerateContentConfig(
        temperature=0.1, response_mime_type="application/json", response_schema=HoSo)
    # Thử model đã chọn -> model còn lại -> thử lại model đã chọn (khi Google quá tải / hết thời gian)
    order = [model] + [m for m in MODELS if m != model] + [model]
    last = None
    for i, m in enumerate(order):
        try:
            resp = client.models.generate_content(model=m, contents=parts + [prompt], config=cfg)
            return resp.parsed or HoSo.model_validate_json(resp.text)
        except errors.APIError as e:
            last = e
            if getattr(e, "code", 0) not in RETRY_CODES:
                raise
            st.write(f"⚠️ {m} lỗi {e.code}, đang thử lại...")
            time.sleep(2 * (i + 1))
    raise last


TEMPLATE = """TEAM: {team_name}
KHÁCH HÀNG: {ho_ten}

========================
THÔNG TIN CHI TIẾT HỒ SƠ:
========================
- Ngày sinh: {ngay_sinh}
- Số CCCD: {so_cccd}
- SĐT KH: {sdt_kh}
- Ngày cấp CCCD: {ngay_cap_cccd}
- Ngày hết hạn CCCD: {ngay_het_han_cccd}
- Địa chỉ hiện tại: {dia_chi_hien_tai}
- Địa chỉ hộ khẩu: {dia_chi_ho_khau}
- Tên công ty: {ten_cong_ty}
- Mã số thuế công ty: {mst_cong_ty}
- Địa chỉ công ty: {dia_chi_cong_ty}
- SĐT Tham chiếu (nếu có): {sdt_tham_chieu}
- Thu nhập (Lương): {thu_nhap_luong}
- Nhu cầu vay: {nhu_cau_vay}
- Tên NV: {ten_nv}"""


# ----------------------------- Gửi mail -----------------------------
def send_mail(subject: str, body: str, attachments: list):
    """attachments: [(tên_file, bytes, subtype)]"""
    if not (MY_EMAIL and MY_PASSWORD and RECEIVER_EMAIL):
        raise RuntimeError("Chưa cấu hình MY_EMAIL / MY_PASSWORD / RECEIVER_EMAIL trong Secrets.")
    msg = MIMEMultipart()
    msg["From"] = MY_EMAIL
    msg["To"] = RECEIVER_EMAIL
    msg["Subject"] = Header(subject, "utf-8").encode()
    msg.attach(MIMEText(body, "plain", "utf-8"))
    for name, data, subtype in attachments:
        part = MIMEBase("application", subtype)
        part.set_payload(data)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=name)
        msg.attach(part)
    server = smtplib.SMTP("smtp.gmail.com", 587, timeout=60)
    try:
        server.starttls()
        server.login(MY_EMAIL, MY_PASSWORD)
        server.send_message(msg)
    finally:
        server.quit()


# ----------------------------- Lưu APP & bảng xếp hạng -----------------------------
NHAN_VIEN = ["Hiệu", "NhaiNhai", "Hà", "Linh", "Trang", "Ngọc"]
VN_TZ = timezone(timedelta(hours=7))
APP_SALT = get_secret("APP_SALT", "master6-app")
APP_HEADER = ["month", "cccd_hash", "cccd_last4", "staff", "time"]


def now_vn() -> datetime:
    return datetime.now(VN_TZ)


def cccd_digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def chuan_hoa_ten(s: str) -> str:
    return " ".join(s.split()).title()


class SqliteStore:
    """Lưu cục bộ. Trên Streamlit Cloud file này mất khi app khởi động lại."""
    kind = "sqlite"
    error = ""

    def __init__(self):
        self.path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bxh_app.sqlite3")
        with sqlite3.connect(self.path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS apps(month TEXT, cccd_hash TEXT, cccd_last4 TEXT, "
                      "staff TEXT, time TEXT, PRIMARY KEY(month, cccd_hash))")
            c.execute("CREATE TABLE IF NOT EXISTS adjust(month TEXT, staff TEXT, delta INTEGER, "
                      "reason TEXT, time TEXT)")

    def add(self, month, h, last4, staff, ts):
        with sqlite3.connect(self.path) as c:
            row = c.execute("SELECT staff FROM apps WHERE month=? AND cccd_hash=?", (month, h)).fetchone()
            if row:
                return False, row[0]
            c.execute("INSERT INTO apps VALUES(?,?,?,?,?)", (month, h, last4, staff, ts))
        return True, staff

    def rows(self):
        with sqlite3.connect(self.path) as c:
            return [{"month": r[0], "staff": r[1]} for r in c.execute("SELECT month, staff FROM apps")]

    def add_adjust(self, month, staff, delta, reason, ts):
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO adjust VALUES(?,?,?,?,?)", (month, staff, int(delta), reason, ts))

    def adjusts(self):
        with sqlite3.connect(self.path) as c:
            return [{"month": r[0], "staff": r[1], "delta": r[2], "reason": r[3], "time": r[4]}
                    for r in c.execute("SELECT month, staff, delta, reason, time FROM adjust")]


class SheetsStore:
    """Lưu lâu dài vào Google Sheets (cần gspread + service account trong Secrets)."""
    kind = "sheets"
    error = ""

    def __init__(self):
        import gspread
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_info(
            dict(st.secrets["gcp_service_account"]),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        sh = gspread.authorize(creds).open_by_key(get_secret("GSHEET_ID"))
        try:
            self.ws = sh.worksheet("apps")
        except gspread.WorksheetNotFound:
            self.ws = sh.add_worksheet("apps", rows=1000, cols=len(APP_HEADER))
            self.ws.append_row(APP_HEADER)
        try:
            self.wa = sh.worksheet("dieu_chinh")
        except gspread.WorksheetNotFound:
            self.wa = sh.add_worksheet("dieu_chinh", rows=500, cols=5)
            self.wa.append_row(["month", "staff", "delta", "reason", "time"])

    def _data(self):
        return [r for r in self.ws.get_all_values() if len(r) >= 4 and r[0] != "month"]

    def add(self, month, h, last4, staff, ts):
        for r in self._data():
            if r[0] == month and r[1] == h:
                return False, r[3]
        self.ws.append_row([month, h, last4, staff, ts], value_input_option="RAW")
        return True, staff

    def rows(self):
        return [{"month": r[0], "staff": r[3]} for r in self._data()]

    def add_adjust(self, month, staff, delta, reason, ts):
        self.wa.append_row([month, staff, int(delta), reason, ts], value_input_option="RAW")

    def adjusts(self):
        out = []
        for r in self.wa.get_all_values():
            if len(r) >= 5 and r[0] != "month":
                try:
                    out.append({"month": r[0], "staff": r[1], "delta": int(r[2]), "reason": r[3], "time": r[4]})
                except ValueError:
                    pass
        return out


class ScriptStore:
    """Lưu vào Google Sheet qua Google Apps Script (cách đơn giản, không cần Google Cloud)."""
    kind = "script"
    error = ""

    def __init__(self):
        self.url = get_secret("SHEET_WEBHOOK_URL")
        self.token = get_secret("SHEET_TOKEN")

    def _call(self, **payload):
        import requests
        r = requests.post(self.url, json={"token": self.token, **payload}, timeout=30)
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(data["error"])
        return data

    def add(self, month, h, last4, staff, ts):
        d = self._call(action="add", month=month, hash=h, last4=last4, staff=staff, time=ts)
        return bool(d["added"]), d["owner"]

    def rows(self):
        return self._call(action="rows")["rows"]

    def add_adjust(self, month, staff, delta, reason, ts):
        self._call(action="add_adjust", month=month, staff=staff, delta=int(delta), reason=reason, time=ts)

    def adjusts(self):
        return self._call(action="adjusts")["rows"]


@st.cache_resource(show_spinner=False)
def get_store():
    err = ""
    try:
        if get_secret("SHEET_WEBHOOK_URL"):
            store = ScriptStore()
            store.rows()  # kiểm tra kết nối ngay
            return store
        if get_secret("GSHEET_ID") and "gcp_service_account" in st.secrets:
            return SheetsStore()
    except Exception as e:  # noqa
        err = str(e)
    store = SqliteStore()
    store.error = err
    return store


def ghi_nhan_app(cccd: str, staff: str):
    """1 CCCD = 1 APP trong tháng (người gửi đầu tiên được tính). Chỉ lưu mã băm + 4 số cuối."""
    if not staff.strip():
        st.info("Chưa tính APP vì chưa chọn nhân viên.")
        return
    if len(cccd) != 12:
        st.warning("⚠️ Chưa tính APP: không có số CCCD hợp lệ (12 số). "
                   "Lần sau hãy tải ảnh CCCD hoặc nhập số CCCD ở mục 1.")
        return
    h = hashlib.sha256((APP_SALT + cccd).encode()).hexdigest()
    t = now_vn()
    try:
        new, owner = get_store().add(t.strftime("%Y-%m"), h, cccd[-4:], staff, t.isoformat(timespec="seconds"))
    except Exception as e:  # noqa
        st.error(f"❌ Không lưu được APP: {e}")
        return
    if new:
        st.success(f"✅ Đã tính 1 APP cho {staff} (CCCD ***{cccd[-4:]}) tháng {t.strftime('%m/%Y')}.")
    else:
        st.info(f"CCCD ***{cccd[-4:]} đã được tính APP tháng này cho {owner}, không cộng thêm.")


def render_admin(month: str, adjs: list, pd):
    """Chỉnh số APP bằng bản ghi điều chỉnh (+/-) có lý do; dữ liệu gốc không bị sửa."""
    with st.expander("🔧 Quản trị: chỉnh số APP (cần mật khẩu)"):
        admin_pw = get_secret("ADMIN_PASSWORD")
        if not admin_pw:
            st.info("Chưa đặt ADMIN_PASSWORD trong Secrets nên chức năng chỉnh sửa đang tắt.")
            return
        if st.text_input("Mật khẩu quản trị", type="password", key="adm_pw") != admin_pw:
            return
        msg = st.session_state.pop("adm_msg", "")
        if msg:
            st.success(msg)
        c1, c2 = st.columns(2)
        nv = c1.selectbox("Nhân viên", NHAN_VIEN, key="adm_nv")
        nv2 = c2.text_input("Hoặc tên khác", key="adm_nv2")
        delta = st.number_input("Điều chỉnh (+ cộng, - trừ)", value=0, step=1, key="adm_delta")
        reason = st.text_input("Lý do (bắt buộc)", key="adm_reason")
        if st.button("Lưu điều chỉnh", key="adm_btn"):
            staff = chuan_hoa_ten(nv2) if nv2.strip() else nv
            if int(delta) == 0 or not reason.strip():
                st.warning("Cần nhập số điều chỉnh khác 0 và lý do.")
            else:
                try:
                    get_store().add_adjust(month, staff, int(delta), reason.strip(),
                                           now_vn().isoformat(timespec="seconds"))
                    st.session_state["adm_msg"] = (f"Đã điều chỉnh {int(delta):+d} APP cho {staff} "
                                                   f"tháng {month[5:]}/{month[:4]}.")
                    st.rerun()
                except Exception as e:  # noqa
                    st.error(f"Không lưu được điều chỉnh: {e}")
        if adjs:
            st.write("Lịch sử điều chỉnh của tháng này:")
            st.dataframe(pd.DataFrame(adjs)[["time", "staff", "delta", "reason"]]
                         .rename(columns={"time": "Thời gian", "staff": "Nhân viên",
                                          "delta": "Điều chỉnh", "reason": "Lý do"}),
                         hide_index=True, use_container_width=True)


def render_bxh():
    import pandas as pd
    st.divider()
    st.write("### 🏆 Bảng xếp hạng APP")
    store = get_store()
    if store.kind == "sqlite":
        st.caption("⚠️ Đang lưu cục bộ: trên Streamlit Cloud dữ liệu sẽ mất khi app khởi động lại. "
                   "Cấu hình Google Sheets để lưu lâu dài.")
    if store.error:
        st.warning(f"Không kết nối được Google Sheets: {store.error}")
    try:
        rows = store.rows()
    except Exception as e:  # noqa
        st.error(f"Không đọc được dữ liệu APP: {e}")
        return
    cur = now_vn().strftime("%Y-%m")
    months = sorted({r["month"] for r in rows} | {cur}, reverse=True)
    month = st.selectbox("Tháng", months, format_func=lambda m: f"{m[5:]}/{m[:4]}")
    counts = Counter(r["staff"] for r in rows if r["month"] == month)
    try:
        adjs = [a for a in store.adjusts() if a["month"] == month]
    except Exception as e:  # noqa
        adjs = []
        st.warning(f"Không đọc được điều chỉnh: {e}")
    for a in adjs:
        counts[a["staff"]] += a["delta"]
    for n in NHAN_VIEN:
        counts.setdefault(n, 0)
    counts = {k: max(0, v) for k, v in counts.items()}
    df = pd.DataFrame(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])), columns=["Nhân viên", "Số APP"])
    df["Hạng"] = df["Số APP"].rank(method="min", ascending=False).astype(int)
    medal = {1: "🥇", 2: "🥈", 3: "🥉"}
    df["Hạng"] = df.apply(lambda r: (medal.get(r["Hạng"], "") + " " + str(r["Hạng"])).strip()
                          if r["Số APP"] > 0 else str(r["Hạng"]), axis=1)
    st.dataframe(df[["Hạng", "Nhân viên", "Số APP"]], hide_index=True, use_container_width=True)
    st.bar_chart(df.set_index("Nhân viên")["Số APP"])
    st.caption(f"Tổng {int(df['Số APP'].sum())} APP trong tháng {month[5:]}/{month[:4]} "
               f"(1 CCCD = 1 APP/tháng, đã gồm {len(adjs)} lần điều chỉnh).")
    render_admin(month, adjs, pd)


# ----------------------------- Giao diện -----------------------------
with st.sidebar:
    st.header("Cấu hình")
    api_key = GEMINI_KEY or st.text_input("Gemini API Key", type="password")
    model = st.selectbox("Model AI", ["gemini-3.5-flash-lite", "gemini-3.8-flash"], index=0)
    team = st.text_input("TEAM", value="MASTER 6")
    auto_send = st.checkbox("Tự động gửi mail ngay sau khi trích xuất", value=True,
                            help="Bỏ chọn để xem lại và sửa nội dung trước khi gửi.")

if os.path.exists("logo.png"):
    st.image("logo.png", width=200)
else:
    st.title("🔹 SHINHAN FINANCE")
st.subheader("TEAM MASTER 6 - CỔNG NHẬP HỒ SƠ ONLINE")

st.write("### 1. Thông tin bổ sung")
st.write("👤 **Nhân viên (NV)** (không bắt buộc, cần chọn để được tính APP):")
if hasattr(st, "pills"):
    nv_chon = st.pills("Chọn nhân viên", NHAN_VIEN, selection_mode="single",
                       label_visibility="collapsed", key="nv_pills")
else:
    nv_chon = st.radio("Chọn nhân viên", NHAN_VIEN, index=None, horizontal=True,
                       label_visibility="collapsed", key="nv_pills")
nv_khac = st.text_input("Hoặc nhập tên khác:", key="nv_khac", placeholder="Tên nhân viên khác")
ten_nv = chuan_hoa_ten(nv_khac) if nv_khac.strip() else (nv_chon or "")
if ten_nv:
    st.caption(f"Đang chọn: **{ten_nv}**")
song_ho_khau = st.checkbox("🏠 Khách hàng đang sống tại địa chỉ hộ khẩu", value=True,
                           help="Tích: địa chỉ hiện tại = địa chỉ hộ khẩu. Bỏ tích: nhập địa chỉ hiện tại bên dưới.")
dia_chi_nhap = ""
if not song_ho_khau:
    dia_chi_nhap = st.text_input("📍 Địa chỉ hiện tại của khách:",
                                 placeholder="Số nhà, thôn/phố, xã/phường, tỉnh/thành")
c1, c2 = st.columns(2)
sdt_tc = c1.text_input("SĐT Tham chiếu")
nhu_cau = c2.text_input("Nhu cầu vay")
luong = st.text_input("Thu nhập/Lương (ghi đè nếu cần)")

st.write("### 2. Ảnh hồ sơ")
st.info("💡 Trên điện thoại có thể chọn ảnh từ album hoặc chụp trực tiếp bằng máy ảnh. "
        "Ảnh CCCD (mục 1) và VNEID (mục 5) không bắt buộc: có thì AI đọc thông tin, không có thì chỉ gửi PDF.")
danh_stt = st.checkbox("🔢 Đánh số thứ tự (STT) vào tên file khi gửi", value=True,
                       help="Ví dụ: 1_NGUYEN_VAN_A_CCCD.pdf. STT là số của mục (1-8).")
file_storage = {}
ten_tuy_chinh = {}


def muc_label(muc: str) -> str:
    return muc.split(".", 1)[-1].strip()


def pdf_filename(muc: str, ho_ten: str) -> str:
    """STT_TenKhach_TenMuc.pdf (STT là số của mục; tên mục có thể được người dùng đổi)."""
    custom = safe_name(ten_tuy_chinh.get(muc, "")) if ten_tuy_chinh.get(muc, "").strip() else ""
    label = custom or safe_name(muc_label(muc))
    stt = muc.split(".", 1)[0].strip()
    prefix = f"{stt}_" if danh_stt else ""
    return f"{prefix}{safe_name(ho_ten)}_{label}.pdf"



def muc_header(muc: str, title: str):
    """Đầu mỗi mục: nút ✏️ bấm vào để sửa tên file PDF của mục đó."""
    key = f"ten_{muc}"
    ten_tuy_chinh[muc] = st.session_state.get(key, "")
    c1, c2 = st.columns([1, 9])
    box = c1.popover("✏️") if hasattr(c1, "popover") else c1.expander("✏️")
    with box:
        st.text_input("Tên file (bỏ trống = tên mặc định)", key=key, placeholder=muc_label(muc))
        st.caption("📎 " + pdf_filename(muc, "TenKhach"))
    ten = st.session_state.get(key, "").strip()
    c2.markdown(f"**{title}**" + (f"  →  *{ten}*" if ten else ""))


muc_header(MUC_CONG_TY, "🏢 8. Thông tin công ty (trang tra cứu thuế: tên + MST + Địa chỉ Thuế)")
cty = st.file_uploader("Ảnh công ty", type=["png", "jpg", "jpeg"], accept_multiple_files=False,
                       key="cty", label_visibility="collapsed")
file_storage[MUC_CONG_TY] = [cty] if cty else []
for muc in DANH_MUC:
    muc_header(muc, muc)
    file_storage[muc] = st.file_uploader(
        f"Tải lên hoặc chụp ảnh cho: {muc}", type=["png", "jpg", "jpeg"],
        accept_multiple_files=True, key=muc, label_visibility="collapsed") or []

ghi_chu = st.text_area("📝 Ghi chú gửi kèm trong mail (tuỳ chọn):", key="ghi_chu", height=110,
                       placeholder="Ví dụ: khách cần giải ngân gấp, đã gọi xác nhận lúc 10h...")

cb_chua_vay = st.checkbox("KH chưa vay - XN = SĐT NV", key="cb_chua_vay")
cb_da_tung = st.checkbox("KH đã từng lên HS - XN = SĐT NV", key="cb_da_tung")
cb_xn_khach = st.checkbox("XN = SĐT khách", key="cb_xn_khach")
if cb_chua_vay and cb_da_tung:
    st.warning("⚠️ Bạn đang chọn cả 'KH chưa vay' và 'KH đã từng lên HS': kiểm tra lại, thường chỉ chọn 1.")

run = st.button("🚀 TRÍCH XUẤT & GỬI MAIL")


def do_send(text: str, ho_ten: str, cccd: str = "", nv: str = ""):
    """Tạo PDF từng mục + file txt rồi gửi mail."""
    attachments = []
    with st.spinner("Đang nén ảnh, tạo PDF và gửi mail..."):
        for muc in DANH_MUC + [MUC_CONG_TY]:
            files = file_storage.get(muc)
            if files:
                pdf = build_pdf([f.getvalue() for f in files])
                attachments.append((pdf_filename(muc, ho_ten), pdf, "pdf"))
        attachments.append((f"{safe_name(ho_ten)}_ThongTin.txt", text.encode("utf-8"), "plain"))
        try:
            body = text  # file .txt giữ nguyên mẫu; phần dưới chỉ nằm trong nội dung mail
            xac_nhan = [t for ok, t in (
                (cb_chua_vay, "KH chưa vay - XN = SĐT NV"),
                (cb_da_tung, "KH đã từng lên HS - XN = SĐT NV"),
                (cb_xn_khach, "XN = SĐT khách")) if ok]
            if xac_nhan:
                body += "\n\n========================\nXÁC NHẬN:\n========================\n" \
                        + "\n".join("- " + t for t in xac_nhan)
            if ghi_chu.strip():
                body += "\n\n========================\nGHI CHÚ:\n========================\n" + ghi_chu.strip()
            send_mail(f"Hồ sơ {ho_ten}", body, attachments)
        except Exception as e:
            st.error(f"❌ Gửi mail thất bại: {e}")
            return
    st.success(f"🎉 Đã gửi hồ sơ khách hàng {ho_ten} kèm {len(attachments) - 1} file PDF.")
    ghi_nhan_app(cccd, nv)  # chỉ tính APP sau khi gửi mail thành công


send_now = False
if run:
    ai_files = [f for m in MUC_AI for f in file_storage[m]][:6]
    if not any(file_storage.values()):
        st.warning("⚠️ Vui lòng tải lên ít nhất 1 ảnh hồ sơ.")
    elif ai_files and not api_key:
        st.error("Chưa có Gemini API Key (đặt GEMINI_API_KEY trong Secrets hoặc nhập ở thanh bên).")
    else:
        hs = HoSo()
        if ai_files:
            with st.status("Đang xử lý...", expanded=True) as status:
                try:
                    t0 = time.time()
                    imgs = [to_jpeg(f.getvalue(), AI_MAX_WIDTH, 85, by_width=True) for f in ai_files]
                    comp = to_jpeg(cty.getvalue(), COMPANY_MAX_WIDTH, 85, by_width=True) if cty else None
                    st.write(f"Bước 1: Nén ảnh - {time.time() - t0:.2f}s")
                    t1 = time.time()
                    hs = extract(api_key, model, comp, imgs)
                    st.write(f"Bước 2: Gemini ({model}) - {time.time() - t1:.2f}s")
                    if not comp:
                        st.warning("Chưa có ảnh công ty: tên công ty, MST, địa chỉ công ty sẽ để trống.")
                    status.update(label=f"Trích xuất xong trong {time.time() - t0:.2f}s", state="complete")
                except Exception as e:
                    status.update(label="Lỗi", state="error")
                    st.exception(e)
                    st.stop()
            if not hs.dia_chi_ho_khau:
                st.warning("Không đọc được Nơi thường trú từ ảnh VNeID: kiểm tra đã tải ảnh VNeID (mục 5) chưa.")
        else:
            st.info("Không có ảnh CCCD/VNEID: chỉ gửi các file PDF kèm thông tin nhập tay.")
        ho_ten = hs.ho_ten or "KhachHang"
        if song_ho_khau:  # sống tại hộ khẩu: địa chỉ hiện tại = địa chỉ hộ khẩu
            dia_chi_ht = hs.dia_chi_ho_khau or hs.dia_chi_hien_tai
        else:
            dia_chi_ht = dia_chi_nhap.strip()
        text = TEMPLATE.format(
            team_name=team, ho_ten=ho_ten, ngay_sinh=hs.ngay_sinh, so_cccd=hs.so_cccd,
            sdt_kh=hs.sdt_kh, ngay_cap_cccd=hs.ngay_cap_cccd,
            ngay_het_han_cccd=hs.ngay_het_han_cccd, dia_chi_hien_tai=dia_chi_ht,
            dia_chi_ho_khau=hs.dia_chi_ho_khau, ten_cong_ty=hs.ten_cong_ty,
            mst_cong_ty=hs.mst_cong_ty, dia_chi_cong_ty=hs.dia_chi_cong_ty,
            sdt_tham_chieu=sdt_tc, thu_nhap_luong=luong, nhu_cau_vay=nhu_cau, ten_nv=ten_nv)
        cccd = cccd_digits(hs.so_cccd)
        st.session_state["draft"] = {"text": text, "ho_ten": ho_ten, "cccd": cccd, "nv": ten_nv, "id": time.time()}
        send_now = auto_send

draft = st.session_state.get("draft")
if draft:
    st.write("### 3. Nội dung hồ sơ")
    edited = st.text_area("Nội dung (có thể sửa trước khi gửi):", value=draft["text"],
                          height=420, key=f"txt_{draft['id']}")
    if send_now:
        do_send(draft["text"], draft["ho_ten"], draft["cccd"], draft["nv"])
    elif st.button("📧 Gửi mail với nội dung trên"):
        do_send(edited, draft["ho_ten"], draft["cccd"], draft["nv"])

render_bxh()
