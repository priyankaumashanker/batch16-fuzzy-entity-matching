##############################################################################
# Script Name   : standardize_vendors.py                                     
# Objective     : Clean and standardize messy supplier names from vendor     
#                 invoices, match them to the approved master vendor list    
#                 using regex normalization and RapidFuzz, load matches      
#                 scoring 85 or more into the database, and send the rest    
#                 to a CSV file for manual review, with every step logged.   
# Created By    : Priyanka U                                                 
# Created Date  : 22.12.2026                                                 
# Modified By   :                                                            
# Modified Date :                                                            
##############################################################################

# PSEUDOCODE
# 1. Load the configuration and set up logging.
# 2. Connect to the database and create the table.
# 3. Read the master vendor and raw invoice files.
# 4. Normalize the vendor names.
# 5. Match each invoice name (exact first, then fuzzy).
# 6. Save scores >= 85 to the database; send the rest to manual review.
# 7. Log the summary counts.

# ---- Standard library imports ----
import configparser
import logging
import re
import sys
from pathlib import Path

# ---- Third-party imports ----
import pandas as pd
from rapidfuzz import fuzz, process
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import SQLAlchemyError

# Project root = parent of the src/ folder, so paths work from any directory
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "settings.ini"
TARGET_TABLE = "stg_standardized_vendor_invoices"

# Module-level logger; handlers are attached in setup_logging()
logger = logging.getLogger("fuzzy_matching")

# ---- Pre-compiled regex patterns (compiled once, reused for every name) ----
# Abbreviations to expand, using word boundaries so root words stay intact
_ABBREVIATIONS = [
    (re.compile(r"\bpharma\b"), "pharmaceuticals"),
    (re.compile(r"\bres\b"), "research"),
]
# Legal entity suffixes to strip (\b prevents e.g. "ag" matching in "diagnostics")
_LEGAL_SUFFIXES = re.compile(
    r"\b(pvt|private|ltd|limited|inc|incorporated|llc|llp|corp|corporation|ag|gmbh)\b"
)
# Anything that is not a lowercase letter, digit or whitespace
_NOISE = re.compile(r"[^a-z0-9\s]")
# One or more whitespace characters
_WHITESPACE = re.compile(r"\s+")


# --------------------------------------------------------------------------- #
# Part A: configuration, logging, schema
# --------------------------------------------------------------------------- #
def load_config(path: Path = CONFIG_PATH) -> configparser.ConfigParser:
    # Read runtime settings from the ini file (no hardcoded paths/credentials)
    config = configparser.ConfigParser()
    if not config.read(path):
        raise FileNotFoundError(f"Config file not found: {path}")
    return config


def resolve(path_str: str) -> Path:
    # Turn a relative path from the config into an absolute path under the project root
    p = Path(path_str)
    return p if p.is_absolute() else PROJECT_ROOT / p


def setup_logging(log_file: Path) -> None:
    # Make sure the log folder exists before the file handler opens the file
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    logger.setLevel(logging.INFO)
    # Clear old handlers so repeated calls do not duplicate log lines
    logger.handlers.clear()
    # Send every message to both the terminal (stdout) and the log file
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(log_file)):
        handler.setFormatter(fmt)
        logger.addHandler(handler)


def build_engine(config: configparser.ConfigParser) -> Engine:
    # Try PostgreSQL first; fall back to the SQLite URI if it is unreachable
    db = config["database"]
    url = URL.create(
        "postgresql+psycopg2",
        username=db["user"],
        password=db["password"],
        host=db["host"],
        port=int(db["port"]),
        database=db["dbname"],
    )
    try:
        engine = create_engine(url, connect_args={"connect_timeout": 3})
        # Open and close a connection just to confirm the server is reachable
        with engine.connect():
            pass
        logger.info("Connected to PostgreSQL at %s:%s", db["host"], db["port"])
        return engine
    except (SQLAlchemyError, ImportError) as exc:
        # Covers server down, bad credentials, or psycopg2 not installed
        fallback = db.get("fallback_uri", "sqlite:///pharma_ops.db")
        logger.warning("PostgreSQL unavailable (%s); using fallback %s", type(exc).__name__, fallback)
        return create_engine(fallback)


def init_schema(engine: Engine, sql_file: Path) -> None:
    # Read the DDL script from disk
    ddl = sql_file.read_text(encoding="utf-8")
    # Run inside one transaction so the schema is either fully created or not at all
    with engine.begin() as conn:
        # Split on ';' and skip empty pieces so each statement runs on its own
        for statement in filter(None, (s.strip() for s in ddl.split(";"))):
            conn.execute(text(statement))
    logger.info("Schema initialised from %s", sql_file.name)


# --------------------------------------------------------------------------- #
# Part B: normalization
# --------------------------------------------------------------------------- #
def normalize_vendor_name(text: str) -> str:
    # Pure function used for BOTH invoice names and master names
    # Step 1: lowercase and trim boundary whitespace
    text = str(text).lower().strip()
    # Step 2: expand abbreviations (pharma -> pharmaceuticals, res -> research)
    for pattern, replacement in _ABBREVIATIONS:
        text = pattern.sub(replacement, text)
    # Step 3: remove legal entity designations (pvt, ltd, inc, ag, gmbh, ...)
    text = _LEGAL_SUFFIXES.sub("", text)
    # Step 4: replace punctuation/symbols with a space
    text = _NOISE.sub(" ", text)
    # Step 5: collapse repeated whitespace and strip the ends
    return _WHITESPACE.sub(" ", text).strip()


# --------------------------------------------------------------------------- #
# Part C: matching
# --------------------------------------------------------------------------- #
def build_lookup(master_df: pd.DataFrame) -> dict:
    # Map each normalized master name to its original (vendor_id, vendor_name)
    return {
        normalize_vendor_name(row.vendor_name): (row.vendor_id, row.vendor_name)
        for row in master_df.itertuples(index=False)
    }


def match_invoices(invoices: pd.DataFrame, lookup: dict, threshold: float):
    # Collect auto-matched rows and manual-review rows separately
    matched, review = [], []
    # Normalized master names used as the choices for fuzzy matching
    keys = list(lookup.keys())
    # Counters for the final run summary
    stats = {"exact": 0, "fuzzy": 0, "review": 0}

    for inv in invoices.itertuples(index=False):
        cleaned = normalize_vendor_name(inv.raw_vendor_name)

        if cleaned in lookup:
            # Identical after normalization -> exact match with perfect score
            key, score, method = cleaned, 100.0, "EXACT"
        else:
            # token_sort_ratio ignores word order and tolerates small typos
            result = process.extractOne(cleaned, keys, scorer=fuzz.token_sort_ratio)
            # extractOne returns None when there are no choices, so check first
            if result is None:
                key, score, method = None, 0.0, "FUZZY"
            else:
                # result is (matched_string, score, index)
                key, score, _ = result
                score, method = round(float(score), 2), "FUZZY"

        # Look up the original master entity for the best candidate (if any)
        vendor_id, vendor_name = lookup[key] if key is not None else (None, None)
        # Fields shared by both output types
        base = {
            "invoice_id": inv.invoice_id,
            "raw_vendor_name": inv.raw_vendor_name,
        }
        tail = {
            "invoice_amount_usd": inv.invoice_amount_usd,
            "invoice_date": inv.invoice_date,
        }

        if score >= threshold:
            # High confidence -> auto-match, will be loaded to the database
            matched.append({**base, "matched_vendor_id": vendor_id,
                            "matched_vendor_name": vendor_name,
                            "similarity_score": score, "match_method": method, **tail})
            stats["exact" if method == "EXACT" else "fuzzy"] += 1
            logger.info("%s -> %s (%s, %.2f) AUTO-MATCH", inv.invoice_id, vendor_id, method, score)
        else:
            # Low confidence -> keep the closest candidate for a human to review
            review.append({**base, **tail, "candidate_vendor_id": vendor_id,
                           "candidate_vendor_name": vendor_name,
                           "similarity_score": score, "match_method": "REJECTED"})
            stats["review"] += 1
            logger.info("%s -> closest %s (%.2f) MANUAL REVIEW", inv.invoice_id, vendor_id, score)

    return pd.DataFrame(matched), pd.DataFrame(review), stats


# --------------------------------------------------------------------------- #
# Part D: persistence & export
# --------------------------------------------------------------------------- #
def persist_matches(engine: Engine, matched_df: pd.DataFrame) -> None:
    # Nothing to load if no record cleared the threshold
    if matched_df.empty:
        logger.info("No auto-matched records to persist")
        return
    # One transaction: if anything fails, the delete and insert are both rolled back
    with engine.begin() as conn:
        # Clear previous staging data so re-runs do not hit primary key conflicts
        conn.execute(text(f"DELETE FROM {TARGET_TABLE}"))
        matched_df.to_sql(name=TARGET_TABLE, con=conn, if_exists="append", index=False)
    logger.info("Persisted %d rows to %s", len(matched_df), TARGET_TABLE)


def main() -> None:
    # Load settings and resolve all configured file paths
    config = load_config()
    paths = {k: resolve(v) for k, v in config["paths"].items()}
    threshold = config.getfloat("matching", "auto_match_threshold")

    # Ensure the logs/ and output/ folders exist before writing anything
    for p in (paths["log_file"], paths["manual_review_csv"]):
        p.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(paths["log_file"])
    logger.info("Pipeline started (threshold=%.1f)", threshold)

    # Connect to the database and make sure the staging table exists
    engine = build_engine(config)
    init_schema(engine, paths["sql_init_file"])

    # Read the input CSVs; convert invoice_date text to real date objects
    master_df = pd.read_csv(paths["master_vendors_csv"])
    invoices = pd.read_csv(paths["raw_invoices_csv"])
    invoices["invoice_date"] = pd.to_datetime(invoices["invoice_date"]).dt.date

    # Build the master lookup and route every invoice
    lookup = build_lookup(master_df)
    matched_df, review_df, stats = match_invoices(invoices, lookup, threshold)

    # Save auto-matched rows to the database and review rows to CSV
    persist_matches(engine, matched_df)
    review_df.to_csv(paths["manual_review_csv"], index=False)
    logger.info("Manual review queue written to %s", paths["manual_review_csv"])

    # Final run-level summary
    logger.info(
        "SUMMARY | total=%d | exact=%d | fuzzy_auto=%d | manual_review=%d",
        len(invoices), stats["exact"], stats["fuzzy"], stats["review"],
    )


# Run only when executed directly, not when imported
if __name__ == "__main__":
    main()
