from dotenv import load_dotenv

load_dotenv()

import json
import os
import re
import sqlite3
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone

import discord
from discord.ext import commands, tasks

# ================= [필수 설정: .env 파일에 넣으세요] =================
BOT_NAME = "jake"
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
try:
    CHANNEL_ID = int((os.environ.get("CHANNEL_ID") or "0").strip())
except ValueError:
    CHANNEL_ID = 0
KMA_AUTH_KEY = (os.environ.get("KMA_AUTH_KEY") or "").strip()
# 추가로 관리자 디스코드 사용자 ID를 쉼표로 구분해 넣을 수 있음 (선택)
ADMIN_USER_IDS = {
    int(x) for x in (os.environ.get("ADMIN_USER_IDS") or "").split(",") if x.strip().isdigit()
}
# ====================================================================

if not BOT_TOKEN or not KMA_AUTH_KEY:
    raise SystemExit(".env에 BOT_TOKEN과 KMA_AUTH_KEY를 넣어주세요.")
if CHANNEL_ID == 0:
    raise SystemExit(".env에 CHANNEL_ID(브리핑 채널 숫자 ID)를 넣어주세요.")

KST = timezone(timedelta(hours=9))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "jake_assistant.db")
NX, NY = 63, 89            # 전라북도 전주시 덕진구 격자 좌표
MID_TA_REG = "11F10201"    # 전주 (중기기온)
MID_LAND_REG = "11F10000"  # 전북 (중기육상예보)
MID_STN_ID = "146"         # 전주기상지청 (기상전망)

WEATHER_TTL = 600          # 초. 기상청 응답 캐시 시간
BRIEFING_COOLDOWN = 30     # 초. !브리핑 연속 호출 제한
EMBED_FIELD_LIMIT = 1024

_last_briefing_at = 0.0
_weather_cache = {"at": 0.0, "data": None}


def db_connect():
    return sqlite3.connect(DB_PATH)


with closing(db_connect()) as conn:
    conn.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, event_date TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS weather_archive(record_date TEXT PRIMARY KEY, sky TEXT, temp_range TEXT, pop INTEGER, wind REAL, warning TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS briefing_log(sent_date TEXT PRIMARY KEY, sent_at TEXT)")
    conn.commit()


def sanitize_error(text):
    """오류 문구에서 API 키와 URL 쿼리를 지운다."""
    out = str(text)
    if KMA_AUTH_KEY:
        out = out.replace(KMA_AUTH_KEY, "***")
    out = re.sub(r"authKey=[^&\s]*", "authKey=***", out)
    out = re.sub(r"https?://\S+", "[URL]", out)
    return out[:300]


def truncate(text, limit=EMBED_FIELD_LIMIT):
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def call_apihub_json(service_name, api_method, params):
    if not KMA_AUTH_KEY:
        raise RuntimeError("기상청 인증키가 없습니다.")
    params = dict(params)
    params["authKey"] = KMA_AUTH_KEY
    params["dataType"] = "JSON"
    params["numOfRows"] = "1000"
    params["pageNo"] = "1"
    query = urllib.parse.urlencode(params)
    host = ".".join(["apihub", "kma", "go", "kr"])
    path = "/".join(["", "api", "typ02", "openApi", service_name, api_method])
    url = "https://" + host + path + "?" + query
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
    except Exception as e:
        # HTTPError에는 키가 들어간 URL이 들어 있으므로 그대로 올리지 않는다.
        raise RuntimeError(f"기상청 API 호출 실패: {type(e).__name__}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise RuntimeError("기상청 API 응답을 읽지 못했습니다.") from None
    header = data.get("response", {}).get("header", {})
    if header.get("resultCode") != "00":
        raise RuntimeError(f"{header.get('resultCode')}: {header.get('resultMsg')}")
    body = data.get("response", {}).get("body", {})
    items = body.get("items", {})
    item = items.get("item", []) if isinstance(items, dict) else []
    if isinstance(item, dict):
        item = [item]
    return item or []


def get_short_base_datetime():
    now = datetime.now(KST) - timedelta(minutes=15)
    base_hours = [2, 5, 8, 11, 14, 17, 20, 23]
    valid = [h for h in base_hours if h <= now.hour]
    if not valid:
        prev = now - timedelta(days=1)
        return prev.strftime("%Y%m%d"), "2300"
    return now.strftime("%Y%m%d"), f"{max(valid):02d}00"


def get_mid_tmfc():
    now = datetime.now(KST) - timedelta(minutes=15)
    if now.hour < 6:
        return (now - timedelta(days=1)).strftime("%Y%m%d") + "1800"
    elif now.hour < 18:
        return now.strftime("%Y%m%d") + "0600"
    else:
        return now.strftime("%Y%m%d") + "1800"


def get_kma_weather():
    fmap = {}
    outlook = "전주기상지청 기상 전망 데이터를 불러오는 중입니다."
    try:
        b_date, b_time = get_short_base_datetime()
        items = call_apihub_json(
            "VilageFcstInfoService_2.0",
            "getVilageFcst",
            {"base_date": b_date, "base_time": b_time, "nx": NX, "ny": NY},
        )
        sky_map = {"1": "맑음", "3": "구름많음", "4": "흐림"}
        pty_map = {"0": "", "1": "비", "2": "비/눈", "3": "눈", "4": "소나기(비)", "5": "빗방울(비)", "6": "빗방울눈날림", "7": "눈날림"}
        slot_data = {}
        for it in items:
            fdate = it["fcstDate"]
            dt_str = f"{fdate[:4]}-{fdate[4:6]}-{fdate[6:8]}"
            slot_data.setdefault((dt_str, it["fcstTime"]), {})[it["category"]] = it["fcstValue"]

        for (dt_str, _), vals in sorted(slot_data.items()):
            cur = fmap.setdefault(dt_str, {"date": dt_str, "sky": "맑음", "min": 999.0, "max": -999.0, "pop": 0, "ws": 0.0})
            if "TMP" in vals:
                t = float(vals["TMP"])
                cur["min"] = min(cur["min"], t)
                cur["max"] = max(cur["max"], t)
            if "TMN" in vals:
                cur["min"] = min(cur["min"], float(vals["TMN"]))
            if "TMX" in vals:
                cur["max"] = max(cur["max"], float(vals["TMX"]))
            if "POP" in vals:
                cur["pop"] = max(cur["pop"], int(vals["POP"]))
            if "WSD" in vals:
                cur["ws"] = max(cur["ws"], float(vals["WSD"]))
            pty_txt = pty_map.get(str(vals.get("PTY", "0")), "")
            sky_txt = sky_map.get(str(vals.get("SKY", "1")), "맑음")
            if pty_txt:
                cur["sky"] = pty_txt
            elif "비" not in cur["sky"] and "눈" not in cur["sky"]:
                cur["sky"] = sky_txt

        for cur in fmap.values():
            if cur["min"] == 999.0:
                cur["min"] = cur["max"] if cur["max"] != -999.0 else 0.0
            if cur["max"] == -999.0:
                cur["max"] = cur["min"]
    except Exception as e:
        print("❌ 단기예보 오류:", sanitize_error(e))

    try:
        tm_fc = get_mid_tmfc()
        ta_items = call_apihub_json("MidFcstInfoService", "getMidTa", {"regId": MID_TA_REG, "tmFc": tm_fc})
        land_items = call_apihub_json("MidFcstInfoService", "getMidLandFcst", {"regId": MID_LAND_REG, "tmFc": tm_fc})
        fcst_items = call_apihub_json("MidFcstInfoService", "getMidFcst", {"stnId": MID_STN_ID, "tmFc": tm_fc})
        if fcst_items and fcst_items[0].get("wfSv"):
            outlook = re.sub(r"\s+", " ", fcst_items[0]["wfSv"]).strip()

        base_dt = datetime.strptime(tm_fc[:8], "%Y%m%d").date()
        ta = ta_items[0] if ta_items else {}
        land = land_items[0] if land_items else {}

        # 중기예보는 3일 뒤부터 10일 뒤까지 제공한다.
        for day_num in range(3, 11):
            dt_str = (base_dt + timedelta(days=day_num)).strftime("%Y-%m-%d")
            if dt_str in fmap:
                continue
            t_min = ta.get(f"taMin{day_num}")
            t_max = ta.get(f"taMax{day_num}")
            if t_min is None or t_max is None:
                continue
            wf_am = land.get(f"wf{day_num}Am") or land.get(f"wf{day_num}") or "구름많음"
            wf_pm = land.get(f"wf{day_num}Pm") or wf_am
            rn_am = int(land.get(f"rnSt{day_num}Am") or land.get(f"rnSt{day_num}") or 0)
            rn_pm = int(land.get(f"rnSt{day_num}Pm") or rn_am)
            sky_comb = wf_pm if ("비" in wf_pm or "눈" in wf_pm) else wf_am
            fmap[dt_str] = {
                "date": dt_str,
                "sky": sky_comb,
                "min": float(t_min),
                "max": float(t_max),
                "pop": max(rn_am, rn_pm),
                "ws": 0.0,
            }
    except Exception as e:
        print("❌ 중기예보 오류:", sanitize_error(e))

    for dt, v in fmap.items():
        reasons = []
        if "눈" in v["sky"]:
            reasons.append("눈 예보")
        if "비" in v["sky"] or v["pop"] >= 60:
            reasons.append(f"비/강수({v['pop']}%)")
        if v["ws"] >= 9.0:
            reasons.append(f"강풍({round(v['ws'], 1)}m/s)")
        v["warning"] = " · ".join(reasons)
        v["is_alert"] = len(reasons) > 0
        v["temp_range"] = f"{int(round(v['min']))}° / {int(round(v['max']))}°"
    return fmap, outlook


def get_kma_weather_cached():
    now = time_module.monotonic()
    cached = _weather_cache.get("data")
    if cached and now - _weather_cache["at"] < WEATHER_TTL:
        return cached
    fmap, outlook = get_kma_weather()
    if fmap:
        _weather_cache["at"] = now
        _weather_cache["data"] = (fmap, outlook)
    return fmap, outlook


def save_weather_archive(today_str, fmap):
    if today_str not in fmap:
        return
    w = fmap[today_str]
    with closing(db_connect()) as c:
        c.execute(
            "INSERT OR REPLACE INTO weather_archive(record_date, sky, temp_range, pop, wind, warning) VALUES(?,?,?,?,?,?)",
            (today_str, w["sky"], w["temp_range"], w["pop"], round(w["ws"], 1), w["warning"]),
        )
        c.commit()


def build_daily_embed():
    now_kst = datetime.now(KST)
    today_date = now_kst.date()
    today_str = today_date.strftime("%Y-%m-%d")
    d7_str = (today_date + timedelta(days=7)).strftime("%Y-%m-%d")

    fmap, outlook = get_kma_weather_cached()
    save_weather_archive(today_str, fmap)

    alerts, weekly_lines = [], []
    for dt in sorted(fmap.keys()):
        w = fmap[dt]
        label = "오늘" if dt == today_str else dt[5:]
        if w["is_alert"]:
            alerts.append(f"**{label}** ({w['warning']})")
            weekly_lines.append(f"🚨 **{label}** | {w['sky']} | {w['temp_range']} — **[{w['warning']}]**")
        else:
            weekly_lines.append(f"• {label} | {w['sky']} | {w['temp_range']}")

    with closing(db_connect()) as c:
        rows = c.execute(
            "SELECT title, event_date FROM events WHERE event_date BETWEEN ? AND ? ORDER BY event_date, id",
            (today_str, d7_str),
        ).fetchall()

    rems = []
    for title, edate in rows:
        diff = (datetime.strptime(edate, "%Y-%m-%d").date() - today_date).days
        label = "오늘" if diff == 0 else f"D-{diff}"
        rems.append(f"📅 **[{label}]** {title} ({edate})")

    embed = discord.Embed(
        title=f"🤖 {BOT_NAME} 전주시 덕진구 브리핑 ({today_str})",
        color=0xFF3B30 if (alerts or rems) else 0x007AFF,
    )
    embed.add_field(name="🔔 다가오는 일정 (오늘 ~ 7일)", value=truncate("\n".join(rems) if rems else "예정된 일정이 없습니다."), inline=False)
    if alerts:
        embed.add_field(name="⚠️ 비 · 눈 · 강풍 강조 주의보", value=truncate("\n".join(alerts)), inline=False)
    embed.add_field(name="🌤️ 일별 · 주간 날씨", value=truncate("\n".join(weekly_lines) if weekly_lines else "데이터 없음"), inline=False)
    embed.add_field(name="📅 전주기상지청 기상 전망", value=truncate(outlook[:400]), inline=False)
    return embed


async def send_briefing(channel):
    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    await channel.send(embed=build_daily_embed())
    with closing(db_connect()) as c:
        c.execute("INSERT OR REPLACE INTO briefing_log(sent_date, sent_at) VALUES(?,?)", (today_str, datetime.now(KST).strftime("%H:%M:%S")))
        c.commit()


def parse_date(text):
    m = re.match(r"^!(\d{1,2})\s*월\s*(\d{1,2})\s*일(?:\s+(.*))?$", text.strip()) or re.match(r"^!(\d{1,2})/(\d{1,2})(?:\s+(.*))?$", text.strip())
    if not m:
        return None, None
    try:
        return date(datetime.now(KST).year, int(m.group(1)), int(m.group(2))), (m.group(3) or "").strip()
    except ValueError:
        return None, None


def is_admin(member):
    if member.id in ADMIN_USER_IDS:
        return True
    perms = getattr(member, "guild_permissions", None)
    if perms and (perms.administrator or perms.manage_messages):
        return True
    guild = getattr(member, "guild", None)
    return bool(guild and guild.owner_id == member.id)


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


@tasks.loop(time=time(hour=6, minute=0, tzinfo=KST))
async def morning_job():
    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    with closing(db_connect()) as c:
        sent = c.execute("SELECT 1 FROM briefing_log WHERE sent_date=?", (today_str,)).fetchone()
    channel = bot.get_channel(CHANNEL_ID)
    if not sent and channel:
        await send_briefing(channel)


@bot.event
async def on_ready():
    print(f"✅ [{BOT_NAME}] 로그인 완료: {bot.user}")
    if not morning_job.is_running():
        morning_job.start()
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")
    with closing(db_connect()) as c:
        sent = c.execute("SELECT 1 FROM briefing_log WHERE sent_date=?", (today_str,)).fetchone()
    channel = bot.get_channel(CHANNEL_ID)
    if now_kst.hour >= 6 and not sent and channel:
        await send_briefing(channel)


@bot.event
async def on_message(message):
    global _last_briefing_at
    if message.author.bot:
        return
    # 지정한 채널에서만 반응한다. 다른 채널·DM은 무시한다.
    if message.channel.id != CHANNEL_ID:
        return
    txt = message.content.strip()
    if not txt.startswith("!"):
        return
    if txt == "!브리핑":
        now = time_module.monotonic()
        if now - _last_briefing_at < BRIEFING_COOLDOWN:
            await message.reply("브리핑은 잠시 뒤에 다시 보낼 수 있어요.")
            return
        _last_briefing_at = now
        await send_briefing(message.channel)
        return
    tdate, rest = parse_date(txt)
    if not tdate:
        return
    today = datetime.now(KST).date()
    tstr = tdate.strftime("%Y-%m-%d")
    if rest.startswith("추가 "):
        if not is_admin(message.author):
            await message.reply("일정 추가는 관리자만 할 수 있어요.")
            return
        title = rest[3:].strip()[:200]
        if not title:
            await message.reply("일정 제목을 적어주세요.")
            return
        if tdate < today:  # 해가 지난 날짜면 내년으로 넘긴다.
            tdate = date(tdate.year + 1, tdate.month, tdate.day)
            tstr = tdate.strftime("%Y-%m-%d")
        with closing(db_connect()) as c:
            exists = c.execute("SELECT 1 FROM events WHERE event_date=? AND title=?", (tstr, title)).fetchone()
            if not exists:
                c.execute("INSERT INTO events(title, event_date) VALUES(?,?)", (title, tstr))
                c.commit()
        if exists:
            await message.reply(f"`{tstr}`에 같은 일정이 이미 있어요.")
            return
        await message.channel.send(f"✅ `{tstr}` 일정 등록: **{title}**")
        return
    if rest.startswith("제외"):
        if not is_admin(message.author):
            await message.reply("일정 제외는 관리자만 할 수 있어요.")
            return
        kw = rest[2:].strip()
        with closing(db_connect()) as c:
            if kw == "전체 확인":
                cur = c.execute("DELETE FROM events WHERE event_date=?", (tstr,))
            elif not kw:
                await message.reply(f"키워드를 적어주세요. 그 날 전체를 지우려면 `!{tdate.month}/{tdate.day} 제외 전체 확인`을 보내주세요.")
                return
            else:
                esc = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                cur = c.execute("DELETE FROM events WHERE event_date=? AND title LIKE ? ESCAPE '\\'", (tstr, f"%{esc}%"))
            cnt = cur.rowcount
            c.commit()
        await message.channel.send(f"🗑️ `{tstr}` 일정 {cnt}건 제외 완료" if cnt else "제외할 일정이 없습니다.")
        return

    diff = (tdate - today).days
    with closing(db_connect()) as c:
        evs = c.execute("SELECT title FROM events WHERE event_date=? ORDER BY id", (tstr,)).fetchall()
        arch = c.execute("SELECT sky, temp_range, pop, wind, warning FROM weather_archive WHERE record_date=?", (tstr,)).fetchone()
    is_red = False
    if diff < 0:
        w_txt = f"{arch[0]} | {arch[1]} | 강수 {arch[2]}% | 풍속 {arch[3]}m/s" if arch else "과거 기록 없음"
        is_red = bool(arch and arch[4])
    elif diff <= 10:
        fmap, out = get_kma_weather_cached()
        save_weather_archive(today.strftime("%Y-%m-%d"), fmap)
        if tstr in fmap:
            w = fmap[tstr]
            is_red = w["is_alert"]
            w_txt = f"{w['sky']} | {w['temp_range']} | 강수 {w['pop']}% | 풍속 {round(w['ws'], 1)}m/s" + (f"\n🚨 **{w['warning']}**" if is_red else "")
        else:
            w_txt = f"상세 예보 대기 중\n📅 {out[:250]}"
    else:
        _, out = get_kma_weather_cached()
        w_txt = f"10일 이후는 기상 전망으로 안내합니다.\n📅 {out[:300]}"
    embed = discord.Embed(title=f"📅 {tstr} (D{-diff:+d}) — {BOT_NAME}", color=0xFF3B30 if is_red else 0x007AFF)
    embed.add_field(name="📌 일정", value=truncate("\n".join([f"• {e[0]}" for e in evs]) if evs else "없음"), inline=False)
    embed.add_field(name="🌤️ 전주시 덕진구 날씨", value=truncate(w_txt), inline=False)
    await message.channel.send(embed=embed)


bot.run(BOT_TOKEN)
