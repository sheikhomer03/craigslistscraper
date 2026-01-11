import os
import agentql
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
import bs4
from dotenv import load_dotenv
import datetime
import openai
import json
import time
import gspread
from google.oauth2.service_account import Credentials
import schedule
import pytz
from dateutil import parser
import re
from urllib.parse import urljoin, urlparse
from collections import defaultdict

# --------------------------------------------------------------
# 1. SETUP: Load environment variables and configure APIs
# --------------------------------------------------------------
print("Loading environment variables...")
load_dotenv()

AGENTQL_API_KEY = os.getenv('AGENTQL_API_KEY')
PERPLEXITY_API_KEY = os.getenv('PERPLEXITY_API_KEY')
TARGET_URL = os.getenv('TARGET_URL')
GOOGLE_SHEET_ID = "1Fc0JO91CAvciNYi5LMMUO9K8J_7yzYlp1LUFyOs6PqA"
GOOGLE_SHEETS_CREDS_FILE = os.getenv('GOOGLE_SHEETS_CREDS_FILE', 'credentials.json')

# Set AGENTQL_API_KEY in environment if it exists
if AGENTQL_API_KEY:
    os.environ["AGENTQL_API_KEY"] = AGENTQL_API_KEY

if not all([AGENTQL_API_KEY, PERPLEXITY_API_KEY]):
    raise ValueError("One or more environment variables are missing. Please check your .env file.")

client = openai.OpenAI(
    api_key=PERPLEXITY_API_KEY,
    base_url="https://api.perplexity.ai"
)
print("Configuration complete. Using Perplexity API.")


# --------------------------------------------------------------
# 2. HTML PARSING CONFIGURATION
# --------------------------------------------------------------
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

# Regex helpers for post URL detection
HTML_END_RE = re.compile(r"\.html(\?.*)?$", re.IGNORECASE)
NUM_ID_RE = re.compile(r"/(\d+)(?:\.html)?(?:\?|$)")

# Weights for scoring post URLs
WEIGHTS = {
    "ends_with_html": 3.0,
    "contains_numeric_id": 1.5,
    "has_d_segment": 1.5,
    "inside_result_container": 2.0,
    "anchor_text_present": 0.8,
    "data_pid_present": 2.0,
    "absolute_host_matches": 1.0,
    "rel_nofollow": -0.5,
}

# --------------------------------------------------------------
# 3. AGENTQL QUERIES (for individual post pages)
# --------------------------------------------------------------
GET_POSTING_BODY_QUERY = """
{
    posting_body(element: "#postingbody")
}
"""

GET_EMAIL_QUERY = """
{
    reply_link(element: "a[href*='mailto']")
}
"""

# --------------------------------------------------------------
# 4. HTML PARSING FUNCTIONS
# --------------------------------------------------------------
def extract_post_urls_with_playwright(page, base_url):
    """
    Alternative method: Extract post URLs directly from Playwright page.
    This is more reliable for JavaScript-rendered content.

    Args:
        page: Playwright page object
        base_url: Base URL for the search

    Returns:
        List of tuples: (url, is_today, date_str, parsed_date)
    """
    print("\n🔍 Using Playwright direct extraction method...")
    results = []

    try:
        # Wait for page to fully load and content to appear
        print("  ⏳ Waiting for page content to load...")
        try:
            # Wait for any result items to appear
            page.wait_for_selector('li, .result, a[href*="/"]', timeout=10000)
        except:
            print("  ⚠️  Timeout waiting for selectors, continuing anyway...")
        
        # Additional wait for JavaScript rendering
        time.sleep(2)
        
        # Try multiple strategies to find post links
        all_links = []
        
        # Strategy 1: Links with .html extension
        try:
            html_links = page.locator('a[href*=".html"]').all()
            all_links.extend(html_links)
            print(f"  Strategy 1: Found {len(html_links)} links with .html")
        except:
            pass
        
        # Strategy 2: Links in result rows/list items
        try:
            result_links = page.locator('li a[href], .result a[href], [class*="result"] a[href]').all()
            all_links.extend(result_links)
            print(f"  Strategy 2: Found {len(result_links)} links in result items")
        except:
            pass
        
        # Strategy 3: Links with data-pid attribute (Craigslist specific)
        try:
            pid_links = page.locator('a[data-pid], [data-pid] a').all()
            all_links.extend(pid_links)
            print(f"  Strategy 3: Found {len(pid_links)} links with data-pid")
        except:
            pass
        
        # Strategy 4: Any link that looks like a post (has numeric ID in URL)
        try:
            numeric_links = page.locator('a[href*="/d/"], a[href*="/fbh/"], a[href*="/ofc/"], a[href*="/ret/"]').all()
            all_links.extend(numeric_links)
            print(f"  Strategy 4: Found {len(numeric_links)} links with post patterns")
        except:
            pass
        
        # Remove duplicates by href
        seen_hrefs = set()
        unique_links = []
        for link in all_links:
            try:
                href = link.get_attribute('href')
                if href and href not in seen_hrefs:
                    seen_hrefs.add(href)
                    unique_links.append(link)
            except:
                continue
        
        print(f"  ✅ Total unique links found: {len(unique_links)}")

        today = datetime.date.today()

        for idx, link in enumerate(unique_links, 1):
            try:
                href = link.get_attribute('href')
                if not href:
                    continue

                # Skip non-post links
                skip_patterns = ['/search/', 'javascript:', 'mailto:', '#', '/about/', '/help/', '/forums/', '/account/']
                if any(skip in href for skip in skip_patterns):
                    continue
                
                # Must look like a post URL (has numeric ID or .html)
                if not (re.search(r'/\d+', href) or '.html' in href or '/d/' in href):
                    continue

                # Make absolute URL
                if href.startswith('http'):
                    full_url = href
                else:
                    full_url = urljoin(base_url, href)

                # Validate it's a Craigslist post URL
                if 'craigslist.org' not in full_url:
                    continue

                # Try to find associated date element
                is_today = False
                date_str = "Unknown"
                parsed_date = None
                
                try:
                    # Try to find parent container
                    parent = link.locator('xpath=ancestor::li[1] | ancestor::div[contains(@class, "result")][1]').first
                    if parent.count() > 0:
                        # Look for date elements
                        date_elem = parent.locator('time, span[class*="date"], [class*="date"]').first
                        if date_elem.count() > 0:
                    date_text = date_elem.get_attribute('title') or date_elem.inner_text()
                            if date_text:
                                # Check if it's today
                    is_today = 'today' in date_text.lower() or today.strftime('%Y') in date_text
                                date_str = date_text[:20]  # Truncate long dates
                except:
                    pass

                # Add to results (include all for now, filter later)
                results.append((full_url, is_today, date_str, parsed_date))
                status = "TODAY" if is_today else "no date"
                print(f"  ✅ Item {idx}: {full_url[:60]}... ({status})")

            except Exception as e:
                print(f"  ❌ Error processing link {idx}: {e}")
                continue

    except Exception as e:
        print(f"❌ Playwright extraction error: {e}")
        import traceback
        traceback.print_exc()

    return results

def parse_craigslist_date(date_span):
    """
    Parses date from Craigslist date span element.
    
    Args:
        date_span: BeautifulSoup span element with class 'cl-date'
        
    Returns:
        Tuple of (is_today: bool, date_str: str, parsed_date: date)
    """
    try:
        today = datetime.date.today()
        
        # Get the title attribute which has full date
        date_title = date_span.get('title', '')
        display_date = date_span.get_text().strip()
        
        if not date_title:
            # Fallback to display text
            if display_date.lower() == "today":
                return True, today.strftime("%Y-%m-%d"), today
            
            try:
                parsed_date = parser.parse(display_date).date()
                if parsed_date.year == 1900:
                    parsed_date = parsed_date.replace(year=today.year)
                is_today = parsed_date == today
                return is_today, parsed_date.strftime("%Y-%m-%d"), parsed_date
            except:
                return False, display_date, None
        
        # Parse title: "Sun Oct 12 2025 17:27:56 GMT-0700 (Pacific Daylight Time)"
        date_part = date_title.split(' GMT')[0]
        parsed_date = parser.parse(date_part).date()
        
        is_today = parsed_date == today
        formatted_date = parsed_date.strftime("%Y-%m-%d")
        
        return is_today, formatted_date, parsed_date
        
    except Exception as e:
        print(f"Error parsing date: {e}")
        return False, display_date if display_date else "Unknown", None

def extract_post_urls_and_dates_from_html(html, base_url, debug_mode=False):
    """
    Extracts post URLs and their dates from Craigslist search results HTML.

    Args:
        html: HTML content of the search results page
        base_url: Base URL for resolving relative links
        debug_mode: If True, saves HTML to file for debugging

    Returns:
        List of tuples: (url, is_today, date_str, parsed_date)
    """
    try:
        soup = BeautifulSoup(html, 'lxml')  # Use lxml parser
    except bs4.FeatureNotFound:
        print("⚠️  lxml parser not found. Falling back to html.parser.")
        soup = BeautifulSoup(html, 'html.parser')  # Fallback to built-in parser

    results = []

    # Debug: Save HTML if requested
    if debug_mode:
        debug_file = f"debug_html_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
        with open(debug_file, 'w', encoding='utf-8') as f:
            f.write(html)
        print(f"🐛 Debug: HTML saved to {debug_file}")

    # Try multiple strategies to find result items
    print("\n🔍 Attempting to find result items...")

    # Strategy 1: Look for li elements with result-related classes
    result_items = soup.find_all('li', class_=re.compile(r'(result-row|cl-search-result|cl-static-search-result)', re.IGNORECASE))
    print(f"  Strategy 1 (li with result classes): {len(result_items)} items")

    # Strategy 2: Look for any li with data-pid attribute (common in Craigslist)
    if not result_items:
        result_items = soup.find_all('li', attrs={'data-pid': True})
        print(f"  Strategy 2 (li with data-pid): {len(result_items)} items")

    # Strategy 3: Look for divs with result classes
    if not result_items:
        result_items = soup.find_all('div', class_=re.compile(r'result', re.IGNORECASE))
        print(f"  Strategy 3 (div with result class): {len(result_items)} items")

    # Strategy 4: Look for any element with 'result' in class and containing an anchor
    if not result_items:
        result_items = soup.find_all(['li', 'div'], class_=re.compile(r'.*', re.IGNORECASE))
        result_items = [item for item in result_items if item.find('a', href=re.compile(r'\.html'))]
        print(f"  Strategy 4 (any element with .html link): {len(result_items)} items")

    # Strategy 5: Debug - show all li elements
    if not result_items:
        all_lis = soup.find_all('li')
        print(f"  Strategy 5 (DEBUG - all li elements): {len(all_lis)} items")
        if all_lis:
            print(f"  Sample li classes: {[li.get('class') for li in all_lis[:5]]}")
        result_items = all_lis

    print(f"\n✅ Total result items found: {len(result_items)}\n")

    for idx, item in enumerate(result_items, 1):
        try:
            # Find the post link - try multiple selectors
            link = None

            # Strategy A: Common link selectors
            link_elem = (
                item.find('a', class_=re.compile(r'(result-title|main|cl-app-anchor)', re.IGNORECASE)) or
                item.find('a', href=re.compile(r'\.html')) or
                item.find('a', {'data-pid': True}) or
                item.find('a')  # Fallback: any anchor
            )

            if link_elem and link_elem.get('href'):
                href = link_elem['href']
                # Skip non-post links (like gallery, map, etc.)
                if any(skip in href for skip in ['/search/', 'javascript:', 'mailto:', '#']):
                    continue
                link = urljoin(base_url, href)
                print(f"  📎 Item {idx}: Found link: {link[:80]}")
            else:
                print(f"  ⚠️  Item {idx}: No link found, skipping")
                continue

            # Find the date - try multiple selectors
            date_span = (
                item.find('time', attrs={'title': re.compile(r'\b\d{4}\b')}) or
                item.find('span', attrs={'title': re.compile(r'\b\d{4}\b')}) or
                item.find('time', class_=re.compile(r'date', re.IGNORECASE)) or
                item.find('span', class_=re.compile(r'date', re.IGNORECASE)) or
                item.find('time') or
                item.find('span', attrs={'title': True})
            )

            if link and date_span:
                is_today, date_str, parsed_date = parse_craigslist_date(date_span)
                print(f"     📅 Date: {date_span.get('title', date_span.text)[:50]} (today? {is_today})")
                if is_today:
                    results.append((link, is_today, date_str, parsed_date))
                    print(f"     ✅ Added to results")
            elif link:
                print(f"     ⚠️  No date found for this link")
                # Still try to add it with unknown date
                results.append((link, False, "Unknown", None))

        except Exception as e:
            print(f"  ❌ Item {idx}: Error parsing - {e}")
            continue

    return results

# --------------------------------------------------------------
# 5. UTILITY FUNCTIONS
# --------------------------------------------------------------
def is_valid_url(url: str) -> bool:
    """Validates if a string is a valid URL."""
    try:
        result = urlparse(url)
        # Check if URL has a scheme (http/https) and a netloc (domain)
        return all([result.scheme in ['http', 'https'], result.netloc])
    except Exception:
        return False

def extract_state_from_url(url: str) -> str:
    """Extracts state abbreviation from Craigslist URL."""
    city_to_state = {
        'newyork': 'NY', 'albany': 'NY', 'buffalo': 'NY', 'rochester': 'NY', 'syracuse': 'NY',
        'losangeles': 'CA', 'sfbay': 'CA', 'sandiego': 'CA', 'sacramento': 'CA', 'fresno': 'CA',
        'chicago': 'IL', 'peoria': 'IL', 'rockford': 'IL', 'springfieldil': 'IL',
        'houston': 'TX', 'dallas': 'TX', 'austin': 'TX', 'sanantonio': 'TX', 'elpaso': 'TX',
        'miami': 'FL', 'tampa': 'FL', 'orlando': 'FL', 'jacksonville': 'FL', 'tallahassee': 'FL',
        'philadelphia': 'PA', 'pittsburgh': 'PA', 'harrisburg': 'PA', 'erie': 'PA',
        'atlanta': 'GA', 'columbus': 'OH', 'cleveland': 'OH', 'cincinnati': 'OH',
        'detroit': 'MI', 'boston': 'MA', 'seattle': 'WA', 'portland': 'OR', 'denver': 'CO',
        'phoenix': 'AZ', 'lasvegas': 'NV', 'albuquerque': 'NM', 'saltlakecity': 'UT',
        # Add more as needed
    }
    
    try:
        if 'craigslist.org' in url:
            city_part = url.split('//')[1].split('.')[0]
            return city_to_state.get(city_part, 'Unknown')
        return 'Unknown'
    except Exception as e:
        print(f"Error extracting state: {e}")
        return 'Unknown'

def extract_location_from_url(url: str) -> str:
    """Extracts location name from Craigslist URL."""
    city_names = {
        'newyork': 'New York', 'losangeles': 'Los Angeles', 'chicago': 'Chicago',
        'houston': 'Houston', 'miami': 'Miami', 'dallas': 'Dallas', 'austin': 'Austin',
        'seattle': 'Seattle', 'boston': 'Boston', 'atlanta': 'Atlanta', 'portland': 'Portland',
        'sfbay': 'San Francisco Bay Area', 'sandiego': 'San Diego',
    }
    
    try:
        if 'craigslist.org' in url:
            city_part = url.split('//')[1].split('.')[0]
            return city_names.get(city_part, city_part.replace('-', ' ').title())
        return 'Unknown'
    except:
        return 'Unknown'

def extract_contact_info_from_reply(page, posting_url=None) -> dict:
    """
    Clicks the Reply button and extracts email, phone number, and contact name.
    Returns dict with 'email', 'phone', and 'contact_name' keys.
    
    Args:
        page: Playwright page object
        posting_url: URL of the posting (to exclude post ID from phone extraction)
    """
    result = {'email': None, 'phone': None, 'contact_name': None}
    
    # Extract post ID from URL to exclude it from phone extraction
    post_id = None
    if posting_url:
        post_id_match = re.search(r'/(\d{10})\.html', posting_url)
        if post_id_match:
            post_id = post_id_match.group(1)
    
    try:
        # Find and click the Reply button - try multiple selectors
        reply_button = None
        reply_selectors = [
            'a:has-text("reply")',
            'button:has-text("reply")',
            '.reply',
            '[class*="reply"]',
            'a[href*="reply"]',
            'button.reply-button',
            'a.reply-button'
        ]
        
        for selector in reply_selectors:
            try:
                locator = page.locator(selector).first
                if locator.count() > 0:
                    reply_button = locator
                    break
            except:
                continue
        
        if reply_button and reply_button.count() > 0:
            print("  🔘 Clicking Reply button...")
            try:
                reply_button.scroll_into_view_if_needed()
                time.sleep(0.5)
                reply_button.click()
                print("  ⏳ Waiting for reply menu to load...")
                
                # Wait for reply menu to appear - try multiple strategies
                reply_menu_loaded = False
                max_wait_time = 10  # Maximum 10 seconds
                wait_interval = 0.5
                waited_time = 0
                
                while waited_time < max_wait_time and not reply_menu_loaded:
                    try:
                        # Check if reply menu is visible by looking for email or reply options
                        reply_menu_selectors = [
                            'text=@job.craigslist.org',
                            '.reply-options',
                            '[class*="reply"]',
                            'text=reply using default mail app',
                            'text=webmail links'
                        ]
                        
                        for selector in reply_menu_selectors:
                            try:
                                element = page.locator(selector).first
                                if element.count() > 0 and element.is_visible():
                                    reply_menu_loaded = True
                                    print(f"  ✅ Reply menu loaded (found: {selector[:30]}...)")
                                    break
                            except:
                                continue
                        
                        if reply_menu_loaded:
                            break
                            
                        # Also check page content for email pattern
                        page_content_check = page.content()
                        if re.search(r'[a-f0-9]{32}@job\.craigslist\.org', page_content_check):
                            reply_menu_loaded = True
                            print("  ✅ Reply menu loaded (email pattern detected)")
                            break
                            
                    except:
                        pass
                    
                    time.sleep(wait_interval)
                    waited_time += wait_interval
                
                if not reply_menu_loaded:
                    print("  ⚠️  Reply menu may not have fully loaded, continuing anyway...")
                
                # Additional wait to ensure content is fully rendered
                time.sleep(1.5)
                
                # PRIORITY: Extract email directly from reply-email-address element's href attribute
                # This is the most reliable method - email is in mailto: href
                print("  📧 Extracting email from reply-email-address element...")
                try:
                    # Look for the div with class "reply-email-address" and get the <a> tag inside it
                    email_address_div = page.locator('.reply-email-address').first
                    if email_address_div.count() > 0:
                        # Wait a bit for it to be fully loaded
                        time.sleep(0.5)
                        
                        # Get the <a> tag inside the div
                        email_link = email_address_div.locator('a[href^="mailto:"]').first
                        if email_link.count() > 0:
                            # Extract the href attribute
                            mailto_href = email_link.get_attribute('href')
                            if mailto_href:
                                # Extract email from mailto: link (format: mailto:email@domain?subject=...)
                                email_match = re.search(r'mailto:([a-f0-9]+@job\.craigslist\.org)', mailto_href)
                                if email_match:
                                    result['email'] = email_match.group(1)
                                    print(f"  ✅✅✅✅✅ EMAIL FOUND FROM REPLY-EMAIL-ADDRESS HREF: {result['email']}")
                                    # Email found! Will skip other methods since result['email'] is set
                                else:
                                    print(f"  ⚠️  Found mailto link but couldn't extract email: {mailto_href[:50]}...")
                            else:
                                print("  ⚠️  No href attribute found on email link")
                        else:
                            print("  ⚠️  No <a> tag with mailto: found in reply-email-address")
                    else:
                        print("  ⚠️  reply-email-address div not found yet, will try after clicking email dropdown")
                except Exception as e:
                    print(f"  ⚠️  Error extracting from reply-email-address: {e}")
                
                # If email not found directly, try clicking the email dropdown
                if not result.get('email'):
                    # Click on the "email" dropdown option to expand it and show full email
                    print("  📧 Clicking email dropdown option...")
                try:
                    # Try multiple selectors for the email dropdown
                    email_dropdown_selectors = [
                        'text=email',
                        '[class*="email"]',
                        '.email-option',
                        'button:has-text("email")',
                        'a:has-text("email")',
                        '[aria-label*="email" i]'
                    ]
                    
                    email_dropdown_clicked = False
                    for selector in email_dropdown_selectors:
                        try:
                            email_option = page.locator(selector).first
                            if email_option.count() > 0 and email_option.is_visible():
                                email_option.click()
                                time.sleep(1)  # Wait for dropdown to expand
                                email_dropdown_clicked = True
                                print("  ✅ Email dropdown clicked")
                                break
                        except:
                            continue
                    
                    if not email_dropdown_clicked:
                        print("  ⚠️  Could not find email dropdown button, but email should still be in HTML...")
                        # Even if dropdown button not found, the email might already be visible in the reply menu
                        # Try to find the email element directly
                        try:
                            # Look for any element containing @job.craigslist.org
                            email_elem = page.locator('text=/@job\\.craigslist\\.org/').first
                            if email_elem.count() > 0:
                                # Try to get the full email from the element using JavaScript
                                # The element might have the full email in textContent even if display is truncated
                                try:
                                    full_email_js = email_elem.evaluate("""
                                        (el) => {
                                            // Get textContent (has full email, not truncated like innerText)
                                            const text = el.textContent || '';
                                            const match = text.match(/([a-f0-9]+@job\\.craigslist\\.org)/);
                                            if (match) return match[1];
                                            
                                            // Check parent's textContent
                                            if (el.parentElement) {
                                                const parentText = el.parentElement.textContent || '';
                                                const parentMatch = parentText.match(/([a-f0-9]+@job\\.craigslist\\.org)/);
                                                if (parentMatch) return parentMatch[1];
                                            }
                                            
                                            // Check innerHTML
                                            const html = el.innerHTML || '';
                                            const htmlMatch = html.match(/([a-f0-9]+@job\\.craigslist\\.org)/);
                                            if (htmlMatch) return htmlMatch[1];
                                            
                                            return null;
                                        }
                                    """)
                                    if full_email_js:
                                        result['email'] = full_email_js
                                        print(f"  ✅✅✅✅ FOUND EMAIL FROM ELEMENT (JS): {result['email']}")
                                        # Email found, will exit the extraction loop
                                except:
                                    pass
                                
                                # Get the parent container's HTML (has full email)
                                parent = email_elem.locator('xpath=ancestor::*[contains(@class, "reply") or contains(@class, "email")][1]').first
                                if parent.count() > 0:
                                    parent_html = parent.inner_html()
                                    # Try flexible patterns
                                    email_patterns = [
                                        r'([a-f0-9]{32}@job\.craigslist\.org)',
                                        r'([a-f0-9]{20,40}@job\.craigslist\.org)',
                                        r'([a-f0-9]+@job\.craigslist\.org)',
                                    ]
                                    for pattern in email_patterns:
                                        email_match = re.search(pattern, parent_html)
                                        if email_match:
                                            result['email'] = email_match.group(1)
                                            print(f"  ✅✅✅✅ FOUND EMAIL WITHOUT CLICKING DROPDOWN: {result['email']}")
                                            break
                        except:
                            pass
                    else:
                        # Wait for email to be fully visible in dropdown
                        print("  ⏳ Waiting for email to appear in dropdown...")
                        email_visible = False
                        for wait_attempt in range(20):  # Try up to 5 times
                            time.sleep(1)
                            try:
                                # Check if email is visible in the page
                                email_elem = page.locator('text=/[a-f0-9]{32}@job\\.craigslist\\.org/').first
                                if email_elem.count() > 0 and email_elem.is_visible():
                                    email_visible = True
                                    print(f"  ✅ Email is now visible in dropdown (attempt {wait_attempt + 1})")
                                    break
                                
                                # Also check page content
                                page_content_check = page.content()
                                if re.search(r'[a-f0-9]{32}@job\.craigslist\.org', page_content_check):
                                    email_visible = True
                                    print(f"  ✅ Email found in page content (attempt {wait_attempt + 1})")
                                    break
                            except:
                                pass
                        
                        if not email_visible:
                            print("  ⚠️  Email not visible yet, but continuing extraction...")
                        time.sleep(1)  # Final wait
                        
                except Exception as e:
                    print(f"  ⚠️  Error clicking email dropdown: {e}, continuing anyway...")
                
                print("  ✅ Extracting contact info from reply menu...")
                
            except Exception as e:
                print(f"  ⚠️  Error clicking reply button: {e}, trying alternative...")
                try:
                    reply_button.click(force=True)
                    print("  ⏳ Waiting for reply menu (alternative method)...")
                    time.sleep(5)  # Longer wait for forced click
                    print("  ✅ Reply button clicked (forced), extracting contact info...")
                except:
                    print("  ❌ Could not click reply button")
                    return result
            
            # PRIORITY METHOD 0: Extract directly from reply-email-address element's href (MOST DIRECT)
            # Based on DOM structure: div.reply-email-address > a[href^="mailto:email@job.craigslist.org"]
            if not result.get('email'):
                print("  📧 METHOD 0: Extracting email directly from reply-email-address element...")
                try:
                    # Wait a moment for the element to be fully rendered
                    time.sleep(0.5)
                    
                    # Look for the div with class "reply-email-address"
                    email_address_div = page.locator('.reply-email-address').first
                    if email_address_div.count() > 0:
                        print("  ✅ Found reply-email-address div")
                        
                        # Get the <a> tag with mailto: href inside the div
                        email_link = email_address_div.locator('a[href^="mailto:"]').first
                        if email_link.count() > 0:
                            print("  ✅ Found mailto link")
                            
                            # Extract the href attribute
                            mailto_href = email_link.get_attribute('href')
                            if mailto_href:
                                print(f"  📝 Mailto href: {mailto_href[:80]}...")
                                
                                # Extract email from mailto: link (format: mailto:email@domain?subject=...)
                                email_match = re.search(r'mailto:([a-f0-9]+@job\.craigslist\.org)', mailto_href)
                                if email_match:
                                    result['email'] = email_match.group(1)
                                    print(f"  ✅✅✅✅✅✅ EMAIL FOUND FROM REPLY-EMAIL-ADDRESS HREF: {result['email']}")
                                else:
                                    print(f"  ⚠️  Could not extract email from mailto href")
                            else:
                                print("  ⚠️  No href attribute found on email link")
                        else:
                            print("  ⚠️  No <a> tag with mailto: found in reply-email-address")
                    else:
                        print("  ⚠️  reply-email-address div not found")
                except Exception as e:
                    print(f"  ⚠️  Error extracting from reply-email-address: {e}")
                    import traceback
                    traceback.print_exc()
            
            # PRIORITY METHOD 1: Click COPY button and read from clipboard (FALLBACK)
            if not result.get('email'):
                print("  📋 METHOD 1: Extracting email via COPY button (clipboard)...")
            try:
                # Wait a moment for dropdown to be fully rendered
                time.sleep(1.5)
                
                # Find and click the copy button
                copy_button_selectors = [
                    'button:has-text("copy")',
                    'button:has-text("Copy")',
                    '[class*="copy"]',
                    'button[aria-label*="copy" i]',
                    '[title*="copy" i]',
                    'button:has([class*="copy"])',
                    '[data-clipboard-text]',
                    'button[onclick*="copy"]'
                ]
                
                copy_button = None
                for selector in copy_button_selectors:
                    try:
                        copy_btn = page.locator(selector).first
                        if copy_btn.count() > 0:
                            # Check if visible
                            try:
                                if copy_btn.is_visible():
                                    copy_button = copy_btn
                                    print(f"  ✅ Found copy button: {selector[:40]}")
                                    break
                            except:
                                # Try anyway if visibility check fails
                                copy_button = copy_btn
                                print(f"  ✅ Found copy button (visibility check skipped): {selector[:40]}")
                                break
                    except:
                        continue
                
                if copy_button:
                    print("  🔘 Clicking COPY button to copy email to clipboard...")
                    try:
                        copy_button.scroll_into_view_if_needed()
                        time.sleep(0.3)
                        copy_button.click()
                        time.sleep(1)  # Wait for clipboard to be updated
                        
                        # Read from clipboard using JavaScript
                        clipboard_text = page.evaluate("""
                            async () => {
                                try {
                                    const text = await navigator.clipboard.readText();
                                    return text;
                                } catch (e) {
                                    // Fallback: try synchronous method if available
                                    try {
                                        return window.clipboardData?.getData('text') || null;
                                    } catch (e2) {
                                        return null;
                                    }
                                }
                            }
                        """)
                        
                        if clipboard_text:
                            print(f"  📋 Clipboard content: {clipboard_text[:50]}...")
                            # Check if clipboard contains the email
                            email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', clipboard_text)
                            if email_match:
                                result['email'] = email_match.group(1)
                                print(f"  ✅✅✅✅ EMAIL EXTRACTED FROM CLIPBOARD: {result['email']}")
                            else:
                                print(f"  ⚠️  Clipboard doesn't contain email pattern")
                        else:
                            print("  ⚠️  Clipboard is empty or couldn't be read")
                            # Fallback: Try to get email from copy button's data attributes or nearby elements
                            try:
                                # Check data-clipboard-text or similar attributes
                                data_attrs = ['data-clipboard-text', 'data-email', 'data-copy', 'data-text', 'data-value']
                                for attr in data_attrs:
                                    try:
                                        attr_value = copy_button.get_attribute(attr)
                                        if attr_value and '@job.craigslist.org' in attr_value:
                                            email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', attr_value)
                                            if email_match:
                                                result['email'] = email_match.group(1)
                                                print(f"  ✅✅✅ EMAIL FROM COPY BUTTON DATA ATTRIBUTE ({attr}): {result['email']}")
                                                break
                                    except:
                                        continue
                                
                                # If still not found, get email from parent/sibling elements
                                if not result['email']:
                                    try:
                                        parent = copy_button.locator('xpath=ancestor::*[contains(@class, "reply") or contains(@class, "email")][1]').first
                                        if parent.count() > 0:
                                            parent_html = parent.inner_html()
                                            email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', parent_html)
                                            if email_match:
                                                result['email'] = email_match.group(1)
                                                print(f"  ✅✅✅ EMAIL FROM COPY BUTTON PARENT: {result['email']}")
                                    except:
                                        pass
                            except:
                                pass
                    except Exception as e:
                        print(f"  ⚠️  Error clicking copy button: {e}")
                else:
                    print("  ⚠️  Copy button not found, trying other methods...")
            except Exception as e:
                print(f"  ⚠️  Error in copy button method: {e}")
            
            # If email found via clipboard, skip other methods
            if result['email']:
                print("  ✅ Email successfully extracted via COPY button method!")
            else:
                # Get page content after clicking reply and waiting - refresh it
                print("  🔄 Refreshing page content after dropdown expansion...")
                time.sleep(1)  # Small wait to ensure dropdown is fully rendered
                page_content = page.content()
                
                # Debug: Check if email is in page content
                email_in_content = re.search(r'[a-f0-9]{32}@job\.craigslist\.org', page_content)
                if email_in_content:
                    print(f"  ✅ Email found in page content: {email_in_content.group(1)[:20]}...")
                else:
                    print("  ⚠️  Email pattern not found in initial page content")
                
                # Retry extraction if email not found (menu might still be loading)
                if not email_in_content:
                    print("  ⏳ Email not found, waiting a bit more and retrying...")
                    time.sleep(3)  # Longer wait
                    page_content = page.content()  # Refresh content
                    email_in_content = re.search(r'[a-f0-9]{32}@job\.craigslist\.org', page_content)
                    if email_in_content:
                        print(f"  ✅ Email found after retry: {email_in_content.group(1)[:20]}...")
                
                # Extract Craigslist obfuscated email (format: hash@job.craigslist.org)
                # Try multiple times with retries
                email_retry_count = 0
                max_email_retries = 3
            
            while email_retry_count < max_email_retries and not result['email']:
                if email_retry_count > 0:
                    print(f"  ⏳ Email retry {email_retry_count}: Waiting and checking again...")
                    time.sleep(2)
                    page_content = page.content()  # Refresh content
                
                # Extract contact name from dropdown (format: "contact name: Alessandro")
                try:
                    # Look for contact name in the reply dropdown
                    contact_name_selectors = [
                        'text=/contact name:/i',
                        'text=/contact:/i',
                        '[class*="contact-name"]',
                        '[class*="contact"]'
                    ]
                    
                    for selector in contact_name_selectors:
                        try:
                            contact_elem = page.locator(selector).first
                            if contact_elem.count() > 0:
                                contact_text = contact_elem.inner_text()
                                # Extract name after "contact name:" or "contact:"
                                name_match = re.search(r'contact\s*name?\s*:?\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)', contact_text, re.IGNORECASE)
                                if name_match:
                                    result['contact_name'] = name_match.group(1).strip()
                                    print(f"  ✅ Found contact name: {result['contact_name']}")
                                    break
                        except:
                            continue
                    
                    # Also try getting text from reply section and parsing
                    if not result['contact_name']:
                        try:
                            reply_section_text = page.locator('[class*="reply"], .reply-options').first.inner_text()
                            name_match = re.search(r'contact\s*name?\s*:?\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)', reply_section_text, re.IGNORECASE)
                            if name_match:
                                result['contact_name'] = name_match.group(1).strip()
                                print(f"  ✅ Found contact name: {result['contact_name']}")
                        except:
                            pass
                except Exception as e:
                    print(f"  ⚠️  Error extracting contact name: {e}")
                
                # PRIORITY: Get email from HTML SOURCE (not visible text - email is truncated in display)
                try:
                    print("  🔍 Extracting email from HTML source (email may be truncated in visible text)...")
                    
                    # CRITICAL: Get HTML source, not just visible text (email is full in HTML)
                    try:
                        reply_section = page.locator('[class*="reply"], .reply-options, [id*="reply"]').first
                        if reply_section.count() > 0:
                            # Get HTML source FIRST (full email is here, not truncated)
                            reply_html = reply_section.inner_html()
                            print(f"  📝 Reply section HTML length: {len(reply_html)} chars")
                            
                            # Search for FULL email pattern in HTML source (try both exact 32 chars and flexible)
                            email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', reply_html)
                            if not email_match:
                                # Try flexible pattern (20-40 hex chars) in case length varies
                                email_match = re.search(r'([a-f0-9]{20,40}@job\.craigslist\.org)', reply_html)
                            
                            if email_match:
                                result['email'] = email_match.group(1)
                                print(f"  ✅✅✅✅ FOUND EMAIL FROM HTML SOURCE: {result['email']}")
                                break
                            else:
                                # Debug: Check if @job.craigslist.org is in HTML at all
                                if '@job.craigslist.org' in reply_html:
                                    print(f"  🐛 DEBUG: Found '@job.craigslist.org' in HTML but pattern didn't match")
                                    # Try to find what's around it
                                    idx = reply_html.find('@job.craigslist.org')
                                    snippet = reply_html[max(0, idx-50):idx+50]
                                    print(f"  🐛 DEBUG snippet: ...{snippet}...")
                                else:
                                    print(f"  🐛 DEBUG: '@job.craigslist.org' not found in reply HTML at all")
                            
                            # Also check all attributes in the HTML
                            # Look for email in data attributes, title, etc.
                            for attr_pattern in [r'data-email="([^"]*)"', r'data-mailto="([^"]*)"', r'title="([^"]*@job\.craigslist\.org[^"]*)"', r'href="mailto:([^"]*)"']:
                                attr_match = re.search(attr_pattern, reply_html)
                                if attr_match:
                                    potential_email = attr_match.group(1)
                                    email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', potential_email)
                                    if email_match:
                                        result['email'] = email_match.group(1)
                                        print(f"  ✅✅✅ FOUND EMAIL FROM HTML ATTRIBUTE: {result['email']}")
                                        break
                            if result['email']:
                                break
                            
                            # Fallback: try visible text (but it's truncated)
                            reply_full_text = reply_section.inner_text()
                            print(f"  📝 Reply section text length: {len(reply_full_text)} chars (may be truncated)")
                            
                            # Even in truncated text, we might find the pattern
                            email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', reply_full_text)
                            if email_match:
                                result['email'] = email_match.group(1)
                                print(f"  ✅ Found email from reply section text: {result['email']}")
                                break
                    except Exception as e:
                        print(f"  ⚠️  Error getting reply section: {e}")
                    
                    # Try to find email elements directly
                    email_elements = []
                    email_selectors = [
                        'text=/[a-f0-9]{32}@job\\.craigslist\\.org/',
                        'text=/[a-f0-9]+@job\\.craigslist\\.org/',
                        'text=@job.craigslist.org'
                    ]
                    
                    for selector in email_selectors:
                        try:
                            found = page.locator(selector).all()
                            if found:
                                email_elements.extend(found)
                                print(f"  ✅ Found {len(found)} element(s) with: {selector[:40]}")
                        except:
                            continue
                    
                    if email_elements:
                        for email_elem in email_elements[:3]:  # Check first 3
                            try:
                                # Get text from the element
                                email_text = email_elem.inner_text()
                                print(f"  📝 Element text: {email_text[:50]}...")
                                
                                # Search for full email in the text
                                email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', email_text)
                                if email_match:
                                    result['email'] = email_match.group(1)
                                    print(f"  ✅ Found email from element text: {result['email']}")
                                    break
                                
                                # Try getting from parent container
                                try:
                                    parent = email_elem.locator('xpath=ancestor::*[1]').first
                                    if parent.count() > 0:
                                        parent_text = parent.inner_text()
                                        parent_html = parent.inner_html()
                                        
                                        # Check both text and HTML
                                        for text_source in [parent_text, parent_html]:
                                            email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', text_source)
                                            if email_match:
                                                result['email'] = email_match.group(1)
                                                print(f"  ✅ Found email from parent: {result['email']}")
                                                break
                                        if result['email']:
                                            break
                                except:
                                    pass
                                
                                # Try to get from href if it's a link
                                try:
                                    href = email_elem.get_attribute('href')
                                    if href and '@job.craigslist.org' in href:
                                        email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', href)
                                        if email_match:
                                            result['email'] = email_match.group(1)
                                            print(f"  ✅ Found email from href: {result['email']}")
                                            break
                                except:
                                    pass
                                    
                            except Exception as e:
                                print(f"  ⚠️  Error processing email element: {e}")
                                continue
                        
                        if result['email']:
                            break
                except Exception as e:
                    print(f"  ⚠️  Error in visible text extraction: {e}")
                
                # Try finding email in copy button or nearby elements if not found yet
                if not result['email']:
                    try:
                        copy_button = page.locator('button:has-text("copy"), [class*="copy"]').first
                        if copy_button.count() > 0:
                            # Get text from parent or sibling elements
                            try:
                                parent = copy_button.locator('xpath=ancestor::*[contains(@class, "reply") or contains(@class, "email")][1]').first
                                if parent.count() > 0:
                                    parent_text = parent.inner_text()
                                    parent_html = parent.inner_html()
                                    # Check both text and HTML
                                    for text_source in [parent_text, parent_html]:
                                        email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', text_source)
                                        if email_match:
                                            result['email'] = email_match.group(1)
                                            print(f"  ✅ Found email near copy button: {result['email']}")
                                            break
                            except:
                                pass
                    except:
                        pass
                
                # Look for the email in the page content (get full email, not truncated)
                # The full email is usually in HTML attributes or data attributes, not just visible text
                craigslist_email_pattern = r'([a-f0-9]{32}@job\.craigslist\.org)'
                
                # First, try JavaScript evaluation to get email from DOM (most reliable)
                # This gets the FULL email from HTML, not truncated visible text
                try:
                    print("  🔍 Using JavaScript to extract FULL email from DOM HTML source...")
                    email_from_js = page.evaluate("""
                        () => {
                            // Look for email in all possible places in the DOM
                            const emailPattern = /([a-f0-9]{32}@job\\.craigslist\\.org)/;
                            
                            // PRIORITY 1: Check reply section innerHTML/outerHTML (full email is here, not truncated)
                            const replyElements = document.querySelectorAll('[class*="reply"], [id*="reply"], .reply-options, .contact-info, [class*="email"]');
                            for (let elem of replyElements) {
                                // Check innerHTML FIRST (has full email, not truncated display)
                                if (elem.innerHTML) {
                                    const match = elem.innerHTML.match(emailPattern);
                                    if (match) return match[1];
                                }
                                
                                // Check outerHTML (includes element itself)
                                if (elem.outerHTML) {
                                    const match = elem.outerHTML.match(emailPattern);
                                    if (match) return match[1];
                                }
                                
                                // Check all attributes (data-email, href, title, data-value, etc.)
                                for (let attr of elem.attributes) {
                                    if (attr.value && attr.value.match(emailPattern)) {
                                        return attr.value.match(emailPattern)[1];
                                    }
                                }
                                
                                // Check all child elements and their HTML/attributes
                                const allChildren = elem.querySelectorAll('*');
                                for (let child of allChildren) {
                                    // Check child innerHTML
                                    if (child.innerHTML && child.innerHTML.match(emailPattern)) {
                                        return child.innerHTML.match(emailPattern)[1];
                                    }
                                    
                                    // Check child attributes
                                    for (let attr of child.attributes) {
                                        if (attr.value && attr.value.match(emailPattern)) {
                                            return attr.value.match(emailPattern)[1];
                                        }
                                    }
                                }
                                
                                // Check links
                                const links = elem.querySelectorAll('a[href*="@job.craigslist.org"], a[href*="mailto"]');
                                for (let link of links) {
                                    if (link.href && link.href.match(emailPattern)) {
                                        return link.href.match(emailPattern)[1];
                                    }
                                }
                            }
                            
                            // PRIORITY 2: Check entire page source as fallback
                            const pageSource = document.documentElement.outerHTML;
                            let match = pageSource.match(emailPattern);
                            if (match) return match[1];
                            
                            // Try flexible pattern (20-40 hex chars) - email might not be exactly 32
                            const flexiblePattern = /([a-f0-9]{20,40}@job\\.craigslist\\.org)/;
                            match = pageSource.match(flexiblePattern);
                            if (match) return match[1];
                            
                            // Try any length hex pattern as last resort
                            const anyPattern = /([a-f0-9]+@job\\.craigslist\\.org)/;
                            match = pageSource.match(anyPattern);
                            if (match) return match[1];
                            
                            return null;
                        }
                    """)
                    
                    if email_from_js:
                        result['email'] = email_from_js
                        print(f"  ✅ Found email via JavaScript evaluation: {result['email'][:20]}...")
                        break
                except Exception as e:
                    print(f"  ⚠️  JavaScript evaluation error: {e}")
                
                # CRITICAL: Get the full HTML source of the reply section (email is FULL in HTML, not truncated)
                try:
                    print("  🔍 Extracting email from reply section HTML SOURCE (full email, not truncated)...")
                    reply_section_html = ""
                    reply_html_selectors = [
                        '[class*="reply"]',
                        '.reply-options',
                        '[id*="reply"]',
                        '.contact-info',
                        '[class*="email"]'
                    ]
                    for selector in reply_html_selectors:
                        try:
                            reply_elem = page.locator(selector).first
                            if reply_elem.count() > 0:
                                # Get innerHTML (full HTML source with complete email)
                                reply_section_html = reply_elem.inner_html()
                                print(f"  📝 Reply HTML length: {len(reply_section_html)} chars")
                                
                                if reply_section_html and len(reply_section_html) > 50:
                                    # Search in HTML source (has FULL email, not truncated like visible text)
                                    # Try multiple patterns - email might not be exactly 32 chars
                                    email_patterns = [
                                        r'([a-f0-9]{32}@job\.craigslist\.org)',  # Exact 32 chars
                                        r'([a-f0-9]{20,40}@job\.craigslist\.org)',  # Flexible 20-40
                                        r'([a-f0-9]+@job\.craigslist\.org)',  # Any length hex
                                    ]
                                    
                                    for pattern in email_patterns:
                                        email_matches = re.findall(pattern, reply_section_html)
                                        if email_matches:
                                            result['email'] = email_matches[0]
                                            print(f"  ✅✅✅✅ FOUND EMAIL FROM HTML SOURCE: {result['email']}")
                                            break
                                    
                                    if result['email']:
                                        break
                                    
                                    # Debug: If @job.craigslist.org exists but pattern didn't match
                                    if '@job.craigslist.org' in reply_section_html:
                                        print(f"  🐛 DEBUG: '@job.craigslist.org' found in HTML but pattern didn't match")
                                        # Try very flexible pattern
                                        flexible_match = re.search(r'([a-f0-9]+@job\.craigslist\.org)', reply_section_html)
                                        if flexible_match:
                                            result['email'] = flexible_match.group(1)
                                            print(f"  ✅✅✅✅ FOUND WITH FLEXIBLE PATTERN: {result['email']}")
                                            break
                                    
                                    # Also check outerHTML with flexible patterns
                                    try:
                                        reply_outer_html = reply_elem.evaluate('el => el.outerHTML')
                                        for pattern in email_patterns:
                                            email_matches = re.findall(pattern, reply_outer_html)
                                            if email_matches:
                                                result['email'] = email_matches[0]
                                                print(f"  ✅✅✅✅ FOUND EMAIL FROM OUTER HTML: {result['email']}")
                                                break
                                        if result['email']:
                                            break
                                    except:
                                        pass
                        except Exception as e:
                            print(f"  ⚠️  Error with selector {selector}: {e}")
                            continue
                    
                    if result['email']:
                        break
                except Exception as e:
                    print(f"  ⚠️  Error getting HTML source: {e}")
                    pass
                
                # Search in full page content (HTML source - has full email, not truncated)
                # This is important because visible text shows truncated email but HTML has full one
                # Try multiple patterns - email might not be exactly 32 chars
                email_patterns = [
                    r'([a-f0-9]{32}@job\.craigslist\.org)',  # Exact 32
                    r'([a-f0-9]{20,40}@job\.craigslist\.org)',  # Flexible 20-40
                    r'([a-f0-9]+@job\.craigslist\.org)',  # Any length
                ]
                
                email_found = False
                for pattern in email_patterns:
                    email_matches = re.findall(pattern, page_content)
                    if email_matches:
                        result['email'] = email_matches[0]
                        print(f"  ✅✅✅✅ FOUND EMAIL FROM PAGE CONTENT: {result['email']}")
                        email_found = True
                        break
                
                if email_found:
                    break
                else:
                    print(f"  ⚠️  Email pattern not found in page content (length: {len(page_content)} chars)")
                    # Debug: Check if @job.craigslist.org exists at all
                    if '@job.craigslist.org' in page_content:
                        print(f"  🐛 DEBUG: '@job.craigslist.org' found in page but pattern didn't match")
                        # Try very flexible pattern
                        flexible_match = re.search(r'([a-f0-9]+@job\.craigslist\.org)', page_content)
                        if flexible_match:
                            result['email'] = flexible_match.group(1)
                            print(f"  ✅✅✅✅ FOUND WITH FLEXIBLE PATTERN IN PAGE: {result['email']}")
                            break
                
                # Also try to get email from data attributes or href attributes
                try:
                    # Look for email in mailto links or data attributes
                    email_link_elements = page.locator('a[href*="@job.craigslist.org"], [data-email*="@job.craigslist.org"], [data-mailto*="@job.craigslist.org"]').all()
                    for elem in email_link_elements[:1]:
                        try:
                            href = elem.get_attribute('href')
                            if href and '@job.craigslist.org' in href:
                                email_match = re.search(craigslist_email_pattern, href)
                                if email_match:
                                    result['email'] = email_match.group(1)
                                    print(f"  ✅ Found email from href attribute: {result['email'][:20]}...")
                                    break
                            
                            # Try data attributes
                            data_email = elem.get_attribute('data-email') or elem.get_attribute('data-mailto')
                            if data_email:
                                email_match = re.search(craigslist_email_pattern, data_email)
                                if email_match:
                                    result['email'] = email_match.group(1)
                                    print(f"  ✅ Found email from data attribute: {result['email'][:20]}...")
                                    break
                        except:
                            continue
                    
                    if result['email']:
                        break
                except:
                    pass
                
                # Also try to find email by getting HTML source and checking all attributes
                try:
                    # Get HTML source of reply section (not just visible text)
                    reply_section = page.locator('.reply-options, [class*="reply"], .contact-info').first
                    if reply_section.count() > 0:
                        # Get inner HTML (source code) not just text
                        reply_html = reply_section.inner_html()
                        if reply_html:
                            # Search in HTML source for full email
                            email_in_html = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', reply_html)
                            if email_in_html:
                                result['email'] = email_in_html.group(1)
                                print(f"  ✅ Found email from reply section HTML source: {result['email'][:20]}...")
                                break
                        
                        # Also check all child elements for attributes
                        reply_children = reply_section.locator('*').all()
                        for child in reply_children[:30]:  # Check first 30 children
                            try:
                                # Check multiple attributes
                                for attr in ['href', 'data-email', 'data-mailto', 'data-cl-email', 'title', 'data-value', 'data-href']:
                                    try:
                                        attr_val = child.get_attribute(attr)
                                        if attr_val and '@job.craigslist.org' in attr_val:
                                            email_match = re.search(craigslist_email_pattern, attr_val)
                                            if email_match:
                                                result['email'] = email_match.group(1)
                                                print(f"  ✅ Found email from {attr} attribute: {result['email'][:20]}...")
                                                break
                                    except:
                                        continue
                                if result['email']:
                                    break
                            except:
                                continue
                        
                        if result['email']:
                            break
                except Exception as e:
                    print(f"  ⚠️  Error in HTML source extraction: {e}")
                    pass
                
                email_retry_count += 1
            
            # Final summary and last resort extraction
            if result['email']:
                print(f"  ✅✅✅ EMAIL EXTRACTION SUCCESSFUL: {result['email']}")
            else:
                print("  ❌❌❌ EMAIL EXTRACTION FAILED - Trying last resort methods...")
                
                # Last resort 1: Find element showing truncated email and get full from its HTML/data
                try:
                    print("  🔄 Last resort 1: Finding truncated email element and getting full value...")
                    # Find any element containing the partial email pattern
                    partial_email_elems = page.locator('text=/[a-f0-9]{5,}@job/i, text=/@job\\.craigslist/i').all()
                    for elem in partial_email_elems[:5]:
                        try:
                            # Get all possible sources from this element
                            elem_html = elem.inner_html()
                            elem_outer = elem.evaluate('el => el.outerHTML')
                            parent = elem.locator('xpath=ancestor::*[1]').first
                            parent_html = parent.inner_html() if parent.count() > 0 else ""
                            
                            # Check all sources
                            for source in [elem_html, elem_outer, parent_html]:
                                if source:
                                    email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', source)
                                    if email_match:
                                        result['email'] = email_match.group(1)
                                        print(f"  ✅✅✅ FOUND EMAIL IN LAST RESORT (from element): {result['email']}")
                                        break
                            if result['email']:
                                break
                        except:
                            continue
                except Exception as e:
                    print(f"  ⚠️  Last resort 1 error: {e}")
                
                # Last resort 2: Fresh page content with longer wait
                if not result['email']:
                    try:
                        print("  🔄 Last resort 2: Getting fresh page content after longer wait...")
                        time.sleep(3)  # Longer wait
                        final_page_content = page.content()
                        final_email_match = re.search(r'([a-f0-9]{32}@job\.craigslist\.org)', final_page_content)
                        if final_email_match:
                            result['email'] = final_email_match.group(1)
                            print(f"  ✅✅✅ FOUND EMAIL IN LAST RESORT (page content): {result['email']}")
                    except Exception as e:
                        print(f"  ⚠️  Last resort 2 error: {e}")
                
                if not result['email']:
                    print("  ❌❌❌ FINAL: Email NOT found after all attempts")
            
            # Extract phone number - ONLY from reply/contact section, NOT from URLs
            reply_text = ""
            max_retries = 3
            retry_count = 0
            
            while retry_count < max_retries and not reply_text:
                try:
                    # Wait a bit more if retrying
                    if retry_count > 0:
                        print(f"  ⏳ Retry {retry_count}: Waiting for reply section to load...")
                        time.sleep(2)
                    
                    # Try multiple selectors for reply section ONLY
                    reply_selectors = [
                        '.reply-options',
                        '[class*="reply"]',
                        '.contact-info',
                        '#reply',
                        '[id*="reply"]',
                        '.replybox',
                        '[class*="contact"]',
                        'text=reply using default mail app',
                        'text=webmail links'
                    ]
                    for selector in reply_selectors:
                        try:
                            reply_section = page.locator(selector).first
                            if reply_section.count() > 0:
                                # Wait for it to be visible
                                try:
                                    reply_section.wait_for(state='visible', timeout=2000)
                                except:
                                    pass
                                
                                reply_text = reply_section.inner_text()
                                # Make sure we got actual reply content, not empty
                                if len(reply_text.strip()) > 20:  # Minimum content check
                                    print(f"  ✅ Found reply section with content (selector: {selector[:30]}...)")
                                    break
                        except:
                            continue
                    
                    # If still no reply text, try getting all visible text from page
                    if not reply_text or len(reply_text.strip()) <= 20:
                        # Check if email is visible anywhere on page
                        try:
                            email_elements = page.locator('text=@job.craigslist.org').all()
                            if email_elements:
                                # Get text from area around email
                                for email_elem in email_elements[:1]:  # Just first one
                                    try:
                                        parent = email_elem.locator('xpath=ancestor::*[contains(@class, "reply") or contains(@class, "contact")][1]').first
                                        if parent.count() > 0:
                                            reply_text = parent.inner_text()
                                            if len(reply_text.strip()) > 20:
                                                break
                                    except:
                                        pass
                        except:
                            pass
                    
                except Exception as e:
                    print(f"  ⚠️  Error getting reply text (attempt {retry_count + 1}): {e}")
                
                retry_count += 1
                
                # If we have reply text, break early
                if reply_text and len(reply_text.strip()) > 20:
                    break
            
            # Only extract phone if we have reply section text
            if reply_text and len(reply_text.strip()) > 20:
                # More specific phone patterns - must have proper formatting
                phone_patterns = [
                    r'\(?\d{3}\)?\s*\d{3}[-.\s]?\d{4}',  # (123) 456-7890 or (123)456-7890
                    r'\d{3}[-.\s]\d{3}[-.\s]\d{4}',      # 123-456-7890 (must have separators)
                    r'\+?1\s*\(?\d{3}\)?\s*\d{3}[-.\s]?\d{4}',  # +1 (123) 456-7890
                ]
                
                # Also look for phone number context words
                phone_context_keywords = ['phone', 'call', 'text', 'contact', 'tel', 'cell', 'mobile', '📱']
                
                for pattern in phone_patterns:
                    phone_matches = re.findall(pattern, reply_text)
                    if phone_matches:
                        for phone_match in phone_matches:
                            # Check if phone is near context keywords (within 50 chars)
                            phone_pos = reply_text.find(phone_match)
                            context_window = reply_text[max(0, phone_pos-50):phone_pos+len(phone_match)+50].lower()
                            
                            # Validate: must be near context keyword OR have proper formatting with parentheses
                            has_context = any(keyword in context_window for keyword in phone_context_keywords)
                            has_proper_format = '(' in phone_match or '-' in phone_match
                            
                            if has_context or has_proper_format:
                                # Clean up the phone number
                                phone = re.sub(r'[^\d]', '', phone_match)
                                
                                # Additional validation: exclude common false positives
                                # Exclude if it matches the post ID from URL
                                if post_id and phone == post_id:
                                    print(f"  ⚠️  Skipping phone number that matches post ID: {phone}")
                                    continue
                                
                                # Exclude if it looks like a post ID (all digits, no separators in original)
                                if len(phone) == 10 and not has_proper_format and not has_context:
                                    continue  # Skip if no formatting and no context
                                
                                # Exclude if area code is invalid (000, 111, etc.)
                                area_code = phone[:3] if len(phone) >= 3 else ""
                                if area_code in ['000', '111', '222', '333', '444', '555', '666', '777', '888', '999']:
                                    continue
                                
                                # Exclude if it's clearly a post ID pattern (starts with 790, 791, etc. - common CL post ID prefixes)
                                if phone.startswith(('790', '791', '792', '793', '794', '795', '796', '797', '798', '799')):
                                    # Only exclude if it doesn't have proper formatting AND no context
                                    if not has_proper_format and not has_context:
                                        print(f"  ⚠️  Skipping potential post ID: {phone}")
                                        continue
                                
                                # Format as (XXX) XXX-XXXX
                                if len(phone) == 10:
                                    result['phone'] = f"({phone[0:3]}) {phone[3:6]}-{phone[6:]}"
                                elif len(phone) == 11 and phone[0] == '1':
                                    result['phone'] = f"({phone[1:4]}) {phone[4:7]}-{phone[7:]}"
                                else:
                                    result['phone'] = phone_match
                                
                                print(f"  ✅ Found phone: {result['phone']}")
                                break
                        
                        if result['phone']:
                            break
            else:
                print("  ⚠️  No reply section found, skipping phone extraction")
            
            # Extract contact name (if available in reply section)
            try:
                # Use the reply_text we already extracted
                if reply_text:
                    name_patterns = [
                        r'Contact[:\s]+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)',
                        r'([A-Z][a-z]+\s+[A-Z][a-z]+)',  # First Last format
                        r'contact[:\s]+([A-Z][a-z]+)',  # Case insensitive
                    ]
                    for pattern in name_patterns:
                        name_match = re.search(pattern, reply_text)
                        if name_match:
                            result['contact_name'] = name_match.group(1).strip()
                            print(f"  ✅ Found contact name: {result['contact_name']}")
                            break
            except:
                pass
                
        else:
            print("  ⚠️  Reply button not found, trying alternative methods...")
            # Fallback: try to extract from page without clicking
            page_content = page.content()
            craigslist_email_pattern = r'([a-f0-9]{32}@job\.craigslist\.org)'
            email_matches = re.findall(craigslist_email_pattern, page_content)
            if email_matches:
                result['email'] = email_matches[0]
            
    except Exception as e:
        print(f"  ⚠️  Error extracting contact info from reply: {e}")
    
    # Fallback: if no email found, try the old method
    if not result['email']:
        result['email'] = extract_email_from_page_fallback(page)
    
    return result

def extract_email_from_page_fallback(page) -> str:
    """Fallback method to extract email from page HTML without clicking reply."""
    try:
        # Try to find mailto links using Playwright
        try:
            mailto_links = page.locator('a[href^="mailto:"]').all()
            if mailto_links:
                href = mailto_links[0].get_attribute('href')
            if href and href.startswith("mailto:"):
                email = href.replace("mailto:", "")
                if email and "@" in email:
                    return email
        except:
            pass
        
        page_content = page.content()
        craigslist_email_pattern = r'([a-f0-9]{32}@job\.craigslist\.org)'
        matches = re.findall(craigslist_email_pattern, page_content)
        if matches:
            return matches[0]
        
        email_pattern = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b'
        email_matches = re.findall(email_pattern, page_content)
        
        filtered_emails = [email for email in email_matches 
                          if not any(domain in email.lower() 
                          for domain in ['noreply', 'no-reply', 'donotreply', 'example.com'])]
        
        return filtered_emails[0] if filtered_emails else None
    except Exception as e:
        print(f"Error in fallback email extraction: {e}")
        return None

# --------------------------------------------------------------
# 6. GOOGLE SHEETS FUNCTIONS
# --------------------------------------------------------------
def setup_google_sheets():
    """Sets up connection to Google Sheets and creates a NEW tab for each scraping run."""
    print("Setting up Google Sheets connection...")

    # Check if credentials file exists in current dir, parent dir, or as absolute path
    creds_file = GOOGLE_SHEETS_CREDS_FILE
    if not os.path.exists(creds_file):
        # Try parent directory
        parent_creds = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), GOOGLE_SHEETS_CREDS_FILE)
        if os.path.exists(parent_creds):
            creds_file = parent_creds
        else:
            raise FileNotFoundError(f"Credentials file not found: {GOOGLE_SHEETS_CREDS_FILE}")

    scopes = [
        'https://www.googleapis.com/auth/spreadsheets',
        'https://www.googleapis.com/auth/drive'
    ]

    print(f"Using credentials file: {creds_file}")

    try:
        creds = Credentials.from_service_account_file(creds_file, scopes=scopes)
        gc = gspread.authorize(creds)
        spreadsheet = gc.open_by_key(GOOGLE_SHEET_ID)
        print(f"✅ Connected to Google Sheet: {spreadsheet.title}")
        
        # Create tab name with timestamp (format: YYYY-MM-DD_HH-MM-SS) for unique tab per run
        now = datetime.datetime.now()
        tab_name = now.strftime("%Y-%m-%d_%H-%M-%S")
        
        # Always create a new tab for each scraping run
        print(f"📋 Creating new tab: {tab_name}")
        worksheet = spreadsheet.add_worksheet(title=tab_name, rows=1000, cols=12)
        
        # Set up headers
        headers = [
            'ID (Box Name)',
            'Company Name',
            'Date Source Added',
            'State',
            'Source',
            'Name',
            'Address',
            'Type of Business',
            'Email',
            'Phone Number',
            'Outreach Link',
            'Website'
        ]
        worksheet.append_row(headers)
        print(f"✅ Headers set up in new tab: {tab_name}")
        
        headers = worksheet.row_values(1)
        print(f"✅ Headers: {headers[:5]}...")
        
        return worksheet
        
    except Exception as e:
        print(f"❌ Error setting up Google Sheets: {e}")
        raise

def check_duplicate_posting(worksheet, posting_url):
    """Checks if a posting URL already exists in the sheet."""
    try:
        urls = worksheet.col_values(11)  # Column 11 is Outreach Link
        return posting_url in urls
    except Exception as e:
        print(f"Error checking for duplicates: {e}")
        return False

def append_to_google_sheet(worksheet, data):
    """Appends a row of data to the Google Sheet."""
    print("📝 Adding data to Google Sheet...")
    
    import hashlib
    url_hash = hashlib.md5(data.get('Outreach Link', '').encode()).hexdigest()[:8]
    unique_id = f"CL_{url_hash}"
    
    row = [
        unique_id,                        # Column 1 - ID
        data.get('Company', ''),          # Column 2 - Company
        data.get('Date Source Added', ''), # Column 3 - Date Source Added
        data.get('State', ''),            # Column 4 - State
        data.get('Source', 'Craigslist'), # Column 5 - Source
        data.get('Name', ''),             # Column 6 - Name
        data.get('Address', ''),          # Column 7 - Address
        data.get('Type of Business', ''), # Column 8 - Type of Business
        data.get('Email', ''),            # Column 9 - Email
        data.get('Phone Number', ''),     # Column 10 - Phone Number
        data.get('Outreach Link', ''),    # Column 11 - Outreach Link
        data.get('Website', '')           # Column 12 - Website
    ]
    
    try:
        worksheet.append_row(row)
        print(f"✅ Successfully added - ID: {unique_id}, Company: {data.get('Company', 'N/A')}")
        return True
    except Exception as e:
        print(f"❌ Error adding data to Google Sheet: {e}")
        raise

def generate_unique_id(worksheet):
    """
    Generate a unique ID in the format CL-000## based on the next available number in the Google Sheet.

    Args:
        worksheet: Google Sheets worksheet object

    Returns:
        str: The generated unique ID
    """
    try:
        # Get all existing IDs from the Google Sheet
        existing_ids = worksheet.col_values(1)  # Assuming IDs are in the first column
        
        # Extract the numeric part of the IDs and find the maximum
        max_id = 0
        for id in existing_ids:
            if id.startswith("CL-"):
                try:
                    num = int(id.split("-")[1])
                    max_id = max(max_id, num)
                except ValueError:
                    continue
        
        # Generate the next ID
        next_id = max_id + 1
        return f"CL-{next_id:05d}"
    except Exception as e:
        print(f"Error generating unique ID: {e}")
        return "CL-00001"

# --------------------------------------------------------------
# 7. LLM ANALYSIS FUNCTION
# --------------------------------------------------------------
def analyze_job_posting(job_text: str) -> dict:
    """Uses Perplexity's model to analyze job posting text."""
    print("  Analyzing with LLM...")
    
    business_types = "['restaurant', 'salon', 'nail salon', 'barber shop', 'retail', 'office', 'warehouse', 'construction', 'healthcare', 'education', 'other']"
    
    system_prompt = (
        "You are an expert data extraction assistant. Analyze the job posting text and extract information. "
        "Return ONLY a valid JSON object with the keys: 'company_name', 'contact_name', 'address', "
        "'business_type', 'email', 'phone_number', 'website'. No other text."
    )
    
    user_prompt = f"""
    Extract from this job posting:
    1. company_name: Company/business name (or "N/A")
    2. contact_name: Any person's name mentioned (or "N/A")
    3. address: Business address (or "")
    4. business_type: ONE of {business_types}
    5. email: Email address (or null)
    6. phone_number: 10-digit phone number (or null)
    7. website: Company website URL (or "N/A")

    Job Posting Text:
    ---
    {job_text}
    ---
    """

    try:
        response = client.chat.completions.create(
            model="llama-3.1-sonar-large-32k-online",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ]
        )
        result = json.loads(response.choices[0].message.content)
        return result
    except Exception as e:
        print(f"  ⚠️  LLM analysis error: {e}")
        return {
            "company_name": "N/A",
            "contact_name": "N/A",
            "address": "",
            "business_type": "other",
            "email": None,
            "phone_number": None,
            "website": "N/A"
        }

# --------------------------------------------------------------
# 8. MAIN SCRAPING SCRIPT
# --------------------------------------------------------------
def run_scraper(url=None):
    """Main scraping function."""
    print(f"\n{'='*70}")
    print(f"STARTING CRAIGSLIST SCRAPER - {datetime.datetime.now()}")
    print(f"{'='*70}")

    # Ask the user for a link (if not provided as argument)
    if url:
        search_url = url
    else:
        try:
            user_input_url = input("🔗 Please enter a Craigslist search URL (or press Enter to use the default): ").strip()
            search_url = user_input_url if user_input_url else TARGET_URL
        except EOFError:
            # Running in non-interactive mode, use TARGET_URL or fail
            search_url = TARGET_URL

    if not search_url:
        print("❌ No URL provided and no default URL set. Exiting.")
        return False

    # Validate URL format before proceeding
    if not is_valid_url(search_url):
        print(f"❌ Invalid URL format: '{search_url}'")
        print("   Please provide a valid URL starting with http:// or https://")
        print("   Example: https://sfbay.craigslist.org/search/jjj")
        return False

    print(f"📍 Using search URL: {search_url}")
    
    # Setup Google Sheets
    try:
        worksheet = setup_google_sheets()
    except Exception as e:
        print(f"❌ FAILURE: Could not connect to Google Sheets: {e}")
        return False

    entries_added = 0
    
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        # Create context with clipboard permissions
        context = browser.new_context(
            permissions=['clipboard-read', 'clipboard-write']
        )
        page = context.new_page()

        try:
            # Navigate to the user-provided or default search URL
            print(f"\n📍 Navigating to: {search_url}")
            page.goto(search_url, wait_until="domcontentloaded")

            # Wait for dynamic content to load - try multiple strategies
            print("⏳ Waiting for search results to load...")

            # Strategy 1: Wait for common result selectors
            try:
                page.wait_for_selector('li[class*="result"], li[data-pid], .result-row, .cl-search-result, a[href*=".html"], li a', timeout=15000)
                print("  ✅ Results detected via selector")
            except:
                print("  ⚠️  Timeout waiting for result selectors, trying alternative...")
                try:
                    # Try waiting for any links to appear
                    page.wait_for_selector('a[href]', timeout=5000)
                    print("  ✅ Links detected")
                except:
                    print("  ⚠️  No links found, continuing anyway...")

            # Additional wait for any JavaScript rendering
            time.sleep(4)  # Increased wait time
            
            # Scroll to bottom to trigger lazy loading
            try:
                print("  📜 Scrolling to trigger lazy loading...")
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                time.sleep(2)
                page.evaluate("window.scrollTo(0, 0)")  # Scroll back to top
                time.sleep(1)
            except:
                pass

            # Get HTML content
            html_content = page.content()
            print("✅ Page loaded, parsing HTML...")

            # Method 1: Try BeautifulSoup HTML parsing with debug mode
            print("\n" + "="*70)
            print("METHOD 1: BeautifulSoup HTML Parsing")
            print("="*70)
            post_data = extract_post_urls_and_dates_from_html(html_content, search_url, debug_mode=True)

            # Method 2: If Method 1 fails, use Playwright direct extraction
            if not post_data:
                print("\n" + "="*70)
                print("METHOD 2: Playwright Direct Extraction (Fallback)")
                print("="*70)
                post_data = extract_post_urls_with_playwright(page, search_url)

            # Method 3: Last resort - extract all links from page and filter
            if not post_data:
                print("\n" + "="*70)
                print("METHOD 3: Emergency Link Extraction (Last Resort)")
                print("="*70)
                try:
                    # Get all links from the page
                    all_links = page.locator('a[href]').all()
                    print(f"  Found {len(all_links)} total links on page")
                    
                    today = datetime.date.today()
                    for link in all_links:
                        try:
                            href = link.get_attribute('href')
                            if not href:
                                continue
                            
                            # Filter for post URLs
                            if ('craigslist.org' in href and 
                                ('/d/' in href or '.html' in href or re.search(r'/\d{8,}', href)) and
                                '/search/' not in href):
                                # Make absolute URL
                                if not href.startswith('http'):
                                    href = urljoin(search_url, href)
                                
                                post_data.append((href, False, "Unknown", None))
                                print(f"  ✅ Found post URL: {href[:60]}...")
                                
                                # Limit to first 50 to avoid too many
                                if len(post_data) >= 50:
                                    break
                        except:
                            continue
                    
                    print(f"  ✅ Extracted {len(post_data)} post URLs using emergency method")
                except Exception as e:
                    print(f"  ❌ Emergency extraction failed: {e}")

            if not post_data:
                print("\n❌ FAILURE: No job postings found using any method")
                print("   Check the debug HTML file to see the actual page structure")
                print("   The page might be blocking automated access or have a different structure")
                return False
            
            # Filter for today's postings only
            today_postings = []
            unknown_date_postings = []
            found_first_today = False
            
            for url, is_today, date_str, parsed_date in post_data:
                if is_today:
                    found_first_today = True
                    today_postings.append({
                        'url': url,
                        'date': date_str,
                        'parsed_date': parsed_date
                    })
                else:
                    # Stop when we hit first non-today posting after finding today's posts
                    if found_first_today:
                        print(f"⏹️  Reached end of today's postings, stopping collection")
                        break
                    # Collect postings with unknown dates as fallback
                    elif date_str == "Unknown" or parsed_date is None:
                        unknown_date_postings.append({
                            'url': url,
                            'date': date_str,
                            'parsed_date': parsed_date
                        })
            
            # If no today's postings found, use unknown date postings as fallback (limit to first 30)
            using_fallback = False
            if not today_postings:
                if unknown_date_postings:
                    print("⚠️  WARNING: No postings from today found (date detection failed)")
                    print(f"📋 Fallback: Processing {min(30, len(unknown_date_postings))} postings with unknown dates")
                    today_postings = unknown_date_postings[:30]  # Limit to first 30
                    using_fallback = True
                else:
                print("⚠️  WARNING: No postings from today found")
                print("❌ FAILURE: Cannot add entries to Google Sheets without today's postings")
                return False
            
            print(f"\n{'='*70}")
            if using_fallback:
                print(f"📊 Processing {len(today_postings)} postings (date detection unavailable)")
            else:
            print(f"📊 Found {len(today_postings)} postings from TODAY to process")
            print(f"{'='*70}\n")

            # Process each posting
            processed_count = 0
            skipped_count = 0
            failed_urls = []
            
            for i, posting_info in enumerate(today_postings, 1):
                try:
                    posting_url = posting_info['url']
                    posting_date = posting_info['date']
                    
                    print(f"\n{'─'*70}")
                    print(f"Processing {i}/{len(today_postings)}: {posting_url[:60]}...")
                    print(f"{'─'*70}")
                    
                    # Check for duplicates
                    if check_duplicate_posting(worksheet, posting_url):
                        print(f"⊗ Duplicate found, skipping")
                        skipped_count += 1
                        continue
                    
                    # Navigate to posting
                    page.goto(posting_url, wait_until="domcontentloaded")
                    time.sleep(2)  # Wait for page to load
                    
                    # Get posting body text - try multiple selectors with timeout
                    posting_text = ""
                    body_selectors = [
                        "#postingbody",
                        ".postingbody",
                        "[id*='postingbody']",
                        "[class*='postingbody']",
                        "#postingbodytext",
                        ".userbody",
                        "[id*='userbody']"
                    ]
                    
                    body_element = None
                    for selector in body_selectors:
                        try:
                            body_element = page.locator(selector).first
                            # Wait for element with shorter timeout
                            if body_element.count() > 0:
                                try:
                                    body_element.wait_for(state='visible', timeout=5000)
                                    posting_text = body_element.inner_text()
                                    if posting_text and len(posting_text.strip()) > 10:
                                        print(f"  ✅ Found posting body using: {selector}")
                                        break
                                except:
                                    # Element exists but not visible, try to get text anyway
                                    try:
                                        posting_text = body_element.inner_text(timeout=3000)
                                        if posting_text and len(posting_text.strip()) > 10:
                                            print(f"  ✅ Found posting body text using: {selector}")
                                            break
                                    except:
                                        continue
                        except:
                            continue
                    
                    # Fallback: try to get text from page content if selectors fail
                    if not posting_text or len(posting_text.strip()) <= 10:
                        try:
                            print("  ⚠️  Posting body not found with selectors, trying page content...")
                            # Wait a bit more for content to load
                            time.sleep(2)
                            # Try getting all text from body
                            body_text = page.locator("body").inner_text(timeout=5000)
                            # Try to extract just the posting content area
                            posting_text = body_text
                            print("  ✅ Got text from page body")
                        except Exception as e:
                            print(f"  ⚠️  Could not extract posting body: {e}")
                            posting_text = ""  # Continue with empty text
                    
                    # Analyze with LLM
                    llm_data = analyze_job_posting(posting_text)

                    # Extract contact info by clicking Reply button (MUST DO THIS)
                    print("  📧 Extracting contact information from Reply button...")
                    contact_info = extract_contact_info_from_reply(page, posting_url)

                    # Extract additional data
                    state = extract_state_from_url(posting_url)
                    location = extract_location_from_url(posting_url)
                    
                    # PRIORITY: Use contact info from reply dropdown menu (MUST use dropdown email)
                    # Only use LLM data if dropdown extraction completely failed
                    email = contact_info.get('email')  # ONLY from dropdown, no LLM fallback
                    phone = contact_info.get('phone') or llm_data.get("phone_number")
                    contact_name = contact_info.get('contact_name') or llm_data.get("contact_name", "N/A")
                    
                    # Log email extraction result
                    if email:
                        print(f"  ✅✅✅ Using email from dropdown menu: {email[:30]}...")
                    else:
                        print(f"  ❌❌❌ WARNING: Email NOT extracted from dropdown menu!")
                        print(f"     This posting will be saved WITHOUT email address")
                    
                    website = llm_data.get("website")
                    if not website or website == "N/A":
                        website = f"{llm_data.get('business_type', 'Business')} - {location}"

                    # Assemble final data
                    final_data = {
                        "Company": llm_data.get("company_name", "N/A"),
                        "Date Source Added": posting_date,
                        "State": state,
                        "Source": "Craigslist",
                        "Name": contact_name,
                        "Address": llm_data.get("address", ""),
                        "Type of Business": llm_data.get("business_type", ""),
                        "Email": email,
                        "Phone Number": phone,
                        "Outreach Link": posting_url,
                        "Website": website
                    }

                    print(f"\n  📋 Extracted Data:")
                    print(f"     Company: {final_data['Company']}")
                    print(f"     Email: {final_data['Email']}")
                    print(f"     Business Type: {final_data['Type of Business']}")

                    # Add to Google Sheets
                    if append_to_google_sheet(worksheet, final_data):
                        processed_count += 1
                        entries_added += 1

                    # Small delay
                    time.sleep(1.5)

                except Exception as e:
                    print(f"  ❌ Error processing posting: {e}")
                    failed_urls.append(posting_url)
                    continue

            # Final report
            print(f"\n{'='*70}")
            print(f"SCRAPING COMPLETE")
            print(f"{'='*70}")
            print(f"✅ Successfully processed: {processed_count}")
            print(f"⊗ Skipped (duplicates): {skipped_count}")
            print(f"❌ Failed: {len(failed_urls)}")
            
            if entries_added > 0:
                print(f"\n🎉 SUCCESS: Added {entries_added} entries to Google Sheets")
            else:
                print(f"\n❌ FAILURE: No entries were added to Google Sheets")
                
            if failed_urls:
                print("\nFailed URLs:")
                for url in failed_urls[:5]:
                    print(f"  - {url}")
            print(f"{'='*70}\n")
            
            return entries_added > 0

        except Exception as e:
            print(f"\n❌ CRITICAL ERROR during scraping: {e}")
            import traceback
            traceback.print_exc()
            return False
        finally:
            print("Keeping browser open for 10 seconds...")
            time.sleep(10)
            try:
                context.close()
            except:
                pass
            browser.close()

def main():
    """Main function."""
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--schedule":
        pst = pytz.timezone('US/Pacific')
        schedule.every().day.at("21:00").do(run_scraper)

        print("📅 Scheduler started. Will run daily at 9:00 PM PST.")
        print("Press Ctrl+C to stop.")

        try:
            while True:
                schedule.run_pending()
                time.sleep(60)
        except KeyboardInterrupt:
            print("\n⏹️  Scheduler stopped.")
    else:
        # Check if URL is provided as argument
        url_arg = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else None
        success = run_scraper(url=url_arg)
        if not success:
            print("\n❌ SCRAPER FAILED - No entries added to Google Sheets")
            sys.exit(1)
        else:
            print("\n✅ SCRAPER SUCCEEDED - Entries added to Google Sheets")
            sys.exit(0)

if __name__ == "__main__":
    main()