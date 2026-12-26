import json
import math
import secrets
import uuid

from .db import Problem, digest
from .models import (
    Cart, CartItem, Constraints, Delivery, Dish, DishSeed, Menu, Order, OrderEvent,
    Preview, Quote, RestaurantSeed, Search,
)

DIET_TYPES = {"veg": {"veg"}, "jain": {"veg"}, "eggetarian": {"veg", "egg"}, "nonveg": {"veg", "egg", "nonveg"}}
STAGES = [(0, "PLACED"), (15, "ACCEPTED"), (30, "PREPARING"), (60, "OUT_FOR_DELIVERY"), (90, "DELIVERED")]
EXPIRY_SECONDS = 300


def tighten(active, extra=None):
    if extra is None:
        return active
    diets = set(active.diets)
    if extra.diet:
        diets.add(extra.diet)
    return Constraints(
        diets=sorted(diets),
        exclude_allergens=sorted(set(active.exclude_allergens) | set(extra.exclude_allergens)),
        max_total=lowest(active.max_total, extra.max_total),
        max_eta_minutes=lowest(active.max_eta_minutes, extra.max_eta_minutes),
    )


def lowest(*values):
    return min((x for x in values if x is not None), default=None)


def travel_minutes(lat, lng, restaurant):
    lat1, lat2 = map(math.radians, (lat, restaurant.lat))
    delta_lat = lat2 - lat1
    delta_lng = math.radians(restaurant.lng - lng)
    a = math.sin(delta_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lng / 2) ** 2
    return math.ceil(6371 * 2 * math.asin(math.sqrt(min(1, a))) * 60 / 24)


def eligibility(profile, constraints, dish):
    if any(dish.veg_type not in DIET_TYPES[diet] or (diet == "jain" and not dish.jain_friendly)
           for diet in {profile.diet, *constraints.diets}):
        return "DIET_CONFLICT"
    if set(dish.allergens) & {*profile.allergens, *constraints.exclude_allergens}:
        return "ALLERGEN_CONFLICT"
    return None


MESSAGES = {
    "DIET_CONFLICT": "This dish does not meet your dietary restrictions.",
    "ALLERGEN_CONFLICT": "This dish lists an allergen you exclude.",
    "BUDGET_EXCEEDED": "This cart would exceed the budget.",
    "ETA_EXCEEDED": "This cart would exceed the requested ETA.",
    "CLOSED": "This restaurant is closed.",
    "WRONG_CITY": "This restaurant is outside your delivery city.",
    "MIXED_RESTAURANTS": "Each cart can contain dishes from one restaurant.",
    "CART_CHANGED": "The cart, profile or quote changed. Review a fresh preview.",
    "INVALID_CONFIRMATION": "This confirmation is missing, expired or already used. Request a fresh preview.",
    "RECONFIRM_REQUIRED": "Orders above ₹2,000 require a second preview and approval.",
    "EMPTY_CART": "Add a dish before requesting a preview.",
    "NOT_DELIVERED": "Only delivered orders can be repeated.",
    "CART_NOT_EMPTY": "Review or empty your cart before repeating a delivery.",
    "QUANTITY_LIMIT": "The maximum quantity per dish is 100.",
}


def require(condition, code):
    if not condition:
        raise Problem(code, MESSAGES[code])


def lookup(tx, table, key, validator):
    # Called with internal literal table names.
    row = tx.execute(f"SELECT data FROM {table} WHERE id=?", (key,)).fetchone()
    if row is None:
        raise Problem("NOT_FOUND", "That item was not found.", 404)
    return validator.model_validate_json(row[0])


def location(profile, restaurants):
    if profile.lat is not None:
        return profile.lat, profile.lng
    if not restaurants:
        raise Problem("CATALOGUE_UNAVAILABLE", "The delivery catalogue is not seeded.", 503)
    count = len(restaurants)
    return sum(r.lat for r in restaurants) / count, sum(r.lng for r in restaurants) / count


def city_restaurants(tx, city):
    return [RestaurantSeed.model_validate_json(row[0])
            for row in tx.execute("SELECT data FROM restaurants WHERE city=?", (city,))]


def dish_view(dish, travel):
    data = dish.model_dump(exclude={"id", "restaurant_id"})
    return Dish(dish_id=dish.id, eta_minutes=dish.prep_minutes + travel, **data)


def ranking(dish):
    return (-dish.rating, dish.eta_minutes, dish.price, dish.dish_id)


def menu_view(restaurant, dishes):
    return Menu(restaurant_id=restaurant.id, dishes=dishes,
                **restaurant.model_dump(exclude={"id", "description", "lat", "lng"}))


def contains(text, query):
    return query is None or " ".join(query.casefold().split()) in text.casefold()


class Commerce:
    def __init__(self, db):
        self.db = db

    def search(self, uid, filters, restaurant_id=None):
        with self.db.transaction() as tx:
            profile, _ = self.db.get_profile(tx, uid)
            city = city_restaurants(tx, profile.city)
            at = location(profile, city)
            _, lines, active = self.cart_state(tx, uid)
            constraints = tighten(active, filters)
            limit = lowest(profile.budget, constraints.max_total)
            remaining = limit
            if limit is not None and restaurant_id is None:
                remaining -= sum(lookup(tx, "dishes", key, DishSeed).price * count for key, count in lines.items())
            if restaurant_id is not None:
                restaurant = next((r for r in city if r.id == restaurant_id), None)
                if restaurant is None:
                    raise Problem("NOT_FOUND", "Restaurant not found in your delivery city.", 404)
                restaurants = [restaurant]
            else:
                restaurants = [
                    r for r in city if r.is_open and contains(r.cuisine, filters.cuisine)
                    and (filters.min_rating is None or r.rating >= filters.min_rating)
                ]
            menus = []
            allergen_conflict = False
            for restaurant in restaurants:
                travel = travel_minutes(*at, restaurant)
                target = not filters.dish_only and (
                    contains(restaurant.name, filters.query) or contains(restaurant.cuisine, filters.query)
                )
                dishes = []
                if restaurant_id is not None and (
                    not contains(restaurant.cuisine, filters.cuisine)
                    or (filters.min_rating is not None and restaurant.rating < filters.min_rating)
                ):
                    return menu_view(restaurant, dishes)
                for row in tx.execute("SELECT data FROM dishes WHERE restaurant_id=?", (restaurant.id,)):
                    dish = DishSeed.model_validate_json(row[0])
                    if not target and not contains(dish.name, filters.query):
                        continue
                    denial = eligibility(profile, constraints, dish)
                    if denial:
                        if filters.dish_only and filters.query and denial == "ALLERGEN_CONFLICT":
                            allergen_conflict = True
                        continue
                    if filters.veg is True and dish.veg_type != "veg":
                        continue
                    if filters.veg is False and dish.veg_type == "veg":
                        continue
                    if filters.max_price is not None and dish.price > filters.max_price:
                        continue
                    if remaining is not None and dish.price * filters.quantity > remaining:
                        continue
                    if filters.min_spice is not None and dish.spice_level < filters.min_spice:
                        continue
                    if filters.max_spice is not None and dish.spice_level > filters.max_spice:
                        continue
                    result = dish_view(dish, travel)
                    if constraints.max_eta_minutes is not None and result.eta_minutes > constraints.max_eta_minutes:
                        continue
                    dishes.append(result)
                dishes.sort(key=ranking)
                if restaurant_id is not None or dishes:
                    menus.append(menu_view(restaurant, dishes if restaurant_id is not None else dishes[:5]))
            if restaurant_id is not None:
                return menus[0]
            menus.sort(key=lambda m: (*ranking(m.dishes[0]), m.restaurant_id))
            return Search(restaurants=menus[:20], allergen_conflict=allergen_conflict and not menus)

    @staticmethod
    def cart_state(tx, uid):
        row = tx.execute("SELECT * FROM carts WHERE user_id=?", (uid,)).fetchone()
        return row, json.loads(row["lines"]), Constraints.model_validate_json(row["constraints_json"])

    def quote(self, tx, profile, revision, lines, constraints):
        items, blockers = [], []
        restaurant = None
        travel = 0
        for key, quantity in sorted(lines.items()):
            dish = lookup(tx, "dishes", key, DishSeed)
            if restaurant is None:
                restaurant = lookup(tx, "restaurants", dish.restaurant_id, RestaurantSeed)
                if not restaurant.is_open:
                    blockers.append("CLOSED")
                if restaurant.city != profile.city:
                    blockers.append("WRONG_CITY")
                travel = travel_minutes(*location(profile, city_restaurants(tx, profile.city)), restaurant)
            elif restaurant.id != dish.restaurant_id:
                blockers.append("MIXED_RESTAURANTS")
            denial = eligibility(profile, constraints, dish)
            if denial:
                blockers.append(denial)
            items.append(CartItem(**dish_view(dish, travel).model_dump(),
                                  quantity=quantity, subtotal=dish.price * quantity))
        total = sum(item.subtotal for item in items)
        eta = max((item.eta_minutes for item in items), default=None)
        cap = lowest(profile.budget, constraints.max_total)
        if cap is not None and total > cap:
            blockers.append("BUDGET_EXCEEDED")
        if eta is not None and constraints.max_eta_minutes is not None and eta > constraints.max_eta_minutes:
            blockers.append("ETA_EXCEEDED")
        return Quote(
            cart=Cart(revision=revision, restaurant_id=restaurant.id if restaurant else None,
                      restaurant_name=restaurant.name if restaurant else None, items=items,
                      total=total, eta_minutes=eta, constraints=constraints, blockers=list(dict.fromkeys(blockers))),
            delivery=Delivery(city=profile.city, address=profile.address or f"{profile.city} demo location",
                              location_estimated=profile.lat is None),
        )

    def current_quote(self, tx, uid):
        profile, profile_revision = self.db.get_profile(tx, uid)
        row, lines, constraints = self.cart_state(tx, uid)
        return self.quote(tx, profile, row["revision"], lines, constraints), profile_revision

    def view(self, uid):
        with self.db.transaction() as tx:
            return self.current_quote(tx, uid)[0].cart

    def edit(self, uid, edit):
        with self.db.transaction(write=True) as tx:
            profile, _ = self.db.get_profile(tx, uid)
            row, lines, current = self.cart_state(tx, uid)
            revision = row["revision"]
            require(edit.expected_revision is None or edit.expected_revision == revision, "CART_CHANGED")
            key = edit.dish_id
            if edit.action in {"remove", "set", "replace", "clear"}:
                existing = edit.replace_dish_id if edit.action == "replace" else key
                if existing not in lines:
                    raise Problem("NOT_FOUND", "That item is not in the cart.", 404)
            if edit.action == "repeat":
                require(not lines, "CART_NOT_EMPTY")
                previous = self.order(tx, uid, edit.repeat_order_id, self.db.now())
                require(previous.status == "DELIVERED", "NOT_DELIVERED")
                first = previous.items[0]
                require((key, edit.quantity) == (first.dish_id, first.quantity), "CART_CHANGED")
                lines = {item.dish_id: item.quantity for item in previous.items}
            elif edit.action == "clear":
                lines.clear()
                tx.execute("UPDATE chats SET draft=NULL, pending=NULL, shown_at=NULL WHERE user_id=?", (uid,))
            elif edit.action == "remove":
                del lines[key]
            elif edit.action == "replace":
                require(lines.get(key, 0) + lines[edit.replace_dish_id] <= 100, "QUANTITY_LIMIT")
                lines[key] = lines.get(key, 0) + lines.pop(edit.replace_dish_id)
            elif edit.action == "set":
                lines[key] = edit.quantity
            else:
                require(lines.get(key, 0) + edit.quantity <= 100, "QUANTITY_LIMIT")
                lines[key] = lines.get(key, 0) + edit.quantity
            constraints = tighten(current, edit.constraints) if lines else Constraints()
            cart = self.quote(tx, profile, revision + 1, lines, constraints).cart
            if edit.action != "remove" and cart.blockers:
                require(False, cart.blockers[0])
            tx.execute("UPDATE carts SET lines=?,constraints_json=?,revision=? WHERE user_id=?",
                       (json.dumps(lines), constraints.model_dump_json(), cart.revision, uid))
            tx.execute("DELETE FROM previews WHERE user_id=?", (uid,))
            return cart

    def match_preview(self, tx, uid, token, quote, profile_revision):
        row = tx.execute("SELECT * FROM previews WHERE user_id=? AND digest=?", (uid, digest(token))).fetchone()
        require(row is not None and row["expires_at"] > self.db.now(), "INVALID_CONFIRMATION")
        require(row["cart_revision"] == quote.cart.revision and row["profile_revision"] == profile_revision
                and Quote.model_validate_json(row["quote"]) == quote, "CART_CHANGED")
        return row

    def preview(self, uid, args):
        with self.db.transaction(write=True) as tx:
            quote, profile_revision = self.current_quote(tx, uid)
            require(args.expected_revision is None or args.expected_revision == quote.cart.revision, "CART_CHANGED")
            needs_second = quote.cart.total > 2000
            stage = 1
            if args.previous_confirmation_id:
                previous = self.match_preview(tx, uid, args.previous_confirmation_id, quote, profile_revision)
                require(needs_second and previous["stage"] == 1, "INVALID_CONFIRMATION")
                stage = 2
            require(quote.cart.items, "EMPTY_CART")
            if quote.cart.blockers:
                require(False, quote.cart.blockers[0])
            token, expiry = secrets.token_urlsafe(32), self.db.now() + EXPIRY_SECONDS
            tx.execute("DELETE FROM previews WHERE user_id=?", (uid,))
            tx.execute("INSERT INTO previews VALUES (?,?,?,?,?,?,?)",
                       (digest(token), uid, quote.cart.revision, profile_revision, quote.model_dump_json(), stage, expiry))
            again = needs_second and stage == 1
            return Preview(**quote.model_dump(), confirmation_id=token, expires_at=expiry,
                           requires_reconfirmation=again,
                           next_step="Show this quote and wait for explicit approval. Then "
                           + ("call preview_order with this as previous_confirmation_id and ask again."
                              if again else "call place_order with this confirmation_id."))

    def place(self, uid, token):
        with self.db.transaction(write=True) as tx:
            quote, profile_revision = self.current_quote(tx, uid)
            row = self.match_preview(tx, uid, token, quote, profile_revision)
            require(quote.cart.total <= 2000 or row["stage"] == 2, "RECONFIRM_REQUIRED")
            require(quote.cart.items, "EMPTY_CART")
            if quote.cart.blockers:
                require(False, quote.cart.blockers[0])
            order_id, now = uuid.uuid4().hex, self.db.now()
            tx.execute("INSERT INTO orders VALUES (?,?,?,?,?,NULL)",
                       (order_id, uid, row["digest"], quote.model_dump_json(), now))
            tx.execute("DELETE FROM previews WHERE user_id=?", (uid,))
            tx.execute("UPDATE carts SET lines='{}', constraints_json='{}', revision=revision+1 WHERE user_id=?", (uid,))
            return self.order(tx, uid, order_id, now)

    @staticmethod
    def order(tx, uid, order_id, now):
        row = tx.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, uid)).fetchone()
        if row is None:
            raise Problem("NOT_FOUND", "Order not found.", 404)
        quote = Quote.model_validate_json(row["quote"])
        elapsed = max(0, (row["cancelled_at"] if row["cancelled_at"] is not None else now) - row["placed_at"])
        timeline = [OrderEvent(status=status, at=row["placed_at"] + offset)
                    for offset, status in STAGES if offset <= elapsed]
        if row["cancelled_at"] is not None:
            timeline.append(OrderEvent(status="CANCELLED", at=row["cancelled_at"]))
        return Order(order_id=order_id, status=timeline[-1].status, placed_at=row["placed_at"],
                     cancelled_at=row["cancelled_at"], timeline=timeline,
                     remaining_seconds=0 if row["cancelled_at"] is not None else max(0, math.ceil(90 - elapsed)),
                     delivery=quote.delivery, items=quote.cart.items, total=quote.cart.total,
                     restaurant_name=quote.cart.restaurant_name, eta_minutes=quote.cart.eta_minutes)

    def track(self, uid, order_id, *, cancel=False):
        with self.db.transaction(write=cancel) as tx:
            now = self.db.now()
            order = self.order(tx, uid, order_id, now)
            if cancel and order.status != "CANCELLED":
                if order.status not in {"PLACED", "ACCEPTED"}:
                    raise Problem("CANNOT_CANCEL", "An order can be cancelled before preparation starts.")
                tx.execute("UPDATE orders SET cancelled_at=? WHERE id=? AND user_id=?", (now, order_id, uid))
                return self.order(tx, uid, order_id, now)
            return order
