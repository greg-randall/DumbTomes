import os
import sys
import zstandard as zstd

# --- Configuration ---
CACHE_DIR = "cache"
DICT_PATH = os.path.join(CACHE_DIR, "compression.dict")

def decompress_file(book_id: str):
    """
    Decompresses a single .zst file from the cache using the 
    compression dictionary.

    Args:
        book_id: The ID of the book to decompress (e.g., "1").
    """
    cache_path = os.path.join(CACHE_DIR, f"{book_id}.zst")

    # 1. Check if the dictionary and the cached file exist
    if not os.path.exists(DICT_PATH):
        print(f"Error: Compression dictionary not found at '{DICT_PATH}'")
        print("Please run the main scraper script first to generate it.")
        return

    if not os.path.exists(cache_path):
        print(f"Error: Cached file for book ID '{book_id}' not found at '{cache_path}'")
        return

    # 2. Load the dictionary and create a decompressor
    try:
        with open(DICT_PATH, "rb") as f:
            dict_data = zstd.ZstdCompressionDict(f.read())
        decompressor = zstd.ZstdDecompressor(dict_data=dict_data)
    except Exception as e:
        print(f"Error loading the compression dictionary: {e}")
        return

    # 3. Read, decompress, and print the file content
    try:
        with open(cache_path, "rb") as f:
            compressed_data = f.read()
        
        decompressed_data = decompressor.decompress(compressed_data)
        
        # The output is the raw HTML, so we print it to the console.
        # You could also save this to a new file, like an .html file.
        print(decompressed_data.decode('utf-8'))

    except Exception as e:
        print(f"An error occurred during decompression: {e}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python decompressor.py <book_id>")
        print("Example: python decompressor.py 1")
    else:
        book_id_to_decompress = sys.argv[1]
        decompress_file(book_id_to_decompress)
