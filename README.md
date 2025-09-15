# DumbTomes: A Goodreads Book Scraper

DumbTomes is a project that scrapes book information from Goodreads. It's built to be fast, efficient, and able to resume if it gets interrupted.

The process is broken into two main steps:

1.  **Discover**: Find thousands of book IDs from Goodreads lists using a starting list of genres or tags.
2.  **Scrape**: Download and parse the details for each of those book IDs.

-----

## Features

  * **Fast**: Uses multiple threads in both the discovery and scraping scripts to download many pages at once.
  * **Efficient**: Caches downloaded pages using Zstandard compression to save space and avoid re-downloading.
  * **Resilient**: Can be stopped and restarted at any time. It keeps track of completed work in files (`completed_tags.txt`, `completed_lists.txt`, `bad_ids.txt`) and picks up where it left off.
  * **Self-Expanding Discovery**: The discovery script finds new list tags related to the ones you provide and adds them to its own to-do list, finding more books over time.
  * **Smart Gap-Filling**: The main scraper can perform a high-speed check for any books that were missed in previous runs and fill in the gaps.
  * **Flexible**: You can scrape books sequentially, provide a specific list of IDs to get, or run a performance test.

-----

## File Overview

Here is what each file does:

  * `get_book_ids.py`
    This script's job is to **find books to scrape**. It starts with a simple text file of tags (e.g., "sci-fi", "history"). It finds all the book lists on Goodreads related to those tags, collects the unique ID of every book it finds, and saves them to an output file. It also discovers new tags along the way, adding them back to your input file for future runs.

  * `get.py`
    This is the **main scraper**. It takes book IDs and downloads the page for each one. It then parses the HTML to pull out key information like the title, author, rating, description, and genres. It saves this structured data into a `books.jsonl` file. It also saves the raw HTML for each page into a `cache` directory. If a book ID can't be parsed correctly, it's added to `bad_ids.txt` to be skipped in the future.

  * `extract.py`
    This is a **simple helper tool**. It lets you view the raw HTML of a book that has been downloaded and saved in the cache. You give it a book ID, and it decompresses the cached file and prints the HTML to your screen. This is useful for debugging.

  * `config.yaml`
    This is the **settings file**. You can change how the scraper works without editing the code. You can adjust the number of threads, timeouts, filenames, and other options here.

### Generated Files

As you run the scripts, they will create several files to track progress and store data:

  * `books-to-get.txt`: The master list of book IDs found by `get_book_ids.py`.
  * `books.jsonl`: The final scraped data, with one JSON object per book on each line.
  * `cache/`: A folder containing the compressed HTML of every book page downloaded.
  * `bad_ids.txt`: A list of book IDs that failed to parse and should be skipped.
  * `completed_lists.txt`: Used by `get_book_ids.py` to track which book lists have already been scraped.
  * `completed_tags.txt`: Used by `get_book_ids.py` to track which tags have been fully processed.
  * `performance.log`: A log file that stores the results of any performance tests you run.

-----

## How to Use

### Step 1: Install Dependencies

You'll need a few Python libraries. You can install them with pip:

```bash
pip install zstandard curl-cffi beautifulsoup4 pyyaml colorama lxml
```

### Step 2: Find Book IDs

1.  Create a file, for example `tags.txt`, and add some starting genres or topics you are interested in, one per line.

    ```
    # tags.txt
    science-fiction
    fantasy
    history
    horror
    romance
    ```

2.  Run `get_book_ids.py` and point it to your tag file.

    ```bash
    python get_book_ids.py --file tags.txt
    ```

This will create a file named `books-to-get.txt` full of unique book IDs. The script will also add new tags it discovers to your `tags.txt` file.

### Step 3: Scrape Book Data

Now, feed the list of IDs to the main scraper, `get.py`.

```bash
python get.py --from-file books-to-get.txt
```

The script will now start downloading and parsing the data. Your results will be saved in `books.jsonl`. A `cache` folder and a `bad_ids.txt` file will also be created.

### Other Ways to Run

  * **Sequential Scraping**: If you want to scrape books in order (1, 2, 3, ...), just run the script by itself. It will first check for any gaps in your downloaded data and then continue from the highest ID you have.

    ```bash
    python get.py
    ```

  * **Performance Test**: To see how fast the scraper is running, use the `--test` flag. This will scrape a set number of books and give you a performance summary, which is also saved to `performance.log`.

    ```bash
    python get.py --test 1000
    ```

  * **View a Cached File**: To see the raw HTML for a book you've already scraped (for example, book ID `123`), use `extract.py`.

    ```bash
    python extract.py 123
    ```