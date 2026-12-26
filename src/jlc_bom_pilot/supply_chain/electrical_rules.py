"""Deterministic hardware electrical compatibility & safety gate.

Never trusts raw LLM numerical judgments. Every candidate replacement MUST pass
strict physical, electrical, footprint, and supply-chain validity checks before
it is allowed to be written back to a .eprj3 engineering project.
"""

from __future__ import annotations

import math
import re

from jlc_bom_pilot.models import BomComponent, CatalogPart, SafetyCheckResult

# Ceramic capacitor dielectric rank (higher is strictly better temperature/DC-bias stability)
DIELECTRIC_RANK: dict[str, int] = {
    "C0G": 4,
    "NP0": 4,
    "NPO": 4,
    "X7R": 3,
    "X7S": 3,
    "X6S": 2,
    "X5R": 2,
    "Y5V": 1,
    "Z5U": 1,
}

# Standard LDO pinout families known to be pin-compatible within SOT-223
_LDO_PINOUT_FAMILIES: dict[str, str] = {
    "AMS1117": "1117_GND_OUT_IN",
    "LM1117": "1117_GND_OUT_IN",
    "NCP1117": "1117_GND_OUT_IN",
    "AZ1117": "1117_GND_OUT_IN",
    "LD1117": "1117_GND_OUT_IN",
    "XC6206": "6206_GND_OUT_IN",
    "ME6211": "6211_5PIN",
    "RT9013": "6211_5PIN",
}

FAKE_LCSC_RE = re.compile(r"^C99\d{6,}$", re.IGNORECASE)
VALID_LCSC_RE = re.compile(r"^C\d{3,9}$", re.IGNORECASE)


def is_fake_or_invalid_lcsc(lcsc_part: str) -> bool:
    """Detect community fake C99xxxxxxx part codes or invalid LCSC identifiers."""
    code = (lcsc_part or "").strip().upper()
    if not code:
        return True
    if FAKE_LCSC_RE.match(code):
        return True
    return not bool(VALID_LCSC_RE.match(code))


def normalize_package(pkg: str) -> str:
    """Normalize EasyEDA / LCSC footprint & package names to canonical comparison form."""
    if not pkg:
        return ""
    s = pkg.strip().upper()
    # Extract standard SMD imperial chip size (0201, 0402, 0603, 0805, 1206, 1210, 2512)
    # Be careful not to match resistor arrays like 0603X4 as 0603!
    if re.search(r"0\d{3}X\d", s):
        return re.sub(r"\s+", "", s)
    m_chip = re.search(r"(?:^|[^0-9])([RCFL]?)(0201|0402|0603|0805|1206|1210|2010|2512)(?:$|[^0-9X])", s)
    if m_chip:
        return m_chip.group(2)

    # SOT-223 variants (SOT-223, SOT-223-3, SOT-223-4P_L6.5...)
    if "SOT-223" in s or "SOT223" in s:
        return "SOT-223"
    if "SOT-23-5" in s or "SOT23-5" in s:
        return "SOT-23-5"
    if "SOT-23-6" in s or "SOT23-6" in s:
        return "SOT-23-6"
    if "SOT-23" in s or "SOT23" in s:
        return "SOT-23"
    if "SOD-123FL" in s:
        return "SOD-123FL"
    if "SOD-123" in s or "SOD123" in s:
        return "SOD-123"
    if "SOD-323" in s:
        return "SOD-323"
    if "SMA" in s or "DO-214AC" in s:
        return "SMA"
    if "SMB" in s or "DO-214AA" in s:
        return "SMB"
    if "SMC" in s or "DO-214AB" in s:
        return "SMC"
    return re.sub(r"[\s_-]+", "-", s)


def _finite_float(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return val


def parse_resistance_ohms(text: str) -> float | None:
    """Parse resistance strings like '10kΩ', '5.1k', '22R', '2R2', '4K7', '0402 10kΩ', '阻值:10kΩ;'."""
    if not text:
        return None
    raw = text.strip()
    # 1. Explicit labeled field in LCSC Chinese/English description
    m_lbl = re.search(r"(?:阻值|Resistance)\s*[:：]\s*(\d+(?:\.\d+)?)(?![.\d])\s*([mMkKgGrR])?(?:Ω|ohm)?", raw, re.IGNORECASE)
    if m_lbl:
        return _finite_float(_scale_ohms(float(m_lbl.group(1)), m_lbl.group(2) or ""))

    # 2. Infix notation anywhere as standalone token: 4K7, 2R2, 1M5
    m_infix = re.search(r"(?<![A-Za-z0-9.])(\d+)([RrKkMm])(\d+)(?![A-Za-z0-9.])", raw)
    if m_infix:
        num = float(f"{m_infix.group(1)}.{m_infix.group(3)}")
        mult = {"R": 1.0, "K": 1e3, "M": 1e6}[m_infix.group(2).upper()]
        return _finite_float(num * mult)

    # 3. Explicit ohm symbol or milli-ohm shorthand: '10kΩ', '22Ω', '100ohm', '100mR'
    m_mr = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(?![.\d])\s*m[Rr](?![A-Za-z0-9%])", raw)
    if m_mr:
        return _finite_float(float(m_mr.group(1)) * 1e-3)

    m_ohm = re.search(r"(?<![.\d])(\d+(?:\.\d+)?)(?![.\d])\s*([mMkKgG])?\s*(?:Ω|ohm)", raw, re.IGNORECASE)
    if m_ohm:
        return _finite_float(_scale_ohms(float(m_ohm.group(1)), m_ohm.group(2) or ""))

    # 4. Unit-suffixed token (e.g. '10k', '4.7K', '22R', '1M') — avoids matching package codes like '0402' or '1%'
    m_unit = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([kKMGmrR])(?![A-Za-z0-9%])", raw)
    if m_unit:
        return _finite_float(_scale_ohms(float(m_unit.group(1)), m_unit.group(2)))

    # 5. Leading-R decimal shorthand only when entire value is e.g. 'R47' (0.47Ω) or 'R05' (0.05Ω)
    m_lead_r = re.fullmatch(r"\s*[Rr](\d{1,3})\s*", raw)
    if m_lead_r:
        return _finite_float(float(f"0.{m_lead_r.group(1)}"))

    # 6. Pure bare number only (e.g. "100" or "4700")
    m_bare = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", raw)
    if m_bare:
        return _finite_float(float(m_bare.group(1)))
    return None


def _scale_ohms(val: float, unit: str) -> float:
    if unit == "m":
        return val * 1e-3
    if unit in ("k", "K"):
        return val * 1e3
    if unit == "M":
        return val * 1e6
    if unit in ("G", "g"):
        return val * 1e9
    return val


def parse_labeled_voltage_v(text: str, labels: tuple[str, ...]) -> float | None:
    """Extract voltage from a specific labeled clause (e.g. '输出电压:3.3V;', '直流反向耐压(Vr):1kV;') before falling back."""
    if not text:
        return None
    for lbl in labels:
        m = re.search(rf"{lbl}[^:：;]*[:：]\s*(\d+(?:\.\d+)?)\s*([kKmM])?V", text, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            pref = m.group(2) or ""
            if pref in ("k", "K"):
                return _finite_float(val * 1e3)
            if pref == "m":
                return _finite_float(val * 1e-3)
            return _finite_float(val)
    return parse_voltage_v(text)


def parse_labeled_current_a(text: str, labels: tuple[str, ...]) -> float | None:
    """Extract current from a specific labeled clause (e.g. '平均整流电流(Io):3A;', '整流电流:1A;') before falling back."""
    if not text:
        return None
    for lbl in labels:
        m = re.search(rf"{lbl}[^:：;]*[:：]\s*(\d+(?:\.\d+)?)\s*(m|u|µ|μ)?A", text, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            pref = (m.group(2) or "").lower()
            if pref == "m":
                return _finite_float(val * 1e-3)
            if pref in ("u", "µ", "μ"):
                return _finite_float(val * 1e-6)
            return _finite_float(val)
    return parse_current_a(text)


def parse_capacitance_farads(text: str) -> float | None:
    """Parse capacitance strings like '100nF', '0.1uF', '10µF', '22pF', '4u7', '2n2', '100n', '0.1u'."""
    if not text:
        return None
    s = text.strip().replace("µ", "u").replace("μ", "u")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([pPnNuUmM])?[fF]", s)
    if m:
        val = float(m.group(1))
        prefix = (m.group(2) or "").lower()
        mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0}[prefix]
        return _finite_float(val * mult)
    # Infix capacitor notation: '4u7', '2n2', '4p7'
    m_infix = re.search(r"(?<![A-Za-z0-9])(\d+)([pPnNuU])(\d+)(?![A-Za-z0-9])", s)
    if m_infix:
        val = float(f"{m_infix.group(1)}.{m_infix.group(3)}")
        prefix = m_infix.group(2).lower()
        mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6}[prefix]
        return _finite_float(val * mult)
    # Common schematic shorthand without trailing 'F': '100n', '0.1u', '22p' (excludes 'm' to avoid '5mm')
    m_short = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([pPnNuU])(?![A-Za-z0-9%])", s)
    if m_short:
        val = float(m_short.group(1))
        prefix = m_short.group(2).lower()
        mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6}[prefix]
        return _finite_float(val * mult)
    return None


def parse_voltage_v(text: str) -> float | None:
    """Parse voltage rating strings like '50V', '1kV', '16V', '3.3V', '6.3V', '1.3V@(1A)'."""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*([kKmM])?V", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    pref = m.group(2) or ""
    if pref in ("k", "K"):
        val *= 1e3
    elif pref == "m":
        val *= 1e-3
    return _finite_float(val)


def parse_current_a(text: str) -> float | None:
    """Parse current rating strings like '1A', '800mA', '100μA', '1.2A'."""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(m|u|µ|μ)?A", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    prefix = (m.group(2) or "").lower()
    if prefix == "m":
        val *= 1e-3
    elif prefix in ("u", "µ", "μ"):
        val *= 1e-6
    return _finite_float(val)


def parse_power_w(text: str) -> float | None:
    """Parse power ratings like '62.5mW', '100mW', '0.125W', '1/16W', '1/10W'."""
    if not text:
        return None
    m_frac = re.search(r"(\d+)\s*/\s*(\d+)\s*W", text, re.IGNORECASE)
    if m_frac:
        denom = float(m_frac.group(2))
        if denom <= 0:
            return None
        return _finite_float(float(m_frac.group(1)) / denom)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(m)?W", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    if m.group(2):
        val *= 1e-3
    return _finite_float(val)


def parse_tolerance_pct(text: str) -> float | None:
    """Parse tolerance strings like '±1%', '±5%', '±10%', '1%'."""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    return _finite_float(float(m.group(1))) if m else None


def extract_dielectric(text: str) -> str | None:
    """Extract canonical ceramic dielectric code (C0G/NP0/X7R/X5R/Y5V)."""
    if not text:
        return None
    upper = text.upper()
    for code in ("C0G", "NP0", "NPO", "X7R", "X7S", "X6S", "X5R", "Y5V", "Z5U"):
        if code in upper:
            return code
    return None


def _extract_ldo_family(text: str) -> str | None:
    upper = (text or "").upper()
    for prefix, family in _LDO_PINOUT_FAMILIES.items():
        if prefix in upper:
            return family
    return None


def check_electrical_compatibility(
    original: BomComponent,
    candidate: CatalogPart,
    rail_derating_factor: float = 1.5,
    min_stock: int = 1,
) -> SafetyCheckResult:
    """Run all deterministic electrical & supply-chain safety gates on `(original -> candidate)`."""
    failures: list[str] = []
    warnings: list[str] = []
    checked: list[str] = []

    # R01: Supply-chain validity, minimum stock floor, & fake C99xxxxxxx rejection
    checked.append("R01_VALID_LCSC_AND_STOCK")
    if is_fake_or_invalid_lcsc(candidate.lcsc_part):
        failures.append(f"R01: Candidate '{candidate.lcsc_part}' is invalid or a community fake C99xxxxxxx code")
    if candidate.status in {"out_of_stock", "obsolete", "discontinued"} or candidate.stock <= 0:
        failures.append(f"R01: Candidate {candidate.lcsc_part} is unavailable (status={candidate.status}, stock={candidate.stock})")
    elif candidate.stock < min_stock:
        failures.append(
            f"R01: Candidate {candidate.lcsc_part} stock ({candidate.stock}) is below policy floor (min_stock={min_stock})"
        )

    # R02: Strict footprint / package compatibility
    checked.append("R02_PACKAGE_MATCH")
    orig_pkg = normalize_package(original.package or original.footprint_name)
    cand_pkg = normalize_package(candidate.package or candidate.footprint_name)
    if orig_pkg and cand_pkg and orig_pkg != cand_pkg:
        failures.append(f"R02: Package mismatch (original={orig_pkg}, candidate={cand_pkg})")
    elif not orig_pkg or not cand_pkg:
        warnings.append(f"R02: Incomplete package metadata (orig='{orig_pkg}', cand='{cand_pkg}')")

    cat = original.component_category

    # R03: Primary electrical value exact match
    if cat == "resistor":
        checked.append("R03_RESISTANCE_EXACT")
        r_orig = parse_resistance_ohms(original.value or original.description)
        r_cand = parse_resistance_ohms(candidate.value or candidate.description)
        if r_orig is None or r_cand is None:
            failures.append(f"R03: Cannot parse resistance (orig='{original.value}', cand='{candidate.value}')")
        elif not math.isclose(r_orig, r_cand, rel_tol=1e-3):
            failures.append(f"R03: Resistance mismatch ({r_orig}Ω vs {r_cand}Ω)")

        # R05: Tolerance must not downgrade
        checked.append("R05_TOLERANCE_NO_DOWNGRADE")
        t_orig = parse_tolerance_pct(original.tolerance or original.description)
        t_cand = parse_tolerance_pct(candidate.tolerance or candidate.description)
        if t_orig is not None and t_cand is not None and t_cand > t_orig + 1e-6:
            failures.append(f"R05: Tolerance downgraded (±{t_orig}% -> ±{t_cand}%)")

        # R06: Power rating must not downgrade + worst-case thermal margin warning
        checked.append("R06_POWER_NO_DOWNGRADE")
        p_orig = parse_power_w(original.power_rating or original.description)
        p_cand = parse_power_w(candidate.power_rating or candidate.description)
        if p_orig is not None and p_cand is not None and p_cand < p_orig * 0.99:
            failures.append(f"R06: Power rating downgraded ({p_orig*1000:.1f}mW -> {p_cand*1000:.1f}mW)")
        if (
            r_cand is not None
            and r_cand > 0
            and p_cand is not None
            and original.inferred_rail_voltage is not None
            and original.inferred_rail_voltage >= 12.0
        ):
            p_worst = (original.inferred_rail_voltage ** 2) / r_cand
            if p_worst > p_cand * 0.65 and r_cand <= 2200.0:
                warnings.append(
                    f"R06_THERMAL: On {original.inferred_rail_voltage:g}V rail, worst-case V^2/R={p_worst*1000:.0f}mW "
                    f"exceeds 65% of rated {p_cand*1000:.0f}mW; verify duty cycle or series current limit"
                )

    elif cat == "capacitor":
        checked.append("R03_CAPACITANCE_EXACT")
        c_orig = parse_capacitance_farads(original.value or original.description)
        c_cand = parse_capacitance_farads(candidate.value or candidate.description)
        if c_orig is None or c_cand is None:
            failures.append(f"R03: Cannot parse capacitance (orig='{original.value}', cand='{candidate.value}')")
        elif not math.isclose(c_orig, c_cand, rel_tol=1e-3):
            failures.append(f"R03: Capacitance mismatch ({c_orig}F vs {c_cand}F)")

        # R04: Voltage rating & power-rail derating gate
        checked.append("R04_VOLTAGE_DERATING")
        v_orig = parse_voltage_v(original.voltage_rating or original.description)
        v_cand = parse_voltage_v(candidate.voltage_rating or candidate.description)
        if v_cand is None:
            failures.append(f"R04: Candidate {candidate.lcsc_part} missing rated voltage specification")
        else:
            if original.inferred_rail_voltage is not None and original.inferred_rail_voltage > 0:
                min_rail_v = original.inferred_rail_voltage * rail_derating_factor
                if v_cand < min_rail_v - 1e-6:
                    failures.append(
                        f"R04: Rail voltage derating violated! Net rail={original.inferred_rail_voltage:g}V "
                        f"requires >= {min_rail_v:g}V ({rail_derating_factor}x), candidate is only {v_cand:g}V"
                    )
            if v_orig is not None and v_cand < v_orig - 1e-6:
                failures.append(
                    f"R04: Capacitor voltage rating downgraded (original={v_orig:g}V -> candidate={v_cand:g}V)"
                )

        # R07: Dielectric class must not downgrade + MLCC Class-II DC-bias warning
        checked.append("R07_DIELECTRIC_NO_DOWNGRADE")
        d_orig = extract_dielectric(original.dielectric or original.description)
        d_cand = extract_dielectric(candidate.dielectric or candidate.description)
        if d_orig and d_cand:
            if DIELECTRIC_RANK.get(d_cand, 0) < DIELECTRIC_RANK.get(d_orig, 0):
                failures.append(f"R07: Dielectric class downgraded ({d_orig} -> {d_cand})")
        if (
            d_cand in {"X5R", "X6S"}
            and v_cand is not None
            and v_cand > 0
            and original.inferred_rail_voltage is not None
            and original.inferred_rail_voltage / v_cand > 0.55
        ):
            warnings.append(
                f"R07_DC_BIAS: Class-II {d_cand} capacitor operating at "
                f"{original.inferred_rail_voltage / v_cand * 100:.0f}% of {v_cand:g}V rating suffers DC-bias capacitance drop"
            )

        # R05: Tolerance check
        checked.append("R05_TOLERANCE_NO_DOWNGRADE")
        t_orig = parse_tolerance_pct(original.tolerance or original.description)
        t_cand = parse_tolerance_pct(candidate.tolerance or candidate.description)
        if t_orig is not None and t_cand is not None and t_cand > t_orig + 1e-6:
            failures.append(f"R05: Capacitance tolerance downgraded (±{t_orig}% -> ±{t_cand}%)")

    elif cat == "ldo":
        checked.append("R08_LDO_COMPATIBILITY")
        vo_orig = parse_labeled_voltage_v(
            original.output_voltage or original.value or original.description,
            ("输出电压", "Output Voltage"),
        )
        vo_cand = parse_labeled_voltage_v(
            candidate.output_voltage or candidate.value or candidate.description,
            ("输出电压", "Output Voltage"),
        )
        if vo_orig is None or vo_cand is None or not math.isclose(vo_orig, vo_cand, rel_tol=1e-2):
            failures.append(f"R08: LDO output voltage mismatch (orig={vo_orig}V, cand={vo_cand}V)")

        fam_orig = _extract_ldo_family(f"{original.name} {original.manufacturer_part} {original.value}")
        fam_cand = _extract_ldo_family(f"{candidate.display_title} {candidate.manufacturer_part} {candidate.title}")
        if fam_orig is None or fam_cand is None:
            failures.append(
                f"R08: Unverified LDO pinout family (orig='{original.manufacturer_part or original.name}', "
                f"cand='{candidate.manufacturer_part or candidate.display_title}') — manual pinout check required"
            )
        elif fam_orig != fam_cand:
            failures.append(f"R08: LDO pinout family mismatch ({fam_orig} vs {fam_cand})")

        io_orig = parse_labeled_current_a(
            original.output_current or original.description, ("输出电流", "Output Current")
        )
        io_cand = parse_labeled_current_a(
            candidate.output_current or candidate.description, ("输出电流", "Output Current")
        )
        if io_orig is not None and io_cand is not None and io_cand < io_orig * 0.99:
            failures.append(f"R08: LDO output current insufficient ({io_cand:g}A < {io_orig:g}A)")

        vin_cand = parse_voltage_v(candidate.input_voltage_max)
        if original.inferred_rail_voltage is not None and vin_cand is not None:
            if vin_cand < original.inferred_rail_voltage * 1.2:
                failures.append(
                    f"R08: LDO max Vin ({vin_cand:g}V) too low for rail ({original.inferred_rail_voltage:g}V)"
                )

    elif cat in {"diode", "mosfet", "led"}:
        checked.append("R09_SEMICONDUCTOR_SOA")
        orig_blob = f"{original.name} {original.value} {original.manufacturer_part} {original.description}".lower()
        cand_blob = f"{candidate.display_title} {candidate.manufacturer_part} {candidate.description}".lower()

        if cat == "diode":
            # Prevent swapping Zener / TVS / ESD / Switching diodes with Schottky rectifiers
            def _diode_subtype(blob: str) -> str:
                if any(k in blob for k in ("zener", "稳压管", "稳压二极管", "bzt52", "mmbz", "1n47")):
                    return "zener"
                if any(k in blob for k in ("tvs", "esd", "瞬态抑制", "smaj", "smbj", "smcj", "pesd")):
                    return "tvs"
                if any(k in blob for k in ("schottky", "肖特基", "ss14", "ss24", "ss34", "ss54", "b340", "b5819", "1n5819", "bat54")):
                    return "schottky"
                if any(k in blob for k in ("1n4148", "bav99", "bav70", "switching", "开关二极管")):
                    return "switching"
                if any(k in blob for k in ("rectifier", "整流", "1n4007", "us1m", "es1j", "rs1m")) or re.search(r"\bm7\b", blob):
                    return "rectifier"
                return "unknown"

            st_orig = _diode_subtype(orig_blob)
            st_cand = _diode_subtype(cand_blob)
            if st_orig in {"zener", "tvs"}:
                failures.append(f"R09: Specialized {st_orig.upper()} diode '{original.designator}' requires manual verification")
            elif st_orig == "unknown" or st_cand == "unknown" or st_orig != st_cand:
                failures.append(f"R09: Diode subtype mismatch or unverified (orig={st_orig}, cand={st_cand})")

        if cat == "mosfet":
            def _mos_channel(blob: str) -> str:
                has_n = (
                    any(k in blob for k in ("n沟道", "n-channel", "n channel", "ao3400", "2n7002", "si2302", "bss138", "irlz"))
                    or bool(re.search(r"\bn-?ch\b", blob))
                )
                has_p = (
                    any(k in blob for k in ("p沟道", "p-channel", "p channel", "ao3401", "ao3407", "si2301", "si2305", "bss84"))
                    or bool(re.search(r"\bp-?ch\b", blob))
                )
                if has_n and not has_p:
                    return "N"
                if has_p and not has_n:
                    return "P"
                return "unknown"

            ch_orig = _mos_channel(orig_blob)
            ch_cand = _mos_channel(cand_blob)
            if ch_orig != "unknown" and ch_cand != "unknown" and ch_orig != ch_cand:
                failures.append(f"R09: MOSFET channel polarity mismatch ({ch_orig}-Ch -> {ch_cand}-Ch)")
            elif ch_orig == "unknown" or ch_cand == "unknown":
                failures.append(f"R09: Unverified MOSFET channel polarity (orig={ch_orig}, cand={ch_cand})")

        if cat == "led":
            def _led_color(blob: str) -> str:
                if any(k in blob for k in ("红外", "infrared", "940nm", "850nm")) or re.search(r"\bir\b", blob):
                    return "ir"
                if any(k in blob for k in ("紫外", "ultraviolet", "365nm", "395nm")) or re.search(r"\buv\b", blob):
                    return "uv"
                if any(k in blob for k in ("全彩", "ws2812", "sk6812")) or re.search(r"\brgb\b", blob):
                    return "rgb"
                if any(k in blob for k in ("暖白", "warm white")):
                    return "warm_white"
                if any(k in blob for k in ("翠绿", "emerald")):
                    return "emerald"
                if any(k in blob for k in ("黄绿", "yellow-green", "yellow green")):
                    return "yellow_green"
                if any(k in blob for k in ("红色", "红光", "颜色:红", "颜色：红")) or re.search(r"\bred\b", blob):
                    return "red"
                if any(k in blob for k in ("绿色", "绿光", "颜色:绿", "颜色：绿")) or re.search(r"\bgreen\b", blob):
                    return "green"
                if any(k in blob for k in ("蓝色", "蓝光", "颜色:蓝", "颜色：蓝")) or re.search(r"\bblue\b", blob):
                    return "blue"
                if any(k in blob for k in ("黄色", "黄光", "颜色:黄", "颜色：黄", "琥珀")) or re.search(r"\b(yellow|amber)\b", blob):
                    return "yellow"
                if any(k in blob for k in ("橙色", "橙光", "颜色:橙", "颜色：橙")) or re.search(r"\borange\b", blob):
                    return "orange"
                if any(k in blob for k in ("白色", "白光", "颜色:白", "颜色：白")) or re.search(r"\bwhite\b", blob):
                    return "white"
                return "unknown"

            col_orig = _led_color(orig_blob)
            col_cand = _led_color(cand_blob)
            if col_orig == "unknown" or col_cand == "unknown" or col_orig != col_cand:
                failures.append(f"R09: LED color/wavelength mismatch or unverified (orig={col_orig}, cand={col_cand})")

        # Voltage SOA check (V_RRM / V_DS)
        v_orig = parse_labeled_voltage_v(
            original.voltage_rating or original.description,
            ("直流反向耐压", "反向耐压", "漏源电压", "Voltage"),
        )
        v_cand = parse_labeled_voltage_v(
            candidate.voltage_rating or candidate.description,
            ("直流反向耐压", "反向耐压", "漏源电压", "Voltage"),
        )
        if v_orig is not None and v_cand is not None and v_cand < v_orig - 1e-6:
            failures.append(f"R09: Semiconductor reverse/drain voltage downgraded ({v_orig:g}V -> {v_cand:g}V)")
        if (
            cat in {"diode", "mosfet"}
            and original.inferred_rail_voltage is not None
            and original.inferred_rail_voltage > 0
            and v_cand is not None
            and v_cand < original.inferred_rail_voltage * rail_derating_factor - 1e-6
        ):
            failures.append(
                f"R09: Semiconductor voltage rating ({v_cand:g}V) violates {rail_derating_factor}x derating "
                f"for {original.inferred_rail_voltage:g}V rail"
            )

        # Current SOA check (I_F / I_D) — prevents downgrading 3A SS34 to 1A SS14!
        i_orig = parse_labeled_current_a(
            original.output_current or original.description,
            ("平均整流电流", "整流电流", "连续漏极电流", "Current"),
        )
        i_cand = parse_labeled_current_a(
            candidate.output_current or candidate.description,
            ("平均整流电流", "整流电流", "连续漏极电流", "Current"),
        )
        if i_orig is not None and i_cand is not None and i_cand < i_orig * 0.99:
            failures.append(f"R09: Semiconductor current rating downgraded ({i_orig:g}A -> {i_cand:g}A)")

        # Functional family guard
        orig_key = re.sub(r"[^A-Z0-9]", "", (original.manufacturer_part or original.value or original.name).upper())
        cand_key = re.sub(r"[^A-Z0-9]", "", (candidate.manufacturer_part or candidate.display_title).upper())
        if orig_key and cand_key and cat != "led":
            prefix_len = min(4, len(orig_key), len(cand_key))
            if orig_key[:prefix_len] != cand_key[:prefix_len]:
                warnings.append(
                    f"R09: Discrete semiconductor part family differs ({original.manufacturer_part} -> {candidate.manufacturer_part}); verify datasheet"
                )

    else:
        checked.append("R10_COMPLEX_IC_MANUAL_GUARD")
        if candidate.lcsc_part.upper() != original.lcsc_part.upper():
            failures.append(
                f"R10: Complex/unclassified component '{original.designator}' ({original.name}) requires manual pinout/firmware verification"
            )

    return SafetyCheckResult(
        passed=len(failures) == 0,
        hard_failures=failures,
        warnings=warnings,
        checked_rules=checked,
    )
