import argparse
import hashlib
import io
import json
import os
import secrets
import sqlite3
import time
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from pydantic import TypeAdapter

from .models import CITIES, DishSeed, Profile, RestaurantSeed

DATASET_URL = "https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip"
DATASET_HASH = "c05d33d4d9099778d618b759b38c6c995690047e83b50cb12ba56ad35ce5c68f"
DATASET_FILES = {
    "restaurants.json": "4b5456c2fc5d90e8f641a93bf0ed376503597e3eab25f3b7b5b1142235eaed08",
    "dishes.json": "c83e1dea36bc499cc46e5b01205694a7c3315d16720ab6caea08b3ed15b15c23",
    "intents.json": "9135aee90a94cc974c912253203610d96d07e3c94f9afa4b1b42bd012df0a2bc",
}
PASSWORDS = PasswordHasher()


class Problem(Exception):
    def __init__(self, code, message, status=409):
        self.code, self.message, self.status = code, message, status
        super().__init__(f"{code}: {message}")

    def body(self):
        return {"code": self.code, "message": self.message}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class Database:
    def __init__(self, path, now=time.time):
        self.path = Path(path)
        self.now = now
        self.dummy_hash = None

    @contextmanager
    def transaction(self, *, write=False):
        con = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    def migrate(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction(write=True) as tx:
            version = tx.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise RuntimeError("Database schema is newer than this application.")
            if version == 0:
                for sql in Path(__file__).with_name("schema.sql").read_text().split(";"):
                    if sql.strip():
                        tx.execute(sql)
            if version == 1:
                tx.execute("ALTER TABLE chats ADD COLUMN draft TEXT")
            if version < 2:
                tx.execute("PRAGMA user_version = 2")
        with sqlite3.connect(self.path, timeout=5) as con:
            con.execute("PRAGMA journal_mode = WAL")
        self.dummy_hash = PASSWORDS.hash(secrets.token_urlsafe(32))

    def seed(self, restaurant_json, dish_json):
        restaurants = TypeAdapter(list[RestaurantSeed]).validate_json(restaurant_json)
        dishes = TypeAdapter(list[DishSeed]).validate_json(dish_json)
        restaurant_ids = {r.id for r in restaurants}
        if (
            len(restaurants) != 120 or restaurant_ids != {f"R{i:03d}" for i in range(1, 121)}
            or len(dishes) != 3000 or {d.id for d in dishes} != {f"D{i:04d}" for i in range(1, 3001)}
            or any(sum(r.city == city for r in restaurants) != 20 for city in CITIES)
            or any(sum(d.restaurant_id == rid for d in dishes) != 25 for rid in restaurant_ids)
        ):
            raise ValueError("The seed does not match the supplied v1 catalogue.")
        with self.transaction(write=True) as tx:
            tx.executemany(
                "INSERT INTO restaurants VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET city=excluded.city, data=excluded.data",
                ((r.id, r.city, r.model_dump_json()) for r in restaurants),
            )
            tx.executemany(
                "INSERT INTO dishes VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET restaurant_id=excluded.restaurant_id, data=excluded.data",
                ((d.id, d.restaurant_id, d.model_dump_json()) for d in dishes),
            )

    def new_user(self, profile, kind, *, email=None, password=None):
        uid, now = uuid.uuid4().hex, self.now()
        hashed = PASSWORDS.hash(password) if password is not None else None
        with self.transaction(write=True) as tx:
            tx.execute("DELETE FROM users WHERE expires_at <= ?", (now,))
            tx.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            try:
                tx.execute(
                    "INSERT INTO users (id,email,password_hash,profile,kind,expires_at) VALUES (?,?,?,?,?,?)",
                    (uid, email, hashed, profile.model_dump_json(), kind,
                     None if kind == "registered" else now + 86400),
                )
            except sqlite3.IntegrityError as exc:
                raise Problem("ACCOUNT_EXISTS", "An account already uses this email.") from exc
            tx.execute("INSERT INTO carts (user_id) VALUES (?)", (uid,))
            tx.execute("INSERT INTO chats (user_id) VALUES (?)", (uid,))
            return self.issue(tx, uid, browser=kind != "eval")

    def issue(self, tx, uid, *, browser):
        token = secrets.token_urlsafe(32)
        tx.execute("INSERT INTO sessions VALUES (?,?,?,?)", (digest(token), uid, browser, self.now() + 86400))
        return token

    def login(self, email, password):
        with self.transaction() as tx:
            user = tx.execute("SELECT id,password_hash FROM users WHERE email=?", (email,)).fetchone()
        try:
            PASSWORDS.verify(user["password_hash"] if user else self.dummy_hash, password)
        except VerificationError as exc:
            raise Problem("BAD_LOGIN", "Check your email and password.", 401) from exc
        if user is None:
            raise Problem("BAD_LOGIN", "Check your email and password.", 401)
        with self.transaction(write=True) as tx:
            return self.issue(tx, user["id"], browser=True)

    def user(self, token, *, browser=False):
        if not token or len(token) != 43:
            return None
        with self.transaction() as tx:
            now = self.now()
            return tx.execute(
                """SELECT users.id, users.kind FROM sessions JOIN users ON users.id=sessions.user_id
                WHERE digest=? AND sessions.expires_at>? AND (users.expires_at IS NULL OR users.expires_at>?)
                    AND (?=0 OR browser=1)""",
                (digest(token), now, now, browser),
            ).fetchone()

    def revoke(self, token):
        with self.transaction(write=True) as tx:
            tx.execute("DELETE FROM sessions WHERE digest=?", (digest(token),))

    def limit(self, name, maximum, seconds=60):
        now = self.now()
        window = int(now // seconds) * seconds
        with self.transaction(write=True) as tx:
            tx.execute("DELETE FROM rate_limits WHERE window < ?", (now - 86400,))
            count = tx.execute(
                """INSERT INTO rate_limits VALUES (?,?,1) ON CONFLICT(name,window)
                DO UPDATE SET count=count+1 RETURNING count""", (name, window)
            ).fetchone()[0]
        if count > maximum:
            raise Problem("RATE_LIMITED", "Too many requests. Try again shortly.", 429)

    @staticmethod
    def get_profile(tx, uid):
        row = tx.execute("SELECT profile,profile_revision FROM users WHERE id=?", (uid,)).fetchone()
        if row is None:
            raise Problem("UNAUTHENTICATED", "Sign in to continue.", 401)
        return Profile.model_validate_json(row["profile"]), row["profile_revision"]

    def profile(self, uid, changes=None):
        with self.transaction(write=changes is not None) as tx:
            profile, _ = self.get_profile(tx, uid)
            if changes is not None:
                if changes.get("city", profile.city) != profile.city:
                    changes = {"lat": None, "lng": None, **changes}
                new = Profile.model_validate({**profile.model_dump(), **changes})
                if new != profile:
                    tx.execute("UPDATE users SET profile=?,profile_revision=profile_revision+1 WHERE id=?",
                               (new.model_dump_json(), uid))
                    tx.execute("DELETE FROM previews WHERE user_id=?", (uid,))
                return new
            return profile


def read_dataset(path, *names):
    if path:
        path = Path(path)
        if path.is_dir():
            folder = path / "twiggy_genie_v1" if (path / "twiggy_genie_v1").is_dir() else path
            files = []
            for name in names:
                expected = DATASET_FILES[name]
                content = (folder / name).read_bytes()
                if hashlib.sha256(content).hexdigest() != expected:
                    raise ValueError(f"{name} checksum differs from the supplied v1 dataset.")
                files.append(content)
            return tuple(files)
        archive = path.read_bytes()
    else:
        with urllib.request.urlopen(DATASET_URL, timeout=30) as response:
            archive = response.read(200_000)
    if hashlib.sha256(archive).hexdigest() != DATASET_HASH:
        raise ValueError("Dataset checksum differs from the v1 archive.")
    with zipfile.ZipFile(io.BytesIO(archive)) as dataset:
        return tuple(dataset.read(f"twiggy_genie_v1/{name}") for name in names)


def main():
    parser = argparse.ArgumentParser(description="Migrate and seed a Twiggy database.")
    parser.add_argument("--dataset", "--archive", default=os.getenv("TWIGGY_DATASET"),
                        help="Extracted v1 folder or local ZIP. Downloads the official ZIP if no path is set.")
    parser.add_argument("--if-needed", action="store_true", help="Keep an existing complete catalogue.")
    args = parser.parse_args()
    db = Database(os.getenv("TWIGGY_DB", ".local/twiggy.sqlite3"))
    db.migrate()
    if args.if_needed:
        with db.transaction() as tx:
            counts = tx.execute("SELECT (SELECT count(*) FROM restaurants), (SELECT count(*) FROM dishes)").fetchone()
            if tuple(counts) == (120, 3000):
                print("Catalogue is already seeded.")
                return
    db.seed(*read_dataset(args.dataset, "restaurants.json", "dishes.json"))
    print("Seeded 120 restaurants and 3,000 dishes.")


if __name__ == "__main__":
    main()
