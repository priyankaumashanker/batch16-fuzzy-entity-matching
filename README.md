# Batch 16 Task 6: Fuzzy Vendor Entity Standardization

Cleans supplier names with regex, matches them to a master vendor list with RapidFuzz,
loads matches scoring 85 or more into `stg_standardized_vendor_invoices`, and writes the
rest to `output/manual_review_vendors.csv`.

## Setup
    python -m venv .venv
    pip install -r requirements.txt

Copy `config/settings.example.ini` to `config/settings.ini` and set your database password.

## Run
    python src/standardize_vendors.py

If PostgreSQL is unreachable, the script uses a local SQLite file (`pharma_ops.db`).
Each run replaces the staging table contents.
