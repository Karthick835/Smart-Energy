import csv
import html
import io
import json
import os
import random
import re
import statistics
import uuid
from collections import defaultdict
from copy import deepcopy
from datetime import datetime

from flask import Flask, Response, redirect, render_template, request, session, url_for

try:
    from pymongo import MongoClient
except ImportError:  # pragma: no cover - optional dependency
    MongoClient = None


app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "smart-bill-simulator-secret")


PREDEFINED_APPLIANCES = {
    "Air Conditioner": 1500,
    "Inverter AC": 1200,
    "Non-Inverter AC": 1700,
    "Fan": 75,
    "Heater": 2000,
    "Fridge": 180,
    "Washing Machine": 500,
    "Television": 120,
    "Microwave": 1200,
    "Lights": 20,
    "Water Pump": 750,
    "Laptop": 65,
}

SLABS = [
    {"limit": 100, "rate": 0.0},
    {"limit": 200, "rate": 2.25},
    {"limit": 500, "rate": 4.5},
    {"limit": None, "rate": 6.0},
]

SEASONAL_WEIGHTS = {
    "summer": {"ac": 1.2, "fan": 0.8, "heater": 0.2, "fridge": 0.9},
    "winter": {"heater": 1.2, "geyser": 1.0, "ac": 0.2, "fan": 0.4},
    "monsoon": {"fan": 0.9, "ac": 0.7, "heater": 0.5, "fridge": 0.8},
}

MODE_MULTIPLIERS = {"comfort": 1.15, "balanced": 1.0, "saving": 0.75}

INDUSTRIAL_TARIFF_DEFAULTS = {
    "peak_rate": 11.5,
    "offpeak_rate": 6.75,
    "demand_charge_rate": 420.0,
    "co2_factor": 0.82,
}

INDUSTRIAL_SEASONAL_WEIGHTS = {
    "summer": {"hvac": 1.25, "chiller": 1.2, "compressor": 0.9, "oven": 0.5},
    "winter": {"oven": 1.15, "press": 0.95, "hvac": 0.75, "chiller": 0.55},
    "monsoon": {"pump": 1.2, "packaging": 0.95, "compressor": 0.85, "hvac": 0.8},
}

INDUSTRIAL_MODE_MULTIPLIERS = {
    "production_first": 1.15,
    "balanced": 1.0,
    "efficiency_first": 0.8,
}

INDUSTRIAL_LOAD_FACTORS = {
    "Constant Load": (0.94, 1.06),
    "Variable Load": (0.72, 1.28),
}

INDUSTRIAL_RUNTIME_VARIATION = {
    "Constant Load": (-0.4, 0.8),
    "Variable Load": (-1.5, 2.0),
}

EFFICIENCY_MULTIPLIERS = {"High": 0.92, "Medium": 1.0, "Low": 1.12}
EFFICIENCY_SAVINGS = {"High": 0.03, "Medium": 0.08, "Low": 0.16}
HISTORY_FILE = os.path.join(app.root_path, "data", "industry_history.json")

mongo_client = None


def parse_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def clamp(number, minimum, maximum=None):
    if maximum is not None:
        number = min(number, maximum)
    return max(number, minimum)


def normalize_name(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def infer_power_from_type(name, appliance_type, presets=None):
    presets = presets or PREDEFINED_APPLIANCES
    for value in (appliance_type, name):
        normalized = normalize_name(value)
        for label, watts in presets.items():
            if normalized and normalized in normalize_name(label):
                return watts
    return None


def parse_appliances(form, presets=None):
    presets = presets or PREDEFINED_APPLIANCES
    names = form.getlist("appliance_name[]")
    powers = form.getlist("power_rating[]")
    hours = form.getlist("daily_hours[]")
    quantities = form.getlist("quantity[]")
    appliance_types = form.getlist("appliance_type[]")

    appliances = []
    for index, raw_name in enumerate(names):
        name = (raw_name or "").strip()
        if not name:
            continue

        appliance_type = (appliance_types[index] or "").strip()
        inferred_power = infer_power_from_type(name, appliance_type, presets)
        power_rating = parse_float(powers[index], inferred_power or 0)
        daily_hours = clamp(parse_float(hours[index], 0), 0.5)
        quantity = clamp(parse_int(quantities[index], 1), 1)

        appliances.append(
            {
                "id": f"appliance_{index}",
                "name": name,
                "appliance_type": appliance_type or "Standard",
                "power_rating": power_rating,
                "daily_hours": daily_hours,
                "quantity": quantity,
            }
        )
    return appliances


def parse_exceptional_usage(raw_text, appliances):
    exceptions = defaultdict(list)
    if not raw_text.strip():
        return exceptions

    appliance_map = {normalize_name(item["name"]): item["id"] for item in appliances}
    pattern = re.compile(
        r"^\s*([A-Za-z0-9\s\-_]+)\s*[:,-]\s*\+?(-?\d+(?:\.\d+)?)\s*[:,-]\s*(\d+)\s*$"
    )

    for chunk in raw_text.split(";"):
        if not chunk.strip():
            continue
        match = pattern.match(chunk.strip())
        if not match:
            continue
        appliance_name, extra_hours, extra_days = match.groups()
        appliance_key = normalize_name(appliance_name)
        appliance_id = appliance_map.get(appliance_key)
        if not appliance_id:
            continue

        exceptions[appliance_id].append(
            {
                "display_name": appliance_name.strip(),
                "extra_hours": parse_float(extra_hours, 0),
                "days": clamp(parse_int(extra_days, 0), 0),
            }
        )
    return exceptions


def parse_structured_exception_map(form, items, days_in_month, item_prefix):
    exceptions = defaultdict(list)
    enabled_values = form.getlist("exception_enabled_state[]")
    extra_hours_values = form.getlist("exception_extra_hours[]")
    specific_days_values = form.getlist("specific_days[]")

    for index, item in enumerate(items):
        enabled = enabled_values[index] if index < len(enabled_values) else "0"
        if enabled != "1":
            continue

        extra_hours = clamp(
            parse_float(extra_hours_values[index] if index < len(extra_hours_values) else 0, 0),
            0,
            12,
        )
        selected_days = parse_specific_days(
            specific_days_values[index] if index < len(specific_days_values) else "",
            days_in_month,
        )
        if not selected_days or extra_hours <= 0:
            continue

        exceptions[item["id"]].append(
            {
                "display_name": item["name"],
                "extra_hours": extra_hours,
                "days": len(selected_days),
                "specific_days": selected_days,
                "source": item_prefix,
            }
        )

    return exceptions


def choose_exception_days(days_in_month, needed_days, rng, specific_days=None):
    if specific_days:
        return sorted({day for day in specific_days if 0 <= day < days_in_month})
    if needed_days <= 0:
        return []
    needed_days = min(days_in_month, needed_days)
    return sorted(rng.sample(range(days_in_month), needed_days))


def summarize_exception_map(exception_map, breakdown_lookup):
    parts = []
    for item_id, entries in exception_map.items():
        item_name = breakdown_lookup.get(item_id, item_id)
        for entry in entries:
            days = entry.get("specific_days") or []
            day_text = ", ".join(str(day + 1) for day in days)
            parts.append(f"{item_name}: +{entry['extra_hours']}h on day(s) {day_text}")
    return "; ".join(parts)


def calculate_bill(units):
    remaining = units
    previous_limit = 0
    total = 0.0
    slab_breakdown = []

    for slab in SLABS:
        limit = slab["limit"]
        rate = slab["rate"]
        if remaining <= 0:
            break

        if limit is None:
            slab_units = remaining
        else:
            slab_units = min(remaining, limit - previous_limit)

        slab_cost = slab_units * rate
        total += slab_cost
        slab_breakdown.append(
            {
                "range": f"{previous_limit + 1}-{limit}" if limit else f">{previous_limit}",
                "units": round(slab_units, 2),
                "rate": rate,
                "cost": round(slab_cost, 2),
            }
        )
        remaining -= slab_units
        if limit is not None:
            previous_limit = limit

    return round(total, 2), slab_breakdown


def simulate_usage(appliances, days_in_month, exception_map, seed=None):
    rng = random.Random(seed if seed is not None else random.randint(1, 10**9))
    total_units = 0.0
    total_daily_units = []
    appliance_breakdown = []

    for appliance in appliances:
        daily_hours_profile = []
        daily_unit_profile = []
        selected_exception_days = []
        variation_profile = [round(rng.uniform(-2, 3), 3) for _ in range(days_in_month)]
        exceptional_schedule = []
        exception_days_lookup = defaultdict(float)

        for exception in exception_map.get(appliance["id"], []):
            designated_days = choose_exception_days(days_in_month, exception["days"], rng)
            if exception.get("specific_days"):
                designated_days = choose_exception_days(
                    days_in_month,
                    exception["days"],
                    rng,
                    specific_days=exception.get("specific_days"),
                )
            exceptional_schedule.append(
                {
                    "display_name": exception["display_name"],
                    "extra_hours": exception["extra_hours"],
                    "days": designated_days,
                }
            )
            selected_exception_days.extend(designated_days)
            for day in designated_days:
                exception_days_lookup[day] += exception["extra_hours"]

        for day in range(days_in_month):
            variation = variation_profile[day]
            day_hours = max(0.5, appliance["daily_hours"] + variation)
            extra_for_day = exception_days_lookup.get(day, 0.0)

            day_hours = max(0.5, day_hours + extra_for_day)
            units = (appliance["power_rating"] * day_hours * appliance["quantity"]) / 1000
            daily_hours_profile.append(round(day_hours, 2))
            daily_unit_profile.append(round(units, 3))

        appliance_units = round(sum(daily_unit_profile), 2)
        total_units += appliance_units
        appliance_breakdown.append(
            {
                **appliance,
                "monthly_units": appliance_units,
                "daily_hours_profile": daily_hours_profile,
                "daily_unit_profile": daily_unit_profile,
                "selected_exception_days": sorted(set(selected_exception_days)),
                "variation_profile": variation_profile,
                "exceptional_schedule": exceptional_schedule,
            }
        )

    for day in range(days_in_month):
        day_total = sum(item["daily_unit_profile"][day] for item in appliance_breakdown)
        total_daily_units.append(round(day_total, 3))

    bill, slab_breakdown = calculate_bill(total_units)
    return {
        "days_in_month": days_in_month,
        "total_units": round(total_units, 2),
        "bill": bill,
        "slab_breakdown": slab_breakdown,
        "appliance_breakdown": appliance_breakdown,
        "daily_totals": total_daily_units,
        "exception_map": exception_map,
    }


def get_appliance_priority(appliance_name, season, mode, seasonal_weights_map=None):
    normalized_name = appliance_name.lower()
    seasonal_weights_map = seasonal_weights_map or SEASONAL_WEIGHTS
    seasonal_weights = seasonal_weights_map.get(season, {})
    base_weight = 0.6

    for keyword, value in seasonal_weights.items():
        if keyword in normalized_name:
            base_weight = value
            break

    multiplier = MODE_MULTIPLIERS.get(mode, 1.0)
    return round(base_weight * multiplier, 3)


def rebuild_usage_with_adjustments(original_simulation, adjusted_hours):
    updated = deepcopy(original_simulation)
    total_units = 0.0
    daily_totals = [0.0 for _ in range(updated["days_in_month"])]

    for appliance in updated["appliance_breakdown"]:
        new_base_hours = adjusted_hours.get(appliance["id"], appliance["daily_hours"])
        appliance["optimized_daily_hours"] = round(new_base_hours, 2)
        exception_days_lookup = defaultdict(float)
        for exception in appliance.get("exceptional_schedule", []):
            for day in exception.get("days", []):
                exception_days_lookup[day] += exception.get("extra_hours", 0.0)

        new_daily_hours = []
        new_daily_units = []
        for index, variation in enumerate(appliance.get("variation_profile", [])):
            exception_extra = exception_days_lookup.get(index, 0.0)
            adjusted_day_hours = max(0.5, new_base_hours + variation + exception_extra)
            units = (appliance["power_rating"] * adjusted_day_hours * appliance["quantity"]) / 1000
            new_daily_hours.append(round(adjusted_day_hours, 2))
            new_daily_units.append(round(units, 3))

        appliance["optimized_unit_profile"] = new_daily_units
        appliance["optimized_hours_profile"] = new_daily_hours
        appliance["optimized_units"] = round(sum(new_daily_units), 2)
        total_units += appliance["optimized_units"]

        for day, units in enumerate(new_daily_units):
            daily_totals[day] += units

    updated["optimized_total_units"] = round(total_units, 2)
    updated["optimized_bill"], updated["optimized_slab_breakdown"] = calculate_bill(total_units)
    updated["optimized_daily_totals"] = [round(value, 3) for value in daily_totals]
    return updated


def optimize_usage(simulation, target_budget, season, mode, seasonal_weights_map=None):
    seasonal_weights_map = seasonal_weights_map or SEASONAL_WEIGHTS
    adjusted_hours = {
        item["id"]: item["daily_hours"] for item in simulation["appliance_breakdown"]
    }
    adjustments = []
    minimum_usage = 1.0

    prioritized_appliances = sorted(
        simulation["appliance_breakdown"],
        key=lambda item: get_appliance_priority(
            item["name"], season, mode, seasonal_weights_map
        ),
    )

    optimized = rebuild_usage_with_adjustments(simulation, adjusted_hours)
    iteration_guard = 0

    while optimized["optimized_bill"] > target_budget and iteration_guard < 1000:
        changed = False
        iteration_guard += 1

        for appliance in prioritized_appliances:
            appliance_id = appliance["id"]
            current_hours = adjusted_hours[appliance_id]
            if current_hours <= minimum_usage:
                continue

            priority = get_appliance_priority(
                appliance["name"], season, mode, seasonal_weights_map
            )
            reduction_step = 0.5 if priority < 0.8 else 0.25 if priority < 1.0 else 0.1
            new_hours = max(minimum_usage, round(current_hours - reduction_step, 2))
            if new_hours == current_hours:
                continue

            adjusted_hours[appliance_id] = new_hours
            optimized = rebuild_usage_with_adjustments(simulation, adjusted_hours)
            changed = True

            adjustments.append(
                {
                    "name": appliance["name"],
                    "from": round(current_hours, 2),
                    "to": round(new_hours, 2),
                    "priority": priority,
                }
            )

            if optimized["optimized_bill"] <= target_budget:
                break

        if not changed:
            break

    optimized["target_budget"] = target_budget
    optimized["budget_met"] = optimized["optimized_bill"] <= target_budget
    optimized["season"] = season
    optimized["mode"] = mode
    optimized["adjustments"] = compress_adjustments(adjustments)
    return optimized


def compress_adjustments(adjustments):
    if not adjustments:
        return []

    compressed = {}
    for item in adjustments:
        existing = compressed.get(item["name"])
        if not existing:
            compressed[item["name"]] = item.copy()
        else:
            existing["to"] = item["to"]
    return list(compressed.values())


def generate_insight(optimized_result):
    if optimized_result["budget_met"]:
        if optimized_result["mode"] == "comfort":
            return (
                "The optimizer protected comfort-heavy appliances first and trimmed lower-priority "
                "loads to bring the bill within budget."
            )
        if optimized_result["mode"] == "saving":
            return (
                "A saving-first strategy aggressively reduced lower-value usage while preserving "
                "minimum daily operation for every appliance."
            )
        return (
            "Balanced optimization spread reductions across lower-priority appliances while keeping "
            "seasonal essentials more stable."
        )
    return (
        "The target budget could not be fully met without dropping some appliances below the minimum "
        "usage limit, so the plan stops at the most practical savings point."
    )


def serialize_simulation(simulation):
    serializable = deepcopy(simulation)
    serializable["exception_map"] = dict(serializable["exception_map"])
    return serializable


def run_simulation(form, presets):
    appliances = parse_appliances(form, presets)
    days_in_month = clamp(parse_int(form.get("days_in_month"), 30), 1, 31)

    if not appliances:
        return None, ""

    exception_map = parse_structured_exception_map(form, appliances, days_in_month, "residential")
    if not exception_map:
        exceptional_usage = form.get("exceptional_usage", "")
        exception_map = parse_exceptional_usage(exceptional_usage, appliances)
    else:
        exceptional_usage = summarize_exception_map(
            exception_map, {item["id"]: item["name"] for item in appliances}
        )

    simulation = simulate_usage(
        appliances=appliances,
        days_in_month=days_in_month,
        exception_map=exception_map,
        seed=random.randint(1, 10**9),
    )
    return simulation, exceptional_usage


def parse_specific_days(raw_value, days_in_month):
    values = []
    for item in (raw_value or "").split(","):
        if not item.strip():
            continue
        parsed = clamp(parse_int(item.strip(), 0), 1, days_in_month)
        if parsed:
            values.append(parsed - 1)
    return sorted(set(values))


def parse_yes_no(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_industrial_machines(form, days_in_month):
    names = form.getlist("machine_name[]")
    powers = form.getlist("power_rating_kw[]")
    hours = form.getlist("operating_hours[]")
    quantities = form.getlist("quantity[]")
    load_types = form.getlist("load_type[]")
    efficiencies = form.getlist("efficiency_rating[]")
    peak_shares = form.getlist("peak_share[]")
    exceptional_enabled = form.getlist("exception_enabled_state[]")
    extra_hours = form.getlist("exception_extra_hours[]")
    specific_days = form.getlist("specific_days[]")

    machines = []
    for index, raw_name in enumerate(names):
        name = (raw_name or "").strip()
        if not name:
            continue

        power_kw = clamp(parse_float(powers[index], 0), 0.1)
        operating_hours = clamp(parse_float(hours[index], 8), 0.5, 24)
        quantity = clamp(parse_int(quantities[index], 1), 1)
        load_type = (load_types[index] or "Constant Load").strip()
        efficiency_rating = (efficiencies[index] or "Medium").strip()
        peak_share = clamp(parse_float(peak_shares[index], 50), 5, 95)

        exception_enabled = (
            exceptional_enabled[index] if index < len(exceptional_enabled) else "0"
        ) == "1"
        machine_specific_days = parse_specific_days(
            specific_days[index] if index < len(specific_days) else "",
            days_in_month,
        )

        exception = {
            "enabled": exception_enabled,
            "extra_hours": clamp(
                parse_float(extra_hours[index] if index < len(extra_hours) else 0, 0), 0, 12
            ),
            "specific_days": machine_specific_days,
        }

        machines.append(
            {
                "id": f"machine_{index}",
                "name": name,
                "power_kw": round(power_kw, 2),
                "operating_hours": round(operating_hours, 2),
                "quantity": quantity,
                "load_type": load_type,
                "efficiency_rating": efficiency_rating,
                "peak_share": round(peak_share / 100, 3),
                "exception": exception,
            }
        )
    return machines


def build_industrial_machine(
    machine_id,
    name,
    power_kw,
    operating_hours,
    quantity,
    load_type,
    efficiency_rating,
    peak_share_percent,
    exception_enabled=False,
    extra_hours=0,
    selected_days=None,
):
    selected_days = selected_days or []
    return {
        "id": machine_id,
        "name": (name or "").strip(),
        "power_kw": round(clamp(parse_float(power_kw, 0), 0.1), 2),
        "operating_hours": round(clamp(parse_float(operating_hours, 8), 0.5, 24), 2),
        "quantity": clamp(parse_int(quantity, 1), 1),
        "load_type": (load_type or "Constant Load").strip() or "Constant Load",
        "efficiency_rating": (efficiency_rating or "Medium").strip() or "Medium",
        "peak_share": round(clamp(parse_float(peak_share_percent, 50), 5, 95) / 100, 3),
        "exception": {
            "enabled": bool(exception_enabled),
            "extra_hours": clamp(parse_float(extra_hours, 0), 0, 12),
            "specific_days": parse_specific_days(",".join(str(day) for day in selected_days), 31),
        },
    }


def parse_industrial_tariff(form):
    return {
        "peak_rate": round(clamp(parse_float(form.get("peak_rate"), 11.5), 0.1), 2),
        "offpeak_rate": round(clamp(parse_float(form.get("offpeak_rate"), 6.75), 0.1), 2),
        "demand_charge_rate": round(
            clamp(parse_float(form.get("demand_charge_rate"), 420), 0.0), 2
        ),
        "co2_factor": round(clamp(parse_float(form.get("co2_factor"), 0.82), 0.01), 3),
    }


def parse_industrial_context(form):
    days_in_month = clamp(parse_int(form.get("days_in_month"), 30), 1, 31)
    return {
        "facility_name": (form.get("facility_name") or "Unnamed Facility").strip(),
        "industry_type": (form.get("industry_type") or "General Manufacturing").strip(),
        "days_in_month": days_in_month,
    }


def parse_industrial_csv(file_storage, days_in_month):
    if not file_storage or not file_storage.filename:
        return []

    content = file_storage.stream.read().decode("utf-8-sig")
    file_storage.stream.seek(0)
    reader = csv.DictReader(io.StringIO(content))
    machines = []

    for index, row in enumerate(reader):
        name = (row.get("machine_name") or row.get("application_name") or "").strip()
        if not name:
            continue

        selected_days = parse_specific_days(row.get("selected_days", ""), days_in_month)
        machines.append(
            {
                "id": f"machine_{index}",
                "name": name,
                "power_kw": round(clamp(parse_float(row.get("power_rating_kw"), 0), 0.1), 2),
                "operating_hours": round(
                    clamp(parse_float(row.get("operating_hours"), 8), 0.5, 24), 2
                ),
                "quantity": clamp(parse_int(row.get("quantity"), 1), 1),
                "load_type": (row.get("load_type") or "Constant Load").strip() or "Constant Load",
                "efficiency_rating": (row.get("efficiency_rating") or "Medium").strip()
                or "Medium",
                "peak_share": round(
                    clamp(parse_float(row.get("peak_share"), 50), 5, 95) / 100, 3
                ),
                "exception": {
                    "enabled": parse_yes_no(row.get("exception_enabled")),
                    "extra_hours": clamp(parse_float(row.get("exception_extra_hours"), 0), 0, 12),
                    "specific_days": selected_days,
                },
            }
        )
    return machines


def build_template_csv():
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "machine_name",
            "power_rating_kw",
            "operating_hours",
            "quantity",
            "load_type",
            "efficiency_rating",
            "peak_share",
            "exception_enabled",
            "exception_extra_hours",
            "selected_days",
        ]
    )
    writer.writerow(
        [
            "HVAC System",
            "22",
            "18",
            "1",
            "Constant Load",
            "Medium",
            "55",
            "Yes",
            "2",
            "1,7,8,9,10,11",
        ]
    )
    writer.writerow(
        [
            "CNC Machine",
            "15",
            "12",
            "2",
            "Variable Load",
            "Low",
            "65",
            "No",
            "0",
            "",
        ]
    )
    return buffer.getvalue()


def build_excel_html(record):
    simulation = record["simulation"]
    analysis = record["analysis"]
    optimized = record.get("optimized")
    optimization_analysis = record.get("optimization_analysis")
    context = simulation["context"]

    def table(headers, rows):
        head_html = "".join(f"<th>{html.escape(str(item))}</th>" for item in headers)
        body = []
        for row in rows:
            body.append(
                "<tr>" + "".join(f"<td>{html.escape(str(item))}</td>" for item in row) + "</tr>"
            )
        return (
            "<table border='1' cellspacing='0' cellpadding='6'>"
            f"<thead><tr>{head_html}</tr></thead><tbody>{''.join(body)}</tbody></table>"
        )

    machine_rows = [
        [
            item["name"],
            item["power_kw"],
            item["operating_hours"],
            item["quantity"],
            item["load_type"],
            item["efficiency_rating"],
            item["peak_share_percent"],
            item["monthly_units"],
            item["monthly_energy_cost"],
            item["exception"]["extra_hours"],
            ", ".join(str(day) for day in item["exception_days"]),
        ]
        for item in simulation["machine_breakdown"]
    ]

    breakdown_rows = [
        [item["machine"], item["units"], item["percentage"]]
        for item in analysis["breakdown"]
    ]

    suggestion_rows = [
        [
            item["machine"],
            item["action"],
            item.get("cost_savings", ""),
            item.get("co2_reduction", ""),
            item.get("recommended_reduction_hours", ""),
        ]
        for item in analysis["suggestions"]
    ]

    summary_rows = [
        ["Facility Name", context["facility_name"]],
        ["Industry Type", context["industry_type"]],
        ["Billing Days", simulation["days_in_month"]],
        ["Total Units (kWh)", simulation["total_units"]],
        ["Peak Units (kWh)", simulation["peak_units"]],
        ["Off-Peak Units (kWh)", simulation["offpeak_units"]],
        ["Energy Cost (Rs.)", simulation["energy_cost"]],
        ["Demand Charge (Rs.)", simulation["demand_charge"]],
        ["Total Cost (Rs.)", simulation["total_cost"]],
        ["CO2 Emission (kg)", analysis["carbon"]["co2_emission"]],
    ]

    optimized_section = ""
    if optimized:
        optimized_rows = [
            ["Target Budget (Rs.)", optimized["target_budget"]],
            ["Optimized Total Cost (Rs.)", optimized["optimized_total_cost"]],
            ["Optimized Units (kWh)", optimized["optimized_total_units"]],
            ["Optimized Max Demand (kW)", optimized["optimized_max_demand_kw"]],
            ["Budget Met", "Yes" if optimized["budget_met"] else "No"],
            [
                "CO2 Saved (kg)",
                optimization_analysis["carbon"]["co2_saved"] if optimization_analysis else "",
            ],
        ]
        optimized_section = (
            "<h2>Optimized Scenario</h2>"
            + table(["Metric", "Value"], optimized_rows)
        )

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
body {{ font-family: Arial, sans-serif; padding: 24px; }}
h1, h2 {{ color: #12344d; }}
table {{ margin-bottom: 24px; border-collapse: collapse; }}
th {{ background: #12344d; color: white; }}
td, th {{ min-width: 120px; }}
</style>
</head>
<body>
<h1>Industrial Energy Intelligence Export</h1>
{table(["Metric", "Value"], summary_rows)}
<h2>Machine Inputs and Simulation Output</h2>
{table(["Machine","Power kW","Hours/Day","Qty","Load Type","Efficiency","Peak %","Monthly Units","Monthly Cost","Extra Hours","Exceptional Days"], machine_rows)}
<h2>Energy Breakdown</h2>
{table(["Machine","Units","Usage %"], breakdown_rows)}
<h2>Optimization Suggestions</h2>
{table(["Machine","Action","Cost Savings","CO2 Reduction","Suggested Hour Reduction"], suggestion_rows)}
{optimized_section}
</body>
</html>"""


def format_percent(value):
    return round(value * 100, 1)


def industrial_machine_priority(machine, season, mode):
    seasonal = INDUSTRIAL_SEASONAL_WEIGHTS.get(season, {})
    base_weight = {"Constant Load": 0.95, "Variable Load": 0.75}.get(
        machine["load_type"], 0.8
    )
    for keyword, value in seasonal.items():
        if keyword in machine["name"].lower():
            base_weight = value
            break

    efficiency_adjustment = {"High": 0.12, "Medium": 0.0, "Low": -0.18}.get(
        machine["efficiency_rating"], 0.0
    )
    multiplier = INDUSTRIAL_MODE_MULTIPLIERS.get(mode, 1.0)
    return round((base_weight + efficiency_adjustment) * multiplier, 3)


def simulate_industrial_usage(context, machines, tariff_config, seed=None):
    rng = random.Random(seed if seed is not None else random.randint(1, 10**9))
    days_in_month = context["days_in_month"]
    machine_breakdown = []
    daily_totals = []
    total_units = 0.0
    peak_units_total = 0.0
    offpeak_units_total = 0.0
    max_demand_kw = 0.0

    for machine in machines:
        runtime_variations = []
        load_factor_profile = []
        daily_hours_profile = []
        daily_units_profile = []
        peak_units_profile = []
        offpeak_units_profile = []
        effective_kw_profile = []

        exception = machine["exception"]
        if exception["enabled"]:
            exception_days = choose_exception_days(
                days_in_month,
                len(exception["specific_days"]),
                rng,
                specific_days=exception["specific_days"],
            )
        else:
            exception_days = []
        exception_lookup = {
            day: exception["extra_hours"] for day in exception_days
        }

        for day in range(days_in_month):
            runtime_variation = round(
                rng.uniform(*INDUSTRIAL_RUNTIME_VARIATION[machine["load_type"]]), 3
            )
            runtime_variations.append(runtime_variation)

            load_factor = clamp(
                rng.uniform(*INDUSTRIAL_LOAD_FACTORS[machine["load_type"]])
                * EFFICIENCY_MULTIPLIERS[machine["efficiency_rating"]],
                0.6,
                1.5,
            )
            load_factor_profile.append(round(load_factor, 3))

            day_hours = clamp(
                machine["operating_hours"] + runtime_variation + exception_lookup.get(day, 0.0),
                0.5,
                24,
            )
            effective_kw = round(machine["power_kw"] * machine["quantity"] * load_factor, 3)
            peak_hours = round(day_hours * machine["peak_share"], 3)
            offpeak_hours = round(max(0.0, day_hours - peak_hours), 3)
            peak_units = round(effective_kw * peak_hours, 3)
            offpeak_units = round(effective_kw * offpeak_hours, 3)
            daily_units = round(peak_units + offpeak_units, 3)
            demand_kw = round(effective_kw * (0.95 if peak_hours else 0.65), 3)

            daily_hours_profile.append(round(day_hours, 2))
            peak_units_profile.append(peak_units)
            offpeak_units_profile.append(offpeak_units)
            daily_units_profile.append(daily_units)
            effective_kw_profile.append(effective_kw)

            max_demand_kw = max(max_demand_kw, demand_kw)

        machine_peak_units = round(sum(peak_units_profile), 2)
        machine_offpeak_units = round(sum(offpeak_units_profile), 2)
        machine_total_units = round(machine_peak_units + machine_offpeak_units, 2)
        machine_energy_cost = round(
            machine_peak_units * tariff_config["peak_rate"]
            + machine_offpeak_units * tariff_config["offpeak_rate"],
            2,
        )

        total_units += machine_total_units
        peak_units_total += machine_peak_units
        offpeak_units_total += machine_offpeak_units

        machine_breakdown.append(
            {
                **machine,
                "peak_share_percent": format_percent(machine["peak_share"]),
                "runtime_variations": runtime_variations,
                "load_factor_profile": load_factor_profile,
                "effective_kw_profile": effective_kw_profile,
                "daily_hours_profile": daily_hours_profile,
                "daily_units_profile": daily_units_profile,
                "peak_units_profile": peak_units_profile,
                "offpeak_units_profile": offpeak_units_profile,
                "exception_days": [day + 1 for day in exception_days],
                "monthly_units": machine_total_units,
                "peak_units": machine_peak_units,
                "offpeak_units": machine_offpeak_units,
                "monthly_energy_cost": machine_energy_cost,
            }
        )

    for day in range(days_in_month):
        peak_day = round(sum(item["peak_units_profile"][day] for item in machine_breakdown), 3)
        offpeak_day = round(
            sum(item["offpeak_units_profile"][day] for item in machine_breakdown), 3
        )
        daily_totals.append(
            {
                "day": day + 1,
                "peak_units": peak_day,
                "offpeak_units": offpeak_day,
                "total_units": round(peak_day + offpeak_day, 3),
            }
        )

    energy_cost = round(
        peak_units_total * tariff_config["peak_rate"]
        + offpeak_units_total * tariff_config["offpeak_rate"],
        2,
    )
    demand_charge = round(max_demand_kw * tariff_config["demand_charge_rate"], 2)
    total_cost = round(energy_cost + demand_charge, 2)

    return {
        "context": context,
        "generated_at": datetime.utcnow().isoformat(),
        "tariff_config": tariff_config,
        "days_in_month": days_in_month,
        "machine_breakdown": machine_breakdown,
        "daily_totals": daily_totals,
        "total_units": round(total_units, 2),
        "peak_units": round(peak_units_total, 2),
        "offpeak_units": round(offpeak_units_total, 2),
        "energy_cost": energy_cost,
        "demand_charge": demand_charge,
        "max_demand_kw": round(max_demand_kw, 2),
        "total_cost": total_cost,
    }


def energy_consumption_breakdown(simulation):
    total_units = simulation["total_units"] or 1
    return [
        {
            "machine": item["name"],
            "units": item["monthly_units"],
            "percentage": round((item["monthly_units"] / total_units) * 100, 2),
        }
        for item in sorted(
            simulation["machine_breakdown"], key=lambda row: row["monthly_units"], reverse=True
        )
    ]


def carbon_emission_analysis(simulation, optimized=None):
    factor = simulation["tariff_config"]["co2_factor"]
    current_emission = round(simulation["total_units"] * factor, 2)
    optimized_units = optimized["optimized_total_units"] if optimized else simulation["total_units"]
    optimized_emission = round(optimized_units * factor, 2)
    return {
        "total_units": simulation["total_units"],
        "co2_emission": current_emission,
        "co2_saved": round(max(0.0, current_emission - optimized_emission), 2),
        "co2_factor": factor,
    }


def build_optimization_suggestions(simulation):
    suggestions = []
    peak_delta = simulation["tariff_config"]["peak_rate"] - simulation["tariff_config"]["offpeak_rate"]

    for machine in sorted(
        simulation["machine_breakdown"], key=lambda row: row["monthly_energy_cost"], reverse=True
    ):
        if machine["peak_units"] > machine["offpeak_units"]:
            shiftable_units = machine["peak_units"] * 0.2
            suggestions.append(
                {
                    "machine": machine["name"],
                    "action": "shift_to_off_peak",
                    "cost_savings": round(shiftable_units * peak_delta, 2),
                    "co2_reduction": round(shiftable_units * simulation["tariff_config"]["co2_factor"] * 0.06, 2),
                }
            )

        if machine["load_type"] == "Variable Load" and machine["operating_hours"] > 8:
            suggestions.append(
                {
                    "machine": machine["name"],
                    "action": "reduce_runtime",
                    "recommended_reduction_hours": round(min(2.0, machine["operating_hours"] * 0.15), 2),
                    "cost_savings": round(machine["monthly_energy_cost"] * 0.08, 2),
                    "co2_reduction": round(machine["monthly_units"] * simulation["tariff_config"]["co2_factor"] * 0.08, 2),
                }
            )

    return suggestions[:6]


def build_efficiency_analysis(simulation):
    analysis = []
    for machine in simulation["machine_breakdown"]:
        if machine["efficiency_rating"] == "High":
            continue
        savings_ratio = EFFICIENCY_SAVINGS[machine["efficiency_rating"]]
        analysis.append(
            {
                "machine": machine["name"],
                "efficiency_status": machine["efficiency_rating"].lower(),
                "upgrade_recommendation": f"High-efficiency replacement for {machine['name']}",
                "expected_savings": round(machine["monthly_energy_cost"] * savings_ratio, 2),
            }
        )
    return analysis[:6]


def build_predictive_maintenance_insights(simulation):
    insights = []
    for machine in simulation["machine_breakdown"]:
        daily_units = machine["daily_units_profile"]
        average = statistics.mean(daily_units) if daily_units else 0
        deviation = statistics.pstdev(daily_units) if len(daily_units) > 1 else 0
        benchmark = machine["power_kw"] * machine["quantity"] * machine["operating_hours"]

        if average > benchmark * 1.18 or deviation > average * 0.3:
            insights.append(
                {
                    "machine": machine["name"],
                    "status": "abnormal_usage_detected",
                    "suggestion": "Check maintenance and calibration. Energy draw is higher or more volatile than the operating baseline.",
                }
            )
    return insights[:5]


def assemble_industrial_analysis(simulation, optimized=None):
    return {
        "breakdown": energy_consumption_breakdown(simulation),
        "carbon": carbon_emission_analysis(simulation, optimized),
        "suggestions": build_optimization_suggestions(simulation),
        "efficiency": build_efficiency_analysis(simulation),
        "maintenance": build_predictive_maintenance_insights(simulation),
    }


def rebuild_industrial_usage_with_adjustments(original_simulation, adjusted_config):
    updated = deepcopy(original_simulation)
    daily_totals = []
    total_units = 0.0
    peak_units_total = 0.0
    offpeak_units_total = 0.0
    max_demand_kw = 0.0

    for machine in updated["machine_breakdown"]:
        config = adjusted_config.get(machine["id"], {})
        new_hours = config.get("operating_hours", machine["operating_hours"])
        new_peak_share = config.get("peak_share", machine["peak_share"])

        optimized_daily_hours = []
        optimized_daily_units = []
        optimized_peak_units = []
        optimized_offpeak_units = []

        exception_lookup = {
            day - 1: machine["exception"]["extra_hours"] for day in machine.get("exception_days", [])
        }

        for day, runtime_variation in enumerate(machine["runtime_variations"]):
            day_hours = clamp(
                new_hours + runtime_variation + exception_lookup.get(day, 0.0), 0.5, 24
            )
            effective_kw = machine["effective_kw_profile"][day]
            peak_hours = round(day_hours * new_peak_share, 3)
            offpeak_hours = round(max(0.0, day_hours - peak_hours), 3)
            peak_units = round(effective_kw * peak_hours, 3)
            offpeak_units = round(effective_kw * offpeak_hours, 3)
            daily_units = round(peak_units + offpeak_units, 3)
            demand_kw = round(effective_kw * (0.95 if peak_hours else 0.65), 3)

            optimized_daily_hours.append(round(day_hours, 2))
            optimized_peak_units.append(peak_units)
            optimized_offpeak_units.append(offpeak_units)
            optimized_daily_units.append(daily_units)
            max_demand_kw = max(max_demand_kw, demand_kw)

        machine["optimized_operating_hours"] = round(new_hours, 2)
        machine["optimized_peak_share"] = round(new_peak_share, 3)
        machine["optimized_peak_share_percent"] = format_percent(new_peak_share)
        machine["optimized_hours_profile"] = optimized_daily_hours
        machine["optimized_peak_units_profile"] = optimized_peak_units
        machine["optimized_offpeak_units_profile"] = optimized_offpeak_units
        machine["optimized_units_profile"] = optimized_daily_units
        machine["optimized_units"] = round(sum(optimized_daily_units), 2)
        machine["optimized_peak_units"] = round(sum(optimized_peak_units), 2)
        machine["optimized_offpeak_units"] = round(sum(optimized_offpeak_units), 2)
        machine["optimized_energy_cost"] = round(
            machine["optimized_peak_units"] * updated["tariff_config"]["peak_rate"]
            + machine["optimized_offpeak_units"] * updated["tariff_config"]["offpeak_rate"],
            2,
        )

        total_units += machine["optimized_units"]
        peak_units_total += machine["optimized_peak_units"]
        offpeak_units_total += machine["optimized_offpeak_units"]

    for day in range(updated["days_in_month"]):
        peak_day = round(
            sum(item["optimized_peak_units_profile"][day] for item in updated["machine_breakdown"]),
            3,
        )
        offpeak_day = round(
            sum(item["optimized_offpeak_units_profile"][day] for item in updated["machine_breakdown"]),
            3,
        )
        daily_totals.append(
            {
                "day": day + 1,
                "peak_units": peak_day,
                "offpeak_units": offpeak_day,
                "total_units": round(peak_day + offpeak_day, 3),
            }
        )

    optimized_energy_cost = round(
        peak_units_total * updated["tariff_config"]["peak_rate"]
        + offpeak_units_total * updated["tariff_config"]["offpeak_rate"],
        2,
    )
    optimized_demand_charge = round(
        max_demand_kw * updated["tariff_config"]["demand_charge_rate"], 2
    )

    updated["optimized_daily_totals"] = daily_totals
    updated["optimized_total_units"] = round(total_units, 2)
    updated["optimized_peak_units"] = round(peak_units_total, 2)
    updated["optimized_offpeak_units"] = round(offpeak_units_total, 2)
    updated["optimized_max_demand_kw"] = round(max_demand_kw, 2)
    updated["optimized_energy_cost"] = optimized_energy_cost
    updated["optimized_demand_charge"] = optimized_demand_charge
    updated["optimized_total_cost"] = round(optimized_energy_cost + optimized_demand_charge, 2)
    return updated


def optimize_industrial_usage(simulation, target_budget, season, mode):
    adjusted_config = {
        item["id"]: {
            "operating_hours": item["operating_hours"],
            "peak_share": item["peak_share"],
        }
        for item in simulation["machine_breakdown"]
    }
    adjustments = []
    prioritized = sorted(
        simulation["machine_breakdown"],
        key=lambda item: industrial_machine_priority(item, season, mode),
    )
    optimized = rebuild_industrial_usage_with_adjustments(simulation, adjusted_config)
    iteration_guard = 0

    while optimized["optimized_total_cost"] > target_budget and iteration_guard < 500:
        changed = False
        iteration_guard += 1

        for machine in prioritized:
            config = adjusted_config[machine["id"]]
            minimum_hours = max(2.0, round(machine["operating_hours"] * 0.55, 2))
            priority = industrial_machine_priority(machine, season, mode)

            if config["peak_share"] > 0.22:
                new_peak_share = round(max(0.22, config["peak_share"] - 0.05), 3)
                if new_peak_share != config["peak_share"]:
                    adjustments.append(
                        {
                            "machine": machine["name"],
                            "action": "shift_to_off_peak",
                            "from_peak_share": format_percent(config["peak_share"]),
                            "to_peak_share": format_percent(new_peak_share),
                            "priority": priority,
                        }
                    )
                    config["peak_share"] = new_peak_share
                    optimized = rebuild_industrial_usage_with_adjustments(simulation, adjusted_config)
                    changed = True
            elif config["operating_hours"] > minimum_hours:
                step = 1.0 if machine["efficiency_rating"] == "Low" else 0.5
                new_hours = round(max(minimum_hours, config["operating_hours"] - step), 2)
                if new_hours != config["operating_hours"]:
                    adjustments.append(
                        {
                            "machine": machine["name"],
                            "action": "reduce_runtime",
                            "from_hours": round(config["operating_hours"], 2),
                            "to_hours": new_hours,
                            "priority": priority,
                        }
                    )
                    config["operating_hours"] = new_hours
                    optimized = rebuild_industrial_usage_with_adjustments(simulation, adjusted_config)
                    changed = True

            if optimized["optimized_total_cost"] <= target_budget:
                break

        if not changed:
            break

    optimized["target_budget"] = target_budget
    optimized["budget_met"] = optimized["optimized_total_cost"] <= target_budget
    optimized["season"] = season
    optimized["mode"] = mode
    optimized["adjustments"] = compress_industrial_adjustments(adjustments)
    return optimized


def compress_industrial_adjustments(adjustments):
    if not adjustments:
        return []

    compressed = {}
    for item in adjustments:
        key = (item["machine"], item["action"])
        existing = compressed.get(key)
        if not existing:
            compressed[key] = item.copy()
            continue

        if item["action"] == "shift_to_off_peak":
            existing["to_peak_share"] = item["to_peak_share"]
        elif item["action"] == "reduce_runtime":
            existing["to_hours"] = item["to_hours"]

    return list(compressed.values())


def get_history_backend():
    if MongoClient and os.getenv("MONGO_URI"):
        return "mongodb"
    return "local"


def get_mongo_collection():
    global mongo_client
    if not MongoClient or not os.getenv("MONGO_URI"):
        return None
    if mongo_client is None:
        mongo_client = MongoClient(os.getenv("MONGO_URI"))
    database_name = os.getenv("MONGO_DB_NAME", "smart_energy")
    collection_name = os.getenv("MONGO_COLLECTION", "industrial_runs")
    return mongo_client[database_name][collection_name]


def ensure_history_store():
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    if not os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "w", encoding="utf-8") as handle:
            json.dump([], handle)


def load_local_history():
    ensure_history_store()
    with open(HISTORY_FILE, "r", encoding="utf-8") as handle:
        rows = json.load(handle)

    updated = False
    for row in rows:
        if not row.get("run_id"):
            row["run_id"] = str(uuid.uuid4())
            updated = True

    if updated:
        save_local_history(rows)

    return rows


def save_local_history(rows):
    ensure_history_store()
    with open(HISTORY_FILE, "w", encoding="utf-8") as handle:
        json.dump(rows, handle, indent=2)


def upsert_industry_run(document):
    payload = deepcopy(document)
    payload["updated_at"] = datetime.utcnow().isoformat()
    if not payload.get("run_id"):
        payload["run_id"] = str(uuid.uuid4())

    collection = get_mongo_collection()
    if collection is not None:
        collection.replace_one({"run_id": payload["run_id"]}, payload, upsert=True)
        return payload["run_id"], "mongodb"

    rows = load_local_history()
    for index, existing in enumerate(rows):
        if existing["run_id"] == payload["run_id"]:
            rows[index] = payload
            break
    else:
        rows.append(payload)
    save_local_history(rows)
    return payload["run_id"], "local"


def list_industry_runs(limit=20):
    collection = get_mongo_collection()
    if collection is not None:
        rows = list(collection.find({}, {"_id": 0}).sort("updated_at", -1).limit(limit))
    else:
        rows = sorted(load_local_history(), key=lambda row: row.get("updated_at", ""), reverse=True)[
            :limit
        ]
    return rows


def fetch_industry_run(run_id):
    collection = get_mongo_collection()
    if collection is not None:
        return collection.find_one({"run_id": run_id}, {"_id": 0})
    for row in load_local_history():
        if row["run_id"] == run_id:
            return row
    return None


def build_industry_record(simulation, analysis, optimized=None, optimization_analysis=None):
    return {
        "run_id": None,
        "created_at": datetime.utcnow().isoformat(),
        "platform": "AI-Powered Industrial Energy Intelligence Platform",
        "history_backend": get_history_backend(),
        "simulation": simulation,
        "analysis": analysis,
        "optimized": optimized,
        "optimization_analysis": optimization_analysis,
    }


def pdf_escape(value):
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_simple_pdf(lines):
    sanitized = [pdf_escape(str(line))[:110] for line in lines]
    content_lines = ["BT", "/F1 11 Tf", "40 790 Td", "14 TL"]
    for index, line in enumerate(sanitized):
        if index == 0:
            content_lines.append(f"({line}) Tj")
        else:
            content_lines.append("T*")
            content_lines.append(f"({line}) Tj")
    content_lines.append("ET")
    content = "\n".join(content_lines).encode("latin-1", errors="replace")

    objects = []
    objects.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    objects.append(b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n")
    objects.append(
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
    )
    objects.append(
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
    )
    objects.append(
        f"5 0 obj << /Length {len(content)} >> stream\n".encode("latin-1")
        + content
        + b"\nendstream endobj\n"
    )

    pdf = io.BytesIO()
    pdf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(pdf.tell())
        pdf.write(obj)
    xref_start = pdf.tell()
    pdf.write(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    pdf.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.write(f"{offset:010d} 00000 n \n".encode("latin-1"))
    pdf.write(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF".encode(
            "latin-1"
        )
    )
    return pdf.getvalue()


def build_report_lines(record):
    simulation = record["simulation"]
    optimized = record.get("optimized")
    analysis = record["analysis"]
    context = simulation["context"]
    lines = [
        "AI-Powered Industrial Energy Intelligence Platform",
        f"Facility: {context['facility_name']}",
        f"Industry Type: {context['industry_type']}",
        f"Billing Days: {simulation['days_in_month']}",
        f"Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        "Energy Summary",
        f"Total Units: {simulation['total_units']} kWh",
        f"Peak Units: {simulation['peak_units']} kWh",
        f"Off-Peak Units: {simulation['offpeak_units']} kWh",
        f"Energy Cost: Rs. {simulation['energy_cost']}",
        f"Demand Charge: Rs. {simulation['demand_charge']}",
        f"Total Cost: Rs. {simulation['total_cost']}",
        "",
        "Carbon Impact",
        f"Emission Factor: {analysis['carbon']['co2_factor']} kg CO2/kWh",
        f"CO2 Emission: {analysis['carbon']['co2_emission']} kg",
        f"CO2 Saved: {analysis['carbon']['co2_saved']} kg",
        "",
        "Top Machines",
    ]
    for item in analysis["breakdown"][:5]:
        lines.append(
            f"{item['machine']}: {item['units']} kWh ({item['percentage']}% of total usage)"
        )

    lines.extend(["", "Optimization Suggestions"])
    for item in analysis["suggestions"][:5]:
        lines.append(
            f"{item['machine']}: {item['action']} | savings Rs. {item.get('cost_savings', 0)}"
        )

    lines.extend(["", "Efficiency Recommendations"])
    for item in analysis["efficiency"][:5]:
        lines.append(
            f"{item['machine']}: {item['upgrade_recommendation']} | expected savings Rs. {item['expected_savings']}"
        )

    if optimized:
        lines.extend(
            [
                "",
                "Optimized Scenario",
                f"Target Budget: Rs. {optimized['target_budget']}",
                f"Optimized Units: {optimized['optimized_total_units']} kWh",
                f"Optimized Cost: Rs. {optimized['optimized_total_cost']}",
                f"Optimized Demand Charge: Rs. {optimized['optimized_demand_charge']}",
                f"Budget Status: {'Met' if optimized['budget_met'] else 'Not Met'}",
            ]
        )

    return lines


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html", predefined_appliances=PREDEFINED_APPLIANCES)


@app.route("/industry", methods=["GET"])
def industry():
    return render_template(
        "industry_index.html",
        tariff_defaults=INDUSTRIAL_TARIFF_DEFAULTS,
    )


@app.route("/simulate", methods=["POST"])
def simulate():
    simulation, exceptional_usage = run_simulation(request.form, PREDEFINED_APPLIANCES)
    if not simulation:
        return redirect(url_for("index"))

    session["simulation_data"] = serialize_simulation(simulation)
    session["exceptional_usage_text"] = exceptional_usage

    return render_template(
        "result.html",
        simulation=simulation,
        exceptional_usage=exceptional_usage,
    )


@app.route("/industry/simulate", methods=["POST"])
def industry_simulate():
    context = parse_industrial_context(request.form)
    tariff_config = parse_industrial_tariff(request.form)
    machines = parse_industrial_machines(request.form, context["days_in_month"])

    if not machines:
        return redirect(url_for("industry"))

    simulation = simulate_industrial_usage(context, machines, tariff_config)
    analysis = assemble_industrial_analysis(simulation)
    record = build_industry_record(simulation, analysis)
    run_id, backend = upsert_industry_run(record)
    record["run_id"] = run_id
    record["history_backend"] = backend

    session["industry_run_id"] = run_id

    return render_template(
        "industry_result.html",
        record=record,
        run_id=run_id,
    )


@app.route("/industry/upload", methods=["POST"])
def industry_upload():
    context = parse_industrial_context(request.form)
    tariff_config = parse_industrial_tariff(request.form)
    machines = parse_industrial_csv(request.files.get("industry_sheet"), context["days_in_month"])

    if not machines:
        return redirect(url_for("industry"))

    simulation = simulate_industrial_usage(context, machines, tariff_config)
    analysis = assemble_industrial_analysis(simulation)
    record = build_industry_record(simulation, analysis)
    run_id, backend = upsert_industry_run(record)
    record["run_id"] = run_id
    record["history_backend"] = backend

    session["industry_run_id"] = run_id

    return render_template(
        "industry_result.html",
        record=record,
        run_id=run_id,
    )


@app.route("/optimize", methods=["GET", "POST"])
def optimize():
    simulation = session.get("simulation_data")
    if not simulation:
        return redirect(url_for("index"))

    exceptional_usage = session.get("exceptional_usage_text", "")
    optimized_result = None

    if request.method == "POST":
        target_budget = clamp(parse_float(request.form.get("target_budget"), 0), 0)
        season = request.form.get("season", "summer")
        mode = request.form.get("priority_mode", "balanced")
        optimized_result = optimize_usage(simulation, target_budget, season, mode)
        optimized_result["insight"] = generate_insight(optimized_result)

    return render_template(
        "optimize.html",
        simulation=simulation,
        optimized=optimized_result,
        exceptional_usage=exceptional_usage,
    )


@app.route("/industry/optimize", methods=["GET", "POST"])
def industry_optimize():
    run_id = request.args.get("run_id") or session.get("industry_run_id")
    record = fetch_industry_run(run_id) if run_id else None
    if not record:
        return redirect(url_for("industry"))

    optimized = record.get("optimized")
    optimization_analysis = record.get("optimization_analysis")

    if request.method == "POST":
        target_budget = clamp(parse_float(request.form.get("target_budget"), 0), 0)
        season = request.form.get("season", "summer")
        mode = request.form.get("priority_mode", "balanced")
        optimized = optimize_industrial_usage(record["simulation"], target_budget, season, mode)
        optimization_analysis = assemble_industrial_analysis(record["simulation"], optimized)
        record["optimized"] = optimized
        record["optimization_analysis"] = optimization_analysis
        run_id, backend = upsert_industry_run(record)
        record["run_id"] = run_id
        record["history_backend"] = backend
        session["industry_run_id"] = run_id

    return render_template(
        "industry_optimize.html",
        record=record,
        optimized=optimized,
        optimization_analysis=optimization_analysis,
        run_id=run_id,
    )


@app.route("/industry/history", methods=["GET"])
def industry_history():
    return render_template("industry_history.html", runs=list_industry_runs())


@app.route("/industry/report/<run_id>", methods=["GET"])
def industry_report(run_id):
    record = fetch_industry_run(run_id)
    if not record:
        return redirect(url_for("industry_history"))

    pdf_bytes = build_simple_pdf(build_report_lines(record))
    filename = f"industry-energy-report-{run_id}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/industry/template.csv", methods=["GET"])
def industry_template_csv():
    content = build_template_csv()
    return Response(
        content,
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="industrial-machine-template.csv"'},
    )


@app.route("/industry/export/<run_id>.xls", methods=["GET"])
def industry_export_excel(run_id):
    record = fetch_industry_run(run_id)
    if not record:
        return redirect(url_for("industry_history"))

    content = build_excel_html(record)
    return Response(
        content,
        mimetype="application/vnd.ms-excel",
        headers={"Content-Disposition": f'attachment; filename="industrial-simulation-{run_id}.xls"'},
    )


if __name__ == "__main__":
    app.run(debug=True)
