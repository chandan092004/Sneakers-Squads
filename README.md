# 👟 SNEAKER SQUAD — Full-Stack Django E-Commerce Platform

A secure, production-hardened Django e-commerce application for **Sneaker Squad**, featuring curated Men's and Women's sneakers, Anti-Gravity sneaker care accessories, customer accounts with saved addresses & wishlist, Razorpay & COD checkout with atomic stock management, GST tax invoices, verified buyer reviews with photo uploads, and a Pandas-powered rule-based sneaker recommendation chatbot.

---

## 🛠️ Technology Stack

- **Backend:** Python 3, Django
- **Database:** SQLite (`db.sqlite3` active default) with `dj-database-url` support for external databases (`DATABASE_URL`)
- **Frontend:** Django Templates, Vanilla HTML5, CSS3, ES6 JavaScript, FontAwesome, Progressive Web App (`manifest.json` + `sw.js`)
- **Payments:** Razorpay Gateway (with cryptographic HMAC signature verification & dev-only simulator fallback) + Cash on Delivery (COD)
- **Recommendations & Search:** Pandas DataFrame rule-based engine (`chatbot/engine.py`) with pure-Python DataFrame fallback when Pandas is absent in slim serverless bundles
- **Image Processing:** Pillow (image upload validation & catalog optimization)

---

## 📂 Project Structure

```text
├── accounts/                 # Auth, persistent sessions, OTP reset, orders, Razorpay, catalog models, admin, tests
│   ├── management/commands/  # Catalog seeding & validation CLI commands
│   └── migrations/           # Non-destructive schema migrations
├── chatbot/                  # Rule-based + Pandas DataFrame sneaker finder, VFM deals, order lookup, Offers
├── sneakerweb/               # Project settings, root URL routing, storefront views, WSGI/ASGI
├── templates/                # Responsive Django templates (Home, Men, Women, Accessories, About, Contact, Product Detail, Dashboard, Invoice, Admin)
├── static/                   # CSS stylesheets, JS engines, PWA manifest/SW, accessory images
├── media/                    # Product images, user avatars, review photos
├── manage.py
├── requirements.txt
├── run.py                    # Local development server launcher
└── vercel.json               # Serverless deployment configuration
```

---

## ✨ Core Features

- **Strict Catalog Separation:** Dedicated Men's (`men`), Women's (`women`), and Sneaker Care Accessories (`accessories`) catalogs with subcategory & tag filtering and zero duplicate images.
- **About Us & Support:** Brand story page (`/about/`), FAQ & support ticketing (`/contact/`), and persisted newsletter subscriptions.
- **Persistent Customer Portal (`/dashboard/`):** Profile management with validated avatar uploads, multiple delivery addresses with default toggling, wishlist with "Move to Bag", live order status stepper, and printable GST Tax Invoices (`/accounts/order/<order_id>/invoice/`).
- **Secure Checkout & Razorpay Verification:** Server-side price, Offer coupon (`SQUAD20`, `FIRST10`, `FREESHIP`), and shipping calculation inside `transaction.atomic()`, stock checks & automatic stock restoration on cancellation/failure, and strict Razorpay signature verification.
- **Customer Reviews:** Star rating breakdown, verified buyer detection from actual orders, and validated on-feet photo uploads.
- **AI Sneaker Assistant (`/chatbot/api/`):** Interactive Sneaker Quiz, head-to-head comparison, Value-For-Money (VFM) ranking, similar sneaker matching, and authenticated order tracking.

---

## ⚙️ Environment Variables Setup

Create a `.env` file in the project root (never commit `.env` to Git):

```env
# Django Core
DJANGO_SECRET_KEY=replace-with-a-long-random-secret-key
DEBUG=True
ALLOWED_HOSTS=127.0.0.1,localhost,.vercel.app

# Optional External Database (falls back to db.sqlite3 if omitted)
# DATABASE_URL=postgres://user:password@host:5432/dbname

# Email (SMTP for OTP password reset & welcome emails; uses console backend if unset)
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=your-email@example.com
EMAIL_HOST_PASSWORD=your-app-password
DEFAULT_FROM_EMAIL=SNEAKER SQUAD <your-email@example.com>

# Razorpay Payment Gateway (leave blank in local dev to use DEBUG simulator)
RAZORPAY_KEY_ID=
RAZORPAY_KEY_SECRET=
RAZORPAY_ALLOW_TEST_SIMULATOR=True

# Optional SMS OTP via Fast2SMS
FAST2SMS_API_KEY=
```

---

## 🏁 Installation, Migrations & Running Locally

### 1. Clone & Activate Virtual Environment
```bash
git clone https://github.com/chandan092004/Sneakers-Squads.git
cd Sneakers-Squads
python -m venv venv
# Windows:
venv\Scripts\activate
# macOS / Linux:
source venv/bin/activate
```

### 2. Install Dependencies
```bash
pip install -r requirements.txt
```

### 3. Database Migrations (Safe / Non-Destructive)
```bash
python manage.py makemigrations --check --dry-run
python manage.py migrate
```

### 4. Create Superuser (Optional for Admin Access)
```bash
python manage.py createsuperuser
```

### 5. Run the Server
```bash
python manage.py runserver
# Or use the local network runner:
python run.py
```

Visit `http://127.0.0.1:8000/` (Storefront) or `http://127.0.0.1:8000/admin/` (Admin Control Hub).

---

## 🧪 Testing & Verification

Run system checks, migration verification, and the full automated test suite:

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

---

## 🚀 Deployment (Vercel)

1. Configure environment variables (`DJANGO_SECRET_KEY`, `DEBUG=False`, `ALLOWED_HOSTS`, `EMAIL_*`, `RAZORPAY_*`, and optional `DATABASE_URL`) in Vercel Project Settings.
2. Static assets are collected via `build_files.sh` (`python3 manage.py collectstatic --noinput --clear`) and served with WhiteNoise.
3. For persistent multi-region production writes on serverless platforms, configure an external `DATABASE_URL` instead of ephemeral `/tmp/db.sqlite3`.
