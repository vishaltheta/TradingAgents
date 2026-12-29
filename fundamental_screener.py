import time

import pandas as pd
import requests
import yfinance as yf

# Erstelle eine eigene Session mit Browser-User-Agent, um 401-Sperren zu verhindern
session = requests.Session()
session.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (MacBook-Pro; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        )
    }
)


def evaluate_stock_buckets(ticker_symbol: str) -> dict:
    """Evaluiert Solvenz, Qualität und Bewertung.

    Greift sicher auf Yahoo-Daten zu und verhindert 401-Abstürze.
    """
    report = {
        "Ticker": ticker_symbol,
        "Bucket 1 (Solvency)": {"Passed": False, "Metrics": {}},
        "Bucket 2 (Quality)": {"Passed": False, "Metrics": {}},
        "Bucket 3 (Valuation)": {"Passed": False, "Metrics": {}},
        "Overall High Conviction": False,
    }

    try:
        # Ticker-Objekt mit expliziter Session initialisieren
        stock = yf.Ticker(ticker_symbol, session=session)

        # Kurze Pause, um Rate-Limits / IP-Sperren von Yahoo zu vermeiden
        time.sleep(0.15)

        # Sichere Abfrage von Info
        try:
            info = stock.info or {}
        except Exception:
            info = {}

        # Sichere Abfrage der Finanzdaten
        try:
            financials = stock.financials
            bs = stock.balance_sheet
        except Exception:
            financials = pd.DataFrame()
            bs = pd.DataFrame()

        # ==========================================
        # BUCKET 1: SURVIVAL & SOLVENCY
        # ==========================================
        debt_to_ebitda = info.get("debtToEbitda")
        interest_coverage = None

        if (
            financials is not None
            and not financials.empty
            and bs is not None
            and not bs.empty
        ):
            try:
                ebit = float(financials.loc["Operating Income"].iloc[0])
                if "Interest Expense" in financials.index:
                    interest_exp = abs(
                        float(financials.loc["Interest Expense"].iloc[0])
                    )
                    if interest_exp > 0:
                        interest_coverage = ebit / interest_exp

                if debt_to_ebitda is None and "Total Debt" in bs.index:
                    total_debt = float(bs.loc["Total Debt"].iloc[0])
                    ebitda = (
                        float(financials.loc["EBITDA"].iloc[0])
                        if "EBITDA" in financials.index
                        else ebit * 1.15
                    )
                    if ebitda > 0:
                        debt_to_ebitda = total_debt / ebitda
            except Exception:
                pass

        b1_rule1 = (debt_to_ebitda is not None) and (debt_to_ebitda < 2.5)
        b1_rule2 = (interest_coverage is not None) and (interest_coverage > 5.0)
        b1_passed = b1_rule1 or b1_rule2

        report["Bucket 1 (Solvency)"]["Passed"] = b1_passed
        report["Bucket 1 (Solvency)"]["Metrics"] = {
            "Debt/EBITDA": (
                round(float(debt_to_ebitda), 2)
                if debt_to_ebitda is not None
                else "N/A"
            ),
            "Interest Coverage": (
                round(float(interest_coverage), 2)
                if interest_coverage is not None
                else "N/A"
            ),
        }

        # ==========================================
        # BUCKET 2: QUALITY & MOAT
        # ==========================================
        roa = info.get("returnOnAssets")
        roic = None

        if (
            financials is not None
            and not financials.empty
            and bs is not None
            and not bs.empty
        ):
            try:
                ebit = float(financials.loc["Operating Income"].iloc[0])
                total_debt = (
                    float(bs.loc["Total Debt"].iloc[0])
                    if "Total Debt" in bs.index
                    else 0
                )
                equity = float(bs.loc["Stockholders Equity"].iloc[0])
                cash = (
                    float(bs.loc["Cash And Cash Equivalents"].iloc[0])
                    if "Cash And Cash Equivalents" in bs.index
                    else 0
                )

                invested_capital = total_debt + equity - cash
                if invested_capital > 0:
                    roic = ebit / invested_capital
            except Exception:
                pass

        b2_rule1 = (roic is not None) and (roic > 0.15)
        b2_rule2 = (roa is not None) and (roa > 0.07)
        b2_passed = b2_rule1 or b2_rule2

        report["Bucket 2 (Quality)"]["Passed"] = b2_passed
        report["Bucket 2 (Quality)"]["Metrics"] = {
            "ROIC": (
                f"{round(float(roic) * 100, 2)}%" if roic is not None else "N/A"
            ),
            "ROA": (
                f"{round(float(roa) * 100, 2)}%" if roa is not None else "N/A"
            ),
        }

        # ==========================================
        # BUCKET 3: VALUATION & GROWTH
        # ==========================================
        peg_ratio = info.get("pegRatio")
        forward_pe = info.get("forwardPE")

        b3_rule1 = (peg_ratio is not None) and (0 < peg_ratio < 1.0)
        b3_rule2 = (forward_pe is not None) and (0 < forward_pe < 20.0)
        b3_passed = b3_rule1 or b3_rule2

        report["Bucket 3 (Valuation)"]["Passed"] = b3_passed
        report["Bucket 3 (Valuation)"]["Metrics"] = {
            "PEG Ratio": (
                round(float(peg_ratio), 2) if peg_ratio is not None else "N/A"
            ),
            "Forward P/E": (
                round(float(forward_pe), 2) if forward_pe is not None else "N/A"
            ),
        }

        report["Overall High Conviction"] = b1_passed and b2_passed and b3_passed

    except Exception:
        # Stiller Fallback bei unvorhergesehenen API-Sperren
        pass

    return report
