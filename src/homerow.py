#!/usr/bin/env python3

import logging
import signal
import time
from dataclasses import dataclass, field
from typing import Optional

import uinput
from evdev import InputDevice, ecodes, categorize


# =========================
# Logging
# =========================

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s",
)

DEBUG_EVENTS = True


# =========================
# Configuration
# =========================

DEVICE = "/dev/input/event16"

TAPPING_TERM_MS = 150

# Physical emergency exit.
# Checked before remap/layer logic.
PANIC_KEYS = {
    ecodes.KEY_LEFTCTRL,
    ecodes.KEY_SPACE,
    ecodes.KEY_ESC,
}

# Home-row tap-hold modifiers.
#
# tap  A -> A
# hold A -> Ctrl
#
# Right side is configured symmetrically based on your current script.
HOME_ROW_MODS = {
    # Left side: ASD
    ecodes.KEY_A: "LEFT_CTRL",
    ecodes.KEY_S: "LEFT_SHIFT",
    ecodes.KEY_D: "LEFT_ALT",

    # Right side: ;LK
    ecodes.KEY_SEMICOLON: "LEFT_CTRL",
    # ecodes.KEY_L: "LEFT_SHIFT",
    # ecodes.KEY_K: "LEFT_ALT",

    # Experimental: tap M -> M, hold M -> Esc
    # ecodes.KEY_M: "ESC",
}

MODIFIER_ACTIONS = {
    "LEFT_CTRL": ("KEY_LEFTCTRL",),
    "LEFT_SHIFT": ("KEY_LEFTSHIFT",),
    "LEFT_ALT": ("KEY_LEFTALT",),
    "LEFT_META": ("KEY_LEFTMETA",),
    "ESC": ("KEY_ESC",),
}

# Hold-layer keys.
#
# tap F  -> F
# hold F -> Layer A active while F is held
LAYER_KEYS = {
    ecodes.KEY_F: "MOVEMENTS",
    ecodes.KEY_SPACE: "SPECIALS",
}

# Sticky layer trigger.
#
# Space + F -> Layer A becomes sticky.
# Sticky layer remains active until Esc.
STICKY_PREFIX_KEYS = {
    ecodes.KEY_1,
}

STICKY_CANCEL_KEY = ecodes.KEY_ESC

# Layer mappings.
#
# Important:
# uinput sends keycodes, not Unicode symbols.
# For example:
#   { = Shift + [
#   } = Shift + ]
#   ( = Shift + 9
#   ) = Shift + 0
#
# Adjust this map freely.
LAYER_MAPS = {
    "MOVEMENTS": {
        ecodes.KEY_H: ("KEY_LEFT",),                   # Left
        ecodes.KEY_J: ("KEY_DOWN",),                  # Down
        ecodes.KEY_K: ("KEY_UP",),                   # Up
        ecodes.KEY_L: ("KEY_RIGHT",),                  # Right
        ecodes.KEY_M: ("KEY_PAGEDOWN",),                  # Page Down
        ecodes.KEY_COMMA: ("KEY_PAGEUP",),                  # Page Up
    },
    "SPECIALS": {
        ecodes.KEY_Y: ("KEY_LEFTSHIFT", "KEY_8"),           # (
        ecodes.KEY_U: ("KEY_LEFTSHIFT", "KEY_9"),           # (
        ecodes.KEY_I: ("KEY_LEFTSHIFT", "KEY_0"),           # )
        ecodes.KEY_O: ("KEY_EQUAL",),                   # =
        ecodes.KEY_P: ("KEY_MINUS",),                  # -
        ecodes.KEY_H: ("KEY_LEFTSHIFT", "KEY_MINUS"),   # _
        ecodes.KEY_J: ("KEY_LEFTBRACE",),   # [
        ecodes.KEY_K: ("KEY_RIGHTBRACE",),           # ]
        ecodes.KEY_N: ("KEY_LEFTSHIFT", "KEY_LEFTBRACE"),   # {
        ecodes.KEY_M: ("KEY_LEFTSHIFT", "KEY_RIGHTBRACE"),           # }
    },
}


# =========================
# Data structures
# =========================

@dataclass(frozen=True)
class OutputAction:
    """
    Virtual output action.

    Example:
        OutputAction(key=uinput.KEY_A)
        OutputAction(key=uinput.KEY_LEFTBRACE, mods=(uinput.KEY_LEFTSHIFT,))
    """
    key: int
    mods: tuple[int, ...] = ()


@dataclass
class PendingHomeRow:
    physical_key: int
    tap_action: OutputAction
    hold_action: OutputAction
    pressed_at: float
    is_hold_active: bool = False
    consumed: bool = False


@dataclass
class PendingLayer:
    physical_key: int
    layer_name: str
    tap_action: OutputAction
    pressed_at: float
    used: bool = False
    sticky_triggered: bool = False


@dataclass
class PendingPrefix:
    physical_key: int
    tap_action: OutputAction
    pressed_at: float
    consumed: bool = False


# =========================
# Runtime state
# =========================

running = True

pressed_physical: set[int] = set()

pending_home_rows: dict[int, PendingHomeRow] = {}
pending_layers: dict[int, PendingLayer] = {}
pending_prefixes: dict[int, PendingPrefix] = {}

active_hold_layers: set[str] = set()
active_sticky_layer: Optional[str] = None

# physical key -> output currently held
active_outputs: dict[int, OutputAction] = {}

# virtual key -> reference count
# This prevents us from releasing Shift if another active output still needs Shift.
virtual_down_counts: dict[int, int] = {}

# physical keys whose UP event should not emit anything
consumed_physical: set[int] = set()


# =========================
# Helpers
# =========================

def now() -> float:
    return time.monotonic()


def ms_since(start: float) -> float:
    return (now() - start) * 1000


def code_to_names(code: int) -> list[str]:
    names = ecodes.KEY.get(code)

    if not names:
        return []

    if isinstance(names, str):
        return [names]

    return list(names)


def code_to_name(code: int) -> str:
    names = code_to_names(code)
    return names[0] if names else str(code)


def code_to_uinput_key(code: int) -> Optional[int]:
    for name in code_to_names(code):
        key = getattr(uinput, name, None)
        if key is not None:
            return key

    return None


def uinput_name_to_key(name: str) -> int:
    return getattr(uinput, name)


def action_from_physical_key(physical_key: int) -> Optional[OutputAction]:
    key = code_to_uinput_key(physical_key)

    if key is None:
        return None

    return OutputAction(key=key)


def action_from_names(names: tuple[str, ...]) -> OutputAction:
    """
    Last key name is the main key.
    Previous names are modifiers.

    Example:
        ("KEY_LEFTSHIFT", "KEY_LEFTBRACE") -> Shift + [
    """
    if not names:
        raise ValueError("Empty action")

    *mods, key = names

    return OutputAction(
        key=uinput_name_to_key(key),
        mods=tuple(uinput_name_to_key(mod) for mod in mods),
    )


def home_row_tap_action(physical_key: int) -> OutputAction:
    action = action_from_physical_key(physical_key)

    if action is None:
        raise RuntimeError(f"No uinput key for {code_to_name(physical_key)}")

    return action


def home_row_hold_action(physical_key: int) -> OutputAction:
    action_name = HOME_ROW_MODS[physical_key]
    return action_from_names(MODIFIER_ACTIONS[action_name])


def layer_tap_action(physical_key: int) -> OutputAction:
    action = action_from_physical_key(physical_key)

    if action is None:
        raise RuntimeError(f"No uinput key for {code_to_name(physical_key)}")

    return action


def current_active_layer() -> Optional[str]:
    if active_sticky_layer:
        return active_sticky_layer

    if active_hold_layers:
        # We currently use only one hold layer.
        # If multiple are added later, this is where priority should be defined.
        return next(iter(active_hold_layers))

    return None


def debug(message: str) -> None:
    if DEBUG_EVENTS:
        logging.info(message)


# =========================
# Virtual output with ref-counting
# =========================

def emit_raw(dev, key: int, value: int) -> None:
    dev.emit(key, value)


def press_virtual_key(dev, key: int) -> None:
    count = virtual_down_counts.get(key, 0)

    if count == 0:
        emit_raw(dev, key, 1)

    virtual_down_counts[key] = count + 1


def release_virtual_key(dev, key: int) -> None:
    count = virtual_down_counts.get(key, 0)

    if count <= 0:
        return

    if count == 1:
        emit_raw(dev, key, 0)
        virtual_down_counts.pop(key, None)
    else:
        virtual_down_counts[key] = count - 1


def repeat_virtual_key(dev, key: int) -> None:
    emit_raw(dev, key, 2)


def press_action(dev, action: OutputAction) -> None:
    for mod in action.mods:
        press_virtual_key(dev, mod)

    press_virtual_key(dev, action.key)


def release_action(dev, action: OutputAction) -> None:
    release_virtual_key(dev, action.key)

    for mod in reversed(action.mods):
        release_virtual_key(dev, mod)


def tap_action(dev, action: OutputAction) -> None:
    press_action(dev, action)
    release_action(dev, action)


def release_all_virtual_keys(dev) -> None:
    for key in list(virtual_down_counts.keys()):
        try:
            emit_raw(dev, key, 0)
        except OSError:
            pass

    virtual_down_counts.clear()


# =========================
# State cleanup helpers
# =========================

def consume_physical_key(key: int) -> None:
    consumed_physical.add(key)

    if key in pending_home_rows:
        pending_home_rows[key].consumed = True

    if key in pending_prefixes:
        pending_prefixes[key].consumed = True

    if key in pending_layers:
        pending_layers[key].used = True


def clear_physical_state(key: int) -> None:
    consumed_physical.discard(key)
    pending_home_rows.pop(key, None)
    pending_prefixes.pop(key, None)

    pending_layer = pending_layers.pop(key, None)
    if pending_layer:
        active_hold_layers.discard(pending_layer.layer_name)


def release_active_output_for_physical_key(dev, physical_key: int) -> None:
    action = active_outputs.pop(physical_key, None)

    if action:
        release_action(dev, action)


# =========================
# Home-row logic
# =========================

def start_home_row(key: int) -> None:
    pending_home_rows[key] = PendingHomeRow(
        physical_key=key,
        tap_action=home_row_tap_action(key),
        hold_action=home_row_hold_action(key),
        pressed_at=now(),
    )


def activate_home_row_hold(dev, key: int) -> bool:
    item = pending_home_rows.get(key)

    if not item or item.is_hold_active or item.consumed:
        return False

    debug(f"MOD-DOWN {code_to_name(key)}")
    press_action(dev, item.hold_action)
    item.is_hold_active = True
    return True


def finish_home_row(dev, key: int) -> None:
    item = pending_home_rows.pop(key, None)

    if not item:
        return

    elapsed = ms_since(item.pressed_at)

    if item.consumed:
        debug(f"HOME-CONSUMED {code_to_name(key)}")
        return

    if item.is_hold_active:
        debug(f"MOD-UP {code_to_name(key)} {elapsed:.1f} ms")
        release_action(dev, item.hold_action)
        return

    # Tap if it was not held long enough.
    if elapsed < TAPPING_TERM_MS:
        debug(f"HOME-TAP {code_to_name(key)} {elapsed:.1f} ms")
        tap_action(dev, item.tap_action)
        return

    # Held alone.
    # For real modifiers this is mostly harmless: Ctrl down/up.
    # For M -> Esc this sends one Esc.
    debug(f"HOME-HOLD-ALONE {code_to_name(key)} {elapsed:.1f} ms")
    tap_action(dev, item.hold_action)


def process_home_row_timers(dev) -> None:
    for key, item in list(pending_home_rows.items()):
        if item.consumed or item.is_hold_active:
            continue

        if ms_since(item.pressed_at) >= TAPPING_TERM_MS:
            activate_home_row_hold(dev, key)


def resolve_pending_home_rows_before_other_key(dev) -> None:
    """
    Rollover protection.

    If A is pressed and S quickly follows before A-UP,
    this is probably typing, not Ctrl+S.

    So:
        pending home-row younger than threshold -> emit tap immediately
        pending home-row older than threshold   -> activate modifier
    """
    for key, item in list(pending_home_rows.items()):
        if item.consumed:
            continue

        if item.is_hold_active:
            continue

        elapsed = ms_since(item.pressed_at)

        if elapsed >= TAPPING_TERM_MS:
            activate_home_row_hold(dev, key)
        else:
            debug(f"ROLL-TAP {code_to_name(key)} {elapsed:.1f} ms")
            tap_action(dev, item.tap_action)
            item.consumed = True
            pending_home_rows.pop(key, None)


# =========================
# Prefix / layer logic
# =========================

def start_prefix(key: int) -> None:
    action = action_from_physical_key(key)

    if action is None:
        return

    pending_prefixes[key] = PendingPrefix(
        physical_key=key,
        tap_action=action,
        pressed_at=now(),
    )


def finish_prefix(dev, key: int) -> None:
    item = pending_prefixes.pop(key, None)

    if not item:
        return

    if item.consumed:
        debug(f"PREFIX-CONSUMED {code_to_name(key)}")
        return

    debug(f"PREFIX-TAP {code_to_name(key)} {ms_since(item.pressed_at):.1f} ms")
    tap_action(dev, item.tap_action)


def flush_pending_prefixes_as_taps(dev) -> None:
    """
    If Space is pending and user types a normal key,
    emit Space before that key.
    """
    for key, item in list(pending_prefixes.items()):
        if item.consumed:
            continue

        debug(f"PREFIX-ROLL-TAP {code_to_name(key)} {ms_since(item.pressed_at):.1f} ms")
        tap_action(dev, item.tap_action)
        item.consumed = True
        pending_prefixes.pop(key, None)


def start_hold_layer(key: int) -> None:
    layer_name = LAYER_KEYS[key]

    pending_layers[key] = PendingLayer(
        physical_key=key,
        layer_name=layer_name,
        tap_action=layer_tap_action(key),
        pressed_at=now(),
    )

    active_hold_layers.add(layer_name)
    debug(f"LAYER-DOWN {code_to_name(key)} -> {layer_name}")


def finish_hold_layer(dev, key: int) -> None:
    item = pending_layers.pop(key, None)

    if not item:
        return

    active_hold_layers.discard(item.layer_name)

    if item.sticky_triggered or item.used or key in consumed_physical:
        debug(f"LAYER-UP {code_to_name(key)} -> {item.layer_name}")
        consumed_physical.discard(key)
        return

    debug(f"LAYER-TAP {code_to_name(key)} {ms_since(item.pressed_at):.1f} ms")
    tap_action(dev, item.tap_action)


def trigger_sticky_layer(layer_key: int) -> bool:
    """
    Space + F -> sticky Layer A.

    Returns True if sticky layer was triggered.
    """
    global active_sticky_layer

    if layer_key not in LAYER_KEYS:
        return False

    active_prefixes = [
        key for key, item in pending_prefixes.items()
        if key in STICKY_PREFIX_KEYS and not item.consumed
    ]

    if not active_prefixes:
        return False

    layer_name = LAYER_KEYS[layer_key]
    active_sticky_layer = layer_name

    for prefix_key in active_prefixes:
        consume_physical_key(prefix_key)

    consumed_physical.add(layer_key)

    debug(f"STICKY-ON {layer_name} via Space + {code_to_name(layer_key)}")
    logging.info(f"Sticky layer enabled: {layer_name}")

    return True


def cancel_sticky_layer() -> bool:
    global active_sticky_layer

    if not active_sticky_layer:
        return False

    logging.info(f"Sticky layer disabled: {active_sticky_layer}")
    active_sticky_layer = None
    return True


def layer_action_for_key(key: int) -> Optional[OutputAction]:
    layer_name = current_active_layer()

    if not layer_name:
        return None

    mapping = LAYER_MAPS.get(layer_name, {})
    names = mapping.get(key)

    if not names:
        return None

    return action_from_names(names)


def mark_hold_layers_used() -> None:
    for item in pending_layers.values():
        if item.layer_name in active_hold_layers:
            item.used = True


# =========================
# Normal output logic
# =========================

def press_output_for_physical_key(dev, physical_key: int, action: OutputAction) -> None:
    active_outputs[physical_key] = action
    press_action(dev, action)


def handle_passthrough_down(dev, key: int) -> None:
    action = action_from_physical_key(key)

    if action is None:
        debug(f"SKIP-DOWN {code_to_name(key)}")
        return

    press_output_for_physical_key(dev, key, action)


def handle_key_down(dev, key: int) -> None:
    # 1. Sticky cancel has high priority.
    if key == STICKY_CANCEL_KEY and active_sticky_layer:
        cancel_sticky_layer()
        consumed_physical.add(key)
        return

    # 2. Sticky trigger: Space + F.
    # This must run before ordinary layer activation.
    if trigger_sticky_layer(key):
        return

    # 3. Prefix keys, e.g. Space.
    # Space is delayed so Space + F can become sticky.
    if key in STICKY_PREFIX_KEYS:
        start_prefix(key)
        return

    # 4. Layer keys, e.g. F.
    if key in LAYER_KEYS:
        flush_pending_prefixes_as_taps(dev)
        resolve_pending_home_rows_before_other_key(dev)
        start_hold_layer(key)
        return

    # 5. Home-row modifiers always have priority over layer mapping.
    if key in HOME_ROW_MODS:
        flush_pending_prefixes_as_taps(dev)
        start_home_row(key)
        return

    # 6. Normal key while a prefix/home-row is pending.
    flush_pending_prefixes_as_taps(dev)
    resolve_pending_home_rows_before_other_key(dev)

    # 7. Active layer mapping.
    layer_action = layer_action_for_key(key)

    if layer_action:
        mark_hold_layers_used()
        debug(f"LAYER-MAP {code_to_name(key)}")
        press_output_for_physical_key(dev, key, layer_action)
        return

    # 8. Normal passthrough.
    handle_passthrough_down(dev, key)


def handle_key_up(dev, key: int) -> None:
    pressed_physical.discard(key)

    # If this physical key already produced an active output,
    # release exactly that output.
    if key in active_outputs:
        release_active_output_for_physical_key(dev, key)
        consumed_physical.discard(key)
        return

    if key in pending_home_rows:
        finish_home_row(dev, key)
        consumed_physical.discard(key)
        return

    if key in pending_layers:
        finish_hold_layer(dev, key)
        consumed_physical.discard(key)
        return

    if key in pending_prefixes:
        finish_prefix(dev, key)
        consumed_physical.discard(key)
        return

    if key in consumed_physical:
        debug(f"UP-CONSUMED {code_to_name(key)}")
        consumed_physical.discard(key)
        return

    # Fallback: release same key.
    action = action_from_physical_key(key)

    if action:
        release_action(dev, action)


def handle_key_repeat(dev, key: int) -> None:
    # Repeats for active remaps are intentionally ignored for now.
    # This avoids strange repeated layer symbols.
    if key in active_outputs:
        return

    if key in HOME_ROW_MODS or key in LAYER_KEYS or key in STICKY_PREFIX_KEYS:
        return

    action = action_from_physical_key(key)

    if action:
        repeat_virtual_key(dev, action.key)


def handle_signal(signum, frame) -> None:
    global running
    running = False


# =========================
# uinput device creation
# =========================

def build_output_keys() -> list[int]:
    output_keys: set[int] = set()

    for code in range(1, 256):
        key = code_to_uinput_key(code)
        if key is not None:
            output_keys.add(key)

    # Make sure all configured layer/modifier keys are present.
    for names in MODIFIER_ACTIONS.values():
        action = action_from_names(names)
        output_keys.add(action.key)
        output_keys.update(action.mods)

    for layer_map in LAYER_MAPS.values():
        for names in layer_map.values():
            action = action_from_names(names)
            output_keys.add(action.key)
            output_keys.update(action.mods)

    return list(output_keys)


# =========================
# Main
# =========================

def main() -> None:
    global running

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    source = InputDevice(DEVICE)

    out = uinput.Device(
        build_output_keys(),
        name="homerow-layer-remapper",
    )

    logging.info("Starting homerow.py")
    logging.info(f"Grabbing {source.path}: {source.name}")
    logging.info(f"Tapping term: {TAPPING_TERM_MS} ms")
    logging.info("Panic chord: Left Ctrl + Space + Esc")
    logging.info("Sticky layer: Space + F")
    logging.info("Sticky cancel: Esc")
    logging.info("Press Ctrl+C to stop. If run from systemd: systemctl --user stop homerow")

    source.grab()

    try:
        while running:
            event = source.read_one()

            if event is None:
                time.sleep(0.001)
                process_home_row_timers(out)
                continue

            if event.type != ecodes.EV_KEY:
                continue

            key_event = categorize(event)
            key = key_event.scancode
            value = key_event.keystate

            if value == key_event.key_down:
                pressed_physical.add(key)

                if DEBUG_EVENTS:
                    logging.info(f"DOWN {key:3} {code_to_name(key)}")

                # Panic chord must use physical keys and run before remap logic.
                if PANIC_KEYS.issubset(pressed_physical):
                    logging.warning("Panic chord pressed. Exiting.")
                    running = False
                    break

                handle_key_down(out, key)

            elif value == key_event.key_up:
                if DEBUG_EVENTS:
                    logging.info(f"UP   {key:3} {code_to_name(key)}")

                handle_key_up(out, key)

            elif value == key_event.key_hold:
                if DEBUG_EVENTS:
                    logging.info(f"HOLD {key:3} {code_to_name(key)}")

                handle_key_repeat(out, key)

    finally:
        logging.info("Cleaning up.")

        # Release remapped/passthrough outputs first.
        for physical_key in list(active_outputs.keys()):
            release_active_output_for_physical_key(out, physical_key)

        active_outputs.clear()

        # Release every virtual key still held.
        release_all_virtual_keys(out)

        pending_home_rows.clear()
        pending_layers.clear()
        pending_prefixes.clear()
        active_hold_layers.clear()
        consumed_physical.clear()
        pressed_physical.clear()

        try:
            source.ungrab()
        except OSError:
            pass

        logging.info("Stopped.")


if __name__ == "__main__":
    main()
