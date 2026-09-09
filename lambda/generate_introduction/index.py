"""
Lambda function to generate the introduction section of the Bedrock Brief newsletter
"""

import json
import boto3
import os
import requests
import base64
import random
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from datetime import datetime, timezone
from botocore.config import Config
from botocore.exceptions import ClientError
from typing import Dict, Any, List, Optional
from newspaper import Article
from newspaper.network import _get_html_from_response
import sys

from utils import BEDROCK_SYSTEM_PROMPT, get_secret

# Get Bedrock model ID from environment variable
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "anthropic.claude-3-sonnet-20240229-v1:0")

# Get API keys from environment variables
SEARCH_API_KEY = get_secret("SEARCH_API_KEY")
YOUTUBE_API_KEY = get_secret("YOUTUBE_API_KEY")

# Articles we send to the model. We collect more candidates than this, because
# some pages fail to download, and keep the first that succeed.
MAX_ARTICLES = 5

# The search API's google_news engine stopped serving any query containing a
# site: term: it hangs for 90s and then returns 503. Positive and negative
# forms both fail, and the engine is fine without them, so the domain
# exclusions below are applied to the results instead of the query.
SEARCH_QUERY = "aws ai"
# The engine ignores `num` and serves 10 results a page. Measured, 15 of 20
# results for this query are AWS's own blog, which we exclude, so the page loop
# keeps going until it has enough usable candidates or runs out of pages.
SEARCH_PAGES_MAX = 4
CANDIDATE_TARGET = MAX_ARTICLES * 2
SEARCH_FETCH_WORKERS = 10

# aboutamazon.com is Amazon's own newsroom. The site: query never excluded it,
# because it is not a subdomain of amazon.com, but it is the same marketing
# copy the rest of this list keeps out.
EXCLUDED_DOMAINS = (
    "amazon.com",
    "aboutamazon.com",
    "wsj.com",
    "bloomberg.com",
    "youtube.com",
    "youtu.be",
    "investors.com",
    "reuters.com",
    "crn.com",
)

# Each result carries a publisher display name, so the excluded publishers can
# be dropped before we pay to download them. This is only an optimisation: the
# resolved-domain check is what guarantees the exclusion.
EXCLUDED_SOURCE_KEYWORDS = (
    "amazon web services",
    "about amazon",
    "reuters",
    "wall street journal",
    "bloomberg",
    "youtube",
    "investor",
    "crn",
)

# Every outbound call is bounded, so no single slow dependency can consume the
# whole Lambda budget. A healthy search now answers in 3-8s per page. The old
# 120s bound existed for a query the engine no longer serves, and it only meant
# the Lambda waited 90s to be told the search had failed.
SEARCH_TIMEOUT_SECONDS = 30
ARTICLE_TIMEOUT_SECONDS = 10
MAX_REDIRECTS = 5

# newspaper3k identifies itself as "newspaper/0.2.8", which many publishers
# refuse outright. A browser user agent raises how many articles we can read.
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# Use total_max_attempts, not max_attempts: botocore reads max_attempts as the
# number of RETRIES, so max_attempts=2 means three attempts and triples the
# worst case the time budget below is built on.
_bedrock = boto3.client(
    "bedrock-runtime",
    region_name="us-east-1",
    config=Config(
        read_timeout=45, connect_timeout=5, retries={"total_max_attempts": 2}
    ),
)
# Saving the introduction must not inherit botocore's 60s default read timeout.
_s3 = boto3.client(
    "s3",
    config=Config(
        read_timeout=10, connect_timeout=5, retries={"total_max_attempts": 2}
    ),
)

# Time budget, worst case, against the 420s Lambda:
#   search 120 (4 pages x 30) + article fetch 60 (one wave of 10 workers,
#   10s re-applied over 1 + MAX_REDIRECTS hops) + introduction 90 (2 x 45)
#   + S3 20 (2 x 10) = 290s.
# The candidate cap is what keeps the fetch to one wave. Without it a page is
# consumed whole, candidates reach 19, and the fetch becomes two waves.
# Each stage below refuses to start unless it can finish, so the Lambda returns
# a clean error to the agent instead of dying mid-run.
BEDROCK_STAGE_BUDGET_SECONDS = 140
# One image attempt is a model call plus the S3 upload of the bytes. Deriving
# the attempt budget from the model timeout alone made the check circular: the
# budget could never be exceeded because it was the same number.
IMAGE_MODEL_READ_TIMEOUT = 45
IMAGE_ATTEMPT_SECONDS = 70   # 45 model + 20 S3 + slack
IMAGE_STAGE_BUDGET_SECONDS = 170  # 90 prompt call + one 70s attempt + slack


def redact(text: str, secret: Optional[str]) -> str:
    """Remove a secret from text bound for the log."""
    if secret and secret in text:
        text = text.replace(secret, "REDACTED")
    return text


def is_excluded_source(source) -> bool:
    """True if the publisher display name is one we leave out.

    Anything that is not a string is not a name. Coercing one with str()
    reads a dict's punctuation as text, so {"name": "Reuters"} would match
    by accident. An unreadable name only costs a download, because the
    resolved-domain check is what guarantees the exclusion.
    """
    if not isinstance(source, str):
        return False
    name = source.lower()
    return any(k in name for k in EXCLUDED_SOURCE_KEYWORDS)


def is_excluded_domain(url: str) -> bool:
    """True if the URL is on a publisher we leave out of the introduction."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return any(host == d or host.endswith("." + d) for d in EXCLUDED_DOMAINS)


def fetch_aws_ai_news(api_key: str, page: int = 1) -> Optional[Dict]:
    """
    Fetch the latest Google News results about "aws ai".
    
    Args:
        api_key: The SearchAPI key
        page: 1-based page of results to fetch
        
    Returns:
        Dictionary containing the API response or None if error
    """
    url = "https://www.searchapi.io/api/v1/search"
    params = {
        "engine": "google_news",
        "q": SEARCH_QUERY,
        "time_period": "last_week",
        "page": page,
        "api_key": api_key
    }
    
    try:
        response = requests.get(url, params=params, timeout=SEARCH_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.RequestException as e:
        # requests puts the full URL in the message, and the key is a query
        # parameter, so logging the exception verbatim published the key.
        print(f"Error fetching news: {redact(str(e), api_key)}")
        return None
    except json.JSONDecodeError as e:
        print(f"Error parsing JSON response: {e}")
        return None


def fetch_article_html(url: str) -> Optional[Dict]:
    """
    Fetch an article page. Safe to run in a worker thread.

    Returns a dict with the resolved 'url' and its 'html', or None if failed.
    """
    try:
        # Fetch the page ourselves so we keep the resolved URL. The search API
        # returns Google redirect links, and newspaper3k discards the response,
        # so the introduction ended up linking to a redirector.
        # requests re-applies `timeout` to each redirect hop and follows up to
        # 30 by default, so the bound has to cap the hops too.
        session = requests.Session()
        session.max_redirects = MAX_REDIRECTS
        response = session.get(
            url,
            timeout=ARTICLE_TIMEOUT_SECONDS,
            headers={'User-Agent': _USER_AGENT},
            allow_redirects=True,
        )
        response.raise_for_status()

        # Reuse newspaper's own decoding, which recovers the charset from the
        # meta tag when the server sends none. Passing response.text directly
        # would turn those pages into mojibake.
        return {'url': response.url, 'html': _get_html_from_response(response)}
    except Exception as e:
        print(f"Error fetching article {url}: {e}")
        return None


def parse_article(url: str, html: str) -> Optional[Dict]:
    """
    Extract title and text from already-fetched HTML.

    Not thread safe: newspaper3k's Parser keeps the parsed document on the
    class, so this must run on one thread at a time.
    """
    try:
        # fetch_images=False: parse() otherwise requests every candidate image,
        # 5s each with no cap, which is unbounded work outside our timeout.
        article = Article(url, fetch_images=False)
        article.download(input_html=html)
        article.parse()

        return {
            'title': article.title,
            'text': article.text,
            'url': url
        }
    except Exception as e:
        print(f"Error parsing article {url}: {e}")
        return None


def send_to_bedrock(articles: List[Dict], model_id: str = BEDROCK_MODEL_ID) -> Optional[str]:
    """
    Send articles to Bedrock to generate a newsletter introduction.
    
    Args:
        articles: List of article dictionaries with 'title' and 'text' keys
        model_id: Bedrock model ID to use
        
    Returns:
        Generated newsletter introduction text or None if failed
    """
    try:
        # Prepare the articles content for the prompt
        articles_content = ""
        for i, article in enumerate(articles, 1):
            articles_content += f"\nArticle {i}: {article['title']}\n"
            articles_content += f"Link: {article['link']}\n"
            articles_content += f"Content: {article['text'][:3000]}...\n"  # Truncate to avoid token limits
        
        # Combine system prompt with user prompt
        full_prompt = f"""{BEDROCK_SYSTEM_PROMPT}

You are an AI assistant tasked with writing a 3-paragraph introduction for "The Bedrock Brief" newsletter, which is a weekly newsletter about AI on AWS.

Based on the following recent AWS AI news articles, write an engaging 3-paragraph introduction that:
1. Summarizes the key trends and developments in AWS AI from the past week
2. Highlights the most important news and their implications
3. Includes at least one markdown link to a news article
4. Doesn't assume anything about the contents of the rest of the newsletter

DO NOT ADD HEADINGS
RESPOND WITH ONLY THE INTRODUCTION CONTENT, NO OTHER TEXT. DO NOT INCLUDE ANYTHING ELSE LIKE "Here is a 3-paragraph introduction"
Do not include any intro, explanation, or preamble.

Articles:
{articles_content}
"""

        body = json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1000,
            "messages": [
                {
                    "role": "user",
                    "content": full_prompt
                }
            ]
        })
        
        response = _bedrock.invoke_model(
            body=body,
            modelId=model_id,
            accept="application/json",
            contentType="application/json"
        )
        
        response_body = json.loads(response.get('body').read())
        return response_body['content'][0]['text']
        
    except ClientError as e:
        print(f"Error calling Bedrock: {e}")
        return None
    except Exception as e:
        print(f"Unexpected error with Bedrock: {e}")
        return None


def get_news_articles() -> List[Dict]:
    """
    Fetch and process news articles for introduction generation.
    
    Returns:
        List of processed article dictionaries
    """
    # Get API key from environment variable
    api_key = SEARCH_API_KEY
    
    if not api_key:
        print("SEARCH_API_KEY is not set, so the introduction cannot be built")
        return []
    
    # Collect candidates across pages, keeping search order, until there are
    # enough to absorb the downloads that fail.
    candidates = []
    seen_links = set()
    skipped = 0
    for page_num in range(1, SEARCH_PAGES_MAX + 1):
        data = fetch_aws_ai_news(api_key, page_num)
        if not data or not data.get("organic_results"):
            break
        for result in data["organic_results"]:
            link = result.get("link")
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            if is_excluded_source(result.get("source")):
                skipped += 1
                continue
            candidates.append(result)
        if len(candidates) >= CANDIDATE_TARGET:
            break

    # A page is consumed whole, so the loop can overshoot. Trim to the target
    # to keep the fetch inside one wave of SEARCH_FETCH_WORKERS.
    pages_read = page_num
    candidates = candidates[:CANDIDATE_TARGET]

    print(f"{len(candidates)} candidates from {pages_read} page(s), "
          f"{skipped} skipped by publisher")

    if not candidates:
        print("No news results found.")
        return []
    
    print(f"Downloading {len(candidates)} candidate articles")

    # Fetch concurrently. Serially, one slow host consumed the whole Lambda
    # budget and every agent retry timed out.
    with ThreadPoolExecutor(max_workers=SEARCH_FETCH_WORKERS) as pool:
        fetched = list(pool.map(lambda r: fetch_article_html(r['link']), candidates))

    downloaded_articles = []
    excluded = 0
    seen_urls = set()
    for result, page in zip(candidates, fetched):
        if not page:
            continue
        # Two redirectors can lead to one story, and the dedupe above only saw
        # the opaque links.
        if page['url'] in seen_urls:
            continue
        seen_urls.add(page['url'])
        # Search results only ever carry a google.com redirect link, so the
        # publisher is not known until the redirects have been followed.
        if is_excluded_domain(page['url']):
            excluded += 1
            continue
        article_data = parse_article(page['url'], page['html'])
        if article_data and article_data.get('text'):
            downloaded_articles.append({
                'title': article_data.get('title') or result.get('title', 'No title'),
                'text': article_data['text'],
                'link': article_data.get('url') or result.get('link', '')
            })
        if len(downloaded_articles) == MAX_ARTICLES:
            break

    print(f"Downloaded {len(downloaded_articles)} of {len(candidates)} articles, "
          f"{excluded} excluded by domain")
    return downloaded_articles


def generate_introduction(cutoff_date: datetime, seconds_left=None) -> str:
    """
    Generate an introduction based on recent AWS AI news.
    
    Args:
        cutoff_date: The cutoff date for the newsletter as a datetime object with UTC timezone
        
    Returns:
        Generated introduction text
        
    Raises:
        Exception: If news fetching fails or Bedrock generation fails
    """
    # Validate cutoff_date is a datetime object with UTC timezone
    if not isinstance(cutoff_date, datetime):
        raise ValueError("cutoff_date must be a datetime object")
    
    # Get news articles
    articles = get_news_articles()
    
    if not articles:
        raise Exception("Failed to fetch news articles for introduction generation")
    
    # Refuse to start a Bedrock call that cannot finish. A clean error reaches
    # the agent; a Lambda timeout reaches nobody.
    if seconds_left and seconds_left() < BEDROCK_STAGE_BUDGET_SECONDS:
        raise Exception(
            f"Only {seconds_left():.0f}s left, too little to generate the "
            "introduction"
        )

    # Generate AI-powered introduction using Bedrock
    print(f"Generating introduction from {len(articles)} articles")
    ai_introduction = send_to_bedrock(articles)
    
    if not ai_introduction:
        raise Exception("Failed to generate introduction using Bedrock")
    
    return ai_introduction


def generate_image_prompt_from_introduction(introduction_text: str, model_id: str = BEDROCK_MODEL_ID) -> Optional[str]:
    """
    Use the primary LLM to generate a single high-quality image prompt for Titan based on the introduction.
    The prompt should describe a horizontal, text-free, creative feature image capturing the introduction's themes.
    """
    try:
        prompt = f"""Create a single creative prompt for an AI image model (Amazon Titan Image Generator) based on the newsletter introduction below.
Requirements:
- Make it obvious how it relates to the introduction text
- Use thick paint brush strokes and watercolor painting style
- Include at least one rock element
- No text, lettering, watermarks, logos, trademarks, or brand names
- Do not depict specific products, UIs, or copyrighted characters
- Horizontal/wide aspect composition suitable for a feature banner
- Keep under 30 words.
Respond with ONLY the image prompt text, no quotes or extra narration.

Introduction:\n{introduction_text}\n"""

        body = json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 300,
            "messages": [
                {
                    "role": "user",
                    "content": prompt
                }
            ]
        })

        response = _bedrock.invoke_model(
            body=body,
            modelId=model_id,
            accept="application/json",
            contentType="application/json"
        )
        response_body = json.loads(response.get('body').read())
        return response_body['content'][0]['text'].strip()
    except Exception as e:
        print(f"Error generating image prompt: {e}")
        return None


def generate_feature_image_and_upload(
    prompt: str, bucket_name: str, base_key: str, seconds_left=None
) -> Optional[str]:
    """
    Generate a horizontal feature image using Titan v2 and upload to S3.

    Args:
        seconds_left: Callable returning the Lambda time remaining, so we stop
            starting attempts we cannot finish. No bound applied when omitted.

    Returns the S3 key of the uploaded image on success, otherwise None.
    """
    try:
        # Stability text-to-image models live in us-west-2 (see config.py), so
        # the image client may target a different region than the text models.
        image_model_id = os.environ.get("IMAGE_MODEL_ID", "stability.stable-image-core-v1:1")
        image_region = os.environ.get("IMAGE_MODEL_REGION", "us-west-2")
        bedrock = boto3.client(
            'bedrock-runtime',
            region_name=image_region,
            config=Config(
                read_timeout=IMAGE_MODEL_READ_TIMEOUT,
                connect_timeout=5,
                retries={"total_max_attempts": 1},
            ),
        )
        s3_client = _s3

        seed = random.randint(0, 2_147_483_647)

        # Build safe attempt prompts: original with safety prefix plus abstract fallbacks
        safety_prefix = (
            "Abstract, text-free, no people or faces, no logos or trademarks, no brand names. "
        )
        attempts: List[str] = []
        if prompt:
            attempts.append((safety_prefix + (prompt or "")).strip())

        fallback_prompts = [
            "Abstract cartoony waves and circuit traces in deep blue and teal, clean minimal tech banner, no text or logos",
            "Isometric circuit board patterns and network nodes, monochrome line art, modern wide banner, no text or branding",
            "Gradient mesh with polygonal network lines and subtle glows, futuristic technology vibe, wide banner, no text or logos",
        ]
        attempts.extend(fallback_prompts)

        for idx, attempt_prompt in enumerate(attempts):
            if seconds_left and seconds_left() < IMAGE_ATTEMPT_SECONDS:
                print(f"Out of time for image attempt {idx+1}; stopping")
                return None
            try:
                safe_prompt = attempt_prompt.strip()[:512]
                # Stability text-to-image request schema (wide 16:9 banner).
                native_request = {
                    "prompt": safe_prompt,
                    "mode": "text-to-image",
                    "aspect_ratio": "16:9",
                    "output_format": "png",
                    "seed": seed + idx,
                }

                request = json.dumps(native_request)
                response = bedrock.invoke_model(
                    modelId=image_model_id,
                    body=request,
                    accept="application/json",
                    contentType="application/json",
                )
                model_response = json.loads(response["body"].read())

                # A non-null finish reason means the image was filtered/rejected.
                finish_reasons = model_response.get("finish_reasons") or [None]
                if finish_reasons[0]:
                    print(f"Image generation attempt {idx+1} filtered: {finish_reasons[0]}")
                    continue

                base64_image_data = model_response["images"][0]
                image_bytes = base64.b64decode(base64_image_data)
                key = f"{base_key}.png"
                s3_client.put_object(Bucket=bucket_name, Key=key, Body=image_bytes, ContentType="image/png")
                return key
            except Exception as e:
                err_text = str(e)
                print(f"Image generation attempt {idx+1} failed: {err_text}")
                # Try the next fallback prompt regardless of the failure mode.
                continue
    except Exception as e:
        print(f"Error generating or uploading feature image: {e}")
        return None


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """
    Generate introduction section for the Bedrock Brief newsletter
    """
    try:
        # Extract and validate cutoff_date from event parameters
        if 'parameters' not in event:
            raise ValueError("parameters are required but not provided")
        
        # Handle parameters as array of objects with name/value properties
        cutoff_date_str = None
        for param in event['parameters']:
            if param.get('name') == 'cutoff_date':
                cutoff_date_str = param.get('value')
                break
        
        if not cutoff_date_str:
            raise ValueError("cutoff_date parameter is required but not provided")
        
        # Convert string to datetime object with UTC timezone
        try:
            cutoff_date = datetime.strptime(cutoff_date_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError as e:
            raise ValueError(f"cutoff_date must be in format 'YYYY-MM-DD HH:MM:SS', got: {cutoff_date_str}")
        
        def seconds_left() -> float:
            return context.get_remaining_time_in_millis() / 1000

        # Generate the introduction
        response_text = generate_introduction(cutoff_date, seconds_left)

        # Save content to S3 instead of returning it
        bucket_name = os.environ.get("CONTENT_BUCKET_NAME")
        if not bucket_name:
            raise ValueError("CONTENT_BUCKET_NAME environment variable is required")

        s3_client = _s3
        
        # Generate filename based on template name and date
        date_str = cutoff_date.strftime("%Y-%m-%d")
        filename = f"introduction_{date_str}.md"
        
        # Upload content to S3
        s3_client.put_object(
            Bucket=bucket_name,
            Key=filename,
            Body=response_text,
            ContentType='text/markdown'
        )
        
        # Generate a feature image prompt using the LLM and create a Titan image.
        # The introduction is already saved, so a short budget costs the image
        # only, not the section.
        image_key = None
        if seconds_left() < IMAGE_STAGE_BUDGET_SECONDS:
            print(f"Skipping feature image; only {seconds_left():.0f}s left")
        else:
            image_prompt = generate_image_prompt_from_introduction(response_text)
            if image_prompt:
                base_key = f"introduction_{date_str}_feature"
                image_key = generate_feature_image_and_upload(
                    image_prompt, bucket_name, base_key, seconds_left
                )

        # Format response body for Bedrock agent
        response_body = {
            'TEXT': {
                'body': (
                    f"Introduction saved: s3://{bucket_name}/{filename}" +
                    (f" | Feature image: s3://{bucket_name}/{image_key}" if image_key else "")
                )
            }
        }
        
        function_response = {
            'actionGroup': event.get('actionGroup', ''),
            'function': event.get('function', ''),
            'functionResponse': {
                'responseBody': response_body
            }
        }
        
        # Get session attributes from event
        session_attributes = event.get("sessionAttributes", {})
        prompt_session_attributes = event.get("promptSessionAttributes", {})
        
        # Create full response
        full_response = {
            'messageVersion': '1.0',
            'response': function_response,
            'sessionAttributes': session_attributes,
            'promptSessionAttributes': prompt_session_attributes
        }
        
        # Return proper Bedrock agent response format
        return full_response
        
    except Exception as e:
        # Error response in same format
        error_text = f"Error occurred while generating introduction: {str(e)}"
        # The agent contract requires a well-formed response, so this
        # handler cannot raise. Emit a marker instead: a log metric
        # filter alarms on it, otherwise the failure is invisible.
        print(f"BEDROCK_BRIEF_SECTION_FAILURE generate_introduction: {str(e)}")
        
        response_body = {
            'TEXT': {
                'body': error_text
            }
        }
        
        function_response = {
            'actionGroup': event.get('actionGroup', ''),
            'function': event.get('function', ''),
            'functionResponse': {
                'responseBody': response_body
            }
        }
        
        session_attributes = event.get("sessionAttributes", {})
        prompt_session_attributes = event.get("promptSessionAttributes", {})
        
        full_response = {
            'messageVersion': '1.0',
            'response': function_response,
            'sessionAttributes': session_attributes,
            'promptSessionAttributes': prompt_session_attributes
        }
        
        return full_response 