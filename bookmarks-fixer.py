#!/usr/bin/env python3
"""
BookmarkRancher - Consolidates bookmarks from Firefox, Edge, and Vivaldi,
extracts visit counts, and sends to Grok-4 via Poe.com API for cleaning and categorization.

Enhanced with Rich progress indicators, multithreading, and comprehensive error handling.
"""

import sqlite3
import json
import os
import pathlib
import sys
import requests
import threading
import time
import html
import urllib.parse
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

# Configure Windows console for UTF-8 if available
if sys.platform == 'win32':
    try:
        # Try to set UTF-8 encoding for Windows console
        import codecs
        sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
        sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')
    except:
        pass

try:
    from rich.console import Console
    from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn, TaskID
    from rich.panel import Panel
    from rich.table import Table
    from rich import box
    from rich.text import Text
    from rich.live import Live
except ImportError:
    print("Error: rich library is required. Install with: pip install rich")
    sys.exit(1)


# ============================================================================
# Global Console and Statistics
# ============================================================================

# Configure console with safe encoding for Windows
console = Console(force_terminal=True, legacy_windows=False)
stats = {
    'start_time': None,
    'end_time': None,
    'firefox': {'found': False, 'bookmarks': 0, 'errors': []},
    'edge': {'found': False, 'bookmarks': 0, 'errors': []},
    'vivaldi': {'found': False, 'bookmarks': 0, 'errors': []},
    'total_collected': 0,
    'total_unique': 0,
    'duplicates_removed': 0,
    'api_call': {'success': False, 'error': None, 'duration': 0}
}


# ============================================================================
# Step 1: Locate Browser Profile Paths
# ============================================================================

def find_firefox_profile() -> Tuple[Optional[pathlib.Path], List[str]]:
    """Find Firefox profile directory with places.sqlite database."""
    errors = []
    appdata = os.getenv('APPDATA')
    if not appdata:
        errors.append("APPDATA environment variable not set")
        return None, errors
    
    firefox_profiles_dir = pathlib.Path(appdata) / 'Mozilla' / 'Firefox' / 'Profiles'
    if not firefox_profiles_dir.exists():
        errors.append(f"Firefox profiles directory not found: {firefox_profiles_dir}")
        return None, errors
    
    # Look for profiles with places.sqlite (more reliable than name pattern)
    all_profiles = list(firefox_profiles_dir.iterdir())
    profiles_with_db = []
    
    for profile in all_profiles:
        if profile.is_dir():
            db_file = profile / 'places.sqlite'
            if db_file.exists():
                profiles_with_db.append((profile, db_file.stat().st_size))
    
    if profiles_with_db:
        # Sort by size (largest first, likely the active one)
        profiles_with_db.sort(key=lambda x: x[1], reverse=True)
        profile_path = profiles_with_db[0][0]
        return profile_path, errors
    
    # Fallback: Look for .default-release folder by name
    for profile_dir in firefox_profiles_dir.iterdir():
        if profile_dir.is_dir() and '.default-release' in profile_dir.name:
            return profile_dir, []
    
    errors.append(f"No profile with places.sqlite found in {firefox_profiles_dir}")
    errors.append(f"Available profiles: {[p.name for p in all_profiles if p.is_dir()]}")
    return None, errors


def find_edge_profile() -> Tuple[Optional[pathlib.Path], List[str]]:
    """Find Edge profile path."""
    errors = []
    localappdata = os.getenv('LOCALAPPDATA')
    if not localappdata:
        errors.append("LOCALAPPDATA environment variable not set")
        return None, errors
    
    edge_profile = pathlib.Path(localappdata) / 'Microsoft' / 'Edge' / 'User Data' / 'Default'
    if not edge_profile.exists():
        errors.append(f"Edge profile not found: {edge_profile}")
        return None, errors
    
    return edge_profile, []


def find_vivaldi_profile() -> Tuple[Optional[pathlib.Path], List[str]]:
    """Find Vivaldi profile path."""
    errors = []
    localappdata = os.getenv('LOCALAPPDATA')
    if not localappdata:
        errors.append("LOCALAPPDATA environment variable not set")
        return None, errors
    
    vivaldi_profile = pathlib.Path(localappdata) / 'Vivaldi' / 'User Data' / 'Default'
    if not vivaldi_profile.exists():
        errors.append(f"Vivaldi profile not found: {vivaldi_profile}")
        return None, errors
    
    return vivaldi_profile, []


# ============================================================================
# Step 2 & 3: Extract Firefox Bookmarks & Visits
# ============================================================================

def extract_firefox_bookmarks(profile_path: pathlib.Path, progress: Progress, task_id: TaskID) -> Tuple[List[Dict[str, any]], List[str]]:
    """Extract bookmarks and visit counts from Firefox places.sqlite with retry logic."""
    errors = []
    bookmarks = []
    
    places_db = profile_path / 'places.sqlite'
    if not places_db.exists():
        errors.append(f"Firefox places.sqlite not found at {places_db}")
        progress.update(task_id, completed=100)
        return bookmarks, errors
    
    # Try multiple strategies to access the database
    conn = None
    max_retries = 3
    retry_delay = 1.0
    temp_db_path = None  # Track temp file for cleanup
    
    for attempt in range(max_retries):
        try:
            progress.update(task_id, description=f"[cyan]Connecting to Firefox database (attempt {attempt + 1}/{max_retries})...")
            
            # Strategy 1: Try read-only connection with timeout
            if attempt == 0:
                # Try normal connection first
                conn = sqlite3.connect(str(places_db), timeout=5.0)
            elif attempt == 1:
                # Try with read-only mode by copying to temp location
                import tempfile
                import shutil
                try:
                    original_db = places_db
                    temp_db_path = pathlib.Path(tempfile.gettempdir()) / f"firefox_places_{os.getpid()}.sqlite"
                    progress.update(task_id, description="[cyan]Copying Firefox database to temp location...")
                    shutil.copy2(str(original_db), str(temp_db_path))
                    conn = sqlite3.connect(str(temp_db_path), timeout=5.0)
                    places_db = temp_db_path  # Update for cleanup later
                except Exception as copy_error:
                    errors.append(f"Failed to copy database: {copy_error}")
                    if temp_db_path and temp_db_path.exists():
                        try:
                            temp_db_path.unlink()
                        except:
                            pass
                    if attempt < max_retries - 1:
                        time.sleep(retry_delay)
                        places_db = profile_path / 'places.sqlite'  # Reset to original
                        continue
                    else:
                        raise
            else:
                # Final attempt: Try with WAL mode disabled
                conn = sqlite3.connect(str(places_db), timeout=10.0)
                # Disable WAL mode if possible
                try:
                    conn.execute("PRAGMA journal_mode=DELETE")
                except:
                    pass
            
            # Set connection to read-only if possible
            try:
                conn.execute("PRAGMA query_only=1")
            except:
                pass
            
            cursor = conn.cursor()
            
            progress.update(task_id, description="[cyan]Querying Firefox bookmarks...")
            # Query to get bookmarks with visit counts
            query = """
            SELECT p.url, p.title, p.visit_count
            FROM moz_bookmarks AS b
            JOIN moz_places AS p ON b.fk = p.id
            WHERE b.type = 1
            """
            
            cursor.execute(query)
            results = cursor.fetchall()
            
            progress.update(task_id, total=len(results), description="[cyan]Processing Firefox bookmarks...")
            
            for idx, (url, title, visit_count) in enumerate(results, 1):
                if url:  # Only add if URL exists
                    bookmarks.append({
                        'url': url,
                        'name': title or url,  # Use URL as fallback if title is None
                        'visit_count': visit_count or 0
                    })
                progress.update(task_id, advance=1)
            
            conn.close()
            
            # Clean up temp file if we created one
            if temp_db_path and temp_db_path.exists():
                try:
                    temp_db_path.unlink()
                except:
                    pass
            
            progress.update(task_id, completed=100, description="[green][OK] Firefox extraction complete")
            break  # Success, exit retry loop
            
        except sqlite3.OperationalError as e:
            if conn:
                try:
                    conn.close()
                except:
                    pass
            
            # Clean up temp file if it exists
            if temp_db_path and temp_db_path.exists():
                try:
                    temp_db_path.unlink()
                    temp_db_path = None
                except:
                    pass
            
            # Reset to original database path
            places_db = profile_path / 'places.sqlite'
            
            if 'locked' in str(e).lower() or 'database is locked' in str(e):
                if attempt < max_retries - 1:
                    errors.append(f"Database locked (attempt {attempt + 1}/{max_retries}), retrying...")
                    progress.update(task_id, description=f"[yellow][!] Firefox database locked, retrying ({attempt + 1}/{max_retries})...")
                    time.sleep(retry_delay)
                    retry_delay *= 2  # Exponential backoff
                    continue
                else:
                    errors.append("Database is locked after all retry attempts - Please close Firefox before running this script")
                    progress.update(task_id, description="[red][ERROR] Firefox database locked after retries")
                    return bookmarks, errors
            else:
                errors.append(f"SQLite operational error: {e}")
                progress.update(task_id, description="[red][ERROR] Firefox database error")
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
                    continue
                else:
                    return bookmarks, errors
        except Exception as e:
            if conn:
                try:
                    conn.close()
                except:
                    pass
            
            # Clean up temp file if it exists
            if temp_db_path and temp_db_path.exists():
                try:
                    temp_db_path.unlink()
                    temp_db_path = None
                except:
                    pass
            
            # Reset to original database path
            places_db = profile_path / 'places.sqlite'
            
            errors.append(f"Unexpected error: {type(e).__name__}: {e}")
            progress.update(task_id, description="[red][ERROR] Firefox extraction failed")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                continue
            else:
                return bookmarks, errors
    
    return bookmarks, errors


# ============================================================================
# Step 4 & 5: Extract Edge/Vivaldi Bookmarks & Visits (Chromium Way)
# ============================================================================

def extract_chromium_bookmarks(profile_path: pathlib.Path, browser_name: str, 
                               progress: Progress, task_id: TaskID) -> Tuple[List[Dict[str, any]], List[str]]:
    """Extract bookmarks and visit counts from Chromium-based browsers (Edge/Vivaldi)."""
    errors = []
    bookmarks_file = profile_path / 'Bookmarks'
    history_db = profile_path / 'History'
    
    if not bookmarks_file.exists():
        errors.append(f"{browser_name} Bookmarks file not found at {bookmarks_file}")
        progress.update(task_id, completed=100, description=f"[red][ERROR] {browser_name} Bookmarks file missing")
        return [], errors
    
    progress.update(task_id, description=f"[cyan]Reading {browser_name} Bookmarks JSON...")
    bookmark_entries, json_errors = extract_bookmarks_from_json(bookmarks_file, browser_name, history_db, progress, task_id)
    errors.extend(json_errors)
    
    return bookmark_entries, errors


def extract_bookmarks_from_json(bookmarks_file: pathlib.Path, browser_name: str, 
                                 history_db: Optional[pathlib.Path],
                                 progress: Progress, task_id: TaskID) -> Tuple[List[Dict[str, any]], List[str]]:
    """Extract bookmark entries from Chromium Bookmarks JSON file."""
    errors = []
    bookmarks = []
    
    try:
        with open(bookmarks_file, 'r', encoding='utf-8') as f:
            bookmarks_data = json.load(f)
    except json.JSONDecodeError as e:
        errors.append(f"Invalid JSON in {browser_name} Bookmarks file: {e}")
        progress.update(task_id, completed=100, description=f"[red][ERROR] {browser_name} JSON parse error")
        return bookmarks, errors
    except Exception as e:
        errors.append(f"Error reading {browser_name} Bookmarks file: {type(e).__name__}: {e}")
        progress.update(task_id, completed=100, description=f"[red][ERROR] {browser_name} file read error")
        return bookmarks, errors
    
    progress.update(task_id, description=f"[cyan]Parsing {browser_name} bookmark structure...")
    
    # Recursively extract bookmarks from the JSON structure
    def extract_from_node(node, depth=0):
        """Recursively extract bookmarks from a node in the JSON structure."""
        if not isinstance(node, dict):
            return
        
        # If this is a bookmark entry (type: 'url')
        if node.get('type') == 'url':
            url = node.get('url', '')
            name = node.get('name', url)
            if url:
                bookmarks.append({
                    'url': url,
                    'name': name,
                    'visit_count': 0  # Will be updated from History DB
                })
        
        # Recursively process children
        if 'children' in node:
            for child in node['children']:
                extract_from_node(child, depth + 1)
    
    # Process roots (bookmark_bar, other, synced)
    if 'roots' in bookmarks_data:
        for root_key in ['bookmark_bar', 'other', 'synced']:
            if root_key in bookmarks_data['roots']:
                extract_from_node(bookmarks_data['roots'][root_key])
    
    progress.update(task_id, total=len(bookmarks), description=f"[cyan]Querying {browser_name} visit counts...")
    
    # Now get visit counts from History database
    if history_db and history_db.exists():
        try:
            conn = sqlite3.connect(str(history_db))
            cursor = conn.cursor()
            
            # Update visit counts for each bookmark
            for idx, bookmark in enumerate(bookmarks, 1):
                url = bookmark['url']
                try:
                    cursor.execute("SELECT visit_count, title FROM urls WHERE url = ?", (url,))
                    result = cursor.fetchone()
                    if result:
                        visit_count, title = result
                        bookmark['visit_count'] = visit_count or 0
                        # Optionally update name with title from history if name is generic
                        if title and (not bookmark['name'] or bookmark['name'] == url):
                            bookmark['name'] = title
                except sqlite3.OperationalError as e:
                    if 'locked' in str(e).lower() or 'database is locked' in str(e):
                        errors.append(f"{browser_name} History database is locked - Please close {browser_name}")
                        conn.close()
                        progress.update(task_id, completed=100, description=f"[red][ERROR] {browser_name} database locked")
                        return bookmarks, errors
                    # Continue with visit_count = 0 if query fails
                    pass
                except Exception as e:
                    # Continue with visit_count = 0 if query fails
                    pass
                
                progress.update(task_id, advance=1)
            
            conn.close()
            progress.update(task_id, completed=100, description=f"[green][OK] {browser_name} extraction complete")
            
        except sqlite3.OperationalError as e:
            if 'locked' in str(e).lower() or 'database is locked' in str(e):
                errors.append(f"{browser_name} History database is locked - Please close {browser_name}")
                progress.update(task_id, completed=100, description=f"[red][ERROR] {browser_name} database locked")
            else:
                errors.append(f"Could not read {browser_name} History database: {e}")
                progress.update(task_id, completed=100, description=f"[yellow][!] {browser_name} history unavailable")
        except Exception as e:
            errors.append(f"Error reading {browser_name} History database: {type(e).__name__}: {e}")
            progress.update(task_id, completed=100, description=f"[yellow][!] {browser_name} history unavailable")
    else:
        if history_db:
            errors.append(f"{browser_name} History database not found at {history_db}")
        progress.update(task_id, completed=100, description=f"[yellow][!] {browser_name} (no history)")
    
    return bookmarks, errors


# ============================================================================
# Step 6: Consolidate and De-duplicate Data
# ============================================================================

def deduplicate_bookmarks(bookmarks: List[Dict[str, any]], progress: Progress, task_id: TaskID) -> Tuple[List[Dict[str, any]], int]:
    """
    De-duplicate bookmarks by URL. If duplicates exist, keep the one with highest visit_count.
    Returns (deduplicated_list, duplicates_removed_count)
    """
    progress.update(task_id, total=len(bookmarks), description="[cyan]De-duplicating bookmarks...")
    url_map = {}  # url -> bookmark with highest visit_count
    duplicates_removed = 0
    
    for idx, bookmark in enumerate(bookmarks, 1):
        url = bookmark['url']
        visit_count = bookmark.get('visit_count', 0) or 0
        
        if url not in url_map:
            url_map[url] = bookmark
        else:
            duplicates_removed += 1
            # Keep the one with higher visit_count
            existing_visit_count = url_map[url].get('visit_count', 0) or 0
            if visit_count > existing_visit_count:
                url_map[url] = bookmark
        
        progress.update(task_id, advance=1)
    
    progress.update(task_id, completed=100, description="[green][OK] De-duplication complete")
    return list(url_map.values()), duplicates_removed


# ============================================================================
# Step 6.5: URL Validation
# ============================================================================

def check_url_alive(url: str, timeout: int = 5) -> Tuple[bool, Optional[str]]:
    """Check if a URL is alive/accessible. Returns (is_alive, error_message)."""
    try:
        # Skip special URLs
        if url.startswith('place:') or url.startswith('javascript:') or not url.startswith('http'):
            return True, None  # Consider special URLs as "alive" to keep them
        
        # Use HEAD request first (faster), fallback to GET if HEAD not supported
        response = requests.head(url, timeout=timeout, allow_redirects=True, 
                                 headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'})
        if response.status_code < 400:
            return True, None
        # Try GET if HEAD failed
        response = requests.get(url, timeout=timeout, allow_redirects=True, 
                               headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'},
                               stream=True)
        if response.status_code < 400:
            return True, None
        return False, f"HTTP {response.status_code}"
    except requests.exceptions.Timeout:
        return False, "Timeout"
    except requests.exceptions.ConnectionError:
        return False, "Connection error"
    except requests.exceptions.TooManyRedirects:
        return False, "Too many redirects"
    except requests.exceptions.RequestException as e:
        return False, f"Request error: {str(e)}"
    except Exception as e:
        return False, f"Unexpected error: {type(e).__name__}"


def validate_bookmarks(bookmarks: List[Dict[str, any]], progress: Progress, task_id: TaskID, 
                       max_workers: int = 10) -> Tuple[List[Dict[str, any]], int]:
    """
    Check all bookmarks to see if URLs are alive. Remove dead ones.
    Returns (alive_bookmarks, dead_count).
    """
    progress.update(task_id, total=len(bookmarks), description="[cyan]Validating URLs...")
    
    alive_bookmarks = []
    dead_count = 0
    
    def check_one(bookmark: Dict[str, any]) -> Tuple[Dict[str, any], bool, Optional[str]]:
        url = bookmark.get('url', '')
        if not url or url.startswith('place:'):
            # Skip special URLs like place: bookmarks
            return bookmark, True, None
        
        is_alive, error = check_url_alive(url)
        return bookmark, is_alive, error
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(check_one, bm): bm for bm in bookmarks}
        
        completed = 0
        for future in as_completed(futures):
            bookmark, is_alive, error = future.result()
            completed += 1
            
            if is_alive:
                alive_bookmarks.append(bookmark)
            else:
                dead_count += 1
            
            progress.update(task_id, advance=1, 
                          description=f"[cyan]Validating URLs... ({completed}/{len(bookmarks)}, {dead_count} dead)")
    
    progress.update(task_id, completed=100, description="[green][OK] URL validation complete")
    return alive_bookmarks, dead_count


# ============================================================================
# Step 7: HTML Bookmarks Generation
# ============================================================================

def generate_html_bookmarks(bookmarks: List[Dict[str, any]], output_path: pathlib.Path, 
                            toolbar_count: int = 20) -> None:
    """
    Generate an HTML bookmarks file in standard format.
    Most visited bookmarks go into "Bookmarks Toolbar" folder.
    """
    # Sort by visit_count descending
    sorted_bookmarks = sorted(bookmarks, key=lambda x: x.get('visit_count', 0) or 0, reverse=True)
    
    # Split into toolbar (most visited) and other bookmarks
    toolbar_bookmarks = sorted_bookmarks[:toolbar_count]
    other_bookmarks = sorted_bookmarks[toolbar_count:]
    
    # Organize other bookmarks by category (if we have categorized data from API)
    # For now, just put them in "Other Bookmarks"
    
    html_content = ['<!DOCTYPE NETSCAPE-Bookmark-file-1>']
    html_content.append('<!-- This is an automatically generated file.')
    html_content.append('     It will be read and overwritten.')
    html_content.append('     DO NOT EDIT! -->')
    html_content.append('<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">')
    html_content.append('<TITLE>Bookmarks</TITLE>')
    html_content.append('<H1>Bookmarks</H1>')
    html_content.append('<DL><p>')
    
    # Bookmarks Toolbar (most visited)
    if toolbar_bookmarks:
        html_content.append('    <DT><H3 ADD_DATE="{}" LAST_MODIFIED="{}" PERSONAL_TOOLBAR_FOLDER="true">Bookmarks Toolbar</H3>'.format(
            int(time.time()), int(time.time())))
        html_content.append('    <DL><p>')
        
        for bm in toolbar_bookmarks:
            url = html.escape(bm.get('url', ''))
            name = html.escape(bm.get('name', url) or url)
            add_date = int(time.time())
            last_modified = int(time.time())
            
            html_content.append('        <DT><A HREF="{}" ADD_DATE="{}" LAST_MODIFIED="{}">{}</A>'.format(
                url, add_date, last_modified, name))
        
        html_content.append('    </DL><p>')
    
    # Other Bookmarks
    if other_bookmarks:
        html_content.append('    <DT><H3 ADD_DATE="{}" LAST_MODIFIED="{}">Other Bookmarks</H3>'.format(
            int(time.time()), int(time.time())))
        html_content.append('    <DL><p>')
        
        for bm in other_bookmarks:
            url = html.escape(bm.get('url', ''))
            name = html.escape(bm.get('name', url) or url)
            add_date = int(time.time())
            last_modified = int(time.time())
            
            html_content.append('        <DT><A HREF="{}" ADD_DATE="{}" LAST_MODIFIED="{}">{}</A>'.format(
                url, add_date, last_modified, name))
        
        html_content.append('    </DL><p>')
    
    html_content.append('</DL><p>')
    
    # Write to file
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(html_content))


# ============================================================================
# Step 8: Poe.com API Implementation
# ============================================================================

def call_poe_api(prompt: str, api_key: Optional[str] = None, model: Optional[str] = None,
                 progress: Optional[Progress] = None, task_id: Optional[TaskID] = None) -> Tuple[Optional[str], Optional[str]]:
    """
    Call Poe.com API to send prompt to Grok-4-Fast-Reasoning.
    
    Based on the PoeClient implementation from ChocoTaco/scripts/ai/ravenmaven_client.py.
    Uses OPENAI_API_KEY, OPENAI_BASE_URL, and OPENAI_MODEL environment variables.
    Default model is Grok-4-Fast-Reasoning with 2M token context window.
    
    Args:
        prompt: The complete prompt to send (including system and user prompts)
        api_key: API key for Poe.com (defaults to OPENAI_API_KEY env var)
        model: Model to use (defaults to OPENAI_MODEL env var or "Grok-4-Fast-Reasoning")
        progress: Optional Rich Progress object for status updates
        task_id: Optional TaskID for progress updates
    
    Returns:
        Tuple of (response_text, error_message). One will be None.
    """
    start_time = time.time()
    
    if progress and task_id:
        progress.update(task_id, description="[cyan]Initializing API connection...")
    
    # Get API key from environment variable (matching PoeClient implementation)
    if api_key is None:
        api_key = os.getenv('OPENAI_API_KEY')
    
    if not api_key:
        error_msg = "OPENAI_API_KEY environment variable not set"
        if progress and task_id:
            progress.update(task_id, completed=100, description="[red][ERROR] API key missing")
        return None, error_msg
    
    # Get base URL from environment variable (matching PoeClient implementation)
    base_url = os.getenv('OPENAI_BASE_URL', 'https://api.poe.com')
    base_url = base_url.rstrip('/')
    if base_url.endswith('/v1'):
        base_url = base_url[:-3]
    
    # Get model from environment variable or use default
    # Grok-4-Fast-Reasoning has 2M token context window
    if model is None:
        model = os.getenv('OPENAI_MODEL', 'Grok-4-Fast-Reasoning')
    
    # Build endpoint URL (matching PoeClient implementation)
    url = f"{base_url}/v1/chat/completions"
    
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    
    # Format for Grok-4 via Poe.com (matching PoeClient send_message implementation)
    payload = {
        "model": model,
        # Use system + user messages format (OpenAI-compatible)
        # Note: Some Poe.com models may prefer single user message, but this format is standard
        "messages": [
            {
                "role": "system",
                "content": "You are an expert data organizer and librarian, specializing in cleaning, categorizing, and structuring large lists of web bookmarks. Your goal is to take a raw, potentially messy list and return a perfectly clean, categorized JSON structure."
            },
            {
                "role": "user",
                "content": prompt
            }
        ],
        "temperature": 0.3,
        "max_tokens": 8000  # Increased for Grok-4-Fast-Reasoning's larger context window
    }
    
    if progress and task_id:
        progress.update(task_id, description=f"[cyan]Sending request to {model} via Poe.com API...")
    
    try:
        # Use longer timeout matching PoeClient (30 minutes / 1800 seconds)
        response = requests.post(url, headers=headers, json=payload, timeout=1800)
        
        if progress and task_id:
            progress.update(task_id, description="[cyan]Processing API response...")
        
        response.raise_for_status()
        
        result = response.json()
        
        # Extract the message content from the response (matching PoeClient implementation)
        if 'choices' in result and len(result['choices']) > 0:
            response_text = result['choices'][0]['message']['content']
            duration = time.time() - start_time
            if progress and task_id:
                progress.update(task_id, completed=100, description="[green][OK] API call successful")
            return response_text, None
        elif 'message' in result:
            duration = time.time() - start_time
            if progress and task_id:
                progress.update(task_id, completed=100, description="[green][OK] API call successful")
            return result['message'], None
        else:
            error_msg = f"Unexpected API response format: {json.dumps(result, indent=2)[:500]}"
            if progress and task_id:
                progress.update(task_id, completed=100, description="[red][ERROR] Unexpected response format")
            return None, error_msg
            
    except requests.exceptions.Timeout as e:
        error_msg = f"Request timed out after 1800 seconds: {e}"
        if progress and task_id:
            progress.update(task_id, completed=100, description="[red][ERROR] Request timeout")
        return None, error_msg
    except requests.exceptions.ConnectionError as e:
        error_msg = f"Connection error - unable to reach {url}: {e}"
        if progress and task_id:
            progress.update(task_id, completed=100, description="[red][ERROR] Connection error")
        return None, error_msg
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if hasattr(e, 'response') and e.response else None
        response_text = e.response.text[:500] if hasattr(e, 'response') and e.response else ""
        error_msg = f"HTTP error {status_code}: {e}\nResponse: {response_text}"
        if progress and task_id:
            progress.update(task_id, completed=100, description=f"[red][ERROR] HTTP {status_code}")
        return None, error_msg
    except requests.exceptions.RequestException as e:
        error_msg = f"API request failed: {type(e).__name__}: {e}"
        if progress and task_id:
            progress.update(task_id, completed=100, description="[red][ERROR] Request failed")
        return None, error_msg
    except Exception as e:
        error_msg = f"Unexpected error calling Poe.com API: {type(e).__name__}: {e}"
        if progress and task_id:
            progress.update(task_id, completed=100, description="[red][ERROR] Unexpected error")
        return None, error_msg


# ============================================================================
# Step 8: Call the Grok-4 API
# ============================================================================

def create_grok_prompt(bookmarks_json: str) -> str:
    """Create the complete prompt to send to Grok-4."""
    
    user_prompt = f"""You will be provided with a JSON array of my consolidated bookmarks. My script has already processed all local browser files (Firefox, Edge, Vivaldi) to find the `visit_count` for each bookmark.

Each object in the array you receive will have a `url`, `name`, and `visit_count`. The `visit_count` may be 0 or `null` if the information was unavailable or the item was never visited.

Here is an example of the input format you will receive:
`[{{\"url\": \"https://stackoverflow.com/questions/1234\", \"name\": \"python - how to... - Stack Overflow\", \"visit_count\": 88}}, {{\"url\": \"https://github.com\", \"name\": \"GitHub\", \"visit_count\": 210}}, {{\"url\": \"https://www.some-random-blog.com/article/10-best-things\", \"name\": \"10-best-things\", \"visit_count\": 2}}, ...]`

Your task is to perform the following three actions:

1.  **Identify Top 15:** First, create a category named `Top 15 Most Visited`. You must populate this category with the 15 bookmarks that have the highest `visit_count`. These 15 bookmarks **must not** be included in any other category.
2.  **Categorize the Rest:** For all remaining bookmarks, group them into logical categories based on their URL and name (e.g., `Programming`, `News & Articles`, `Tools & Utilities`, `Shopping`, `Social Media`, `Reference`, `Personal`, `Miscellaneous`).
3.  **Clean Names:** For every bookmark, create a `newName`. This `newName` should be a clean, concise, and human-readable version of the original `name`. If the original `name` is messy (like just a URL or a generic title like "Home"), use the URL to infer a proper, descriptive name. For example, `python - how to... - Stack Overflow` could be cleaned to `Python Question on Stack Overflow`. A clean name like `GitHub` can remain `GitHub`.

**Output Format:**
You must return **only** a single JSON object. The keys of this object must be the category names (including `Top 15 Most Visited`). The value for each key must be an array of bookmark objects. Each bookmark object in your response must include the `url`, the `newName` you generated, and the original `name` for reference.

This is the required JSON output format:

```json
{{
  "Top 15 Most Visited": [
    {{
      "url": "https://github.com",
      "newName": "GitHub",
      "originalName": "GitHub"
    }},
    ... (14 more bookmarks)
  ],
  "Programming": [
    {{
      "url": "https://stackoverflow.com/questions/1234",
      "newName": "Python Question on Stack Overflow",
      "originalName": "python - how to... - Stack Overflow"
    }},
    ...
  ],
  "News & Articles": [
    {{
      "url": "https://www.some-random-blog.com/article/10-best-things",
      "newName": "10 Best Things (some-random-blog.com)",
      "originalName": "10-best-things"
    }},
    ...
  ],
  ... (other categories)
}}
```

Now, here is my actual consolidated bookmarks data:

{bookmarks_json}
"""
    
    return user_prompt


# ============================================================================
# Threading Functions for Parallel Browser Extraction
# ============================================================================

def extract_browser_worker(browser_name: str, profile_finder, extractor_func, 
                          progress: Progress, task_id: TaskID) -> Tuple[str, List[Dict[str, any]], List[str], bool]:
    """Worker function for extracting bookmarks from a single browser in parallel."""
    profile_path, find_errors = profile_finder()
    
    if not profile_path:
        return browser_name, [], find_errors, False
    
    bookmarks, extract_errors = extractor_func(profile_path, progress, task_id)
    all_errors = find_errors + extract_errors
    
    return browser_name, bookmarks, all_errors, True


# ============================================================================
# Main Execution
# ============================================================================

def main():
    """Main execution function with Rich UI and comprehensive error handling."""
    stats['start_time'] = datetime.now()
    
    # Display welcome banner
    console.print()
    console.print(Panel.fit(
        "[bold cyan]BookmarkRancher[/bold cyan]\n"
        "Consolidating bookmarks from Firefox, Edge, and Vivaldi\n"
        "Extracting visit counts and sending to Grok-4 for categorization",
        border_style="cyan"
    ))
    console.print()
    
    all_bookmarks = []
    all_errors = []
    
    # Step 1: Find browser profiles (sequential, fast)
    console.print("[bold cyan]Step 1:[/bold cyan] Locating browser profiles...")
    
    firefox_profile, firefox_find_errors = find_firefox_profile()
    edge_profile, edge_find_errors = find_edge_profile()
    vivaldi_profile, vivaldi_find_errors = find_vivaldi_profile()
    
    if firefox_find_errors:
        all_errors.extend([f"Firefox: {e}" for e in firefox_find_errors])
    if edge_find_errors:
        all_errors.extend([f"Edge: {e}" for e in edge_find_errors])
    if vivaldi_find_errors:
        all_errors.extend([f"Vivaldi: {e}" for e in vivaldi_find_errors])
    
    # Display profile status
    profile_table = Table(show_header=True, header_style="bold magenta", box=box.ROUNDED)
    profile_table.add_column("Browser", style="cyan")
    profile_table.add_column("Status", style="green")
    profile_table.add_column("Profile Path")
    
    profile_table.add_row("Firefox", "[green][OK] Found" if firefox_profile else "[yellow][!] Not Found", 
                         str(firefox_profile) if firefox_profile else "N/A")
    profile_table.add_row("Edge", "[green][OK] Found" if edge_profile else "[yellow][!] Not Found",
                         str(edge_profile) if edge_profile else "N/A")
    profile_table.add_row("Vivaldi", "[green][OK] Found" if vivaldi_profile else "[yellow][!] Not Found",
                         str(vivaldi_profile) if vivaldi_profile else "N/A")
    
    console.print(profile_table)
    console.print()
    
    # Step 2: Extract bookmarks from all browsers (parallel with threading)
    console.print("[bold cyan]Step 2:[/bold cyan] Extracting bookmarks from browsers...")
    
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console
    ) as progress:
        
        # Create tasks for each browser
        tasks = {}
        if firefox_profile:
            tasks['firefox'] = progress.add_task("[cyan]Firefox...", total=100)
        if edge_profile:
            tasks['edge'] = progress.add_task("[cyan]Edge...", total=100)
        if vivaldi_profile:
            tasks['vivaldi'] = progress.add_task("[cyan]Vivaldi...", total=100)
        
        # Extract bookmarks in parallel using ThreadPoolExecutor
        browser_results = {}
        
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {}
            
            if firefox_profile:
                future = executor.submit(
                    extract_browser_worker,
                    "Firefox",
                    lambda: (firefox_profile, []),
                    lambda p, prog, tid: extract_firefox_bookmarks(p, prog, tid),
                    progress,
                    tasks['firefox']
                )
                futures[future] = 'firefox'
            
            if edge_profile:
                future = executor.submit(
                    extract_browser_worker,
                    "Edge",
                    lambda: (edge_profile, []),
                    lambda p, prog, tid: extract_chromium_bookmarks(p, "Edge", prog, tid),
                    progress,
                    tasks['edge']
                )
                futures[future] = 'edge'
            
            if vivaldi_profile:
                future = executor.submit(
                    extract_browser_worker,
                    "Vivaldi",
                    lambda: (vivaldi_profile, []),
                    lambda p, prog, tid: extract_chromium_bookmarks(p, "Vivaldi", prog, tid),
                    progress,
                    tasks['vivaldi']
                )
                futures[future] = 'vivaldi'
            
            # Collect results as they complete
            for future in as_completed(futures):
                browser_name, bookmarks, errors, found = future.result()
                browser_results[browser_name.lower()] = {
                    'bookmarks': bookmarks,
                    'errors': errors,
                    'found': found
                }
                all_bookmarks.extend(bookmarks)
                all_errors.extend([f"{browser_name}: {e}" for e in errors])
        
        # Update statistics
        if 'firefox' in browser_results:
            stats['firefox'] = {
                'found': browser_results['firefox']['found'],
                'bookmarks': len(browser_results['firefox']['bookmarks']),
                'errors': browser_results['firefox']['errors']
            }
        if 'edge' in browser_results:
            stats['edge'] = {
                'found': browser_results['edge']['found'],
                'bookmarks': len(browser_results['edge']['bookmarks']),
                'errors': browser_results['edge']['errors']
            }
        if 'vivaldi' in browser_results:
            stats['vivaldi'] = {
                'found': browser_results['vivaldi']['found'],
                'bookmarks': len(browser_results['vivaldi']['bookmarks']),
                'errors': browser_results['vivaldi']['errors']
            }
    
    stats['total_collected'] = len(all_bookmarks)
    
    # Display extraction summary
    console.print()
    extraction_table = Table(show_header=True, header_style="bold magenta", box=box.ROUNDED)
    extraction_table.add_column("Browser", style="cyan")
    extraction_table.add_column("Bookmarks", justify="right", style="green")
    extraction_table.add_column("Errors", justify="right", style="red")
    
    for browser in ['firefox', 'edge', 'vivaldi']:
        if browser in stats:
            extraction_table.add_row(
                browser.capitalize(),
                str(stats[browser]['bookmarks']),
                str(len(stats[browser]['errors']))
            )
    
    extraction_table.add_row("[bold]Total", f"[bold green]{stats['total_collected']}", 
                           f"[bold red]{len([e for s in [stats.get(b, {}) for b in ['firefox', 'edge', 'vivaldi']] for e in s.get('errors', [])])}")
    console.print(extraction_table)
    console.print()
    
    # Check for critical errors (database locks)
    critical_errors = [e for e in all_errors if 'locked' in e.lower() or 'close' in e.lower()]
    if critical_errors:
        console.print(Panel(
            "[bold red]CRITICAL ERROR:[/bold red]\n\n" + "\n".join(critical_errors),
            title="[bold red]Action Required[/bold red]",
            border_style="red"
        ))
        console.print()
        sys.exit(1)
    
    # Step 3: De-duplicate bookmarks
    console.print("[bold cyan]Step 3:[/bold cyan] De-duplicating bookmarks...")
    
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console
    ) as progress:
        dedup_task = progress.add_task("[cyan]Processing...", total=len(all_bookmarks))
        unique_bookmarks, duplicates_removed = deduplicate_bookmarks(all_bookmarks, progress, dedup_task)
    
    stats['total_unique'] = len(unique_bookmarks)
    stats['duplicates_removed'] = duplicates_removed
    
    console.print(f"[green][OK][/green] Unique bookmarks: [bold]{stats['total_unique']}[/bold]")
    console.print(f"[yellow][!][/yellow] Duplicates removed: [bold]{duplicates_removed}[/bold]")
    console.print()
    
    if not unique_bookmarks:
        console.print(Panel("[yellow]No bookmarks found. Exiting.[/yellow]", border_style="yellow"))
        return
    
    # Step 4: Prepare and send to Grok-4
    console.print("[bold cyan]Step 4:[/bold cyan] Preparing data for Grok-4 API...")
    
    bookmarks_json = json.dumps(unique_bookmarks, indent=2)
    prompt = create_grok_prompt(bookmarks_json)
    
    console.print(f"[green][OK][/green] Prompt prepared: [bold]{len(prompt)}[/bold] characters")
    console.print(f"[green][OK][/green] Bookmarks data: [bold]{len(unique_bookmarks)}[/bold] bookmarks")
    console.print()
    
    console.print("[bold cyan]Step 5:[/bold cyan] Sending to Grok-4-Fast-Reasoning via Poe.com API...")
    model_name = os.getenv('OPENAI_MODEL', 'Grok-4-Fast-Reasoning')
    console.print(f"[dim]Using model: [cyan]{model_name}[/cyan] (2M token context window)[/dim]")
    console.print()
    
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console
    ) as progress:
        api_task = progress.add_task("[cyan]Waiting for API response...", total=100)
        api_start = time.time()
        response, api_error = call_poe_api(prompt, progress=progress, task_id=api_task)
        api_duration = time.time() - api_start
    
    stats['api_call']['duration'] = api_duration
    console.print()
    
    if response:
        stats['api_call']['success'] = True
        console.print(Panel(
            f"[bold green][OK] API Call Successful[/bold green]\n\n"
            f"Duration: [cyan]{api_duration:.2f}[/cyan] seconds\n"
            f"Response length: [cyan]{len(response)}[/cyan] characters",
            title="[bold green]Success[/bold green]",
            border_style="green"
        ))
        console.print()
        console.print(Panel(
            response,
            title="[bold cyan]Grok-4 Categorized Response[/bold cyan]",
            border_style="cyan"
        ))
    else:
        stats['api_call']['success'] = False
        stats['api_call']['error'] = api_error
        console.print(Panel(
            f"[bold red][ERROR] API Call Failed[/bold red]\n\n"
            f"Error: [red]{api_error}[/red]",
            title="[bold red]Error[/bold red]",
            border_style="red"
        ))
        console.print()
        console.print("[yellow]Displaying raw bookmarks data instead:[/yellow]")
        console.print(Panel(
            bookmarks_json[:5000] + ("..." if len(bookmarks_json) > 5000 else ""),
            title="[bold yellow]Consolidated Bookmarks (truncated)[/bold yellow]",
            border_style="yellow"
        ))
    
    # Step 6: Validate URLs (ping and remove dead ones)
    console.print()
    console.print("[bold cyan]Step 6:[/bold cyan] Validating URLs and removing dead bookmarks...")
    console.print()
    
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console
    ) as progress:
        validate_task = progress.add_task("[cyan]Validating URLs...", total=len(unique_bookmarks))
        validated_bookmarks, dead_count = validate_bookmarks(unique_bookmarks, progress, validate_task)
    
    console.print(f"[green][OK][/green] URL validation complete")
    console.print(f"[green][OK][/green] Alive bookmarks: [bold]{len(validated_bookmarks)}[/bold]")
    console.print(f"[red][!][/red] Dead bookmarks removed: [bold]{dead_count}[/bold]")
    console.print()
    
    # Step 7: Generate HTML bookmarks file
    console.print("[bold cyan]Step 7:[/bold cyan] Generating HTML bookmarks file...")
    
    output_file = pathlib.Path('consolidated-bookmarks.html')
    toolbar_count = 20  # Number of most visited to put in toolbar
    
    generate_html_bookmarks(validated_bookmarks, output_file, toolbar_count)
    
    console.print(f"[green][OK][/green] HTML bookmarks file created: [bold]{output_file}[/bold]")
    console.print(f"[green][OK][/green] Most visited {toolbar_count} bookmarks in 'Bookmarks Toolbar' folder")
    console.print(f"[green][OK][/green] Remaining {len(validated_bookmarks) - toolbar_count} bookmarks in 'Other Bookmarks' folder")
    console.print()
    
    # Final statistics summary
    stats['end_time'] = datetime.now()
    total_duration = (stats['end_time'] - stats['start_time']).total_seconds()
    stats['dead_removed'] = dead_count
    stats['final_count'] = len(validated_bookmarks)
    
    console.print()
    console.print(Panel.fit(
        f"[bold]Execution Summary[/bold]\n\n"
        f"Total Duration: [cyan]{total_duration:.2f}[/cyan] seconds\n"
        f"Bookmarks Collected: [green]{stats['total_collected']}[/green]\n"
        f"Unique Bookmarks: [green]{stats['total_unique']}[/green]\n"
        f"Duplicates Removed: [yellow]{stats['duplicates_removed']}[/yellow]\n"
        f"Dead URLs Removed: [red]{dead_count}[/red]\n"
        f"Final Bookmarks: [green]{len(validated_bookmarks)}[/green]\n"
        f"API Call: [{'green' if stats['api_call']['success'] else 'red'}]"
        f"{'[OK] Success' if stats['api_call']['success'] else '[ERROR] Failed'}[/{'green' if stats['api_call']['success'] else 'red'}]\n"
        f"Output File: [cyan]{output_file}[/cyan]\n"
        f"Total Errors: [red]{len(all_errors)}[/red]",
        title="[bold cyan]Statistics[/bold cyan]",
        border_style="cyan"
    ))
    console.print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user. Exiting...[/yellow]")
        sys.exit(1)
    except Exception as e:
        console.print(Panel(
            f"[bold red]Fatal Error[/bold red]\n\n"
            f"Type: [red]{type(e).__name__}[/red]\n"
            f"Message: [red]{str(e)}[/red]",
            title="[bold red]Unexpected Error[/bold red]",
            border_style="red"
        ))
        import traceback
        console.print("[dim]" + traceback.format_exc() + "[/dim]")
        sys.exit(1)
