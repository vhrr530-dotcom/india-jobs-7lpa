import os
import re
import math
import time
import requests
from datetime import datetime
from jobspy import scrape_jobs
from supabase import create_client, Client

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_KEY"]
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

TARGET_QUERIES = [
    "Business Analyst",
    "Data Analyst",
    "Product Analyst",
    "Financial Analyst",
    "Operations Analyst",
    "Management Trainee",
    "Graduate Engineer Trainee",
    "Sales Trainee",
    "Business Development Executive"
]

MIN_ANNUAL_INR = 700_000

# Cached AmbitionBox-style benchmark table (company_lower, role_keyword) -> (min_lpa, max_lpa)
COMPANY_BENCHMARKS = {
    ("deloitte", "analyst"): (7.5, 13.0),
    ("ey", "analyst"): (7.0, 12.0),
    ("kpmg", "analyst"): (7.0, 12.5),
    ("pwc", "analyst"): (7.5, 13.0),
    ("accenture", "analyst"): (6.5, 11.5),
    ("amazon", "analyst"): (10.0, 18.0),
    ("swiggy", "analyst"): (10.0, 17.0),
    ("zomato", "analyst"): (10.0, 18.0),
    ("razorpay", "analyst"): (11.0, 18.0),
    ("tata", "trainee"): (8.0, 12.0),
    ("hdfc", "trainee"): (7.0, 10.5),
    ("icici", "trainee"): (7.0, 10.0),
}

# Fallback role + experience benchmarks (annual INR)
ROLE_EXPERIENCE_BASE = {
    "product analyst":      {"Fresher": (7.5, 11.0), "0–2 Yrs": (8.5, 13.0), "2–5 Yrs": (12.0, 19.0), "5+ Yrs": (18.0, 28.0)},
    "data analyst":         {"Fresher": (6.5, 9.5),  "0–2 Yrs": (7.5, 11.5), "2–5 Yrs": (10.5, 16.5), "5+ Yrs": (16.0, 25.0)},
    "business analyst":     {"Fresher": (6.5, 9.5),  "0–2 Yrs": (7.5, 11.5), "2–5 Yrs": (10.5, 16.0), "5+ Yrs": (15.5, 24.0)},
    "financial analyst":    {"Fresher": (6.0, 9.0),  "0–2 Yrs": (7.0, 11.0), "2–5 Yrs": (10.0, 15.5), "5+ Yrs": (15.0, 24.0)},
    "operations analyst":   {"Fresher": (6.0, 8.5),  "0–2 Yrs": (7.0, 10.5), "2–5 Yrs": (9.5, 14.5),  "5+ Yrs": (14.0, 21.0)},
    "management trainee":   {"Fresher": (7.5, 12.0), "0–2 Yrs": (8.0, 13.0), "2–5 Yrs": (11.0, 16.0), "5+ Yrs": (15.0, 22.0)},
    "sales trainee":        {"Fresher": (5.5, 8.0),  "0–2 Yrs": (6.5, 9.5),  "2–5 Yrs": (9.0, 14.0),  "5+ Yrs": (13.0, 20.0)},
    "graduate engineer":    {"Fresher": (5.5, 8.5),  "0–2 Yrs": (6.5, 10.0), "2–5 Yrs": (9.5, 14.5),  "5+ Yrs": (14.0, 22.0)},
    "business development": {"Fresher": (5.0, 8.0),  "0–2 Yrs": (6.5, 10.0), "2–5 Yrs": (9.5, 15.0),  "5+ Yrs": (14.0, 22.0)},
}


def extract_experience(text: str) -> str:
    if not text:
        return "Not Specified"
    t = text.lower()
    if any(k in t for k in ["fresher", "0 years", "0-0", "0 - 0", "no experience"]):
        return "Fresher"
    match = re.search(r"(\d+)\s*(?:[-to–]+|\s*to\s*)\s*(\d+)\s*(?:yrs?|years?)", t)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        if low == 0 and high <= 2:
            return "0–2 Yrs"
        if low <= 2 and high <= 5:
            return "2–5 Yrs"
        if high > 5 or low >= 5:
            return "5+ Yrs"
    single = re.search(r"(\d+)\+?\s*(?:yrs?|years?)", t)
    if single:
        val = int(single.group(1))
        if val == 0:
            return "Fresher"
        if val <= 2:
            return "0–2 Yrs"
        if val <= 5:
            return "2–5 Yrs"
        return "5+ Yrs"
    return "Not Specified"


def parse_disclosed_salary(row) -> tuple[float | None, float | None]:
    """Check structured fields first, then regex parse title/description for LPA strings."""
    s_min = row.get("min_amount")
    s_max = row.get("max_amount")
    interval = str(row.get("interval", "")).lower()

    if s_min and not (isinstance(s_min, float) and math.isnan(s_min)):
        val_min = float(s_min)
        val_max = float(s_max) if (s_max and not (isinstance(s_max, float) and math.isnan(s_max))) else val_min
        if "month" in interval:
            val_min *= 12
            val_max *= 12
        return val_min, val_max

    text = f"{row.get('title', '')} {row.get('description', '')}"
    lpa_range = re.search(r"(\d+(?:\.\d+)?)\s*[-–to]+\s*(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|lac)", text, re.I)
    if lpa_range:
        return float(lpa_range.group(1)) * 100_000, float(lpa_range.group(2)) * 100_000

    lpa_single = re.search(r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?\s*p\.?a)", text, re.I)
    if lpa_single:
        val = float(lpa_single.group(1)) * 100_000
        return val, val

    return None, None


def estimate_salary(company: str, title: str, exp: str) -> tuple[float | None, float | None, str]:
    """Hybrid estimator: cached company/role lookup -> optional AmbitionBox fetch -> formula fallback."""
    comp_l = (company or "").lower()
    title_l = (title or "").lower()

    # 1. Cached company benchmark lookup
    for (c_key, r_key), (mn, mx) in COMPANY_BENCHMARKS.items():
        if c_key in comp_l and r_key in title_l:
            return mn * 100_000, mx * 100_000, "AmbitionBox Benchmark"

    # 2. Fallback role + experience dictionary
    lookup_exp = exp if exp in ("Fresher", "0–2 Yrs", "2–5 Yrs", "5+ Yrs") else "0–2 Yrs"
    for r_key, tiers in ROLE_EXPERIENCE_BASE.items():
        if r_key in title_l:
            mn, mx = tiers[lookup_exp]
            return mn * 100_000, mx * 100_000, "Role Formula"

    return None, None, "None"


def format_lpa(mn: float, mx: float, estimated: bool = False) -> str:
    prefix = "Est. " if estimated else ""
    mn_l = round(mn / 100_000, 1)
    mx_l = round(mx / 100_000, 1)
    if mn_l == mx_l:
        return f"{prefix}₹{mn_l} LPA"
    return f"{prefix}₹{mn_l} – ₹{mx_l} LPA"


def run_scraper():
    records_to_upsert = []
    seen_urls = set()

    for query in TARGET_QUERIES:
        try:
            df = scrape_jobs(
                site_name=["naukri", "linkedin", "indeed"],
                search_term=query,
                location="India",
                results_wanted=15,
                hours_old=6,
                country_indeed="India",
            )
        except Exception as e:
            print(f"[WARN] Query '{query}' failed: {e}")
            continue

        if df is None or df.empty:
            continue

        for _, row in df.iterrows():
            url = str(row.get("job_url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)

            title = str(row.get("title") or "Untitled Role").strip()
            company = str(row.get("company") or "Unknown Company").strip()
            location = str(row.get("location") or "India").strip()
            source = str(row.get("site") or "indeed").lower().strip()
            desc = str(row.get("description") or "")[:1200]
            exp_level = extract_experience(f"{title} {desc}")

            s_min, s_max = parse_disclosed_salary(row)
            if s_min is not None:
                if s_max < MIN_ANNUAL_INR and s_min < MIN_ANNUAL_INR:
                    continue  # Strictly exclude disclosed salaries below 7 LPA
                status = "Verified 7+ LPA"
                sal_source = "Disclosed"
                sal_display = format_lpa(s_min, s_max, estimated=False)
            else:
                s_min, s_max, sal_source = estimate_salary(company, title, exp_level)
                if s_min is None or s_max < MIN_ANNUAL_INR:
                    continue  # Only keep estimated roles that can realistically hit 7+ LPA
                status = "Estimated 7+ LPA"
                sal_display = format_lpa(s_min, s_max, estimated=True)

            date_val = row.get("date_posted")
            date_posted = str(date_val) if date_val and str(date_val) != "NaT" else datetime.utcnow().strftime("%Y-%m-%d")

            records_to_upsert.append({
                "job_url": url,
                "title": title,
                "company": company,
                "location": location,
                "source": source,
                "experience_level": exp_level,
                "salary_min": s_min,
                "salary_max": s_max,
                "salary_display": sal_display,
                "salary_status": status,
                "salary_source": sal_source,
                "description": desc,
                "date_posted": date_posted,
            })

        time.sleep(2)  # Polite pacing between queries

    if records_to_upsert:
        res = supabase.table("jobs").upsert(records_to_upsert, on_conflict="job_url").execute()
        print(f"[INFO] Upserted {len(records_to_upsert)} jobs into Supabase.")
    else:
        print("[INFO] No new 7+ LPA jobs found in this run.")


if __name__ == "__main__":
    run_scraper()
