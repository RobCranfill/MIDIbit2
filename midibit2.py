"""MIDI Practice Monitor

a.k.a. MIDI-bit - A fitbit for your MIDI keyboard

(c)2026 Rob Cranfill

See https://github.com/RobCranfill/MIDIbit2

Version 2: Two accumulated times - "practice" and "play".
2.1: Use EEPROM instead of stupid dev/run mode as before.

For CircuitPython, on the device known as 
"Adafruit Feather RP2040 with USB Type A Host" (whew!)
(Adafruit Product ID: 5723)

    TODO:

    Not done:
     - !!! when in play mode, going back to practice mode doesn't save play value.
     - show more info at startup? 
     - save prac/play mode?

    Things done, I think:
     - Use EEPROM instead of filesystem to persist practice time.
     - show message when changing backlight level.
     - show something when scanning for MIDI.
     - if looking for MIDI, don't timeout and blank the screen.
     - if looking for MIDI and a device gets plugged in, un-blank.
     - erase "Found midi device" message at start.

    Can't reproduce?
     - something wrong with "Found Roland Digital Piano" message at start - wraps wrong.
     - WEIRD BEHAVIOR - LOW MEMORY???
        - working ok now? (the initial text painting is kinda slow but ok, kinda cool)

"""

# stdlibs
import board
import digitalio
import gc
import os
import struct
import supervisor
import time
import usb.core

# adafruit libs
import adafruit_24lc32
import adafruit_datetime as datetime
import adafruit_midi
import adafruit_midi.midi_message
import neopixel


# FIXME: this seems clunky. can't we do this more succinctly?
from adafruit_midi.control_change import ControlChange
from adafruit_midi.note_off import NoteOff
from adafruit_midi.note_on import NoteOn
from adafruit_midi.pitch_bend import PitchBend

import adafruit_usb_host_midi

# Our libs
import tft_144_display as display_144
import midi_state_machine
# import midibit_defines as DEF

MIDIBIT_VERSION_STRING = "2.1.0"

# TODO: how does this affect responsiveness? buffering? what-all??
MIDI_TIMEOUT = .1

# Timeouts, in seconds.
SESSION_TIMEOUT = 15
DISPLAY_IDLE_TIMEOUT = 60 # for display blanking

BG_FILE_NAME = "background.bmp" # default, to start with. FIXME
BG_DIR = "/bmps/"

# Keyboard "attention" sequence MIDI notes: G G G Eb F F F D
MIDI_TRIGGER_SEQ_PREFIX = (67, 67, 67, 63, 65, 65, 65, 62)

# Post-trigger 'command' note
MIDI_TRIGGER_SEQ_RESET           = MIDI_TRIGGER_SEQ_PREFIX + (60,) # middle C
MIDI_TRIGGER_SEQ_TOGGLE_PRACTICE = MIDI_TRIGGER_SEQ_PREFIX + (62,) # D " " " 
MIDI_TRIGGER_SEQ_BACKLIGHT       = MIDI_TRIGGER_SEQ_PREFIX + (64,) # E " " "

# These either never worked or were a bad idea
# MIDI_TRIGGER_SEQ_TOGGLE_BOOT = MIDI_TRIGGER_SEQ_PREFIX + (x,)
# MIDI_TRIGGER_SEQ_NEXT_BACKGROUND = MIDI_TRIGGER_SEQ_PREFIX + (y,)


# Indicator colors when looking for MIDI
NO_MIDI_BLINK_COLORS = [0x20_20_20, 0x80_80_80]
ACTIVE_MODE_COLOR = 0x00_00_00
INACTIVE_MODE_COLOR = 0x80_80_80


# TODO: remove? not as useful anymore?
neopixel_ = neopixel.NeoPixel(board.NEOPIXEL, 1)
RUN_MODE_COLOR = (128, 0, 0)
flash_color_ = RUN_MODE_COLOR # FIXME: no longer used
def flash_led(seconds):
    neopixel_.fill(flash_color_)
    time.sleep(seconds)
    neopixel_.fill((0,0,0))


def as_hms(seconds):
    s = str(datetime.timedelta(0, int(seconds)))
    if len(s) == 7:
        s = " " + s
    return s


def show_total_time(disp, practice, play):
    """Input params are integer seconds."""
    disp.set_text_1(as_hms(practice))
    disp.set_text_2(as_hms(play))


def write_u32(eep, index, value):
    '''Write the given 32-bit unsigned int to EEPROM memory'''
    addr = index * 4
    eep[addr:addr + 4] = struct.pack('<I', value)
    time.sleep(0.02) # wait for commit; 5ms needed - give it more?


def read_u32(eep, index):
    '''Read the given 32-bit unsigned int from EEPROM memory'''
    addr = index * 4
    return struct.unpack('<I', eep[addr:addr + 4])[0]


def write_session_data(eep, practice_seconds, play_seconds):
    '''Write the integer values to EEPROM.'''
    print(f"write_session_data to EEPROM: {practice_seconds=}, {play_seconds=}")

    write_u32(eep, 0, practice_seconds)
    write_u32(eep, 1, play_seconds)


def read_session_data(eep):
    """Return a tuple of practice & play times (# of seconds) from EEPROM."""
    prac = read_u32(eep, 0)
    play = read_u32(eep, 1)
    return prac, play


def find_midi_device(disp):
    """Does not return until it finds a (suitable?) MIDI device"""

    # does this help weird startup behavior? No,
    # time.sleep(1)

    print("\nLooking for MIDI devices...")

    # display_message_for_a_bit(disp, "Looking for MIDI", delay=1)
    disp.set_text_status("Looking for MIDI....")

    raw_midi = None
    attempt = 1

    no_midi_idle_start_time = time.monotonic()

    while raw_midi is None:

        # gc.collect()
        # print(f"{gc.mem_free()} bytes free")

        all_devices = usb.core.find(find_all=True)
        
        #  no can do 
        # print(f"  Found {len(all_devices)} devices?")
        
        n_devices = 0

        for device in all_devices:
            
            n_devices += 1
            # FIXME: this is not useful?
            print(f" - looking at USB device #{n_devices}: vendor 0x{device.idVendor:04x}, product 0x{device.idProduct:04x}") 

            # I guess this is how we find a MIDI device: try it; if not MIDI, will throw exception.
            try:
                raw_midi = adafruit_usb_host_midi.MIDI(device, timeout=MIDI_TIMEOUT)
                print(f" ^ MIDI OK for {device.product=}")
                if device.product is None:
                    print("FUNNY DEVICE; SKIPPING!")
                    continue
                else:
                   break

            except ValueError:
                print(" * adafruit_usb_host_midi.MIDI: ValueError?")
                continue
            except Exception as e:
                    print(f" * adafruit_usb_host_midi.MIDI: {e}")

        print(f"  Done iterating MIDI devices, found {raw_midi}")

        # Looked at all devices, didn't find MIDI. Try again.
        if raw_midi is None:

            msg = f"No MIDI device found on try #{attempt}. Sleeping...."
            print(msg)
            display.set_text_status(msg)

            display.set_midi_indicator(NO_MIDI_BLINK_COLORS[0])
            time.sleep(.5)
            display.set_midi_indicator(NO_MIDI_BLINK_COLORS[1])
            time.sleep(.5)

            # No-MIDI timeout; flash LED twice
            if time.monotonic() - no_midi_idle_start_time > DISPLAY_IDLE_TIMEOUT:
                # print("no-MIDI idle timeout!")

                # TODO: check if already blanked
                # FIXME: no blanking for no-midi case?
                # disp.blank_screen(True)

                flash_led(0.01)
                time.sleep(0.1)
                flash_led(0.01)

            attempt += 1
    
    midi_device = None
    try:
        midi_device = adafruit_midi.MIDI(midi_in=raw_midi)
    except Exception as e:
        print(f" * adafruit_midi.MIDI: {e}")

    print(f"  returning {midi_device=}")

    disp.set_text_status(f"Found\n{device.product}")
    time.sleep(2)
    disp.set_text_status("")

    return midi_device


def try_write_session_data(eeprom, disp, practice_seconds, play_seconds):
    '''Write the given elapsed time to EEPROM. Display errors as needed.'''

    write_session_data(eeprom, int(practice_seconds), int(play_seconds))
    display_message_for_a_bit(disp, "DATA SAVED")


def display_message_for_a_bit(disp, text, delay=2):
    disp.set_text_status(str(text))
    time.sleep(delay)
    disp.set_text_status("")


def show_splash(disp):
    """Show startup screen"""
    disp.set_label_1("MidiBit")
    disp.set_text_1(MIDIBIT_VERSION_STRING)
    disp.set_text_status("MidiBit starting...")
    time.sleep(4)


def set_display_practice_active(disp, is_practice):
    """Toggle the prac/play display mode, coloring the fields appropriately."""

    color_1 = ACTIVE_MODE_COLOR   if is_practice else INACTIVE_MODE_COLOR
    color_2 = INACTIVE_MODE_COLOR if is_practice else ACTIVE_MODE_COLOR

    disp.set_label_1_color(color_1)
    disp.set_text_1_color(color_1)
    disp.set_label_2_color(color_2)
    disp.set_text_2_color(color_2)


def main():
    pass


def showmem():
    gc.collect()
    print(f"{gc.mem_free()=}")
  

# ------------------------------------------------------------------------------
# ------------------------------------------------------------------------------
print("Version 2.alpha")

# wait for USB ready - needed??
# time.sleep(2)

# turn off auto-reload, cuz it's a pain
supervisor.runtime.autoreload = False
print(f"{supervisor.runtime.autoreload=}")

# I was getting OOM errors around this, but I guess it was a fluke.
# showmem()

# The display.
#
display = display_144.TFT144Display(board.D5, board.D6, board.D9, board.D10, 
                                    # True, BG_FILE_NAME, 90)
                                    True, None, 90)
# showmem()

show_splash(display)

display.set_label_1("Practice")
display.set_label_2("Play")
display.set_text_2("??") # for now

# for the bitmap background
BG_FILES = os.listdir(BG_DIR)
BG_FILES.sort()
print(f"{BG_FILES=}")
bg_file_index = 0

BACKLIGHT_LEVELS = [10, 25, 50, 75, 100]
backlight_level_index = 3
display.set_bl_percent(BACKLIGHT_LEVELS[backlight_level_index])
display.set_midi_indicator(NO_MIDI_BLINK_COLORS[0])


# V2: the big diff!
# Determines whether we accumulate to prac_seconds or play_seconds
practice_not_play_mode = True

# NOTES FOR UPDATE
#  prac_seconds: practice time, accumulated to when in right mode, and saved.
#  play_seconds: new 'play' mode time, ditto.


# Set the colors of the labels accordingly
set_display_practice_active(display, practice_not_play_mode)

# Initialize I2C EEPROM storage.
eeprom = adafruit_24lc32.EEPROM_I2C(board.I2C())

# Load previous total time from EEPROM.
prac_seconds, play_seconds = read_session_data(eeprom)
print(f"Read session data from EEPROM: {prac_seconds=}, {play_seconds=}")

show_total_time(display, prac_seconds, play_seconds)

last_event_time = time.monotonic()
in_session = False
session_start_time = 0
session_length = 0


# last_displayed_time is the (integer) time we last displayed; only update if changed.
# (The time itself is a float that's always changing.)
# 
last_displayed_time = int(prac_seconds if practice_not_play_mode else play_seconds)

idle_start_time = time.monotonic()
idle_led_blip_time = idle_start_time

# State machines to look for trigger sequences.
#
# A state machine to watch for the "reset" sequence.
msm_reset = midi_state_machine.midi_state_machine(MIDI_TRIGGER_SEQ_RESET)

# FSM to advance the backlight
msm_backlight = midi_state_machine.midi_state_machine(MIDI_TRIGGER_SEQ_BACKLIGHT)

# FSM to toggle practice/play mode
msm_toggle_practice = midi_state_machine.midi_state_machine(MIDI_TRIGGER_SEQ_TOGGLE_PRACTICE)


# Unimplemented triggers

# # A state machine to watch for the "toggle boot mode" sequence.
# msm_toggle_boot = midi_state_machine.midi_state_machine(MIDI_TRIGGER_SEQ_TOGGLE_BOOT)

# # Display next background?
# msm_next_background = midi_state_machine.midi_state_machine(MIDI_TRIGGER_SEQ_NEXT_BACKGROUND)


# Main event loop. Does not exit.
#
midi_device = None
msg_number = 0
display_is_blanked = False

while True:

    # ok? seems to be.
    # gc.collect()
    # print(f"{gc.mem_free()} bytes free")

    # This doesn't return until we have a MIDI device.
    # TODO: Is it always a *usable* device? No. Something funny here.
    #
    if midi_device is None:

        print("MEL loking for MIDI....")

        # Note (haha) that find_midi_device doesn't return until it finds something.
        #
        # TODO: check for None?
        midi_device = find_midi_device(display)
        print("  back from find_midi_device")

        # stop screen timeout immediately after finding ?
        last_event_time = time.monotonic()
        display.blank_screen(False) # ok?

    # print(f"waiting for event; {in_session=}")
    # TODO: remove this as 'else' to fix one-off error?
    # else:

    try:
        msg = midi_device.receive()
    except usb.core.USBError as e:
        print(f" ** midi_device.receive: usb.core.USBError: '{e}'")

        # Assume this is a MIDI disconnect?
        if in_session:

            # FIXME: still wrong for V2?
            if practice_not_play_mode:
                print(f"* Force write: {prac_seconds+session_length=}, {play_seconds=}")
                try_write_session_data(eeprom, display, prac_seconds+session_length, play_seconds)
            else:
                print(f"* Force write: {prac_seconds=}, {play_seconds+session_length=}")
                try_write_session_data(eeprom, display, prac_seconds, play_seconds+session_length)

            # TODO: end the session?

        last_event_time = time.monotonic()

        midi_device = None
        continue


    event_time = time.monotonic()


    # TODO: This acts on *any* kind of MIDI message - on, off, CC, etc.
    # Should we only pay attention to NoteOn events?
    # 
    if msg:
        msg_number += 1

        if not isinstance(msg, NoteOn):
            # print(f"Not a MIDI ON message! ({msg_number})")
            # print(f"  > midi msg: {msg} @ {event_time:.1f}")
            continue
    
        # print(f"midi msg: {msg} @ {event_time:.1f}")

        last_event_time = time.monotonic()

        if display_is_blanked:
            display.blank_screen(False)
            display_is_blanked = False

        # FIXME
        display.set_midi_indicator(0x00_FF_00 if msg_number % 2 == 0 else 0xFF_00_00)

        if not in_session:
            print("\nStarting session")
            session_start_time = time.monotonic()
            in_session = True

            # This would only be missing for <1 sec, but hey.
            show_total_time(display, prac_seconds, play_seconds)

        # Look for command sequences.
        if isinstance(msg, NoteOn):

            # Could be a zero-velocity NoteOn which is really a "note off".
            if msg.velocity == 0:
                # print("note off!")
                continue

            if msm_reset.note(msg.note):
                print(f"* Got {MIDI_TRIGGER_SEQ_RESET=}")
                prac_seconds = 0
                play_seconds = 0

                last_displayed_time = 0
                session_length = 0
                session_start_time = time.monotonic()
                show_total_time(display, prac_seconds, play_seconds)

                try_write_session_data(eeprom, display, prac_seconds, play_seconds)

            # elif msm_toggle_boot.note(msg.note):
            #     print(f"* Got {MIDI_TRIGGER_SEQ_TOGGLE_BOOT=}")
            #     toggle_boot_mode(display)

            elif msm_backlight.note(msg.note):
                print(f"* Got {MIDI_TRIGGER_SEQ_BACKLIGHT=}")
                backlight_level_index = (backlight_level_index + 1) % len(BACKLIGHT_LEVELS)
                display.set_bl_percent(BACKLIGHT_LEVELS[backlight_level_index])
                display_message_for_a_bit(display, f"Backlight: {BACKLIGHT_LEVELS[backlight_level_index]}%")

            elif msm_toggle_practice.note(msg.note):
                print(f"* Got {MIDI_TRIGGER_SEQ_TOGGLE_PRACTICE=}")

                practice_not_play_mode = not practice_not_play_mode
                display_message_for_a_bit(display, f"Practice: {practice_not_play_mode}")

                set_display_practice_active(display, practice_not_play_mode)

    # FIXME: this was getting triggered when it wasn't supposed to, and also it blows chow. Removed for now.
            # elif msm_next_background.note(msg.note):
            #     print(f"* Got {MIDI_TRIGGER_SEQ_NEXT_BACKGROUND=}")
            # 
            #     bg_file_index = (bg_file_index + 1) % len(BG_FILES)
            #     display.set_background(BG_DIR + BG_FILES[bg_file_index])
            
            # elif msm_force_write.note(msg.note):
            #     # don't update prac_seconds yet, but write the new value
            #     total_seconds_temp = prac_seconds + session_length
            #     print(f"* Force write: {prac_seconds=}, {total_seconds_temp=}")
            #     try_write_session_data(eeprom, display, total_seconds_temp)

    # else:
    #     # print("  empty message")
    #     pass

    # We have handled the event/note. Now do other stuff.
    #
    if in_session:

        # Session timeout?
        if event_time - last_event_time > SESSION_TIMEOUT:

            # print("\nSESSION_TIMEOUT!")
            in_session = False
            display.set_text_status("")

            if practice_not_play_mode:
                prac_seconds += session_length
            else:
                play_seconds += session_length

            try_write_session_data(eeprom, display, prac_seconds, play_seconds)

            # For idle screen timeout
            idle_start_time = time.monotonic()

        else:

            # Update current session info
            session_length = time.monotonic() - session_start_time
            # print(f"  Session now {as_hms(session_length)}")

            # FIXME: clunky
            if practice_not_play_mode:
                new_prac = prac_seconds + session_length
                if last_displayed_time != int(new_prac):
                    last_displayed_time = int(new_prac)
                    # print(f" updating at {last_displayed_time}")
                    show_total_time(display, new_prac, play_seconds)
            else:
                new_play = play_seconds + session_length
                if last_displayed_time != int(new_play):
                    last_displayed_time = int(new_play)
                    # print(f" updating at {last_displayed_time}")
                    show_total_time(display, prac_seconds, new_play)

    else:
        # print("  not in session...")

        # With-MIDI display timeout
        if time.monotonic() - idle_start_time > DISPLAY_IDLE_TIMEOUT:

            # print("idle timeout!")
            if not display_is_blanked:
                display.blank_screen(True)
                display.set_midi_indicator(0x80_80_80)

            display_is_blanked = True

            # Single flash of LED, once per second.
            if time.monotonic() - idle_led_blip_time > 1:
                flash_led(0.01)
                idle_led_blip_time = time.monotonic()

