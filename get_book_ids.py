import re
import time
import argparse
from pathlib import Path
from bs4 import BeautifulSoup
from colorama import Fore, init
import signal
import sys
from curl_cffi import requests

# Global flag to signal shutdown
shutdown_requested = False

def signal_handler(sig, frame):
    """Handles Ctrl+C to allow for a graceful shutdown."""
    global shutdown_requested
    if not shutdown_requested:
        print(f"\n{Fore.YELLOW}Shutdown requested! Finishing current page, saving, and then exiting gracefully.{Fore.RESET}")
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

def get_book_ids_from_list(session, list_url, max_book_pages_per_list, all_book_ids, output_file, debug_mode):
    """
    Scrapes a single book list page by page, saving new IDs as they are found.
    """
    initial_id_count_for_list = len(all_book_ids)
    
    for page_num in range(1, max_book_pages_per_list + 1):
        if shutdown_requested:
            print(f"{Fore.YELLOW}\n  - Shutdown detected, stopping scrape for this list.")
            break

        url = f"{list_url}?page={page_num}"
        print(f"  - Scraping page {page_num} of list...", end='\r')
        
        response = None # Initialize response to None
        try:
            response = session.get(url, impersonate="chrome110", timeout=15)
            response.raise_for_status()
        except requests.errors.RequestsError:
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
            print(f"{Fore.YELLOW}\n  - No book IDs found on page {page_num}. Assuming end of list.")
            
            if debug_mode and response:
                filename = f"debug_page_{int(time.time())}.html"
                with open(filename, 'w', encoding='utf-8') as f:
                    f.write(response.text)
                print(f"{Fore.RED}  - DEBUG: Saved failing page HTML to '{filename}' for inspection.")

            break
            
        newly_found_ids = ids_found_on_page - all_book_ids
        if newly_found_ids:
            print(f"  - Page {page_num}: Found {len(newly_found_ids)} new IDs. Saving...                   ")
            all_book_ids.update(newly_found_ids)
            total_saved = save_ids_to_file(output_file, all_book_ids)
            print(f"{Fore.CYAN}  - Saved {total_saved} total IDs to '{output_file}'.")
        
        time.sleep(0.2)
        
    total_found_for_list = len(all_book_ids) - initial_id_count_for_list
    print(f"{Fore.CYAN}  - Done with this list. Found {total_found_for_list} new IDs in total.   ")


def main():
    init(autoreset=True)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    parser = argparse.ArgumentParser(description="Scrape Goodreads lists to generate a list of popular book IDs.")
    parser.add_argument('-o', '--output', type=str, default='books-to-get.txt', help='Output file name.')
    parser.add_argument('--max-list-pages', type=int, default=100, help='Max number of list overview pages to scan.')
    parser.add_argument('--max-book-pages-per-list', type=int, default=100, help='Max number of pages to scrape from each individual book list.')
    parser.add_argument('--debug', action='store_true', help='Enable debug mode: saves the HTML of a page when parsing fails.')
    args = parser.parse_args()

    output_file = Path(args.output)
    session = requests.Session()
    all_book_ids = set()
    base_url = "https://www.goodreads.com"

    if output_file.exists():
        print(f"{Fore.YELLOW}Output file '{output_file}' already exists. Loading existing IDs to resume.")
        with open(output_file, 'r') as f:
            for line in f:
                try:
                    all_book_ids.add(int(line.strip()))
                except ValueError:
                    pass
        print(f"Loaded {len(all_book_ids)} existing book IDs.")

    try:
        for page_num in range(1, args.max_list_pages + 1):
            if shutdown_requested:
                break

            print(f"\n{Fore.BLUE}--- Scanning list overview page {page_num} ---")
            
            try:
                list_overview_url = f"{base_url}/list/tag/science-fiction?page={page_num}"#science-fiction, best, fantasy
                response = session.get(list_overview_url, impersonate="chrome110", timeout=15)
                response.raise_for_status()
            except requests.errors.RequestsError as e:
                print(f"{Fore.RED}Error fetching page {page_num}: {e}. Stopping.")
                break
            
            soup = BeautifulSoup(response.content, 'lxml')
            list_links = soup.find_all('a', class_='listTitle')

            if not list_links:
                print(f"{Fore.GREEN}No more lists found on page {page_num}. All done!")
                break

            list_urls_on_page = [f"{base_url}{link.get('href')}" for link in list_links if link.get('href')]
            
            print(f"Found {len(list_urls_on_page)} lists on this page. Scraping for book IDs...")

            for i, list_url in enumerate(list_urls_on_page):
                if shutdown_requested:
                    break

                print(f"{Fore.MAGENTA}Scraping list {i+1}/{len(list_urls_on_page)}: {list_url.split('/')[-1]}")
                get_book_ids_from_list(session, list_url, args.max_book_pages_per_list, all_book_ids, output_file, args.debug)

            if shutdown_requested:
                break
                
            print(f"\n{Fore.GREEN}Finished scraping all lists on overview page {page_num}.")
            time.sleep(1)
    
    finally:
        print(f"\n{Fore.GREEN}Script finished.")


if __name__ == "__main__":
    main()

