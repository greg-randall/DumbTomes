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

def scrape_single_list(list_url, max_book_pages_per_list, all_book_ids, output_file, completed_lists_file, all_known_tags, input_file_path, newly_appended_tags_tracker, debug_mode):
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

        # Find and process new tags in real-time
        page_tags = set()
        tag_links = soup.find_all('a', href=re.compile(r'/list/show_tag/'))
        for link in tag_links:
            tag = link.get('href', '').split('/')[-1]
            if tag:
                page_tags.add(tag)
        
        if page_tags:
            for tag in page_tags:
                with file_lock:
                    if tag not in all_known_tags:
                        try:
                            with open(input_file_path, 'a', encoding='utf-8') as f:
                                f.write(f"\n{tag}")
                            all_known_tags.add(tag)
                            newly_appended_tags_tracker.add(tag)
                            print(f"{Fore.MAGENTA}[{thread_name}] Discovered and saved new tag: {tag}")
                        except IOError as e:
                            print(f"{Fore.RED}[{thread_name}] Error saving new tag '{tag}': {e}")


        # Find book IDs
        book_links = soup.find_all('a', href=re.compile(r'/book/show/\d+'))

        ids_found_on_page = set()
        for link in book_links:
            if link.find('span', role='heading'):
                match = re.search(r'/book/show/(\d+)', link['href'])
                if match:
                    ids_found_on_page.add(int(match.group(1)))

        if not ids_found_on_page:
            break # Assume end of the list

        with file_lock:
            newly_found_ids = ids_found_on_page - all_book_ids

            if newly_found_ids:
                total_found_for_this_list += len(newly_found_ids)
                all_book_ids.update(newly_found_ids)
                total_saved = save_ids_to_file(output_file, all_book_ids)
                print(f"{Fore.CYAN}[{thread_name}] Found {len(newly_found_ids)} new IDs from {list_name}. Total saved: {total_saved}")

        time.sleep(0.25)

    if not shutdown_requested:
        with file_lock:
            try:
                with open(completed_lists_file, 'a', encoding='utf-8') as f:
                    f.write(f"{list_url}\n")
                print(f"{Fore.GREEN}[{thread_name}] Finished and marked {list_name} as complete. Found {total_found_for_this_list} new IDs.")
            except IOError as e:
                print(f"{Fore.RED}[{thread_name}] Error saving completed list URL: {e}")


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

    # This set will hold all tags known to the script (from file and discovered)
    all_known_tags = set(tags)
    # This set is just for the final report
    newly_appended_tags_tracker = set()
    
    output_file = Path(args.output)
    completed_lists_file = Path('completed_lists.txt')
    completed_tags_file = Path('completed_tags.txt')

    all_book_ids = set()
    base_url = "https://www.goodreads.com"

    if output_file.exists():
        print(f"{Fore.YELLOW}Output file '{output_file}' already exists. Loading existing IDs.")
        with open(output_file, 'r') as f:
            all_book_ids.update(int(line.strip()) for line in f if line.strip().isdigit())
        print(f"Loaded {len(all_book_ids)} existing book IDs.")

    completed_lists = set()
    if completed_lists_file.exists():
        print(f"{Fore.YELLOW}Found existing completed lists file. Loading...")
        with open(completed_lists_file, 'r', encoding='utf-8') as f:
            completed_lists.update(line.strip() for line in f if line.strip())
        print(f"Loaded {len(completed_lists)} completed list URLs to skip.")

    completed_tags = set()
    if completed_tags_file.exists():
        print(f"{Fore.YELLOW}Found existing completed tags file. Loading...")
        with open(completed_tags_file, 'r', encoding='utf-8') as f:
            completed_tags.update(line.strip() for line in f if line.strip())
        print(f"Loaded {len(completed_tags)} completed tags to skip.")

    initial_tag_count = len(tags)
    tags_to_scan = [tag for tag in tags if tag not in completed_tags]
    skipped_tag_count = initial_tag_count - len(tags_to_scan)

    print(f"\n{Fore.BLUE}--- Found {initial_tag_count} total tags in input file.")
    if skipped_tag_count > 0:
        print(f"{Fore.YELLOW}--- Skipping {skipped_tag_count} tags that were already completed.")
    print(f"{Fore.CYAN}--- {len(tags_to_scan)} tags remaining to scan for lists. ---")

    # Phase 1: Collect list URLs
    print(f"\n{Fore.BLUE}--- Collecting all list URLs to scrape. This may take a moment... ---")
    list_urls_to_scrape = set()
    session = requests.Session()

    for tag in tags_to_scan:
        if shutdown_requested: break
        print(f"Scanning tag: '{tag}'")
        tag_scan_successful = True
        for page_num in range(1, args.max_list_pages + 1):
            if shutdown_requested:
                tag_scan_successful = False
                break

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
                tag_scan_successful = False
                break

        if tag_scan_successful and not shutdown_requested:
            try:
                with open(completed_tags_file, 'a', encoding='utf-8') as f:
                    f.write(f"{tag}\n")
                print(f"{Fore.GREEN}Finished scanning tag '{tag}' and marked as complete.")
            except IOError as e:
                print(f"{Fore.RED}Error saving completed tag '{tag}': {e}")

    if shutdown_requested:
        print(f"\n{Fore.YELLOW}Shutdown requested during URL collection. Exiting.")
        sys.exit(0)

    initial_list_count = len(list_urls_to_scrape)
    list_urls_to_scrape -= completed_lists
    remaining_list_count = len(list_urls_to_scrape)

    print(f"\n{Fore.GREEN}--- Collected {initial_list_count} unique lists from the scanned tags.")
    if initial_list_count - remaining_list_count > 0:
        print(f"{Fore.YELLOW}--- Skipping {initial_list_count - remaining_list_count} lists that were already completed.")
    print(f"{Fore.CYAN}--- {remaining_list_count} lists remaining to scrape. ---")

    # Phase 2: Scrape URLs concurrently
    if remaining_list_count > 0:
        print(f"\n{Fore.BLUE}--- Starting scrape with {args.threads} threads... ---")
        try:
            with ThreadPoolExecutor(max_workers=args.threads, thread_name_prefix='Scraper') as executor:
                futures = {executor.submit(scrape_single_list, url, args.max_book_pages_per_list, all_book_ids, output_file, completed_lists_file, all_known_tags, args.file, newly_appended_tags_tracker, args.debug) for url in list_urls_to_scrape}

                for future in as_completed(futures):
                    if shutdown_requested:
                        break
                    try:
                        future.result()
                    except Exception as exc:
                        print(f"{Fore.RED}A thread generated an exception: {exc}")
        finally:
            print(f"\n{Fore.GREEN}Script finished or was interrupted.")
    else:
        print(f"\n{Fore.GREEN}No new lists to scrape. Everything is up to date.")

    # Final summary of new tags discovered
    if newly_appended_tags_tracker:
        print(f"\n{Fore.GREEN}--- Run complete. Discovered and saved {len(newly_appended_tags_tracker)} new tags to '{args.file}'. ---")
    else:
        print(f"\n{Fore.BLUE}--- Run complete. No new tags were discovered. ---")

    final_count = save_ids_to_file(output_file, all_book_ids)
    print(f"\nA total of {final_count} unique book IDs were saved to '{output_file}'.")


if __name__ == "__main__":
    main()