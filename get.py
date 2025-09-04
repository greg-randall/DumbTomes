import os
import re
import json
import zstandard as zstd
from bs4 import BeautifulSoup
from curl_cffi import requests
import time
import signal
import sys
import yaml
import argparse
from colorama import Fore, init

# --- Graceful Shutdown Handling ---
exit_gracefully = False

def shutdown_handler(signum, frame):
    """Signal handler to initiate a graceful shutdown."""
    global exit_gracefully
    if not exit_gracefully:
        print(f"\n{Fore.YELLOW}Shutdown signal received. Finishing the current book, then exiting...")
    exit_gracefully = True

# --- Configuration Loading ---
def load_config(path="config.yaml"):
    """Loads the YAML configuration file."""
    try:
        with open(path, 'r') as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        print(f"{Fore.RED}Error: Configuration file '{path}' not found. Exiting.")
        sys.exit(1)
    except yaml.YAMLError as e:
        print(f"{Fore.RED}Error parsing YAML file '{path}': {e}. Exiting.")
        sys.exit(1)

CONFIG = load_config()

# --- Configuration from file ---
CACHE_DIR = CONFIG['cache']['directory']
DICT_FILENAME = CONFIG['dictionary']['filename']
DICT_PATH = os.path.join(CACHE_DIR, DICT_FILENAME)
DICT_SAMPLE_SIZE = CONFIG['dictionary']['sample_size']
DICT_SIZE = CONFIG['dictionary']['size_kb'] * 1024

MAX_RETRIES = CONFIG['network']['max_retries']
RETRY_BACKOFF_FACTOR = CONFIG['network']['backoff_factor']
RATE_LIMIT_PAUSE = CONFIG['network']['rate_limit_pause']
REQUEST_TIMEOUT = CONFIG['network']['request_timeout']

OUTPUT_FILENAME = CONFIG['scraping']['output_filename']
DICTIONARY_SAMPLE_SLEEP = CONFIG['dictionary']['sample_sleep']
LOOP_SLEEP = CONFIG['scraping']['loop_sleep']
ERROR_SLEEP = CONFIG['scraping']['error_sleep']


# --- Dictionary Management ---

def create_compression_dictionary(urls: list[str]):
    """
    Creates a zstandard compression dictionary from a sample of URLs if one
    does not already exist.
    """
    if os.path.exists(DICT_PATH):
        print(f"{Fore.GREEN}Compression dictionary already exists.")
        return

    print(f"Creating compression dictionary from {DICT_SAMPLE_SIZE} sample pages...")
    sample_urls = urls[:DICT_SAMPLE_SIZE]
    if not sample_urls:
        print(f"{Fore.RED}Not enough URLs to create a dictionary.")
        return

    samples = []
    for url in sample_urls:
        if exit_gracefully: break
        try:
            print(f"Fetching dictionary sample: {url}")
            # The sleep time is not needed here, but we must unpack all 3 return values
            response, _, _ = download_page(url)
            if response:
                samples.append(response.content)
            time.sleep(DICTIONARY_SAMPLE_SLEEP)
        except Exception as e:
            print(f"{Fore.RED}Could not download sample page {url} for dictionary: {e}")

    if not samples or exit_gracefully:
        print(f"{Fore.RED}Failed to download sample pages. Cannot create dictionary.")
        return

    dict_data = zstd.train_dictionary(DICT_SIZE, samples)
    with open(DICT_PATH, "wb") as f:
        f.write(dict_data.as_bytes())
    print(f"{Fore.GREEN}Compression dictionary created and saved to: {DICT_PATH}")


# --- Caching and Downloading ---

def download_page(url: str) -> tuple[requests.Response | None, str | None, float]:
    """
    Downloads a page with retries and returns the response, error, and total sleep time.
    """
    total_sleep_time = 0.0
    for attempt in range(MAX_RETRIES):
        if exit_gracefully:
            return None, "Shutdown signal received.", total_sleep_time
        try:
            response = requests.get(url, impersonate="chrome110", timeout=REQUEST_TIMEOUT)

            if response.status_code == 200:
                return response, None, total_sleep_time
            elif response.status_code == 404:
                return None, "not_found", total_sleep_time
            elif response.status_code == 429:
                print(f"{Fore.YELLOW}Rate limited (429). Pausing for {RATE_LIMIT_PAUSE} seconds...")
                time.sleep(RATE_LIMIT_PAUSE)
                total_sleep_time += RATE_LIMIT_PAUSE
            else:
                response.raise_for_status()

        except requests.errors.RequestsError as e:
            wait_time = RETRY_BACKOFF_FACTOR ** attempt
            print(f"{Fore.RED}Error downloading {url}: {e}. Retrying in {wait_time:.2f}s... (Attempt {attempt + 1}/{MAX_RETRIES})")
            time.sleep(wait_time)
            total_sleep_time += wait_time

    return None, f"Failed to download after {MAX_RETRIES} attempts.", total_sleep_time


def download_and_cache(url: str, compressor: zstd.ZstdCompressor, decompressor: zstd.ZstdDecompressor) -> tuple[str, bool, float]:
    """
    Downloads or retrieves HTML from cache.
    Returns the HTML content, a boolean for cache status, and total sleep time.
    """
    id_match = re.search(r"/(\d+)", url)
    if not id_match:
        raise ValueError("Could not find a book ID in the URL.")
    id = id_match.group(1)
    cache_path = os.path.join(CACHE_DIR, f"{id}.zst")

    if os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            compressed_data = f.read()
        decompressed_data = decompressor.decompress(compressed_data)
        return decompressed_data.decode('utf-8'), True, 0.0 # True=from_cache, 0.0=sleep_time

    response, error_message, sleep_time = download_page(url)

    if error_message == "not_found" or not response:
        if error_message != "not_found":
            print(f"{Fore.RED}Download failed for {url}: {error_message}")
        return "", False, sleep_time

    html_content = response.text
    compressed_data = compressor.compress(html_content.encode('utf-8'))
    with open(cache_path, "wb") as f:
        f.write(compressed_data)

    return html_content, False, sleep_time # False=not_from_cache


# --- HTML Parsing ---

def parse_book_data(html_content: str, id: str) -> dict | None:
    """
    Parses the raw HTML of a Goodreads book page to extract specific details.
    """
    if not html_content:
        return None

    not_found_string = "Sorry, we couldn’t find the page you were looking for."
    if not_found_string.lower() in html_content.lower():
        return None

    soup = BeautifulSoup(html_content, 'html.parser')

    title_tag = soup.find('h1', {'data-testid': 'bookTitle'})
    if not title_tag:
        return None

    book_data = {"id": id}
    book_data['title'] = title_tag.text.strip()

    author_tag = soup.find('span', {'data-testid': 'name'})
    book_data['author'] = author_tag.text.strip() if author_tag else None

    rating_tag = soup.find('div', class_='RatingStatistics__rating')
    book_data['rating'] = float(rating_tag.text.strip()) if rating_tag and rating_tag.text else None

    num_ratings_tag = soup.find('span', {'data-testid': 'ratingsCount'})
    if num_ratings_tag:
        num_text = re.sub(r'\D', '', num_ratings_tag.text)
        book_data['num_ratings'] = int(num_text) if num_text.isdigit() else None
    else:
        book_data['num_ratings'] = None

    description_container = soup.find('div', {'data-testid': 'description'})
    if description_container:
        description_tag = description_container.find('span', class_='Formatted')
        book_data['description'] = description_tag.text.strip() if description_tag else None
    else:
        book_data['description'] = None

    genres_list = []
    genres_container = soup.find('div', {'data-testid': 'genresList'})
    if genres_container:
        genre_tags = genres_container.find_all('a', class_='Button--tag')
        for tag in genre_tags:
            label = tag.find('span', class_='Button__labelItem')
            if label and '...more' not in label.text:
                genres_list.append(label.text.strip())
    book_data['genres'] = genres_list

    return book_data

# --- Main Execution ---

def main(verbose: bool):
    """
    Main function to run the scraper.
    """
    output_filename = OUTPUT_FILENAME

    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)

    try:
        sample_urls = [f"https://www.goodreads.com/book/show/{i}" for i in range(1, DICT_SAMPLE_SIZE + 1)]
        create_compression_dictionary(sample_urls)
    except KeyboardInterrupt:
        print(f"\n{Fore.YELLOW}Process interrupted during dictionary creation. Exiting.")
        return

    if not os.path.exists(DICT_PATH):
        print(f"{Fore.RED}Cannot proceed without a compression dictionary.")
        return

    with open(DICT_PATH, "rb") as f:
        dict_data = zstd.ZstdCompressionDict(f.read())
    compressor = zstd.ZstdCompressor(dict_data=dict_data)
    decompressor = zstd.ZstdDecompressor(dict_data=dict_data)

    start_id = 1
    if os.path.exists(output_filename):
        try:
            with open(output_filename, 'rb') as f:
                f.seek(-2, os.SEEK_END)
                while f.read(1) != b'\n':
                    f.seek(-2, os.SEEK_CUR)
                last_line = f.readline().decode('utf-8')
                last_book = json.loads(last_line)
                start_id = int(last_book['id']) + 1
                print(f"Found last saved book. Restarting from book ID: {Fore.GREEN}{start_id}")
        except (IOError, json.JSONDecodeError, IndexError, KeyError, TypeError):
            print(f"{Fore.YELLOW}Could not read last ID from {output_filename}. Will check existing cache files.")
            max_id = 0
            for f in os.listdir(CACHE_DIR):
                if f.endswith('.zst'):
                    try:
                        file_id = int(f.split('.')[0])
                        if file_id > max_id:
                            max_id = file_id
                    except ValueError:
                        continue
            if max_id > 0:
                start_id = max_id + 1
                print(f"Found last cached file. Restarting from book ID: {Fore.GREEN}{start_id}")
            else:
                 print("Starting fresh from book ID: 1")

    current_id = start_id
    while not exit_gracefully:
        try:
            # --- Timing and Processing Start ---
            t0 = time.monotonic()
            url = f"https://www.goodreads.com/book/show/{current_id}"
            html, from_cache, sleep_time = download_and_cache(url, compressor, decompressor)
            t1 = time.monotonic()

            if exit_gracefully: break

            book_info = parse_book_data(html, str(current_id))
            t2 = time.monotonic()

            if exit_gracefully: break

            if book_info:
                with open(output_filename, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(book_info) + '\n')
            t3 = time.monotonic()
            # --- Timing and Processing End ---

            # --- Output Formatting ---
            download_duration = t1 - t0
            parse_duration = t2 - t1
            write_duration = t3 - t2
            total_duration = t3 - t0

            status_str = f"{Fore.BLUE}Cache Hit:" if from_cache else f"{Fore.GREEN}Downloading:"
            if not book_info and not html:
                 status_str = f"{Fore.YELLOW}Not Found:"

            base_info = f"{status_str} ID {current_id:<6}"

            if book_info:
                title = book_info.get('title', 'N/A')
                author = book_info.get('author', 'N/A')
                details = f"{Fore.GREEN}Success: '{title}' by {author}"
                if verbose:
                    active_dl = download_duration - sleep_time
                    dl_timing_str = f"DL: {download_duration:.2f}s [{sleep_time:.2f}s sleep; {active_dl:.2f}s DL]"
                    timing = (f"Total: {total_duration:.2f}s "
                              f"({dl_timing_str}, Parse: {parse_duration:.2f}s, Write: {write_duration:.2f}s)")
                else:
                    timing = f"Processed in {total_duration:.2f}s"
                print(f"{base_info} | {details} | {timing}")

            else:
                details = f"{Fore.YELLOW}Failure: Could not parse data."
                if verbose:
                    active_dl = download_duration - sleep_time
                    dl_timing_str = f"DL: {download_duration:.2f}s [{sleep_time:.2f}s sleep; {active_dl:.2f}s DL]"
                    timing = (f"Total: {total_duration:.2f}s "
                              f"({dl_timing_str}, Parse: {parse_duration:.2f}s)")
                else:
                    timing = f"Time: {total_duration:.2f}s"
                print(f"{base_info} | {details} | {timing}")

            current_id += 1

            if verbose and LOOP_SLEEP > 0:
                print(f"{Fore.YELLOW}--- Pausing for {LOOP_SLEEP}s... ---")

            time.sleep(LOOP_SLEEP)

        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"{Fore.RED}An unexpected error occurred for book ID {current_id}: {e}")
            print(f"{Fore.YELLOW}Continuing with the next book in {ERROR_SLEEP} seconds...")
            current_id += 1
            time.sleep(ERROR_SLEEP)

    print(f"\n{Fore.BLUE}Process finished. Exiting gracefully.")


if __name__ == "__main__":
    # Initialize colorama to automatically reset colors after each print
    init(autoreset=True)

    parser = argparse.ArgumentParser(
        description="Scrape book data from Goodreads with caching and compression.",
        formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Enable verbose output with a breakdown of processing time.'
    )
    args = parser.parse_args()

    signal.signal(signal.SIGINT, shutdown_handler)
    main(verbose=args.verbose)