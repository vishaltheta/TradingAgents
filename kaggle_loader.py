import glob
import os

import pandas as pd


def load_kaggle_price_data(
    data_dir: str = "./data",
) -> dict[str, pd.DataFrame]:
    """Scans the downloaded Kaggle directory (including letter subfolders) and loads all stock CSVs into a dictionary mapped by ticker symbol."""
    stock_data = {}

    if not os.path.exists(data_dir):
        print(f"[Error] Directory '{data_dir}' not found.")
        return stock_data

    # Enable recursive searching (**/*.csv) to traverse subfolders (A/, B/, C/, etc.)
    csv_files = glob.glob(
        os.path.join(data_dir, "**", "*.csv"), recursive=True
    )

    if not csv_files:
        print(f"[Error] No CSV files found inside '{data_dir}' or its subfolders.")
        return stock_data

    print(f"[Info] Found {len(csv_files)} CSV files. Loading data into memory...")

    for file_path in csv_files:
        filename = os.path.basename(file_path)
        ticker = os.path.splitext(filename)[0].upper()

        try:
            df = pd.read_csv(file_path)

            # Standardize column headers
            df.columns = [col.capitalize() for col in df.columns]

            if "Date" in df.columns:
                df["Date"] = pd.to_datetime(df["Date"])
                df = df.sort_values("Date").reset_index(drop=True)

            stock_data[ticker] = df
        except Exception:
            continue

    return stock_data


if __name__ == "__main__":
    data = load_kaggle_price_data()
    print(f"[Success] Loaded {len(data)} stocks locally across all subfolders.")
