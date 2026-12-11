#!/usr/bin/env python3
"""
Rewrite To My Voice — Supabase edition
--------------------------------------
Takes each viral post's transcript (or caption) and rewrites it into a
ready-to-film Chinese 口播 script in the owner's brand voice (from
brand_voice.md), writing the result to the `my_script` column. Edit
brand_voice.md to tune the persona/tone/red-lines — no code change needed.

Mirrors analyze_posts.py: highest-scoring posts first, HTTP-400 rejections
are marked so the queue moves on, Gemini (free tier) by default / Anthropic
when ANTHROPIC_API_KEY is set. Non-fatal by design: if the `my_script` column
is missing (older schema) it explains the one-line fix and exits 0 so the
Analyze → Deploy chain keeps running.

Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, GEMINI_API_KEY | ANTHROPIC_API_KEY
     NICHE (optional, default 自媒体内容; only used without brand_voice.md), GEMINI_MODEL (gemini-3.5-flash-lite),
     POST_LIMIT (60), REWRITE_ALL (set to "1" to redo every post after
     changing brand_voice.md)
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
NICHE_SET = (os.environ.get("NICHE") or "").strip()
NICHE = NICHE_SET or "自媒体内容"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
# Google 会陆续下线旧的免费档模型(gemini-2.0-flash、gemini-2.5-flash 都已经没了)。
# 遇到 404 就自动换下一个,不用改代码;想指定就设 GEMINI_MODEL 变量。
GEMINI_FALLBACKS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
_gemini_models = [GEMINI_MODEL] + [m for m in GEMINI_FALLBACKS if m != GEMINI_MODEL]
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
POST_LIMIT = int(os.environ.get("POST_LIMIT", "60"))
REWRITE_ALL = os.environ.get("REWRITE_ALL", "").strip()  # set to redo existing (voice change)
FAIL_MARK = "(改写失败)"
SKIP_TR = ("(转录失败)", "(视频不可用)", "(无口播内容)")

BRAND_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand_voice.md")


def load_brand():
    try:
        txt = open(BRAND_PATH, encoding="utf-8").read()
    except Exception:
        txt = ""
    txt = re.sub(r"<!--.*?-->", "", txt, flags=re.S)  # 示例只给人看,不喂给 AI
    m = re.search(r"^## ", txt, flags=re.M)
    if m:
        txt = txt[m.start():]                          # 开头的「怎么改」说明也不喂
    if "__NICHE__" in txt:
        print(f"brand_voice.md 还没改,先按 NICHE=「{NICHE}」套通用人设。"
              "改好文件后跑 Actions → Rewrite To My Voice(rewrite_all=1)整批重刷。")
    txt = txt.replace("__NICHE__", NICHE).strip()
    if txt:
        return txt
    return (f"你是一名做「{NICHE}」的短视频口播创作者。"
            "语气真诚、有画面、有落地步骤,不夸大、不承诺结果。不用 emoji、不用破折号。")


def build_system():
    # The script is written in ENGLISH. The persona file below is partly in
    # Chinese; its rules still apply, with the length rule converted to words.
    return (
        "You are a script writer for short talking-head videos. The PERSONA AND RULES section below "
        "describes the brand, voice, audience and red lines you must follow. Every line must sound like "
        "this person saying it, and every red line must be respected.\n\n"
        "Task: you get the transcript or caption of one viral competitor video (it may be in any language "
        "or from another field). Rewrite it into a script in ENGLISH that this person can read straight to camera:\n"
        "1. Keep the original hook and structure and pacing (borrow the structure only, never copy its sentences)\n"
        "2. Swap the topic, examples and scenes for the audience pain points in PERSONA AND RULES\n"
        "3. Use the voice in PERSONA AND RULES throughout, and break none of its red lines\n"
        "4. Follow the length, structure and ending in PERSONA AND RULES. Where it gives a length in Chinese "
        "characters (字), use about 1 English word per 3 characters (so 450-550 字 is about 150-185 words) "
        "and keep each phrase under about 12 words. If it gives no length, write about 30-60 seconds of speech "
        "with a strong hook as the first line and one soft call to action at the end\n"
        "5. Write in English only, even where the rules or the original post are in another language\n"
        "6. Never promise or imply guaranteed returns or results. No long dashes, no emoji\n"
        "7. Output only the script itself: no explanation, title, label or intro line\n\n"
        + "PERSONA AND RULES" + (f" (field: {NICHE_SET})" if NICHE_SET else "") + "\n" + load_brand()
    )


SYSTEM = build_system()


def _request(url, method="GET", data=None, headers=None, timeout=120):
    hdrs = headers or {}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", None)
        raw = resp.read()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError("HTTP %s non-JSON body: %r" % (status, raw[:300]))


def sb(path, method="GET", data=None, prefer=None):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key}  # new-style keys are not JWTs: apikey header only
    if prefer:
        headers["Prefer"] = prefer
    return _request(f"{SUPABASE_URL}/rest/v1/{path}", method, data, headers, 60)


def fetch_pending():
    flt = "" if REWRITE_ALL else "&my_script=is.null"
    rows = sb(
        "posts?select=post_id,competitor,caption,transcript,post_type,"
        "likes,comments,followers"
        + flt +
        "&order=viral_score.desc.nullslast"
    )
    # need real material to rewrite: a usable transcript or a decent caption
    # (length filters live here — PostgREST cannot filter on expressions)
    return [p for p in rows
            if len((p.get("transcript") or "") if (p.get("transcript") or "") not in SKIP_TR else "") > 30
            or len(p.get("caption") or "") > 50]


def build_prompt(p):
    tr = p.get("transcript") or ""
    if tr in SKIP_TR:
        tr = ""
    cap = (p.get("caption") or "")[:800]
    body = (f"Competitor account: @{p.get('competitor', '?')}\n"
            f"Stats: Likes {p.get('likes', '?')} | Comments {p.get('comments', '?')} | Followers {p.get('followers', '?')}\n")
    if tr:
        body += f"\nORIGINAL VIDEO TRANSCRIPT (main source for the rewrite)\n{tr[:2800]}\n"
    if cap:
        body += f"\nORIGINAL CAPTION (supporting reference)\n{cap}\n"
    body += "\nFollowing the system instructions, rewrite this viral post into an English script for the person in PERSONA AND RULES."
    return body


def rewrite_gemini(key, p):
    while True:
        model = _gemini_models[0]
        cfg = {"maxOutputTokens": 2000, "temperature": 0.85}
        if model.startswith("gemini-2.5-flash"):
            cfg["thinkingConfig"] = {"thinkingBudget": 0}  # 2.5 默认会"思考",会把输出额度吃光
        try:
            resp = _request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                "POST",
                {"system_instruction": {"parts": [{"text": SYSTEM}]},
                 "contents": [{"role": "user", "parts": [{"text": build_prompt(p)}]}],
                 "generationConfig": cfg},
                {"x-goog-api-key": key}, 90)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and len(_gemini_models) > 1:
                _gemini_models.pop(0)
                print(f"  model {model} not found (retired?) -> switching to {_gemini_models[0]}")
                continue
            raise
        cands = resp.get("candidates") or []
        if not cands:
            return ""
        parts = (cands[0].get("content") or {}).get("parts") or []
        return "".join(x.get("text", "") for x in parts if not x.get("thought")).strip()


def rewrite_anthropic(key, p):
    resp = _request(
        "https://api.anthropic.com/v1/messages", "POST",
        {"model": CLAUDE_MODEL, "max_tokens": 2000, "system": SYSTEM,
         "messages": [{"role": "user", "content": build_prompt(p)}]},
        {"x-api-key": key, "anthropic-version": "2023-06-01"}, 90)
    parts = resp.get("content") or []
    return "".join(x.get("text", "") for x in parts if x.get("type") == "text").strip()


def save(post_id, text):
    sb(f"posts?post_id=eq.{urllib.parse.quote(post_id)}", method="PATCH",
       data={"my_script": text[:4000]}, prefer="return=minimal")


def main():
    if not SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)
    anthropic_key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if anthropic_key:
        provider, delay = "anthropic", 0.5
        call = lambda p: rewrite_anthropic(anthropic_key, p)
    elif gemini_key:
        provider, delay = "gemini", 6.5  # 免费档约 10 次/分钟,留点余量
        call = lambda p: rewrite_gemini(gemini_key, p)
    else:
        print("No ANTHROPIC_API_KEY or GEMINI_API_KEY — skipping (non-fatal).")
        print("到仓库 Settings → Secrets and variables → Actions 加 GEMINI_API_KEY(Google AI Studio 免费拿)。")
        return
    print(f"[Provider] {provider} | [Niche] {NICHE}" + (" | REWRITE_ALL" if REWRITE_ALL else ""))

    try:
        queue = fetch_pending()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        # older schema without the column: tell the student the one-line fix and
        # exit 0 so the Analyze → Deploy chain is not blocked by this bonus step
        if exc.code == 400 and ("my_script" in body or '"42703"' in body):
            print("posts 表还没有 my_script 这一列(旧版 schema),这次跳过「我的稿」,其他步骤不受影响。")
            print("补上只要一句:Supabase → SQL Editor → 贴这行 → Run:")
            print("  alter table posts add column if not exists my_script text;")
            return
        raise
    print(f"{len(queue)} posts pending rewrite")
    if not queue:
        return
    if len(queue) > POST_LIMIT:
        print(f"capping at {POST_LIMIT} ({len(queue) - POST_LIMIT} left for next run)")
        queue = queue[:POST_LIMIT]

    ok = failed = 0
    for i, p in enumerate(queue, 1):
        who = p.get("competitor", "?")
        try:
            text = call(p)
            if not text:
                raise ValueError("empty response")
            save(p["post_id"], text)
            ok += 1
            print(f"[{i}/{len(queue)}] @{who} OK: {text[:50]}")
        except urllib.error.HTTPError as exc:
            failed += 1
            if exc.code == 400:
                try:
                    save(p["post_id"], FAIL_MARK)
                except Exception:
                    pass
                print(f"[{i}/{len(queue)}] @{who} REJECTED (marked)")
            elif exc.code == 429:
                print(f"[{i}/{len(queue)}] @{who} RATE LIMITED (wait 30s; leftovers next run)")
                time.sleep(30)
            else:
                print(f"[{i}/{len(queue)}] @{who} FAILED: HTTP {exc.code} (retry)")
        except Exception as exc:
            failed += 1
            print(f"[{i}/{len(queue)}] @{who} FAILED: {exc} (retry)")
        time.sleep(delay)

    print(f"Done: {ok} rewritten, {failed} failed")


if __name__ == "__main__":
    main()
