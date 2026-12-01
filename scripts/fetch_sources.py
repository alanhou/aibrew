#!/usr/bin/env python3
"""
Local content fetcher and post validator for AIBrew.

Fetches unprocessed items from Hacker News, GitHub Trending/Fast-Moving,
Hugging Face Models/Spaces, and YouTube channels (via public RSS + yt-dlp
subtitles) using only Python stdlib (+ optional requests/yt-dlp), so `agy`
can handle bilingual summarization directly without external LLM/YouTube API keys.
"""

import argparse
import datetime
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

YOUTUBE_CHANNELS = [
    "@Fireship",
    "@freecodecamp",
    "@AndrejKarpathy",
    "@LennysPodcast",
    "@lexfridman",
    "@baoyu_",
    "@AI-qb8eh",
    "@ycombinator",
    "@DwarkeshPatel",
]

CACHE_PATH = Path(".cache/youtube_channels.json")


def http_get(url: str, timeout: int = 15, headers: dict | None = None) -> tuple[int, str]:
    """Perform an HTTP GET using stdlib urllib and return (status_code, body_text)."""
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read()
            return resp.status, raw.decode(charset, errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def http_get_json(url: str, timeout: int = 15, headers: dict | None = None):
    status, text = http_get(url, timeout=timeout, headers=headers)
    if status != 200 or not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


class _ReadableTextExtractor(HTMLParser):
    """Lightweight stdlib HTML-to-text extractor skipping boilerplate tags."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "iframe"}
    BLOCK_TAGS = {"p", "div", "article", "section", "li", "h1", "h2", "h3", "h4", "br", "tr", "pre", "blockquote"}

    def __init__(self):
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
        elif tag == "title" and self._skip_depth == 0:
            self._in_title = True
        elif tag in self.BLOCK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.parts.append(data)

    def get_title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.title_parts)).strip()

    def get_text(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n\n", text)
        return text.strip()


def html_to_text(raw_html: str) -> tuple[str, str]:
    parser = _ReadableTextExtractor()
    try:
        parser.feed(raw_html)
    except Exception:
        pass
    return parser.get_title(), parser.get_text()


def get_today_str() -> str:
    return datetime.datetime.now(TZ).strftime("%Y-%m-%d")


def get_post_path(date_str: str | None = None) -> Path:
    d = date_str or get_today_str()
    return Path("_posts") / f"{d}-daily-ai-digest.md"


def extract_urls_from_post(path: Path, skip_title_only: bool = True) -> set[str]:
    """Extract already-published source URLs from a post file."""
    if not path.exists():
        return set()
    content = path.read_text(encoding="utf-8", errors="replace")

    # Strip YAML frontmatter before splitting blocks
    body = content
    if content.startswith("---\n"):
        end_fm = content.find("\n---\n", 4)
        if end_fm != -1:
            body = content[end_fm + 5 :]

    link_patterns = [
        r"\[Read Original / 阅读原文\]\((https?://[^\)]+)\)",
        r"\[View Repository / 查看仓库\]\((https?://[^\)]+)\)",
        r"\[Watch Video / 观看视频\]\((https?://[^\)]+)\)",
        r"\[View on Hugging Face / 在 Hugging Face 查看\]\((https?://[^\)]+)\)",
    ]

    # Split into item chunks around <!-- [Title-Only] --> markers so title-only items can be retried
    title_only_urls: set[str] = set()
    if skip_title_only:
        for match in re.finditer(r"<!-- \[Title-Only\] -->(.*?)(?=\n### |\n## |\Z)", body, flags=re.S):
            chunk = match.group(1)
            for pat in link_patterns:
                title_only_urls.update(re.findall(pat, chunk))

    all_urls: set[str] = set()
    for pat in link_patterns:
        all_urls.update(re.findall(pat, body))

    return all_urls - title_only_urls


def get_processed_urls(lookback_days: int = 2) -> tuple[set[str], set[str]]:
    """Return (processed_urls, today_title_only_urls)."""
    now = datetime.datetime.now(TZ)
    processed: set[str] = set()
    for offset in range(lookback_days):
        date_str = (now - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
        p = get_post_path(date_str)
        # Only skip title-only for today so today's title-only entries can be upgraded
        processed.update(extract_urls_from_post(p, skip_title_only=(offset == 0)))

    # Also detect today's title-only URLs explicitly
    today_path = get_post_path()
    today_title_only: set[str] = set()
    if today_path.exists():
        all_today = extract_urls_from_post(today_path, skip_title_only=False)
        full_today = extract_urls_from_post(today_path, skip_title_only=True)
        today_title_only = all_today - full_today

    return processed, today_title_only


def fetch_github_readme(url: str) -> str | None:
    match = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", url)
    if not match:
        return None
    owner, repo = match.groups()
    for branch in ("main", "master"):
        for name in ("README.md", "readme.md", "README.rst", "README.txt", "README"):
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{name}"
            status, text = http_get(raw_url, timeout=10)
            if status == 200 and len(text.strip()) > 100:
                return text[:10000]
    return None


def fetch_from_rss(url: str) -> tuple[str | None, str | None]:
    parsed = urllib.parse.urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    for feed_path in ("/feed", "/rss", "/feed.xml", "/rss.xml", "/atom.xml", "/blog/feed", "/blog/rss"):
        status, text = http_get(base_url + feed_path, timeout=10)
        if status != 200 or ("<rss" not in text and "<feed" not in text):
            continue
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            continue

        for item in root.findall(".//item"):
            link = item.find("link")
            if link is not None and link.text and url in link.text:
                title = item.find("title")
                content = item.find("{http://purl.org/rss/1.0/modules/content/}encoded")
                if content is None:
                    content = item.find("description")
                if content is not None and content.text:
                    _, clean = html_to_text(content.text)
                    return clean[:10000], (title.text.strip() if title is not None and title.text else "")

        for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            link = entry.find("{http://www.w3.org/2005/Atom}link")
            if link is not None and url in (link.get("href") or ""):
                title = entry.find("{http://www.w3.org/2005/Atom}title")
                content = entry.find("{http://www.w3.org/2005/Atom}content")
                if content is None:
                    content = entry.find("{http://www.w3.org/2005/Atom}summary")
                if content is not None and content.text:
                    _, clean = html_to_text(content.text)
                    return clean[:10000], (title.text.strip() if title is not None and title.text else "")
    return None, None


def fetch_article_content(url: str) -> tuple[str | None, str | None]:
    if "github.com/" in url and re.match(r"https?://github\.com/[^/]+/[^/#?]+/?$", url):
        readme = fetch_github_readme(url)
        if readme:
            return readme, None
        return None, None

    status, raw_html = http_get(url, timeout=12)
    if status == 200 and raw_html:
        lower_head = raw_html[:4000].lower()
        blocked = any(
            marker in lower_head
            for marker in ("just a moment", "enable javascript", "cf-browser-verification", "access denied")
        )
        title, text = html_to_text(raw_html)
        if not blocked and len(text) >= 400:
            return text[:10000], title

    rss_content, rss_title = fetch_from_rss(url)
    if rss_content and len(rss_content) >= 200:
        return rss_content, rss_title
    return None, None


def fetch_hn(processed_urls: set[str], today_title_only: set[str], limit: int = 3) -> list[dict]:
    print("Fetching Hacker News top stories...", file=sys.stderr)
    top_ids = http_get_json("https://hacker-news.firebaseio.com/v0/topstories.json")
    if not top_ids:
        return []

    results = []
    for item_id in top_ids[:20]:
        if len(results) >= limit:
            break
        item = http_get_json(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json")
        if not item or not item.get("url"):
            continue
        url = item["url"]
        if url in processed_urls:
            continue

        content, extracted_title = fetch_article_content(url)
        # If it was already a title-only entry today and still can't be fetched, skip re-adding it
        if not content and url in today_title_only:
            continue

        results.append(
            {
                "title": item.get("title") or extracted_title or url,
                "url": url,
                "score": item.get("score", 0),
                "content": content or "",
                "title_only": content is None,
                "replaces_title_only": bool(content and url in today_title_only),
            }
        )
        processed_urls.add(url)
    return results


def fetch_github_trending(processed_urls: set[str], limit: int = 3) -> list[dict]:
    print("Fetching GitHub Trending...", file=sys.stderr)
    status, page = http_get("https://github.com/trending", timeout=15)
    if status != 200 or not page:
        return []

    results = []
    # Each trending repo is inside <article class="Box-row">...</article>
    articles = re.findall(r'<article[^>]*class="[^"]*Box-row[^"]*"[^>]*>(.*?)</article>', page, flags=re.S)
    for block in articles:
        if len(results) >= limit:
            break
        h2_match = re.search(r"<h2[^>]*>.*?href=\"/([^\"]+)\"", block, flags=re.S)
        if not h2_match:
            continue
        repo_path = h2_match.group(1).strip("/")
        url = f"https://github.com/{repo_path}"
        if url in processed_urls:
            continue

        desc_match = re.search(r"<p[^>]*>(.*?)</p>", block, flags=re.S)
        description = html.unescape(re.sub(r"<[^>]+>", "", desc_match.group(1))).strip() if desc_match else ""
        description = re.sub(r"\s+", " ", description)

        lang_match = re.search(r'itemprop="programmingLanguage"[^>]*>(.*?)</span>', block, flags=re.S)
        language = html.unescape(lang_match.group(1)).strip() if lang_match else "Unknown"

        stars_match = re.search(r"([\d,]+\s+stars\s+today)", block, flags=re.I)
        stars_today = stars_match.group(1).strip() if stars_match else ""

        readme = fetch_github_readme(url) or ""
        results.append(
            {
                "title": repo_path,
                "url": url,
                "description": description,
                "language": language,
                "stars_today": stars_today,
                "readme": readme[:8000],
            }
        )
        processed_urls.add(url)
    return results


def fetch_github_fast_moving(processed_urls: set[str], limit: int = 2) -> list[dict]:
    print("Fetching GitHub Fast-Moving repos...", file=sys.stderr)
    week_ago = (datetime.datetime.now(TZ) - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    api_url = (
        f"https://api.github.com/search/repositories"
        f"?q=created:>{week_ago}&sort=stars&order=desc&per_page=10"
    )
    data = http_get_json(api_url, headers={"Accept": "application/vnd.github.v3+json"})
    if not data or not isinstance(data.get("items"), list):
        return []

    results = []
    for item in data["items"]:
        if len(results) >= limit:
            break
        url = item.get("html_url", "")
        if not url or url in processed_urls:
            continue
        readme = fetch_github_readme(url) or ""
        results.append(
            {
                "title": item.get("full_name", ""),
                "url": url,
                "description": item.get("description") or "",
                "language": item.get("language") or "Unknown",
                "stars": item.get("stargazers_count", 0),
                "readme": readme[:8000],
            }
        )
        processed_urls.add(url)
    return results


def fetch_huggingface_readme(path_slug: str) -> str:
    raw_url = f"https://huggingface.co/{path_slug}/raw/main/README.md"
    status, text = http_get(raw_url, timeout=10)
    if status == 200 and len(text.strip()) > 100:
        return text[:8000]
    return ""


def fetch_huggingface(processed_urls: set[str], model_limit: int = 3, space_limit: int = 2) -> list[dict]:
    print("Fetching Hugging Face trending models & spaces...", file=sys.stderr)
    results = []

    models = http_get_json("https://huggingface.co/api/models?sort=trendingScore&direction=-1&limit=10") or []
    added_models = 0
    for item in models:
        if added_models >= model_limit:
            break
        model_id = item.get("id", "")
        if not model_id:
            continue
        url = f"https://huggingface.co/{model_id}"
        if url in processed_urls:
            continue
        results.append(
            {
                "kind": "Model",
                "title": model_id,
                "url": url,
                "description": item.get("description") or (item.get("cardData") or {}).get("description") or "",
                "downloads": item.get("downloads", 0),
                "likes": item.get("likes", 0),
                "pipeline_tag": item.get("pipeline_tag") or "Unknown",
                "readme": fetch_huggingface_readme(model_id),
            }
        )
        processed_urls.add(url)
        added_models += 1

    spaces = http_get_json("https://huggingface.co/api/spaces?sort=trendingScore&direction=-1&limit=10") or []
    added_spaces = 0
    for item in spaces:
        if added_spaces >= space_limit:
            break
        space_id = item.get("id", "")
        if not space_id:
            continue
        url = f"https://huggingface.co/spaces/{space_id}"
        if url in processed_urls:
            continue
        results.append(
            {
                "kind": "Space",
                "title": space_id,
                "url": url,
                "description": item.get("description") or (item.get("cardData") or {}).get("description") or "",
                "likes": item.get("likes", 0),
                "sdk": item.get("sdk") or "Unknown",
                "readme": fetch_huggingface_readme(f"spaces/{space_id}"),
            }
        )
        processed_urls.add(url)
        added_spaces += 1

    return results


def load_channel_cache() -> dict[str, str]:
    if CACHE_PATH.exists():
        try:
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_channel_cache(cache: dict[str, str]) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def resolve_youtube_channel_id(handle: str, cache: dict[str, str]) -> str | None:
    if not handle.startswith("@"):
        return handle
    if handle in cache:
        return cache[handle]

    status, page = http_get(f"https://www.youtube.com/{handle}", timeout=12)
    if status != 200 or not page:
        return None

    for pattern in (
        r'"externalId":"(UC[a-zA-Z0-9_-]{22})"',
        r'channel_id=(UC[a-zA-Z0-9_-]{22})',
        r'"browseId":"(UC[a-zA-Z0-9_-]{22})"',
    ):
        m = re.search(pattern, page)
        if m:
            cid = m.group(1)
            cache[handle] = cid
            return cid
    return None


def clean_vtt(vtt_text: str) -> str:
    lines = []
    seen_last = ""
    for raw in vtt_text.splitlines():
        line = raw.strip()
        if (
            not line
            or line.startswith("WEBVTT")
            or line.startswith("Kind:")
            or line.startswith("Language:")
            or "-->" in line
            or line.isdigit()
        ):
            continue
        line = re.sub(r"<[^>]+>", "", line)
        line = html.unescape(line).strip()
        if line and line != seen_last:
            lines.append(line)
            seen_last = line
    return " ".join(lines)[:8000]


def fetch_youtube_transcript_ytdlp(video_url: str) -> str:
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        return ""
    with tempfile.TemporaryDirectory(prefix="aibrew-sub-") as tmpdir:
        cmd = [
            ytdlp,
            "--skip-download",
            "--write-subs",
            "--write-auto-subs",
            "--sub-lang",
            "en,en-US,en-GB,en-orig,zh-Hans,zh-CN",
            "--sub-format",
            "vtt",
            "--no-warnings",
            "--quiet",
            "-o",
            os.path.join(tmpdir, "sub.%(ext)s"),
            video_url,
        ]
        try:
            subprocess.run(cmd, timeout=25, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            return ""
        vtt_files = sorted(Path(tmpdir).glob("*.vtt"))
        if not vtt_files:
            return ""
        # Prefer English subtitles when available
        chosen = next((f for f in vtt_files if ".en" in f.name), vtt_files[0])
        return clean_vtt(chosen.read_text(encoding="utf-8", errors="replace"))


def fetch_youtube_channels(processed_urls: set[str], limit: int = 3, hours: int = 72) -> list[dict]:
    print("Fetching YouTube channels via public RSS...", file=sys.stderr)
    cache = load_channel_cache()
    cache_before = dict(cache)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)

    candidates = []
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }

    for handle in YOUTUBE_CHANNELS:
        cid = resolve_youtube_channel_id(handle, cache)
        if not cid:
            continue
        status, xml_text = http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=12)
        if status != 200 or not xml_text:
            continue
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            continue

        channel_name = (root.findtext("atom:title", default=handle, namespaces=ns) or handle).strip()
        for entry in root.findall("atom:entry", ns)[:4]:
            vid = entry.findtext("yt:videoId", namespaces=ns)
            pub_raw = entry.findtext("atom:published", namespaces=ns) or ""
            title = (entry.findtext("atom:title", namespaces=ns) or "").strip()
            if not vid or not pub_raw:
                continue
            try:
                pub_dt = datetime.datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if pub_dt < cutoff:
                continue

            url = f"https://www.youtube.com/watch?v={vid}"
            if url in processed_urls:
                continue
            desc = (entry.findtext("media:group/media:description", default="", namespaces=ns) or "").strip()
            candidates.append(
                {
                    "title": title,
                    "url": url,
                    "channel": channel_name,
                    "description": desc[:2500],
                    "published_at": pub_raw,
                }
            )

    if cache != cache_before:
        save_channel_cache(cache)

    candidates.sort(key=lambda x: x["published_at"], reverse=True)
    results = []
    for video in candidates:
        if len(results) >= limit:
            break
        if video["url"] in processed_urls:
            continue
        video["transcript"] = fetch_youtube_transcript_ytdlp(video["url"])
        results.append(video)
        processed_urls.add(video["url"])
    return results


def validate_and_update_post(post_path: Path) -> bool:
    """Ensure valid Jekyll YAML frontmatter and refresh exact item counts in description."""
    if not post_path.exists():
        print(f"Post file does not exist: {post_path}", file=sys.stderr)
        return False

    content = post_path.read_text(encoding="utf-8")
    if not content.startswith("---\n"):
        print(f"ERROR: Missing opening YAML frontmatter in {post_path}", file=sys.stderr)
        return False
    end_fm = content.find("\n---\n", 4)
    if end_fm == -1:
        print(f"ERROR: Missing closing YAML frontmatter delimiter in {post_path}", file=sys.stderr)
        return False

    frontmatter = content[: end_fm + 5]
    body = content[end_fm + 5 :]

    total_hn = len(re.findall(r"\[Read Original / 阅读原文\]", body))
    total_repos = len(re.findall(r"\[View Repository / 查看仓库\]", body))
    total_hf = len(re.findall(r"\[View on Hugging Face / 在 Hugging Face 查看\]", body))
    total_youtube = len(re.findall(r"\[Watch Video / 观看视频\]", body))

    # Count trending vs fast-moving accurately by section if both exist
    trending_section = re.search(
        r"## 🔥 GitHub Trending.*?(?=\n## |\Z)", body, flags=re.S
    )
    fast_section = re.search(
        r"## 🚀 Fast-Moving Repos.*?(?=\n## |\Z)", body, flags=re.S
    )
    if trending_section or fast_section:
        total_trending = len(re.findall(r"\[View Repository / 查看仓库\]", trending_section.group(0))) if trending_section else 0
        total_fast = len(re.findall(r"\[View Repository / 查看仓库\]", fast_section.group(0))) if fast_section else 0
    else:
        total_trending = min(total_repos, 3)
        total_fast = max(0, total_repos - 3)

    new_desc = (
        f"Today's digest: {total_hn} Hacker News articles, {total_trending} GitHub trending repos, "
        f"{total_fast} fast-moving projects, {total_youtube} YouTube videos, {total_hf} Hugging Face models. "
        f"今日精选：{total_hn}篇黑客新闻，{total_trending}个热门项目，{total_fast}个快速崛起项目，"
        f"{total_youtube}个YouTube视频，{total_hf}个Hugging Face模型。"
    )

    updated_fm = re.sub(r'description:\s*".*?"', f'description: "{new_desc}"', frontmatter, count=1)
    if updated_fm != frontmatter:
        post_path.write_text(updated_fm + body, encoding="utf-8")

    print(
        f"Validated {post_path}: {total_hn} HN, {total_trending} trending, "
        f"{total_fast} fast-moving, {total_hf} HF, {total_youtube} YouTube",
        file=sys.stderr,
    )
    return True


def main():
    parser = argparse.ArgumentParser(description="Fetch fresh tech digest sources or validate a post.")
    parser.add_argument("--output", help="Write fetched JSON payload to this file (default: stdout)")
    parser.add_argument("--validate-post", help="Validate YAML frontmatter and refresh counts for the given post file")
    args = parser.parse_args()

    if args.validate_post:
        ok = validate_and_update_post(Path(args.validate_post))
        sys.exit(0 if ok else 1)

    now = datetime.datetime.now(TZ)
    date_str = now.strftime("%Y-%m-%d")
    display_date = now.strftime("%B %d, %Y")
    post_path = get_post_path(date_str)

    processed_urls, today_title_only = get_processed_urls(lookback_days=2)

    hn = fetch_hn(processed_urls, today_title_only, limit=3)
    gh_trending = fetch_github_trending(processed_urls, limit=3)
    gh_fast = fetch_github_fast_moving(processed_urls, limit=2)
    hf = fetch_huggingface(processed_urls, model_limit=3, space_limit=2)
    yt = fetch_youtube_channels(processed_urls, limit=3, hours=72)

    total_new = len(hn) + len(gh_trending) + len(gh_fast) + len(hf) + len(yt)
    payload = {
        "date": date_str,
        "display_date": display_date,
        "post_file": str(post_path),
        "post_exists": post_path.exists(),
        "total_new_items": total_new,
        "sources": {
            "hacker_news": hn,
            "github_trending": gh_trending,
            "github_fast_moving": gh_fast,
            "huggingface": hf,
            "youtube": yt,
        },
    }

    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8")
        print(f"Wrote {total_new} new items to {out_path}", file=sys.stderr)
    else:
        print(encoded)


if __name__ == "__main__":
    main()
