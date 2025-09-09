# get.py - Added Chunked Gap Filling and Bad ID list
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
import threading
from queue import Queue, Empty
from pathlib import Path
import statistics
from datetime import datetime
import random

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

class GoodreadsScraper:
    def __init__(self, config: dict, verbose: bool, test_count: int | None, from_file: str | None):
        """Initializes the scraper with configuration and settings."""
        self.config = config
        self.verbose = verbose
        self.num_threads = self.config['scraping']['threads']
        self.batch_write_size = self.config['scraping']['batch_write_size']
        self.from_file = from_file

        self._zstd_dict_data = None
        self._thread_local = threading.local()
        
        self.cache_dir = Path(self.config['cache']['directory'])
        self.dict_path = self.cache_dir / self.config['dictionary']['filename']
        self.output_path = Path(self.config['scraping']['output_filename'])
        
        # New file and lock for IDs that fail to parse
        self.bad_ids_path = Path("bad_ids.txt")
        self.bad_ids_lock = threading.Lock()

        self.id_queue = Queue(maxsize=self.num_threads * 2)
        self.file_lock = threading.Lock()
        self.exit_event = threading.Event()
        self.shutdown_initiated = threading.Event()
        
        self.compressor = None
        self.decompressor = None
        self.active_workers = 0
        self.workers_lock = threading.Lock()
        
        self.bad_ids = self._load_bad_ids()

        self.test_count = test_count
        self.test_mode = test_count is not None and test_count > 0
        if self.test_mode:
            self.timings_log = []
            self.timings_lock = threading.Lock()
            self.failure_counts = {'not_found': 0, 'parse_fail': 0}
            self.failure_lock = threading.Lock()

    def _load_bad_ids(self) -> set:
        """Loads the set of IDs that previously failed to parse."""
        if not self.bad_ids_path.exists():
            return set()
        
        print(f"{Fore.YELLOW}Loading previously failed IDs from '{self.bad_ids_path}'...")
        with open(self.bad_ids_path, 'r') as f:
            ids = {int(line.strip()) for line in f if line.strip().isdigit()}
        print(f"Loaded {len(ids)} bad IDs. They will be skipped.")
        return ids

    def _setup_compression(self):
        """Loads or creates the compression dictionary and stores dict data."""
        if not self.dict_path.exists():
            print("Compression dictionary not found. Creating one...")
            sample_urls = [f"https://www.goodreads.com/book/show/{i}" 
                        for i in range(1, self.config['dictionary']['sample_size'] + 1)]
            self._create_compression_dictionary(sample_urls)

        if not self.dict_path.exists():
            print(f"{Fore.RED}Cannot proceed without a compression dictionary.")
            sys.exit(1)

        print(f"{Fore.GREEN}Loading compression dictionary...")
        self._zstd_dict_data = zstd.ZstdCompressionDict(self.dict_path.read_bytes())

    def _get_session(self):
        """Creates or retrieves a thread-local session object."""
        if not hasattr(self._thread_local, "session"):
            self._thread_local.session = requests.Session()
        return self._thread_local.session

    def _create_compression_dictionary(self, urls: list[str]):
        """Creates and saves a zstd compression dictionary from sample URLs."""
        print(f"Creating compression dictionary from {self.config['dictionary']['sample_size']} sample pages...")
        samples = []
        session = self._get_session()
        for url in urls:
            try:
                response = session.get(url, impersonate="chrome110", timeout=self.config['network']['request_timeout'])
                if response.ok:
                    samples.append(response.content)
                if self.shutdown_initiated.wait(self.config['dictionary']['sample_sleep']):
                    break
            except Exception as e:
                print(f"{Fore.RED}Could not download sample page {url} for dictionary: {e}")
        
        if not samples:
            print(f"{Fore.RED}Failed to download any sample pages. Cannot create dictionary.")
            return

        try:
            dict_data = zstd.train_dictionary(self.config['dictionary']['size_kb'] * 1024, samples)
            self.dict_path.write_bytes(dict_data.as_bytes())
            print(f"{Fore.GREEN}Compression dictionary created and saved to: {self.dict_path}")
        except Exception as e:
            print(f"{Fore.RED}Error creating compression dictionary: {e}")
            return

    def _download_page(self, url: str) -> tuple[requests.Response | None, str | None, float]:
        """Downloads a single page with retries and backoff."""
        total_sleep_time = 0.0
        max_retries = self.config['network']['max_retries']
        session = self._get_session()
        
        for attempt in range(max_retries):
            if self.shutdown_initiated.is_set(): 
                return None, "Shutdown signal received.", total_sleep_time
                
            try:
                timeout = self.config['network']['request_timeout']
                if self.shutdown_initiated.is_set():
                    timeout = min(timeout, 5)
                    
                response = session.get(url, impersonate="chrome110", timeout=timeout)
                if response.status_code == 200: 
                    return response, None, total_sleep_time
                elif response.status_code == 404: 
                    return None, "not_found", total_sleep_time
                elif response.status_code == 429:
                    pause = self.config['network']['rate_limit_pause']
                    print(f"{Fore.YELLOW}Rate limited (429). Pausing for {pause} seconds...")
                    if self.shutdown_initiated.wait(pause):
                        return None, "Shutdown during rate limit pause.", total_sleep_time
                    total_sleep_time += pause
                else:
                    response.raise_for_status()
            except requests.errors.RequestsError as e:
                if self.shutdown_initiated.is_set():
                    return None, "Shutdown during request error.", total_sleep_time
                    
                wait_time = self.config['network']['backoff_factor'] ** attempt
                if self.verbose:
                    print(f"{Fore.RED}Error downloading {url}: {e}. Retrying in {wait_time:.2f}s... (Attempt {attempt + 1}/{max_retries})")
                if self.shutdown_initiated.wait(wait_time):
                    return None, "Shutdown during backoff wait.", total_sleep_time
                total_sleep_time += wait_time
                
        return None, f"Failed to download after {max_retries} attempts.", total_sleep_time

    def _download_and_cache(self, url: str) -> tuple[str | None, bool, float, str | None]:
        """Manages downloading a page and interacting with the cache."""
        id_match = re.search(r"/(\d+)", url)
        if not id_match: 
            raise ValueError("Could not find a book ID in the URL.")
        book_id = id_match.group(1)
        
        cache_file = self.cache_dir / f"{book_id}.zst"
        
        if cache_file.exists():
            compressed_data = cache_file.read_bytes()
            return self._get_decompressor().decompress(compressed_data).decode('utf-8'), True, 0.0, None
        
        response, error_message, sleep_time = self._download_page(url)
        
        if response is None:
            return None, False, sleep_time, error_message
            
        html_content = response.text
        
        if not self.shutdown_initiated.is_set():
            try:
                compressed_data = self._get_compressor().compress(html_content.encode('utf-8'))
                cache_file.write_bytes(compressed_data)
            except Exception as e:
                print(f"{Fore.RED}Error caching file for ID {book_id}: {e}")

        return html_content, False, sleep_time, None

    def _parse_book_data(self, html_content: str, book_id: str) -> dict | None:
        """Parses the HTML content to extract book information."""
        if not html_content or "Sorry, we couldn’t find the page you were looking for." in html_content:
            return None
        
        soup = BeautifulSoup(html_content, 'lxml')
        title_tag = soup.find('h1', {'data-testid': 'bookTitle'})
        if not title_tag: return None

        book_data = {"id": book_id, 'title': title_tag.text.strip()}
        
        author_tag = soup.find('span', {'data-testid': 'name'})
        book_data['author'] = author_tag.text.strip() if author_tag else "N/A"
        
        rating_tag = soup.find('div', class_='RatingStatistics__rating')
        book_data['rating'] = float(rating_tag.text.strip()) if rating_tag and rating_tag.text else None
        
        num_ratings_tag = soup.find('span', {'data-testid': 'ratingsCount'})
        if num_ratings_tag:
            num_text = re.sub(r'\D', '', num_ratings_tag.text)
            book_data['num_ratings'] = int(num_text) if num_text.isdigit() else None
        else:
            book_data['num_ratings'] = None
            
        description_span = soup.select_one('div[data-testid="description"] span.Formatted')
        book_data['description'] = description_span.text.strip() if description_span else None
        
        genres_list = []
        genres_container = soup.find('div', {'data-testid': 'genresList'})
        if genres_container:
            for tag in genres_container.select('a.Button--tag span.Button__labelItem'):
                if '...more' not in tag.text:
                    genres_list.append(tag.text.strip())
        book_data['genres'] = genres_list
        return book_data

    def _log_status(self, current_id, from_cache, book_info, timings):
        """Prints a formatted status line for successful scrapes."""
        dl_dur, p_dur, sleep_time = timings
        total_duration = dl_dur + p_dur

        status_str = f"{Fore.BLUE}Cache Hit:" if from_cache else f"{Fore.GREEN}Downloading:"
        base_info = f"{status_str} ID {current_id:<6}"
        
        title, author = book_info.get('title', 'N/A'), book_info.get('author', 'N/A')
        details = f"{Fore.GREEN}Success: '{title}' by {author}"
        
        if self.verbose:
            active_dl = dl_dur - sleep_time
            dl_str = f"DL: {dl_dur:.2f}s [{sleep_time:.2f}s sleep; {active_dl:.2f}s DL]"
            timing = f"Total: {total_duration:.2f}s ({dl_str}, Parse: {p_dur:.2f}s)"
        else:
            timing = f"Processed in {total_duration:.2f}s"
        
        print(f"{base_info} | {details} | {timing}")
    
    def worker(self):
        """The main function for each thread to execute."""
        with self.workers_lock:
            self.active_workers += 1
        
        results_batch = []
            
        try:
            while not self.shutdown_initiated.is_set():
                try:
                    current_id = self.id_queue.get(timeout=1.0)
                except Empty:
                    continue

                try:
                    if current_id is None:
                        break

                    t0 = time.monotonic()
                    url = f"https://www.goodreads.com/book/show/{current_id}"
                    html, from_cache, sleep_time, error_msg = self._download_and_cache(url)

                    if self.shutdown_initiated.is_set():
                        self.id_queue.task_done()
                        continue

                    t1 = time.monotonic()
                    book_info = self._parse_book_data(html, str(current_id)) if html else None
                    t2 = time.monotonic()

                    if book_info:
                        results_batch.append(book_info)
                        if self.test_mode:
                            item_duration = t2 - t0
                            with self.timings_lock:
                                self.timings_log.append(item_duration)
                        
                        if not self.shutdown_initiated.is_set():
                            timings = (t1 - t0, t2 - t1, sleep_time)
                            self._log_status(current_id, from_cache, book_info, timings)
                    else:
                        if error_msg == "not_found":
                            if self.verbose: # Only print 404s in verbose mode to reduce noise
                                print(f"{Fore.RED}Not Found:  ID {current_id:<6} does not exist (404).")
                            if self.test_mode:
                                with self.failure_lock:
                                    self.failure_counts['not_found'] += 1
                        elif html:
                            print(f"{Fore.YELLOW}Parse Fail: ID {current_id:<6} could not be parsed.")
                            # Add the failed ID to our bad list
                            with self.bad_ids_lock:
                                if current_id not in self.bad_ids:
                                    self.bad_ids.add(current_id)
                                    with open(self.bad_ids_path, 'a') as f:
                                        f.write(f"{current_id}\n")
                            if self.test_mode:
                                with self.failure_lock:
                                    self.failure_counts['parse_fail'] += 1

                    if len(results_batch) >= self.batch_write_size and not self.shutdown_initiated.is_set():
                        with self.file_lock:
                            with open(self.output_path, 'a', encoding='utf-8') as f:
                                for item in results_batch:
                                    f.write(json.dumps(item) + '\n')
                        results_batch.clear()

                    if not self.shutdown_initiated.is_set() and self.config['scraping']['loop_sleep'] > 0:
                        self.shutdown_initiated.wait(self.config['scraping']['loop_sleep'])
                        
                except Exception as e:
                    if not self.shutdown_initiated.is_set():
                        print(f"{Fore.RED}An unexpected error occurred for book ID {current_id}: {e}")
                        self.shutdown_initiated.wait(self.config['scraping']['error_sleep'])
                finally:
                    self.id_queue.task_done()
        finally:
            if results_batch:
                with self.file_lock:
                    with open(self.output_path, 'a', encoding='utf-8') as f:
                        for item in results_batch:
                            f.write(json.dumps(item) + '\n')

            with self.workers_lock:
                self.active_workers -= 1
                if self.active_workers == 0:
                    self.exit_event.set()

    def _get_compressor(self):
        if not hasattr(self._thread_local, "compressor"):
            self._thread_local.compressor = zstd.ZstdCompressor(dict_data=self._zstd_dict_data)
        return self._thread_local.compressor

    def _get_decompressor(self):
        if not hasattr(self._thread_local, "decompressor"):
            self._thread_local.decompressor = zstd.ZstdDecompressor(dict_data=self._zstd_dict_data)
        return self._thread_local.decompressor

    def _scan_output_file(self) -> tuple[int, set]:
        """Scans the output file to find the max ID and all downloaded IDs."""
        max_id = 0
        downloaded_ids = set()
        if not self.output_path.exists() or self.output_path.stat().st_size == 0:
            print(f"{Fore.BLUE}Output file not found or is empty.")
            return max_id, downloaded_ids

        print(f"{Fore.BLUE}Scanning {self.output_path} to find downloaded books...")
        with open(self.output_path, 'r', encoding='utf-8') as f:
            for line in f:
                try:
                    book_id = int(json.loads(line)['id'])
                    downloaded_ids.add(book_id)
                    if book_id > max_id:
                        max_id = book_id
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
        
        print(f"Found {len(downloaded_ids)} downloaded books. Highest ID is {max_id}.")
        return max_id, downloaded_ids
    
    def shutdown_handler(self, signum, frame):
        if not self.shutdown_initiated.is_set():
            print(f"\n{Fore.YELLOW}Shutdown signal received. Stopping producer and waiting for workers to finish...")
            self.shutdown_initiated.set()
    
    def show_performance_summary(self, total_duration):
        """Calculates, prints, and logs performance statistics after a test run."""
        num_success = len(self.timings_log)
        num_not_found = self.failure_counts['not_found']
        num_parse_fail = self.failure_counts['parse_fail']
        total_failed = num_not_found + num_parse_fail
        total_attempts = num_success + total_failed
        
        print("\n" + "="*50)
        print(f"{Fore.MAGENTA}--- Performance Summary ---")
        print("="*50 + Fore.RESET)
        print(f"Total time taken:   {Fore.CYAN}{total_duration:.2f} seconds")
        print(f"Threads used:       {Fore.CYAN}{self.num_threads}{Fore.RESET}")
        print(f"Total items tried:  {Fore.CYAN}{total_attempts} / {self.test_count}{Fore.RESET}")

        if num_success > 0:
            avg_ips = num_success / total_duration
            avg_tpi = statistics.mean(self.timings_log)
            fastest = min(self.timings_log)
            slowest = max(self.timings_log)
            print(f"\n--- Successful Scrapes: {Fore.GREEN}{num_success}{Fore.RESET} ---")
            print(f"Items per second:   {avg_ips:.2f}")
            print(f"Average time/item:  {avg_tpi:.2f} seconds")
            print(f"Fastest item:       {fastest:.2f} seconds")
            print(f"Slowest item:       {slowest:.2f} seconds")
        
        if total_failed > 0:
            print(f"\n--- Skipped Items: {Fore.YELLOW}{total_failed}{Fore.RESET} ---")
            if num_not_found > 0:
                print(f"  - Not Found (404):  {num_not_found}")
            if num_parse_fail > 0:
                print(f"  - Parse Failure:    {num_parse_fail}")
        print(f"{Fore.MAGENTA}" + "="*50 + Fore.RESET)

        try:
            with open("performance.log", "a", encoding="utf-8") as f:
                f.write("-" * 50 + "\n")
                f.write(f"Timestamp: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Threads: {self.num_threads}\n")
                f.write(f"Test Size: {self.test_count}\n")
                f.write(f"Total Time (s): {total_duration:.2f}\n")
                f.write(f"Total Tried: {total_attempts}\n")
                f.write(f"Successful: {num_success}\n")
                f.write(f"Not Found (404): {num_not_found}\n")
                f.write(f"Parse Fails: {num_parse_fail}\n")
                if num_success > 0:
                    f.write(f"Items/Second: {avg_ips:.2f}\n")
                    f.write(f"Avg Time/Item (s): {avg_tpi:.2f}\n")
                    f.write(f"Fastest (s): {fastest:.2f}\n")
                    f.write(f"Slowest (s): {slowest:.2f}\n")
                f.write("-" * 50 + "\n\n")
            print(f"\n{Fore.BLUE}Performance summary appended to 'performance.log'.")
        except Exception as e:
            print(f"\n{Fore.RED}Could not write to performance.log: {e}")

    def run(self):
        """Sets up and runs the main scraper operation."""
        test_start_time = time.monotonic()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._setup_compression()
        
        threads = []
        print(f"{Fore.BLUE}Starting {self.num_threads} worker threads...")
        for _ in range(self.num_threads):
            thread = threading.Thread(target=self.worker, daemon=False)
            thread.start()
            threads.append(thread)
        
        producer_finished = threading.Event()

        def producer_task():
            try:
                if self.from_file:
                    self._run_from_file()
                elif self.test_mode:
                    self._run_test_mode()
                else:
                    self._run_sequential_mode()
            except Exception as e:
                print(f"{Fore.RED}Producer thread encountered an error: {e}")
            finally:
                producer_finished.set()

        producer_thread = threading.Thread(target=producer_task)
        producer_thread.start()

        try:
            while not producer_finished.is_set():
                time.sleep(0.5)

        except KeyboardInterrupt:
            self.shutdown_handler(None, None)

        if not self.shutdown_initiated.is_set():
            print(f"\n{Fore.BLUE}Producer finished. Waiting for workers to process remaining items...")
            self.id_queue.join()

        print(f"\n{Fore.BLUE}Signaling workers to exit...")
        
        for _ in threads:
            try:
                self.id_queue.put(None, timeout=1.0, block=False)
            except:
                pass
        
        shutdown_timeout = 30
        
        print(f"{Fore.BLUE}Waiting up to {shutdown_timeout}s for workers to finish...")
        
        if self.exit_event.wait(shutdown_timeout):
            print(f"\n{Fore.GREEN}All workers have finished. Exiting gracefully.")
        else:
            alive_threads = [t for t in threads if t.is_alive()]
            if alive_threads:
                print(f"\n{Fore.RED}Warning: {len(alive_threads)} worker thread(s) did not shut down within the timeout.")

        test_end_time = time.monotonic()
        if self.test_mode:
            self.show_performance_summary(test_end_time - test_start_time)

    def _run_sequential_mode(self):
        """Runs in sequential mode, with a chunked gap-filling phase first."""
        max_id, downloaded_ids = self._scan_output_file()
        
        # --- Chunked Gap Filling Phase ---
        if max_id > 0:
            print(f"{Fore.CYAN}--- Starting Full Gap Check up to ID {max_id} (in chunks) ---")
            chunk_size = 100000 # Process 100,000 IDs at a time
            
            for i in range(1, max_id + 1, chunk_size):
                if self.shutdown_initiated.is_set(): break
                
                start_chunk = i
                end_chunk = min(i + chunk_size - 1, max_id)
                print(f"{Fore.BLUE}Checking for gaps in range {start_chunk}-{end_chunk}...")

                # Find IDs in this specific chunk that we need to get
                possible_ids_in_chunk = set(range(start_chunk, end_chunk + 1))
                gaps_in_chunk = possible_ids_in_chunk - downloaded_ids - self.bad_ids
                
                if gaps_in_chunk:
                    print(f"{Fore.YELLOW}Found {len(gaps_in_chunk)} missing IDs in this chunk. Adding to queue.")
                    for book_id in sorted(list(gaps_in_chunk)):
                        if self.shutdown_initiated.is_set(): break
                        self.id_queue.put(book_id)
                    
                    if not self.shutdown_initiated.is_set():
                        print(f"{Fore.CYAN}Waiting for workers to finish this chunk...")
                        self.id_queue.join()
                        print(f"{Fore.GREEN}Chunk finished.")
                else:
                    print(f"{Fore.GREEN}No gaps found in this chunk.")

            if not self.shutdown_initiated.is_set():
                print(f"{Fore.GREEN}--- Full Gap Filling Complete ---")
            
        # --- Normal Sequential Phase ---
        if self.shutdown_initiated.is_set():
            return
            
        print(f"{Fore.BLUE}--- Starting Sequential Download from ID {max_id + 1} ---")
        current_id = max_id + 1
        while not self.shutdown_initiated.is_set():
            try:
                self.id_queue.put(current_id, timeout=1.0)
                current_id += 1
            except:
                time.sleep(0.1) 

    def _run_test_mode(self):
        """Runs a test for a fixed number of sequential items."""
        max_id, _ = self._scan_output_file()
        start_id = max_id + 1
        print(f"{Fore.MAGENTA}--- Test Mode: Scraping {self.test_count} items starting from {start_id} ---{Fore.RESET}")
        end_id = start_id + self.test_count
        for i in range(start_id, end_id):
            if self.shutdown_initiated.is_set(): break
            self.id_queue.put(i)

    def _run_from_file(self):
        """Reads IDs from a file and adds them to the queue."""
        input_file = Path(self.from_file)
        if not input_file.exists():
            print(f"{Fore.RED}Error: Input file '{input_file}' not found. Exiting.")
            self.shutdown_initiated.set()
            return

        print(f"{Fore.BLUE}Reading book IDs from '{input_file}'...")
        with open(input_file, 'r') as f:
            target_ids = {int(line.strip()) for line in f if line.strip().isdigit()}
        
        print(f"Found {len(target_ids)} unique IDs in the file.")
        
        _, downloaded_ids = self._scan_output_file()
        
        # Don't try to get bad IDs, even if they are in the file
        ids_to_get = list(target_ids - downloaded_ids - self.bad_ids)
        
        if not ids_to_get:
            print(f"{Fore.GREEN}All books from the file have already been downloaded or are on the bad list.")
        else:
            print(f"{Fore.CYAN}Found {len(downloaded_ids)} already downloaded. Adding {len(ids_to_get)} new book IDs to the queue.")
            for book_id in ids_to_get:
                if self.shutdown_initiated.is_set(): break
                self.id_queue.put(book_id)


if __name__ == "__main__":
    init(autoreset=True)
    
    parser = argparse.ArgumentParser(description="Scrape book data from Goodreads with caching and compression.")
    parser.add_argument('-v', '--verbose', action='store_true', help='Enable verbose output.')
    parser.add_argument('-t', '--test', type=int, metavar='N', 
                        help='Test mode: scrape N items and show performance stats.')
    parser.add_argument('-f', '--from-file', type=str, metavar='FILE',
                        help='Read book IDs to scrape from a file (one ID per line).')

    args = parser.parse_args()
    
    config = load_config()
    scraper = GoodreadsScraper(config=config, verbose=args.verbose, test_count=args.test, from_file=args.from_file)
    
    signal.signal(signal.SIGINT, scraper.shutdown_handler)
    signal.signal(signal.SIGTERM, scraper.shutdown_handler)
    
    scraper.run()

