CREATE TABLE IF NOT EXISTS restaurants (
    id TEXT PRIMARY KEY, city TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS restaurants_city ON restaurants(city);
CREATE TABLE IF NOT EXISTS dishes (
    id TEXT PRIMARY KEY, restaurant_id TEXT NOT NULL REFERENCES restaurants(id), data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dishes_restaurant ON dishes(restaurant_id);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, email TEXT UNIQUE, password_hash TEXT,
    profile TEXT NOT NULL, profile_revision INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL CHECK(kind IN ('registered','demo','eval')),
    expires_at REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    browser INTEGER NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS carts (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL DEFAULT 0,
    lines TEXT NOT NULL DEFAULT '{}', constraints_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS previews (
    digest TEXT PRIMARY KEY, user_id TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    cart_revision INTEGER NOT NULL, profile_revision INTEGER NOT NULL,
    quote TEXT NOT NULL, stage INTEGER NOT NULL CHECK(stage IN (1, 2)),
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    preview_digest TEXT NOT NULL UNIQUE, quote TEXT NOT NULL,
    placed_at REAL NOT NULL, cancelled_at REAL
);
CREATE INDEX IF NOT EXISTS orders_owner ON orders(user_id, placed_at DESC);
CREATE TABLE IF NOT EXISTS chats (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    pending TEXT, shown_at REAL, active_turn TEXT, active_until REAL, draft TEXT
);
CREATE TABLE IF NOT EXISTS turns (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    id TEXT NOT NULL, PRIMARY KEY (user_id, id)
);
CREATE TABLE IF NOT EXISTS rate_limits (
    name TEXT NOT NULL, window INTEGER NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY(name, window)
);
