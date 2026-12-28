# Nuataaq Google Product Reviews Feed (Automated)

Hands-off **weekly** sync from the **Judge.me REST API** to a validated **Google Product Reviews v2.4 XML** feed hosted on **GitHub Pages** for **Google Merchant Center Scheduled Fetch** — plus a `status.json` endpoint read automatically by the **Google Reviews** card in **Nuataaq OS**.

## How It Works
- Runs **weekly every Monday at 09:00 UTC** via GitHub Actions (plus manual trigger via **Run workflow**).
- Fetches all reviews from Judge.me (`https://api.judge.me/api/v1/reviews`).
- Filters out:
  - Amazon / marketplace / anonymous imports
  - Hidden, unpublished, or spam reviews
  - Store-only reviews (no product) or empty-body ratings
  - Company (`@nuataaq.com`) and excluded emails stored in GitHub Secrets
  - Duplicate reviews from the same reviewer on the same SKU
- Validates every build against Google's official `schema/product_reviews_2.4.xsd`, enforces a `>= 50` review safety floor, and checks that no email addresses appear in the XML.
- Publishes cleanly to GitHub Pages without creating noisy git commits.

---

## One-Time Setup (5 Minutes)

### 1. Create a GitHub Repository & Upload This Folder
1. Create a new **Public** repository on GitHub (e.g., `nuataaq-google-reviews` — public is required for free GitHub Pages, and **no secrets or personal emails live in this repo**).
2. Push **only** the contents of this `google-reviews-feed/` folder to that repo:
   ```powershell
   cd "c:\Users\00rsw\Downloads\Shopify Assisstant\google-reviews-feed"
   git init -b main
   git add .
   git commit -m "Initial automated Google Product Reviews feed"
   git remote add origin https://github.com/<YOUR_GITHUB_USERNAME>/nuataaq-google-reviews.git
   git push -u origin main
   ```

### 2. Add Two Encrypted GitHub Secrets
In your new GitHub repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

1. **`JUDGEME_API_TOKEN`**
   - Value: Your **Private API Token** from **Judge.me → Settings → Integrations → Developers → Judge.me API**
2. **`EXCLUDED_EMAILS`**
   - Value: Comma-separated list of any founder/family/friend emails that should be excluded from Google Shopping (kept encrypted in GitHub Secrets, never committed to code).

### 3. Enable GitHub Pages
1. In your GitHub repo, go to **Settings → Pages**.
2. Under **Build and deployment → Source**, choose **GitHub Actions**.

### 4. Run It Once & Verify the Live XML URL
1. Go to **Actions → Update Google Product Reviews Feed → Run workflow**.
2. Wait ~20 seconds for the green checkmark.
3. Open your live feed URL in a browser to confirm it loads cleanly:
   ```
   https://<YOUR_GITHUB_USERNAME>.github.io/nuataaq-google-reviews/google_product_reviews_feed.xml
   ```

### 5. Connect Scheduled Fetch in Google Merchant Center
1. Go to **Google Merchant Center → Reviews → Product reviews data sources**.
2. Click **Add product reviews data source** → **Add product reviews from a file** → **Enter a link to your file**.
3. Paste your GitHub Pages URL:
   `https://<YOUR_GITHUB_USERNAME>.github.io/nuataaq-google-reviews/google_product_reviews_feed.xml`
4. Set fetch frequency to **Weekly (Mondays at 12:00 PM UTC)** (runs 3 hours after GitHub Actions refreshes the file).
5. Once GMC confirms **55+ reviews / No issues found** on the Scheduled Fetch source, delete the temporary manual upload source so you only have one clean feed.

### 6. Connect to the Tiny Google Reviews Card in Nuataaq OS
1. In **Nuataaq OS**, click the **Google Reviews** dual-light pill in the top Monitors bar.
2. Paste your GitHub Pages status URL:
   `https://<YOUR_GITHUB_USERNAME>.github.io/nuataaq-google-reviews/status.json`
3. Click **Save** — Light 1 stays **green** while weekly syncs stay fresh (`>= 50` reviews), and Light 2 stays **gray** until Judge.me's native eligible count hits `50`, when it turns **blue** so you know you can switch back to Judge.me's native sync.

---

## Adding Future Products
When Nuataaq launches a new bottle/SKU, add its Shopify handle, `external_id`, `gtins`, `mpns`, and `skus` to `PRODUCTS` in `generate_feed.py` and push — the next weekly run will automatically include its reviews.
