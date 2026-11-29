import sqlite3
from datetime import datetime, date
import db_engine

DATABASE_NAME = "expenses.db"

def get_db_connection():
    return db_engine.get_db_connection()

# ==================================================
# Database Setup & Schema Evolution (v2.0)
# ==================================================
def create_database():
    if db_engine.is_postgres():
        import db_migration
        conn = db_engine.get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'idx_users_last_active' LIMIT 1")
            if not cursor.fetchone():
                db_migration.create_postgres_schema(conn)
        finally:
            conn.close()
        return

    conn = db_engine._get_sqlite_connection()
    cursor = conn.cursor()


    # 1. Users Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password TEXT NOT NULL,
            currency_symbol TEXT DEFAULT '₹',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Check for missing columns in users (backward compatibility)
    cursor.execute("PRAGMA table_info(users)")
    user_cols = [row[1] for row in cursor.fetchall()]
    if 'currency_symbol' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN currency_symbol TEXT DEFAULT '₹'")
    if 'created_at' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN created_at TIMESTAMP")
        cursor.execute("UPDATE users SET created_at = datetime('now') WHERE created_at IS NULL")
    if 'phone' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN phone TEXT")
    if 'is_verified' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN is_verified INTEGER DEFAULT 0")
        # Mark existing users as verified so legacy logins still work
        cursor.execute("UPDATE users SET is_verified = 1 WHERE is_verified IS NULL OR is_verified = 0")
    if 'otp_code' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN otp_code TEXT")
    if 'otp_expires_at' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN otp_expires_at TIMESTAMP")
    if 'login_otp_code' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN login_otp_code TEXT")
    if 'login_otp_expires_at' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN login_otp_expires_at TIMESTAMP")
    if 'app_pin' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN app_pin TEXT")
    if 'is_pin_enabled' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN is_pin_enabled INTEGER DEFAULT 0")
    if 'privacy_mode' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN privacy_mode INTEGER DEFAULT 0")
    if 'currency_code' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN currency_code TEXT DEFAULT 'INR'")
    if 'last_login_at' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN last_login_at TIMESTAMP")
    if 'last_active_at' not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN last_active_at TIMESTAMP")

    # 2. Accounts / Wallets Table
    # Types: CASH, BANK, CREDIT_CARD, SAVINGS, OTHER
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            initial_balance REAL NOT NULL DEFAULT 0.0,
            current_balance REAL NOT NULL DEFAULT 0.0,
            credit_limit REAL DEFAULT 0.0,
            color_hex TEXT DEFAULT '#4F46E5',
            icon TEXT DEFAULT 'wallet',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("PRAGMA table_info(accounts)")
    account_cols = [row[1] for row in cursor.fetchall()]
    if 'credit_limit' not in account_cols:
        cursor.execute("ALTER TABLE accounts ADD COLUMN credit_limit REAL DEFAULT 0.0")

    # 3. Categories Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT NOT NULL,
            type TEXT NOT NULL CHECK(type IN ('EXPENSE', 'INCOME')),
            icon TEXT DEFAULT 'tag',
            color_hex TEXT DEFAULT '#6B7280',
            image_url TEXT,
            is_default INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    cursor.execute("PRAGMA table_info(categories)")
    cat_cols = [row[1] for row in cursor.fetchall()]
    if 'image_url' not in cat_cols:
        cursor.execute("ALTER TABLE categories ADD COLUMN image_url TEXT")

    # 4. Subcategories Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subcategories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
        )
    """)

    # User Hidden Categories & Subcategories (Per-User Delete/Hide)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_hidden_categories (
            user_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, category_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_hidden_subcategories (
            user_id INTEGER NOT NULL,
            subcategory_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, subcategory_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS email_otp_verifications (
            email TEXT PRIMARY KEY,
            otp_code TEXT NOT NULL,
            otp_expires_at TEXT NOT NULL,
            verified INTEGER DEFAULT 0,
            verify_token TEXT,
            attempts INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 5. Transactions Table (v2.0 Ledger: EXPENSE, INCOME, TRANSFER)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            target_account_id INTEGER,
            category_id INTEGER,
            subcategory_id INTEGER,
            transaction_type TEXT NOT NULL CHECK(transaction_type IN ('EXPENSE', 'INCOME', 'TRANSFER')),
            amount REAL NOT NULL,
            date TEXT NOT NULL,
            note TEXT,
            tag TEXT,
            is_recurring INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE,
            FOREIGN KEY (target_account_id) REFERENCES accounts(id) ON DELETE SET NULL,
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL,
            FOREIGN KEY (subcategory_id) REFERENCES subcategories(id) ON DELETE SET NULL
        )
    """)

    cursor.execute("PRAGMA table_info(transactions)")
    tx_cols = [row[1] for row in cursor.fetchall()]
    if 'client_uuid' not in tx_cols:
        cursor.execute("ALTER TABLE transactions ADD COLUMN client_uuid TEXT")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_uuid ON transactions(user_id, client_uuid) WHERE client_uuid IS NOT NULL;")

    # 6. Legacy Expenses Table (Retained for backwards compatibility)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            date TEXT NOT NULL,
            category TEXT NOT NULL,
            subcategory TEXT NOT NULL,
            amount REAL NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)

    # 7. Budgets Table (v2.0: Category-specific or Overall)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS budgets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            category_id INTEGER,
            month INTEGER NOT NULL,
            year INTEGER NOT NULL,
            amount REAL NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL
        )
    """)

    cursor.execute("PRAGMA table_info(budgets)")
    budget_cols = [row[1] for row in cursor.fetchall()]
    if 'category_id' not in budget_cols:
        cursor.execute("ALTER TABLE budgets ADD COLUMN category_id INTEGER")
    if 'created_at' not in budget_cols:
        cursor.execute("ALTER TABLE budgets ADD COLUMN created_at TIMESTAMP")
        cursor.execute("UPDATE budgets SET created_at = datetime('now') WHERE created_at IS NULL")

    # 8. Recurring Bills Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS recurring_bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            account_id INTEGER,
            category_id INTEGER,
            title TEXT NOT NULL,
            amount REAL NOT NULL,
            frequency TEXT NOT NULL DEFAULT 'MONTHLY',
            due_day INTEGER NOT NULL,
            next_due_date TEXT NOT NULL,
            auto_paid INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE SET NULL,
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL
        )
    """)

    # 9. Financial Goals Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS financial_goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            target_amount REAL NOT NULL,
            current_amount REAL NOT NULL DEFAULT 0.0,
            target_date TEXT,
            color_hex TEXT DEFAULT '#10B981',
            icon TEXT DEFAULT 'target',
            is_completed INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("PRAGMA table_info(financial_goals)")
    goal_cols = [row[1] for row in cursor.fetchall()]
    if 'start_date' not in goal_cols:
        cursor.execute("ALTER TABLE financial_goals ADD COLUMN start_date TEXT")

    # 9b. Isolated Goal Transactions Table (Savings Vault - Does not affect Total Expenses)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS goal_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            type TEXT NOT NULL CHECK(type IN ('DEPOSIT', 'WITHDRAWAL')),
            amount REAL NOT NULL,
            payment_method TEXT DEFAULT 'UPI',
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (goal_id) REFERENCES financial_goals(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    # 10. Notifications Table (Phase 10: Predictive Warning & Notification Alert System)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            type TEXT NOT NULL CHECK(type IN ('WARNING', 'DANGER', 'INFO', 'SUCCESS')),
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            category_id INTEGER,
            action_route TEXT,
            is_read INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    # 10b. Push Subscriptions & Notification Preferences (Phase 3 Web Push)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT,
            auth TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notification_preferences (
            user_id INTEGER PRIMARY KEY,
            budget_80 INTEGER DEFAULT 1,
            budget_100 INTEGER DEFAULT 1,
            bill_due INTEGER DEFAULT 1,
            security_alerts INTEGER DEFAULT 1,
            forecast INTEGER DEFAULT 1,
            goals INTEGER DEFAULT 1,
            weekly_summary INTEGER DEFAULT 1,
            unusual_spending INTEGER DEFAULT 1,
            all_off INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("PRAGMA table_info(notification_preferences)")
    pref_cols = [row[1] for row in cursor.fetchall()]
    for col in ['forecast', 'goals', 'weekly_summary', 'unusual_spending']:
        if col not in pref_cols:
            cursor.execute(f"ALTER TABLE notification_preferences ADD COLUMN {col} INTEGER DEFAULT 1")
    if 'all_off' not in pref_cols:
        cursor.execute("ALTER TABLE notification_preferences ADD COLUMN all_off INTEGER DEFAULT 0")

    # 10c. Automation & Real-World Intelligence Tables (Phase 6)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transaction_parse_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            source_type TEXT NOT NULL,
            raw_text TEXT,
            parsed_data_json TEXT,
            confidence TEXT,
            status TEXT DEFAULT 'PENDING',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subscription_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            amount REAL NOT NULL,
            frequency TEXT DEFAULT 'MONTHLY',
            last_charged_date TEXT,
            confidence TEXT,
            status TEXT DEFAULT 'PENDING',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS financial_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            alert_type TEXT NOT NULL,
            severity TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            supporting_metric TEXT,
            is_read INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notification_delivery_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            endpoint TEXT,
            payload_json TEXT,
            status TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS otp_dispatch_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            identifier TEXT NOT NULL,
            flow_type TEXT NOT NULL,
            channel TEXT DEFAULT 'EMAIL',
            provider TEXT,
            status TEXT DEFAULT 'PENDING',
            masked_code TEXT,
            ip_address TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 11. Performance Indexes
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_last_active ON users(last_active_at);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_otp_logs_created ON otp_dispatch_logs(created_at);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_categories_user ON categories(user_id, type);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_transactions_user_date ON transactions(user_id, date);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_transactions_account ON transactions(account_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_transactions_type ON transactions(user_id, transaction_type);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_transactions_user_type_date ON transactions(user_id, transaction_type, date);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_budgets_user_period ON budgets(user_id, month, year);")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_budgets_unique_overall ON budgets (user_id, month, year) WHERE category_id IS NULL;")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_budgets_unique_cat ON budgets (user_id, category_id, month, year) WHERE category_id IS NOT NULL;")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_goals_user ON financial_goals(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_bills_user ON recurring_bills(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_alerts_user ON financial_alerts(user_id, is_read);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sub_cand_user ON subscription_candidates(user_id, status);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_parse_user ON transaction_parse_events(user_id);")


    conn.commit()
    conn.close()

    # Seed system defaults & migrate legacy data
    seed_default_categories()
    seed_default_accounts_and_migrate_legacy()

# ==================================================
# Default Category Seeding
# ==================================================
DEFAULT_EXPENSE_CATEGORIES = [
    {
        "name": "Food & Dining",
        "icon": "restaurant",
        "color": "#EF4444",
        "subcategories": ["Groceries", "Restaurants", "Cafe & Snacks", "Food Delivery"]
    },
    {
        "name": "Transportation",
        "icon": "directions_car",
        "color": "#F59E0B",
        "subcategories": ["Fuel", "Public Transit", "Taxi/Uber", "Vehicle Maintenance", "Parking"]
    },
    {
        "name": "Housing & Utilities",
        "icon": "home",
        "color": "#3B82F6",
        "subcategories": ["Rent/Mortgage", "Electricity", "Water", "Internet/WiFi", "Mobile Recharge"]
    },
    {
        "name": "Shopping",
        "icon": "shopping_bag",
        "color": "#EC4899",
        "subcategories": ["Clothing", "Electronics", "Home & Furniture", "Personal Care"]
    },
    {
        "name": "Entertainment",
        "icon": "movie",
        "color": "#8B5CF6",
        "subcategories": ["Streaming/OTT", "Movies", "Gaming", "Outings & Events"]
    },
    {
        "name": "Health & Medical",
        "icon": "local_hospital",
        "color": "#10B981",
        "subcategories": ["Medicines", "Doctor Consultations", "Health Insurance", "Fitness & Gym"]
    },
    {
        "name": "Education",
        "icon": "school",
        "color": "#06B6D4",
        "subcategories": ["Tuition", "Books & Supplies", "Courses & Certifications"]
    },
    {
        "name": "Financial & Investments",
        "icon": "trending_up",
        "color": "#6366F1",
        "subcategories": ["Mutual Funds", "Stocks", "EMI / Loans", "Insurance Premium"]
    },
    {
        "name": "Personal & Gifts",
        "icon": "card_giftcard",
        "color": "#D946EF",
        "subcategories": ["Donations", "Gifts", "Family Support", "Hobbies"]
    },
    {
        "name": "Others",
        "icon": "more_horiz",
        "color": "#64748B",
        "subcategories": ["Miscellaneous", "Unexpected Expenses"]
    }
]

DEFAULT_INCOME_CATEGORIES = [
    {
        "name": "Salary",
        "icon": "work",
        "color": "#10B981",
        "subcategories": ["Primary Job", "Bonus", "Overtime"]
    },
    {
        "name": "Business & Freelance",
        "icon": "laptop_mac",
        "color": "#3B82F6",
        "subcategories": ["Client Projects", "Sales", "Consulting"]
    },
    {
        "name": "Investments",
        "icon": "show_chart",
        "color": "#8B5CF6",
        "subcategories": ["Dividends", "Interest", "Capital Gains", "Rental Income"]
    },
    {
        "name": "Gifts & Grants",
        "icon": "redeem",
        "color": "#EC4899",
        "subcategories": ["Cash Gifts", "Rewards", "Tax Refund"]
    },
    {
        "name": "Other Income",
        "icon": "account_balance_wallet",
        "color": "#64748B",
        "subcategories": ["Cashbacks", "Refunds", "Miscellaneous"]
    }
]

def seed_default_categories():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # Check if default categories already exist
        cursor.execute("SELECT count(*) FROM categories WHERE is_default = 1")
        if cursor.fetchone()[0] > 0:
            return

        # Seed Expense Categories
        for cat in DEFAULT_EXPENSE_CATEGORIES:
            cursor.execute("""
                INSERT INTO categories (user_id, name, type, icon, color_hex, is_default)
                VALUES (NULL, ?, 'EXPENSE', ?, ?, 1)
            """, (cat["name"], cat["icon"], cat["color"]))
            category_id = cursor.lastrowid
            for sub in cat["subcategories"]:
                cursor.execute("""
                    INSERT INTO subcategories (category_id, name)
                    VALUES (?, ?)
                """, (category_id, sub))

        # Seed Income Categories
        for cat in DEFAULT_INCOME_CATEGORIES:
            cursor.execute("""
                INSERT INTO categories (user_id, name, type, icon, color_hex, is_default)
                VALUES (NULL, ?, 'INCOME', ?, ?, 1)
            """, (cat["name"], cat["icon"], cat["color"]))
            category_id = cursor.lastrowid
            for sub in cat["subcategories"]:
                cursor.execute("""
                    INSERT INTO subcategories (category_id, name)
                    VALUES (?, ?)
                """, (category_id, sub))

        conn.commit()
    finally:
        conn.close()

def create_user_category(user_id, name, cat_type="EXPENSE", icon="category", color_hex="#10B981", image_url=None):
    """Inserts a custom category for the user with optional resolved image_url."""
    conn = get_db_connection()
    cursor = conn.cursor()
    clean_img = (image_url or "").strip() or None
    cursor.execute("""
        INSERT INTO categories (user_id, name, type, icon, color_hex, image_url, is_default)
        VALUES (?, ?, ?, ?, ?, ?, 0)
    """, (user_id, name.strip(), cat_type.upper(), icon, color_hex, clean_img))
    cat_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return cat_id

def create_subcategory(category_id, name, user_id=None):
    """Inserts a new subcategory under an existing category."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if user_id is not None:
            cursor.execute(
                "SELECT id FROM categories WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (category_id, user_id)
            )
            if not cursor.fetchone():
                conn.close()
                return None
        cursor.execute("""
            INSERT INTO subcategories (category_id, name)
            VALUES (?, ?)
        """, (category_id, name.strip()))
        sub_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return sub_id
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        raise e

def delete_user_category(user_id, category_id):
    """Deletes or hides a category for the specific user (PostgreSQL & SQLite compatible)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, user_id FROM categories WHERE id = ? AND (user_id = ? OR user_id IS NULL)", (category_id, user_id))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return False
        
        # Ensure hidden table exists
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_hidden_categories (
                user_id INTEGER NOT NULL,
                category_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, category_id)
            )
        """)
        # Portable upsert syntax (valid in both PostgreSQL & SQLite)
        cursor.execute(
            "INSERT INTO user_hidden_categories (user_id, category_id) VALUES (?, ?) ON CONFLICT (user_id, category_id) DO NOTHING",
            (user_id, category_id)
        )

        # Clean up any active category budget limits so deleted categories never trigger alerts
        cursor.execute("DELETE FROM budgets WHERE user_id = ? AND category_id = ?", (user_id, category_id))
        
        # Only hard-delete user-owned custom category when no transactions or bills reference it
        if row["user_id"] == user_id:
            cursor.execute("SELECT 1 FROM transactions WHERE category_id = ? LIMIT 1", (category_id,))
            has_tx = cursor.fetchone()
            cursor.execute("SELECT 1 FROM recurring_bills WHERE category_id = ? LIMIT 1", (category_id,))
            has_bill = cursor.fetchone()
            if not has_tx and not has_bill:
                cursor.execute("DELETE FROM subcategories WHERE category_id = ?", (category_id,))
                cursor.execute("DELETE FROM categories WHERE id = ? AND user_id = ?", (category_id, user_id))
        
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        raise e

def delete_user_subcategory(user_id, subcategory_id):
    """Deletes or hides a subcategory for the specific user (PostgreSQL & SQLite compatible)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT s.id, c.user_id 
            FROM subcategories s
            JOIN categories c ON s.category_id = c.id
            WHERE s.id = ? AND (c.user_id = ? OR c.user_id IS NULL)
        """, (subcategory_id, user_id))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return False
        
        # Ensure hidden table exists
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_hidden_subcategories (
                user_id INTEGER NOT NULL,
                subcategory_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, subcategory_id)
            )
        """)
        # Portable upsert syntax (valid in both PostgreSQL & SQLite)
        cursor.execute(
            "INSERT INTO user_hidden_subcategories (user_id, subcategory_id) VALUES (?, ?) ON CONFLICT (user_id, subcategory_id) DO NOTHING",
            (user_id, subcategory_id)
        )
        
        # Only hard-delete user-owned subcategory when no transactions reference it
        if row["user_id"] == user_id:
            cursor.execute("SELECT 1 FROM transactions WHERE subcategory_id = ? LIMIT 1", (subcategory_id,))
            has_tx = cursor.fetchone()
            if not has_tx:
                cursor.execute("DELETE FROM subcategories WHERE id = ?", (subcategory_id,))
            
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        raise e

# ==================================================
# Default Accounts & Legacy Migration
# ==================================================
def seed_default_accounts_and_migrate_legacy():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # 1. Normalize ONLY exact legacy system wallet names (never overwrite user-created custom wallet names!)
        cursor.execute("UPDATE accounts SET name = 'Cash', icon = 'payments' WHERE LOWER(name) IN ('cash in hand', 'cash wallet')")
        cursor.execute("UPDATE accounts SET name = 'Cards', icon = 'credit_card', color_hex = '#8B5CF6' WHERE LOWER(name) IN ('credit card', 'debit card', 'card')")
        cursor.execute("UPDATE accounts SET name = 'UPI', icon = 'qr_code_scanner' WHERE LOWER(name) IN ('main bank', 'bank account', 'upi / online', 'online / bank')")

        # 2. Fast targeted query: ONLY users missing default accounts
        cursor.execute("""
            SELECT u.id FROM users u
            WHERE NOT EXISTS (SELECT 1 FROM accounts a WHERE a.user_id = u.id)
        """)
        users_without_accounts = cursor.fetchall()
        for user in users_without_accounts:
            user_id = user["id"]
            cursor.execute("""
                INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, color_hex, icon)
                VALUES (?, 'Cash', 'CASH', 0.0, 0.0, '#10B981', 'payments')
            """, (user_id,))
            cursor.execute("""
                INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, color_hex, icon)
                VALUES (?, 'UPI', 'BANK', 0.0, 0.0, '#3B82F6', 'qr_code_scanner')
            """, (user_id,))
            cursor.execute("""
                INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, color_hex, icon)
                VALUES (?, 'Cards', 'CREDIT_CARD', 0.0, 0.0, '#8B5CF6', 'credit_card')
            """, (user_id,))

        # 3. Fast targeted query: ONLY users with unmigrated legacy expenses rows
        cursor.execute("""
            SELECT DISTINCT e.user_id FROM expenses e
            WHERE NOT EXISTS (SELECT 1 FROM transactions t WHERE t.user_id = e.user_id)
        """)
        users_to_migrate = cursor.fetchall()
        for user in users_to_migrate:
            user_id = user["user_id"]
            cursor.execute("SELECT id FROM accounts WHERE user_id = ? ORDER BY id ASC LIMIT 1", (user_id,))
            acc_row = cursor.fetchone()
            if not acc_row:
                continue
            cash_account_id = acc_row["id"]

            cursor.execute("SELECT * FROM expenses WHERE user_id = ?", (user_id,))
            legacy_expenses = cursor.fetchall()
            for exp in legacy_expenses:
                cat_name = exp["category"].title() if exp["category"] else "Others"
                sub_name = exp["subcategory"].title() if exp["subcategory"] else "Miscellaneous"

                cursor.execute("""
                    SELECT id FROM categories 
                    WHERE (user_id = ? OR is_default = 1) AND type = 'EXPENSE' AND LOWER(name) LIKE ?
                    LIMIT 1
                """, (user_id, f"%{exp['category'].lower()}%"))
                cat_row = cursor.fetchone()
                cat_id = cat_row["id"] if cat_row else None

                sub_id = None
                if cat_id:
                    cursor.execute("SELECT id FROM subcategories WHERE category_id = ? AND LOWER(name) LIKE ? LIMIT 1",
                                   (cat_id, f"%{sub_name.lower()}%"))
                    sub_row = cursor.fetchone()
                    sub_id = sub_row["id"] if sub_row else None

                cursor.execute("""
                    INSERT INTO transactions (
                        user_id, account_id, transaction_type, amount, date, note, category_id, subcategory_id
                    ) VALUES (?, ?, 'EXPENSE', ?, ?, ?, ?, ?)
                """, (user_id, cash_account_id, exp["amount"], exp["date"], f"{cat_name} - {sub_name}", cat_id, sub_id))

                cursor.execute("""
                    UPDATE accounts SET current_balance = current_balance - ? WHERE id = ?
                """, (exp["amount"], cash_account_id))

        conn.commit()
    finally:
        conn.close()

# ==================================================
# Core Business Logic & CRUD Operations (v2.0)
# ==================================================

def create_user_default_data(user_id, conn=None):
    """Creates initial accounts for newly registered users: Cash, UPI, and Cards (supports pooled conn reuse)."""
    owns_conn = conn is None
    if owns_conn:
        conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, color_hex, icon)
        VALUES (?, 'Cash', 'CASH', 0.0, 0.0, '#10B981', 'payments')
    """, (user_id,))
    cursor.execute("""
        INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, color_hex, icon)
        VALUES (?, 'UPI', 'BANK', 0.0, 0.0, '#3B82F6', 'qr_code_scanner')
    """, (user_id,))
    cursor.execute("""
        INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, color_hex, icon)
        VALUES (?, 'Cards', 'CREDIT_CARD', 0.0, 0.0, '#8B5CF6', 'credit_card')
    """, (user_id,))
    conn.commit()
    if owns_conn:
        conn.close()

def get_user_accounts(user_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, name, account_type, initial_balance, current_balance, credit_limit, color_hex, icon, is_active
            FROM accounts
            WHERE user_id = ? AND is_active = 1
            ORDER BY id ASC
        """, (user_id,))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

def add_user_account(user_id, name, account_type, initial_balance=0.0, credit_limit=0.0, color_hex='#4F46E5', icon='account_balance'):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO accounts (user_id, name, account_type, initial_balance, current_balance, credit_limit, color_hex, icon)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, name, account_type, initial_balance, initial_balance, credit_limit, color_hex, icon))
        account_id = cursor.lastrowid
        conn.commit()
        return account_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def get_account_detail(user_id, account_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, name, account_type, initial_balance, current_balance, credit_limit, color_hex, icon, is_active, created_at
            FROM accounts
            WHERE id = ? AND user_id = ?
        """, (account_id, user_id))
        acc = cursor.fetchone()
        if not acc:
            return None
        acc_data = dict(acc)

        # Calculate Total Inflow into this account
        cursor.execute("""
            SELECT COALESCE(SUM(amount), 0.0) as total_in
            FROM transactions
            WHERE user_id = ? AND (
                (transaction_type = 'INCOME' AND account_id = ?) OR
                (transaction_type = 'TRANSFER' AND target_account_id = ?)
            )
        """, (user_id, account_id, account_id))
        acc_data["total_inflow"] = float(cursor.fetchone()["total_in"])

        # Calculate Total Outflow from this account
        cursor.execute("""
            SELECT COALESCE(SUM(amount), 0.0) as total_out
            FROM transactions
            WHERE user_id = ? AND (
                (transaction_type = 'EXPENSE' AND account_id = ?) OR
                (transaction_type = 'TRANSFER' AND account_id = ?)
            )
        """, (user_id, account_id, account_id))
        acc_data["total_outflow"] = float(cursor.fetchone()["total_out"])

        return acc_data
    finally:
        conn.close()

def reconcile_account_balance(user_id, account_id, actual_balance):
    """
    Reconciles account balance with real-world amount.
    Creates an adjustment transaction so transaction ledger and balances remain 100% consistent.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT current_balance, name FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id))
        acc = cursor.fetchone()
        if not acc:
            return None

        cur_bal = float(acc["current_balance"])
        actual_balance = float(actual_balance)
        diff = round(actual_balance - cur_bal, 2)
    finally:
        conn.close()

    if diff == 0:
        return {"status": "unchanged", "difference": 0.0, "new_balance": cur_bal}

    today_str = date.today().strftime("%Y-%m-%d")
    if diff > 0:
        # Balance was higher: Record positive adjustment
        tx_id = record_transaction(
            user_id=user_id,
            account_id=account_id,
            transaction_type='INCOME',
            amount=diff,
            date=today_str,
            note="Balance Reconcile Adjustment"
        )
    else:
        # Balance was lower: Record negative adjustment
        tx_id = record_transaction(
            user_id=user_id,
            account_id=account_id,
            transaction_type='EXPENSE',
            amount=abs(diff),
            date=today_str,
            note="Balance Reconcile Adjustment"
        )

    return {
        "status": "reconciled",
        "difference": diff,
        "new_balance": actual_balance,
        "adjustment_transaction_id": tx_id
    }

def record_transaction(user_id, account_id, transaction_type, amount, date,
                       target_account_id=None, category_id=None, subcategory_id=None,
                       note=None, tag=None, is_recurring=0, client_uuid=None):
    """
    Records an EXPENSE, INCOME, or TRANSFER atomically.
    CRITICAL FINANCIAL RULES:
    1. EXPENSE: Deducts from account_id.
    2. INCOME: Adds to account_id.
    3. TRANSFER: Deducts from account_id (source), Adds to target_account_id (dest).
       TRANSFERS DO NOT COUNT AS EXPENSES.
    4. Client UUID ensures idempotent offline-first sync.
    """
    t_type = str(transaction_type or "").upper().strip()
    if t_type not in ('EXPENSE', 'INCOME', 'TRANSFER'):
        raise ValueError("Invalid transaction type.")
    amount = round(float(amount), 2)
    if amount <= 0:
        raise ValueError("Transaction amount must be positive.")

    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        # Check idempotency for offline sync
        if client_uuid:
            cursor.execute("SELECT id FROM transactions WHERE user_id = ? AND client_uuid = ?", (user_id, client_uuid))
            existing_row = cursor.fetchone()
            if existing_row:
                return existing_row["id"]

        # Enforce strict cross-user ownership checks on accounts & categories (IDOR prevention)
        cursor.execute(
            "SELECT id FROM accounts WHERE id = ? AND user_id = ? AND is_active = 1",
            (account_id, user_id)
        )
        if not cursor.fetchone():
            raise ValueError("Invalid or unauthorized payment account.")

        if t_type == 'TRANSFER':
            if not target_account_id or target_account_id == account_id:
                raise ValueError("Valid distinct destination account required for transfer.")
            cursor.execute(
                "SELECT id FROM accounts WHERE id = ? AND user_id = ? AND is_active = 1",
                (target_account_id, user_id)
            )
            if not cursor.fetchone():
                raise ValueError("Invalid or unauthorized destination account.")

        if category_id:
            cursor.execute(
                "SELECT id FROM categories WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (category_id, user_id)
            )
            if not cursor.fetchone():
                raise ValueError("Invalid or unauthorized category.")
            if subcategory_id:
                cursor.execute(
                    "SELECT id FROM subcategories WHERE id = ? AND category_id = ?",
                    (subcategory_id, category_id)
                )
                if not cursor.fetchone():
                    subcategory_id = None

        # 1. Insert into transactions table
        cursor.execute("""
            INSERT INTO transactions (
                user_id, account_id, target_account_id, category_id, subcategory_id,
                transaction_type, amount, date, note, tag, is_recurring, client_uuid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, account_id, target_account_id, category_id, subcategory_id,
              t_type, amount, date, note, tag, is_recurring, client_uuid))
        tx_id = cursor.lastrowid

        # 2. Update Account Balances
        if t_type == 'EXPENSE':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?",
                           (amount, account_id, user_id))
            # Keep legacy expenses table updated in sync for backwards compatibility
            cursor.execute("SELECT name FROM categories WHERE id = ?", (category_id,))
            c_row = cursor.fetchone()
            cat_name = c_row["name"] if c_row else "Expense"
            cursor.execute("INSERT INTO expenses (user_id, date, category, subcategory, amount) VALUES (?, ?, ?, ?, ?)",
                           (user_id, date, cat_name, note or "", amount))

        elif t_type == 'INCOME':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?",
                           (amount, account_id, user_id))

        elif t_type == 'TRANSFER':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?",
                           (amount, account_id, user_id))
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?",
                           (amount, target_account_id, user_id))

        conn.commit()
        return tx_id
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

def delete_user_transaction(user_id, transaction_id):
    """Reverses the balance impact atomically and removes the transaction."""
    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        cursor.execute("SELECT * FROM transactions WHERE id = ? AND user_id = ?", (transaction_id, user_id))
        tx = cursor.fetchone()
        if not tx:
            return False

        amount = tx["amount"]
        t_type = tx["transaction_type"]
        acc_id = tx["account_id"]
        target_id = tx["target_account_id"]

        # Reverse balance change
        if t_type == 'EXPENSE':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?", (amount, acc_id, user_id))
        elif t_type == 'INCOME':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?", (amount, acc_id, user_id))
        elif t_type == 'TRANSFER':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?", (amount, acc_id, user_id))
            if target_id:
                cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?", (amount, target_id, user_id))

        cursor.execute("DELETE FROM transactions WHERE id = ? AND user_id = ?", (transaction_id, user_id))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

def update_user_transaction(user_id, transaction_id, account_id, transaction_type, amount, date,
                            target_account_id=None, category_id=None, subcategory_id=None,
                            note=None, tag=None):
    """Atomically validates inputs, reverses prior balance impact, updates row, and applies new balance."""
    t_type = str(transaction_type or "").upper().strip()
    if t_type not in ('EXPENSE', 'INCOME', 'TRANSFER'):
        raise ValueError("Invalid transaction type.")
    amount = round(float(amount), 2)
    if amount <= 0:
        raise ValueError("Transaction amount must be positive.")

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM transactions WHERE id = ? AND user_id = ?", (transaction_id, user_id))
        old_tx = cursor.fetchone()
        if not old_tx:
            return None

        # Ownership validation BEFORE mutating anything
        cursor.execute(
            "SELECT id FROM accounts WHERE id = ? AND user_id = ? AND is_active = 1",
            (account_id, user_id)
        )
        if not cursor.fetchone():
            raise ValueError("Invalid or unauthorized payment account.")

        if t_type == 'TRANSFER':
            if not target_account_id or target_account_id == account_id:
                raise ValueError("Valid distinct destination account required for transfer.")
            cursor.execute(
                "SELECT id FROM accounts WHERE id = ? AND user_id = ? AND is_active = 1",
                (target_account_id, user_id)
            )
            if not cursor.fetchone():
                raise ValueError("Invalid or unauthorized destination account.")
        else:
            target_account_id = None

        if category_id:
            cursor.execute(
                "SELECT id FROM categories WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                (category_id, user_id)
            )
            if not cursor.fetchone():
                raise ValueError("Invalid or unauthorized category.")

        # 1. Reverse old balance change
        old_amt = old_tx["amount"]
        old_type = old_tx["transaction_type"]
        old_acc = old_tx["account_id"]
        old_tgt = old_tx["target_account_id"]
        if old_type == 'EXPENSE':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?", (old_amt, old_acc, user_id))
        elif old_type == 'INCOME':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?", (old_amt, old_acc, user_id))
        elif old_type == 'TRANSFER':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?", (old_amt, old_acc, user_id))
            if old_tgt:
                cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?", (old_amt, old_tgt, user_id))

        # 2. Update row in-place preserving ID
        cursor.execute("""
            UPDATE transactions
            SET account_id = ?, target_account_id = ?, category_id = ?, subcategory_id = ?,
                transaction_type = ?, amount = ?, date = ?, note = ?, tag = ?
            WHERE id = ? AND user_id = ?
        """, (account_id, target_account_id, category_id, subcategory_id,
              t_type, amount, date, note, tag, transaction_id, user_id))

        # 3. Apply new balance change
        if t_type == 'EXPENSE':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?", (amount, account_id, user_id))
        elif t_type == 'INCOME':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?", (amount, account_id, user_id))
        elif t_type == 'TRANSFER':
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance - ?, 2) WHERE id = ? AND user_id = ?", (amount, account_id, user_id))
            cursor.execute("UPDATE accounts SET current_balance = ROUND(current_balance + ?, 2) WHERE id = ? AND user_id = ?", (amount, target_account_id, user_id))

        conn.commit()
        return transaction_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def get_net_worth_summary(user_id):
    """Calculates Net Worth, Total Assets (Cash+Bank+Savings) and Total Debt (Credit Card)."""
    accounts = get_user_accounts(user_id)
    total_assets = 0.0
    total_debt = 0.0

    for acc in accounts:
        bal = acc["current_balance"]
        if acc["account_type"] == 'CREDIT_CARD':
            if bal < 0:
                total_debt += abs(bal)
            else:
                total_debt += 0.0 # Positive credit card balance is excess payment
        else:
            total_assets += bal

    net_worth = total_assets - total_debt
    return {
        "net_worth": round(net_worth, 2),
        "total_assets": round(total_assets, 2),
        "total_debt": round(total_debt, 2),
        "accounts": accounts
    }

def get_monthly_cashflow_summary(user_id, month, year):
    """
    Returns Total Income, Total Expenses, and Net Savings for a given month.
    TRANSFERS ARE STRICTLY EXCLUDED.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # Format month pattern: YYYY-MM%
        month_str = f"{year:04d}-{month:02d}%"

        cursor.execute("""
            SELECT transaction_type, SUM(amount) as total
            FROM transactions
            WHERE user_id = ? AND date LIKE ?
            GROUP BY transaction_type
        """, (user_id, month_str))
        rows = cursor.fetchall()
    finally:
        conn.close()

    income = 0.0
    expenses = 0.0
    transfers = 0.0

    for r in rows:
        t = r["transaction_type"]
        tot = r["total"] or 0.0
        if t == 'INCOME':
            income = tot
        elif t == 'EXPENSE':
            expenses = tot
        elif t == 'TRANSFER':
            transfers = tot

    net_savings = income - expenses
    savings_rate = (net_savings / income * 100) if income > 0 else 0.0

    return {
        "month": month,
        "year": year,
        "income": round(income, 2),
        "expenses": round(expenses, 2),
        "transfers": round(transfers, 2),
        "net_savings": round(net_savings, 2),
        "savings_rate_pct": round(savings_rate, 1)
    }

def get_date_range_cashflow_summary(user_id, start_date, end_date):
    """
    Returns Total Income, Total Expenses, Transfers, and Net Savings
    for an exact [start_date, end_date] date window (YYYY-MM-DD).
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT transaction_type, SUM(amount) as total
        FROM transactions
        WHERE user_id = ? AND date >= ? AND date <= ?
        GROUP BY transaction_type
    """, (user_id, start_date, end_date))
    rows = cursor.fetchall()
    conn.close()

    income = 0.0
    expenses = 0.0
    transfers = 0.0

    for r in rows:
        t = r["transaction_type"]
        tot = float(r["total"] or 0.0)
        if t == 'INCOME':
            income = tot
        elif t == 'EXPENSE':
            expenses = tot
        elif t == 'TRANSFER':
            transfers = tot

    net_savings = income - expenses
    savings_rate = (net_savings / income * 100) if income > 0 else 0.0

    return {
        "start_date": start_date,
        "end_date": end_date,
        "income": round(income, 2),
        "expenses": round(expenses, 2),
        "transfers": round(transfers, 2),
        "net_savings": round(net_savings, 2),
        "savings_rate_pct": round(savings_rate, 1)
    }

# ==================================================
# Phase 10: Notifications & Predictive Alert Engine
# ==================================================

def create_notification(user_id, notif_type, title, message, category_id=None, action_route=None):
    """
    Inserts a notification if an unread notification with identical title doesn't already exist today.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    today_str = datetime.now().strftime("%Y-%m-%d")

    cursor.execute("""
        SELECT id FROM notifications 
        WHERE user_id = ? AND title = ? AND is_read = 0 AND date(created_at) = ?
    """, (user_id, title, today_str))
    existing = cursor.fetchone()
    if existing:
        conn.close()
        return existing["id"]

    cursor.execute("""
        INSERT INTO notifications (user_id, type, title, message, category_id, action_route, is_read)
        VALUES (?, ?, ?, ?, ?, ?, 0)
    """, (user_id, notif_type, title, message, category_id, action_route))
    notif_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return notif_id

def get_user_notifications(user_id, limit=30, unread_only=False):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        # Permanently purge nuisance 'Cash in Hand' low balance notifications
        try:
            cursor.execute("DELETE FROM notifications WHERE user_id = ? AND (title LIKE '%Cash in Hand%' OR (title LIKE '%Low Balance%' AND title LIKE '%Cash%'))", (user_id,))

            # Purge stale budget notifications if overall budget or category budget was deleted
            today_n = date.today()
            # 1. If overall budget is 0 or deleted, purge overall budget overrun notifications
            cursor.execute("""
                SELECT 1 FROM budgets 
                WHERE user_id = ? AND month = ? AND year = ? AND (category_id IS NULL OR category_id = 0) AND amount > 0
                LIMIT 1
            """, (user_id, today_n.month, today_n.year))
            if not cursor.fetchone():
                cursor.execute("""
                    DELETE FROM notifications 
                    WHERE user_id = ? AND (title LIKE '%Budget Overrun%' OR title LIKE '%Budget Threshold%')
                """, (user_id,))

            # 2. If category limit was deleted, purge notifications for that category
            cursor.execute("""
                SELECT category_id FROM budgets 
                WHERE user_id = ? AND month = ? AND year = ? AND category_id IS NOT NULL AND category_id > 0 AND amount > 0
            """, (user_id, today_n.month, today_n.year))
            active_c_ids = [r["category_id"] for r in cursor.fetchall()]
            if active_c_ids:
                c_placeholders = ",".join(["?"] * len(active_c_ids))
                cursor.execute(f"""
                    DELETE FROM notifications 
                    WHERE user_id = ? AND category_id IS NOT NULL 
                      AND (title LIKE '%Budget%' OR title LIKE '%Limit%')
                      AND category_id NOT IN ({c_placeholders})
                """, [user_id, *active_c_ids])
            else:
                cursor.execute("""
                    DELETE FROM notifications 
                    WHERE user_id = ? AND category_id IS NOT NULL 
                      AND (title LIKE '%Budget%' OR title LIKE '%Limit%')
                """, (user_id,))

            conn.commit()
        except Exception:
            pass

        query = """
            SELECT n.*, c.name as category_name, c.icon as category_icon, c.color_hex as category_color
            FROM notifications n
            LEFT JOIN categories c ON n.category_id = c.id
            WHERE n.user_id = ?
        """
        params = [user_id]
        if unread_only:
            query += " AND n.is_read = 0"
        query += " ORDER BY n.id DESC LIMIT ?"
        params.append(limit)

        cursor.execute(query, params)
        rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT COUNT(*) as cnt FROM notifications WHERE user_id = ? AND is_read = 0", (user_id,))
        unread_cnt = cursor.fetchone()["cnt"]

        return {
            "notifications": rows,
            "unread_count": unread_cnt
        }
    finally:
        conn.close()

def mark_notification_read(user_id, notif_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (notif_id, user_id))
        affected = cursor.rowcount
        conn.commit()
        return affected > 0
    finally:
        conn.close()

def mark_all_notifications_read(user_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user_id,))
        affected = cursor.rowcount
        conn.commit()
        return affected
    finally:
        conn.close()

def generate_predictive_notifications(user_id):
    """
    Evaluates current month financial health and generates proactive alert cards:
    1. Overall Month-End Budget Overrun
    2. Category-Specific Budget Overrun (>85% or projected exceed)
    3. Low Liquidity Warning (< Rs 500 in liquid accounts)
    4. Upcoming Recurring Bills (due in <= 3 days)
    """
    import forecasting_engine
    today = date.today()

    # 1. Check Month-End Forecast vs Budget
    try:
        fc = forecasting_engine.calculate_month_end_forecast(user_id)
        b_limit = float(fc.get("monthly_budget", 0) or fc.get("budget", 0) or 0)
        if fc and b_limit > 0:
            budget = b_limit
            projected = fc["projected_month_end_spend"]
            if projected > budget:
                excess = round(projected - budget, 2)
                create_notification(
                    user_id=user_id,
                    notif_type="DANGER",
                    title="Budget Overrun Warning",
                    message=f"Spending velocity indicates month-end spend of Rs. {projected:,.2f}, which will exceed your Rs. {budget:,.2f} budget by Rs. {excess:,.2f}.",
                    action_route="tab-forecast"
                )
            elif (fc.get("mtd_actual_spend", 0) / budget) >= 0.85:
                pct = round((fc["mtd_actual_spend"] / budget) * 100, 1)
                create_notification(
                    user_id=user_id,
                    notif_type="WARNING",
                    title="Budget Threshold Alert",
                    message=f"You have consumed {pct}% of your monthly budget (Rs. {fc['mtd_actual_spend']:,.2f} spent of Rs. {budget:,.2f}).",
                    action_route="tab-budgets"
                )
    except Exception:
        pass

    # 2. Check Category-Specific Budgets
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        month_str = f"{today.year:04d}-{today.month:02d}%"
        cursor.execute("""
            SELECT b.id, b.category_id, b.amount as budget_amount, c.name as category_name,
                   COALESCE(SUM(t.amount), 0.0) as actual_spent
            FROM budgets b
            JOIN categories c ON b.category_id = c.id
            LEFT JOIN transactions t ON t.category_id = b.category_id 
                 AND t.user_id = b.user_id 
                 AND t.transaction_type = 'EXPENSE'
                 AND t.date LIKE ?
            WHERE b.user_id = ? AND b.month = ? AND b.year = ? AND b.category_id IS NOT NULL AND b.category_id > 0
            GROUP BY b.id, b.category_id, b.amount, c.name
        """, (month_str, user_id, today.month, today.year))
        cat_budgets = cursor.fetchall()
        for cb in cat_budgets:
            b_amt = float(cb["budget_amount"] or 0)
            spent = float(cb["actual_spent"] or 0)
            cat_name = cb["category_name"]
            if b_amt > 0:
                pct = (spent / b_amt) * 100
                if spent >= b_amt:
                    create_notification(
                        user_id=user_id,
                        notif_type="DANGER",
                        title=f"{cat_name} Budget Exceeded",
                        message=f"You have spent Rs. {spent:,.2f}, surpassing your Rs. {b_amt:,.2f} budget limit by Rs. {spent - b_amt:,.2f}.",
                        category_id=cb["category_id"],
                        action_route="tab-budgets"
                    )
                elif pct >= 85:
                    create_notification(
                        user_id=user_id,
                        notif_type="WARNING",
                        title=f"{cat_name} Near Limit",
                        message=f"You have used {round(pct, 1)}% (Rs. {spent:,.2f} of Rs. {b_amt:,.2f}) of your {cat_name} budget.",
                        category_id=cb["category_id"],
                        action_route="tab-budgets"
                    )
        conn.close()
    except Exception:
        pass

    # 3. Check Recurring Bills Due Soon (within 3 days)
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, title, amount, next_due_date 
            FROM recurring_bills 
            WHERE user_id = ? AND is_active = 1 AND auto_paid = 0
        """, (user_id,))
        bills = cursor.fetchall()
        for b in bills:
            try:
                due_d = datetime.strptime(b["next_due_date"], "%Y-%m-%d").date()
                diff_days = (due_d - today).days
                if 0 <= diff_days <= 3:
                    when = "today" if diff_days == 0 else f"in {diff_days} day(s)"
                    create_notification(
                        user_id=user_id,
                        notif_type="WARNING",
                        title=f"Bill Due: {b['title']}",
                        message=f"Recurring payment of Rs. {float(b['amount']):,.2f} is due {when} ({b['next_due_date']}).",
                        action_route="tab-budgets"
                    )
            except Exception:
                pass
        conn.close()
    except Exception:
        pass

    # 4. Low Liquidity Warning (Exclude CASH / Cash in Hand accounts per user request)
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT name, current_balance, account_type 
            FROM accounts 
            WHERE user_id = ? AND account_type IN ('CHECKING', 'SAVINGS', 'WALLET') AND is_active = 1
        """, (user_id,))
        accs = cursor.fetchall()
        for a in accs:
            acc_name = (a["name"] or "").lower()
            if "cash" in acc_name or a["account_type"] == "CASH":
                continue
            bal = float(a["current_balance"] or 0)
            if bal < 500:
                create_notification(
                    user_id=user_id,
                    notif_type="WARNING",
                    title=f"Low Balance: {a['name']}",
                    message=f"Balance on your {a['name']} account has dropped to Rs. {bal:,.2f}.",
                    action_route="tab-home"
                )
        conn.close()
    except Exception:
        pass

    # 5. Check Savings Goals & Targets (Celebrations & Weekly Reminders)
    try:
        goals = get_financial_goals(user_id)
        for g in goals:
            if g.get("is_completed"):
                create_notification(
                    user_id=user_id,
                    notif_type="SUCCESS",
                    title=f"🎉 Target Completed: {g['title']}",
                    message=f"Congratulations! You reached your savings target for '{g['title']}' of ₹{g['target_amount']:,.2f}! Excellent discipline!",
                    action_route="tab-profile"
                )
            else:
                rem = g.get("remaining_amount", 0)
                curr = g.get("current_amount", 0)
                tgt = g.get("target_amount", 0)
                days_left = g.get("days_left")
                days_txt = f" with {days_left} days left" if days_left is not None and days_left > 0 else ""
                create_notification(
                    user_id=user_id,
                    notif_type="INFO",
                    title=f"🎯 Target Reminder: {g['title']}",
                    message=f"Please focus on your target '{g['title']}'! You have saved ₹{curr:,.2f} of ₹{tgt:,.2f} (₹{rem:,.2f} to go{days_txt}). Keep adding to your savings!",
                    action_route="tab-profile"
                )
    except Exception:
        pass

# ==================================================
# Phase 11: Financial Goals & Savings Vault
# ==================================================

def get_financial_goals(user_id, conn=None):
    owns_conn = conn is None
    if owns_conn:
        conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM financial_goals 
        WHERE user_id = ? 
        ORDER BY is_completed ASC, id DESC
    """, (user_id,))
    rows = cursor.fetchall()
    if owns_conn:
        conn.close()

    goals = []
    today_d = date.today()
    for r in rows:
        target = float(r["target_amount"] or 0)
        curr = float(r["current_amount"] or 0)
        pct = round((curr / target * 100), 1) if target > 0 else 0.0
        rem = max(0.0, round(target - curr, 2))

        start_date = None
        if "start_date" in r.keys() and r["start_date"]:
            start_date = r["start_date"]
        elif r["created_at"]:
            start_date = str(r["created_at"])[:10]
        else:
            start_date = today_d.strftime("%Y-%m-%d")

        days_left = None
        if r["target_date"]:
            try:
                td = datetime.strptime(str(r["target_date"])[:10], "%Y-%m-%d").date()
                days_left = (td - today_d).days
            except Exception:
                pass

        goals.append({
            "id": r["id"],
            "title": r["title"],
            "target_amount": target,
            "current_amount": curr,
            "start_date": start_date,
            "target_date": r["target_date"],
            "days_left": days_left,
            "color_hex": r["color_hex"] or "#10B981",
            "icon": r["icon"] or "savings",
            "progress_pct": min(100.0, pct),
            "remaining_amount": rem,
            "is_completed": bool(r["is_completed"]) or (curr >= target)
        })
    return goals

def create_financial_goal(user_id, title, target_amount, current_amount=0.0, start_date=None, target_date=None, color_hex='#10B981', icon='savings'):
    """
    Creates a new financial savings goal with start & end dates.
    Initial deposit is recorded in isolated goal_transactions, NEVER in regular expenses.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    today_str = date.today().strftime("%Y-%m-%d")
    s_date = start_date or today_str
    is_completed = 1 if (current_amount >= target_amount and target_amount > 0) else 0

    cursor.execute("""
        INSERT INTO financial_goals (user_id, title, target_amount, current_amount, start_date, target_date, color_hex, icon, is_completed)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (user_id, title, target_amount, current_amount, s_date, target_date, color_hex, icon, is_completed))
    goal_id = cursor.lastrowid

    if current_amount > 0:
        cursor.execute("""
            INSERT INTO goal_transactions (goal_id, user_id, type, amount, payment_method, note)
            VALUES (?, ?, 'DEPOSIT', ?, 'UPI', 'Initial deposit')
        """, (goal_id, user_id, current_amount))

    conn.commit()
    conn.close()

    if is_completed:
        create_notification(
            user_id=user_id,
            notif_type="SUCCESS",
            title=f"🎉 Target Completed: {title}",
            message=f"Congratulations! You reached your savings target for '{title}' of ₹{target_amount:,.2f}!",
            action_route="tab-profile"
        )

    return goal_id

def deposit_to_goal(user_id, goal_id, amount, payment_method='UPI', note=None):
    """
    Deposits funds into a goal. 
    ISOLATION GUARANTEE: Does NOT touch transactions table or Total Expenses.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM financial_goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
    goal = cursor.fetchone()
    if not goal:
        conn.close()
        return None, "Goal not found"

    new_curr = round(float(goal["current_amount"] or 0) + amount, 2)
    target = float(goal["target_amount"] or 0)
    is_completed = 1 if (new_curr >= target and target > 0) else 0
    was_completed = bool(goal["is_completed"])

    cursor.execute("""
        UPDATE financial_goals 
        SET current_amount = ?, is_completed = ?
        WHERE id = ? AND user_id = ?
    """, (new_curr, is_completed, goal_id, user_id))

    cursor.execute("""
        INSERT INTO goal_transactions (goal_id, user_id, type, amount, payment_method, note)
        VALUES (?, ?, 'DEPOSIT', ?, ?, ?)
    """, (goal_id, user_id, amount, payment_method or 'UPI', note or f"Deposit to {goal['title']}"))

    conn.commit()
    conn.close()

    # Trigger celebration notification if target achieved
    target_completed_now = False
    if is_completed and not was_completed:
        target_completed_now = True
        create_notification(
            user_id=user_id,
            notif_type="SUCCESS",
            title=f"🎉 Target Completed: {goal['title']}",
            message=f"Congratulations! Your target for '{goal['title']}' is completed! Total saved: ₹{new_curr:,.2f} of ₹{target:,.2f}. Outstanding job!",
            action_route="tab-profile"
        )

    return {
        "id": goal_id,
        "title": goal["title"],
        "new_current_amount": new_curr,
        "target_amount": target,
        "is_completed": bool(is_completed),
        "target_completed_now": target_completed_now,
        "remaining_amount": max(0.0, round(target - new_curr, 2)),
        "progress_pct": min(100.0, round((new_curr / target * 100), 1)) if target > 0 else 100.0
    }, None

def withdraw_from_goal(user_id, goal_id, amount, payment_method='Cash', note=None):
    """
    Withdraws funds from a savings goal.
    ISOLATION GUARANTEE: Does NOT touch transactions table or Total Expenses.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM financial_goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
        goal = cursor.fetchone()
        if not goal:
            return None, "Goal not found"

        curr_amount = float(goal["current_amount"] or 0)
        if amount > curr_amount:
            return None, f"Withdrawal amount (₹{amount:,.2f}) cannot exceed current savings balance (₹{curr_amount:,.2f})"

        new_curr = max(0.0, round(curr_amount - amount, 2))
        target = float(goal["target_amount"] or 0)
        is_completed = 1 if (new_curr >= target and target > 0) else 0

        cursor.execute("""
            UPDATE financial_goals 
            SET current_amount = ?, is_completed = ?
            WHERE id = ? AND user_id = ?
        """, (new_curr, is_completed, goal_id, user_id))

        cursor.execute("""
            INSERT INTO goal_transactions (goal_id, user_id, type, amount, payment_method, note)
            VALUES (?, ?, 'WITHDRAWAL', ?, ?, ?)
        """, (goal_id, user_id, amount, payment_method or 'Cash', note or f"Withdrawal from {goal['title']}"))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "id": goal_id,
        "title": goal["title"],
        "new_current_amount": new_curr,
        "target_amount": target,
        "is_completed": bool(is_completed),
        "remaining_amount": max(0.0, round(target - new_curr, 2)),
        "progress_pct": min(100.0, round((new_curr / target * 100), 1)) if target > 0 else 100.0
    }, None

def contribute_to_goal(user_id, goal_id, amount, account_id=None):
    """
    Backward-compatible contribution wrapper using isolated deposit logic.
    """
    res, err = deposit_to_goal(user_id, goal_id, amount, payment_method='UPI', note="Quick deposit")
    return res, err

def get_goal_transactions(user_id, goal_id=None, limit=50):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        query = """
            SELECT gt.*, fg.title as goal_title 
            FROM goal_transactions gt
            JOIN financial_goals fg ON gt.goal_id = fg.id
            WHERE gt.user_id = ?
        """
        params = [user_id]
        if goal_id:
            query += " AND gt.goal_id = ?"
            params.append(goal_id)
        query += " ORDER BY gt.id DESC LIMIT ?"
        params.append(limit)

        cursor.execute(query, params)
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

def delete_financial_goal(user_id, goal_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM goal_transactions WHERE goal_id = ? AND user_id = ?", (goal_id, user_id))
        cursor.execute("DELETE FROM financial_goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
        affected = cursor.rowcount
        conn.commit()
        return affected > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

# ==================================================
# Phase 12: Offline Cache & Sync Queue Architecture
# ==================================================

def process_offline_sync_batch(user_id, batch_items):
    """
    Executes a list of queued operations generated while offline:
    Operation format:
    {
      "client_uuid": "...",
      "action": "CREATE_TRANSACTION" | "DELETE_TRANSACTION",
      "payload": { ... }
    }
    """
    results = []
    for item in batch_items:
        action = item.get("action")
        client_uuid = item.get("client_uuid")
        payload = item.get("payload", {})

        try:
            if action == 'CREATE_TRANSACTION':
                tx_id = record_transaction(
                    user_id=user_id,
                    account_id=payload.get("account_id"),
                    transaction_type=payload.get("transaction_type", "EXPENSE").upper(),
                    amount=payload.get("amount"),
                    date=payload.get("date"),
                    target_account_id=payload.get("target_account_id"),
                    category_id=payload.get("category_id"),
                    subcategory_id=payload.get("subcategory_id"),
                    note=payload.get("note"),
                    tag=payload.get("tag"),
                    client_uuid=client_uuid
                )
                results.append({"client_uuid": client_uuid, "status": "SYNCED", "server_id": tx_id})
            elif action == 'DELETE_TRANSACTION':
                srv_id = payload.get("id")
                if srv_id:
                    delete_user_transaction(user_id, srv_id)
                results.append({"client_uuid": client_uuid, "status": "SYNCED"})
        except Exception as e:
            results.append({"client_uuid": client_uuid, "status": "ERROR", "error": str(e)})

    return results

# ==================================================
# Phase 13: App PIN Lock & Security Shield Layer
# ==================================================

def set_user_app_pin(user_id, pin_code, enable=True):
    import hashlib
    pin_hash = hashlib.sha256(str(pin_code).strip().encode()).hexdigest()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET app_pin = ?, is_pin_enabled = ? WHERE id = ?", (pin_hash, 1 if enable else 0, user_id))
        conn.commit()
        return True
    finally:
        conn.close()

def disable_user_app_pin(user_id):
    """Completely deactivates and clears the user's 4-digit App Security PIN."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET app_pin = NULL, is_pin_enabled = 0 WHERE id = ?", (user_id,))
        conn.commit()
        return True
    finally:
        conn.close()

def verify_user_app_pin(user_id, pin_code):
    import hashlib, hmac
    pin_hash = hashlib.sha256(str(pin_code).strip().encode()).hexdigest()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT app_pin, is_pin_enabled FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row or not row["app_pin"]:
        return False
    return hmac.compare_digest(str(row["app_pin"]), pin_hash)

def get_user_security_settings(user_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT is_pin_enabled, privacy_mode, app_pin FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        return {"has_pin": False, "is_pin_enabled": False, "privacy_mode": False, "pin_hash": ""}
    return {
        "has_pin": bool(row["app_pin"]),
        "is_pin_enabled": bool(row["is_pin_enabled"]),
        "privacy_mode": bool(row["privacy_mode"]),
        "pin_hash": row["app_pin"] or ""
    }

def update_user_security_settings(user_id, is_pin_enabled=None, privacy_mode=None):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        updates = []
        params = []
        if is_pin_enabled is not None:
            updates.append("is_pin_enabled = ?")
            params.append(1 if is_pin_enabled else 0)
        if privacy_mode is not None:
            updates.append("privacy_mode = ?")
            params.append(1 if privacy_mode else 0)
        if not updates:
            return True
        params.append(user_id)
        cursor.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()
        return True
    finally:
        conn.close()

# ==================================================
# Phase 16: Multi-Currency & Localization Engine
# ==================================================

CURRENCY_SYMBOL_MAP = {
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "AED": "د.إ",
    "CAD": "C$",
    "AUD": "A$",
    "SGD": "S$"
}

CURRENCY_RATES_TO_INR = {
    "INR": 1.0,
    "USD": 86.50,
    "EUR": 92.20,
    "GBP": 109.80,
    "JPY": 0.58,
    "AED": 23.55,
    "CAD": 63.40,
    "AUD": 56.10,
    "SGD": 65.10
}

def get_user_currency(user_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT currency_code, currency_symbol FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if row and row["currency_code"]:
        return {
            "code": row["currency_code"],
            "symbol": row["currency_symbol"] or CURRENCY_SYMBOL_MAP.get(row["currency_code"], "₹")
        }
    return {"code": "INR", "symbol": "₹"}

def set_user_currency(user_id, currency_code):
    code = currency_code.upper().strip()
    symbol = CURRENCY_SYMBOL_MAP.get(code, "₹")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET currency_code = ?, currency_symbol = ? WHERE id = ?", (code, symbol, user_id))
        conn.commit()
        return {"code": code, "symbol": symbol}
    finally:
        conn.close()

# ==================================================
# Phase 14: Data Export & Reports Engine
# ==================================================

def get_transactions_for_export(user_id, start_date=None, end_date=None, account_id=None, category_id=None, tx_type=None):
    conn = get_db_connection()
    cursor = conn.cursor()
    query = """
        SELECT t.id, t.date, t.transaction_type, t.amount, t.note, t.tag,
               a.name as account_name,
               dest.name as target_account_name,
               c.name as category_name,
               s.name as subcategory_name
        FROM transactions t
        LEFT JOIN accounts a ON t.account_id = a.id
        LEFT JOIN accounts dest ON t.target_account_id = dest.id
        LEFT JOIN categories c ON t.category_id = c.id
        LEFT JOIN subcategories s ON t.subcategory_id = s.id
        WHERE t.user_id = ?
    """
    params = [user_id]
    if start_date:
        query += " AND t.date >= ?"
        params.append(start_date)
    if end_date:
        query += " AND t.date <= ?"
        params.append(end_date)
    if account_id:
        query += " AND (t.account_id = ? OR t.target_account_id = ?)"
        params.extend([account_id, account_id])
    if category_id:
        query += " AND t.category_id = ?"
        params.append(category_id)
    if tx_type and tx_type != 'ALL':
        query += " AND t.transaction_type = ?"
        params.append(tx_type.upper())

    query += " ORDER BY t.date DESC, t.id DESC"
    cursor.execute(query, params)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

# ==================================================
# Phase 3: Push Subscriptions & Preferences Management
# ==================================================

def save_push_subscription(user_id, endpoint, p256dh=None, auth=None):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    existing = cursor.fetchone()
    if existing:
        cursor.execute("UPDATE push_subscriptions SET user_id = ?, p256dh = ?, auth = ? WHERE endpoint = ?",
                       (user_id, p256dh, auth, endpoint))
    else:
        cursor.execute("INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) VALUES (?, ?, ?, ?)",
                       (user_id, endpoint, p256dh, auth))
    conn.commit()
    conn.close()
    return True

def delete_push_subscription(user_id, endpoint):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM push_subscriptions WHERE user_id = ? AND endpoint = ?", (user_id, endpoint))
        conn.commit()
        return True
    finally:
        conn.close()

def get_user_notification_preferences(user_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM notification_preferences WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if not row:
            try:
                cursor.execute("""
                    INSERT INTO notification_preferences 
                    (user_id, budget_80, budget_100, bill_due, security_alerts, forecast, goals, weekly_summary, unusual_spending, all_off) 
                    VALUES (?, 1, 1, 1, 1, 1, 1, 1, 1, 0)
                """, (user_id,))
                conn.commit()
            except Exception:
                pass
            cursor.execute("SELECT * FROM notification_preferences WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()
    finally:
        conn.close()
    d = dict(row) if row else {}
    defaults = {
        "budget_80": 1, "budget_100": 1, "bill_due": 1, "security_alerts": 1,
        "forecast": 1, "goals": 1, "weekly_summary": 1, "unusual_spending": 1, "all_off": 0
    }
    for k, v in defaults.items():
        if k not in d or d[k] is None:
            d[k] = v
    return d

def update_user_notification_preferences(user_id, budget_80=None, budget_100=None, bill_due=None, security_alerts=None, **kwargs):
    curr = get_user_notification_preferences(user_id)
    if budget_80 is not None: curr["budget_80"] = budget_80
    if budget_100 is not None: curr["budget_100"] = budget_100
    if bill_due is not None: curr["bill_due"] = bill_due
    if security_alerts is not None: curr["security_alerts"] = security_alerts
    curr.update(kwargs)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO notification_preferences 
            (user_id, budget_80, budget_100, bill_due, security_alerts, forecast, goals, weekly_summary, unusual_spending, all_off, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                budget_80 = excluded.budget_80,
                budget_100 = excluded.budget_100,
                bill_due = excluded.bill_due,
                security_alerts = excluded.security_alerts,
                forecast = excluded.forecast,
                goals = excluded.goals,
                weekly_summary = excluded.weekly_summary,
                unusual_spending = excluded.unusual_spending,
                all_off = excluded.all_off,
                updated_at = CURRENT_TIMESTAMP
        """, (
            user_id,
            int(curr.get("budget_80", 1)),
            int(curr.get("budget_100", 1)),
            int(curr.get("bill_due", 1)),
            int(curr.get("security_alerts", 1)),
            int(curr.get("forecast", 1)),
            int(curr.get("goals", 1)),
            int(curr.get("weekly_summary", 1)),
            int(curr.get("unusual_spending", 1)),
            int(curr.get("all_off", 0))
        ))
        conn.commit()
        return True
    finally:
        conn.close()


def get_active_push_subscriptions(user_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = ?", (user_id,))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

# ==================================================
# Application Entry Point
# ==================================================
if __name__ == "__main__":
    create_database()
    print("Database v2.0 initialized and migrated successfully.")