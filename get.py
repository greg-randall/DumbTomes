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
# This new section makes Ctrl+C work nicely.

# A flag to tell the main loop when to stop.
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
# Number of sample pages to build the compression dictionary from.
# More samples can lead to better compression, but takes longer to generate.
DICT_SAMPLE_SIZE = 25
# Recommended dictionary size is ~300KB for zstd
DICT_SIZE = 300 * 1024 # 300 KB

# --- Dictionary Management ---

def create_compression_dictionary(urls: list[str]):
    """
    Creates a zstandard compression dictionary from a sample of URLs if one
    does not already exist. This dictionary helps zstd achieve much higher
    compression ratios on similar files (like multiple Goodreads pages).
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
            response = requests.get(url, impersonate="chrome110", timeout=10)
            response.raise_for_status()
            samples.append(response.content)
            # Be respectful to the server
            time.sleep(0.5)
        except requests.errors.RequestsError as e:
            print(f"Could not download sample page {url} for dictionary: {e}")

    if not samples or exit_gracefully:
        print("Failed to download sample pages. Cannot create dictionary.")
        return

    # Train the dictionary
    dict_data = zstd.train_dictionary(DICT_SIZE, samples)

    # Save the dictionary
    with open(DICT_PATH, "wb") as f:
        f.write(dict_data.as_bytes())
    print(f"Compression dictionary created and saved to: {DICT_PATH}")


# --- Caching and Downloading ---

def download_and_cache(url: str, compressor: zstd.ZstdCompressor, decompressor: zstd.ZstdDecompressor) -> str:
    """
    Downloads HTML content, caching it using a zstd compression dictionary.

    Args:
        url: The URL to download.
        compressor: The zstd compressor instance (with dictionary).
        decompressor: The zstd decompressor instance (with dictionary).

    Returns:
        The HTML content of the page as a string.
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
    try:
        response = requests.get(url, impersonate="chrome110", timeout=10)
        response.raise_for_status()
        html_content = response.text

        compressed_data = compressor.compress(html_content.encode('utf-8'))
        with open(cache_path, "wb") as f:
            f.write(compressed_data)

        return html_content
    except requests.errors.RequestsError as e:
        print(f"Error downloading {url}: {e}")
        return ""

# --- HTML Parsing ---

def parse_book_data(html_content: str, id: str) -> dict | None:
    """
    Parses the raw HTML of a Goodreads book page to extract specific details.

    Args:
        html_content: The HTML of the page.
        id: The unique ID of the book.

    Returns:
        A dictionary containing the book's details, or None if parsing fails.
    """
    if not html_content:
        return None

    soup = BeautifulSoup(html_content, 'html.parser')
    book_data = {"id": id}

    title_tag = soup.find('h1', {'data-testid': 'bookTitle'})
    book_data['title'] = title_tag.text.strip() if title_tag else None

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
    Main function to run the scraper. It's restartable and runs indefinitely.
    """
    output_filename = "books.jsonl"

    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)

    # 1. Create the compression dictionary using sample URLs if it doesn't exist
    # This only runs once.
    try:
        sample_urls = [f"https://www.goodreads.com/book/show/{i}" for i in range(1, DICT_SAMPLE_SIZE + 1)]
        create_compression_dictionary(sample_urls)
    except KeyboardInterrupt:
        print("\nProcess interrupted during dictionary creation. Exiting.")
        return
    
    # Exit if dictionary could not be created
    if not os.path.exists(DICT_PATH):
        print("Cannot proceed without a compression dictionary.")
        return

    # 2. Load the dictionary and create compressor/decompressor instances
    with open(DICT_PATH, "rb") as f:
        dict_data = zstd.ZstdCompressionDict(f.read())
    compressor = zstd.ZstdCompressor(dict_data=dict_data)
    decompressor = zstd.ZstdDecompressor(dict_data=dict_data)

    # 3. Determine the starting book ID to make the script restartable
    start_id = 1
    if os.path.exists(output_filename):
        try:
            with open(output_filename, 'rb') as f:
                # Go to the end of the file to find the last line
                f.seek(-2, os.SEEK_END)
                while f.read(1) != b'\n':
                    f.seek(-2, os.SEEK_CUR)
                last_line = f.readline().decode('utf-8')
                last_book = json.loads(last_line)
                start_id = int(last_book['id']) + 1
                print(f"Found last saved book. Restarting from book ID: {start_id}")
        except (IOError, json.JSONDecodeError, IndexError, KeyError, TypeError):
            print(f"Could not read last ID from {output_filename}. Will check existing cache files.")
            # As a fallback, check the highest cache file number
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


    # 4. Loop through all book IDs, process, and save
    current_id = start_id
    while not exit_gracefully: # The loop will stop when the flag is set
        try:
            url = f"https://www.goodreads.com/book/show/{current_id}"
            html = download_and_cache(url, compressor, decompressor)
            
            # If shutdown was requested during download, exit the loop now
            if exit_gracefully:
                break
            
            if not html:
                print(f"Skipping parsing for book ID {current_id} due to download failure.")
                current_id += 1
                continue

            book_info = parse_book_data(html, str(current_id))
            
            # If shutdown was requested during parsing, exit loop before saving
            if exit_gracefully:
                break

            if book_info and book_info.get('title'):
                with open(output_filename, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(book_info) + '\n')
                print(f"Successfully processed and saved data for book ID: {current_id}")
            else:
                print(f"Could not parse complete data for book ID: {current_id}")
            
            current_id += 1
            # Pause between requests to be polite to the server
            time.sleep(1) 
        except KeyboardInterrupt:
            # If Ctrl+C is pressed during a download or sleep, the handler
            # sets the flag. We just need to break the loop here.
            break
    
    print("\nProcess finished. Exiting gracefully.")


if __name__ == "__main__":
    # Register the signal handler for SIGINT (Ctrl+C)
    signal.signal(signal.SIGINT, shutdown_handler)
    main()