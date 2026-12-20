"""
OTP generation, sending and checking.

Three modes, chosen by the OTP_PROVIDER environment variable on the server:

  OTP_PROVIDER not set (or "dev") -> DEV MODE (the default, and how it has worked so far).
      The server makes the code itself and prints it in the server log. Nothing
      is sent to anyone. Fine for testing, useless for real staff.

  OTP_PROVIDER=gmail    -> EMAIL MODE, sent from the owner's own Gmail. The server makes the code and
      has a small Google Apps Script (deployed under the owner's Google account) email it. No third-party
      email service, no password handed to anyone. Needs:
          GMAIL_RELAY_URL    the web address of that script (acts like a password: set it only on the server)
          SEED_ADMIN_EMAIL   the address that receives the login's code
      The code is stored only as a hash and is never printed in the log.

  OTP_PROVIDER=fast2sms -> WHATSAPP MODE. Fast2SMS makes the code, sends it on WhatsApp
      (SMS fallback is set up on their side if wanted) and later tells us whether
      the code typed in is right. We never see or store the real code.
      Needs two more variables:
          FAST2SMS_API_KEY   the key from Fast2SMS -> API Key page
          FAST2SMS_OTP_ID    the OTP ID from Fast2SMS -> Smart OTP (the template
                             whose first channel is WhatsApp)
      Neither value is ever written in this code or printed in the log.

Safety limits, in both modes:
  * A login attempt dies after MAX_WRONG_TRIES wrong codes (a 4-digit code could
    otherwise be guessed).
  * At most MAX_CODES_PER_WINDOW codes per person per WINDOW_MINUTES, which also
    stops anyone from running up the WhatsApp bill.
  * Asking for a new code cancels the older one.
  * A second code is not sent within RESEND_GAP_SECONDS of the first (real delivery only): email and WhatsApp can
    take a moment, and every extra code cancels the one still on its way. Taps that arrive at the same moment are
    handled one at a time, so the limits above cannot be slipped past by a burst of taps.
"""
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from . import models

OTP_EXPIRE_MINUTES = 10                      # email can arrive late; 5 minutes expired codes before they were read
MAX_WRONG_TRIES = 5
MAX_CODES_PER_WINDOW = 5
WINDOW_MINUTES = 10
DEFAULT_RESEND_GAP_SECONDS = 25

# Code requests are handled one at a time (one server process): the "how many codes lately" check and the
# saving of the new code must not be interleaved by taps arriving together.
_CREATE_LOCK = threading.Lock()


class OtpSendError(Exception):
    """The code could not be sent (or checked) right now: provider down, no balance, bad setup..."""


class OtpTooManyRequests(Exception):
    """Too many codes asked for in a short time."""


class OtpTooSoon(OtpTooManyRequests):
    """A code was sent a moment ago and is probably still on its way."""
    def __init__(self, wait_seconds: int):
        super().__init__(wait_seconds)
        self.wait_seconds = max(1, int(wait_seconds))


def otp_length() -> int:
    """Digits in the code. Dev mode: OTP_LENGTH (default 4). Real mode: set OTP_LENGTH to
    whatever length the Fast2SMS template produces (the test message on your phone shows it).
    Kept between 4 and 6 so the login screen's boxes always fit."""
    try:
        n = int(os.environ.get("OTP_LENGTH", "4"))
    except ValueError:
        n = 4
    return max(4, min(6, n))


KNOWN_PROVIDERS = ("", "dev", "gmail", "fast2sms")


def provider() -> str:
    return os.environ.get("OTP_PROVIDER", "").strip().lower()


def mask_email(email: str) -> str:
    """'aryan@piclush.in' -> 'a***@piclush.in' (the login screen never shows the whole address)."""
    email = (email or "").strip()
    if "@" not in email:
        return "your email"
    local, _, domain = email.rpartition("@")
    return (local[:1] + "***") + "@" + domain


def where_text(user) -> str:
    """Words for the login message, e.g. ' by email to a***@piclush.in' (never shows a whole address or number)."""
    prov = provider()
    if prov == "gmail":
        return " by email to " + mask_email(user.email)
    tail = "".join(ch for ch in (user.mobile or "") if ch.isdigit())[-4:]
    channel = " on WhatsApp" if prov == "fast2sms" else ""
    return channel + (f" to your number ending {tail}" if tail else " to your registered number")


def resend_gap_seconds() -> int:
    """Seconds that must pass before another code is sent while an earlier one is still unused. Dev mode (code
    printed in the log) has no delay to wait for, so no gap there. OTP_RESEND_GAP_SECONDS overrides it."""
    raw = os.environ.get("OTP_RESEND_GAP_SECONDS", "").strip()
    if raw.isdigit():
        return min(int(raw), 300)
    return 0 if provider() in ("", "dev") else DEFAULT_RESEND_GAP_SECONDS


def delivery_note() -> str:
    """Extra advice appended to the login message."""
    return " If you don't see it, check your Spam folder." if provider() == "gmail" else ""


def generate_otp() -> str:
    return "".join(random.SystemRandom().choices("0123456789", k=otp_length()))


def _clean_mobile(mobile: str) -> str:
    """Fast2SMS wants the plain 10-digit Indian number: drop +91, spaces, dashes."""
    return re.sub(r"\D", "", mobile or "")[-10:]


def _hash_code(code: str) -> str:
    """Emailed codes are kept only as a keyed hash, so a copy of the database never shows a usable code."""
    key = os.environ.get("SECRET_KEY", "dev-only-insecure-key-change-me").encode("utf-8")
    return "h$" + hmac.new(key, code.encode("utf-8"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Fast2SMS
# ---------------------------------------------------------------------------
def _fast2sms_post(path: str, body: dict) -> dict:
    key = os.environ.get("FAST2SMS_API_KEY", "").strip()
    if not key:
        raise OtpSendError("FAST2SMS_API_KEY is not set on the server.")
    base = os.environ.get("FAST2SMS_BASE_URL", "https://www.fast2sms.com").rstrip("/")
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode("utf-8"),
        # Say plainly who is calling. Python's built-in default ("Python-urllib/3.x") is turned away
        # by Fast2SMS's Cloudflare shield (error 1010), so every code request was refused.
        headers={"Authorization": key, "Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "ShivkrupaEnterprises-App/1.0 (login OTP)"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:   # the provider answered with an error status; its body may still say why
        raw = e.read()
    except Exception as e:                # no connection, timeout...
        raise OtpSendError(f"Could not reach Fast2SMS ({type(e).__name__}).")
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _fast2sms_send(mobile: str) -> None:
    otp_id = os.environ.get("FAST2SMS_OTP_ID", "").strip()
    if not otp_id:
        raise OtpSendError("FAST2SMS_OTP_ID is not set on the server.")
    resp = _fast2sms_post("/dev/otp/send", {"otp_id": otp_id, "mobile": _clean_mobile(mobile)})
    if resp.get("return") is not True:
        # Log only the provider's own reason (never the key or any code).
        print(f"[otp] Fast2SMS did not send the code: {resp.get('message') or resp or 'no reply'}")
        raise OtpSendError("Fast2SMS refused to send the code.")
    # Only the provider's own status words are logged -- never the key, the number or any code.
    print(f"[otp] Fast2SMS accepted the request: message={resp.get('message')!r} request_id={resp.get('request_id')!r} fields={sorted(resp)}")


def _fast2sms_check(mobile: str, code: str) -> bool:
    resp = _fast2sms_post("/dev/otp/verify", {"mobile": _clean_mobile(mobile), "otp": code})
    ok = resp.get("return") is True
    print(f"[otp] Fast2SMS code check: {'accepted' if ok else 'rejected'} (message={resp.get('message')!r}, status_code={resp.get('status_code')!r})")
    return ok


# ---------------------------------------------------------------------------
# Email from the owner's own Gmail (no third-party email service)
# ---------------------------------------------------------------------------
# The server cannot talk to Gmail directly (Railway's cheaper plans block ordinary email ports, and Google
# will not hand out the account password). Instead the owner deploys a tiny Google Apps Script web app under
# his OWN Google account; it sends the email from his Gmail. The server just calls that script's web address
# (GMAIL_RELAY_URL) with the receiver and the code. The code is made and checked here, never by the script.
_EMAIL_SHAPE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def _send_email_code(to_email: str, code: str) -> None:
    """Has the Gmail relay email the code. Raises OtpSendError with a plain reason; the relay address
    (which acts like a password) and the code are never printed."""
    url = os.environ.get("GMAIL_RELAY_URL", "").strip()
    if not url:
        raise OtpSendError("GMAIL_RELAY_URL is not set on the server.")
    to_email = (to_email or "").strip()
    if not _EMAIL_SHAPE.match(to_email):
        raise OtpSendError("This login has no valid email address (set SEED_ADMIN_EMAIL on the server).")
    body = {"to": to_email, "code": code, "minutes": OTP_EXPIRE_MINUTES}
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "ShivkrupaEnterprises-App/1.0 (login OTP)"},
        method="POST",
    )
    try:
        # Apps Script answers a POST with a redirect to the page holding its reply; urllib follows it.
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        print(f"[otp] The Gmail relay answered HTTP {e.code}")
        raise OtpSendError("The Gmail relay refused the request.")
    except Exception as e:                # no connection, timeout...
        raise OtpSendError(f"Could not reach the Gmail relay ({type(e).__name__}).")
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if not (isinstance(data, dict) and data.get("ok") is True):
        reason = data.get("error") if isinstance(data, dict) else None
        print(f"[otp] The Gmail relay did not send the email: "
              f"{reason or 'unexpected reply (is the script deployed for Anyone, and authorized?)'}")
        raise OtpSendError("The Gmail relay did not send the email.")
    print(f"[otp] Email code sent through the Gmail relay to {mask_email(to_email)}")


# ---------------------------------------------------------------------------
# Public functions used by the login routes
# ---------------------------------------------------------------------------
def send_otp_sms(mobile: str, code: str):
    """DEV MODE only: prints the code in the server log instead of sending it."""
    print(f"\n[DEV MODE] OTP for {mobile}: {code}  (not sent to anyone; set OTP_PROVIDER to send for real)\n")


def _naive_utc(dt):
    """A stored time as a plain UTC datetime (the database may hand it back with or without a zone)."""
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def create_otp_for_user(db: Session, user: "models.User") -> str:
    """Starts a login attempt: sends a code and returns the opaque otp_token.
    Raises OtpTooSoon / OtpTooManyRequests or OtpSendError (nothing is left half-done in any case)."""
    username, mobile, email = user.username, user.mobile, user.email
    prov = provider()
    if prov not in KNOWN_PROVIDERS:               # a typo must never quietly fall back to printing codes in the log
        raise OtpSendError(f"OTP_PROVIDER has an unknown value ({prov!r}); use gmail, fast2sms or leave it unset.")
    dev = prov in ("", "dev")
    gap = resend_gap_seconds()

    with _CREATE_LOCK:                             # one request at a time, so a burst of taps cannot beat the limits
        now = datetime.now(timezone.utc)
        now_naive = now.replace(tzinfo=None)
        window_start = now_naive - timedelta(minutes=WINDOW_MINUTES)
        recent = (db.query(models.OtpCode)
                  .filter(models.OtpCode.username == username, models.OtpCode.created_at >= window_start)
                  .count())
        if recent >= MAX_CODES_PER_WINDOW:
            raise OtpTooManyRequests()

        if gap:
            latest = (db.query(models.OtpCode).filter(models.OtpCode.username == username)
                      .order_by(models.OtpCode.id.desc()).first())
            if (latest is not None and not latest.consumed and (latest.attempts or 0) < MAX_WRONG_TRIES
                    and now < latest.expires_at.replace(tzinfo=timezone.utc)):
                age = (now_naive - _naive_utc(latest.created_at)).total_seconds()
                if 0 <= age < gap:                 # the earlier code is still unused and probably still on its way
                    raise OtpTooSoon(gap - age)

        token = secrets.token_urlsafe(24)
        if prov == "fast2sms":
            stored = ""                            # Fast2SMS holds the code, not us
            _fast2sms_send(mobile)                 # raises OtpSendError -> nothing stored, nothing cancelled
        elif prov == "gmail":
            code = generate_otp()
            _send_email_code(email, code)          # raises OtpSendError -> nothing stored, nothing cancelled
            stored = _hash_code(code)              # only a hash is kept
        else:
            code = stored = generate_otp()         # dev mode: plain code, printed below

        # A new code cancels any older unused one for this person.
        for old in db.query(models.OtpCode).filter(models.OtpCode.username == username, models.OtpCode.consumed == False).all():  # noqa: E712
            old.consumed = True
        db.add(models.OtpCode(token=token, username=username, code=stored,
                              expires_at=now + timedelta(minutes=OTP_EXPIRE_MINUTES)))
        db.commit()
    if dev:
        send_otp_sms(mobile, code)
    return token


def _entry_for_token(db: Session, otp_token: str):
    return db.query(models.OtpCode).filter(models.OtpCode.token == otp_token).first()


def is_locked(db: Session, otp_token: str) -> bool:
    """True once a login attempt has used up its wrong tries."""
    entry = _entry_for_token(db, otp_token)
    return bool(entry and (entry.attempts or 0) >= MAX_WRONG_TRIES)


def verify_otp(db: Session, otp_token: str, code: str) -> str | None:
    """Returns the username if the code is correct, unexpired and unused. Otherwise None.
    Raises OtpSendError only when the provider could not be asked (nothing is counted then)."""
    entry = (
        db.query(models.OtpCode)
        .filter(models.OtpCode.token == otp_token, models.OtpCode.consumed == False)  # noqa: E712
        .first()
    )
    if not entry:
        return None
    if datetime.now(timezone.utc) > entry.expires_at.replace(tzinfo=timezone.utc):
        return None
    if (entry.attempts or 0) >= MAX_WRONG_TRIES:
        return None

    code = (code or "").strip()
    if not code.isdigit() or len(code) > 8:
        ok = False
    elif entry.code.startswith("h$"):              # email mode: we hold only a hash of the code
        ok = secrets.compare_digest(entry.code, _hash_code(code))
    elif entry.code:                               # dev mode: we hold the code
        ok = secrets.compare_digest(entry.code, code)
    elif provider() == "fast2sms":                 # real mode: ask Fast2SMS
        user = db.query(models.User).filter(models.User.username == entry.username).first()
        ok = bool(user) and _fast2sms_check(user.mobile, code)
    else:
        ok = False

    if not ok:
        entry.attempts = (entry.attempts or 0) + 1
        db.commit()
        return None
    entry.consumed = True
    db.commit()
    return entry.username
