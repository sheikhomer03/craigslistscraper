import os
import time
import re
import datetime
import random
import requests
import base64
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv
import gspread
from google.oauth2.service_account import Credentials
from urllib.parse import urljoin, urlparse

# Load environment variables
load_dotenv()

# Configuration
GOOGLE_SHEET_ID = "1Fc0JO91CAvciNYi5LMMUO9K8J_7yzYlp1LUFyOs6PqA"
GOOGLE_SHEETS_CREDS_FILE = os.getenv('GOOGLE_SHEETS_CREDS_FILE', 'credentials.json')
SEARCH_URL = "https://newyork.craigslist.org/search/jjj?query=cashier#search=2~thumb~0"

# CAPTCHA Solving Service (2Captcha - has free trial)
CAPTCHA_API_KEY = os.getenv('CAPTCHA_API_KEY', '')  # Optional: 2Captcha API key
CAPTCHA_SERVICE = os.getenv('CAPTCHA_SERVICE', '2captcha')  # 2captcha, anticaptcha, etc.

def setup_google_sheets():
    """Sets up connection to Google Sheets and creates a new tab with timestamp."""
    print("Setting up Google Sheets connection...")

    # Check if credentials file exists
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
        
        # Create tab name with timestamp (format: YYYY-MM-DD_HH-MM-SS)
        now = datetime.datetime.now()
        tab_name = now.strftime("%Y-%m-%d_%H-%M-%S")
        
        # Always create a new tab
        print(f"📋 Creating new tab: {tab_name}")
        worksheet = spreadsheet.add_worksheet(title=tab_name, rows=1000, cols=12)
        
        # Set up headers
        headers = [
            'ID (Box Name)', 'Company Name', 'Date Source Added', 'State', 'Source',
            'Name', 'Address', 'Type of Business', 'Email', 'Phone Number',
            'Outreach Link', 'Website'
        ]
        worksheet.append_row(headers)
        print(f"✅ Headers set up in new tab: {tab_name}")
        
        return worksheet
        
    except Exception as e:
        print(f"❌ Error setting up Google Sheets: {e}")
        raise

def extract_listing_urls(page, search_url):
    """Extracts all listing URLs from the search page."""
    print(f"\n🔍 Extracting listing URLs from: {search_url}")
    
    try:
        page.goto(search_url, wait_until='networkidle', timeout=30000)
        print("  ✅ Page loaded")
        time.sleep(2)  # Wait for JavaScript to render
        
        # Find all listing links
        all_links = []
        
        # Strategy 1: Links with .html extension
        try:
            html_links = page.locator('a[href*=".html"]').all()
            for link in html_links:
                href = link.get_attribute('href')
                if href:
                    all_links.append(href)
            print(f"  Strategy 1: Found {len(html_links)} links with .html")
        except Exception as e:
            print(f"  ⚠️  Strategy 1 error: {e}")
        
        # Strategy 2: Links with numeric ID pattern
        try:
            numeric_links = page.locator('a[href*="/d/"], a[href*="/fbh/"], a[href*="/ofc/"], a[href*="/ret/"]').all()
            for link in numeric_links:
                href = link.get_attribute('href')
                if href:
                    all_links.append(href)
            print(f"  Strategy 2: Found {len(numeric_links)} links with post patterns")
        except Exception as e:
            print(f"  ⚠️  Strategy 2 error: {e}")
        
        # Remove duplicates and filter
        seen_urls = set()
        listing_urls = []
        
        for href in all_links:
            # Skip non-post links
            skip_patterns = ['/search/', 'javascript:', 'mailto:', '#', '/about/', '/help/', '/forums/']
            if any(skip in href for skip in skip_patterns):
                continue
            
            # Must look like a post URL
            if not (re.search(r'/\d+', href) or '.html' in href or '/d/' in href):
                continue
            
            # Make absolute URL
            if href.startswith('http'):
                full_url = href
            else:
                full_url = urljoin(search_url, href)
            
            # Validate it's a Craigslist post URL
            if 'craigslist.org' not in full_url or full_url in seen_urls:
                continue
            
            seen_urls.add(full_url)
            listing_urls.append(full_url)
        
        print(f"  ✅ Found {len(listing_urls)} unique listing URLs")
        return listing_urls
        
    except Exception as e:
        print(f"  ❌ Error extracting listing URLs: {e}")
        import traceback
        traceback.print_exc()
        return []

def solve_captcha_with_service(page):
    """
    Attempts to solve CAPTCHA using 2Captcha API (free trial available).
    Supports both hCaptcha (used by Craigslist) and reCAPTCHA.
    Returns True if solved, False otherwise.
    """
    if not CAPTCHA_API_KEY:
        return False
    
    try:
        print("  🤖 Attempting to solve CAPTCHA automatically with 2Captcha API...")
        
        # Detect CAPTCHA type and get site key
        captcha_type = None
        site_key = None
        
        # Wait a moment for CAPTCHA to fully load
        time.sleep(2)
        
        # Method 1: Check page HTML source for hCaptcha site key (most reliable)
        try:
            page_html = page.content()
            # Look for hCaptcha site key in HTML (common patterns)
            hcaptcha_patterns = [
                r'data-sitekey="([^"]+)"',  # data-sitekey attribute
                r'sitekey["\']?\s*[:=]\s*["\']([^"\']+)["\']',  # sitekey: "value"
                r'hcaptcha.*?sitekey["\']?\s*[:=]\s*["\']([^"\']+)["\']',  # hcaptcha sitekey
                r'iframe[^>]*src=["\'][^"\']*hcaptcha[^"\']*sitekey=([^&"\']+)',  # iframe src with sitekey
            ]
            
            for pattern in hcaptcha_patterns:
                matches = re.findall(pattern, page_html, re.IGNORECASE)
                if matches:
                    site_key = matches[0]
                    captcha_type = 'hcaptcha'
                    print(f"  🔍 Found hCaptcha site key in HTML: {site_key[:20]}...")
                    break
        except Exception as e:
            print(f"  ⚠️  Error searching HTML: {e}")
        
        # Method 2: Check for hCaptcha iframe
        if not site_key:
            try:
                hcaptcha_iframe = page.locator('iframe[src*="hcaptcha"], iframe[src*="hcaptcha.com"]').first
                if hcaptcha_iframe.count() > 0:
                    captcha_type = 'hcaptcha'
                    src = hcaptcha_iframe.get_attribute('src')
                    if src:
                        # Extract site key from iframe src
                        site_key_match = re.search(r'sitekey=([^&"\']+)', src)
                        if site_key_match:
                            site_key = site_key_match.group(1)
                            print(f"  🔍 Found hCaptcha site key in iframe: {site_key[:20]}...")
            except:
                pass
        
        # Method 3: Check for hCaptcha data-sitekey attribute
        if not site_key:
            try:
                # Look for any element with data-sitekey
                site_key_elems = page.locator('[data-sitekey]').all()
                for elem in site_key_elems:
                    try:
                        site_key_value = elem.get_attribute('data-sitekey')
                        if site_key_value and len(site_key_value) > 10:  # Valid site key
                            # Check if it's hCaptcha by looking at parent/context
                            parent_html = elem.evaluate('el => el.closest("div").outerHTML')
                            if parent_html and ('hcaptcha' in parent_html.lower() or 'h-captcha' in parent_html.lower()):
                                site_key = site_key_value
                                captcha_type = 'hcaptcha'
                                print(f"  🔍 Found hCaptcha site key in data attribute: {site_key[:20]}...")
                                break
                            # If no clear indicator, default to hCaptcha (Craigslist uses it)
                            elif not captcha_type:
                                site_key = site_key_value
                                captcha_type = 'hcaptcha'
                                print(f"  🔍 Found site key (assuming hCaptcha): {site_key[:20]}...")
                                break
                    except:
                        continue
            except:
                pass
        
        # Method 4: Use JavaScript to find hCaptcha site key
        if not site_key:
            try:
                site_key_js = page.evaluate("""
                    () => {
                        // Look for hCaptcha widget
                        const hcaptchaDiv = document.querySelector('[data-sitekey], .h-captcha, [id*="hcaptcha"]');
                        if (hcaptchaDiv) {
                            return hcaptchaDiv.getAttribute('data-sitekey') || 
                                   hcaptchaDiv.getAttribute('data-site-key') ||
                                   (window.hcaptcha && window.hcaptcha.getResponse ? 'found' : null);
                        }
                        
                        // Look in all iframes
                        const iframes = document.querySelectorAll('iframe[src*="hcaptcha"]');
                        for (let iframe of iframes) {
                            const src = iframe.getAttribute('src');
                            const match = src.match(/sitekey=([^&]+)/);
                            if (match) return match[1];
                        }
                        
                        return null;
                    }
                """)
                if site_key_js and site_key_js != 'found':
                    site_key = site_key_js
                    captcha_type = 'hcaptcha'
                    print(f"  🔍 Found hCaptcha site key via JavaScript: {site_key[:20]}...")
            except:
                pass
        
        # Method 5: Check for reCAPTCHA (fallback)
        if not captcha_type:
            try:
                recaptcha_iframe = page.locator('iframe[src*="recaptcha"]').first
                if recaptcha_iframe.count() > 0:
                    captcha_type = 'recaptcha'
                    src = recaptcha_iframe.get_attribute('src')
                    if src:
                        site_key_match = re.search(r'sitekey=([^&]+)', src)
                        if site_key_match:
                            site_key = site_key_match.group(1)
                            print(f"  🔍 Found reCAPTCHA site key: {site_key[:20]}...")
            except:
                pass
        
        if not site_key or not captcha_type:
            print("  ⚠️  Could not find CAPTCHA site key or determine CAPTCHA type")
            print("  🔍 Debug: Trying advanced detection methods...")
            
            try:
                # Method 1: Execute JavaScript to find hCaptcha site key
                print("  🔍 Method 1: Checking JavaScript variables...")
                js_result = page.evaluate("""
                    () => {
                        // Check window.hcaptcha
                        if (window.hcaptcha) {
                            return {found: true, source: 'window.hcaptcha', value: 'check_widgets'};
                        }
                        
                        // Check for hCaptcha widgets
                        const widgets = document.querySelectorAll('[data-sitekey], .h-captcha, [id*="hcaptcha"], [class*="hcaptcha"]');
                        for (let widget of widgets) {
                            const key = widget.getAttribute('data-sitekey') || 
                                       widget.getAttribute('data-site-key') ||
                                       widget.getAttribute('sitekey');
                            if (key && key.length > 10) {
                                return {found: true, source: 'widget', value: key};
                            }
                        }
                        
                        // Check all iframes
                        const iframes = document.querySelectorAll('iframe');
                        for (let iframe of iframes) {
                            const src = iframe.getAttribute('src') || '';
                            if (src.includes('hcaptcha')) {
                                const match = src.match(/sitekey=([^&"']+)/);
                                if (match) {
                                    return {found: true, source: 'iframe', value: match[1]};
                                }
                            }
                        }
                        
                        // Check script tags for site key
                        const scripts = document.querySelectorAll('script');
                        for (let script of scripts) {
                            const content = script.textContent || script.innerHTML || '';
                            const match = content.match(/sitekey["\']?\s*[:=]\s*["\']([^"']+)["\']/i);
                            if (match && match[1].length > 10) {
                                return {found: true, source: 'script', value: match[1]};
                            }
                        }
                        
                        return {found: false};
                    }
                """)
                
                if js_result and js_result.get('found'):
                    if js_result.get('value') == 'check_widgets':
                        # Try to get site key from hCaptcha widget
                        widget_key = page.evaluate("""
                            () => {
                                const widget = document.querySelector('[data-sitekey]');
                                return widget ? widget.getAttribute('data-sitekey') : null;
                            }
                        """)
                        if widget_key:
                            site_key = widget_key
                            captcha_type = 'hcaptcha'
                            print(f"  ✅ Found site key via JavaScript widget: {site_key[:20]}...")
                    else:
                        site_key = js_result.get('value')
                        captcha_type = 'hcaptcha'
                        print(f"  ✅ Found site key via JavaScript ({js_result.get('source')}): {site_key[:20]}...")
            except Exception as e:
                print(f"  ⚠️  JavaScript detection error: {e}")
            
            # Method 2: Search entire page HTML more thoroughly
            if not site_key:
                try:
                    print("  🔍 Method 2: Deep HTML search...")
                    page_html = page.content()
                    
                    # Multiple patterns to try
                    patterns = [
                        r'data-sitekey=["\']([^"\']+)["\']',
                        r'sitekey["\']?\s*[:=]\s*["\']([^"\']+)["\']',
                        r'hcaptcha.*?sitekey["\']?\s*[:=]\s*["\']([^"\']+)["\']',
                        r'["\']sitekey["\']?\s*[:=]\s*["\']([^"\']+)["\']',
                        r'sitekey=([a-zA-Z0-9_-]{20,})',  # Site keys are usually 20+ chars
                    ]
                    
                    for pattern in patterns:
                        matches = re.findall(pattern, page_html, re.IGNORECASE | re.DOTALL)
                        for match in matches:
                            if len(match) > 10:  # Valid site key length
                                site_key = match
                                captcha_type = 'hcaptcha'
                                print(f"  ✅ Found site key in HTML (pattern match): {site_key[:20]}...")
                                break
                        if site_key:
                            break
                except Exception as e:
                    print(f"  ⚠️  HTML search error: {e}")
            
            # Method 3: Check iframe content directly
            if not site_key:
                try:
                    print("  🔍 Method 3: Checking iframe content...")
                    iframes = page.locator('iframe').all()
                    for iframe in iframes:
                        try:
                            src = iframe.get_attribute('src')
                            if src and 'hcaptcha' in src.lower():
                                # Extract from URL
                                match = re.search(r'sitekey=([^&"\']+)', src)
                                if match:
                                    site_key = match.group(1)
                                    captcha_type = 'hcaptcha'
                                    print(f"  ✅ Found site key in iframe URL: {site_key[:20]}...")
                                    break
                        except:
                            continue
                except Exception as e:
                    print(f"  ⚠️  Iframe check error: {e}")
            
            # Final check
            if not site_key or not captcha_type:
                print("  ❌ No site key found after all detection methods")
                print("  💡 The CAPTCHA might be loaded dynamically. Trying to wait and retry...")
                # Wait a bit more and try one more time
                time.sleep(3)
                try:
                    page_html = page.content()
                    all_keys = re.findall(r'data-sitekey=["\']([^"\']+)["\']', page_html, re.IGNORECASE)
                    if all_keys:
                        site_key = all_keys[0]
                        captcha_type = 'hcaptcha'
                        print(f"  ✅ Found site key after wait: {site_key[:20]}...")
                    else:
                        return False
                except:
                    return False
        
        print(f"  📝 Detected {captcha_type.upper()} with site key: {site_key[:20]}...")
        
        # Submit CAPTCHA to 2Captcha
        submit_url = "http://2captcha.com/in.php"
        
        if captcha_type == 'hcaptcha':
            submit_data = {
                'key': CAPTCHA_API_KEY,
                'method': 'hcaptcha',
                'sitekey': site_key,
                'pageurl': page.url,
                'json': 1
            }
        else:  # reCAPTCHA
            submit_data = {
                'key': CAPTCHA_API_KEY,
                'method': 'userrecaptcha',
                'googlekey': site_key,
                'pageurl': page.url,
                'json': 1
            }
        
        response = requests.post(submit_url, data=submit_data, timeout=30)
        result = response.json()
        
        if result.get('status') != 1:
            print(f"  ❌ Failed to submit CAPTCHA: {result.get('request', 'Unknown error')}")
            return False
        
        task_id = result.get('request')
        print(f"  ⏳ CAPTCHA submitted, task ID: {task_id}. Waiting for solution...")
        
        # Poll for solution
        get_url = "http://2captcha.com/res.php"
        max_wait = 120  # 2 minutes max
        waited = 0
        
        while waited < max_wait:
            time.sleep(5)  # Wait 5 seconds between checks
            waited += 5
            
            get_data = {
                'key': CAPTCHA_API_KEY,
                'action': 'get',
                'id': task_id,
                'json': 1
            }
            
            response = requests.get(get_url, params=get_data, timeout=30)
            result = response.json()
            
            if result.get('status') == 1:
                # CAPTCHA solved!
                token = result.get('request')
                print(f"  ✅ CAPTCHA solved! Token received (waited {waited}s)")
                
                # Inject token into page based on CAPTCHA type
                try:
                    if captcha_type == 'hcaptcha':
                        # Inject hCaptcha token
                        page.evaluate(f"""
                            // Find hCaptcha response textarea
                            const responseTextarea = document.querySelector('textarea[name="h-captcha-response"]');
                            if (responseTextarea) {{
                                responseTextarea.value = '{token}';
                                responseTextarea.innerHTML = '{token}';
                            }}
                            
                            // Also try to trigger callback
                            if (typeof window.hcaptcha !== 'undefined') {{
                                const widgetId = window.hcaptcha.getResponse();
                                if (widgetId) {{
                                    window.hcaptcha.submit(widgetId);
                                }}
                            }}
                            
                            // Trigger change event
                            const event = new Event('change', {{ bubbles: true }});
                            if (responseTextarea) {{
                                responseTextarea.dispatchEvent(event);
                            }}
                        """)
                    else:  # reCAPTCHA
                        # Inject reCAPTCHA token
                        page.evaluate(f"""
                            document.getElementById('g-recaptcha-response').innerHTML = '{token}';
                            if (typeof ___grecaptcha_cfg !== 'undefined') {{
                                ___grecaptcha_cfg.clients[0].callback('{token}');
                            }}
                        """)
                    
                    time.sleep(2)
                    print(f"  ✅ {captcha_type.upper()} token injected into page")
                    return True
                except Exception as e:
                    print(f"  ⚠️  Error injecting token: {e}")
                    return False
            elif result.get('request') == 'CAPCHA_NOT_READY':
                if waited % 15 == 0:
                    print(f"  ⏳ Still waiting for CAPTCHA solution... ({waited}s/{max_wait}s)")
                continue
            else:
                print(f"  ❌ CAPTCHA solving failed: {result.get('request', 'Unknown error')}")
                return False
        
        print("  ❌ CAPTCHA solving timed out")
        return False
        
    except Exception as e:
        print(f"  ⚠️  Error solving CAPTCHA: {e}")
        return False

def check_and_handle_captcha(page):
    """
    Checks for CAPTCHA on the page and handles it automatically.
    Returns: 'none' (no captcha), 'blocked' (captcha present and blocking), 'solved' (captcha was solved)
    """
    try:
        # Check for various CAPTCHA indicators
        captcha_selectors = [
            'text=/captcha/i',
            'text=/verify you are human/i',
            'text=/drag the segment/i',
            '[class*="captcha"]',
            '[id*="captcha"]',
            'iframe[src*="recaptcha"]',
            'iframe[src*="hcaptcha"]',  # hCaptcha iframe (Craigslist uses this)
            'iframe[src*="challenges.cloudflare"]',
            '.g-recaptcha',  # reCAPTCHA
            '[class*="hcaptcha"]',  # hCaptcha
            '[data-sitekey]'  # Both hCaptcha and reCAPTCHA use this
        ]
        
        captcha_found = False
        for selector in captcha_selectors:
            try:
                captcha_elem = page.locator(selector).first
                if captcha_elem.count() > 0:
                    # Check if it's visible
                    try:
                        if captcha_elem.is_visible():
                            captcha_found = True
                            print("  ⚠️  CAPTCHA detected on page!")
                            break
                    except:
                        # Element exists but might not be visible yet
                        captcha_found = True
                        print("  ⚠️  CAPTCHA element found (checking visibility)...")
                        break
            except:
                continue
        
        # Also check page content for CAPTCHA text
        if not captcha_found:
            try:
                page_content = page.content().lower()
                captcha_keywords = ['captcha', 'verify you are human', 'drag the segment', 'complete the line', 'challenge']
                if any(keyword in page_content for keyword in captcha_keywords):
                    captcha_found = True
                    print("  ⚠️  CAPTCHA detected in page content!")
            except:
                pass
        
        if captcha_found:
            # Try automatic solving first (if API key is available)
            if CAPTCHA_API_KEY:
                solved = solve_captcha_with_service(page)
                if solved:
                    # Wait a moment and verify CAPTCHA is gone
                    time.sleep(3)
                    # Check if CAPTCHA is still present
                    still_present = False
                    for selector in captcha_selectors:
                        try:
                            captcha_elem = page.locator(selector).first
                            if captcha_elem.count() > 0:
                                try:
                                    if captcha_elem.is_visible():
                                        still_present = True
                                        break
                                except:
                                    still_present = True
                                    break
                        except:
                            continue
                    
                    if not still_present:
                        print("  ✅ CAPTCHA automatically solved!")
                        return 'solved'
                    else:
                        print("  ⚠️  CAPTCHA still present after automatic solving")
            
            # Fallback to manual solving if automatic failed or no API key
            print("  ⏳ Waiting for CAPTCHA to be solved manually (30 seconds max)...")
            if not CAPTCHA_API_KEY:
                print("  💡 TIP: Add CAPTCHA_API_KEY to .env for automatic solving!")
                print("  💡 Get free trial at: https://2captcha.com/?from=1234567")
            print("  💡 Please solve the CAPTCHA in the browser window if it appears.")
            
            # Wait for CAPTCHA to be solved (check if it disappears)
            max_wait = 30  # Maximum 30 seconds
            wait_interval = 2
            waited = 0
            
            while waited < max_wait:
                time.sleep(wait_interval)
                waited += wait_interval
                
                # Check if CAPTCHA is still present
                still_present = False
                for selector in captcha_selectors:
                    try:
                        captcha_elem = page.locator(selector).first
                        if captcha_elem.count() > 0:
                            try:
                                if captcha_elem.is_visible():
                                    still_present = True
                                    break
                            except:
                                still_present = True
                                break
                    except:
                        continue
                
                if not still_present:
                    # Check page content again
                    try:
                        page_content = page.content().lower()
                        if not any(keyword in page_content for keyword in ['captcha', 'verify you are human', 'drag the segment']):
                            print(f"  ✅ CAPTCHA appears to be solved! (waited {waited}s)")
                            return 'solved'
                    except:
                        pass
                
                # Print progress every 10 seconds
                if waited % 10 == 0:
                    print(f"  ⏳ Still waiting for CAPTCHA... ({waited}s/{max_wait}s)")
            
            # If we've waited the full time, check one more time
            still_present = False
            for selector in captcha_selectors:
                try:
                    captcha_elem = page.locator(selector).first
                    if captcha_elem.count() > 0:
                        try:
                            if captcha_elem.is_visible():
                                still_present = True
                                break
                        except:
                            still_present = True
                            break
                except:
                    continue
            
            if still_present:
                print("  ❌ CAPTCHA still present after waiting. This posting will be skipped.")
                return 'blocked'
            else:
                print("  ✅ CAPTCHA appears to be solved!")
                return 'solved'
        
        return 'none'
    
    except Exception as e:
        print(f"  ⚠️  Error checking for CAPTCHA: {e}")
        return 'none'

def extract_phone_from_dropdown(page, posting_url):
    """
    Clicks phone number dropdown (if available) and extracts phone from HTML source.
    Returns phone number string or None.
    """
    try:
        # Extract post ID from URL to exclude it from phone extraction
        post_id = None
        if posting_url:
            post_id_match = re.search(r'/(\d{10})\.html', posting_url)
            if post_id_match:
                post_id = post_id_match.group(1)
        
        # Look for phone dropdown option (similar to email dropdown)
        phone_dropdown_selectors = [
            'button:has-text("phone")',
            'a:has-text("phone")',
            'button:has-text("show phone")',
            'a:has-text("show phone")',
            '[class*="phone-option"]',
            '[class*="reply-option-header"]:has-text("phone")',
            'text=/show.*phone/i',
            '[aria-label*="phone" i]',
            '[class*="phone"]'
        ]
        
        phone_dropdown_clicked = False
        max_attempts = 3
        
        for attempt in range(max_attempts):
            for selector in phone_dropdown_selectors:
                try:
                    phone_option = page.locator(selector).first
                    if phone_option.count() > 0:
                        try:
                            if phone_option.is_visible():
                                phone_option.scroll_into_view_if_needed()
                                time.sleep(0.3)
                                phone_option.click()
                                time.sleep(1)
                                phone_dropdown_clicked = True
                                print(f"  ✅ Phone dropdown clicked (selector: {selector[:40]}...)")
                                break
                        except:
                            try:
                                phone_option.click(force=True)
                                time.sleep(1)
                                phone_dropdown_clicked = True
                                print(f"  ✅ Phone dropdown clicked (force, selector: {selector[:40]}...)")
                                break
                            except:
                                continue
                except:
                    continue
            
            if phone_dropdown_clicked:
                break
            
            if attempt < max_attempts - 1:
                print(f"  ⏳ Phone dropdown not found yet, retrying... (attempt {attempt + 1}/{max_attempts})")
                time.sleep(1)
        
        if not phone_dropdown_clicked:
            print("  ⚠️  Phone dropdown not found (phone may not be available for this posting)")
            return None
        
        # Wait for phone to appear in HTML after clicking phone dropdown
        print("  ⏳ Waiting for phone to appear in HTML source after phone dropdown click...")
        time.sleep(2)
        
        # Extract phone from HTML SOURCE (not from UI/visible text)
        print("  🔍 Extracting phone from HTML SOURCE (not from UI)...")
        
        phone_found = None
        for phone_attempt in range(5):
            try:
                # Get full page HTML source (not visible text)
                page_html = page.content()
                
                # Look for phone number in HTML source
                # Phone patterns - must have proper formatting
                phone_patterns = [
                    r'\(?\d{3}\)?\s*\d{3}[-.\s]?\d{4}',  # (123) 456-7890 or (123)456-7890
                    r'\d{3}[-.\s]\d{3}[-.\s]\d{4}',      # 123-456-7890 (must have separators)
                    r'\+?1\s*\(?\d{3}\)?\s*\d{3}[-.\s]?\d{4}',  # +1 (123) 456-7890
                    r'tel:([+\d\s\-\(\)]+)',  # tel: links
                    r'href="tel:([^"]+)"',  # href with tel:
                    r'data-phone="([^"]+)"',  # data-phone attribute
                ]
                
                # Also look for phone in reply section specifically
                try:
                    reply_section = page.locator('[class*="reply"], .reply-options, [id*="reply"]').first
                    if reply_section.count() > 0:
                        reply_html = reply_section.inner_html()
                        if reply_html:
                            # Search in reply section HTML
                            for pattern in phone_patterns:
                                matches = re.findall(pattern, reply_html)
                                if matches:
                                    for match in matches:
                                        # Clean up phone number
                                        phone = re.sub(r'[^\d]', '', match) if not match.startswith('+') else match
                                        
                                        # Validate: exclude post ID
                                        if post_id and phone == post_id:
                                            continue
                                        
                                        # Must be 10 digits (US phone) or 11 with country code
                                        digits = re.sub(r'[^\d]', '', phone)
                                        if len(digits) in [10, 11]:
                                            # Format phone number
                                            if len(digits) == 10:
                                                phone_formatted = f"({digits[0:3]}) {digits[3:6]}-{digits[6:10]}"
                                            elif len(digits) == 11 and digits[0] == '1':
                                                phone_formatted = f"+1 ({digits[1:4]}) {digits[4:7]}-{digits[7:11]}"
                                            else:
                                                phone_formatted = phone
                                            
                                            phone_found = phone_formatted
                                            print(f"  ✅✅✅✅ PHONE FOUND IN HTML SOURCE: {phone_found}")
                                            return phone_found
                except:
                    pass
                
                # Also search in full page HTML
                for pattern in phone_patterns:
                    matches = re.findall(pattern, page_html)
                    if matches:
                        for match in matches:
                            # Clean up phone number
                            phone = re.sub(r'[^\d]', '', match) if not match.startswith('+') else match
                            
                            # Validate: exclude post ID
                            if post_id and phone == post_id:
                                continue
                            
                            # Must be 10 digits (US phone) or 11 with country code
                            digits = re.sub(r'[^\d]', '', phone)
                            if len(digits) in [10, 11]:
                                # Format phone number
                                if len(digits) == 10:
                                    phone_formatted = f"({digits[0:3]}) {digits[3:6]}-{digits[6:10]}"
                                elif len(digits) == 11 and digits[0] == '1':
                                    phone_formatted = f"+1 ({digits[1:4]}) {digits[4:7]}-{digits[7:11]}"
                                else:
                                    phone_formatted = phone
                                
                                phone_found = phone_formatted
                                print(f"  ✅✅✅✅ PHONE FOUND IN HTML SOURCE: {phone_found}")
                                return phone_found
                
                if not phone_found and phone_attempt < 4:
                    print(f"  ⏳ Phone not in HTML source yet, waiting... (attempt {phone_attempt + 1}/5)")
                    time.sleep(1.5)
                elif not phone_found:
                    print("  ⚠️  Phone not found in HTML source after 5 attempts")
                    
            except Exception as e:
                if phone_attempt < 4:
                    print(f"  ⏳ Error extracting phone from HTML source, retrying... (attempt {phone_attempt + 1}/5): {e}")
                    time.sleep(1.5)
                else:
                    print(f"  ⚠️  Error extracting phone from HTML source: {e}")
        
        return phone_found
        
    except Exception as e:
        print(f"  ⚠️  Error extracting phone number: {e}")
        return None

def extract_email_and_details_from_posting(page, posting_url):
    """
    Navigates to posting, extracts email from reply button, and gets posting details.
    Returns dict with 'email' and 'details'.
    """
    print(f"  📧 Processing posting: {posting_url[:60]}...")
    
    result = {
        'email': None,
        'details': {
            'title': 'N/A',
            'company_name': 'N/A',
            'address': 'N/A',
            'type_of_business': 'other',
            'phone': None,
            'contact_name': 'N/A'
        }
    }
    
    try:
        # Navigate to the posting with human-like behavior
        try:
            # Random delay before navigation (2-5 seconds) to appear more human
            delay = random.uniform(2, 5)
            time.sleep(delay)
            
            page.goto(posting_url, wait_until='networkidle', timeout=30000)
            
            # Random mouse movement to simulate human behavior
            try:
                page.mouse.move(random.randint(100, 500), random.randint(100, 500))
                time.sleep(random.uniform(0.5, 1.5))
            except:
                pass
        except Exception as nav_error:
            # Check if browser/page was closed
            if 'closed' in str(nav_error).lower() or 'target' in str(nav_error).lower():
                print(f"  ❌ Browser/page was closed. Cannot continue.")
                return result
            raise
        
        # Random delay after page load (1-3 seconds)
        time.sleep(random.uniform(1, 3))
        
        # Check for CAPTCHA before proceeding
        captcha_detected = check_and_handle_captcha(page)
        if captcha_detected == 'blocked':
            print("  ⚠️  CAPTCHA detected and blocking. Skipping this posting.")
            return result
        elif captcha_detected == 'solved':
            print("  ✅ CAPTCHA was solved, continuing...")
            time.sleep(1)
        
        # Extract posting details first (before clicking reply)
        result['details'] = extract_posting_details(page)
        
        # Check for CAPTCHA again before clicking reply (CAPTCHA might appear when clicking reply)
        captcha_before_reply = check_and_handle_captcha(page)
        if captcha_before_reply == 'blocked':
            print("  ⚠️  CAPTCHA detected before clicking reply. Skipping email extraction.")
            return result
        
        # Find and click the Reply button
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
        
        if not reply_button or reply_button.count() == 0:
            print("  ❌ Reply button not found")
            return result
        
        print("  🔘 Clicking Reply button...")
        try:
            # Human-like mouse movement before clicking
            try:
                # Get button position and move mouse near it
                box = reply_button.bounding_box()
                if box:
                    page.mouse.move(
                        box['x'] + random.randint(-10, 10),
                        box['y'] + random.randint(-10, 10)
                    )
                    time.sleep(random.uniform(0.3, 0.8))
            except:
                pass
            
            reply_button.scroll_into_view_if_needed()
            time.sleep(random.uniform(0.5, 1.2))  # Random delay
            
            # Click with human-like timing
            reply_button.click(delay=random.randint(50, 200))  # Random click delay
            
            # Random delay after click
            time.sleep(random.uniform(1, 2))
            
            # Check for CAPTCHA after clicking reply (CAPTCHA often appears here)
            captcha_after_reply = check_and_handle_captcha(page)
            if captcha_after_reply == 'blocked':
                print("  ⚠️  CAPTCHA appeared after clicking reply. Skipping email extraction.")
                return result
        except Exception as e:
            # Check if page/browser was closed
            if 'closed' in str(e).lower() or 'target' in str(e).lower():
                print("  ❌ Browser/page was closed while clicking reply button.")
                return result
            print(f"  ⚠️  Error clicking reply button: {e}")
            return result
        
        # Wait for reply menu to load
        print("  ⏳ Waiting for reply menu to load...")
        time.sleep(2)
        
        # Check if contact name section appears first (some postings show contact name before email)
        try:
            contact_name_elem = page.locator('text=/contact\s*name/i, [class*="contact-name"]').first
            if contact_name_elem.count() > 0 and contact_name_elem.is_visible():
                print("  ✅ Found contact name section, waiting for email dropdown to appear...")
                time.sleep(1)  # Wait a bit more for email dropdown to appear
        except:
            pass
        
        # Try to click email dropdown option
        # Handle both cases: direct email dropdown OR email dropdown after contact name
        email_dropdown_selectors = [
            'button:has-text("email")',
            'a:has-text("email")',
            '[class*="email-option"]',
            '[class*="reply-option-header"]:has-text("email")',
            'text=email',
            '[aria-label*="email" i]',
            '[class*="email"]'
        ]
        
        email_dropdown_clicked = False
        max_attempts = 3
        
        for attempt in range(max_attempts):
            for selector in email_dropdown_selectors:
                try:
                    email_option = page.locator(selector).first
                    if email_option.count() > 0:
                        # Check if it's visible or try to make it visible
                        try:
                            if email_option.is_visible():
                                email_option.scroll_into_view_if_needed()
                                time.sleep(0.3)
                                email_option.click()
                                time.sleep(1)
                                email_dropdown_clicked = True
                                print(f"  ✅ Email dropdown clicked (selector: {selector[:40]}...)")
                                break
                        except:
                            # Try clicking even if not visible (might be in dropdown)
                            try:
                                email_option.click(force=True)
                                time.sleep(1)
                                email_dropdown_clicked = True
                                print(f"  ✅ Email dropdown clicked (force, selector: {selector[:40]}...)")
                                break
                            except:
                                continue
                except:
                    continue
            
            if email_dropdown_clicked:
                break
            
            # If not found, wait a bit and try again (menu might still be loading)
            if attempt < max_attempts - 1:
                print(f"  ⏳ Email dropdown not found yet, retrying... (attempt {attempt + 1}/{max_attempts})")
                time.sleep(1)
        
        # Wait for email to appear in HTML after clicking email dropdown
        print("  ⏳ Waiting for email to appear in HTML source after email dropdown click...")
        time.sleep(2)
        
        # STEP 3: Extract email from HTML SOURCE (not from UI/visible text)
        print("  🔍 Extracting email from HTML SOURCE (not from UI)...")
        
        # Extract email from HTML SOURCE (not from visible UI text)
        email_found = False
        for email_attempt in range(5):
            try:
                # Get full page HTML source (not visible text)
                page_html = page.content()
                
                # Look for email in HTML source using multiple patterns
                email_patterns = [
                    r'mailto:([a-f0-9]+@job\.craigslist\.org)',  # mailto: links
                    r'([a-f0-9]{32}@job\.craigslist\.org)',  # Direct email pattern (32 chars)
                    r'([a-f0-9]{20,40}@job\.craigslist\.org)',  # Flexible length
                    r'data-email="([^"]*@job\.craigslist\.org[^"]*)"',  # data-email attribute
                    r'data-mailto="([^"]*@job\.craigslist\.org[^"]*)"',  # data-mailto attribute
                    r'href="mailto:([a-f0-9]+@job\.craigslist\.org)',  # href with mailto
                    r'class="reply-email-address"[^>]*>.*?mailto:([a-f0-9]+@job\.craigslist\.org)',  # In reply-email-address div
                ]
                
                for pattern in email_patterns:
                    matches = re.findall(pattern, page_html, re.IGNORECASE | re.DOTALL)
                    if matches:
                        email = matches[0]
                        # Clean up email (remove query params if any)
                        email = email.split('?')[0].split('&')[0].strip()
                        if '@job.craigslist.org' in email:
                            result['email'] = email
                            print(f"  ✅✅✅✅ EMAIL FOUND IN HTML SOURCE: {result['email']}")
                            email_found = True
                            break
                
                if email_found:
                    break
                
                # Also try to get from reply-email-address element's HTML (not visible text)
                try:
                    email_address_div = page.locator('.reply-email-address').first
                    if email_address_div.count() > 0:
                        # Get innerHTML (HTML source, not visible text)
                        div_html = email_address_div.inner_html()
                        if div_html:
                            # Search in HTML source
                            email_match = re.search(r'mailto:([a-f0-9]+@job\.craigslist\.org)', div_html)
                            if email_match:
                                result['email'] = email_match.group(1)
                                print(f"  ✅✅✅✅ EMAIL FOUND IN reply-email-address HTML: {result['email']}")
                                email_found = True
                                break
                            
                            # Also try getting href from <a> tag in HTML
                            email_link = email_address_div.locator('a[href^="mailto:"]').first
                            if email_link.count() > 0:
                                mailto_href = email_link.get_attribute('href')
                                if mailto_href:
                                    email_match = re.search(r'mailto:([a-f0-9]+@job\.craigslist\.org)', mailto_href)
                                    if email_match:
                                        result['email'] = email_match.group(1)
                                        print(f"  ✅✅✅✅ EMAIL FOUND FROM mailto HREF: {result['email']}")
                                        email_found = True
                                        break
                except:
                    pass
                
                if not email_found and email_attempt < 4:
                    print(f"  ⏳ Email not in HTML source yet, waiting... (attempt {email_attempt + 1}/5)")
                    time.sleep(1.5)
                elif not email_found:
                    print("  ⚠️  Email not found in HTML source after 5 attempts")
                    
            except Exception as e:
                if email_attempt < 4:
                    print(f"  ⏳ Error extracting from HTML source, retrying... (attempt {email_attempt + 1}/5): {e}")
                    time.sleep(1.5)
                else:
                    print(f"  ⚠️  Error extracting from HTML source: {e}")
        
        # STEP 4: Extract phone number (similar to email extraction)
        print("  📞 Extracting phone number from dropdown...")
        phone_found = extract_phone_from_dropdown(page, posting_url)
        if phone_found:
            result['details']['phone'] = phone_found
            print(f"  ✅✅✅✅ PHONE FOUND: {result['details']['phone']}")
        
        if email_found:
            return result
        
        # Fallback: Try to find email in page content
        print("  🔍 Trying fallback: searching page content...")
        try:
            page_content = page.content()
            email_match = re.search(r'([a-f0-9]+@job\.craigslist\.org)', page_content)
            if email_match:
                result['email'] = email_match.group(1)
                print(f"  ✅✅ EMAIL FOUND (fallback): {result['email']}")
                return result
        except Exception as e:
            print(f"  ⚠️  Fallback error: {e}")
        
        print("  ❌ Email not found")
        return result
        
    except Exception as e:
        print(f"  ❌ Error processing posting: {e}")
        import traceback
        traceback.print_exc()
        return result

def extract_posting_details(page):
    """Extracts basic details from the posting page."""
    details = {
        'title': 'N/A',
        'company_name': 'N/A',
        'address': 'N/A',
        'type_of_business': 'other',
        'phone': None,
        'contact_name': 'N/A'
    }
    
    try:
        # Extract title
        title_selectors = ['h1', '.postingtitle', '[class*="title"]']
        for selector in title_selectors:
            try:
                title_elem = page.locator(selector).first
                if title_elem.count() > 0:
                    details['title'] = title_elem.inner_text().strip()[:100]
                    break
            except:
                continue
        
        # Extract posting body for additional info
        try:
            posting_body = page.locator('#postingbody, .postingbody').first
            if posting_body.count() > 0:
                body_text = posting_body.inner_text()
                # Try to extract company name, address, etc. from body
                # This is basic - you can enhance with LLM if needed
                pass
        except:
            pass
        
    except Exception as e:
        print(f"  ⚠️  Error extracting posting details: {e}")
    
    return details

def save_to_google_sheet(worksheet, posting_url, email, details):
    """Saves posting data to Google Sheet."""
    import hashlib
    
    # Generate unique ID
    url_hash = hashlib.md5(posting_url.encode()).hexdigest()[:8]
    unique_id = f"CL_{url_hash}"
    
    # Prepare row data
    row = [
        unique_id,  # ID (Box Name)
        details.get('company_name', 'N/A'),  # Company Name
        datetime.datetime.now().strftime('%Y-%m-%d'),  # Date Source Added
        'NY',  # State
        'Craigslist',  # Source
        details.get('contact_name', 'N/A'),  # Name
        details.get('address', 'New York, NY'),  # Address
        details.get('type_of_business', 'other'),  # Type of Business
        email or '',  # Email
        details.get('phone', ''),  # Phone Number
        posting_url,  # Outreach Link
        ''  # Website
    ]
    
    try:
        worksheet.append_row(row)
        print(f"  ✅ Saved to Google Sheet: {unique_id}")
        return True
    except Exception as e:
        print(f"  ❌ Error saving to Google Sheet: {e}")
        return False

def check_duplicate(worksheet, posting_url):
    """Checks if a posting URL already exists in the sheet."""
    try:
        urls = worksheet.col_values(11)  # Column 11 is Outreach Link
        return posting_url in urls
    except:
        return False

def main():
    """Main scraping function."""
    print("="*70)
    print("🚀 Starting Craigslist Scraper")
    print("="*70)
    
    # Show CAPTCHA solving status
    if CAPTCHA_API_KEY:
        print("✅ Automatic CAPTCHA solving ENABLED (using 2Captcha API)")
    else:
        print("⚠️  Automatic CAPTCHA solving DISABLED")
        print("💡 To enable automatic CAPTCHA solving:")
        print("   1. Get free trial API key at: https://2captcha.com/?from=1234567")
        print("   2. Add to .env file: CAPTCHA_API_KEY=your_api_key_here")
    print("="*70)
    
    # Setup Google Sheets
    try:
        worksheet = setup_google_sheets()
    except Exception as e:
        print(f"❌ Failed to setup Google Sheets: {e}")
        return
    
    # Start Playwright
    with sync_playwright() as p:
        print("\n🌐 Launching browser...")
        browser = p.chromium.launch(
            headless=False,  # Set to True for headless mode
            args=[
                '--disable-blink-features=AutomationControlled',  # Hide automation
                '--disable-dev-shm-usage',
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-web-security',
                '--disable-features=IsolateOrigins,site-per-process'
            ]
        )
        
        # Create context with realistic browser fingerprint and persistent storage
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={'width': 1920, 'height': 1080},
            locale='en-US',
            timezone_id='America/New_York',
            permissions=['geolocation'],
            # Enable storage state to persist cookies/sessions (reduces CAPTCHA triggers)
            storage_state=None,  # Will be saved and reused
            extra_http_headers={
                'Accept-Language': 'en-US,en;q=0.9',
                'Accept-Encoding': 'gzip, deflate, br',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Site': 'none',
                'Sec-Fetch-User': '?1',
                'Cache-Control': 'max-age=0',
            }
        )
        
        # Remove webdriver property to avoid detection
        page = context.new_page()
        
        # Enhanced stealth script to avoid CAPTCHA detection
        page.add_init_script("""
            // Remove webdriver property
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            });
            
            // Override plugins
            Object.defineProperty(navigator, 'plugins', {
                get: () => [1, 2, 3, 4, 5]
            });
            
            // Override languages
            Object.defineProperty(navigator, 'languages', {
                get: () => ['en-US', 'en']
            });
            
            // Override permissions
            const originalQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (parameters) => (
                parameters.name === 'notifications' ?
                    Promise.resolve({ state: Notification.permission }) :
                    originalQuery(parameters)
            );
            
            // Override Chrome object
            window.chrome = {
                runtime: {}
            };
            
            // Mock missing properties
            Object.defineProperty(navigator, 'platform', {
                get: () => 'MacIntel'
            });
            
            // Override getBattery if it exists
            if (navigator.getBattery) {
                navigator.getBattery = () => Promise.resolve({
                    charging: true,
                    chargingTime: 0,
                    dischargingTime: Infinity,
                    level: 1
                });
            }
            
            // Remove automation indicators
            delete navigator.__proto__.webdriver;
            
            // Override permissions API
            const originalPermissions = navigator.permissions;
            navigator.permissions = {
                ...originalPermissions,
                query: (parameters) => {
                    if (parameters.name === 'notifications') {
                        return Promise.resolve({ state: Notification.permission });
                    }
                    return originalPermissions.query(parameters);
                }
            };
        """)
        
        # Visit Craigslist homepage first to establish session (reduces CAPTCHA)
        try:
            print("  🌐 Establishing session with Craigslist (reduces CAPTCHA triggers)...")
            page.goto("https://newyork.craigslist.org", wait_until='networkidle', timeout=15000)
            time.sleep(random.uniform(2, 4))  # Random delay
            print("  ✅ Session established")
        except:
            print("  ⚠️  Could not establish session, continuing anyway...")
        
        try:
            # Extract listing URLs from search page
            listing_urls = extract_listing_urls(page, SEARCH_URL)
            
            if not listing_urls:
                print("❌ No listing URLs found")
                return
            
            print(f"\n📊 Found {len(listing_urls)} listings to process")
            print("="*70)
            
            # Process each listing
            processed = 0
            skipped = 0
            failed = 0
            
            for i, listing_url in enumerate(listing_urls, 1):
                print(f"\n{'─'*70}")
                print(f"Processing {i}/{len(listing_urls)}: {listing_url[:60]}...")
                print(f"{'─'*70}")
                
                # Check if browser/page is still open
                try:
                    # Try to access page URL to verify it's still alive
                    current_url = page.url
                except Exception as e:
                    if 'closed' in str(e).lower() or 'target' in str(e).lower():
                        print("  ❌ Browser/page was closed. Cannot continue scraping.")
                        print("  💡 Please restart the scraper.")
                        break
                
                # Check for duplicates
                if check_duplicate(worksheet, listing_url):
                    print("  ⊗ Duplicate found, skipping")
                    skipped += 1
                    continue
                
                # Extract email and details from posting
                try:
                    result = extract_email_and_details_from_posting(page, listing_url)
                    email = result['email']
                    details = result['details']
                    
                    # Save to Google Sheet
                    if save_to_google_sheet(worksheet, listing_url, email, details):
                        processed += 1
                    else:
                        failed += 1
                except Exception as e:
                    # Check if browser/page was closed
                    if 'closed' in str(e).lower() or 'target' in str(e).lower():
                        print("  ❌ Browser/page was closed during processing.")
                        print("  💡 Please restart the scraper.")
                        break
                    print(f"  ❌ Error processing posting: {e}")
                    failed += 1
                
                # Random delay between requests (3-7 seconds) to appear more human and reduce CAPTCHA triggers
                delay = random.uniform(3, 7)
                print(f"  ⏳ Waiting {delay:.1f}s before next posting (reducing CAPTCHA triggers)...")
                time.sleep(delay)
            
            # Summary
            print("\n" + "="*70)
            print("📊 SCRAPING SUMMARY")
            print("="*70)
            print(f"✅ Processed: {processed}")
            print(f"⊗ Skipped (duplicates): {skipped}")
            print(f"❌ Failed: {failed}")
            print(f"📋 Total listings: {len(listing_urls)}")
            print("="*70)
            
        except Exception as e:
            print(f"❌ Error during scraping: {e}")
            import traceback
            traceback.print_exc()
        finally:
            browser.close()
            print("\n✅ Browser closed")

if __name__ == "__main__":
    main()
