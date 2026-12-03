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
PIN_FRAMES_BTN = 14               # Optional toggle button for 3 vs 4 frames

PIN_LED_HIT = 4      # Green LED
PIN_LED_FAULT = 5    # Red LED
PIN_BUZZER = 33      # Optional buzzer

MAX_FRAMES = 4
DEFAULT_ACTIVE_FRAMES = 3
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
frames_button = DebouncedButton(PIN_FRAMES_BTN)

# ---------------- MEMORY MODEL STATE ----------------
# 0 means empty frame; 1..5 represent pages P1..P5
active_frames = DEFAULT_ACTIVE_FRAMES
frames = [0] * MAX_FRAMES
frame_insert_seq = [0] * MAX_FRAMES
frame_last_used = [0] * MAX_FRAMES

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
        buzzer_pwm.duty_u16(32768)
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


def active_frame_list():
    return [fmt_page(frames[i]) for i in range(active_frames)]


def update_oled():
    oled.fill(0)

    # Line 1: Header, Algorithm & Frame Count
    algo_label = "LRU" if use_lru else "FIFO"
    oled.text("{} {}F".format(algo_label, active_frames), 0, 0, 1)
    oled.hline(0, 9, 128, 1)

    # Line 2: Frames 1 & 2
    line_f12 = "F1:{} F2:{}".format(fmt_page(frames[0]), fmt_page(frames[1]))
    oled.text(line_f12, 0, 13, 1)

    # Line 3: Frame 3 and (if enabled) Frame 4
    if active_frames == 4:
        line_f34 = "F3:{} F4:{}".format(fmt_page(frames[2]), fmt_page(frames[3]))
    else:
        line_f34 = "F3:{}".format(fmt_page(frames[2]))
    oled.text(line_f34, 0, 23, 1)

    # Line 4: Request & Hit/Fault
    if not has_requested_once:
        oled.text("Req:NONE Ready", 0, 34, 1)
    else:
        status = "HIT!" if last_was_hit else "FAULT!"
        oled.text("Req:P{} -> {}".format(current_request_page, status), 0, 34, 1)

    # Line 5: Replaced Page
    if has_requested_once and not last_was_hit and replaced_page > 0:
        oled.text("Repl: P{}".format(replaced_page), 0, 44, 1)
    else:
        oled.text("Repl: NONE", 0, 44, 1)

    # Line 6: Counters
    oled.text("Hit:{} Fault:{}".format(total_hits, total_faults), 0, 54, 1)

    oled.show()


def clear_oled():
    try:
        oled.fill(0)
        oled.show()
    except Exception:
        pass


def reset_memory(now_ms, play_cue=True):
    global frames, frame_insert_seq, frame_last_used
    global global_step_counter, current_request_page, replaced_page
    global last_was_hit, has_requested_once, total_hits, total_faults, led_clear_ms

    frames = [0] * MAX_FRAMES
    frame_insert_seq = [0] * MAX_FRAMES
    frame_last_used = [0] * MAX_FRAMES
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
    if play_cue:
        play_tone(900, 120, now_ms)
    update_oled()
    print("RESET ({} frames) -> Memory cleared".format(active_frames))


def toggle_frame_count(now_ms):
    global active_frames
    active_frames = 4 if active_frames == 3 else 3
    play_tone(1050, 90, now_ms)
    reset_memory(now_ms, play_cue=False)
    print("Frame count -> {} frames".format(active_frames))


def find_victim_frame():
    victim_idx = 0
    metrics = frame_last_used if use_lru else frame_insert_seq
    best_metric = metrics[0]

    for i in range(1, active_frames):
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

    # 1. Check active frames for existing page
    hit_slot = -1
    for i in range(active_frames):
        if frames[i] == page_num:
            hit_slot = i
            break

    if hit_slot != -1:
        last_was_hit = True
        total_hits += 1
        frame_last_used[hit_slot] = global_step_counter
        trigger_indicators(True, now_ms)
        update_oled()
        print("Req P{} -> HIT | Frames: {}".format(page_num, active_frame_list()))
        return

    # 2. Page Fault: use empty active frame if available
    last_was_hit = False
    total_faults += 1

    empty_slot = -1
    for i in range(active_frames):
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
            active_frame_list(),
        )
    )


def run_belady_demo():
    # Classic sequence showing Belady's Anomaly under FIFO:
    # 3 frames -> 9 faults, 4 frames -> 10 faults
    belady_seq = [1, 2, 3, 4, 1, 2, 5, 1, 2, 3, 4, 5]
    print("=== Belady's Anomaly Check: {} ===".format(belady_seq))

    for policy_label, is_lru_mode in (("FIFO", False), ("LRU", True)):
        for n_frames in (3, 4):
            sim_frames = [0] * n_frames
            sim_insert = [0] * n_frames
            sim_used = [0] * n_frames
            step = 0
            faults = 0
            hits = 0

            for p in belady_seq:
                step += 1
                hit_idx = -1
                for i in range(n_frames):
                    if sim_frames[i] == p:
                        hit_idx = i
                        break
                if hit_idx != -1:
                    hits += 1
                    sim_used[hit_idx] = step
                else:
                    faults += 1
                    empty_idx = -1
                    for i in range(n_frames):
                        if sim_frames[i] == 0:
                            empty_idx = i
                            break
                    if empty_idx != -1:
                        sim_frames[empty_idx] = p
                        sim_insert[empty_idx] = step
                        sim_used[empty_idx] = step
                    else:
                        metric_arr = sim_used if is_lru_mode else sim_insert
                        victim = 0
                        for i in range(1, n_frames):
                            if metric_arr[i] < metric_arr[victim]:
                                victim = i
                        sim_frames[victim] = p
                        sim_insert[victim] = step
                        sim_used[victim] = step

            final_state = ["P{}".format(x) if x != 0 else "--" for x in sim_frames]
            print(
                "{} | {}F -> Hits: {}, Faults: {} | Final: {}".format(
                    policy_label, n_frames, hits, faults, final_state
                )
            )


def main():
    global use_lru
    update_oled()
    print("OS Memory Model (3/4 Frames + Belady) ready.")
    print("Type run_belady_demo() in Thonny Shell to compare 3F vs 4F.")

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

        if frames_button.was_pressed(now_ms):
            toggle_frame_count(now_ms)

        if reset_button.was_pressed(now_ms):
            reset_memory(now_ms)

        time.sleep_ms(5)


try:
    main()
except KeyboardInterrupt:
    clear_oled()
    buzzer_pwm.duty_u16(0)
    led_hit.value(0)
    led_fault.value(0)
    print("\nStopped and cleared OLED.")