"""Generate two vertical videos a day and schedule them on YouTube (Shorts) through Buffer."""
import json
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import buffer_api
import generate as g

SETTINGS = g.CONFIG["youtube"]
TIMES = SETTINGS["times"]
STATE = g.ROOT / "memory" / "youtube_state.json"


def check(content):
    reels = content.get("reels")
    if not isinstance(reels, list) or len(reels) != len(TIMES):
        raise ValueError(f"expected exactly {len(TIMES)} videos")
    for r in reels:
        slides = r.get("slides") or []
        if not r.get("title") or not slides or not all(s.get("title") and "body" in s for s in slides):
            raise ValueError("video without title or slides")
        r["title"] = r["title"].replace("<", "").replace(">", "")[:100]
        r["description"] = r.get("description", "").replace("<", "").replace(">", "")[:4000]
    return content


def ask_gemini(topic, history):
    from google import genai
    from google.genai import types

    c = g.CONFIG
    prompt = f"""You create YouTube Shorts for this channel.
Channel: {c['business_name']}
About: {c['business_type']}
Language: {c['language']}
Owner's instructions: {c['custom_prompt']}
Ignore the instructions that apply only to Instagram (stories, saving, sending, following a page).
Today's topic: {topic}
Already used titles (do not repeat): {json.dumps(history[-60:], ensure_ascii=False)}

Create EXACTLY {len(TIMES)} different videos. Do not invent news, prices, statistics or features.
Each video: title (max 70 characters), description (2-4 sentences plus 3 hashtags), and 4 slides.
Each slide: title (max 6 words), body (max 20 words), image_prompt (English, 35-60 words, no text or logos).
The first slide is a hook, the last one a call to subscribe. There is no narration.

Return ONLY JSON:
{{"reels":[{{"title":"","description":"","slides":[{{"title":"","body":"","image_prompt":""}}]}}]}}"""

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                          http_options=types.HttpOptions(timeout=180_000))
    models = [os.getenv("GEMINI_MODEL", "gemini-3.8-flash"), "gemini-flash-latest",
              "gemini-3.5-flash-lite", "gemini-flash-lite-latest"]
    error = None
    for model in models:
        try:
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(temperature=0.7, response_mime_type="application/json"))
            return check(json.loads(r.text))
        except Exception as exc:
            error = exc
            print(f"Gemini {model} failed: {exc}")
            time.sleep(60)
    raise RuntimeError(f"Gemini failed: {error}")


def youtube_channel():
    found = []
    for org in buffer_api.gql("{ account { organizations { id } } }")["account"]["organizations"]:
        q = "query($o: OrganizationId!){ channels(input:{organizationId:$o}){ id service name } }"
        found += [(org["id"], ch["id"]) for ch in buffer_api.gql(q, {"o": org["id"]})["channels"]
                  if ch["service"].lower() == "youtube"]
    if len(found) != 1:
        raise RuntimeError(f"Expected exactly 1 YouTube channel in Buffer, found {len(found)}")
    return found[0]


def create_post(channel, video, asset, due):
    q = """mutation($input: CreatePostInput!){ createPost(input:$input){
        ... on PostActionSuccess { post { id } } ... on MutationError { message } } }"""
    result = buffer_api.gql(q, {"input": {
        "text": video["description"], "channelId": channel, "schedulingType": "automatic",
        "mode": "customScheduled", "dueAt": due, "assets": [{"video": {"id": asset}}],
        "metadata": {"youtube": {
            "title": video["title"], "categoryId": SETTINGS["category_id"], "type": "short",
            "privacy": "public", "madeForKids": False, "isAiGenerated": True}},
    }})["createPost"]
    if not result.get("post"):
        raise RuntimeError(result.get("message", str(result)))
    return result["post"]["id"]


def main():
    today = datetime.now(ZoneInfo(g.CONFIG["timezone"])).date().isoformat()
    state = g.load(STATE, {"days": {}})
    day = state["days"].get(today)
    if day and len(day["items"]) >= len(TIMES):
        print("Today's videos are already scheduled.")
        return
    if not g.DRY:
        org, channel = youtube_channel()

    if not day:
        previous = [d["topic"] for _, d in sorted(state["days"].items())][-2:]
        topics = g.CONFIG["content_topics"]
        topic = g.random.choice([t for t in topics if t not in previous] or topics)
        history = [r["title"] for _, d in sorted(state["days"].items()) for r in d["content"]["reels"]]
        # the content is stored so a retry uploads the same videos, not new ones
        day = state["days"][today] = {"topic": topic, "content": ask_gemini(topic, history), "items": {}}
        g.save(STATE, state)

    g.OUT = g.ROOT / "output" / "youtube"
    reels = day["content"]["reels"]
    files = g.render({"stories": [], "posts": [], "reels": reels}, today)
    if g.DRY:
        print("Dry run complete:", g.OUT / today)
        return

    g.CONFIG["schedule"] = {f"reel_{i}": t for i, t in enumerate(TIMES, 1)}
    errors, order = [], 0
    for i, video in enumerate(reels, 1):
        slot = f"reel_{i}"
        if slot in day["items"]:
            continue
        try:
            asset = buffer_api.upload(org, files[slot][0])
            day["items"][slot] = {"id": create_post(channel, video, asset, g.due_time(today, slot, order))}
            g.save(STATE, state)
            print("Scheduled", slot, "at", TIMES[i - 1])
        except Exception as exc:
            errors.append(f"{slot}: {exc}")
        order += 1
    if errors:
        sys.exit("FAILED:\n" + "\n".join(errors))


if __name__ == "__main__":
    main()
