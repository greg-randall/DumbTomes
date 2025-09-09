# Goodreads Book Scraper

This project scrapes book information from Goodreads. It's built to be fast, efficient, and able to resume if it gets interrupted.

The process is broken into two main steps:

1.  **Discover**: Find thousands of book IDs from Goodreads lists.
2.  **Scrape**: Download and parse the details for each of those book IDs.

-----

## Features

  * **Fast**: Uses multiple threads to download many pages at once.
  * **Efficient**: Caches downloaded pages using Zstandard compression to save space and avoid re-downloading.
  * **Resilient**: Can be stopped and restarted. It automatically checks what it's already downloaded and continues from there.
  * **Smart**: It can find and fill in "gaps" of books that were missed in earlier runs.
  * **Flexible**: You can scrape books sequentially, provide a specific list of IDs to get, or run a performance test.

-----

## File Overview

Here is what each file does:

  * `get_book_ids.py`
    This script's job is to **find books to scrape**. It goes to Goodreads and looks at popular book lists (like "Best Science-Fiction"). It collects the unique ID of every book it finds on those lists and saves them all into a single text file. The default output file is `books-to-get.txt`.

  * `get.py`
    This is the **main scraper**. It takes book IDs and downloads the page for each one. It then parses the HTML to pull out key information like the title, author, rating, description, and genres. It saves this structured data into a `books.jsonl` file. It also saves the raw HTML for each page into a `cache` directory so you don't have to download it again.

  * `extract.py`
    This is a **simple helper tool**. It lets you view the raw HTML of a book that has been downloaded and saved in the cache. You give it a book ID, and it decompresses the cached file and prints the HTML to your screen. This is useful for debugging.

  * `config.yaml`
    This is the **settings file**. You can change how the scraper works without editing the code. You can adjust the number of threads, timeouts, filenames, and other options here.

-----

## How to Use

### Step 1: Install Dependencies

You'll need a few Python libraries. You can install them with pip:

```bash
pip install zstandard curl-cffi beautifulsoup4 pyyaml colorama lxml
```

### Step 2: Find Book IDs

First, run `get_book_ids.py` to create a list of books you want to scrape.

```bash
python get_book_ids.py
```

This will create a file named `books-to-get.txt` full of unique book IDs.

### Step 3: Scrape Book Data

Now, feed that list to the main scraper, `get.py`.

```bash
python get.py --from-file books-to-get.txt
```

The script will now start downloading and parsing the data. Your results will be saved in `books.jsonl`. A `cache` folder will be created to store the compressed web pages.

### Other Ways to Run

  * **Sequential Scraping**: If you just want to scrape books in order (1, 2, 3, ...), just run the script by itself. It will find the highest ID you've already downloaded and continue from there.

    ```bash
    python get.py
    ```

  * **Performance Test**: To see how fast the scraper is running, you can use the `--test` flag. This will scrape a set number of books and give you a performance summary.

    ```bash
    python get.py --test 1000
    ```

  * **View a Cached File**: To see the raw HTML for a book you've already scraped (for example, book ID `123`), use `extract.py`.

    ```bash
    python extract.py 123
    ```
