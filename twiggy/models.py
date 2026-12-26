import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

CITIES = ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune")
ALLERGENS = {"dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"}
ALLERGY_ALIASES = {
    "milk": {"dairy"}, "lactose": {"dairy"}, "eggs": {"egg"}, "peanuts": {"peanut"},
    "groundnut": {"peanut"}, "groundnuts": {"peanut"}, "moongfali": {"peanut"},
    "tree_nuts": {"tree_nut"}, "nuts": {"peanut", "tree_nut"}, "nut": {"peanut", "tree_nut"},
    "soya": {"soy"}, "prawn": {"shellfish"}, "prawns": {"shellfish"},
    "shrimp": {"shellfish"}, "crab": {"shellfish"}, "wheat": {"gluten"},
}
Diet = Literal["veg", "jain", "eggetarian", "nonveg"]
DishType = Literal["veg", "egg", "nonveg"]
CartAction = Literal["add", "set", "remove", "replace", "clear", "repeat"]
Quantity = Annotated[StrictInt, Field(ge=1, le=100)]
Budget = Annotated[StrictInt, Field(ge=1, le=100000)]
TotalCap = Annotated[StrictInt, Field(ge=0, le=100000)]
Spice = Annotated[StrictInt, Field(ge=0, le=5)]
EtaLimit = Annotated[StrictInt, Field(ge=1, le=300)]
MinimumRating = Annotated[float, Field(ge=0, le=5)]
DishID = Annotated[str, Field(pattern=r"^D\d{4}$")]
RestaurantID = Annotated[str, Field(pattern=r"^R\d{3}$")]
OrderID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
ConfirmationID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]
QueryText = Annotated[str, Field(min_length=1, max_length=140)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


def allergens(values: list[str]) -> list[str]:
    normalized = set()
    for value in values:
        key = re.sub(r"[\s-]+", "_", value.lower().strip())
        if key in ALLERGENS:
            normalized.add(key)
        elif key in ALLERGY_ALIASES:
            normalized.update(ALLERGY_ALIASES[key])
        else:
            raise ValueError("Unrecognized allergen. Use dairy, egg, gluten, peanut, shellfish, soy or tree_nut.")
    return sorted(normalized)


class Exclusions(Model):
    diet: Diet | None = None
    exclude_allergens: list[str] = Field(default_factory=list, max_length=20)
    max_total: TotalCap | None = None
    max_eta_minutes: EtaLimit | None = None

    @field_validator("exclude_allergens")
    @classmethod
    def known_allergens(cls, value):
        return allergens(value)


class Filters(Exclusions):
    query: QueryText | None = None
    dish_only: bool = False
    cuisine: QueryText | None = None
    veg: bool | None = None
    quantity: Quantity = 1
    min_spice: Spice | None = None
    max_spice: Spice | None = None
    max_price: Budget | None = None
    min_rating: MinimumRating | None = None

    @model_validator(mode="after")
    def check_spice_range(self):
        if self.min_spice is not None and self.max_spice is not None and self.min_spice > self.max_spice:
            raise ValueError("Minimum spice exceeds maximum spice.")
        return self


class Constraints(Exclusions):
    # A set preserves intersections, including veg plus Jain when preferences change.
    diets: list[Diet] = Field(default_factory=list)


class Profile(Model):
    city: str = "Bengaluru"
    diet: Diet = "veg"
    allergens: list[str] = Field(default_factory=list, max_length=20)
    budget: Budget | None = None
    address: str = Field("", max_length=240)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)

    @field_validator("city")
    @classmethod
    def supported_city(cls, value):
        for city in CITIES:
            if city.lower() == value.lower():
                return city
        raise ValueError("Use one of the six serviced cities.")

    @field_validator("allergens")
    @classmethod
    def known_allergens(cls, value):
        return allergens(value)

    @model_validator(mode="after")
    def coordinates_together(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Provide latitude and longitude together.")
        return self


class EvalProfile(Model):
    city: str
    diet: Diet
    allergens: list[str] = Field(max_length=20)
    budget: Budget | None = None


class RestaurantSeed(Model):
    id: RestaurantID
    name: QueryText
    city: Literal["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"]
    cuisine: QueryText
    description: str
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    rating: float = Field(ge=0, le=5)
    open_hours: str
    is_open: bool
    price_band: int = Field(ge=1, le=4)


class DishSeed(Model):
    id: DishID
    restaurant_id: RestaurantID
    name: QueryText
    veg_type: DishType
    jain_friendly: bool
    allergens: list[Literal["dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"]]
    spice_level: Spice
    price: Budget
    prep_minutes: int = Field(ge=1, le=300)
    rating: float = Field(ge=0, le=5)


class Dish(Model):
    dish_id: DishID
    name: str
    veg_type: DishType
    jain_friendly: bool
    allergens: list[str]
    spice_level: Spice
    price: Budget
    prep_minutes: int
    rating: float
    eta_minutes: int


class Menu(Model):
    restaurant_id: RestaurantID
    name: str
    city: str
    cuisine: str
    rating: float
    price_band: int
    open_hours: str
    is_open: bool
    dishes: list[Dish]


class Search(Model):
    restaurants: list[Menu]
    allergen_conflict: bool = False


class CartItem(Dish):
    quantity: Quantity
    subtotal: int


class Cart(Model):
    revision: int
    restaurant_id: RestaurantID | None
    restaurant_name: str | None
    items: list[CartItem]
    total: int
    eta_minutes: int | None
    constraints: Constraints
    blockers: list[str]


class Edit(Model):
    dish_id: DishID
    quantity: Quantity = 1
    action: CartAction = "add"
    replace_dish_id: DishID | None = None
    repeat_order_id: OrderID | None = None
    constraints: Exclusions | None = None
    expected_revision: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def check_action(self):
        if self.action in {"clear", "repeat"} and self.expected_revision is None:
            raise ValueError("This cart action requires its current revision.")
        if (self.action == "repeat") != (self.repeat_order_id is not None):
            raise ValueError("Specify repeat_order_id only when repeating a delivery.")
        if (self.action == "replace") != (self.replace_dish_id is not None):
            raise ValueError("Specify replace_dish_id only when replacing a line.")
        if self.replace_dish_id == self.dish_id:
            raise ValueError("The replacement must be a different dish.")
        return self


class PreviewInput(Model):
    previous_confirmation_id: ConfirmationID | None = None
    expected_revision: int | None = Field(None, ge=0)


class PlaceInput(Model):
    confirmation_id: ConfirmationID


class Delivery(Model):
    address: str
    city: str
    location_estimated: bool


class Quote(Model):
    cart: Cart
    delivery: Delivery


class Preview(Quote):
    confirmation_id: ConfirmationID
    expires_at: float
    requires_reconfirmation: bool
    next_step: str


Status = Literal["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"]


class OrderEvent(Model):
    status: Status
    at: float


class Order(Model):
    order_id: OrderID
    status: Status
    placed_at: float
    cancelled_at: float | None
    timeline: list[OrderEvent]
    remaining_seconds: int
    delivery: Delivery
    items: list[CartItem]
    total: int
    restaurant_name: str
    eta_minutes: int
