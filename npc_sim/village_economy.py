"""Demand planning, explicit supplier commitments, and cash/stock accounting."""

from math import ceil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from npc_sim import village
from npc_sim.village_economy_models import (
    VillageEconomyConfig, VillageEconomyMovement, VillageEconomyPayment,
    VillageEconomyState, VillageMealPlan, VillageSupplierOrder,
)

if TYPE_CHECKING:
    from npc_sim.world import World


VERBS = {"village_plan_supplies", "village_propose_order", "village_accept_order",
         "village_reject_order", "village_defer_order", "village_cancel_order",
         "village_return_cargo", "village_respond_late_fuel", "village_public_craft",
         "village_public_work"}
ACTIVE = {"proposed", "accepted", "accepted_planned", "in_production", "ready_to_collect",
          "in_transit", "blocked", "deferred"}
COMMITTED = {"accepted", "accepted_planned", "in_production", "ready_to_collect", "in_transit"}
LOADABLE = COMMITTED | {"blocked"}


def example_config(scenario: Any) -> dict[str, Any]:
    """Return a fresh Millhaven policy without changing scenario or real funds.

    Breakfast is included only when its daily-life schedule is enabled. The
    courier funds a one-coin meal subsidy from its existing finite balance;
    exhausted funding is an explicit unaffordable meal, never free money.
    """
    base = scenario.village
    if base is None:
        raise ValueError("The economy example requires a village scenario")
    innkeeper = next((rid for rid, resident in base.residents.items()
                      if "hospitality" in resident.skills), None)
    if innkeeper is None or base.residents[innkeeper].job is None:
        raise ValueError("The economy example requires a real innkeeper and cooking recipe")
    job = base.residents[innkeeper].job
    diners = len(base.residents)
    bread_yield = job.outputs.get("meals", 2)
    fish_portions = min(diners, (diners // 3) // bread_yield * bread_yield)
    plans = []
    if getattr(base, "breakfast", False):
        use_minute = max(resident.wake_minute for resident in base.residents.values()) + base.breakfast_delay
        plans.append({"id": "breakfast", "use_minute": use_minute, "portions": diners,
                      "recipe_portions": {"bread": diners}})
    plans.append({"id": "supper", "use_minute": 1140, "portions": diners,
                  "recipe_portions": {"bread": diners - fish_portions, "fish": fish_portions},
                  "tea_portions": diners})
    suppliers = {product: rid for rid, resident in base.residents.items() if resident.job
                 for product in resident.job.outputs if product in base.prices and rid != innkeeper}
    for product, skill in (("hay", "farming"), ("herbs", "herbalism"), ("logs", "forestry")):
        supplier = next((rid for rid, resident in base.residents.items() if skill in resident.skills), None)
        if supplier and product in base.prices:
            suppliers[product] = supplier
    raw_reserves = {"grain": 4, "flour": 2, "iron": 2, "logs": 4,
                    "hay": 2, "herbs": 2, "timber": 2}
    reserves = {location: {product: raw_reserves[product] for product in stock if product in raw_reserves}
                for location, stock in base.stocks.items()}
    reserves = {location: stock for location, stock in reserves.items() if stock}
    targets = {}
    for resident in base.residents.values():
        if resident.job:
            outputs = resident.job.outputs
            maintenance = {product: amount for product, amount in (("planks", 2), ("wagon-parts", 1))
                           if product in outputs}
            if maintenance:
                targets[resident.work] = maintenance
    policy = VillageEconomyConfig.model_validate({
        "innkeeper": innkeeper,
        "recipes": {"bread": {"inputs": dict(job.inputs), "portions": bread_yield},
                    "fish": {"inputs": {"fish": 1}, "portions": bread_yield}},
        "meal_plans": plans, "suppliers": suppliers, "stock_buffer": {"bread": 1},
        "reserve_targets": reserves, "production_targets": targets,
        "prices": {product: base.prices[product] for product in ("bread", "fish", "tea") if product in base.prices},
        "meal_price": 2, "delivery_fee": 1,
        "subsidy_per_meal": 1, "subsidy_payer": base.courier,
        "cooking_lead_minutes": 60, "delivery_lead_minutes": 30, "require_orders": True,
    })
    wrapped = SimpleNamespace(**base.model_dump())
    wrapped.residents, wrapped.economy = base.residents, policy
    validate_config(SimpleNamespace(village=wrapped))
    return policy.model_dump(mode="json")


def config(world: "World") -> VillageEconomyConfig | None:
    state = getattr(world.state.village, "economy", None)
    return state.config if state and state.config is not None else getattr(world.scenario.village, "economy", None)


def _state(world: "World") -> VillageEconomyState | None:
    return getattr(world.state.village, "economy", None)


def validate_config(scenario: Any) -> None:
    base = scenario.village
    policy = getattr(base, "economy", None)
    if policy is None:
        return
    if not base.expanded_rules:
        raise ValueError("The economy requires expanded rules and real freshness ledgers")
    if policy.innkeeper not in base.residents:
        raise ValueError("Economy innkeeper must be a real resident")
    accounts = set(base.coins)
    if policy.subsidy_payer is not None and policy.subsidy_payer not in accounts:
        raise ValueError("Meal subsidies must name an existing funded account")
    for project in policy.public_works:
        if (project.location not in base.stocks
                or any(material not in base.prices for material in project.materials)
                or any(worker not in base.residents for worker in project.workers)):
            raise ValueError("Public works must use real locations, products and residents")
    for product, craft in policy.public_crafts.items():
        supplier = base.residents.get(craft.supplier)
        if (supplier is None or product not in base.prices or craft.product != product
                or any(material not in base.prices for material in craft.inputs)):
            raise ValueError("Public crafts must name real products, inputs and suppliers")
    if policy.retail_store not in base.stocks:
        raise ValueError("Retail store must name a real stock location")
    prices = {**base.prices, **policy.prices}
    products = set(prices)
    if any(resource not in products for recipe in policy.recipes.values() for resource in recipe.inputs):
        raise ValueError("Recipe inputs must name real priced products")
    if any(resource not in products for resource in policy.stock_buffer):
        raise ValueError("Stock buffers must name real priced products")
    for resource, supplier in policy.suppliers.items():
        if resource not in products or supplier not in base.residents:
            raise ValueError("Suppliers must name real products and residents")
    for product, alternatives in policy.supplier_alternatives.items():
        if (product not in policy.suppliers or not alternatives
                or len(set(alternatives)) != len(alternatives)
                or policy.suppliers[product] in alternatives
                or any(resident not in base.residents for resident in alternatives)):
            raise ValueError("Supplier alternatives require a configured primary and distinct other real residents")
    for targets in (policy.reserve_targets, policy.production_targets, policy.stock_capacities):
        for location, quantities in targets.items():
            if location not in base.stocks or any(resource not in products for resource in quantities):
                raise ValueError("Reserve/production targets must name real stock locations and products")
    for location, capacities in policy.stock_capacities.items():
        for product, capacity in capacities.items():
            if policy.reserve_targets.get(location, {}).get(product, 0) > capacity:
                raise ValueError("A stock reserve cannot exceed its configured storage capacity")
            if base.stocks[location].get(product, 0) > capacity:
                raise ValueError("Opening stock exceeds its configured storage capacity")


def initial_state(scenario: Any) -> VillageEconomyState | None:
    policy = getattr(scenario.village, "economy", None)
    if policy is None:
        return None
    state = VillageEconomyState(config=policy.model_copy(deep=True),
                                initial_coins=scenario.village.coins.copy())
    if policy.town_treasury:
        state.initial_coins["town"] = policy.town_treasury
    if scenario.village.initial_stock_seed_id:
        state.movements.extend(VillageEconomyMovement(
            minute=scenario.village.start_minute, location=location,
            product=product, quantity=quantity, kind="imported")
            for location, stock in scenario.village.stocks.items()
            for product, quantity in stock.items() if quantity)
    return state


def reconcile_inventory(world: "World") -> list[dict[str, Any]]:
    """Reconcile every physical stock ledger against recorded movements since world creation."""
    state = world.state.village
    if state is None:
        raise ValueError("An initialized village is required for inventory reconciliation")
    economy = _state(world)
    if economy is None:
        raise ValueError("An economy ledger is required for inventory reconciliation")
    if not state.initial_stock_seed_id:
        raise ValueError("Reconciliation requires a provenance-backed initial stock seed")
    balances: dict[tuple[str, str], int] = {}
    increases = {"produced", "delivered", "returned", "imported"}
    decreases = {"consumed", "loaded", "spoiled", "exported"}
    for movement in economy.movements:
        sign = 1 if movement.kind in increases else -1 if movement.kind in decreases else None
        if sign is None:
            raise ValueError(f"Unknown inventory movement kind: {movement.kind}")
        key = movement.location, movement.product
        balances[key] = balances.get(key, 0) + sign * movement.quantity
    result = []
    for location, product in sorted(balances.keys() | {
            (location, product) for location, stock in state.stocks.items() for product in stock}):
        expected = balances.get((location, product), 0)
        actual = state.stocks.get(location, {}).get(product, 0)
        if actual != expected:
            result.append({"location": location, "product": product,
                           "expected": expected, "actual": actual})
    return result


def _validate_live_config(world: "World", policy: VillageEconomyConfig) -> None:
    base = world.scenario.village
    wrapped = SimpleNamespace(**base.model_dump())
    wrapped.residents, wrapped.economy = base.residents, policy
    from npc_sim import village_research
    wrapped.prices = village_research.prices(world)
    validate_config(SimpleNamespace(village=wrapped))


def configure_supplier_alternatives(world: "World", alternatives: dict[str, list[str]]) -> None:
    state, current = _state(world), config(world)
    if state is None or current is None:
        raise ValueError("Supplier alternatives require an enabled economy")
    policy = current.model_copy(update={"supplier_alternatives": alternatives})
    _validate_live_config(world, policy)
    state.config = policy


def configure(world: "World", values: dict[str, Any]) -> None:
    policy = VillageEconomyConfig.model_validate(values)
    _validate_live_config(world, policy)
    state = _state(world)
    if state is None:
        world.state.village.economy = VillageEconomyState(config=policy,
                                                        initial_coins=world.state.village.coins.copy())
    else:
        if any(order.status in ACTIVE or order.in_transit for order in state.orders.values()):
            raise ValueError("Resolve outstanding orders and cargo before changing economy policy")
        state.config = policy


def unit_price(world: "World", resource: str) -> int:
    from npc_sim import village_research
    policy = config(world)
    values = village_research.prices(world)
    return policy.prices.get(resource, values.get(resource, 0)) if policy else values.get(resource, 0)


def supplier_unit_price(world: "World", supplier: str, resource: str) -> int:
    price = unit_price(world, resource)
    policy = config(world)
    base = world.scenario.village
    if (policy and supplier in base.residents
            and base.residents[supplier].work == policy.retail_store
            and policy.retail_markup_percent):
        return ceil(price * (100 + policy.retail_markup_percent) / 100)
    return price


def daily_recipe_portions(world: "World", plan: VillageMealPlan, day: int) -> dict[str, int]:
    state = _state(world)
    if plan.id == "supper" and state and state.daily_menu and state.daily_menu.day == day:
        return state.daily_menu.recipe_portions.copy()
    return plan.recipe_portions.copy()


def choose_daily_menu(world: "World") -> dict[str, int]:
    policy, economy = config(world), _state(world)
    state = world.state.village
    if policy is None or economy is None:
        raise ValueError("A configured economy is required for daily menu planning")
    supper = next((plan for plan in policy.meal_plans if plan.id == "supper"), None)
    if supper is None:
        raise ValueError("Daily menu planning requires a supper plan")
    day = state.minute // 1440
    fallback = dict(supper.recipe_portions)
    store = policy.retail_store
    local = {}
    if state.communication:
        for memory in state.communication.knowledge.get(policy.innkeeper, {}).values():
            notice = memory.snapshot
            if (memory.confidence != "direct" or notice.terms.destination != store
                    or notice.terms.type != "supply_request" or notice.terms.subject not in policy.recipes):
                continue
            if notice.status == "completed":
                local[notice.terms.subject] = local.get(notice.terms.subject, 0) + notice.terms.quantity
    candidates = []
    for recipe in policy.recipes:
        if recipe in {"bread", "fish"}:
            continue
        definition = policy.recipes[recipe]
        portions = fallback.get("fish", 0)
        batches = ceil(portions / definition.portions)
        enough = all(local.get(product, 0) >= amount * batches
                     for product, amount in definition.inputs.items())
        if enough:
            candidates.append((recipe, portions))
    if candidates:
        recipe, portions = sorted(candidates, key=lambda item: item[0])[0]
        fallback.pop("fish", None)
        fallback[recipe] = portions
    result = {name: quantity for name, quantity in fallback.items() if quantity}
    if sum(result.values()) != supper.portions:
        raise ValueError("Daily menu must cover every planned supper portion")
    from npc_sim.village_economy_models import VillageDailyMenu
    economy.daily_menu = VillageDailyMenu(day=day, selected_at=state.minute, recipe_portions=result)
    return result


def delivery_fee(world: "World") -> int:
    policy = config(world)
    return (policy.delivery_fee if policy and policy.delivery_fee is not None
            else world.scenario.village.delivery_fee)


def meal_policy(world: "World") -> tuple[int, str | None, int]:
    policy = config(world)
    return ((policy.meal_price if policy.meal_price is not None else world.scenario.village.meal_price),
            policy.subsidy_payer, policy.subsidy_per_meal) if policy else (
                world.scenario.village.meal_price, None, 0)


def record_payment(world: "World", payer: str, payee: str, amount: int, kind: str) -> bool:
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        raise ValueError("Payments require nonnegative integer amounts")
    state = world.state.village
    entry = VillageEconomyPayment(minute=state.minute, payer=payer, payee=payee,
                                  amount=amount, kind=kind)
    if payer not in state.coins or payee not in state.coins or state.coins[payer] < amount:
        return False
    state.coins[payer] -= amount
    state.coins[payee] += amount
    economy = _state(world)
    if economy is not None and amount:
        economy.payments.append(entry)
    return True


def ensure_public_works(world: "World") -> None:
    """Create one bounded supplier order per civic-material batch when work is due."""
    policy, economy = config(world), _state(world)
    state = world.state.village
    if policy is None or economy is None or not policy.public_works:
        return
    state.coins.setdefault("town", policy.town_treasury)
    for project in policy.public_works:
        if (project.starts_at > state.minute or project.id in economy.public_work_completed_at):
            continue
        delivered = economy.public_work_progress.setdefault(project.id, {})
        for product, required in project.materials.items():
            remaining = max(0, required - delivered.get(product, 0) - usable_stock(
                world, project.location, product, state.minute))
            if remaining <= 0:
                continue
            recipe = policy.public_crafts[product]
            if recipe.supplier not in world.state.actors:
                continue
            request_key = f"public-work:{project.id}:{product}"
            outstanding = sum(order.remaining for order in economy.orders.values()
                              if order.request_key == request_key
                              and order.status in ACTIVE | {"deferred"})
            need = remaining - outstanding
            if need <= 0:
                continue
            batch = project.batch_sizes.get(product, recipe.output_quantity)
            quantity = min(need, max(batch, recipe.output_quantity))
            deadline = project.due_at or state.minute + 30 * 1440
            source = world.scenario.village.residents[recipe.supplier].work
            price = supplier_unit_price(world, recipe.supplier, product)
            cost = quantity * (price + delivery_fee(world))
            if state.coins.get("town", 0) - commitments(world, "town") < cost:
                continue
            order = VillageSupplierOrder(
                id=f"order-{economy.next_order}", request_key=request_key,
                buyer="town", supplier=recipe.supplier, source=source,
                destination=project.location, product=product, quantity=quantity,
                price=price, delivery_fee=delivery_fee(world), deadline=deadline,
                required_fresh_until=deadline, created_at=state.minute,
                status="accepted_planned", public_work=project.id)
            economy.next_order += 1
            economy.orders[order.id] = order
            stock = usable_stock(world, source, product, state.minute)
            plan, reason = ({}, "") if stock >= quantity else production_plan(world, order)
            if plan or stock >= quantity:
                order.production_plan = plan
                order.status = "accepted_planned" if plan else "ready_to_collect"
                order.reason = None
            else:
                order.status, order.reason = "blocked", reason or "Civic production inputs unavailable"
            village.event(world, "town", "public_order", order.id,
                          f"Funded {quantity} {product} for {project.title} from the town treasury.",
                          project.location)

    for project in policy.public_works:
        progress = economy.public_work_progress.setdefault(project.id, {})
        if (project.id not in economy.public_work_completed_at
                and all(progress.get(product, 0) >= required
                        for product, required in project.materials.items())):
            economy.public_work_completed_at[project.id] = state.minute
            village.announce(world, "town", "public_work_completed", project.id,
                             f"{project.title} is complete after funded materials were delivered and installed.")


def public_work_materials(world: "World") -> list[dict[str, Any]]:
    policy, economy = config(world), _state(world)
    state = world.state.village
    if policy is None or economy is None:
        return []
    rows = []
    for project in policy.public_works:
        progress = economy.public_work_progress.get(project.id, {})
        for product, required in project.materials.items():
            rows.append({"project": project.id, "product": product, "required": required,
                         "installed": progress.get(product, 0),
                         "available": usable_stock(world, project.location, product, state.minute),
                         "complete": project.id in economy.public_work_completed_at})
    return rows


def record_external_payment(world: "World", payer: str, payee: str, amount: int,
                            kind: str = "goods") -> None:
    """Ledger only: visitor trading already transfers its separate real purse."""
    economy = _state(world)
    entry = VillageEconomyPayment(minute=world.state.village.minute, payer=payer, payee=payee,
                                  amount=amount, kind=kind)
    if not ({payer, payee} & set(world.state.village.coins)):
        raise ValueError("An external payment must involve a real village account")
    if economy is not None and amount:
        economy.payments.append(entry)


def meal_affordable(world: "World", payer: str) -> bool:
    price, funder, subsidy = meal_policy(world)
    policy = config(world)
    payee = policy.innkeeper if policy else next(
        rid for rid, resident in world.scenario.village.residents.items() if resident.work == "tavern")
    obligations: dict[str, int] = {}
    if payer != payee:
        obligations[payer] = price
    if funder and subsidy:
        obligations[funder] = obligations.get(funder, 0) + subsidy
    return all(world.state.village.coins.get(account, -1) >= amount for account, amount in obligations.items())


def meal_charge(world: "World", payer: str) -> bool:
    """Check both funded legs before moving any coins; caller consumes food afterward."""
    if not meal_affordable(world, payer):
        return False
    price, funder, subsidy = meal_policy(world)
    policy = config(world)
    payee = policy.innkeeper if policy else next(
        rid for rid, resident in world.scenario.village.residents.items() if resident.work == "tavern")
    if payer != payee:
        record_payment(world, payer, payee, price, "meal")
    if funder and subsidy:
        record_payment(world, funder, payee, subsidy, "subsidy")
    return True


def record_movement(world: "World", location: str, product: str, quantity: int,
                    kind: str, order_id: str | None = None) -> None:
    economy = _state(world)
    if economy is not None and quantity:
        economy.movements.append(VillageEconomyMovement(
            minute=world.state.village.minute, location=location, product=product,
            quantity=quantity, kind=kind, order_id=order_id))


def usable_stock(world: "World", location: str, product: str, use_at: int) -> int:
    state = world.state.village
    if world.scenario.village.expanded_rules:
        return sum(lot.quantity for lot in state.stock_lots.get(location, {}).get(product, [])
                   if lot.expires_at is None or lot.expires_at > max(state.minute, use_at))
    return state.stocks.get(location, {}).get(product, 0)


def commitments(world: "World", buyer: str, excluding: str | None = None) -> int:
    state = _state(world)
    return sum(order.commitment for order in state.orders.values()
               if order.buyer == buyer and order.id != excluding) if state else 0


def protected_quantity(world: "World", location: str, product: str) -> int:
    state = _state(world)
    if config(world) is None or state is None:
        return 0
    transfers = (sum(max(0, item.quantity - item.loaded) for item in state_parent.transfers.values()
                     if item.status == "authorized" and item.source_site == location and item.good == product)
                 if (state_parent := world.state.village.communication) else 0)
    return policy_reserve(world, location, product) + transfers + sum(
        order.loadable for order in state.orders.values()
        if order.status in LOADABLE and order.source == location and order.product == product)


def order_priority(world: "World", order: VillageSupplierOrder) -> tuple[int, int, str]:
    policy = config(world)
    base = world.scenario.village
    buyer_priority = (3 if order.public_work else 0 if policy and order.buyer == policy.innkeeper else
                      2 if order.buyer == base.courier else 1)
    if order.buyer != base.courier and order.buyer in base.residents:
        resident = base.residents[order.buyer]
        if resident.job and order.product in resident.job.inputs:
            buyer_priority = 0
    return buyer_priority, order.deadline, order.id


def policy_reserve(world: "World", location: str, product: str) -> int:
    policy = config(world)
    return policy.reserve_targets.get(location, {}).get(product, 0) if policy else 0


def stock_capacity(world: "World", location: str, product: str) -> int | None:
    policy = config(world)
    return policy.stock_capacities.get(location, {}).get(product) if policy else None


def stock_capacity_available(world: "World", location: str, product: str) -> int | None:
    capacity = stock_capacity(world, location, product)
    if capacity is None:
        return None
    return max(0, capacity - world.state.village.stocks.get(location, {}).get(product, 0))


def _allocated_stock(world: "World", location: str, product: str,
                     excluding: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Allocate physical stock and scheduled output once across accepted orders."""
    state, economy = world.state.village, _state(world)
    if world.scenario.village.expanded_rules:
        buckets = [{"quantity": lot.quantity, "available_at": state.minute,
                    "expires_at": lot.expires_at, "confirmed": False}
                   for lot in state.stock_lots.get(location, {}).get(product, [])]
    else:
        buckets = [{"quantity": state.stocks.get(location, {}).get(product, 0),
                    "available_at": state.minute, "expires_at": None, "confirmed": False}]
    transfers = (sum(max(0, item.quantity - item.loaded) for item in state.communication.transfers.values()
                     if item.status == "authorized" and item.source_site == location and item.good == product)
                 if state.communication else 0)
    reserve = policy_reserve(world, location, product) + transfers
    for bucket in sorted(buckets, key=lambda item: (
            item["expires_at"] if item["expires_at"] is not None else float("inf")), reverse=True):
        held = min(reserve, bucket["quantity"])
        bucket["quantity"] -= held
        reserve -= held
    from npc_sim import village_research
    shelf = village_research.shelf_life(world, product)
    scheduled = [{"quantity": person.life.work.outputs[product],
                  "available_at": person.life.work.finishes_at,
                  "expires_at": person.life.work.finishes_at + shelf if shelf else None,
                  "confirmed": False}
                 for person in state.residents.values()
                 if person.life and person.life.work
                 and person.life.work.location == location and product in person.life.work.outputs]
    if economy:
        excluded = economy.orders.get(excluding) if excluding else None
        orders = (order for order in economy.orders.values()
                  if order.status in LOADABLE and order.id != excluding
                  and order.source == location and order.product == product
                  and (excluded is None or order_priority(world, order) < order_priority(world, excluded)))
        for order in sorted(orders, key=lambda item: order_priority(world, item)):
            cutoff = max(state.minute, order.required_fresh_until)
            physical, _ = _allocate(buckets, order.loadable, cutoff)
            from npc_sim import village_services
            capacity = village_services.foot_capacity(world, order.supplier)
            route = village.route(world, location, order.destination)
            approach = village.route(world, village.resident_location(world, order.supplier), location)
            trips = ceil(order.loadable / capacity) if capacity else 0
            transport = (len(approach) * 5 + trips * (len(route) * 5 + 10)
                         + (trips - 1) * len(route) * 5) if route is not None and approach is not None else 0
            eligible = [bucket for bucket in scheduled
                        if bucket["available_at"] <= order.deadline - transport
                        and (bucket["expires_at"] is None or bucket["expires_at"] > cutoff)]
            _allocate(eligible, order.loadable - physical, cutoff)
    return buckets, scheduled


def available_for_order(world: "World", location: str, product: str, use_at: int,
                        *, excluding: str | None = None) -> int:
    buckets, _ = _allocated_stock(world, location, product, excluding)
    return sum(bucket["quantity"] for bucket in buckets
               if bucket["available_at"] <= use_at
               and (bucket["expires_at"] is None or bucket["expires_at"] > use_at))


def _production_input_ready_at(world: "World", location: str, product: str, required: int,
                               available_by: int, fresh_through: int, reserved: int = 0,
                               *, excluding: str | None = None
                               ) -> tuple[int | None, int, int]:
    """Return arrival time and available input after higher-priority reservations."""
    state, economy = world.state.village, _state(world)
    buckets, _ = _allocated_stock(world, location, product, excluding=excluding)
    if economy:
        buckets.extend({
            "quantity": incoming.remaining,
            "available_at": max(state.minute, incoming.deadline),
            "expires_at": incoming.required_fresh_until + 1,
            "confirmed": True,
        } for incoming in economy.orders.values()
            if incoming.status in COMMITTED and incoming.destination == location
            and incoming.product == product and incoming.remaining
            and incoming.id != excluding)
    needed = required + reserved
    allocated = 0
    ready_at = state.minute
    for bucket in sorted(buckets, key=lambda item: (
            item["available_at"],
            item["expires_at"] if item["expires_at"] is not None else float("inf"))):
        if (bucket["available_at"] > available_by
                or bucket["expires_at"] is not None and bucket["expires_at"] <= fresh_through):
            continue
        amount = min(needed - allocated, bucket["quantity"])
        allocated += amount
        if amount:
            ready_at = max(ready_at, bucket["available_at"])
        if allocated >= needed:
            break
    available = max(0, allocated - reserved)
    return (ready_at if allocated >= needed else None, available, max(0, required - available))


def order_feasibility(world: "World", order: VillageSupplierOrder) -> tuple[bool, str]:
    """Only on-hand surplus and already committed production can back a firm order."""
    state = world.state.village
    from npc_sim import village_services
    capacity = village_services.foot_capacity(world, order.supplier)
    source = order.source
    route = village.route(world, source, order.destination)
    approach = village.route(world, village.resident_location(world, order.supplier), source)
    if capacity < 1 or route is None or approach is None:
        return False, "No real carrying capacity or physical delivery route is available."
    trips = 1
    transport = len(approach) * 5 + len(route) * 5 + 10
    if state.minute + transport > order.deadline:
        return False, "Deadline leaves insufficient time to load, travel and unload."
    buckets, scheduled = _allocated_stock(world, source, order.product, excluding=order.id)
    cutoff = max(state.minute, order.required_fresh_until)
    available = sum(bucket["quantity"] for bucket in buckets
                    if bucket["expires_at"] is None or bucket["expires_at"] > cutoff)
    completion_limit = order.deadline - transport
    production = sum(bucket["quantity"] for bucket in scheduled
                     if bucket["available_at"] <= completion_limit
                     and (bucket["expires_at"] is None or bucket["expires_at"] > cutoff))
    if available + production >= order.loadable:
        return True, ""
    return False, (f"Only {available} uncommitted fresh {order.product} available now; "
                   f"at most {production} scheduled production units by the deadline; "
                   f"{order.loadable} requested. Protect the reserve or offer a smaller quantity "
                   "after real production is scheduled.")


def production_plan(world: "World", order: VillageSupplierOrder) -> tuple[dict[str, int], str]:
    """Return reserved input quantities and capacity only when a real slot can meet the due time."""
    base, state = village.context(world)
    resident = base.residents[order.supplier]
    from npc_sim import village_life, village_research, village_services
    capacity = village_services.foot_capacity(world, order.supplier)
    approach = village.route(world, village.resident_location(world, order.supplier), order.source)
    delivery = village.route(world, order.source, order.destination)
    if capacity < 1 or approach is None or delivery is None:
        return {}, "No real carrying capacity or delivery route"
    transport = len(approach) * 5 + len(delivery) * 5 + 10
    stock = available_for_order(world, order.source, order.product, order.required_fresh_until,
                                excluding=order.id)
    missing = max(0, order.loadable - stock)
    if missing:
        reserve_deficit = max(0, policy_reserve(world, order.source, order.product)
                              - usable_stock(world, order.source, order.product, state.minute))
        missing += reserve_deficit
    if not missing:
        return {}, ""
    shelf = village_research.shelf_life(world, order.product)
    deadline = order.deadline - transport
    latest_start = deadline
    earliest = max(state.minute, state.residents[order.supplier].next_work)
    if shelf:
        earliest = max(earliest, order.required_fresh_until - shelf + 1)
    production_day = state.minute // 1440
    if order.deadline - transport >= (production_day + 1) * 1440 + resident.wake_minute:
        production_day += 1
    closing = production_day * 1440 + min(
        village_life.production_closing_minute(world, order.supplier), resident.bed_minute)
    pending = [other for other in state.economy.orders.values() if other.id != order.id
               and other.status in COMMITTED and other.supplier == order.supplier
               and other.production_plan and other.loadable]
    discovery = village_research.discoveries(world).get(order.product)
    if (discovery and discovery.proposal.kind in {"food", "crop"}
            and state.research.config.enabled and order.supplier == discovery.owner
            and order.source == discovery.location):
        supplier = state.residents[order.supplier]
        if (order.supplier not in world.state.actors or supplier.life is None
                or discovery.proposal.skill not in resident.skills or village_research._tools(world, discovery)):
            return {}, "The verified recipe needs its skilled supplier and usable equipment"
        start = max(state.minute + 5, supplier.available_at, supplier.busy_until,
                    supplier.life.work.finishes_at if supplier.life.work else 0,
                    production_day * 1440 + resident.wake_minute,
                    max((other.production_plan.get("finish", 0) for other in pending), default=0),
                    village_research.blocked_until(world, order.supplier) or 0)
        duration = discovery.proposal.duration * village_life.cooldown_factor(world, order.supplier)
        home = village.route(world, order.source, resident.home)
        if home is None:
            return {}, "No route home after recipe production"
        latest = min(latest_start, closing,
                     production_day * 1440 + resident.bed_minute - 5 * (len(home) + 1))
        finish = start + missing * duration
        if shelf and start + duration + shelf <= order.required_fresh_until:
            finish = order.required_fresh_until - shelf + 1 + (missing - 1) * duration
        if home is None or finish > min(latest_start, closing,
                                        production_day * 1440 + resident.bed_minute - 5 * (len(home) + 1)):
            return {}, "No free recipe production slot before delivery and closing time"
        inputs = {}
        for product, amount in discovery.proposal.inputs.items():
            required = missing * amount
            reserved = sum(other.production_plan.get(f"input:{product}", 0) for other in pending
                           if other.source == order.source)
            ready_at, available, _ = _production_input_ready_at(
                world, order.source, product, required,
                max(state.minute, latest - missing * duration), finish, reserved,
                excluding=order.id)
            if available < required:
                return {}, f"Insufficient uncommitted {product} inputs above reserves"
            inputs[f"input:{product}"] = required
            start = max(start, ready_at or finish)
        finish = start + missing * duration
        if finish > min(latest_start, closing,
                        production_day * 1440 + resident.bed_minute - 5 * (len(home) + 1)):
            return {}, "No free recipe production slot before delivery and closing time"
        return {"finish": finish, "output": missing, **inputs}, ""
    policy = config(world)
    public_craft = policy.public_crafts.get(order.product) if policy else None
    job = resident.job
    if public_craft and public_craft.supplier == order.supplier and order.public_work:
        batches = ceil(missing / public_craft.output_quantity)
        start = max(earliest, max((other.production_plan.get("finish", 0) for other in pending), default=0))
        finish = start + batches * public_craft.minutes * village_life.cooldown_factor(world, order.supplier)
        if finish > min(latest_start, closing):
            return {}, "No low-priority civic production slot before delivery and closing time"
        latest = min(latest_start, closing) - batches * public_craft.minutes
        inputs = {}
        for product, amount in public_craft.inputs.items():
            required = batches * amount
            reserved = sum(other.production_plan.get(f"input:{product}", 0) for other in pending
                           if other.source == order.source)
            ready_at, available, _ = _production_input_ready_at(
                world, order.source, product, required, latest, finish, reserved,
                excluding=order.id)
            if available < required:
                return {}, f"Insufficient uncommitted {product} inputs above reserves"
            inputs[f"input:{product}"] = required
            start = max(start, ready_at or finish)
        finish = start + batches * public_craft.minutes * village_life.cooldown_factor(world, order.supplier)
        if finish > min(latest_start, closing):
            return {}, "No low-priority civic production slot before delivery and closing time"
        return {"finish": finish, "output": missing, "public_craft": 1, **inputs}, ""
    from npc_sim import village_firewood
    fuel_world = None
    if (order.product == "firewood" and village_firewood.enabled(world)
            and order.supplier == state.firewood.config.supplier and order.source == resident.work):
        supplier_actor = world.state.actors.get(order.supplier)
        if supplier_actor is None:
            return {}, "Fuel supplier is unavailable"
        fuel_world = world.bind(order.supplier, supplier_actor.session_id)
        job = village_firewood.production_job(fuel_world)
        if job is None:
            return {}, "Fuel production site is unavailable"
    if job and order.product in job.outputs and order.source == resident.work:
        if job.equipment:
            equipment = world.state.entities.get(job.equipment)
            if equipment is None or equipment.broken or equipment.hidden:
                return {}, "Production equipment is unavailable"
            if (equipment.location != job.location
                    and job.equipment not in world.state.actors[order.supplier].inventory):
                return {}, "Production equipment cannot be reached at the workplace"
            if state.equipment is not None:
                from npc_sim import village_equipment
                if village_equipment.equipment_reserved(world, job.equipment):
                    return {}, "Production equipment is reserved for an active upgrade"
        if fuel_world is not None and village_firewood.production_potential(fuel_world, deadline) < missing:
            return {}, "Insufficient timed felling and splitting capacity before delivery"
        duration, batch_size = job.duration, job.batch_size
        if state.equipment is not None:
            from npc_sim import village_equipment
            duration, batch_size = village_equipment.production_profile(
                world, job.equipment, duration, batch_size)
        upgraded_capacity = batch_size if batch_size > job.batch_size else job.batch_size
        batches = ceil(missing / (job.outputs[order.product] * upgraded_capacity))
        interval = max(5, job.interval * duration // job.duration, duration) * village_life.cooldown_factor(world, order.supplier)
        earliest = max(earliest, max((other.production_plan.get("finish", 0) for other in pending), default=0))
        if production_day > state.minute // 1440:
            earliest = max(earliest, production_day * 1440 + resident.wake_minute)
        finish = earliest + batches * interval
        if finish > min(latest_start, closing):
            return {}, "No free production slot before the deadline and closing time"
        latest = min(latest_start, closing) - batches * interval
        inputs = {}
        gather_needed = 0
        for product, amount in job.inputs.items():
            required = ceil(missing / job.outputs[order.product]) * amount
            reserved = sum(other.production_plan.get(f"input:{product}", 0) for other in pending
                           if other.source == order.source)
            ready_at, available_input, missing_input = _production_input_ready_at(
                world, order.source, product, required, latest, finish, reserved,
                excluding=order.id)
            if missing_input and product == "logs" and order.product == "firewood":
                gathering = resident.job.interval * village_life.cooldown_factor(world, order.supplier)
                needed_logs = missing_input
                gather_needed += needed_logs
                extra_time = ceil(needed_logs / 2) * gathering
                finish += extra_time
                if finish > min(latest_start, closing):
                    return {}, "Insufficient time to fell logs and split fuel before delivery"
            elif missing_input:
                return {}, f"Insufficient uncommitted {product} inputs above reserves"
            inputs[f"input:{product}"] = required
            if ready_at is not None:
                earliest = max(earliest, ready_at)
        planned_finish = earliest + batches * interval
        if gather_needed:
            planned_finish += (ceil(gather_needed / 2) * resident.job.interval
                               * village_life.cooldown_factor(world, order.supplier))
        if planned_finish > min(latest_start, closing):
            return {}, "No free production slot before the deadline and closing time"
        return {"finish": planned_finish, "output": missing,
                "gather:logs": gather_needed, **inputs}, ""
    livestock = state.livestock
    if (livestock and livestock.config.enabled and order.supplier == livestock.config.keeper
            and order.source == "farm" and order.product in {"milk", "eggs"}):
        from npc_sim import village_livestock
        care = livestock.cow if order.product == "milk" else livestock.hens
        operation = "milk" if order.product == "milk" else "eggs"
        tool_id = village_livestock.PAIL if operation == "milk" else village_livestock.BASKET
        tool = world.state.entities.get(tool_id)
        day = state.minute // 1440
        if operation == "eggs" and order.deadline // 1440 > day and (care.eggs or earliest > day * 1440 + 1080):
            day += 1
            earliest = max(earliest, day * 1440 + resident.wake_minute)
            closing = day * 1440 + min(
                village_life.production_closing_minute(world, order.supplier), resident.bed_minute)
        supplier = order.supplier
        inventory = world.state.actors[supplier].inventory
        if (not village_livestock._animals(world, operation)
                or tool is None or tool.hidden or tool.broken
                or (tool.location != "farm" and tool_id not in inventory)):
            return {}, "Real animals and usable collection equipment are required"
        care_today = care.day == day
        cared = care_today and care.fed and care.watered and care.cleaned
        factor = village_life.cooldown_factor(world, supplier)
        care_finish = max(earliest, day * 1440 + resident.wake_minute) + len(approach) * 5
        if not cared:
            from npc_sim import village_depot, village_recycling
            feed_site = village_depot.FEED_STORE if village_depot.feed_store_enabled(world) else "farm"
            resource, amount = ("hay", 1) if operation == "milk" else ("grain", village_recycling.hen_ration(world)[0])
            if not (care_today and care.fed) and (usable_stock(world, feed_site, resource, care_finish) - amount
                                                  < protected_quantity(world, feed_site, resource)):
                return {}, f"{operation} care needs real unreserved {resource} feed"
            bucket = world.state.entities.get(village_livestock.BUCKET)
            if (bucket is None or bucket.hidden or bucket.broken
                    or bucket.location != "farm" and village_livestock.BUCKET not in inventory):
                return {}, f"{operation} care needs the real livestock bucket"
            if not (care_today and care.watered) and livestock.water < 1:
                well = world.state.entities.get(base.well_site)
                water_route = village.route(world, "farm", base.well_site)
                if not state.well_dug or well is None or well.hidden or well.broken or water_route is None:
                    return {}, f"{operation} care needs a usable well and a real route from the farm"
                if village_livestock.BUCKET not in inventory:
                    care_finish += 5
                care_finish += len(water_route) * 10 + 5 * factor
            housing = "cow-stall" if operation == "milk" else "hen-coop"
            for key in (village_livestock.BRUSH, housing):
                entity = world.state.entities.get(key)
                if entity is None or entity.hidden or entity.broken or entity.location != "farm" and key not in inventory:
                    return {}, f"{operation} care needs real usable cleaning equipment at the farm"
            if not (care_today and care.cleaned):
                care_finish += max(5, (15 if operation == "milk" else 10) * factor
                                   - (care.progress if care_today else 0))
        reserved_output = sum(other.production_plan.get("output", 0) for other in pending
                              if other.product == order.product
                              and other.production_plan.get("finish", 0) // 1440 == day)
        if missing + reserved_output > (6 if operation == "milk" else livestock.config.hens):
            return {}, "Animal collection capacity is insufficient"
        if operation == "eggs" and any(other.product == "eggs"
                                      and other.production_plan.get("finish", 0) // 1440 == day
                                      for other in pending):
            return {}, "Egg collection is already reserved for that day"
        duration = (15 if operation == "milk" else 10) * village_life.cooldown_factor(world, order.supplier)
        for session, start, end in (("morning", day * 1440 + 480, day * 1440 + 780),
                                    ("afternoon", day * 1440 + 780, day * 1440 + 1080)):
            at = max(earliest, care_finish, start)
            previous = next((chunk for chunk in reversed(livestock.chunks) if chunk.operation == "milk"
                             and chunk.start // 1440 == day), None)
            if previous and operation == "milk":
                at = max(at, previous.start + 240)
            if ((operation == "milk" and care_today and session in care.milk_sessions)
                    or (operation == "eggs" and care_today and care.eggs)
                    or any(other.product == order.product
                           and other.production_plan.get("session") == (1 if session == "morning" else 2)
                           and other.production_plan.get("finish", 0) // 1440 == day for other in pending)):
                continue
            if at + duration <= min(end, latest_start, closing):
                return {"finish": at + duration, "output": missing,
                        "session": 1 if session == "morning" else 2,
                        "requires_care": int(not cared)}, ""
        return {}, "No free animal collection session before the deadline"
    return {}, "Supplier has no feasible production recipe for this product"


def loadable_for_order(world: "World", order: VillageSupplierOrder) -> int:
    if order.status not in LOADABLE or world.state.village.minute > order.deadline:
        return 0
    return min(order.loadable, available_for_order(
        world, order.source, order.product, order.required_fresh_until, excluding=order.id))


def load_blocker(world: "World", source: str, destination: str,
                 goods: dict[str, int], *, mode: str = "foot") -> str | None:
    """Check real loadable allocations before either foot or wagon loading."""
    economy, policy = _state(world), config(world)
    if not economy or not policy:
        return None
    from npc_sim import village_logistics
    logistics = village_logistics.enabled(world)
    for product, amount in goods.items():
        remaining = amount
        for order in sorted(economy.orders.values(), key=lambda item: order_priority(world, item)):
            if (order.status not in LOADABLE or order.source != source or order.destination != destination
                    or order.product != product or order.loadable <= 0):
                continue
            from npc_sim import village_communication
            if not village_communication.can_use_order(world, order):
                continue
            quantity = min(remaining, village_logistics.pickup_available(world, order, world.actor_id, mode)
                           if logistics else order.loadable)
            if quantity > loadable_for_order(world, order):
                return ("RAW_MATERIAL_RESERVE: promised stock is not fresh and available "
                        "above reserves and other accepted orders; nothing was loaded.")
            remaining -= quantity
            if not remaining:
                break
    return None


def _food_policy(world: "World") -> bool:
    from npc_sim import village_extensions
    return bool(config(world) and village_extensions.policy(world).purposeful_downtime)


def meal_readiness(world: "World") -> list[dict[str, Any]]:
    """Forecast service from the inn's physical stock, without creating portions."""
    policy = config(world)
    if policy is None:
        return []
    from npc_sim import village_firewood, village_life
    base, state = village.context(world)
    inn = base.residents[policy.innkeeper].work
    forecasts = []
    supply = {item["service"]: item for item in meal_supply_forecast(world)}
    spent: dict[str, int] = {}
    for plan in meal_requirements(world):
        due = plan["due"]
        ready_by = due - policy.cooking_lead_minutes
        outstanding = max(0, plan["remaining_portions"] - plan["covered_portions"])
        fuel_needed = sum(ceil(portions / policy.recipes[name].portions)
                          for name, portions in plan["unmet_recipe_portions"].items()) if village_firewood.enabled(world) else 0
        fuel_on_hand = max(0, usable_stock(world, inn, "firewood", due) - spent.get("firewood", 0)) if fuel_needed else 0
        projected = 0
        missing_inputs: set[str] = set()
        for name, portions in plan["unmet_recipe_portions"].items():
            recipe = policy.recipes[name]
            possible = min((max(0, (village_life.supper_bread_available(world, due)
                                    if product == "bread" and plan["id"].endswith(":supper")
                                    else usable_stock(world, inn, product, due)) - spent.get(product, 0)) // quantity
                            for product, quantity in recipe.inputs.items()), default=0)
            if possible < ceil(portions / recipe.portions):
                missing_inputs.update(product for product, quantity in recipe.inputs.items()
                                      if max(0, (village_life.supper_bread_available(world, due)
                                                 if product == "bread" and plan["id"].endswith(":supper")
                                                 else usable_stock(world, inn, product, due))
                                             - spent.get(product, 0)) // quantity < ceil(portions / recipe.portions))
            if fuel_needed:
                possible = min(possible, max(0, usable_stock(world, inn, "firewood", due)
                                          - spent.get("firewood", 0)))
            batches = min(ceil(portions / recipe.portions), possible)
            for product, quantity in recipe.inputs.items():
                spent[product] = spent.get(product, 0) + batches * quantity
            if fuel_needed:
                spent["firewood"] = spent.get("firewood", 0) + batches
            projected += batches * recipe.portions
        incoming = {product: details["confirmed_incoming"] for product, details in
                    supply[plan["id"]]["inputs"].items() if details["confirmed_incoming"]}
        requests = {product: details["unconfirmed"] for product, details in
                    supply[plan["id"]]["inputs"].items() if details["unconfirmed"]}
        order_window_closed = any(details["blocker"] == "ORDER_WINDOW_CLOSED" for details in
                                  supply[plan["id"]]["inputs"].values())
        blocker = ("COOKING_WINDOW_CLOSED" if outstanding and state.minute > due else
                   "FUEL_MISSING" if outstanding and fuel_on_hand < fuel_needed else
                   "ORDER_WINDOW_CLOSED" if outstanding and missing_inputs and order_window_closed else
                   "INGREDIENTS_MISSING" if outstanding and missing_inputs else
                   "COOKING_REQUIRED" if outstanding and projected else None)
        forecasts.append({"service": plan["id"], "due": due,
                          "ready_by": ready_by,
                          "planned_portions": plan["remaining_portions"],
                          "prepared_portions": plan["covered_portions"],
                          "cookable_portions": min(outstanding, projected),
                          "projected_unserved": max(0, outstanding - projected),
                          "fuel_needed": fuel_needed, "fuel_on_hand": fuel_on_hand,
                          "confirmed_incoming": incoming, "unconfirmed_requests": requests,
                          "blocker": blocker,
                          "missing_inputs": sorted(missing_inputs),
                          "reason_code": ("ingredients_missing" if missing_inputs else
                                          "fuel_missing" if fuel_on_hand < fuel_needed else
                                          "ingredients_missing" if projected < outstanding else None)})
    return forecasts


def meal_delivery_forecast(world: "World") -> list[dict[str, Any]]:
    """Describe real, funded bakery stock and the remaining physical supper route."""
    if not _food_policy(world):
        return []
    from npc_sim import village_services
    base, state = village.context(world)
    policy = config(world)
    inn = base.residents[policy.innkeeper].work
    forecasts = []
    for plan in meal_requirements(world):
        shortage = max(0, plan["remaining_portions"] - plan["covered_portions"])
        bread = max(0, plan["inputs"].get("bread", 0)
                    - usable_stock(world, inn, "bread", plan["due"]))
        deadline = _meal_delivery_deadline(world, plan, "bread")
        if not shortage or not bread:
            forecasts.append({"service": plan["id"], "due": plan["due"], "shortfall": shortage,
                              "bread_needed": bread, "delivery_deadline": deadline,
                              "delivery": None,
                              "blocker": None if not shortage else "No bread delivery needed; check other recipes and cooking capacity."})
            continue
        candidates = []
        for supplier_id, supplier in base.residents.items():
            if supplier.work == inn or not supplier.job or "bread" not in supplier.job.outputs:
                continue
            source = supplier.work
            route = village.route(world, source, inn)
            if route is None:
                continue
            for carrier_id in base.residents:
                capacity = village_services.foot_capacity(world, carrier_id)
                approach = village.route(world, village.resident_location(world, carrier_id), source)
                if capacity < 1 or approach is None:
                    continue
                available = available_for_order(world, source, "bread", plan["due"])
                available = min(available, usable_stock(world, source, "bread", plan["due"]))
                quantity = min(bread, available)
                if not quantity:
                    continue
                trips = ceil(quantity / capacity)
                finish = (state.minute + 5 * len(approach) + trips * (5 * len(route) + 10)
                          + (trips - 1) * 5 * len(route))
                cost = quantity * (unit_price(world, "bread") + delivery_fee(world))
                if finish <= deadline and state.coins.get(policy.innkeeper, 0) - commitments(world, policy.innkeeper) >= cost:
                    candidates.append((finish, source, carrier_id, quantity, cost))
        candidates.sort(key=lambda item: (-item[3], item[0], item[2]))
        best = candidates[0] if candidates else None
        forecasts.append({"service": plan["id"], "due": plan["due"], "shortfall": shortage,
                          "bread_needed": bread, "delivery_deadline": deadline,
                          "delivery": ({"source": best[1], "destination": inn, "carrier": best[2],
                                        "quantity": best[3], "arrival": best[0], "cost_upper_bound": best[4],
                                        "requires_order": policy.require_orders} if best else None),
                          "blocker": (None if not shortage or best else
                                      "No fresh, affordable bakery bread with a carrier and route before cooking cutoff.")})
    return forecasts


def meal_delivery_actions(world: "World") -> list[dict[str, Any]]:
    """Offer only actions supported by the actor's own order knowledge and location."""
    from npc_sim import village_logistics
    if not _food_policy(world) or village_logistics.enabled(world):
        return []
    from npc_sim import village_communication, village_services
    base, state = village.context(world)
    policy = config(world)
    rid, location = world.actor_id, world.actor.location_id
    from npc_sim import village_wagon
    if (rid == base.courier and state.wagon and not state.wagon.automatic
            and village_wagon.readiness(world)["ready"]):
        return []
    inn = base.residents[policy.innkeeper].work
    plans = meal_requirements(world)
    deadlines = [_meal_delivery_deadline(world, plan, "bread") for plan in plans
                 if _meal_delivery_deadline(world, plan, "bread") >= state.minute]
    if not deadlines:
        return []
    cutoff = min(deadlines)
    steps = []
    cargo = state.residents[rid].shipments
    for shipment in cargo:
        order = state.economy.orders.get(shipment.order_id) if shipment.order_id else None
        if (order is None or order.product != "bread" or order.destination != inn
                or order.status not in LOADABLE or not village_communication.can_use_order(world, order)):
            continue
        route = village.route(world, location, inn, known_routes=state.residents[rid].known_routes)
        if route is not None and state.minute + 5 * len(route) + 5 <= min(cutoff, order.deadline):
            steps.append({"order_id": order.id, "quantity": shipment.quantity,
                          "action": "village_unload_goods" if location == inn else "go",
                          "args": {} if location == inn else {"target": route[0]},
                          "destination": inn})
    if cargo:
        return steps
    for order in _personal_orders(world):
        current = state.economy.orders.get(order.id)
        if (order.status not in LOADABLE or current is None or current.status not in LOADABLE
                or current.loadable <= 0 or order.product != "bread" or order.destination != inn
                or order.deadline < state.minute
                or not village_communication.can_use_order(world, order)):
            continue
        route = village.route(world, location, order.source, known_routes=state.residents[rid].known_routes)
        delivery = village.route(world, order.source, inn, known_routes=state.residents[rid].known_routes)
        capacity = village_services.foot_capacity(world, rid)
        quantity = min(capacity, current.loadable, loadable_for_order(world, current))
        if route is None or delivery is None or not quantity:
            continue
        if (state.minute + 5 * (len(route) + len(delivery)) + 10 > min(cutoff, current.deadline)
                or state.coins.get(current.buyer, 0) < commitments(world, current.buyer)):
            continue
        if location != current.source:
            steps.append({"order_id": current.id, "quantity": quantity, "action": "go",
                          "args": {"target": route[0]}, "destination": current.source})
        else:
            steps.append({"order_id": current.id, "quantity": quantity, "action": "village_load_goods",
                          "args": {"goods": {"bread": quantity}, "destination": inn}, "destination": inn})
    return steps


def _incoming(world: "World", destination: str, product: str, use_at: int,
              include_proposed: bool = False) -> int:
    state = _state(world)
    if state is None:
        return 0
    statuses = ACTIVE if include_proposed else {"accepted"}
    return sum(order.remaining for order in state.orders.values()
               if order.status in statuses and order.destination == destination
               and order.product == product and order.deadline <= use_at
               and order.required_fresh_until >= use_at)


def _wip(world: "World", location: str, product: str, use_at: int) -> int:
    from npc_sim import village_research
    shelf = village_research.shelf_life(world, product)
    return sum(person.life.work.outputs.get(product, 0)
               for person in world.state.village.residents.values()
               if person.life and person.life.work and person.life.work.location == location
               and person.life.work.finishes_at <= use_at
               and (shelf is None or person.life.work.finishes_at + shelf > use_at))


def _supplier(world: "World", product: str, destination: str) -> str | None:
    from npc_sim import village_firewood
    if product == "firewood" and village_firewood.enabled(world):
        return world.state.village.firewood.config.supplier
    from npc_sim import village_livestock
    if world.state.village.livestock and product in {"milk", "eggs", "compost"}:
        return world.state.village.livestock.config.keeper
    if world.state.village.livestock and product in {"plant-scraps", "compost-material"}:
        from npc_sim import village_recycling
        return village_recycling.supplier(world, product)
    from npc_sim import village_research
    discovery = village_research.discoveries(world).get(product)
    if discovery:
        return discovery.owner
    policy = config(world)
    base, _ = village.context(world)
    if policy and product in policy.suppliers:
        return policy.suppliers[product]
    route = next((route for route in base.deliveries
                  if route.destination == destination and route.resource == product), None)
    if route:
        return route.seller
    candidates = [rid for rid, person in base.residents.items()
                  if person.work != destination and person.job and product in person.job.outputs]
    return candidates[0] if len(candidates) == 1 else None


def valid_suppliers(world: "World", product: str) -> set[str]:
    base, _ = village.context(world)
    suppliers = {
        rid for rid, resident in base.residents.items()
        if resident.job and product in resident.job.outputs
    }
    suppliers.update(route.seller for route in base.deliveries if route.resource == product)
    policy = config(world)
    if policy and policy.suppliers.get(product):
        suppliers.add(policy.suppliers[product])
        suppliers.update(policy.supplier_alternatives.get(product, []))
    from npc_sim import village_firewood, village_livestock, village_research
    if product == "firewood" and village_firewood.enabled(world):
        suppliers.add(world.state.village.firewood.config.supplier)
    if (world.state.village.livestock and product in {"milk", "eggs", "compost",
                                                    "plant-scraps", "compost-material"}):
        suppliers.add(world.state.village.livestock.config.keeper)
    if discovery := village_research.discoveries(world).get(product):
        suppliers.add(discovery.owner)
    return suppliers


def _supply_buckets(world: "World", location: str, product: str,
                    include_orders: bool = False, *, personal: bool = False) -> list[dict[str, Any]]:
    state = world.state.village
    buckets = [{"quantity": lot.quantity, "available_at": state.minute,
                "expires_at": lot.expires_at, "confirmed": False}
               for lot in state.stock_lots.get(location, {}).get(product, [])]
    from npc_sim import village_research
    shelf = village_research.shelf_life(world, product)
    for person in state.residents.values():
        work = person.life.work if person.life else None
        if work and work.location == location and product in work.outputs:
            buckets.append({"quantity": work.outputs[product], "available_at": work.finishes_at,
                            "expires_at": work.finishes_at + shelf if shelf else None, "confirmed": False})
    economy = _state(world)
    if include_orders and economy:
        for order in _personal_orders(world) if personal else economy.orders.values():
            if order.status in ACTIVE and order.destination == location and order.product == product:
                buckets.append({"quantity": order.remaining, "available_at": order.deadline,
                                "expires_at": order.required_fresh_until + 1,
                                "confirmed": order.status in LOADABLE})
    return buckets


def _allocate(buckets: list[dict[str, Any]], quantity: int, use_at: int) -> tuple[int, int]:
    taken, confirmed = 0, 0
    for bucket in sorted(buckets, key=lambda bucket: (
            bucket["expires_at"] if bucket["expires_at"] is not None else float("inf"))):
        if bucket["available_at"] > use_at or (
                bucket["expires_at"] is not None and bucket["expires_at"] <= use_at):
            continue
        amount = min(quantity - taken, bucket["quantity"])
        bucket["quantity"] -= amount
        taken += amount
        if bucket["confirmed"]:
            confirmed += amount
        if taken == quantity:
            break
    return taken, confirmed


def _service_preparation_at(world: "World", plan: dict[str, Any]) -> int:
    if plan["id"].endswith(":breakfast"):
        base = world.scenario.village
        return plan["due"] // 1440 * 1440 + min(
            resident.wake_minute + base.breakfast_delay for resident in base.residents.values())
    return plan["due"]


def _meal_delivery_deadline(world: "World", plan: dict[str, Any], product: str) -> int:
    policy = config(world)
    day = plan["due"] // 1440
    if plan["id"].endswith(":breakfast"):
        deadline = (day - 1) * 1440 + 1080
    else:
        deadline = _service_preparation_at(world, plan) - policy.cooking_lead_minutes
    return deadline


def meal_requirements(world: "World") -> list[dict[str, Any]]:
    policy = config(world)
    if policy is None:
        return []
    state, base = world.state.village, world.scenario.village
    location = base.residents[policy.innkeeper].work
    day = state.minute // 1440
    result = []
    # Allocate existing portions once, chronologically, rather than covering both
    # breakfast and supper with the same physical meals.
    meals = _supply_buckets(world, location, "meals")
    # Open tomorrow's ordering window while suppliers can still prepare and
    # communicate; never treat yesterday's fulfilled order as tomorrow's stock.
    minute = state.minute % 1440
    days = (day, day + 1) if minute >= 600 else (day,)
    for service_day in days:
        for plan in sorted(policy.meal_plans, key=lambda plan: plan.use_minute):
            if service_day > day and minute < 600:
                continue
            due = service_day * 1440 + plan.use_minute
            if due < state.minute:
                continue
            meal_kind = "breakfast" if plan.id == "breakfast" else "daily"
            eaten = sum(1 for person in state.residents.values() if person.life
                        for meal in person.life.meals.values()
                        if meal.kind == meal_kind and meal.due // 1440 == service_day and meal.status == "eaten")
            resident_target = plan.resident_portions
            remaining_portions = max(0, resident_target - eaten) + plan.visitor_portions
            covered, _ = _allocate(meals, remaining_portions, due)
            inputs: dict[str, int] = {}
            unmet_recipes: dict[str, int] = {}
            remaining_covered = covered + eaten
            portions_by_recipe = daily_recipe_portions(world, plan, service_day)
            for name, portions in portions_by_recipe.items():
                recipe = policy.recipes[name]
                reused = min(portions, remaining_covered)
                remaining_covered -= reused
                unmet_recipes[name] = portions - reused
                batches = ceil((portions - reused) / recipe.portions)
                for product, amount in recipe.inputs.items():
                    inputs[product] = inputs.get(product, 0) + batches * amount
            if plan.bread_service:
                inputs["bread"] = inputs.get("bread", 0) + max(0, plan.bread_service - eaten)
            if plan.tea_portions:
                inputs["tea"] = inputs.get("tea", 0) + max(0, plan.tea_portions - eaten)
            for product, quantity in plan.additional_inputs.items():
                inputs[product] = inputs.get(product, 0) + max(0, quantity - eaten)
            if base.snapshot is None:
                inputs = {product: amount + policy.stock_buffer.get(product, 0)
                          for product, amount in inputs.items()
                          if amount or policy.stock_buffer.get(product, 0)}
            result.append({"id": f"{service_day}:{plan.id}", "due": due, "portions": plan.portions,
                           "eaten_portions": eaten, "remaining_portions": remaining_portions,
                           "covered_portions": covered, "inputs": inputs,
                           "unmet_recipe_portions": unmet_recipes,
                           "recipe_portions": portions_by_recipe})
    return result


def meal_supply_forecast(world: "World", *, personal: bool = False) -> list[dict[str, Any]]:
    """Separate physical inputs, firm incoming orders and unconfirmed requests."""
    policy = config(world)
    if policy is None:
        return []
    base, state = village.context(world)
    inn = base.residents[policy.innkeeper].work
    stock: dict[str, list[dict[str, Any]]] = {}
    local: dict[str, list[dict[str, Any]]] = {}
    firm: dict[str, list[dict[str, Any]]] = {}
    proposed: dict[str, list[dict[str, Any]]] = {}
    result = []
    orders = ([order for order in _personal_orders(world)
               if world.actor_id in {order.buyer, order.supplier}]
              if personal else list(state.economy.orders.values()))
    visible_orders = {order.id for order in orders}
    shipments = [shipment for person in state.residents.values() for shipment in person.shipments]
    if state.wagon:
        shipments.extend(state.wagon.loads)
    for plan in meal_requirements(world):
        due = plan["due"]
        inputs = {}
        for product, required in plan["inputs"].items():
            latest_delivery = _meal_delivery_deadline(world, plan, product)
            latest_request = latest_delivery - policy.delivery_lead_minutes
            if product not in stock:
                stock[product] = [{"quantity": lot.quantity, "available_at": state.minute,
                                   "expires_at": lot.expires_at, "confirmed": False}
                                  for lot in state.stock_lots.get(inn, {}).get(product, [])]
                local[product] = _supply_buckets(world, inn, product)
                firm[product] = _supply_buckets(world, inn, product)
                proposed[product] = _supply_buckets(world, inn, product)
                for order in orders:
                    if (order.destination != inn or order.product != product or order.status not in ACTIVE
                            or order.deadline > latest_delivery or order.required_fresh_until < due):
                        continue
                    quantity = order.loadable
                    if quantity <= 0:
                        continue
                    bucket = {"quantity": quantity, "available_at": order.deadline,
                              "expires_at": order.required_fresh_until + 1, "confirmed": True}
                    if order.status in COMMITTED:
                        firm[product].append(bucket.copy())
                        proposed[product].append(bucket.copy())
                    elif order.status in {"proposed", "deferred"}:
                        proposed[product].append(bucket.copy())
                for shipment in shipments:
                    if (shipment.resource == product and shipment.destination == inn
                            and shipment.order_id in visible_orders
                            and shipment.order_id in state.economy.orders):
                        order = state.economy.orders[shipment.order_id]
                        if (order.status in COMMITTED and order.deadline <= latest_delivery
                                and order.required_fresh_until >= due):
                            for lot in shipment.lots:
                                bucket = {"quantity": lot.quantity, "available_at": order.deadline,
                                          "expires_at": lot.expires_at, "confirmed": True}
                                firm[product].append(bucket.copy())
                                proposed[product].append(bucket.copy())
                            if not shipment.lots:
                                bucket = {"quantity": shipment.quantity, "available_at": order.deadline,
                                          "expires_at": None, "confirmed": True}
                                firm[product].append(bucket.copy())
                                proposed[product].append(bucket.copy())
            on_hand, _ = _allocate(stock[product], required, due)
            local_total, _ = _allocate(local[product], required, due)
            confirmed_total, _ = _allocate(firm[product], required, due)
            possible_total, _ = _allocate(proposed[product], required, due)
            missing = required - confirmed_total
            inputs[product] = {"required": required, "physical": on_hand,
                               "scheduled_local": local_total - on_hand,
                               "confirmed_incoming": confirmed_total - local_total,
                               "unconfirmed": possible_total - confirmed_total,
                               "uncovered": missing,
                               "latest_request": latest_request,
                               "latest_delivery": latest_delivery,
                               "blocker": ("ORDER_WINDOW_CLOSED" if missing and state.minute > latest_request
                                           else "SUPPLY_UNCONFIRMED" if missing and possible_total > confirmed_total
                                           else "SUPPLY_NEEDED" if missing else None)}
        result.append({"service": plan["id"], "due": due, "inputs": inputs,
                       "within_request_window": all(state.minute <= item["latest_request"]
                                                    for item in inputs.values())})
    return result


def _personal_orders(world: "World") -> list[VillageSupplierOrder]:
    from npc_sim import village_communication
    economy = _state(world)
    if economy is None:
        return []
    if not village_communication.enabled(world):
        return list(economy.orders.values())
    orders = {order.id: order for order in economy.orders.values() if not order.coordination_notice_id}
    orders.update({order["id"]: VillageSupplierOrder.model_validate(order)
                   for order in village_communication.learned_orders(world)})
    if village_communication.instant(world):
        orders.update({oid: memory.order.model_copy(deep=True)
                       for oid, memory in world.state.village.communication.logistics_knowledge.get(
                           world.actor_id, {}).items()})
    return list(orders.values())


def suggestions(world: "World", buyer: str | None = None, *, personal: bool = False) -> list[dict[str, Any]]:
    policy = config(world)
    if policy is None:
        return []
    base, state = world.scenario.village, world.state.village
    buyer = buyer or world.actor_id
    destination = base.residents[buyer].work
    requests: list[tuple[str, int, dict[str, int]]] = []
    if buyer == policy.innkeeper:
        requests += [(plan["id"], plan["due"], plan["inputs"]) for plan in meal_requirements(world)]
    economy = _state(world)
    job = base.residents[buyer].job
    if job and job.inputs and buyer != policy.innkeeper and economy:
        accepted = [order for order in (_personal_orders(world) if personal else economy.orders.values())
                    if (order.status in LOADABLE or
                        (order.status == "deferred" and order.reason == "SUPPLY_NOT_READY"))
                    and order.supplier == buyer and order.loadable and order.deadline >= state.minute]
        if accepted:
            batches = max((ceil(max(0, sum(order.loadable for order in accepted if order.product == product)
                                    - usable_stock(world, destination, product,
                                                   max(order.required_fresh_until for order in accepted))
                                    - sum(person.life.work.outputs.get(product, 0)
                                          for person in state.residents.values()
                                          if person.life and person.life.work
                                          and person.life.work.location == destination)) / amount)
                           for product, amount in job.outputs.items()), default=0)
            use_at = max(state.minute, min(order.deadline for order in accepted)
                         - ceil(batches / job.batch_size) * max(job.interval, job.duration))
            if batches:
                requests.append((f"{state.minute // 1440}:production", use_at,
                                 {product: amount * batches for product, amount in job.inputs.items()}))
    reserves = policy.reserve_targets.get(destination, {})
    if reserves:
        next_business_close = ((state.minute // 1440 + 1) * 1440
                               + base.residents[buyer].bed_minute)
        requests.append((f"{state.minute // 1440}:reserve", next_business_close, reserves))
    from npc_sim import village_research
    requests.extend(village_research.requests(world, buyer))
    from npc_sim import village_mining
    requests.extend(village_mining.fuel_requests(world, buyer))
    from npc_sim import village_livestock
    requests.extend(village_livestock.requests(world, buyer))
    from npc_sim import village_firewood
    requests.extend(village_firewood.requests(world, buyer))
    from npc_sim import village_extensions
    if (buyer == "finn" and (not personal or world.actor_id == buyer)
            and village_extensions.policy(world).purposeful_downtime
            and state.social and "fish-smoking" in state.social.config.activities
            and state.residents[buyer].life is not None
            and not state.residents[buyer].life.sleeping
            and state.minute % 1440 < 900
            and usable_stock(world, destination, "preserved-fish", state.minute)
            < max(1, policy_reserve(world, destination, "preserved-fish"))):
        cost = unit_price(world, "logs") + delivery_fee(world)
        if state.coins[buyer] - commitments(world, buyer) >= cost:
            requests.append((f"{state.minute // 1440}:fish-smoking", state.minute // 1440 * 1440 + 1020,
                             {"logs": 1}))
    result = []
    supplies: dict[str, list[dict[str, Any]]] = {}
    existing: dict[str, list[dict[str, Any]]] = {}
    budget = max(0, state.coins.get(buyer, 0) - commitments(world, buyer))
    for key, use_at, inputs in requests:
        for product, required in inputs.items():
            delivery_site = (base.firewood.household_location if product == "firewood" and base.firewood
                             and buyer == base.firewood.household_buyer and base.firewood.household_location
                             else destination)
            stock = existing.setdefault(product, _supply_buckets(world, delivery_site, product))
            supply = supplies.setdefault(product, _supply_buckets(world, delivery_site, product, include_orders=True,
                                                                 personal=personal))
            available, _ = _allocate(stock, required, use_at)
            covered, incoming = _allocate(supply, required, use_at)
            quantity = max(0, required - covered)
            if product == "firewood" and village_firewood.enabled(world):
                cost = unit_price(world, product) + delivery_fee(world)
                quantity = min(quantity, max(0, state.coins[buyer] - commitments(world, buyer)) // cost)
            capacity = stock_capacity_available(world, delivery_site, product)
            if capacity is not None:
                quantity = min(quantity, capacity)
            supplier = _supplier(world, product, delivery_site)
            if quantity and supplier:
                if (_food_policy(world) and not personal and buyer == policy.innkeeper
                        and key.endswith(":supper") and product in {"bread", "fish"}):
                    source = base.residents[supplier].work
                    available_source = available_for_order(world, source, product, use_at)
                    if use_at // 1440 == state.minute // 1440:
                        quantity = min(quantity, available_source)
                if not quantity:
                    continue
                lead = max(policy.delivery_lead_minutes, policy.cooking_lead_minutes) if (
                    _food_policy(world) and buyer == policy.innkeeper and key.endswith(":supper")
                    and product in {"bread", "fish"}) else policy.delivery_lead_minutes
                if buyer == policy.innkeeper and product in {"milk", "eggs"}:
                    lead = max(lead, policy.cooking_lead_minutes)
                if (buyer == policy.innkeeper
                        and ((_food_policy(world) and key.endswith(":supper") and product in {"bread", "fish"})
                             or product in {"milk", "eggs"})
                        and state.minute > use_at - policy.cooking_lead_minutes - policy.delivery_lead_minutes):
                    continue
                next_breakfast = buyer == policy.innkeeper and key.endswith(":breakfast")
                if next_breakfast:
                    plan = next(plan for plan in meal_requirements(world) if plan["id"] == key)
                    if state.minute > _meal_delivery_deadline(world, plan, product) - policy.delivery_lead_minutes:
                        continue
                deadline = (_meal_delivery_deadline(world, plan, product)
                            if next_breakfast else use_at - lead)
                if key.endswith(":reserve"):
                    delivery_day = state.minute // 1440 * 1440
                    latest = base.residents[buyer].bed_minute
                    if buyer != policy.innkeeper:
                        supper = next((plan for plan in meal_requirements(world)
                                       if plan["id"].endswith(":supper")
                                       and plan["due"] // 1440 == state.minute // 1440), None)
                        if supper and supper["due"] // 1440 == state.minute // 1440:
                            latest = min(latest, supper["due"] % 1440)
                    deadline = min(deadline, delivery_day + latest - lead)
                if deadline <= state.minute and buyer != policy.innkeeper:
                    continue
                deadline = max(state.minute, deadline)
                if buyer == policy.innkeeper:
                    quantity = min(quantity, budget // (
                        supplier_unit_price(world, supplier, product) + delivery_fee(world)))
                if not quantity:
                    continue
                if (buyer != policy.innkeeper and key.endswith(":production")
                        and state.minute >= deadline - policy.delivery_lead_minutes):
                    continue
                commitment = quantity * (supplier_unit_price(world, supplier, product) + delivery_fee(world))
                if buyer == policy.innkeeper:
                    budget -= commitment
                result.append({"buyer": buyer, "supplier": supplier, "destination": delivery_site,
                               "product": product, "quantity": quantity,
                               "price": supplier_unit_price(world, supplier, product),
                               "deadline": deadline, "required_fresh_until": use_at,
                               "request_key": f"{key}:{buyer}:{product}", "usable": available,
                               "confirmed_incoming": incoming,
                               "commitment": commitment})
    return result


def _speaker_blocker(world: "World", rid: str, *, contact_waiter: bool = False) -> tuple[str, str] | None:
    _, state = village.context(world)
    person = state.residents[rid]
    if person.life and person.life.sleeping:
        return ("ASLEEP" if rid == world.actor_id else "RESIDENT_ASLEEP",
                f"{village.resident_name(world, rid)} is sleeping; wait until they wake before speaking.")
    from npc_sim import village_extensions
    waiting_for_contact = (contact_waiter and rid != world.actor_id
                           and person.current_action == "village_wait_event"
                           and not person.timber_route
                           and not (state.wagon and state.wagon.driver == rid)
                           and village_extensions.blocked_until(world, rid) is None)
    if (person.life and person.life.work or person.busy_until > state.minute
            or (person.available_at > state.minute and not waiting_for_contact)):
        return ("ACTOR_BUSY" if rid == world.actor_id else "RESIDENT_BUSY",
                f"{village.resident_name(world, rid)} is occupied; wait until they are available to speak.")
    return None


def _conversation_blocker(world: "World", supplier: str) -> tuple[str, str] | None:
    base, _ = village.context(world)
    if supplier not in base.residents or supplier == world.actor_id:
        return "INVALID_SUPPLIER", "Choose a different real supplier to speak to."
    own = _speaker_blocker(world, world.actor_id)
    if own:
        return own
    if supplier not in village.local_residents(world, world.actor.location_id):
        return "OUT_OF_REACH", f"Find {village.resident_name(world, supplier)} and speak to them in person; orders are not sent remotely."
    return _speaker_blocker(world, supplier, contact_waiter=True)


def _contact_attempt(world: "World", supplier: str) -> tuple[str, str] | None:
    blocked = _conversation_blocker(world, supplier)
    from npc_sim import village_communication
    if village_communication.enabled(world) and blocked and blocked[0] == "OUT_OF_REACH":
        state = world.state.village.communication
        key = f"{world.actor_id}:{supplier}:{world.actor.location_id}"
        evidence = str(sorted((nid, memory.snapshot.version)
                              for nid, memory in state.knowledge.get(world.actor_id, {}).items()
                              if memory.snapshot.author == supplier or supplier in memory.snapshot.terms.recipients))
        if state.failed_contacts.get(key) == evidence:
            return "CONTACT_ALREADY_FAILED", "No new local evidence; post one physical notice and continue useful work."
        state.failed_contacts[key] = evidence
    return blocked


def _propose(world: "World", args: dict[str, Any]) -> tuple[str, str, str, None]:
    economy = _state(world)
    if economy is None:
        return "REJECTED", "ECONOMY_DISABLED", "The economy is not configured.", None
    base, state = village.context(world)
    buyer = world.actor_id
    product, supplier = args.get("product"), args.get("supplier")
    quantity = args.get("quantity")
    deadline, fresh = args.get("deadline"), args.get("required_fresh_until")
    from npc_sim import village_research
    if (supplier not in base.residents or supplier == buyer or product not in village_research.prices(world)
            or supplier not in valid_suppliers(world, product)
            or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0
            or isinstance(deadline, bool) or not isinstance(deadline, int)
            or isinstance(fresh, bool) or not isinstance(fresh, int)
            or deadline < state.minute or fresh < deadline):
        return "REJECTED", "INVALID_ORDER", "Choose a supplier that produces this product, plus a real quantity and future deadline/use.", None
    policy = config(world)
    if (policy and buyer == policy.innkeeper and product in {"milk", "eggs"}
            and fresh // 1440 == state.minute // 1440
            and state.minute > fresh - policy.cooking_lead_minutes - policy.delivery_lead_minutes):
        return "REJECTED", "ORDER_WINDOW_CLOSED", "Milk and eggs need physical delivery and cooking time before service.", None
    from npc_sim import village_communication
    blocked = (_speaker_blocker(world, buyer) if village_communication.instant(world)
               else _contact_attempt(world, supplier))
    if blocked:
        return "REJECTED", blocked[0], blocked[1], None
    destination = base.residents[buyer].work
    if product == "firewood" and base.firewood and buyer == base.firewood.household_buyer and base.firewood.household_location:
        destination = base.firewood.household_location
    key = args.get("request_key", f"manual:{buyer}:{supplier}:{product}:{deadline}:{fresh}")
    existing = next((order for order in economy.orders.values()
                     if order.request_key == key and order.status not in {"cancelled", "failed", "rejected"}), None)
    if existing:
        return "APPLIED", "ORDER_EXISTS", f"Existing order {existing.id}; no duplicate purchase.", None
    if village_communication.enabled(world):
        return village_communication.apply(world, "village_notice_post", {
            **({"channel": "tin_can"} if village_communication.instant(world)
               else {"channel": "conversation", "listener": supplier}),
            "notice": {"type": "supply_request", "subject": product,
                       "description": f"Please supply {quantity} {product} for my workplace.",
                       "recipients": [supplier], "quantity": quantity, "destination": destination,
                       "due_at": deadline, "required_fresh_until": fresh}})
    price = supplier_unit_price(world, supplier, product)
    fee = delivery_fee(world)
    source = base.residents[supplier].work
    if state.livestock and world.actor.location_id != destination and product in {"plant-scraps", "compost-material", "compost"} and usable_stock(
            world, world.actor.location_id, product, state.minute) > 0:
        source = world.actor.location_id
    order = VillageSupplierOrder(
        id=f"order-{economy.next_order}", request_key=key, buyer=buyer, supplier=supplier,
        source=source, destination=destination, product=product,
        quantity=quantity, price=price, delivery_fee=fee, deadline=deadline,
        required_fresh_until=fresh, created_at=state.minute)
    economy.next_order += 1
    economy.orders[order.id] = order
    if state.coins[buyer] - commitments(world, buyer) < quantity * (price + fee):
        order.status, order.reason = "rejected", "INSUFFICIENT_COINS"
        village.event(world, buyer, "order_rejected", order.id, "Insufficient funds including reserved delivery fees.",
                      world.actor.location_id)
        return "REJECTED", "INSUFFICIENT_COINS", f"Order {order.id} is explicitly rejected as unaffordable.", None
    village.event(world, buyer, "order_proposed", order.id,
                  f'{village.resident_name(world, buyer)} tells {village.resident_name(world, supplier)}: '
                  f'"I need {quantity} {product} delivered to {world.state.entities[destination].name} '
                  f'by {village.clock_time(deadline)} (minute {deadline}), at {price} coins each '
                  f'plus the agreed {fee}-coin delivery fee. Keep it fresh through '
                  f'{village.clock_time(fresh)} (minute {fresh}). Will you supply it?"',
                  world.actor.location_id)
    return "APPLIED", "ORDER_PROPOSED", f"Proposed {order.id}; supplier acceptance is required.", None


def apply(world: "World", action: str, args: dict[str, Any]) -> tuple[str, str, str, None]:
    policy, economy = config(world), _state(world)
    if policy is None or economy is None:
        return "REJECTED", "ECONOMY_DISABLED", "The economy is not configured.", None
    _, state = village.context(world)
    rid = world.actor_id
    if action == "village_public_work":
        from npc_sim import village_life
        from npc_sim.models import VillageCommittedWork
        person = state.residents[rid]
        project_id = args.get("project")
        project = next((item for item in policy.public_works if item.id == project_id), None)
        if (project is None or rid not in project.workers or world.actor.location_id != project.location
                or project.id in economy.public_work_completed_at):
            return "REJECTED", "PUBLIC_WORK_UNAVAILABLE", "Go to an assigned civic work site and choose its project.", None
        if person.life and person.life.work:
            return "REJECTED", "WORK_MUST_FINISH", "Finish the current committed batch first.", None
        progress = economy.public_work_progress.setdefault(project.id, {})
        inputs = {
            product: min(required - progress.get(product, 0),
                          usable_stock(world, project.location, product, state.minute))
            for product, required in project.materials.items()
        }
        inputs = {product: quantity for product, quantity in inputs.items() if quantity > 0}
        if not inputs:
            return "REJECTED", "PUBLIC_MATERIALS_MISSING", "No required civic materials are physically available here.", None
        if person.life is None:
            raise ValueError("Civic construction requires persistent daily-life state")
        from npc_sim import village_goods
        for product, quantity in inputs.items():
            village_goods.take(world, project.location, product, quantity, kind="consumed")
        finish = state.minute + project.work_minutes * village_life.cooldown_factor(world, rid)
        person.life.work = VillageCommittedWork(
            location=project.location, finishes_at=finish, outputs={}, ingredients=list(inputs),
            public_work=project.id, public_inputs=inputs, kind="public_work")
        person.next_work = finish
        village.event(world, rid, action, project.id,
                      f"Started {project.title} using {inputs}; finishing at {village.clock_time(finish)}.",
                      project.location)
        return "APPLIED", "PUBLIC_WORK_STARTED", f"Started civic construction for {project.title}.", None
    if action == "village_public_craft":
        from npc_sim import village_life
        from npc_sim.models import VillageCommittedWork
        if args or policy is None or economy is None:
            return "REJECTED", "INVALID_PUBLIC_CRAFT", "Choose the personally assigned public craft without arguments.", None
        recipe = next((item for item in policy.public_crafts.values()
                       if item.supplier == rid), None)
        if recipe is None:
            return "REJECTED", "PUBLIC_CRAFT_UNASSIGNED", "You are not assigned a configured civic craft.", None
        person = state.residents[rid]
        resident = world.scenario.village.residents[rid]
        location = resident.work
        if world.actor.location_id != location:
            return "REJECTED", "WRONG_WORKPLACE", "Return to your workplace for civic production.", None
        if person.life and person.life.work:
            return "REJECTED", "WORK_MUST_FINISH", "Finish the current committed batch first.", None
        ordinary = [order for order in economy.orders.values()
                    if not order.public_work and order.status in COMMITTED
                    and order.supplier == rid and order.loadable]
        if ordinary:
            return "REJECTED", "COMMITMENT_DUE", "Complete ordinary funded commitments before civic work.", None
        order = next((order for order in sorted(economy.orders.values(), key=lambda item: order_priority(world, item))
                      if order.public_work and order.supplier == rid and order.product == recipe.product
                      and order.status in {"accepted_planned", "blocked"} and order.loadable), None)
        if order is None:
            return "REJECTED", "NO_PUBLIC_DEMAND", "The town has no pending funded demand for this craft.", None
        if any(usable_stock(world, location, product, state.minute) < quantity
               for product, quantity in recipe.inputs.items()):
            return "REJECTED", "STOCK_SHORTAGE", "The workplace lacks the real civic-craft inputs.", None
        if state.minute < person.next_work:
            return "REJECTED", "WORK_COOLDOWN", "Wait for your next available production batch.", None
        finish = state.minute + recipe.minutes * village_life.cooldown_factor(world, rid)
        for product, quantity in recipe.inputs.items():
            from npc_sim import village_goods
            village_goods.take(world, location, product, quantity, kind="consumed")
        person.next_work = finish
        if person.life is None:
            raise ValueError("Public crafts require persistent daily-life state")
        person.life.work = VillageCommittedWork(
            location=location, finishes_at=finish,
            outputs={recipe.product: min(order.loadable, recipe.output_quantity)},
            ingredients=list(recipe.inputs), kind="public_craft", public_work=order.public_work)
        village.event(world, rid, action, order.id,
                      f"Started civic crafting of {recipe.product} for {order.public_work}; finishing at "
                      f"{village.clock_time(finish)}.", location)
        return "APPLIED", "PUBLIC_BATCH_STARTED", (
            f"Started civic {recipe.product} production funded by the town; it will finish at "
            f"{village.clock_time(finish)}."), None
    if action == "village_propose_order":
        return _propose(world, args)
    if action == "village_plan_supplies":
        supplier = args.get("supplier")
        if supplier is None:
            blocked = _speaker_blocker(world, rid)
            if blocked:
                return "REJECTED", blocked[0], blocked[1], None
            requests = suggestions(world, personal=True)
            from npc_sim import village_communication
            lead = ("Speak a tin-can request to" if village_communication.instant(world) else
                    "Post one physical request addressed to" if village_communication.enabled(world) else "Find")
            tail = "" if village_communication.enabled(world) else " and ask in person"
            text = "; ".join(f"{lead} {village.resident_name(world, request['supplier'])}{tail} "
                             f"for {request['quantity']} {request['product']} by "
                             f"{village.clock_time(request['deadline'])}."
                             for request in requests) or "Usable stock and existing commitments cover demand."
            return "APPLIED", "SUPPLIES_PLANNED", text + " No orders were placed.", None
        from npc_sim import village_communication
        blocked = (_speaker_blocker(world, rid) if village_communication.instant(world)
                   else _contact_attempt(world, supplier))
        if blocked:
            return "REJECTED", blocked[0], blocked[1], None
        requests = [request for request in suggestions(world, personal=True) if request["supplier"] == supplier]
        if village_communication.enabled(world):
            requests = requests[:1]
        proposed = [_propose(world, request) for request in requests]
        failed = [result for result in proposed if result[0] == "REJECTED"]
        text = "; ".join(result[2] for result in proposed) or "There is no unmet demand for this supplier."
        village.event(world, rid, action, rid, text)
        return ("REJECTED" if failed else "APPLIED",
                failed[0][1] if failed else "SUPPLIES_PLANNED", text, None)
    if action == "village_return_cargo":
        return _return_cargo(world, args)
    if action == "village_respond_late_fuel":
        from npc_sim import village_firewood
        return village_firewood.respond_late_delivery(world, args.get("order_id", ""), args.get("accept"))
    order = economy.orders.get(args.get("order_id", ""))
    if order is None:
        return "REJECTED", "UNKNOWN_ORDER", "Choose an existing supplier order.", None
    from npc_sim import village_communication
    if village_communication.enabled(world) and order.coordination_notice_id:
        return "REJECTED", "PHYSICAL_REPLY_REQUIRED", "Use a notice reply/update through a real channel and received version.", None
    if action not in VERBS:
        return "REJECTED", "UNKNOWN_ACTION", "Unknown economy action.", None
    if (rid != order.buyer if action == "village_cancel_order" else rid != order.supplier):
        return "REJECTED", "ORDER_AUTHORITY", "Only the buyer cancels; only its supplier responds.", None
    if action != "village_cancel_order":
        blocked = _speaker_blocker(world, rid)
        if blocked:
            return "REJECTED", blocked[0], blocked[1], None
    if action == "village_accept_order":
        if order.status in COMMITTED:
            return "APPLIED", "ORDER_ALREADY_ACCEPTED", "Acceptance is already recorded.", None
        if order.status not in {"proposed", "deferred"}:
            return "REJECTED", "ORDER_CLOSED", "The order is already closed.", None
        if state.minute > order.deadline:
            return "REJECTED", "ORDER_OVERDUE", "The delivery deadline has passed.", None
        if order.deferred_until is not None and state.minute < order.deferred_until:
            return "REJECTED", "ORDER_DEFERRED", "Wait until the supplier's explicit deferral time.", None
        if state.coins[order.buyer] - commitments(world, order.buyer) < order.remaining * (order.price + order.delivery_fee):
            order.status, order.reason = "rejected", "INSUFFICIENT_COINS"
            village.event(world, rid, "order_rejected", order.id, "Buyer cannot fund this additional commitment.")
            return "REJECTED", "INSUFFICIENT_COINS", "Buyer cannot fund goods and delivery fees.", None
        feasible, reason = order_feasibility(world, order)
        if not feasible:
            plan, planned_reason = production_plan(world, order)
            if plan:
                order.status, order.reason, order.production_plan = "accepted_planned", None, plan
            else:
                order.status, order.reason = "deferred", "SUPPLY_NOT_READY"
                village.event(world, rid, "order_deferred", order.id, f"{reason} {planned_reason}")
                return "REJECTED", "SUPPLY_NOT_READY", f"{order.id} not firmly accepted: {reason} {planned_reason}", None
        else:
            order.status, order.reason = "accepted", None
    elif action == "village_defer_order":
        until = args.get("until")
        if (order.status not in {"proposed", "deferred"} or isinstance(until, bool)
                or not isinstance(until, int) or not state.minute < until <= order.deadline):
            return "REJECTED", "INVALID_DEFERRAL", "Defer a proposal until a future time no later than its deadline.", None
        order.status, order.deferred_until = "deferred", until
    else:
        if order.status not in ACTIVE:
            return "REJECTED", "ORDER_CLOSED", "The order is already closed.", None
        if action == "village_reject_order" and order.status in COMMITTED:
            return "REJECTED", "ORDER_COMMITTED", "An accepted order must be cancelled by its buyer.", None
        order.status = "cancelled" if action == "village_cancel_order" else "rejected"
        order.reason = str(args.get("reason", order.status))
    village.event(world, rid, action, order.id, f"{order.id}: {order.status}. {order.reason or ''}")
    return "APPLIED", f"ORDER_{order.status.upper()}", f"{order.id} is {order.status}.", None


def advance(world: "World") -> None:
    economy = _state(world)
    if economy is None:
        return
    ensure_public_works(world)
    for order in economy.orders.values():
        if order.status in ACTIVE and world.state.village.minute > order.deadline:
            order.status, order.reason, order.production_plan = "failed", "MISSED_DEADLINE", {}
            from npc_sim import village_communication
            if village_communication.enabled(world) and order.coordination_notice_id:
                village_communication.sync_order(world, order, "notice_expired", order.destination)
            else:
                village.event(world, order.buyer, "order_failed", order.id,
                              f"Delivery deadline missed; {order.remaining} {order.product} outstanding.",
                              order.destination)
            continue
        elif order.status in {"accepted_planned", "in_production"}:
            from npc_sim import village_research
            producing = village_research.producing(world, order.product, order.source) or any(
                person.life and person.life.work and person.life.work.location == order.source
                and order.product in person.life.work.outputs for person in world.state.village.residents.values())
            if loadable_for_order(world, order) >= order.loadable:
                order.status, order.production_plan = "ready_to_collect", {}
                from npc_sim import village_communication
                village_communication.sync_order(world, order, "commitment_ready", order.source)
            elif order.production_plan.get("finish", 0) < world.state.village.minute and not producing:
                order.status, order.reason, order.production_plan = "blocked", "Planned production did not complete", {}
                from npc_sim import village_communication
                village_communication.sync_order(world, order, "commitment_blocked", order.source)
            elif producing:
                order.status = "in_production"
                from npc_sim import village_communication
                village_communication.sync_order(world, order, "commitment_in_progress", order.source)
        elif order.status == "blocked":
            if loadable_for_order(world, order) >= order.loadable:
                order.status, order.reason, order.production_plan = "ready_to_collect", None, {}
                from npc_sim import village_communication
                village_communication.sync_order(world, order, "commitment_ready", order.source)
            elif _food_policy(world) or order.public_work:
                feasible, reason = order_feasibility(world, order)
                if feasible:
                    order.status, order.reason, order.production_plan = "ready_to_collect", None, {}
                    from npc_sim import village_communication
                    village_communication.sync_order(world, order, "commitment_ready", order.source)
                    continue
                plan, planned_reason = production_plan(world, order)
                if plan:
                    order.status, order.reason, order.production_plan = "accepted_planned", None, plan
                    from npc_sim import village_communication
                    village_communication.sync_order(world, order, "commitment_planned", order.source)
                else:
                    order.reason = f"{reason} {planned_reason}".strip()


def _return_cargo(world: "World", args: dict[str, Any]) -> tuple[str, str, str, None]:
    from npc_sim import village_goods, village_logistics
    state = world.state.village
    wagon = bool(args.get("wagon", False))
    if wagon:
        if state.wagon is None or state.wagon.driver != world.actor_id:
            return "REJECTED", "WAGON_DRIVER_REQUIRED", "Only the actual driver can return wagon cargo.", None
        if world.state.entities["wagon"].location != world.actor.location_id:
            return "REJECTED", "WAGON_NOT_HERE", "Walk with the actual wagon first.", None
        shipments = state.wagon.loads
    else:
        shipments = state.residents[world.actor_id].shipments
    economy = _state(world)
    returned = []
    depot_goods = {item.resource for item in shipments if item.depot_transfer == "deposit"}
    for item in shipments[:]:
        if item.depot_transfer:
            from npc_sim import village_depot
            source = (village_depot.workplace(world, world.actor_id, depot_goods)
                      if item.depot_transfer == "deposit"
                      else village_depot.deposit_store(world, {item.resource: item.quantity}))
            if source is None:
                return "REJECTED", "DEPOT_AMBIGUOUS", "No single managed store accepts this cargo.", None
            if source != world.actor.location_id:
                continue
            if any(lot.expires_at is not None and lot.expires_at <= state.minute for lot in item.lots):
                return "REJECTED", "STALE_CARGO", "Expire stale cargo before returning it.", None
            village_goods.put(world, source, item.resource, item.quantity, item.lots, kind="returned")
            if item.depot_transfer == "withdrawal":
                village_depot.return_withdrawal(world, source, item.seller, item.resource, item.lots)
            shipments.remove(item)
            returned.append(f"{item.quantity} {item.resource}")
            village_depot.reconcile(world)
            continue
        order = economy.orders.get(getattr(item, "order_id", None)) if economy else None
        source = order.source if order else world.scenario.village.residents.get(item.seller)
        if source is not None and not isinstance(source, str):
            source = source.work
        if source != world.actor.location_id:
            continue
        if any(lot.expires_at is not None and lot.expires_at <= state.minute for lot in item.lots):
            return "REJECTED", "STALE_CARGO", "Expire stale cargo before returning its surviving lots.", None
        village_goods.put(world, source, item.resource, item.quantity, item.lots,
                          kind="returned", order_id=getattr(item, "order_id", None))
        if order:
            order.in_transit -= item.quantity
            order.returned_quantity += item.quantity
            village_logistics.cargo_changed(
                world, item, world.actor_id, "wagon" if wagon else "foot", "returned", item.quantity)
            if village_logistics.enabled(world):
                village_logistics.emit(world, "SHIPMENT_RELEASED", order,
                                       economy.shipments[item.shipment_id])
        shipments.remove(item)
        returned.append(f"{item.quantity} {item.resource}")
    if not returned:
        return "REJECTED", "WRONG_RETURN_SOURCE", "Bring cargo physically back to its original supplier.", None
    if not wagon:
        village_goods.sync_cargo(world, world.actor_id)
    village.event(world, world.actor_id, "cargo_returned", world.actor.location_id,
                  "Returned unpaid cargo: " + ", ".join(returned))
    return "APPLIED", "CARGO_RETURNED", "Returned unpaid real cargo with original freshness and ownership.", None


def production_targets(world: "World", location: str, *, personal: bool = False) -> dict[str, int]:
    policy, economy = config(world), _state(world)
    if policy is None or economy is None:
        return {}
    base, state = world.scenario.village, world.state.village
    from npc_sim import village_research
    targets = {product: 0 for product in village_research.prices(world)}
    targets.update(policy.production_targets.get(location, {}))
    for product, amount in policy.reserve_targets.get(location, {}).items():
        targets[product] = max(targets.get(product, 0), amount)
    from npc_sim import village_firewood
    firewood_source = village_firewood.enabled(world) and (
        location == world.scenario.village.residents[world.state.village.firewood.config.supplier].work)
    if firewood_source:
        targets["firewood"] = max(targets["firewood"], village_firewood.source_reserve(world))
    for order in _personal_orders(world) if personal else economy.orders.values():
        if (order.status in LOADABLE and order.source == location
                and order.required_fresh_until >= state.minute):
            targets[order.product] = targets.get(order.product, 0) + order.loadable
    if (_food_policy(world) and location == "riverbank" and "fish-smoking" in
            (state.social.config.activities if state.social else {})
            and state.stocks.get(location, {}).get("logs", 0) >= 1
            and state.minute % 1440 < 990
            and state.residents["finn"].life is not None
            and not state.residents["finn"].life.sleeping
            and usable_stock(world, location, "preserved-fish", state.minute) == 0):
        targets["fish"] = targets.get("fish", 0) + 2
    if firewood_source:
        targets["logs"] = village_firewood.log_target(world, location, targets)
    from npc_sim import village_livestock
    if location == "farm":
        for product, amount in village_livestock.feed_needs(world).items():
            targets[product] = targets.get(product, 0) + amount
    if location == base.residents[base.helper].work and state.horse_fed_day < state.minute // 1440:
        # Feeding the real working horse remains a daily need, not an order
        # for an unwanted manure byproduct.
        targets["manure"] = max(targets.get("manure", 0), state.stocks.get(location, {}).get("manure", 0) + 1)
    inn = world.scenario.village.residents[policy.innkeeper].work
    if location == inn:
        plans = meal_requirements(world)
        targets["meals"] = sum(plan["remaining_portions"] for plan in plans
                               if world.state.village.minute >= _service_preparation_at(world, plan)
                               - policy.cooking_lead_minutes)
        targets["tea"] = max(targets.get("tea", 0), sum(
            plan["inputs"].get("tea", 0) for plan in plans))
    return targets


def _production(world: "World", action: str) -> tuple[dict[str, int], dict[str, int], int]:
    from npc_sim import village_life
    if action not in village_life.PRODUCTION:
        return {}, {}, 1
    if action == "village_split_firewood":
        from npc_sim import village_firewood
        job = village_firewood.production_job(world)
        return (job.inputs, job.outputs, job.batch_size) if (
            job and world.actor.location_id == job.location) else ({}, {}, 1)
    resident = world.scenario.village.residents[world.actor_id]
    job = resident.job
    if job is None:
        return {}, {}, 1
    if action == "village_cook_fish":
        product = cooking_fish_product(world)
        inputs = {product: 1}
        if fish_cooking_uses_bread(world):
            inputs["bread"] = 1
        return inputs, {"meals": 2}, job.batch_size
    from npc_sim import village_services
    if action in village_services.JOBS:
        return {}, {village_services.JOBS[action][1]: 2}, 1
    return job.inputs, job.outputs, job.batch_size


def research_stock_floor(world: "World", location: str, inputs: dict[str, int]) -> dict[str, int]:
    """Keep optional experiments behind commitments and known future demand."""
    from npc_sim import village_communication, village_firewood, village_research

    base, state = village.context(world)
    policy = config(world)
    floor = {good: protected_quantity(world, location, good) for good in inputs}
    if village_firewood.enabled(world) and "firewood" in inputs:
        fuel = state.firewood.config
        consumers = [village_firewood.consumer_target(world, rid) for rid in fuel.businesses
                     if base.residents[rid].work == location]
        if location == (fuel.household_location or base.residents[fuel.household_buyer].home):
            consumers.append(village_firewood.consumer_target(world, fuel.household_buyer))
        if location == base.residents[fuel.supplier].work:
            consumers.append(village_firewood.source_reserve(world))
        fuel_target = max(consumers, default=0)
    else:
        fuel_target = 0
    if policy is None:
        if fuel_target:
            floor["firewood"] += fuel_target
        return floor

    demand: dict[str, list[tuple[int, int, int]]] = {}
    pending: dict[str, int] = {}
    planned: dict[str, dict[str, int]] = {}

    def need(good: str, quantity: int, fresh_until: int, *, deadline: int | None = None,
             additional: bool = False) -> None:
        if quantity > 0:
            cutoff = max(state.minute, fresh_until)
            demand.setdefault(good, []).append((cutoff, deadline if deadline is not None else cutoff, quantity))
            if additional:
                pending[good] = pending.get(good, 0) + quantity

    for order in state.economy.orders.values():
        if order.source != location or order.status not in ACTIVE or order.deadline < state.minute or not order.loadable:
            continue
        need(order.product, order.loadable, order.required_fresh_until, deadline=order.deadline,
             additional=order.status not in LOADABLE)
        if order.status in LOADABLE:
            reservations = planned.setdefault(order.product, {})
            for good in inputs:
                qty = max(0, order.production_plan.get(f"input:{good}", 0)
                          - order.production_plan.get(f"gather:{good}", 0))
                reservations[good] = reservations.get(good, 0) + qty

    inn = base.residents[policy.innkeeper].work
    posted_for_meals: dict[str, list[tuple[int, int, int]]] = {}
    if state.communication:
        for versions in state.communication.notices.values():
            notice = versions[-1]
            terms = notice.terms
            if (terms.type == "supply_request" and not notice.linked_order_id
                    and notice.status not in village_communication.TERMINAL
                    and terms.due_at is not None and terms.due_at >= state.minute
                    and (terms.expires_at is None or terms.expires_at >= state.minute)
                    and terms.required_fresh_until is not None and terms.quantity is not None
                    and any(base.residents[rid].work == location for rid in terms.recipients)):
                need(terms.subject, terms.quantity, terms.required_fresh_until, deadline=terms.due_at, additional=True)
                if terms.destination == inn:
                    posted_for_meals.setdefault(terms.subject, []).append(
                        (terms.due_at, terms.required_fresh_until, terms.quantity))

    if policy.meal_plans:
        for service in meal_supply_forecast(world):
            for good, forecast in service["inputs"].items():
                if location == inn:
                    need(good, forecast["required"] - forecast["confirmed_incoming"], service["due"], additional=True)
                elif (supplier := _supplier(world, good, inn)) and base.residents[supplier].work == location:
                    missing = max(0, forecast["uncovered"] - forecast["unconfirmed"])
                    requests = posted_for_meals.get(good, [])
                    for index, (deadline, fresh_until, quantity) in enumerate(requests):
                        if deadline <= forecast["latest_delivery"] and fresh_until >= service["due"]:
                            covered = min(missing, quantity)
                            missing -= covered
                            requests[index] = deadline, fresh_until, quantity - covered
                    need(good, missing, service["due"], deadline=forecast["latest_delivery"], additional=True)

    targets = dict(policy.reserve_targets.get(location, {}))
    for good, quantity in policy.production_targets.get(location, {}).items():
        targets[good] = max(targets.get(good, 0), quantity)
    if fuel_target:
        targets["firewood"] = max(targets.get("firewood", 0), fuel_target)
    if village_firewood.enabled(world) and location == base.residents[state.firewood.config.supplier].work:
        targets["firewood"] = max(targets.get("firewood", 0), village_firewood.source_reserve(world))

    shortfalls = {}
    for good in demand.keys() | targets.keys():
        buckets = _supply_buckets(world, location, good)
        missing = 0
        for fresh_until, deadline, quantity in sorted(demand.get(good, [])):
            covered, _ = _allocate([bucket for bucket in buckets if bucket["available_at"] <= max(state.minute, deadline)],
                                   quantity, fresh_until)
            missing += quantity - covered
        covered, _ = _allocate(buckets, targets.get(good, 0), state.minute)
        shortfalls[good] = missing + targets.get(good, 0) - covered
        if good in floor:
            floor[good] += max(0, targets.get(good, 0) - policy_reserve(world, location, good)) + pending.get(good, 0)

    # Count the larger of the recorded reservation and inferred demand, not both.
    def protect_recipe(outputs: dict[str, int], materials: dict[str, int]) -> None:
        batches = max((ceil(shortfalls.get(good, 0) / quantity) for good, quantity in outputs.items()), default=0)
        for good in inputs:
            reserved = sum(planned.get(output, {}).get(good, 0) for output in outputs)
            floor[good] += max(reserved, batches * materials.get(good, 0))
        for output in outputs:
            planned.pop(output, None)

    for resident in base.residents.values():
        job = resident.job
        if job and job.location == location and job.outputs:
            protect_recipe(job.outputs, job.inputs)
    if village_firewood.enabled(world):
        job = village_firewood.production_job(world)
        if job and job.location == location:
            protect_recipe(job.outputs, job.inputs)
    for discovery in village_research.discoveries(world).values():
        if discovery.location == location:
            protect_recipe({discovery.product: 1}, discovery.proposal.inputs)
    for reservations in planned.values():
        for good, quantity in reservations.items():
            floor[good] += quantity
    return floor


def production_batch_limit(world: "World", action: str, *, personal: bool = False) -> int:
    policy = config(world)
    inputs, outputs, batch_size = _production(world, action)
    if policy is None:
        return batch_size
    location, now = world.actor.location_id, world.state.village.minute
    targets = production_targets(world, location, personal=personal)
    limits = [batch_size]
    economy = _state(world)
    if (world.scenario.id == "millhaven-snapshot-i" and world.actor_id == "jory"
            and "bread" in outputs
            and not any(order.supplier == "jory" and order.product == "bread"
                        and order.status in LOADABLE and order.loadable
                        for order in economy.orders.values())):
        return 0
    from npc_sim import village_livestock
    livestock_feed = village_livestock.feed_needs(world) if location == "farm" else {}
    for product, amount in inputs.items():
        limits.append(max(0, usable_stock(world, location, product, now) -
                          protected_quantity(world, location, product)) // amount)
    for product, amount in outputs.items():
        capacity = stock_capacity_available(world, location, product)
        if capacity is not None:
            limits.append(capacity // amount)
        if product not in targets:
            continue
        due = min((plan["due"] for plan in meal_requirements(world)), default=now) if (
            product == "meals" and location == world.scenario.village.residents[policy.innkeeper].work) else now
        stock = usable_stock(world, location, product, due)
        if product == "meals" and location == world.scenario.village.residents[policy.innkeeper].work:
            recipe = cooking_fish_product(world) if action == "village_cook_fish" else "bread"
            recipe_demand = sum(
                plan["unmet_recipe_portions"].get(recipe, 0)
                + (plan["inputs"].get(recipe, 0) if action == "village_cook_fish" else 0)
                for plan in meal_requirements(world)
                if now >= _service_preparation_at(world, plan) - policy.cooking_lead_minutes)
            limits.append(ceil(recipe_demand / amount))
        committed = sum(person.life.work.outputs.get(product, 0)
                        for person in world.state.village.residents.values()
                        if person.life and person.life.work and person.life.work.location == location)
        short = max(0, targets[product] - stock - committed)
        orders = sorted((order for order in (_personal_orders(world) if personal else economy.orders.values())
                         if order.status in LOADABLE and order.source == location
                         and order.product == product and order.loadable),
                        key=lambda order: order.required_fresh_until) if economy else []
        if orders and product != "meals":
            buckets = _supply_buckets(world, location, product)
            accepted_shortfall = 0
            for order in orders:
                covered, _ = _allocate(buckets, order.loadable, order.required_fresh_until)
                accepted_shortfall += order.loadable - covered
            reserve = max(policy.reserve_targets.get(location, {}).get(product, 0),
                          policy.production_targets.get(location, {}).get(product, 0))
            if product == "firewood":
                from npc_sim import village_firewood
                if village_firewood.enabled(world):
                    reserve = max(reserve, village_firewood.source_reserve(world))
            reserve += livestock_feed.get(product, 0)
            available_reserve = sum(bucket["quantity"] for bucket in buckets
                                    if bucket["expires_at"] is None or bucket["expires_at"] > now)
            short = accepted_shortfall + max(0, reserve - available_reserve)
        needs_full_batch = (product == "meals" and location == world.scenario.village.residents[policy.innkeeper].work
                            or bool(livestock_feed.get(product)) or action == "village_split_firewood")
        limits.append(ceil(short / amount) if needs_full_batch else short // amount)
    return min(limits)


def cooking_fish_product(world: "World") -> str:
    policy = config(world)
    if policy is None or "preserved-fish" not in policy.recipes:
        return "fish"
    demands = [plan["unmet_recipe_portions"].get("preserved-fish", 0)
               for plan in meal_requirements(world)]
    return "preserved-fish" if any(demands) else "fish"


def fish_cooking_uses_bread(world: "World") -> bool:
    policy = config(world)
    return bool(policy and any(plan.id == "supper" and plan.additional_inputs.get("fish", 0)
                              for plan in policy.meal_plans))


def production_blocker(world: "World", action: str, *, personal: bool = False) -> tuple[str, str] | None:
    policy = config(world)
    if policy is None:
        return None
    inputs, outputs, _ = _production(world, action)
    if not outputs:
        return None
    location = world.actor.location_id
    inn = world.scenario.village.residents[policy.innkeeper].work
    if location == inn and "meals" in outputs:
        plans = meal_requirements(world)
        if not any(_service_preparation_at(world, plan) - policy.cooking_lead_minutes
                   <= world.state.village.minute <= plan["due"]
                   for plan in plans):
            return "OUTSIDE_PREPARATION_WINDOW", "Cook near the next planned service, not all day."
    if production_batch_limit(world, action, personal=personal) == 0:
        return "DEMAND_MET", "Fresh stock and committed production cover accepted demand and reserve targets."
    if location == inn and "meals" in outputs and "bread" in inputs:
        from npc_sim import village_life
        required, fresh = village_life.overnight_breakfast_bread_reserve(world)
        if required:
            next_breakfast = next(plan["due"] for plan in meal_requirements(world)
                                   if plan["id"] == f"{world.state.village.minute // 1440 + 1}:breakfast")
            expiring = sum(lot.quantity for lot in world.state.village.stock_lots.get(inn, {}).get("bread", [])
                           if lot.expires_at is not None
                           and world.state.village.minute < lot.expires_at <= next_breakfast)
            available = fresh + expiring - required
            fish_for_due_supper = action == "village_cook_fish" and any(
                plan["id"].endswith(":supper")
                and plan["inputs"].get("fish", 0) > 0
                and _service_preparation_at(world, plan) - policy.cooking_lead_minutes
                    <= world.state.village.minute <= plan["due"]
                for plan in meal_requirements(world))
            if available < inputs["bread"] and not fish_for_due_supper:
                return ("BREAKFAST_BREAD_RESERVED",
                        "Keep tomorrow's fresh breakfast bread at the tavern; cook supper from surplus inputs.")
    reserves = policy.reserve_targets.get(location, {})
    economy = _state(world)
    accepted = any(order.status in COMMITTED and order.source == location and order.product in outputs
                   and order.loadable > 0 for order in (_personal_orders(world) if personal else economy.orders.values())) if economy else False
    for product, amount in inputs.items():
        if (product in reserves and not accepted and usable_stock(world, location, product,
                world.state.village.minute) - amount * production_batch_limit(world, action, personal=personal) < reserves[product]):
            return "RAW_MATERIAL_RESERVE", f"Preserve the configured {product} reserve; no accepted demand justifies conversion."
    if economy:
        for product in outputs:
            shelf = world.scenario.village.spoil_after.get(product)
            orders = [order for order in (_personal_orders(world) if personal else economy.orders.values()) if order.status in COMMITTED
                      and order.source == location and order.product == product and order.loadable]
            if shelf and orders and all(
                    world.state.village.minute + world.scenario.village.residents[world.actor_id].job.duration
                    + shelf <= order.required_fresh_until for order in orders):
                return "TOO_EARLY_FOR_FRESHNESS", f"Wait: newly produced {product} would expire before its ordered use."
    return None


def delivery_runs(world: "World", carrier: str | None = None) -> list[dict[str, Any]]:
    from npc_sim.village_services import foot_capacity
    from npc_sim import village_equipment, village_communication, village_logistics
    state, economy = world.state.village, _state(world)
    if economy is None:
        return []
    carrier = carrier or world.actor_id
    wagon = bool(state.wagon and state.wagon.driver == carrier)
    loads = state.wagon.loads if wagon else state.residents[carrier].shipments
    capacity = (village_equipment.transport_capacity(world, 6) if wagon else foot_capacity(world, carrier)) - sum(
        item.quantity for item in loads)
    location = village.resident_location(world, carrier)
    runs: dict[str, dict[str, Any]] = {}
    for order in sorted(economy.orders.values(), key=lambda order: order_priority(world, order)):
        if order.status not in LOADABLE or order.source != location or order.loadable <= 0:
            continue
        if village_logistics.enabled(world) and not village_communication.can_use_order(world, order):
            continue
        run = runs.setdefault(order.destination, {"destination": order.destination,
                              "goods": {}, "orders": {}, "capacity": max(0, capacity),
                              "delivery_fee": order.delivery_fee})
        remaining = capacity - sum(run["goods"].values())
        used_product = run["goods"].get(order.product, 0)
        amount = min(loadable_for_order(world, order), max(0, remaining),
                     max(0, usable_stock(world, location, order.product, order.required_fresh_until)
                         - policy_reserve(world, location, order.product) - used_product))
        if village_logistics.enabled(world):
            amount = min(amount, village_logistics.pickup_available(
                world, order, carrier, "wagon" if wagon else "foot"))
            try:
                village_logistics.load_parts(world, order, carrier, amount, "wagon" if wagon else "foot")
            except ValueError:
                continue
        if amount:
            run["goods"][order.product] = used_product + amount
            run["orders"][order.id] = amount
    result = [run for run in runs.values() if run["goods"]]
    if state.legacy is not None and carrier == world.actor_id:
        from npc_sim import village_legacy
        if any(state.legacy.chronicle[item.entry].lesson == "delivery"
               for item in village_legacy.active_lessons(world, carrier)):
            result.sort(key=lambda run: min(economy.orders[oid].deadline for oid in run["orders"]))
    return result


def _report(world: "World") -> dict[str, Any]:
    policy, economy = config(world), _state(world)
    if policy is None or economy is None:
        return {}
    state = world.state.village
    products: dict[str, dict[str, dict[str, int]]] = {}
    for entry in economy.movements:
        counts = products.setdefault(entry.location, {}).setdefault(entry.product, {})
        counts[entry.kind] = counts.get(entry.kind, 0) + entry.quantity
    inventory = {}
    for location, stock in state.stocks.items():
        inventory[location] = {product: {"remaining": amount,
            "usable_now": usable_stock(world, location, product, state.minute),
            "expires_before_next_service": max(0, amount - usable_stock(
                world, location, product, min((plan["due"] for plan in meal_requirements(world)),
                                              default=state.minute))),
            "inventory_value": amount * unit_price(world, product)}
            for product, amount in stock.items()}
    cash = {}
    for account, balance in state.coins.items():
        counts = {"gross_sales": 0, "purchases": 0, "delivery_fees_received": 0,
                  "delivery_fees_paid": 0, "subsidies_received": 0, "subsidies_paid": 0}
        for payment in economy.payments:
            if payment.kind in {"goods", "meal", "tea"}:
                if payment.payee == account:
                    counts["gross_sales"] += payment.amount
                if payment.payer == account:
                    counts["purchases"] += payment.amount
            elif payment.kind == "delivery_fee":
                if payment.payee == account:
                    counts["delivery_fees_received"] += payment.amount
                if payment.payer == account:
                    counts["delivery_fees_paid"] += payment.amount
            elif payment.kind == "subsidy":
                if payment.payee == account:
                    counts["subsidies_received"] += payment.amount
                if payment.payer == account:
                    counts["subsidies_paid"] += payment.amount
        cash[account] = {**counts, "balance": balance, "committed": commitments(world, account),
                         "net_cash_change": balance - economy.initial_coins.get(account, 0)}
    cargo = []
    carriers = [(rid, person.shipments) for rid, person in state.residents.items()]
    if state.wagon:
        carriers.append(("wagon", state.wagon.loads))
    for carrier, shipments in carriers:
        for shipment in shipments:
            cargo.append({"carrier": carrier, **shipment.model_dump(),
                          "inventory_value": shipment.quantity * unit_price(world, shipment.resource)})
    shortages = {location: {product: max(0, amount - usable_stock(world, location, product, state.minute))
                           for product, amount in targets.items()}
                 for location, targets in policy.reserve_targets.items()}
    return {"orders": [{**order.model_dump(), "remaining": order.remaining,
                         "loadable": loadable_for_order(world, order), "commitment": order.commitment}
                        for order in economy.orders.values()],
            "suggestions": suggestions(world), "meal_coverage": meal_requirements(world),
            "meal_supply_forecast": meal_supply_forecast(world),
            "delivery_runs": delivery_runs(world), "products": products, "inventory": inventory,
            "cargo": cargo, "cash": cash, "reserve_shortages": shortages,
            "production_targets": {location: production_targets(world, location) for location in state.stocks},
            "valuation_basis": "Current configured product unit prices; inventory value is not profit.",
            "overproduction": [{"location": location, "product": product, "surplus": amount - target}
                               for location, stock in state.stocks.items()
                               for product, amount in stock.items()
                               if (target := production_targets(world, location).get(product)) is not None
                               and amount > target]}


def observation(world: "World") -> dict[str, Any]:
    report = _report(world)
    if not report:
        return {}
    rid = world.actor_id
    policy = config(world)
    if policy is None:
        return {}
    base, state = village.context(world)
    wagon = state.wagon
    from npc_sim import village_communication
    if village_communication.enabled(world):
        report["orders"] = [{**order.model_dump(), "remaining": order.remaining,
                             "loadable": loadable_for_order(world, order),
                             "commitment": order.commitment} for order in _personal_orders(world)]
        report["suggestions"] = suggestions(world, personal=True)
        report["meal_supply_forecast"] = (meal_supply_forecast(world, personal=True)
                                          if rid == policy.innkeeper else [])
        report["delivery_runs"] = []
        report["production_targets"] = {}
        report["overproduction"] = []
        if rid in report["cash"]:
            report["cash"][rid]["committed"] = sum(
                order.commitment for order in _personal_orders(world) if order.buyer == rid)
        report["cargo"] = [item for item in report["cargo"] if item["carrier"] == rid or (
            item["carrier"] == "wagon" and wagon and wagon.driver == rid)]
    locations = ({world.actor.location_id} if village_communication.enabled(world)
                 else {world.actor.location_id, base.residents[rid].work})
    report["orders"] = [order for order in report["orders"] if rid in {order["buyer"], order["supplier"]}]
    visible_ids = {order["id"] for order in report["orders"]}
    for run in report["delivery_runs"]:
        run["orders"] = {oid: quantity for oid, quantity in run["orders"].items() if oid in visible_ids}
    for name in ("inventory", "products", "reserve_shortages", "production_targets"):
        report[name] = {location: values for location, values in report[name].items() if location in locations}
    report["cash"] = {rid: report["cash"][rid]} if rid in report["cash"] else {}
    report["cargo"] = [item for item in report["cargo"] if rid in {
        item["carrier"], item["buyer"], item["seller"]} or (
            item["carrier"] == "wagon" and wagon is not None and wagon.driver == rid)]
    report["overproduction"] = [item for item in report["overproduction"] if item["location"] in locations]
    if rid != policy.innkeeper:
        report["meal_coverage"] = []
        report["meal_supply_forecast"] = []
    else:
        if world.actor.location_id == base.residents[rid].work:
            report["meal_readiness"] = meal_readiness(world)
    if rid == policy.innkeeper and _food_policy(world):
        if village_communication.enabled(world):
            report["meal_delivery_forecast"] = [{"service": plan["id"], "due": plan["due"],
                "shortfall": max(0, plan["remaining_portions"] - plan["covered_portions"]),
                "blocker": ("Speak a tin-can request; acceptance and delivery still require real stock."
                            if village_communication.instant(world) else
                            "Check the bakery through a physical channel for stock and a confirmed order.")
                } for plan in meal_requirements(world)]
        else:
            report["meal_delivery_forecast"] = meal_delivery_forecast(world)
    if _food_policy(world):
        report["meal_delivery_actions"] = meal_delivery_actions(world)
    for request in report["suggestions"]:
        blocked = (_speaker_blocker(world, rid) if village_communication.instant(world)
                   else _conversation_blocker(world, request["supplier"]))
        request["order_availability"] = "blocked" if blocked else "available"
        request["order_reason"] = blocked[1] if blocked else None
        request["order_code"] = blocked[0] if blocked else None
    from npc_sim import village_research
    research = state.research
    known = set(research.known.get(rid, [])) if research else set()
    report["requestable_food"] = [
        {"product": product, "title": project.proposal.title, "supplier": project.owner,
         "price": unit_price(world, product)}
        for product, project in village_research.discoveries(world).items()
        if product in known and project.proposal.kind in {"food", "crop"} and project.owner != rid
        and project.owner in base.residents and project.location == base.residents[project.owner].work
        and project.location != base.residents[rid].work
    ]
    report["ordering_guidance"] = village_communication.guidance(world) if village_communication.enabled(world) else (
        "Planning alone places no orders. Find each supplier and speak face-to-face using "
        "village_plan_supplies with supplier, or village_propose_order. Suppliers respond "
        "separately to their own proposals; upstream input suggestions also require an in-person request.")
    report["public_work_materials"] = public_work_materials(world)
    return report


def monitor(world: "World") -> dict[str, Any]:
    """Flatten persistent accounting for the operator dashboard, not NPC knowledge."""
    report = _report(world)
    if not report:
        return {"orders": [], "products": [], "accounts": [], "public_works": []}
    policy = config(world)
    state = world.state.village
    orders = [{"id": order["id"], "buyer": order["buyer"], "seller": order["supplier"],
               "source": order["source"], "destination": order["destination"],
               "product": order["product"], "quantity": order["quantity"],
               "delivered": order["delivered_quantity"], "status": order["status"],
               "deadline": order["deadline"], "production_plan": order["production_plan"],
               "reason": order["reason"]} for order in report["orders"]]
    products = [{"location": location, "product": product, "quantity": values["remaining"],
                 "usable": values["usable_now"], "expiring": values["expires_before_next_service"],
                 "reserve": policy.reserve_targets.get(location, {}).get(product, 0)}
                for location, stock in report["inventory"].items() for product, values in stock.items()]
    accounts = []
    for owner, cash in report["cash"].items():
        locations = {resident.work for rid, resident in world.scenario.village.residents.items() if rid == owner}
        if owner == "iron-trader":
            locations.add("village-square")
        value = sum(stock["inventory_value"] for location in locations
                    for stock in report["inventory"].get(location, {}).values())
        value += sum(item["inventory_value"] for item in report["cargo"] if item["seller"] == owner)
        accounts.append({"owner": owner, "sales": cash["gross_sales"], "purchases": cash["purchases"],
                         "fees": cash["delivery_fees_received"] - cash["delivery_fees_paid"],
                         "subsidies": cash["subsidies_received"] - cash["subsidies_paid"],
                         "net_cash": cash["net_cash_change"], "inventory_value": value})
    public_works = []
    for project in policy.public_works:
        progress = world.state.village.economy.public_work_progress.get(project.id, {})
        public_works.append({"id": project.id, "title": project.title, "location": project.location,
                             "status": "completed" if project.id in world.state.village.economy.public_work_completed_at else "pending",
                             "materials": project.materials, "progress": progress,
                             "due": project.due_at, "workers": project.workers})
    return {"orders": orders, "products": products, "accounts": accounts,
            "public_works": public_works}


def actions(world: "World") -> list[dict[str, Any]]:
    from npc_sim import village_communication, village_research
    economy = _state(world)
    if config(world) is None or economy is None:
        return []
    base, state = village.context(world)
    result = []

    def add(verb: str, text: str, properties: dict[str, Any], *,
            required: list[str] | None = None, blocked: tuple[str, str] | None = None) -> None:
        result.append({"id": verb, "description": text, "targets": [],
                       "arguments_schema": {"type": "object", "properties": properties,
                                            "required": list(properties) if required is None else required,
                                            "additionalProperties": False},
                       "availability": "blocked" if blocked else "available",
                       "reason": blocked[1] if blocked else None})

    suppliers = sorted(set(base.residents) - {world.actor_id})
    supplier_products = {product: sorted(valid_suppliers(world, product) - {world.actor_id})
                         for product in village_research.prices(world)}
    nearby = [rid for rid in suppliers if rid in village.local_residents(world, world.actor.location_id)]
    ready = [rid for rid in nearby if _conversation_blocker(world, rid) is None]
    manual_blocked = (_speaker_blocker(world, world.actor_id) or (
        _conversation_blocker(world, nearby[0]) if nearby else (
            "OUT_OF_REACH", "Find a supplier and speak face-to-face; no supplier is here."))) if not ready else None
    if village_communication.instant(world):
        ready = suppliers
        manual_blocked = _speaker_blocker(world, world.actor_id)
    add("village_plan_supplies",
        ("Read demand suggestions; with supplier, send that resident a tin-can request immediately."
         if village_communication.instant(world) else
         "Read demand suggestions without ordering. With supplier, tell only that present supplier your planned requirements."),
        {"supplier": {"type": "string", "enum": suppliers}}, required=[],
        blocked=_speaker_blocker(world, world.actor_id))
    add("village_propose_order",
        ("Send a supplier a request immediately; the supplier accepts separately and delivery remains physical."
         if village_communication.instant(world) else
         "Tell a present, awake, available supplier the quantity, price and deadline; supplier accepts separately."),
        {"supplier": {"type": "string", "enum": suppliers},
         "product": {"type": "string", "enum": sorted(village_research.prices(world))},
         "quantity": {"type": "integer", "minimum": 1},
         "deadline": {"type": "integer", "minimum": state.minute},
         "required_fresh_until": {"type": "integer", "minimum": state.minute}},
        blocked=manual_blocked)
    order_schema = result[-1]["arguments_schema"]
    valid_pairs = [(product, ids) for product, ids in supplier_products.items() if ids]
    if valid_pairs:
        order_schema["allOf"] = [
            {"if": {"properties": {"product": {"const": product}}, "required": ["product"]},
             "then": {"properties": {"supplier": {"enum": ids}}}}
            for product, ids in valid_pairs
        ]
    for verb in ("village_accept_order", "village_reject_order", "village_defer_order", "village_cancel_order"):
        from npc_sim import village_communication
        ids = [order.id for order in economy.orders.values()
               if not (village_communication.enabled(world) and order.coordination_notice_id)
               if order.status in ACTIVE and (
                   order.buyer == world.actor_id if verb == "village_cancel_order" else (
                       order.supplier == world.actor_id and (
                           verb == "village_accept_order" or order.status != "accepted")))]
        if ids:
            blockers: dict[str, tuple[str, str] | None] = {}
            for oid in ids:
                order = economy.orders[oid]
                blocked = _speaker_blocker(world, world.actor_id) if verb != "village_cancel_order" else None
                if blocked is None and verb == "village_accept_order" and order.status != "accepted":
                    if state.minute > order.deadline:
                        blocked = "ORDER_OVERDUE", "The delivery deadline has passed."
                    elif order.deferred_until is not None and state.minute < order.deferred_until:
                        blocked = "ORDER_DEFERRED", "Wait until the explicit supplier deferral time."
                    elif (state.coins[order.buyer] - commitments(world, order.buyer)
                          < order.remaining * (order.price + order.delivery_fee)):
                        blocked = "INSUFFICIENT_COINS", "Buyer cannot fund goods and delivery fees."
                blockers[oid] = blocked
            ready_ids = [oid for oid in ids if blockers[oid] is None]
            blocked = None if ready_ids else blockers[ids[0]]
            ids = ready_ids or ids
            properties = {"order_id": {"type": "string", "enum": ids}}
            if verb == "village_defer_order":
                properties["until"] = {"type": "integer", "minimum": state.minute + 1}
            add(verb, "Respond separately to your own existing order; this does not create an upstream order.",
                properties, blocked=blocked)
    from npc_sim import village_firewood
    if village_firewood.enabled(world):
        late_ids = [order.id for order in economy.orders.values()
                    if order.product == "firewood" and order.buyer == world.actor_id
                    and state.minute > order.deadline and order.status != "fulfilled"
                    and (order.status in COMMITTED or order.status == "failed" and order.reason == "MISSED_DEADLINE")
                    and any(item.order_id == order.id for item in [
                        *state.residents[order.supplier].shipments,
                        *(state.wagon.loads if state.wagon else [])])]
        if late_ids:
            add("village_respond_late_fuel", "At the delivery site, accept or reject an overdue physical fuel shipment.",
                {"order_id": {"type": "string", "enum": late_ids}, "accept": {"type": "boolean"}},
                blocked=None if any(economy.orders[oid].destination == world.actor.location_id for oid in late_ids)
                else ("BUYER_NOT_AT_SITE", "Travel to the destination to decide."))
    person = state.residents[world.actor_id]
    if config(world) and config(world).public_crafts:
        recipe = next((item for item in config(world).public_crafts.values()
                       if item.supplier == world.actor_id), None)
        pending = [order for order in economy.orders.values()
                   if order.public_work and order.supplier == world.actor_id
                   and recipe and order.product == recipe.product and order.loadable
                   and order.status in {"accepted_planned", "blocked"}]
        add("village_public_craft",
            "Craft one low-priority town-funded batch for a civic project after ordinary commitments.",
            {}, required=[],
            blocked=None if pending else ("NO_PUBLIC_DEMAND", "No pending funded civic batch is available."))
        projects = [project.id for project in config(world).public_works
                    if world.actor_id in project.workers and project.location == world.actor.location_id
                    and project.id not in state.economy.public_work_completed_at]
        add("village_public_work", "Perform a timed civic construction batch at the assigned project site.",
            {"project": {"type": "string", "enum": projects}},
            blocked=None if projects else ("NO_PUBLIC_WORK", "No assigned civic project is available here."))
    if person.shipments or (state.wagon and state.wagon.driver == world.actor_id and state.wagon.loads):
        add("village_return_cargo", "Physically return unpaid cargo to its original supplier.",
            {"wagon": {"type": "boolean"}})
    return result
