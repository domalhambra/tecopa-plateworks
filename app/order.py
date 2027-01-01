# app/order.py
"""One customer order on disk (order pipeline spec, section 1).

    <orders root>/<order>/in/           the customer's files; only `order new` writes
                                        here, and it adds a file and replaces none
                            order.toml  Dom's decisions: title, size, orientation;
                                        a set's gap; the preview's sizes. From the
                                        intake: order_number, returning, client, email,
                                        member. band_side: the photo band's end.
                                        viewshed: the wash, true or 0 to 1, off by default
                            work/       plate/, state.json, report.txt
                            out/        print and customer files (later sub-projects)

Customer data stays outside the repo, which is public. The orders root is
~/Library/Application Support/Tecopa Plateworks/Orders; TECOPA_ORDERS_DIR moves it. state.json holds what Prepare and the studio decide; its "manual" key holds
Dom's studio changes, and Prepare never erases them."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from app import panels as panel_geo
from app.regionbuild import slugify

ORDERS_ENV = "TECOPA_ORDERS_DIR"
TRACK_EXTS = (".gpx", ".kml", ".kmz")
MAX_WIDTH_IN = 17.0            # the PRO-1100 feeds at most 17 in wide
DEFAULT_SIZE = "11x17"         # the menu is 11x17 and 17x22 (decisions, 2026-10-10)
ORIENTATIONS = ("portrait", "landscape")
SET_SIZES = {"two": 2, "three": 3}     # a set of 17 x 22 in panels (spec, 2026-10-11)
DEFAULT_GAP = 2.0                      # inches between two panels on the wall
SIZE_KEYS = ("11x17", "17x22", "two", "three")     # what a preview can offer
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)\s*$")
# The intake's order number, TP-YY-NNN (client intake spec, 2026-10-12). It ends a
# Payment Link, so nothing but these characters may be in it.
ORDER_NUMBER = re.compile(r"TP-[0-9]{2}-[0-9]{3,5}")
# An address for the To line of the preview email: one @, no space, no character that
# a mail header or a URL reads as a separator.
EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
CLIENT_MAX_CHARS = 80
BAND_SIDES = ("top", "bottom")         # the photo band's end of the sheet (order photos, B2)
DEFAULT_VIEWSHED = 0.6                 # `viewshed = true`: the wash's strength (wash spec, 19)


class OrderError(ValueError):
    """The order folder or its order.toml is not usable. The message is for Dom."""


# Beside the app's regions, blobs and uploads: local, never synced, and under no git
# checkout, which refuse_inside_repo would refuse (decision, 2026-11-06).
DEFAULT_ORDERS = os.path.join("Library", "Application Support", "Tecopa Plateworks",
                              "Orders")


def orders_root() -> str:
    return os.environ.get(ORDERS_ENV) or os.path.join(os.path.expanduser("~"),
                                                      DEFAULT_ORDERS)


def cache_path() -> str:
    """The HyRiver request cache every order's plate build shares."""
    return os.path.join(orders_root(), "_cache", "aiohttp_cache.sqlite")


def _repo_root() -> str:
    """This checkout's root: the parent of the `app` package dir. A test
    monkeypatches this to point the inside-the-repo check at a throwaway tmp dir."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def refuse_inside_repo(path) -> None:
    """Raise OrderError if `path` resolves (realpath, so a symlink can't dodge it)
    inside this repo. The repo is public; an order folder holds a customer's
    private tracks and photos, and TECOPA_ORDERS_DIR must not point into it either."""
    repo = os.path.realpath(_repo_root())
    real = os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))
    inside = real == repo or real.startswith(repo + os.sep)
    # In the Mac app the code root is inside the bundle, so also refuse any git
    # checkout: a `.git` folder or pointer file at the path or any parent.
    p = real
    while not inside:
        inside = os.path.exists(os.path.join(p, ".git"))
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    if inside:
        raise OrderError(f"Order folders must live outside the repo, which is "
                         f"public: {path}. Use ~/Library/Application Support/"
                         f"Tecopa Plateworks/Orders.")


def parse_size(text) -> tuple:
    """'17x11' -> (11.0, 17.0), short side first."""
    m = _SIZE.match(str(text))
    if not m:
        raise OrderError(f'size {text!r} is not like 11x17, and is not "two" or "three"')
    short, long_ = sorted((float(m.group(1)), float(m.group(2))))
    if short <= 0:
        raise OrderError(f"size {text!r} must be larger than zero")
    if short > MAX_WIDTH_IN:
        raise OrderError(f"size {text!r} is wider than the PRO-1100's "
                         f"{MAX_WIDTH_IN:g} in")
    return (short, long_)


def parse_order_size(text) -> tuple:
    """'11x17' -> ((11.0, 17.0), 1). 'two' -> ((17.0, 22.0), 2): a set, by its panel."""
    key = str(text).strip().lower()
    if key in SET_SIZES:
        return ((panel_geo.PANEL_SHORT_IN, panel_geo.PANEL_LONG_IN), SET_SIZES[key])
    return (parse_size(text), 1)


def parse_gap(value) -> float:
    """The gap of a set, in inches: 0, 2 or 4."""
    # membership on the value itself: float() of a 400-digit integer overflows
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or value not in panel_geo.GAPS_IN):
        text = repr(value) if len(repr(value)) <= 40 else repr(value)[:40] + "..."
        raise OrderError(f"gap must be 0, 2 or 4 (inches), not {text}")
    return float(value) + 0.0          # -0.0 becomes 0.0: one hash, and "0 in gap"


def parse_sizes(value) -> tuple:
    """The sizes a preview must offer, from order.toml. () means the fit rule decides."""
    if value is None:
        return ()
    if (not isinstance(value, list) or not value
            or any(not isinstance(v, str) or v not in SIZE_KEYS for v in value)):
        raise OrderError(f"sizes must be a list of {', '.join(SIZE_KEYS)}, not {value!r}")
    return tuple(value)


def parse_order_number(value) -> str:
    """The intake's order number, or "" for an order made before the intake."""
    if value is None:
        return ""
    if not isinstance(value, str) or not ORDER_NUMBER.fullmatch(value):
        raise OrderError(f"order_number must be like TP-26-001, not {value!r}")
    return value


def parse_returning(value) -> bool:
    """True for a next-year order: the next-year prices and Payment Links."""
    if value is None:
        return False
    if not isinstance(value, bool):
        raise OrderError(f"returning must be true or false, not {value!r}")
    return value


def parse_member(value) -> bool:
    """True for a member at plateworks.org: the member links, with no shipping."""
    if value is None:
        return False
    if not isinstance(value, bool):
        raise OrderError(f"member must be true or false, not {value!r}")
    return value


def parse_band_side(value) -> str:
    """The end of the sheet the photo band takes: "top" (the default) or "bottom"."""
    if value is None:
        return "top"
    if value not in BAND_SIDES:
        raise OrderError(f'band_side must be "top" or "bottom", not {value!r}')
    return value


def parse_viewshed(value) -> float:
    """The wash's strength from order.toml's `viewshed`: `true` is DEFAULT_VIEWSHED, a number
    from 0 to 1 is used as given, and `false`, 0 or no key is 0.0, off. An order with no key
    prints as it always did (viewshed wash spec, decisions 10 and 19). Anything else, "yes"
    among it, stops the order with the key named: a misspelt value must not turn the wash
    off without a word."""
    if value is None or value is False:
        return 0.0
    if value is True:
        return DEFAULT_VIEWSHED
    # a comparison on the value itself: float() of a 400-digit integer overflows
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= 1):
        return float(value) + 0.0          # -0.0 becomes 0.0: one hash
    text = repr(value) if len(repr(value)) <= 40 else repr(value)[:40] + "..."
    raise OrderError(f"viewshed must be true, false or a number from 0 to 1, not {text}")


def parse_client(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise OrderError(f"client must be text in quotes, not {value!r}")
    value = " ".join(value.split())
    if len(value) > CLIENT_MAX_CHARS:
        raise OrderError(f"client has {len(value)} characters, and the most is {CLIENT_MAX_CHARS}")
    return value


def parse_email(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 254 or not EMAIL.fullmatch(value):
        raise OrderError(f"email {value!r} is not an email address")
    return value


@dataclass(frozen=True)
class Order:
    dir: str
    title: str
    subtitle: str
    size: tuple
    orientation: str
    notes: str
    panels: int = 1          # 2 or 3: a set of 17 x 22 in panels
    gap: float = 0.0         # inches between two panels; 0.0 for a single sheet
    sizes: tuple = ()        # the preview's override list
    order_number: str = ""   # TP-26-001, from the intake; "" for an older order
    returning: bool = False  # a next-year order: the next-year prices and links
    client: str = ""         # the client's name, for the preview email
    email: str = ""          # the client's address, for the To line of that email
    member: bool = False     # a member at plateworks.org: the member links, no shipping
    band_side: str = "top"   # the photo band's end of the sheet: "top" or "bottom"
    viewshed: float = 0.0    # the wash's strength, from order.toml's `viewshed`; 0.0 is off

    @property
    def id(self) -> str:
        return "order_" + slugify(os.path.basename(os.path.normpath(self.dir)))

    @property
    def in_dir(self) -> str:
        return os.path.join(self.dir, "in")

    @property
    def work_dir(self) -> str:
        return os.path.join(self.dir, "work")

    @property
    def plate_root(self) -> str:
        return os.path.join(self.work_dir, "plate")

    @property
    def state_path(self) -> str:
        return os.path.join(self.work_dir, "state.json")

    def print_in(self) -> tuple:
        """(width, height) in inches as printed. A set gives its hung sheet, gaps
        included: landscape is panels 22 in across, portrait is 17 in across."""
        short, long_ = self.size
        landscape = self.orientation != "portrait"
        if self.panels > 1:
            across = long_ if landscape else short
            return (self.panels * across + (self.panels - 1) * self.gap,
                    short if landscape else long_)
        return (long_, short) if landscape else (short, long_)

    def track_files(self) -> list:
        if not os.path.isdir(self.in_dir):
            return []
        return sorted(os.path.join(self.in_dir, f) for f in os.listdir(self.in_dir)
                      if not f.startswith(".") and f.lower().endswith(TRACK_EXTS))

    def photo_files(self) -> list:
        """The customer's photos in in/, by file name. Only `order new` writes in/."""
        from app.photos import PHOTO_EXTS      # here: app.photos loads pillow-heif
        if not os.path.isdir(self.in_dir):
            return []
        return sorted(os.path.join(self.in_dir, f) for f in os.listdir(self.in_dir)
                      if not f.startswith(".") and f.lower().endswith(PHOTO_EXTS))

    def payloads(self) -> list:
        """(bytes, filename) pairs, the shape app.ingest reads."""
        out = []
        for path in self.track_files():
            with open(path, "rb") as f:
                out.append((f.read(), os.path.basename(path)))
        return out

    def inputs_hash(self) -> str:
        """Changes when a track file, the size, the orientation, or a set's panel
        count or gap changes."""
        h = hashlib.sha256()
        for data, name in self.payloads():
            h.update(name.encode())
            h.update(hashlib.sha256(data).digest())
        h.update(repr((self.size, self.orientation)).encode())
        if self.panels > 1:        # a single sheet's hash is what it always was
            h.update(repr((self.panels, self.gap)).encode())
        return h.hexdigest()


def load(folder) -> Order:
    folder = os.path.abspath(os.path.expanduser(str(folder)))
    refuse_inside_repo(folder)
    toml_path = os.path.join(folder, "order.toml")
    if not os.path.isfile(toml_path):
        raise OrderError(f"no order.toml in {folder}")
    try:
        with open(toml_path, "rb") as f:
            cfg = tomllib.load(f)
    except tomllib.TOMLDecodeError as ex:
        raise OrderError(f"order.toml does not parse: {ex}") from ex
    title = str(cfg.get("title", "")).strip()
    if not title:
        raise OrderError("order.toml needs a title")
    orientation = str(cfg.get("orientation", "portrait")).lower()
    if orientation not in ORIENTATIONS:
        raise OrderError(f"orientation must be portrait or landscape, not {orientation!r}")
    size, panels = parse_order_size(cfg.get("size", DEFAULT_SIZE))
    gap = parse_gap(cfg.get("gap", DEFAULT_GAP)) if panels > 1 else 0.0
    return Order(dir=folder, title=title,
                 subtitle=str(cfg.get("subtitle", "")).strip(),
                 size=size, orientation=orientation, notes=str(cfg.get("notes", "")),
                 panels=panels, gap=gap, sizes=parse_sizes(cfg.get("sizes")),
                 order_number=parse_order_number(cfg.get("order_number")),
                 returning=parse_returning(cfg.get("returning")),
                 client=parse_client(cfg.get("client")), email=parse_email(cfg.get("email")),
                 member=parse_member(cfg.get("member")),
                 band_side=parse_band_side(cfg.get("band_side")),
                 viewshed=parse_viewshed(cfg.get("viewshed")))


class PlateRecord(TypedDict):
    """The plate Prepare chose. `built` is under the order's own work/plate/."""
    id: str
    root: str
    kind: Literal["curated", "built"]
    grid_m: float
    upsample: NotRequired[float]
    us_share: NotRequired[float]
    hole_fill: NotRequired[dict[str, Any] | None]


class Approval(TypedDict):
    hash: str
    at: str


class Manual(TypedDict, total=False):
    """What the studio changed by hand. Prepare reads these and never writes one."""
    frame: list[float]
    photos: dict[str, dict[str, Any]]
    spec: dict[str, Any] | None
    spec_inputs_hash: str | None
    spec_set_aside: dict[str, Any]
    band_side: str


class OrderState(TypedDict, total=False):
    """work/state.json. Every key is optional: an order that never ran Prepare has none."""
    inputs_hash: str
    epsg: int
    print_in: list[float]
    panels: int
    gap: float
    frame: list[float]                  # the frame in use: open_frame, or grown for a band
    open_frame: list[float]
    frame_from_manual: list[float] | None
    track_bounds_m: list[float]
    fill: float
    need_m: float
    plate: PlateRecord
    landcover_rebuilds: int
    hole_notes: list[Any]
    warnings: list[str]
    photos: list[dict[str, Any]]
    photo_plan: bool
    photo_plan_side: str | None
    photo_layout: str
    photo_band_side: str
    photo_box_in: float
    photo_warnings: list[str]
    layout_crop: list[float]
    waypoints: list[dict[str, Any]]
    waypoints_collapsed: int
    waypoint_warnings: list[str]
    proof: dict[str, Any] | None
    band_frame: bool
    approval: Approval | None
    manual: Manual


def read_state(order: Order) -> OrderState:
    try:
        with open(order.state_path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as ex:
        raise OrderError(f"work/state.json is not readable ({ex}). "
                         "Fix or delete it, then run Prepare again.") from ex


def write_state(order: Order, updates: OrderState) -> OrderState:
    """Merge `updates` into state.json. The "manual" key is skipped: only update_manual
    writes it, so Prepare can never erase a studio change."""
    state = read_state(order)
    for key, value in updates.items():
        if key != "manual":
            state[key] = value
    _dump(order, state)
    return state


def set_manual(order: Order, key: str, value: object) -> OrderState:
    return update_manual(order, {key: value})


def update_manual(order: Order, updates: dict[str, Any],
                  state_updates: OrderState | None = None) -> OrderState:
    """Set several "manual" keys in one write, so a reader never sees half of them.
    `state_updates` (top-level keys other than "manual") ride the same write: a studio
    edit clears the approval with the edit, never in a second write."""
    state = read_state(order)
    for key, value in (state_updates or {}).items():
        if key != "manual":
            state[key] = value
    state.setdefault("manual", {}).update(updates)
    _dump(order, state)
    return state


def _dump(order: Order, state: OrderState) -> None:
    """Write through a unique temp file, so two writers at once (Prepare and the
    studio) never share a temp name, and a reader never sees half a file."""
    os.makedirs(order.work_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=order.work_dir, prefix="state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, order.state_path)
    except BaseException:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass
        raise
