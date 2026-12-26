import os
import io
import re
import pandas as pd
import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor

# ---------- SETTINGS (change only these) ----------
MIN_STOCK = 8                    # DCS stock below this number is sent as 0
EAN_FILE = 'eans.txt'            # your EAN list, one EAN per line
OUTPUT_FILE = 'dcs_products.csv' # the file that Base imports
# --------------------------------------------------

STATUS_COL = 'Lagerstatus [Ja Lager eller leveringstiden for varen]'

# 1. Fetch DCS feed
feed_url = os.environ.get("DCS_FEED_URL")
if not feed_url:
    raise SystemExit("DCS_FEED_URL secret is missing in GitHub settings.")

response = requests.get(feed_url, timeout=180)
response.raise_for_status()

# 2. Load CSV data (everything as text, so EANs are never changed)
df = pd.read_csv(io.StringIO(response.text), sep=';', quotechar='"', dtype=str)
df.columns = df.columns.str.strip()
df['EAN_Clean'] = df['EAN nummer'].astype(str).str.strip().str.zfill(13)

# 3. Read your EAN list from eans.txt
target = set()
with open(EAN_FILE, encoding='utf-8-sig') as f:
    for line in f:
        digits = re.sub(r'\D', '', line)
        if digits:
            target.add(digits.zfill(13))

df_whitelist = df[df['EAN_Clean'].isin(target)].copy()

# Safety: if nothing matched, stop so the old CSV on GitHub is kept
if len(df_whitelist) == 0:
    raise SystemExit("No products matched the EAN list. CSV not updated.")

# Write EANs that are in your list but not in the DCS feed
missing = sorted(target - set(df_whitelist['EAN_Clean']))
with open('missing_eans.txt', 'w', encoding='utf-8') as f:
    f.write("\n".join(missing))
print(f"EANs in list: {len(target)} | found in DCS: {len(df_whitelist)} | not in DCS: {len(missing)}")

# 4. Stock rule: products always stay in the CSV
# Beholdning = DCS own warehouse only (external stock is not included)
df_whitelist['Stock'] = pd.to_numeric(df_whitelist['Beholdning'], errors='coerce').fillna(0).astype(int)
status = df_whitelist[STATUS_COL].astype(str).str.strip().str.lower()
in_stock = status.isin(['ja', 'yes'])
low = (df_whitelist['Stock'] < MIN_STOCK) | (~in_stock)
df_whitelist.loc[low, 'Stock'] = 0
df_whitelist['Beholdning'] = df_whitelist['Stock']

# 5. Parse price column
price_col = next((col for col in df_whitelist.columns if 'pris' in col.lower() or 'price' in col.lower()), 'Pris')
df_whitelist['Parsed_Price'] = pd.to_numeric(df_whitelist[price_col].astype(str).str.replace(',', '.', regex=False), errors='coerce').fillna(0)

# 5b. If DCS has several items with the same EAN, keep only one:
# the one with the most stock first, then the cheapest
df_whitelist = df_whitelist.sort_values(['Stock', 'Parsed_Price'], ascending=[False, True])
df_whitelist = df_whitelist.drop_duplicates(subset='EAN_Clean', keep='first')

df_final = df_whitelist.drop(columns=['EAN_Clean']).copy()

# 6. Authenticated scraper session (pictures)
session = requests.Session()
session.get("https://dcs.dk/", headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})

debug_logs = []

def get_images(row):
    product_link = row.get('Produkt link', '')
    item_name = row.get('Varenavn', 'Unknown')
    images = []

    if isinstance(product_link, str) and product_link.startswith('http'):
        try:
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Referer': 'https://dcs.dk/'
            }
            res = session.get(product_link, headers=headers, timeout=10)
            debug_logs.append(f"Item: {item_name} | Status: {res.status_code} | Link: {product_link}")

            if res.status_code == 200:
                soup = BeautifulSoup(res.text, 'html.parser')

                # Scan script elements
                scripts = soup.find_all('script')
                for script in scripts:
                    if script.string and '/upload/products/' in script.string:
                        found = re.findall(r'\/upload\/products\/[a-zA-Z0-9_\/.-]+\.(?:jpg|jpeg|png)', script.string)
                        for f in found:
                            full_url = f.startswith('http') and f or f"https://dcs.dk{f if f.startswith('/') else '/' + f}"
                            cleaned = full_url.replace('/cache/product_list_grid/', '/').replace('/cache/product_view_main/', '/')
                            if cleaned not in images:
                                images.append(cleaned)

                # Fallback to img tags
                if not images:
                    img_tags = soup.find_all('img', src=lambda s: s and '/upload/products/' in s)
                    for img in img_tags:
                        src = img.get('src', '')
                        if 'brand' in src.lower() or 'logo' in src.lower():
                            continue
                        full_url = src if src.startswith('http') else f"https://dcs.dk{src}"
                        cleaned = full_url.replace('/cache/product_list_grid/', '/').replace('/cache/product_view_main/', '/')
                        if cleaned not in images:
                            images.append(cleaned)
        except Exception as e:
            debug_logs.append(f"Error scraping {product_link}: {str(e)}")

    return images

print("Extracting images...")
rows = df_final.to_dict('records')
with ThreadPoolExecutor(max_workers=5) as executor:
    all_images = list(executor.map(get_images, rows))

# Write debug log so we can inspect it in GitHub
with open('scraper_debug.txt', 'w', encoding='utf-8') as f:
    f.write("\n".join(debug_logs))

# Assign extracted images across 16 image columns
for i in range(16):
    col_name = f'Image_URL_{i+1}'
    df_final[col_name] = [imgs[i] if len(imgs) > i else '' for imgs in all_images]

# 7. Save output file
df_final.to_csv(OUTPUT_FILE, sep=';', index=False)
zero_count = int((df_final['Stock'] == 0).sum())
print(f"Sync finished. {OUTPUT_FILE} updated with {len(df_final)} items ({zero_count} with stock 0).")
