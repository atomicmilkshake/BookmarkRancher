#!/usr/bin/env python3
"""
Quick diagnostic script to test Firefox database access.
Tests connection to places.sqlite and query execution.
"""

import os
import sqlite3
import pathlib
import sys
from typing import Optional, Tuple, List

def find_firefox_profile() -> Tuple[Optional[pathlib.Path], List[str]]:
    """Find Firefox profile directory."""
    errors = []
    appdata = os.getenv('APPDATA')
    
    if not appdata:
        errors.append("APPDATA environment variable not set")
        return None, errors
    
    profiles_dir = pathlib.Path(appdata) / 'Mozilla' / 'Firefox' / 'Profiles'
    
    if not profiles_dir.exists():
        errors.append(f"Firefox Profiles directory not found: {profiles_dir}")
        return None, errors
    
    # Look for profiles with places.sqlite
    all_profiles = list(profiles_dir.iterdir())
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
        print(f"[INFO] Found {len(profiles_with_db)} profile(s) with places.sqlite")
        for p, size in profiles_with_db:
            size_mb = size / (1024 * 1024)
            marker = " <-- SELECTED" if p == profile_path else ""
            print(f"  - {p.name} ({size_mb:.2f} MB){marker}")
        return profile_path, errors
    
    # Fallback: Look for default-release profile
    default_profiles = list(profiles_dir.glob('*.default-release'))
    
    if not default_profiles:
        # Try other common profile names
        default_profiles = list(profiles_dir.glob('*.default'))
        if not default_profiles:
            errors.append(f"No profile with places.sqlite found in {profiles_dir}")
            errors.append(f"Available profiles: {[p.name for p in all_profiles if p.is_dir()]}")
            return None, errors
    
    profile_path = default_profiles[0]
    return profile_path, errors


def test_database_connection(db_path: pathlib.Path) -> Tuple[bool, Optional[sqlite3.Connection], str]:
    """Test basic database connection."""
    try:
        print(f"[TEST] Attempting to connect to: {db_path}")
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        print(f"[OK] Database connection successful")
        return True, conn, ""
    except sqlite3.OperationalError as e:
        if 'locked' in str(e).lower() or 'database is locked' in str(e):
            return False, None, f"Database is locked - Please close Firefox: {e}"
        else:
            return False, None, f"SQLite operational error: {e}"
    except Exception as e:
        return False, None, f"Unexpected error: {type(e).__name__}: {e}"


def test_read_only_mode(conn: sqlite3.Connection) -> Tuple[bool, str]:
    """Test setting read-only mode."""
    try:
        print(f"[TEST] Attempting to set read-only mode...")
        conn.execute("PRAGMA query_only=1")
        print(f"[OK] Read-only mode set successfully")
        return True, ""
    except Exception as e:
        return False, f"Could not set read-only mode: {e}"


def test_table_structure(conn: sqlite3.Connection) -> Tuple[bool, List[str]]:
    """Test if required tables exist."""
    required_tables = ['moz_bookmarks', 'moz_places']
    missing = []
    
    print(f"[TEST] Checking for required tables...")
    cursor = conn.cursor()
    
    for table in required_tables:
        try:
            cursor.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'")
            if cursor.fetchone():
                print(f"[OK] Table '{table}' exists")
            else:
                print(f"[ERROR] Table '{table}' not found")
                missing.append(table)
        except Exception as e:
            print(f"[ERROR] Error checking table '{table}': {e}")
            missing.append(table)
    
    return len(missing) == 0, missing


def test_bookmark_query(conn: sqlite3.Connection) -> Tuple[bool, int, List[dict], str]:
    """Test the bookmark query with visit counts."""
    query = """
    SELECT p.url, p.title, p.visit_count
    FROM moz_bookmarks AS b
    JOIN moz_places AS p ON b.fk = p.id
    WHERE b.type = 1
    LIMIT 10
    """
    
    try:
        print(f"[TEST] Executing bookmark query...")
        cursor = conn.cursor()
        cursor.execute(query)
        results = cursor.fetchall()
        
        bookmarks = []
        for url, title, visit_count in results:
            bookmarks.append({
                'url': url,
                'title': title or '(no title)',
                'visit_count': visit_count or 0
            })
        
        print(f"[OK] Query executed successfully - found {len(results)} bookmarks (showing first 10)")
        return True, len(results), bookmarks, ""
    except sqlite3.OperationalError as e:
        return False, 0, [], f"Query execution error: {e}"
    except Exception as e:
        return False, 0, [], f"Unexpected query error: {type(e).__name__}: {e}"


def test_full_count(conn: sqlite3.Connection) -> Tuple[bool, int, str]:
    """Get total bookmark count."""
    query = """
    SELECT COUNT(*)
    FROM moz_bookmarks AS b
    JOIN moz_places AS p ON b.fk = p.id
    WHERE b.type = 1
    """
    
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        count = cursor.fetchone()[0]
        print(f"[OK] Total bookmarks in database: {count}")
        return True, count, ""
    except Exception as e:
        return False, 0, f"Error counting bookmarks: {type(e).__name__}: {e}"


def test_visit_count_stats(conn: sqlite3.Connection) -> Tuple[bool, dict, str]:
    """Get visit count statistics."""
    query = """
    SELECT 
        COUNT(*) as total,
        SUM(CASE WHEN p.visit_count > 0 THEN 1 ELSE 0 END) as with_visits,
        SUM(CASE WHEN p.visit_count = 0 OR p.visit_count IS NULL THEN 1 ELSE 0 END) as no_visits,
        MAX(p.visit_count) as max_visits,
        AVG(p.visit_count) as avg_visits
    FROM moz_bookmarks AS b
    JOIN moz_places AS p ON b.fk = p.id
    WHERE b.type = 1
    """
    
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        row = cursor.fetchone()
        
        stats = {
            'total': row[0],
            'with_visits': row[1],
            'no_visits': row[2],
            'max_visits': row[3] or 0,
            'avg_visits': round(row[4] or 0, 2)
        }
        
        print(f"[OK] Visit count statistics retrieved")
        return True, stats, ""
    except Exception as e:
        return False, {}, f"Error getting statistics: {type(e).__name__}: {e}"


def main():
    print("=" * 70)
    print("Firefox Database Diagnostic Script")
    print("=" * 70)
    print()
    
    # Step 1: Find profile
    print("[STEP 1] Finding Firefox profile...")
    profile_path, errors = find_firefox_profile()
    
    if errors:
        print(f"[ERROR] Profile search errors:")
        for error in errors:
            print(f"  - {error}")
        sys.exit(1)
    
    print(f"[OK] Profile found: {profile_path}")
    print()
    
    # Step 2: Check database file
    places_db = profile_path / 'places.sqlite'
    print(f"[STEP 2] Checking database file...")
    
    if not places_db.exists():
        print(f"[WARNING] places.sqlite not found at: {places_db}")
        print(f"[INFO] Checking for alternative database files...")
        
        # List all SQLite files in profile
        sqlite_files = list(profile_path.glob('*.sqlite*'))
        if sqlite_files:
            print(f"[INFO] Found SQLite files in profile:")
            for f in sqlite_files:
                size = f.stat().st_size / (1024 * 1024)
                print(f"  - {f.name} ({size:.2f} MB)")
        else:
            print(f"[ERROR] No SQLite files found in profile directory")
            print(f"[INFO] Profile directory contents:")
            try:
                files = list(profile_path.iterdir())[:10]
                for f in files:
                    print(f"  - {f.name}")
            except Exception as e:
                print(f"  Error listing directory: {e}")
        
        sys.exit(1)
    
    file_size = places_db.stat().st_size / (1024 * 1024)  # Size in MB
    print(f"[OK] Database file exists: {places_db}")
    print(f"[INFO] File size: {file_size:.2f} MB")
    print()
    
    # Step 3: Test connection
    print(f"[STEP 3] Testing database connection...")
    success, conn, error = test_database_connection(places_db)
    
    if not success:
        print(f"[ERROR] Connection failed: {error}")
        sys.exit(1)
    
    print()
    
    # Step 4: Test read-only mode
    print(f"[STEP 4] Testing read-only mode...")
    success, error = test_read_only_mode(conn)
    if not success:
        print(f"[WARNING] {error}")
    print()
    
    # Step 5: Test table structure
    print(f"[STEP 5] Testing table structure...")
    success, missing = test_table_structure(conn)
    if not success:
        print(f"[ERROR] Missing tables: {', '.join(missing)}")
        conn.close()
        sys.exit(1)
    print()
    
    # Step 6: Test bookmark query
    print(f"[STEP 6] Testing bookmark query...")
    success, count, bookmarks, error = test_bookmark_query(conn)
    if not success:
        print(f"[ERROR] Query failed: {error}")
        conn.close()
        sys.exit(1)
    
    if bookmarks:
        print(f"\n[INFO] Sample bookmarks (first {len(bookmarks)}):")
        for i, bm in enumerate(bookmarks[:5], 1):
            print(f"  {i}. {bm['title'][:50]:<50} | Visits: {bm['visit_count']:>6}")
            print(f"     URL: {bm['url'][:70]}")
    print()
    
    # Step 7: Get full count
    print(f"[STEP 7] Getting total bookmark count...")
    success, total_count, error = test_full_count(conn)
    if not success:
        print(f"[WARNING] Could not get total count: {error}")
    print()
    
    # Step 8: Get visit count statistics
    print(f"[STEP 8] Getting visit count statistics...")
    success, stats, error = test_visit_count_stats(conn)
    if success:
        print(f"\n[INFO] Visit Count Statistics:")
        print(f"  Total bookmarks: {stats['total']}")
        print(f"  With visit data: {stats['with_visits']}")
        print(f"  No visit data:   {stats['no_visits']}")
        print(f"  Max visits:       {stats['max_visits']}")
        print(f"  Average visits:   {stats['avg_visits']}")
    else:
        print(f"[WARNING] Could not get statistics: {error}")
    print()
    
    # Cleanup
    conn.close()
    print("=" * 70)
    print("[SUCCESS] All diagnostic tests passed!")
    print("=" * 70)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print("\n[INTERRUPTED] Test cancelled by user")
        sys.exit(1)
    except Exception as e:
        print(f"\n[FATAL ERROR] Unexpected error: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

