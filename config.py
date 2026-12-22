import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
# LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:7b-instruct")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen3.5:9b")
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")

DATA_DIR = Path(os.getenv("DATA_DIR", str(PROJECT_ROOT / "data" / "processed")))
CHROMA_DIR = os.getenv("CHROMA_DIR", str(PROJECT_ROOT / "chroma_db"))
COLLECTION = "kiwi"

# CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", 900))
# CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", 150))
CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", 1800))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", 200))
TOP_K = int(os.getenv("TOP_K", 5))
# Cosine distance of the best match above which nothing relevant was found
# Measured on the 2026-11-29 index: full questions 0.21-0.43, one-word topics
# ("Mensa", "WLAN", "bafög") up to 0.48, gibberish ("hloo", "asdf", "lol") 0.51+.
MAX_DISTANCE = float(os.getenv("MAX_DISTANCE", 0.50))
