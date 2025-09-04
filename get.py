import os
import re
import json
import zstandard as zstd
from bs4 import BeautifulSoup
from curl_cffi import requests
import time
import signal
import sys

# --- Graceful Shutdown Handling ---
exit_gracefully = False

def shutdown_handler(signum, frame):
    """Signal handler to initiate a graceful shutdown."""
    global exit_gracefully
    if not exit_gracefully:
        print("\nShutdown signal received. Finishing the current book, then exiting...")
    exit_gracefully = True

# --- Configuration ---
CACHE_DIR = "cache"
DICT_PATH = os.path.join(CACHE_DIR, "compression.dict")
DICT_SAMPLE_SIZE = 25
DICT_SIZE = 300 * 1024 # 300 KB

# NEW: Configuration for network requests
MAX_RETRIES = 3 # How many times to retry a failed download
RETRY_BACKOFF_FACTOR = 2 # Multiplier for retry wait time (e.g., 2s, 4s, 8s)
RATE_LIMIT_PAUSE = 60 # Seconds to wait if we get a rate limit (429) error

# --- Dictionary Management ---

def create_compression_dictionary(urls: list[str]):
    """
    Creates a zstandard compression dictionary from a sample of URLs if one
    does not already exist.
    """
    if os.path.exists(DICT_PATH):
        print("Compression dictionary already exists.")
        return

    print(f"Creating compression dictionary from {DICT_SAMPLE_SIZE} sample pages...")
    sample_urls = urls[:DICT_SAMPLE_SIZE]
    if not sample_urls:
        print("Not enough URLs to create a dictionary.")
        return

    samples = []
    for url in sample_urls:
        if exit_gracefully: break
        try:
            print(f"Fetching dictionary sample: {url}")
            # We can use our robust download function here too
            response, _ = download_page(url) # We don't need the content, just the response
            if response:
                samples.append(response.content)
            # Be respectful to the server
            time.sleep(0.5)
        except Exception as e:
            print(f"Could not download sample page {url} for dictionary: {e}")

    if not samples or exit_gracefully:
        print("Failed to download sample pages. Cannot create dictionary.")
        return

    dict_data = zstd.train_dictionary(DICT_SIZE, samples)
    with open(DICT_PATH, "wb") as f:
        f.write(dict_data.as_bytes())
    print(f"Compression dictionary created and saved to: {DICT_PATH}")


# --- Caching and Downloading ---

# NEW: A dedicated function for downloading with retries
def download_page(url: str) -> tuple[requests.Response | None, str | None]:
    """
    Downloads a page with a retry mechanism and specific HTTP status code handling.

    Returns:
        A tuple containing the response object and an error message string, if any.
    """
    for attempt in range(MAX_RETRIES):
        if exit_gracefully:
            return None, "Shutdown signal received."
        try:
            response = requests.get(url, impersonate="chrome110", timeout=15)

            # Check for specific status codes
            if response.status_code == 200:
                return response, None # Success!
            elif response.status_code == 404:
                print(f"Book not found (404): {url}")
                return None, "not_found"
            elif response.status_code == 429:
                print(f"Rate limited (429). Pausing for {RATE_LIMIT_PAUSE} seconds...")
                time.sleep(RATE_LIMIT_PAUSE)
                # Continue to the next retry attempt after the pause
            else:
                # For other client/server errors (like 500, 503)
                response.raise_for_status()

        except requests.errors.RequestsError as e:
            wait_time = RETRY_BACKOFF_FACTOR ** attempt
            print(f"Error downloading {url}: {e}. Retrying in {wait_time}s... (Attempt {attempt + 1}/{MAX_RETRIES})")
            time.sleep(wait_time)

    return None, f"Failed to download after {MAX_RETRIES} attempts."


def download_and_cache(url: str, compressor: zstd.ZstdCompressor, decompressor: zstd.ZstdDecompressor) -> str:
    """
    Downloads HTML content, caching it using zstd compression.
    This function is now more robust by using the new download_page function.
    """
    id_match = re.search(r"/(\d+)", url)
    if not id_match:
        raise ValueError("Could not find a book ID in the URL.")
    id = id_match.group(1)
    cache_path = os.path.join(CACHE_DIR, f"{id}.zst")

    if os.path.exists(cache_path):
        print(f"Loading from cache for book ID: {id}")
        with open(cache_path, "rb") as f:
            compressed_data = f.read()
        decompressed_data = decompressor.decompress(compressed_data)
        return decompressed_data.decode('utf-8')

    print(f"Downloading and caching page for book ID: {id}")
    
    response, error_message = download_page(url)

    if error_message == "not_found":
        # Don't cache a 'not found' page, just return empty
        return ""
    
    if not response:
        print(f"Download failed for {url}: {error_message}")
        return ""
    
    html_content = response.text
    compressed_data = compressor.compress(html_content.encode('utf-8'))
    with open(cache_path, "wb") as f:
        f.write(compressed_data)

    return html_content

# --- HTML Parsing ---

def parse_book_data(html_content: str, id: str) -> dict | None:
    """
    Parses the raw HTML of a Goodreads book page to extract specific details.
    """
    if not html_content:
        return None

    soup = BeautifulSoup(html_content, 'html.parser')
    
    # NEW: Check if the page looks like a real book page.
    # If the title is missing, it might be an error or CAPTCHA page.
    title_tag = soup.find('h1', {'data-testid': 'bookTitle'})
    if not title_tag:
        print(f"Could not find a title for book ID {id}. Page might not be a valid book page.")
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

def main():
    """
    Main function to run the scraper.
    """
    output_filename = "books.jsonl"

    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)

    try:
        sample_urls = [f"https://www.goodreads.com/book/show/{i}" for i in range(1, DICT_SAMPLE_SIZE + 1)]
        create_compression_dictionary(sample_urls)
    except KeyboardInterrupt:
        print("\nProcess interrupted during dictionary creation. Exiting.")
        return
    
    if not os.path.exists(DICT_PATH):
        print("Cannot proceed without a compression dictionary.")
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
                print(f"Found last saved book. Restarting from book ID: {start_id}")
        except (IOError, json.JSONDecodeError, IndexError, KeyError, TypeError):
            print(f"Could not read last ID from {output_filename}. Will check existing cache files.")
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
                print(f"Found last cached file. Restarting from book ID: {start_id}")
            else:
                 print("Starting fresh from book ID: 1")

    current_id = start_id
    while not exit_gracefully:
        try:
            url = f"https://www.goodreads.com/book/show/{current_id}"
            html = download_and_cache(url, compressor, decompressor)
            
            if exit_gracefully: break
            
            if not html:
                print(f"Skipping processing for book ID {current_id} due to download failure or invalid page.")
                current_id += 1
                time.sleep(1) # Still wait a bit before the next one
                continue

            book_info = parse_book_data(html, str(current_id))
            
            if exit_gracefully: break

            if book_info: # Simplified the check, parse_book_data already ensures title exists
                with open(output_filename, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(book_info) + '\n')
                print(f"Successfully processed and saved data for book ID: {current_id}")
            else:
                print(f"Could not parse data for book ID: {current_id}. The page may have an unexpected format.")
            
            current_id += 1
            time.sleep(1) 
        except KeyboardInterrupt:
            break
        # NEW: Catch any other unexpected error to prevent the whole script from crashing
        except Exception as e:
            print(f"An unexpected error occurred for book ID {current_id}: {e}")
            print("Continuing with the next book in 5 seconds...")
            current_id += 1
            time.sleep(5)

    print("\nProcess finished. Exiting gracefully.")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, shutdown_handler)
    main()