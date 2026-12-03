import datetime
import json
import logging
import os
import socket
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import firebase_admin
from firebase_admin import credentials, firestore
from flask import Flask, redirect, render_template_string, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("RenderAuthServer")

JST = ZoneInfo("Asia/Tokyo")
PORT = int(os.getenv("PORT", "10000"))
WEB_URL = (
    os.getenv("WEB_URL")
    or os.getenv("AUTH_WEB_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or ""
).strip().rstrip("/")
BOT_TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
CLIENT_ID = (os.getenv("DISCORD_CLIENT_ID") or "").strip()
CLIENT_SECRET = (os.getenv("DISCORD_CLIENT_SECRET") or "").strip()
TARGET_GUILD_ID_RAW = os.getenv("TARGET_GUILD_ID", "").strip()
TARGET_GUILD_ID = int(TARGET_GUILD_ID_RAW) if TARGET_GUILD_ID_RAW.isdigit() else None
REDIRECT_URI = f"{WEB_URL}/oauth/callback" if WEB_URL else f"http://localhost:{PORT}/oauth/callback"


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.lstrip("-").isdigit() else default


AUTH_BLOCK_START_HOUR = max(0, min(23, _env_int("AUTH_BLOCK_START_HOUR", 0)))
AUTH_BLOCK_END_HOUR = max(0, min(24, _env_int("AUTH_BLOCK_END_HOUR", 9)))

MEMBER_ROLE_ID = _env_int("MEMBER_ROLE_ID", 0)
LEGACY_LOG_CHANNEL_ID = _env_int("LOG_CHANNEL_ID", 0)
MOD_LOG_CHANNEL_ID = _env_int("MOD_LOG_CHANNEL_ID", LEGACY_LOG_CHANNEL_ID)

ROLE_IDS = {
    "愛国心の塊": _env_int("ROLE_PATRIOT_ID", 0),
    "野球好き": _env_int("ROLE_BASEBALL_ID", 0),
    "サッカー好き": _env_int("ROLE_SOCCER_ID", 0),
    "バスケ好き": _env_int("ROLE_BASKET_ID", 0),
    "天才肌": _env_int("ROLE_GENIUS_SKIN_ID", 0),
    "工作好き": _env_int("ROLE_CRAFT_ID", 0),
    "プログラミング好き": _env_int("ROLE_PROGRAMMING_ID", 0),
    "自由人": _env_int("ROLE_FREEDOM_ID", 0),
    "ゲームの天才": _env_int("ROLE_GAME_GENIUS_ID", 0),
    "天才": _env_int("ROLE_GENIUS_ID", 0),
    "浮上人": _env_int("ROLE_ACTIVE_STREAK_ID", 0),
    "面白い人": _env_int("ROLE_FUNNY_ID", 0),
    "PC勢": _env_int("ROLE_PC_ID", 0),
    "スマホ勢": _env_int("ROLE_MOBILE_ID", 0),
}

HOBBY_KEYWORD_ROLES = [
    ("愛国", "愛国心の塊"),
    ("日本", "愛国心の塊"),
    ("野球", "野球好き"),
    ("サッカー", "サッカー好き"),
    ("バスケ", "バスケ好き"),
    ("天才肌", "天才肌"),
    ("工作", "工作好き"),
    ("プログラミング", "プログラミング好き"),
    ("プログラム", "プログラミング好き"),
    ("自由", "自由人"),
    ("ゲームの天才", "ゲームの天才"),
    ("ゲーム", "ゲームの天才"),
    ("天才", "天才"),
    ("浮上", "浮上人"),
]

firebase_creds_json = (
    os.getenv("FIREBASE_CREDENTIALS") or os.getenv("FIREBASE_CREDENTIALS_JSON") or ""
).strip()

if firebase_creds_json:
    try:
        cred_dict = json.loads(firebase_creds_json)
        if "private_key" in cred_dict and isinstance(cred_dict["private_key"], str):
            cred_dict["private_key"] = cred_dict["private_key"].replace("\\n", "\n")
        cred = credentials.Certificate(cred_dict)
        if not firebase_admin._apps:
            firebase_admin.initialize_app(cred)
        logger.info("Firebase initialized in auth_server.")
    except Exception as e:
        logger.error(f"Firebase init error: {e}")

db = firestore.client() if firebase_admin._apps else None


def is_auth_time_allowed() -> tuple[bool, str]:
    now_jst = datetime.datetime.now(JST)
    hour = now_jst.hour
    if AUTH_BLOCK_START_HOUR < AUTH_BLOCK_END_HOUR:
        blocked = AUTH_BLOCK_START_HOUR <= hour < AUTH_BLOCK_END_HOUR
    elif AUTH_BLOCK_START_HOUR > AUTH_BLOCK_END_HOUR:
        blocked = hour >= AUTH_BLOCK_START_HOUR or hour < AUTH_BLOCK_END_HOUR
    else:
        blocked = False

    if blocked:
        allow_start = f"{AUTH_BLOCK_END_HOUR % 24:02d}:00"
        return (
            False,
            f"現在（{now_jst.strftime('%H:%M')} JST）は認証の受付時間外です。認証可能時間は {allow_start}〜23:59 です。",
        )
    return True, ""


def parse_user_agent(ua: str) -> str:
    if not ua:
        return "不明"
    os_name = "不明OS"
    if "Windows NT 10.0" in ua:
        os_name = "Windows 10/11"
    elif "Windows" in ua:
        os_name = "Windows"
    elif "iPhone" in ua:
        os_name = "iPhone (iOS)"
    elif "iPad" in ua:
        os_name = "iPad (iPadOS)"
    elif "Android" in ua:
        os_name = "Android"
    elif "Mac OS X" in ua:
        os_name = "macOS"
    elif "Linux" in ua:
        os_name = "Linux"

    browser = "不明ブラウザ"
    if "Edg/" in ua:
        browser = "Microsoft Edge"
    elif "Chrome/" in ua and "Safari/" in ua:
        browser = "Google Chrome"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Safari/" in ua and "Chrome/" not in ua:
        browser = "Safari"
    elif "Discord" in ua:
        browser = "Discord内蔵ブラウザ"

    return f"{os_name} / {browser}"


def resolve_network_details(ip: str, user_agent: str = "") -> dict:
    reverse_dns = "逆引き不可"
    dns_records = []
    isp_info = "不明"
    org_info = "不明"
    asn_info = "不明"
    geo_info = "不明"
    postal_code = "不明"
    coords_str = "不明"
    timezone_str = "不明"
    net_flags = []

    if ip and ip not in ("unknown", "127.0.0.1", "::1"):
        try:
            host, aliases, _ = socket.gethostbyaddr(ip)
            reverse_dns = host
            dns_records.append(f"PTR: {host}")
            if aliases:
                dns_records.append(f"Alias: {', '.join(aliases)}")
            fwd = socket.getaddrinfo(host, None)
            a_recs = sorted({sa[0] for fam, _, _, _, sa in fwd if fam == socket.AF_INET})
            if a_recs:
                dns_records.append(f"A: {', '.join(a_recs)}")
        except Exception:
            pass

        try:
            r2 = requests.get(f"https://ipwho.is/{ip}?lang=ja", timeout=6)
            if r2.status_code == 200:
                j2 = r2.json()
                if j2.get("success") is not False:
                    if j2.get("postal"):
                        postal_code = str(j2["postal"]).strip()
                    g2 = " ".join([p for p in (j2.get("country"), j2.get("region"), j2.get("city")) if p])
                    if g2:
                        geo_info = g2
                    if j2.get("latitude") is not None and j2.get("longitude") is not None:
                        coords_str = f"{j2['latitude']}, {j2['longitude']}"
                    tz_obj = j2.get("timezone")
                    if isinstance(tz_obj, dict) and tz_obj.get("id"):
                        timezone_str = tz_obj["id"]
                    elif isinstance(tz_obj, str) and tz_obj:
                        timezone_str = tz_obj
                    conn = j2.get("connection") or {}
                    isp_info = conn.get("isp") or "不明"
                    org_info = conn.get("org") or "不明"
                    if conn.get("asn"):
                        asn_info = f"AS{conn['asn']}"
                    sec = j2.get("security") or {}
                    if sec.get("vpn") or sec.get("proxy") or sec.get("tor"):
                        net_flags.append("プロキシ/VPN疑い")
                    if sec.get("hosting"):
                        net_flags.append("データセンター/ホスティング")
        except Exception:
            pass

        if postal_code == "不明" or geo_info == "不明" or isp_info == "不明":
            try:
                fields = "status,country,regionName,city,zip,lat,lon,timezone,isp,org,as,mobile,proxy,hosting,reverse"
                r = requests.get(f"http://ip-api.com/json/{ip}?fields={fields}&lang=ja", timeout=6)
                if r.status_code == 200:
                    j = r.json()
                    if j.get("status") == "success":
                        if geo_info == "不明":
                            geo_parts = [p for p in (j.get("country"), j.get("regionName"), j.get("city")) if p]
                            if geo_parts:
                                geo_info = " ".join(geo_parts)
                        if postal_code == "不明" and j.get("zip"):
                            postal_code = str(j["zip"]).strip()
                        if coords_str == "不明" and j.get("lat") is not None and j.get("lon") is not None:
                            coords_str = f"{j['lat']}, {j['lon']}"
                        if timezone_str == "不明" and j.get("timezone"):
                            timezone_str = str(j["timezone"])
                        if isp_info == "不明":
                            isp_info = j.get("isp") or "不明"
                        if org_info == "不明":
                            org_info = j.get("org") or "不明"
                        if asn_info == "不明":
                            asn_info = j.get("as") or "不明"
                        if j.get("mobile") and "モバイル回線" not in net_flags:
                            net_flags.append("モバイル回線")
                        if j.get("proxy") and "プロキシ/VPN疑い" not in net_flags:
                            net_flags.append("プロキシ/VPN疑い")
                        if j.get("hosting") and "データセンター/ホスティング" not in net_flags:
                            net_flags.append("データセンター/ホスティング")
                        if j.get("reverse") and reverse_dns == "逆引き不可":
                            reverse_dns = j["reverse"]
                            dns_records.append(f"PTR: {reverse_dns}")
            except Exception:
                pass

    return {
        "reverse_dns": reverse_dns,
        "dns_records": " / ".join(dns_records) if dns_records else "レコードなし",
        "isp": isp_info,
        "org": org_info,
        "asn": asn_info,
        "geo": geo_info,
        "postal": postal_code,
        "coords": coords_str,
        "timezone": timezone_str,
        "net_flags": " / ".join(net_flags) if net_flags else "通常回線",
        "device": parse_user_agent(user_agent),
        "user_agent": user_agent[:300] if user_agent else "不明",
    }


def _ip_doc_id(ip: str) -> str:
    return ip.replace("/", "_").replace(":", "_").replace(".", "_")


def is_ip_blocked(ip: str) -> dict | None:
    if not db or not ip or ip in ("unknown", "IP not recorded", "IP fetch failed", "Database not connected"):
        return None
    try:
        doc = db.collection("blocked_ips").document(_ip_doc_id(ip)).get()
        if doc.exists:
            data = doc.to_dict() or {"ip": ip, "reason": "IPブロック済み"}
            expires_at = data.get("expires_at_ts")
            if expires_at and float(expires_at) > 0 and time.time() > float(expires_at):
                db.collection("blocked_ips").document(_ip_doc_id(ip)).delete()
                return None
            return data
    except Exception as e:
        logger.warning(f"is_ip_blocked error: {e}")
    return None


def get_blacklisted_server_ids() -> set[str]:
    if not db:
        return set()
    try:
        return {doc.id for doc in db.collection("blacklisted_servers").stream()}
    except Exception:
        return set()


def find_same_ip_users(user_id: int, ip: str) -> list[dict]:
    if not db or not ip or ip in ("unknown", "127.0.0.1", "::1"):
        return []
    matches = []
    try:
        for doc in db.collection("verifications").where("ip", "==", ip).stream():
            if doc.id != str(user_id):
                d = doc.to_dict() or {}
                d["user_id"] = doc.id
                matches.append(d)
    except Exception as e:
        logger.warning(f"find_same_ip_users error: {e}")
    return matches


def save_user_data(user_id: int, data_dict: dict):
    if not db:
        logger.warning("Firestore db is None; save_user_data skipped.")
        return
    try:
        db.collection("verifications").document(str(user_id)).set(data_dict, merge=True)
    except Exception as e:
        logger.error(f"Firestore save error ({user_id}): {e}")


def get_user_data(user_id: int) -> dict | None:
    if not db:
        return None
    try:
        doc = db.collection("verifications").document(str(user_id)).get()
        if doc.exists:
            return doc.to_dict() or {}
    except Exception as e:
        logger.warning(f"get_user_data error ({user_id}): {e}")
    return None


def discord_add_role(user_id: int, role_id: int) -> bool:
    if not BOT_TOKEN or not TARGET_GUILD_ID or not role_id:
        logger.warning(
            f"discord_add_role skipped: BOT_TOKEN={bool(BOT_TOKEN)}, TARGET_GUILD_ID={TARGET_GUILD_ID}, role_id={role_id}"
        )
        return False
    url = f"https://discord.com/api/v10/guilds/{TARGET_GUILD_ID}/members/{user_id}/roles/{role_id}"
    headers = {"Authorization": f"Bot {BOT_TOKEN}"}
    try:
        r = requests.put(url, headers=headers, timeout=10)
        if r.status_code in (200, 204):
            logger.info(f"Discord role assigned: user={user_id}, role={role_id}")
            return True
        logger.warning(f"Discord role assign failed ({role_id}): {r.status_code} {r.text}")
        return False
    except Exception as e:
        logger.warning(f"Discord role assign error: {e}")
        return False


def discord_send_mod_log(title: str, description: str, color: int = 0x5865F2):
    if not BOT_TOKEN or MOD_LOG_CHANNEL_ID == 0:
        return
    url = f"https://discord.com/api/v10/channels/{MOD_LOG_CHANNEL_ID}/messages"
    headers = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "embeds": [
            {
                "title": title[:256],
                "description": description[:4000],
                "color": color,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        ]
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=10)
        if r.status_code not in (200, 201):
            logger.warning(f"Discord log send failed: {r.status_code} {r.text}")
    except Exception as e:
        logger.warning(f"Discord log send error: {e}")


app = Flask(__name__)
app.secret_key = (os.getenv("FLASK_SECRET_KEY") or os.getenv("SECRET_KEY") or "samon-bot-secret-key").strip()
state_serializer = URLSafeTimedSerializer(app.secret_key)

STEP1_DISCORD_AUTH_TEMPLATE = """
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Discord認証（ステップ1/2）</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;max-width:440px;">
    <h1>ステップ1/2: Discordアカウント連携</h1>
    <p style="color:#b4b4bc;line-height:1.7;">
      まずはDiscordの認証画面でアカウント情報とメールアドレスの取得を許可してください。<br>
      許可後、IPアドレス確認ページへ進みます。
    </p>
    <a href="{{ oauth_url }}" style="background:#5865F2;color:#fff;padding:12px 24px;border-radius:10px;text-decoration:none;font-weight:bold;display:inline-block;margin-top:20px;">Discordで許可する</a>
  </div>
</body>
</html>
"""

STEP2_IP_PAGE_TEMPLATE = """
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>IP確認・認証完了（ステップ2/2）</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;max-width:460px;">
    <h1 style="color:#80ff80;">ステップ2/2: IPアドレス取得完了</h1>
    <p style="color:#d4d4dc;line-height:1.7;">
      認証情報の保存とアクセス元IPアドレス（<code>{{ ip_address }}</code>）の確認が完了し、メンバーロール付与処理を実行しました。
    </p>
    <p style="color:#aaa;font-size:14px;">ロール付与ステータス: <strong>{{ role_status }}</strong></p>
    <a href="{{ questionnaire_url }}" style="background:#5865F2;color:#fff;padding:12px 24px;border-radius:10px;text-decoration:none;font-weight:bold;display:inline-block;margin-top:16px;">アンケートに進む</a>
  </div>
</body>
</html>
"""

QUESTIONNAIRE_TEMPLATE = """
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>アンケート</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;padding:20px;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:30px;border-radius:18px;width:100%;max-width:500px;">
    <h1 style="color:#80ff80;text-align:center;margin-bottom:15px;">スペシャルアンケート</h1>
    <form action="/submit-answers" method="POST">
      <input type="hidden" name="token" value="{{ q_token }}">
      <div style="margin-bottom:15px;"><label>自分は面白いと思いますか？</label>
        <select name="q1_funny" style="width:100%;padding:8px;background:#222;color:#fff;border-radius:6px;"><option value="はい">はい</option><option value="いいえ">いいえ</option></select>
      </div>
      <div style="margin-bottom:15px;"><label>主なゲーム環境は？</label>
        <select name="q2_platform" style="width:100%;padding:8px;background:#222;color:#fff;border-radius:6px;"><option value="PC">PC</option><option value="スマホ">スマホ</option><option value="その他">その他</option></select>
      </div>
      <div style="margin-bottom:15px;"><label>趣味やマイブーム（野球 / サッカー / バスケ / 工作 / プログラミング 等）</label>
        <input type="text" name="q3_hobby" placeholder="例: 野球、プログラミング" required style="width:100%;padding:8px;background:#222;color:#fff;border-radius:6px;border:1px solid #444;">
      </div>
      <button type="submit" style="width:100%;padding:12px;background:#5865F2;color:#fff;border:none;border-radius:10px;font-weight:bold;cursor:pointer;">回答を送信してロールを受け取る</button>
    </form>
  </div>
</body>
</html>
"""

DONE_TEMPLATE = """
<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8"><title>完了</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;">
    <h1 style="color:#80ff80;">すべて完了しました！</h1>
    <p>Discordアプリに戻ってご確認ください！</p>
  </div>
</body>
</html>
"""

BLOCKED_TEMPLATE = """
<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8"><title>アクセス拒否</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;max-width:440px;">
    <h1 style="color:#ff6b6b;">認証拒否</h1>
    <p>{{ msg or "このIPアドレス、アカウント、または所属サーバーはブロック対象のため認証できません。" }}</p>
  </div>
</body>
</html>
"""


def _get_client_ip() -> str:
    ip_address = request.headers.get("X-Forwarded-For", request.remote_addr) or "unknown"
    if "," in ip_address:
        ip_address = ip_address.split(",")[0].strip()
    return ip_address


def _build_oauth_url(user_id: int) -> str:
    state_token = state_serializer.dumps({"user_id": user_id, "purpose": "email_auth"})
    encoded_redirect = quote(REDIRECT_URI, safe="")
    encoded_state = quote(state_token, safe="")
    return (
        f"https://discord.com/api/oauth2/authorize"
        f"?client_id={CLIENT_ID}"
        f"&redirect_uri={encoded_redirect}"
        f"&response_type=code"
        f"&scope=identify%20email%20guilds%20guilds.join"
        f"&state={encoded_state}"
    )


def _build_ip_verify_url(user_id: int) -> str:
    base = WEB_URL if WEB_URL else f"http://localhost:{PORT}"
    ip_token = state_serializer.dumps({"user_id": user_id, "purpose": "ip_verify"})
    return f"{base}/ip-verify/{ip_token}"


def _build_questionnaire_token(user_id: int) -> str:
    return state_serializer.dumps({"user_id": user_id, "purpose": "questionnaire"})


def _build_questionnaire_url(user_id: int) -> str:
    base = WEB_URL if WEB_URL else f"http://localhost:{PORT}"
    return f"{base}/q/{_build_questionnaire_token(user_id)}"


@app.route("/")
@app.route("/ping")
@app.route("/health")
def ping():
    return "Auth server is running!", 200


@app.route("/discord-auth/<token>")
def discord_auth_entry(token):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503

    try:
        payload = state_serializer.loads(token, max_age=900)
        user_id = int(payload.get("user_id"))
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return render_template_string(
            BLOCKED_TEMPLATE,
            msg="認証リンクの有効期限（15分）が切れているか、無効なURLです。Discordから再度ボタンを押してください。",
        ), 400

    session["target_user_id"] = user_id
    return render_template_string(STEP1_DISCORD_AUTH_TEMPLATE, oauth_url=_build_oauth_url(user_id))


@app.route("/v/<token>")
def verify_token(token):
    return discord_auth_entry(token)


@app.route("/verify/<int:user_id>")
def verify(user_id):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503
    session["target_user_id"] = user_id
    return render_template_string(STEP1_DISCORD_AUTH_TEMPLATE, oauth_url=_build_oauth_url(user_id))


@app.route("/oauth/login/<int:user_id>")
def oauth_login(user_id):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503
    session["target_user_id"] = user_id
    return redirect(_build_oauth_url(user_id))


@app.route("/oauth/callback")
def oauth_callback():
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503

    code = request.args.get("code")
    state_param = request.args.get("state")
    user_id = None

    if state_param:
        try:
            payload = state_serializer.loads(state_param, max_age=900)
            user_id = int(payload.get("user_id"))
        except (BadSignature, SignatureExpired, ValueError, TypeError):
            return "Invalid or expired state", 400
    else:
        user_id = session.get("target_user_id")

    if not code or not user_id:
        return "Error: missing code or user_id", 400

    try:
        token_res = requests.post(
            "https://discord.com/api/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
    except Exception as e:
        logger.error(f"Token request error: {e}")
        return "Token request failed", 500

    if token_res.status_code != 200:
        return f"Token error ({token_res.status_code}): {token_res.text}", 400

    access_token = token_res.json().get("access_token")
    if not access_token:
        return "Access token missing", 400

    try:
        headers = {"Authorization": f"Bearer {access_token}"}
        user_info = requests.get("https://discord.com/api/users/@me", headers=headers, timeout=10).json()
        guilds_res = requests.get("https://discord.com/api/users/@me/guilds", headers=headers, timeout=10)
        guilds_list = guilds_res.json() if guilds_res.status_code == 200 else []
    except Exception as e:
        logger.error(f"User info fetch error: {e}")
        return "User info error", 500

    username = user_info.get("username", str(user_id))
    global_name = user_info.get("global_name") or username
    avatar_hash = user_info.get("avatar")
    banner_hash = user_info.get("banner")
    avatar_url = (
        f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.png?size=512"
        if avatar_hash
        else "デフォルトアイコン"
    )
    banner_url = (
        f"https://cdn.discordapp.com/banners/{user_id}/{banner_hash}.png?size=1024"
        if banner_hash
        else "バナーなし"
    )

    blacklisted_ids = get_blacklisted_server_ids()
    user_guild_ids = {str(g.get("id")) for g in guilds_list if g.get("id")}
    hit_blacklisted = blacklisted_ids & user_guild_ids
    if hit_blacklisted:
        reason_str = f"禁止サーバー所属検知 (ID: {', '.join(hit_blacklisted)})"
        discord_send_mod_log(
            "🚫 禁止サーバー所属のため認証拒否",
            f"**ユーザー:** <@{user_id}> (`{username}` / `{user_id}`)\n**検知サーバーID:** `{', '.join(hit_blacklisted)}`",
            color=0xED4245,
        )
        return render_template_string(BLOCKED_TEMPLATE, msg=reason_str), 403

    if TARGET_GUILD_ID and BOT_TOKEN:
        try:
            requests.put(
                f"https://discord.com/api/v10/guilds/{TARGET_GUILD_ID}/members/{user_id}",
                headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
                json={"access_token": access_token},
                timeout=10,
            )
        except Exception as e:
            logger.warning(f"Guild join error: {e}")

    guild_names = [f"{g.get('name')} ({g.get('id')})" for g in guilds_list[:25]]

    save_user_data(
        user_id,
        {
            "user_id": str(user_id),
            "username": username,
            "display_name": global_name,
            "email": user_info.get("email", "none"),
            "access_token": access_token,
            "avatar_url": avatar_url,
            "banner_url": banner_url,
            "guilds": guild_names,
            "guild_ids": list(user_guild_ids),
            "email_verified_at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
        },
    )

    return redirect(_build_ip_verify_url(user_id))


@app.route("/ip-verify/<token>")
def ip_verify_page(token):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503

    try:
        payload = state_serializer.loads(token, max_age=900)
        user_id = int(payload.get("user_id"))
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return render_template_string(
            BLOCKED_TEMPLATE,
            msg="IP確認リンクの有効期限（15分）が切れているか、無効なURLです。Discordから再度認証ボタンを押してください。",
        ), 400

    ip_address = _get_client_ip()
    user_agent = request.headers.get("User-Agent", "")

    blocked_info = is_ip_blocked(ip_address)
    if blocked_info:
        exp_str = blocked_info.get("expires_at_str", "無期限")
        return render_template_string(
            BLOCKED_TEMPLATE,
            msg=f"このIPアドレスは制限されています（理由: {blocked_info.get('reason', '制限中')} / 解除予定: {exp_str}）。",
        ), 403

    existing = get_user_data(user_id) or {}
    username = existing.get("username", str(user_id))
    global_name = existing.get("display_name") or username
    avatar_url = existing.get("avatar_url", "デフォルトアイコン")

    net_info = resolve_network_details(ip_address, user_agent)
    same_ip_others = find_same_ip_users(user_id, ip_address)

    created_at_ts = ((user_id >> 22) + 1420070400000) / 1000.0
    age_days = max(0, int((time.time() - created_at_ts) // 86400))
    suspicious_flags = []
    if age_days <= 7:
        suspicious_flags.append(f"アカウント作成から{age_days}日経過（新規作成）")
    if avatar_url == "デフォルトアイコン":
        suspicious_flags.append("デフォルトアイコン")
    if same_ip_others:
        other_list = ", ".join(f"{x.get('username', x['user_id'])} (`{x['user_id']}`)" for x in same_ip_others[:5])
        suspicious_flags.append(f"同一IPの別アカウントあり: {other_list}")

    save_user_data(
        user_id,
        {
            "user_id": str(user_id),
            "ip": ip_address,
            "reverse_dns": net_info["reverse_dns"],
            "dns_records": net_info["dns_records"],
            "isp": net_info["isp"],
            "org": net_info["org"],
            "asn": net_info["asn"],
            "geo": net_info["geo"],
            "postal": net_info["postal"],
            "coords": net_info["coords"],
            "timezone": net_info["timezone"],
            "net_flags": net_info["net_flags"],
            "device": net_info["device"],
            "user_agent": net_info["user_agent"],
            "updated_at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
        },
    )

    role_granted = False
    if MEMBER_ROLE_ID != 0:
        role_granted = discord_add_role(user_id, MEMBER_ROLE_ID)

    role_status = (
        f"付与完了（ロールID: {MEMBER_ROLE_ID}）"
        if role_granted
        else (f"未付与（MEMBER_ROLE_ID={MEMBER_ROLE_ID} / Bot権限やロール位置を確認してください）" if MEMBER_ROLE_ID != 0 else "MEMBER_ROLE_ID 未設定")
    )

    discord_send_mod_log(
        "✅ 認証＆IP取得完了",
        (
            f"**表示名 / 名前:** {global_name} (`{username}`)\n"
            f"**ユーザーID:** `{user_id}`\n"
            f"**メール:** `{existing.get('email', '未取得')}`\n"
            f"**IP / 郵便番号:** `{ip_address}` / `{net_info['postal']}` ({net_info['geo']})\n"
            f"**ISP / 逆引き:** {net_info['isp']} / `{net_info['reverse_dns']}`\n"
            f"**機種・環境:** {net_info['device']}\n"
            f"**メンバーロール付与:** {'成功' if role_granted else '要確認'}"
        ),
        color=0x57F287,
    )

    if suspicious_flags:
        discord_send_mod_log(
            "⚠️ 要警戒アカウント・サブ垢検知",
            f"**対象:** <@{user_id}> (`{username}` / `{user_id}`)\n**IP:** `{ip_address}`\n**検知内容:**\n• " + "\n• ".join(suspicious_flags),
            color=0xFEE75C,
        )

    return render_template_string(
        STEP2_IP_PAGE_TEMPLATE,
        user_id=user_id,
        ip_address=ip_address,
        role_status=role_status,
        questionnaire_url=_build_questionnaire_url(user_id),
    )


@app.route("/q/<token>")
def questionnaire_by_token(token):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503

    try:
        payload = state_serializer.loads(token, max_age=1800)
        user_id = int(payload.get("user_id"))
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return render_template_string(
            BLOCKED_TEMPLATE,
            msg="アンケートリンクの有効期限が切れているか、無効なURLです。",
        ), 400

    session["target_user_id"] = user_id
    return render_template_string(QUESTIONNAIRE_TEMPLATE, q_token=_build_questionnaire_token(user_id))


@app.route("/questions/<int:user_id>")
def questions_page(user_id):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503

    session["target_user_id"] = user_id
    return render_template_string(QUESTIONNAIRE_TEMPLATE, q_token=_build_questionnaire_token(user_id))


@app.route("/submit-answers", methods=["POST"])
def submit_answers_signed():
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503

    token = request.form.get("token", "")
    try:
        payload = state_serializer.loads(token, max_age=1800)
        user_id = int(payload.get("user_id"))
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return render_template_string(
            BLOCKED_TEMPLATE,
            msg="フォームの有効期限が切れています。もう一度やり直してください。",
        ), 400

    return _process_questionnaire_submission(user_id)


@app.route("/submit-answers/<int:user_id>", methods=["POST"])
def submit_answers_legacy(user_id):
    allowed, time_msg = is_auth_time_allowed()
    if not allowed:
        return render_template_string(BLOCKED_TEMPLATE, msg=time_msg), 503
    return _process_questionnaire_submission(user_id)


def _process_questionnaire_submission(user_id: int):
    answers = {
        "q1_funny": request.form.get("q1_funny", ""),
        "q2_platform": request.form.get("q2_platform", ""),
        "q3_hobby": request.form.get("q3_hobby", ""),
    }
    roles_to_add = []
    if answers["q1_funny"] == "はい" and ROLE_IDS["面白い人"] != 0:
        roles_to_add.append(ROLE_IDS["面白い人"])
    if answers["q2_platform"] == "PC" and ROLE_IDS["PC勢"] != 0:
        roles_to_add.append(ROLE_IDS["PC勢"])
    elif answers["q2_platform"] == "スマホ" and ROLE_IDS["スマホ勢"] != 0:
        roles_to_add.append(ROLE_IDS["スマホ勢"])

    hobby = answers["q3_hobby"]
    for keyword, role_name in HOBBY_KEYWORD_ROLES:
        r_id = ROLE_IDS.get(role_name, 0)
        if keyword in hobby and r_id != 0 and r_id not in roles_to_add:
            roles_to_add.append(r_id)

    for r_id in roles_to_add:
        discord_add_role(user_id, r_id)

    save_user_data(user_id, {"answers": answers})
    return render_template_string(DONE_TEMPLATE)


if __name__ == "__main__":
    if not WEB_URL:
        logger.warning("WEB_URL / RENDER_EXTERNAL_URL is empty; OAuth redirect_uri will fall back to localhost.")
    app.run(host="0.0.0.0", port=PORT, debug=False)
