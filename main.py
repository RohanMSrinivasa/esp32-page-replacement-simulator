import time
from machine import Pin, I2C, PWM
from ssd1306 import SSD1306_I2C

# ---------------- OLED & PIN DEFINITIONS ----------------
SCREEN_WIDTH = 128
SCREEN_HEIGHT = 64
OLED_ADDR = 0x3C

PIN_SDA = 21
PIN_SCL = 22

PAGE_PINS = [18, 19, 23, 25, 26]  # P1, P2, P3, P4, P5
PIN_ALGO_BTN = 27
PIN_RESET_BTN = 32

PIN_LED_HIT = 4      # Green LED (moved from 16 to 4)
PIN_LED_FAULT = 5    # Red LED (moved from 17 to 5)
PIN_BUZZER = 33      # Optional buzzer

NUM_FRAMES = 3
DEBOUNCE_MS = 50
LED_PULSE_MS = 900

# ---------------- HARDWARE SETUP ----------------
i2c = I2C(0, scl=Pin(PIN_SCL), sda=Pin(PIN_SDA), freq=400000)
oled = SSD1306_I2C(SCREEN_WIDTH, SCREEN_HEIGHT, i2c, addr=OLED_ADDR)

led_hit = Pin(PIN_LED_HIT, Pin.OUT)
led_fault = Pin(PIN_LED_FAULT, Pin.OUT)
led_hit.value(0)
led_fault.value(0)

buzzer_pwm = PWM(Pin(PIN_BUZZER))
buzzer_pwm.duty_u16(0)

# ---------------- DEBOUNCED BUTTON CLASS ----------------
class DebouncedButton:
    def __init__(self, pin_num):
        self.pin = Pin(pin_num, Pin.IN, Pin.PULL_UP)
        reading = self.pin.value() == 0
        self.stable_state = reading
        self.last_reading = reading
        self.last_debounce_ms = time.ticks_ms()

    def was_pressed(self, now_ms):
        reading = self.pin.value() == 0
        if reading != self.last_reading:
            self.last_debounce_ms = now_ms
            self.last_reading = reading

        if time.ticks_diff(now_ms, self.last_debounce_ms) > DEBOUNCE_MS:
            if reading != self.stable_state:
                self.stable_state = reading
                if self.stable_state:
                    return True
        return False


page_buttons = [DebouncedButton(p) for p in PAGE_PINS]
algo_button = DebouncedButton(PIN_ALGO_BTN)
reset_button = DebouncedButton(PIN_RESET_BTN)

# ---------------- MEMORY MODEL STATE ----------------
# 0 means empty frame; 1..5 represent pages P1..P5
frames = [0] * NUM_FRAMES
frame_insert_seq = [0] * NUM_FRAMES
frame_last_used = [0] * NUM_FRAMES

global_step_counter = 0
use_lru = False  # False = FIFO, True = LRU

current_request_page = 0
last_was_hit = False
has_requested_once = False
replaced_page = 0

total_hits = 0
total_faults = 0

led_clear_ms = None
tone_end_ms = None


def play_tone(freq_hz, duration_ms, now_ms):
    global tone_end_ms
    if freq_hz > 0 and duration_ms > 0:
        buzzer_pwm.freq(freq_hz)
        buzzer_pwm.duty_u16(16384)  # ~25% duty cycle
        tone_end_ms = time.ticks_add(now_ms, duration_ms)


def update_timers(now_ms):
    global led_clear_ms, tone_end_ms
    if led_clear_ms is not None and time.ticks_diff(now_ms, led_clear_ms) >= 0:
        led_hit.value(0)
        led_fault.value(0)
        led_clear_ms = None

    if tone_end_ms is not None and time.ticks_diff(now_ms, tone_end_ms) >= 0:
        buzzer_pwm.duty_u16(0)
        tone_end_ms = None


def trigger_indicators(is_hit, now_ms):
    global led_clear_ms
    if is_hit:
        led_hit.value(1)
        led_fault.value(0)
        play_tone(1400, 100, now_ms)
    else:
        led_fault.value(1)
        led_hit.value(0)
        play_tone(420, 220, now_ms)
    led_clear_ms = time.ticks_add(now_ms, LED_PULSE_MS)


def fmt_page(page_num):
    return "--" if page_num == 0 else "P{}".format(page_num)


def update_oled():
    oled.fill(0)

    # Line 1: Header & Algorithm
    algo_label = "LRU" if use_lru else "FIFO"
    oled.text("OS MEM [{}]".format(algo_label), 0, 0, 1)
    oled.hline(0, 10, 128, 1)

    # Line 2: 3 Physical Memory Frames
    f_line = "F1:{} F2:{} F3:{}".format(
        fmt_page(frames[0]),
        fmt_page(frames[1]),
        fmt_page(frames[2]),
    )
    oled.text(f_line, 0, 14, 1)

    # Line 3: Current Request & Hit/Fault
    if not has_requested_once:
        oled.text("Req:NONE Ready", 0, 26, 1)
    else:
        status = "HIT!" if last_was_hit else "FAULT!"
        oled.text("Req:P{} -> {}".format(current_request_page, status), 0, 26, 1)

    # Line 4: Replaced Page
    if has_requested_once and not last_was_hit and replaced_page > 0:
        oled.text("Replaced: P{}".format(replaced_page), 0, 38, 1)
    else:
        oled.text("Replaced: NONE", 0, 38, 1)

    # Line 5: Counters
    oled.text("Hits:{} Faults:{}".format(total_hits, total_faults), 0, 52, 1)

    oled.show()


def reset_memory(now_ms):
    global frames, frame_insert_seq, frame_last_used
    global global_step_counter, current_request_page, replaced_page
    global last_was_hit, has_requested_once, total_hits, total_faults, led_clear_ms

    frames = [0] * NUM_FRAMES
    frame_insert_seq = [0] * NUM_FRAMES
    frame_last_used = [0] * NUM_FRAMES
    global_step_counter = 0
    current_request_page = 0
    replaced_page = 0
    last_was_hit = False
    has_requested_once = False
    total_hits = 0
    total_faults = 0
    led_clear_ms = None

    led_hit.value(0)
    led_fault.value(0)
    play_tone(900, 120, now_ms)
    update_oled()
    print("RESET -> Memory cleared")


def find_victim_frame():
    victim_idx = 0
    metrics = frame_last_used if use_lru else frame_insert_seq
    best_metric = metrics[0]

    for i in range(1, NUM_FRAMES):
        if metrics[i] < best_metric:
            best_metric = metrics[i]
            victim_idx = i
    return victim_idx


def handle_page_request(page_num, now_ms):
    global global_step_counter, current_request_page, has_requested_once
    global replaced_page, last_was_hit, total_hits, total_faults

    global_step_counter += 1
    current_request_page = page_num
    has_requested_once = True
    replaced_page = 0

    # 1. Check for existing page (avoids duplicates)
    hit_slot = -1
    for i in range(NUM_FRAMES):
        if frames[i] == page_num:
            hit_slot = i
            break

    if hit_slot != -1:
        last_was_hit = True
        total_hits += 1
        frame_last_used[hit_slot] = global_step_counter
        trigger_indicators(True, now_ms)
        update_oled()
        print("Req P{} -> HIT | Frames: {}".format(page_num, [fmt_page(x) for x in frames]))
        return

    # 2. Page Fault: use empty frame if available
    last_was_hit = False
    total_faults += 1

    empty_slot = -1
    for i in range(NUM_FRAMES):
        if frames[i] == 0:
            empty_slot = i
            break

    if empty_slot != -1:
        frames[empty_slot] = page_num
        frame_insert_seq[empty_slot] = global_step_counter
        frame_last_used[empty_slot] = global_step_counter
    else:
        # 3. Replace victim frame according to FIFO or LRU
        victim = find_victim_frame()
        replaced_page = frames[victim]
        frames[victim] = page_num
        frame_insert_seq[victim] = global_step_counter
        frame_last_used[victim] = global_step_counter

    trigger_indicators(False, now_ms)
    update_oled()
    print(
        "Req P{} -> FAULT (Repl: {}) | Frames: {}".format(
            page_num,
            fmt_page(replaced_page),
            [fmt_page(x) for x in frames],
        )
    )


def main():
    global use_lru
    update_oled()
    print("OS Memory Model (MicroPython) ready.")

    while True:
        now_ms = time.ticks_ms()
        update_timers(now_ms)

        for idx, btn in enumerate(page_buttons):
            if btn.was_pressed(now_ms):
                handle_page_request(idx + 1, now_ms)

        if algo_button.was_pressed(now_ms):
            use_lru = not use_lru
            play_tone(1200 if use_lru else 800, 80, now_ms)
            update_oled()
            print("Algorithm -> {}".format("LRU" if use_lru else "FIFO"))

        if reset_button.was_pressed(now_ms):
            reset_memory(now_ms)

        time.sleep_ms(5)


main()