import re
import time
import argparse
import threading
from pathlib import Path
from bs4 import BeautifulSoup
from colorama import Fore, init
import signal
import sys
from curl_cffi import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

# Global flag to signal shutdown
shutdown_requested = False
file_lock = threading.Lock() # Lock for thread-safe file writing and set updates

def signal_handler(sig, frame):
    """Handles Ctrl+C to allow for a graceful shutdown."""
    global shutdown_requested
    if not shutdown_requested:
        print(f"\n{Fore.YELLOW}Shutdown requested! Active scraping tasks will complete, then the script will exit.{Fore.RESET}")
        shutdown_requested = True

def save_ids_to_file(output_file, book_ids_set):
    """Sorts and saves a set of book IDs to a file, one per line."""
    sorted_ids = sorted(list(book_ids_set))
    try:
        with open(output_file, 'w', encoding='utf-8') as f:
            for book_id in sorted_ids:
                f.write(f"{book_id}\n")
        return len(sorted_ids)
    except IOError as e:
        print(f"{Fore.RED}  - Error saving file: {e}")
        return len(book_ids_set)

# --- CHANGE START ---
# Updated the function to accept the completed_lists_file path
def scrape_single_list(list_url, max_book_pages_per_list, all_book_ids, output_file, completed_lists_file, debug_mode):
# --- CHANGE END ---
    """
    Worker function to scrape a single book list. Designed to be run in a thread.
    """
    global shutdown_requested
    list_name = list_url.split('/')[-1]
    thread_name = threading.current_thread().name
    session = requests.Session() # Each thread gets its own session
    
    total_found_for_this_list = 0

    for page_num in range(1, max_book_pages_per_list + 1):
        if shutdown_requested:
            print(f"{Fore.YELLOW}[{thread_name}] Shutdown detected, stopping scrape for {list_name}.")
            break

        url = f"{list_url}?page={page_num}"
        
        try:
            response = session.get(url, impersonate="chrome110", timeout=20)
            response.raise_for_status()
        except requests.errors.RequestsError as e:
            print(f"{Fore.RED}[{thread_name}] Request failed for {list_name} page {page_num}: {e}. Stopping this list.")
            break
            
        soup = BeautifulSoup(response.content, 'lxml')
        book_links = soup.find_all('a', href=re.compile(r'/book/show/\d+'))
        
        ids_found_on_page = set()
        for link in book_links:
            if link.find('span', role='heading'):
                match = re.search(r'/book/show/(\d+)', link['href'])
                if match:
                    ids_found_on_page.add(int(match.group(1)))
        
        if not ids_found_on_page:
            break # Assume end of the list
            
        # --- Critical Section: Lock before checking and updating shared data ---
        with file_lock:
            # Check which IDs are truly new compared to the global set
            newly_found_ids = ids_found_on_page - all_book_ids
            
            if newly_found_ids:
                total_found_for_this_list += len(newly_found_ids)
                all_book_ids.update(newly_found_ids)
                total_saved = save_ids_to_file(output_file, all_book_ids)
                print(f"{Fore.CYAN}[{thread_name}] Found {len(newly_found_ids)} new IDs from {list_name}. Total saved: {total_saved}")
        # --- End Critical Section ---
        
        time.sleep(0.25) # Small delay to be polite
        
    # --- CHANGE START ---
    # After the loop finishes (or breaks), mark this list as completed.
    if not shutdown_requested:
        with file_lock:
            try:
                with open(completed_lists_file, 'a', encoding='utf-8') as f:
                    f.write(f"{list_url}\n")
                print(f"{Fore.GREEN}[{thread_name}] Finished and marked {list_name} as complete. Found {total_found_for_this_list} new IDs.")
            except IOError as e:
                print(f"{Fore.RED}[{thread_name}] Error saving completed list URL: {e}")
    # --- CHANGE END ---


def main():
    init(autoreset=True)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    parser = argparse.ArgumentParser(description="Scrape Goodreads lists to generate a list of popular book IDs using multiple threads.")
    parser.add_argument('-f', '--file', type=str, required=True, help='Input file containing a list of tags, one per line.')
    parser.add_argument('-o', '--output', type=str, default='books-to-get.txt', help='Output file name.')
    parser.add_argument('-t', '--threads', type=int, default=6, help='Number of threads to use for scraping.')
    parser.add_argument('--max-list-pages', type=int, default=100, help='Max number of list overview pages to scan for each tag.')
    parser.add_argument('--max-book-pages-per-list', type=int, default=100, help='Max number of pages to scrape from each individual book list.')
    parser.add_argument('--debug', action='store_true', help='Enable debug mode (currently unused in this version).')
    args = parser.parse_args()

    try:
        with open(args.file, 'r', encoding='utf-8') as f:
            tags = [line.strip() for line in f if line.strip()]
    except FileNotFoundError:
        print(f"{Fore.RED}Error: The input file '{args.file}' was not found.")
        sys.exit(1)
    
    if not tags:
        print(f"{Fore.YELLOW}The input file '{args.file}' is empty. Exiting.")
        sys.exit(0)

    output_file = Path(args.output)
    # --- CHANGE START ---
    completed_lists_file = Path('completed_lists.txt') # New file to track completed lists
    # --- CHANGE END ---
    
    all_book_ids = set()
    base_url = "https://www.goodreads.com"

    if output_file.exists():
        print(f"{Fore.YELLOW}Output file '{output_file}' already exists. Loading existing IDs.")
        with open(output_file, 'r') as f:
            all_book_ids.update(int(line.strip()) for line in f if line.strip().isdigit())
        print(f"Loaded {len(all_book_ids)} existing book IDs.")

    # --- CHANGE START ---
    # Load the set of already completed list URLs
    completed_lists = set()
    if completed_lists_file.exists():
        print(f"{Fore.YELLOW}Found existing completed lists file. Loading...")
        with open(completed_lists_file, 'r', encoding='utf-8') as f:
            completed_lists.update(line.strip() for line in f if line.strip())
        print(f"Loaded {len(completed_lists)} completed list URLs to skip.")
    # --- CHANGE END ---

    # --- Phase 1: Sequentially collect all unique list URLs ---
    print(f"\n{Fore.BLUE}--- Collecting all list URLs to scrape. This may take a moment... ---")
    list_urls_to_scrape = set()
    session = requests.Session()
    
    for tag in tags:
        if shutdown_requested: break
        print(f"Scanning tag: '{tag}'")
        for page_num in range(1, args.max_list_pages + 1):
            if shutdown_requested: break
            
            try:
                overview_url = f"{base_url}/list/tag/{tag}?page={page_num}"
                response = session.get(overview_url, impersonate="chrome110", timeout=15)
                response.raise_for_status()
                soup = BeautifulSoup(response.content, 'lxml')
                links = [f"{base_url}{link.get('href')}" for link in soup.find_all('a', class_='listTitle') if link.get('href')]
                
                if not links:
                    print(f"  No more lists found for '{tag}' on page {page_num}.")
                    break
                
                list_urls_to_scrape.update(links)
            except requests.errors.RequestsError as e:
                print(f"{Fore.RED}Error fetching overview page for '{tag}': {e}. Skipping tag.")
                break
    
    if shutdown_requested:
        print(f"\n{Fore.YELLOW}Shutdown requested during URL collection. Exiting.")
        sys.exit(0)

    # --- CHANGE START ---
    # Filter out the lists that have already been completed
    initial_count = len(list_urls_to_scrape)
    list_urls_to_scrape -= completed_lists
    remaining_count = len(list_urls_to_scrape)
    
    print(f"{Fore.GREEN}--- Collected {initial_count} unique lists.")
    print(f"{Fore.YELLOW}--- Skipping {initial_count - remaining_count} lists that were already completed.")
    print(f"{Fore.CYAN}--- {remaining_count} lists remaining to scrape. ---")
    # --- CHANGE END ---

    # --- Phase 2: Scrape URLs concurrently using a thread pool ---
    if remaining_count > 0: # Only start threads if there's work to do
        print(f"\n{Fore.BLUE}--- Starting scrape with {args.threads} threads... ---")
        try:
            with ThreadPoolExecutor(max_workers=args.threads, thread_name_prefix='Scraper') as executor:
                # --- CHANGE START ---
                # Submit all tasks to the executor, passing the new argument
                futures = {executor.submit(scrape_single_list, url, args.max_book_pages_per_list, all_book_ids, output_file, completed_lists_file, args.debug) for url in list_urls_to_scrape}
                # --- CHANGE END ---
                
                for future in as_completed(futures):
                    if shutdown_requested:
                        # This won't stop running tasks, but prevents waiting for new ones.
                        break
                    try:
                        future.result() # To catch and print exceptions from threads
                    except Exception as exc:
                        print(f"{Fore.RED}A thread generated an exception: {exc}")
        finally:
            print(f"\n{Fore.GREEN}Script finished or was interrupted.")
    else:
        print(f"\n{Fore.GREEN}No new lists to scrape. Everything is up to date.")


    final_count = save_ids_to_file(output_file, all_book_ids)
    print(f"A total of {final_count} unique book IDs were saved to '{output_file}'.")


if __name__ == "__main__":
    main()