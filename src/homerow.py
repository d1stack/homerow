#!/usr/bin/env python3

import signal
import time
from dataclasses import dataclass
import uinput
from evdev import InputDevice, ecodes, categorize

import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s"
)

DEVICE = "/dev/input/event16"
TAPPING_TERM_MS = 150

HOME_ROW_MODS = {
    # ASDF
    ecodes.KEY_A: (uinput.KEY_A, uinput.KEY_LEFTCTRL),
    ecodes.KEY_S: (uinput.KEY_S, uinput.KEY_LEFTSHIFT),
    ecodes.KEY_D: (uinput.KEY_D, uinput.KEY_LEFTALT),

    # HJKL
    ecodes.KEY_SEMICOLON: (uinput.KEY_SEMICOLON, uinput.KEY_LEFTCTRL),
    ecodes.KEY_L: (uinput.KEY_L, uinput.KEY_LEFTSHIFT),
    ecodes.KEY_K: (uinput.KEY_K, uinput.KEY_LEFTALT),

    ecodes.KEY_M: (uinput.KEY_M, uinput.KEY_ESC),
}

PANIC_KEYS = {
    ecodes.KEY_LEFTCTRL,
    ecodes.KEY_SPACE,
    ecodes.KEY_ESC,
}


@dataclass
class PendingKey:
    tap_key: int
    mod_key: int
    pressed_at: float
    is_modifier_active: bool = False


pressed_physical = set()
pending = {}
active_modifiers = set()
running = True


def now():
    return time.monotonic()


def code_to_names(code):
    names = ecodes.KEY.get(code)

    if not names:
        return []

    if isinstance(names, str):
        return [names]

    return names



def code_to_name(code):
    names = code_to_names(code)
    return names[0] if names else str(code)


def code_to_uinput_key(code):
    for name in code_to_names(code):
        key = getattr(uinput, name, None)
        if key is not None:
            return key

    return None


def emit_key(dev, key, value):
    if key is not None:
        dev.emit(key, value)


def tap(dev, key):
    emit_key(dev, key, 1)
    emit_key(dev, key, 0)


def activate_modifier(dev, physical_key):
    item = pending.get(physical_key)

    if not item or item.is_modifier_active:
        return

    # TODO: better logging - dev mode?
    # print(f"MOD-DOWN {code_to_name(physical_key)}")
    emit_key(dev, item.mod_key, 1)

    item.is_modifier_active = True
    active_modifiers.add(item.mod_key)


def release_modifier(dev, physical_key):
    item = pending.get(physical_key)

    if not item or not item.is_modifier_active:
        return

    # TODO: better logging - dev mode?
    # print(f"MOD-UP   {code_to_name(physical_key)}")
    emit_key(dev, item.mod_key, 0)

    active_modifiers.discard(item.mod_key)


def release_all_modifiers(dev):
    for mod in list(active_modifiers):
        emit_key(dev, mod, 0)

    active_modifiers.clear()


def should_become_modifier(physical_key):
    item = pending.get(physical_key)

    if not item:
        return False

    elapsed_ms = (now() - item.pressed_at) * 1000
    return elapsed_ms >= TAPPING_TERM_MS

def handle_other_key_down(out, key):
    for physical_key in list(pending.keys()):
        item = pending.get(physical_key)
        if not item:
            continue

        elapsed_ms = (now() - item.pressed_at) * 1000

        if elapsed_ms >= TAPPING_TERM_MS:
            activate_modifier(out, physical_key)
        else:
            # TODO: better logging - dev mode?
            # print(f"ROLL-TAP   {code_to_name(physical_key)} {elapsed_ms:.1f} ms")
            tap(out, item.tap_key)
            pending.pop(physical_key, None)

    emit_key(out, code_to_uinput_key(key), 1)

# def handle_other_key_down(out, key):
#     for physical_key in list(pending.keys()):
#         activate_modifier(out, physical_key)
#
#     emit_key(out, code_to_uinput_key(key), 1)


def handle_home_row_down(key):
    tap_key, mod_key = HOME_ROW_MODS[key]

    pending[key] = PendingKey(
        tap_key=tap_key,
        mod_key=mod_key,
        pressed_at=now(),
    )


def handle_home_row_up(out, key):
    item = pending.get(key)

    if not item:
        return

    elapsed_ms = (now() - item.pressed_at) * 1000

    if item.is_modifier_active:
        release_modifier(out, key)
    elif elapsed_ms >= TAPPING_TERM_MS:
        # TODO: better logging - dev mode?
        # print(f"HOLD-ALONE {code_to_name(key)} {elapsed_ms:.1f} ms")
        emit_key(out, item.mod_key, 1)
        emit_key(out, item.mod_key, 0)
    else:
        # TODO: better logging - dev mode?
        # print(f"TAP        {code_to_name(key)} {elapsed_ms:.1f} ms")
        tap(out, item.tap_key)

    pending.pop(key, None)


def handle_signal(signum, frame):
    global running
    running = False


def main():
    global running

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    source = InputDevice(DEVICE)

    output_keys = [
        uinput.KEY_H,
        uinput.KEY_G,
        uinput.KEY_L,
        uinput.KEY_K,
        uinput.KEY_LEFTCTRL,
        uinput.KEY_LEFTSHIFT,
        uinput.KEY_LEFTALT,
        uinput.KEY_LEFTMETA,
    ]

    for code in range(1, 256):
        key = code_to_uinput_key(code)
        if key is not None:
            output_keys.append(key)

    out = uinput.Device(
        list(set(output_keys)),
        name="home-row-mods",
    )

    logging.info("Starging homerow.py...")
    logging.info(f"Grabbing {source.path}: {source.name}")
    logging.info(f"Tapping term: {TAPPING_TERM_MS} ms")
    logging.info("Panic chord: Left Ctrl + Space + Esc")
    logging.info("Press Ctrl+C to stop. If run from systemd - systemd stop homerow")

    source.grab()

    try:
        while running:
            event = source.read_one()

            if event is None:
                time.sleep(0.001)

                for physical_key in list(pending.keys()):
                    if should_become_modifier(physical_key):
                        activate_modifier(out, physical_key)

                continue

            if event.type != ecodes.EV_KEY:
                continue

            key_event = categorize(event)
            key = key_event.scancode
            value = key_event.keystate
            name = code_to_name(key)

            if value == key_event.key_down:
                pressed_physical.add(key)
                # TODO: better logging - dev mode?
                # print(f"DOWN       {key:3} {name}")

                if PANIC_KEYS.issubset(pressed_physical):
                    logging.warning("Panic chord pressed. Exiting.")
                    running = False
                    break

                if key in HOME_ROW_MODS:
                    handle_home_row_down(key)
                else:
                    handle_other_key_down(out, key)

            elif value == key_event.key_up:
                pressed_physical.discard(key)
                # TODO: better logging - dev mode?
                # print(f"UP         {key:3} {name}")

                if key in HOME_ROW_MODS:
                    handle_home_row_up(out, key)
                else:
                    emit_key(out, code_to_uinput_key(key), 0)

            elif value == key_event.key_hold:
                # TODO: better logging - dev mode?
                # print(f"HOLD       {key:3} {name}")

                if key not in HOME_ROW_MODS:
                    emit_key(out, code_to_uinput_key(key), 2)

    finally:
        logging.info("Cleaning up.")
        release_all_modifiers(out)

        try:
            source.ungrab()
        except OSError:
            pass


if __name__ == "__main__":
    main()
