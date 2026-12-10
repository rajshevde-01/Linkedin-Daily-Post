"""
Post to LinkedIn using the LinkedIn Community Management API.
Also handles confirmation status checking.
"""
import os
import sys
import json
import argparse
import requests
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Add scripts dir to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import LINKEDIN_ACCESS_TOKEN, LINKEDIN_PERSON_URN
from history import add_post_to_history
from notify_webhook import notify_failure as _notify_failure
from utils import text_to_unicode_bold, text_to_unicode_italic

def _send_failure_alert(message: str):
    """Fire-and-forget failure alert via webhook (best-effort)."""
    webhook_url = os.environ.get("SLACK_WEBHOOK_URL") or os.environ.get("DISCORD_WEBHOOK_URL")
    if webhook_url:
        try:
            _notify_failure(message, webhook_url)
        except Exception:
            pass  # Don't let alerting crash the process


def clean_markdown_for_linkedin(text: str) -> str:
    """
    Remove markdown artifacts (bold, italic, links, headers) and 
    convert to Unicode bold/italic for LinkedIn.
    """
    if not text:
        return text

    # Convert links [Title](URL) -> Title: URL first
    text = re.sub(r'\[(.*?)\]\((.*?)\)', r'\1: \2', text)

    # Protect URLs from formatting by temporarily masking them
    url_pattern = r'(https?://\S+)'
    urls = []
    def mask_url(m):
        urls.append(m.group(0))
        return f"XXURLTOKEN{len(urls)-1}XX"
    text = re.sub(url_pattern, mask_url, text)

    # Convert bold (**text** or __text__) to Unicode Bold
    text = re.sub(r'\*\*(.*?)\*\*', lambda m: text_to_unicode_bold(m.group(1)), text)
    text = re.sub(r'__(.*?)__', lambda m: text_to_unicode_bold(m.group(1)), text)
    
    # Convert italic (*text* or _text_) to Unicode Italic
    text = re.sub(r'\*(.*?)\*', lambda m: text_to_unicode_italic(m.group(1)), text)
    text = re.sub(r'(?<!\w)_(.*?)_(?!\w)', lambda m: text_to_unicode_italic(m.group(1)), text)
    
    # Remove headers (### Text -> Text)
    # We should still bold the header text
    text = re.sub(r'^#+\s+(.*?)$', lambda m: text_to_unicode_bold(m.group(1)), text, flags=re.MULTILINE)
    
    # Remove stray backticks
    text = text.replace('`', '')

    # Restore URLs
    for idx, u in enumerate(urls):
        text = text.replace(f"XXURLTOKEN{idx}XX", u)

    return text.strip()


def _enforce_linkedin_char_limit(text: str, max_chars: int = 2990) -> str:
    """Ensure post commentary stays within LinkedIn's 3000-character limit.
    Preserves trailing hashtags and source link when trimming.
    """
    if len(text) <= max_chars:
        return text

    print(f"[WARN] Post text ({len(text)} chars) exceeds LinkedIn {max_chars}-char limit. Trimming cleanly...")
    lines = text.splitlines()
    footer_lines = []
    body_lines = list(lines)

    # Preserve trailing hashtags and source link
    while body_lines and (
        not body_lines[-1].strip()
        or body_lines[-1].strip().startswith("#")
        or body_lines[-1].strip().startswith("🔗")
        or body_lines[-1].strip().startswith("Source:")
    ):
        footer_lines.insert(0, body_lines.pop())

    footer = "\n".join(footer_lines).strip()
    body = "\n".join(body_lines).strip()

    reserve = len(footer) + (2 if footer else 0) + 3  # +2 for \n\n, +3 for '...'
    allowed_body = max_chars - reserve
    if allowed_body < 200:
        return text[:max_chars - 3].rstrip() + "..."

    trimmed = body[:allowed_body]
    # Cut at last newline or space to avoid mid-word truncation
    last_break = max(trimmed.rfind("\n"), trimmed.rfind(". "), trimmed.rfind(" "))
    if last_break > allowed_body * 0.6:
        trimmed = trimmed[:last_break].rstrip()

    if footer:
        return f"{trimmed}...\n\n{footer}"
    return f"{trimmed}..."


def upload_image_to_linkedin(image_path: str) -> str:
    """Upload an image to LinkedIn and return the asset URN."""
    if not image_path or not os.path.exists(image_path):
        return ""
    
    print(f"[INFO] Uploading image to LinkedIn: {image_path}")
    
    # Step 1: Initialize the upload
    init_url = "https://api.linkedin.com/rest/images?action=initializeUpload"
    headers = {
        "Authorization": f"Bearer {LINKEDIN_ACCESS_TOKEN}",
        "Content-Type": "application/json",
        "LinkedIn-Version": "202601",
        "X-Restli-Protocol-Version": "2.0.0",
    }
    init_payload = {
        "initializeUploadRequest": {
            "owner": LINKEDIN_PERSON_URN
        }
    }
    
    try:
        resp = requests.post(init_url, headers=headers, json=init_payload)
        if resp.status_code != 200:
            print(f"[WARN] Image upload init failed: {resp.status_code} - {resp.text}")
            return ""
        
        data = resp.json()
        upload_url = data["value"]["uploadUrl"]
        image_urn = data["value"]["image"]
        
        # Step 2: Upload the binary image
        with open(image_path, "rb") as img_file:
            upload_headers = {
                "Authorization": f"Bearer {LINKEDIN_ACCESS_TOKEN}",
                "Content-Type": "application/octet-stream",
            }
            upload_resp = requests.put(upload_url, headers=upload_headers, data=img_file)
            
            if upload_resp.status_code not in (200, 201):
                print(f"[WARN] Image binary upload failed: {upload_resp.status_code}")
                return ""
        
        print(f"[SUCCESS] Image uploaded: {image_urn}")
        return image_urn
    except Exception as e:
        print(f"[WARN] Image upload failed: {e}")
        return ""


def upload_document(pdf_path: str) -> str:
    """Upload a PDF document to LinkedIn and return its URN."""
    if not LINKEDIN_ACCESS_TOKEN:
        print("[ERROR] LINKEDIN_ACCESS_TOKEN not set")
        return ""

    print(f"[INFO] Uploading document carousel to LinkedIn: {pdf_path}")

    # PDF uses the 'documents' namespace
    init_url = "https://api.linkedin.com/rest/documents?action=initializeUpload"
    headers = {
        "Authorization": f"Bearer {LINKEDIN_ACCESS_TOKEN}",
        "Content-Type": "application/json",
        "LinkedIn-Version": "202601",
        "X-Restli-Protocol-Version": "2.0.0",
    }
    init_payload = {
        "initializeUploadRequest": {
            "owner": LINKEDIN_PERSON_URN
        }
    }
    
    try:
        resp = requests.post(init_url, headers=headers, json=init_payload)
        if resp.status_code != 200:
            print(f"[WARN] Document upload init failed: {resp.status_code} - {resp.text}")
            return ""
        
        data = resp.json()
        upload_url = data["value"]["uploadUrl"]
        doc_urn = data["value"]["document"]
        
        # Step 2: Upload the binary PDF
        with open(pdf_path, "rb") as pdf_file:
            upload_headers = {
                "Authorization": f"Bearer {LINKEDIN_ACCESS_TOKEN}",
                "Content-Type": "application/octet-stream",
            }
            upload_resp = requests.put(upload_url, headers=upload_headers, data=pdf_file)
            
            if upload_resp.status_code not in (200, 201):
                print(f"[WARN] Document binary upload failed: {upload_resp.status_code}")
                return ""
        
        print(f"[SUCCESS] Document uploaded: {doc_urn}")
        return doc_urn
    except Exception as e:
        print(f"[WARN] Document upload failed: {e}")
        return ""

def upload_media(media_path: str) -> str:
    """Intelligently upload media based on file extension."""
    if not media_path:
        return ""
    if media_path.lower().endswith('.pdf'):
        return upload_document(media_path)
    return upload_image_to_linkedin(media_path)


def post_to_linkedin(text: str, media_urn: str = "", media_title: str = "", dry_run: bool = False) -> dict:
    """Publish a post to LinkedIn using the REST Posts API, optionally with an image or document."""
    if not LINKEDIN_ACCESS_TOKEN and not dry_run:
        print("[ERROR] LINKEDIN_ACCESS_TOKEN not set")
        sys.exit(1)

    if not LINKEDIN_PERSON_URN and not dry_run:
        print("[ERROR] LINKEDIN_PERSON_URN not set (e.g., 'urn:li:person:XXXXXXXX')")
        sys.exit(1)

    url = "https://api.linkedin.com/rest/posts"

    # Clean the markdown from the text before sending to LinkedIn
    cleaned_text = clean_markdown_for_linkedin(text)
    cleaned_text = _enforce_linkedin_char_limit(cleaned_text)

    headers = {
        "Authorization": f"Bearer {LINKEDIN_ACCESS_TOKEN}",
        "Content-Type": "application/json",
        "LinkedIn-Version": "202601",
        "X-Restli-Protocol-Version": "2.0.0",
    }

    payload = {
        "author": LINKEDIN_PERSON_URN or "urn:li:person:DRY_RUN",
        "commentary": cleaned_text,
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    
    # Attach media if available
    if media_urn:
        media_obj = {"id": media_urn}
        if media_urn.startswith("urn:li:document:"):
            # LinkedIn Documents API requires a title for documents/carousels
            media_obj["title"] = media_title or "Cybersecurity Architecture & Defense Brief"
        payload["content"] = {
            "media": media_obj
        }
        print(f"[INFO] Attaching media to post: {media_urn} (title: {media_obj.get('title', 'N/A')})")

    if dry_run:
        print(f"[DRY RUN] Would POST to {url} ({len(cleaned_text)} chars)")
        return {"id": "dry-run-id"}

    response = requests.post(url, headers=headers, json=payload, timeout=30)

    if response.status_code == 201:
        post_id = response.headers.get("x-restli-id", "unknown")
        print(f"[SUCCESS] Post published to LinkedIn! (ID: {post_id})")
        return {"id": post_id}
    elif response.status_code == 401:
        error_msg = (
            f"LinkedIn API returned 401 (Access Token Expired/Invalid): {response.text[:400]}\n"
            "ACTION REQUIRED: LinkedIn OAuth tokens expire every 60 days. "
            "Run `python scripts/get_linkedin_id.py` locally to re-authenticate, "
            "then update `LINKEDIN_ACCESS_TOKEN` in GitHub Secrets and `linkedin_credentials.json`."
        )
        print(f"[ERROR] {error_msg}")
        _send_failure_alert(error_msg)
        sys.exit(1)
    else:
        error_msg = f"LinkedIn API returned {response.status_code}: {response.text[:400]}"
        print(f"[ERROR] {error_msg}")
        _send_failure_alert(error_msg)
        sys.exit(1)



def _find_post_file(date_or_filename: str) -> Path | None:
    """Find a post file by exact path, stem, date, or glob prefix."""
    posts_dir = Path(__file__).parent.parent / "posts"
    # Try exact stem match
    candidate = posts_dir / f"{date_or_filename}.md"
    if candidate.exists():
        return candidate
    candidate_direct = posts_dir / date_or_filename
    if candidate_direct.exists() and candidate_direct.is_file():
        return candidate_direct
    # Try glob matching (e.g. 2026-11-07 matches 2026-11-07-1.md)
    matches = sorted(list(posts_dir.glob(f"{date_or_filename}*.md")))
    if matches:
        return matches[-1]
    return None


def read_post_file(date_str: str) -> tuple[str, dict]:
    """Read the generated post file and return (text, metadata)."""
    filepath = _find_post_file(date_str)
    if not filepath:
        posts_dir = Path(__file__).parent.parent / "posts"
        print(f"[ERROR] Post file not found for: {date_str} in {posts_dir}")
        sys.exit(1)

    content = filepath.read_text(encoding="utf-8")

    # Parse YAML frontmatter
    parts = content.split("---")
    metadata = {}
    post_text = content

    if len(parts) >= 3:
        import yaml
        try:
            metadata = yaml.safe_load(parts[1]) or {}
        except Exception as e:
            print(f"[WARN] YAML safe_load failed ({e}). Falling back to line-by-line frontmatter parser.")
            metadata = {}
            for line in parts[1].splitlines():
                if ":" in line:
                    key, val = line.split(":", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key in ("date", "status", "style", "image_path", "word_count", "generated_at"):
                        metadata[key] = val
        post_text = "---".join(parts[2:]).strip()

    return post_text, metadata


def update_post_status(date_str: str, new_status: str):
    """Update the status in the post's YAML frontmatter."""
    filepath = _find_post_file(date_str)
    if not filepath:
        return

    content = filepath.read_text(encoding="utf-8")
    # Simple replacement
    content = content.replace("status: pending", f"status: {new_status}")
    content = content.replace("status: confirmed", f"status: {new_status}")
    filepath.write_text(content, encoding="utf-8")
    print(f"[INFO] Updated post status to: {new_status} in {filepath.name}")


def check_confirmation_status(date_str: str) -> str:
    """
    Check if the user has confirmed/rejected the post.
    Checks the post file's status field.
    Returns: 'pending', 'confirmed', 'rejected', or 'not_found'
    """
    filepath = _find_post_file(date_str)
    if not filepath:
        return "not_found"

    content = filepath.read_text(encoding="utf-8")

    if "status: rejected" in content:
        return "rejected"
    elif "status: confirmed" in content:
        return "confirmed"
    elif "status: posted" in content:
        return "posted"
    else:
        return "pending"


def wait_for_exact_time(target_time_str: str):
    """Sleep until the exact time (HH:MM) in IST."""
    if not target_time_str:
        return
        
    ist = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(ist)
    
    try:
        hours, minutes = map(int, target_time_str.split(":"))
    except ValueError:
        print(f"[WARN] Invalid exact-time format: {target_time_str}. Expected HH:MM")
        return
        
    target_ist = now_ist.replace(hour=hours, minute=minutes, second=0, microsecond=0)
    delta_seconds = (target_ist - now_ist).total_seconds()
    
    if 0 < delta_seconds <= 3600:
        print(f"[INFO] Current IST time: {now_ist.strftime('%H:%M:%S')}")
        print(f"[INFO] Target  IST time: {target_ist.strftime('%H:%M:%S')}")
        print(f"[INFO] Sleeping for {int(delta_seconds)} seconds to guarantee exact posting time...")
        time.sleep(delta_seconds)
        print(f"[INFO] Woke up at exact time: {datetime.now(ist).strftime('%H:%M:%S')}! Posting now.")
    elif delta_seconds <= 0:
        print(f"[INFO] Target time {target_time_str} passed by {abs(int(delta_seconds))}s. Posting immediately.")
    else:
        print(f"[INFO] Target time {target_time_str} is >1 hr away. Posting immediately so CI doesn't timeout.")


def main():
    parser = argparse.ArgumentParser(description="Post to LinkedIn")
    parser.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"),
                        help="Date of the post to publish (YYYY-MM-DD)")
    parser.add_argument("--check-status", action="store_true",
                        help="Just check confirmation status, don't post")
    parser.add_argument("--force", action="store_true",
                        help="Post even if status is pending (auto-post after timeout)")
    parser.add_argument("--exact-time", default="",
                        help="Exact posting time in IST (e.g., '15:00' or '23:11')")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate and build payload without posting or modifying post status")
    args = parser.parse_args()

    if args.check_status:
        status = check_confirmation_status(args.date)
        print(f"[INFO] Post status for {args.date}: {status}")
        # Output for GitHub Actions
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a") as f:
                f.write(f"status={status}\n")
        return

    # Find all posts for the given date
    posts_dir = Path(__file__).parent.parent / "posts"
    post_files = sorted(list(posts_dir.glob(f"{args.date}-*.md")))
    if not post_files:
        post_files = [posts_dir / f"{args.date}.md"] if (posts_dir / f"{args.date}.md").exists() else []

    if not post_files:
        print(f"[INFO] No post files found for {args.date}.")
        return

    # Wait for exact time before proceeding to post
    if args.exact_time:
        wait_for_exact_time(args.exact_time)

    for filepath in post_files:
        filename = filepath.stem
        # check_confirmation_status string-matches the date_str
        status = check_confirmation_status(filename)

        if status == "posted":
            print(f"[INFO] Post {filename} already published. Skipping.")
            continue

        if status == "rejected":
            print(f"[INFO] Post {filename} was rejected by user. Skipping.")
            continue

        if status == "pending" and not args.force:
            print(f"[INFO] Post {filename} is pending confirmation. Use --force to post anyway.")
            continue

        # Read the post
        post_text, metadata = read_post_file(filename)
        
        # Upload media if available
        media_urn = ""
        media_path = metadata.get("image_path", "")
        if media_path and not os.path.exists(media_path):
            # Check relative to posts/images
            candidate = Path(__file__).parent.parent / "posts" / "images" / Path(media_path).name
            if candidate.exists():
                media_path = str(candidate)
            else:
                candidate_repo = Path(__file__).parent.parent / media_path
                if candidate_repo.exists():
                    media_path = str(candidate_repo)
                else:
                    print(f"[WARN] Media file not found: {media_path}")
                    media_path = ""

        if media_path and os.path.exists(media_path) and not args.dry_run:
            media_urn = upload_media(media_path)

        # Extract title for document attachment
        title_match = re.search(r"\*\*(.*?)\*\*", post_text)
        if not title_match:
            title_match = re.search(r"## (.*?)\n", post_text)
        doc_title = title_match.group(1).strip() if title_match else filename
        doc_title = re.sub(r"[^\w\s\-\.\,\(\)]", "", doc_title)[:100]

        # Post to LinkedIn
        print(f"[INFO] Publishing post {filename} to LinkedIn...")
        result = post_to_linkedin(post_text, media_urn=media_urn, media_title=doc_title, dry_run=args.dry_run)

        if args.dry_run:
            print(f"[DRY RUN] Skipping status update and history write for {filename}.")
            continue

        # Update status
        update_post_status(filename, "posted")

        # Add to history for engagement tracking
        title_match = re.search(r"## (.*?)\n", post_text)
        title = title_match.group(1) if title_match else filename
        link_match = re.search(r"🔗 Source: (https?://\S+)", post_text)
        link = link_match.group(1) if link_match else ""
        add_post_to_history(result["id"], title, link, post_text)

    print("[SUCCESS] Done!")


if __name__ == "__main__":
    main()
