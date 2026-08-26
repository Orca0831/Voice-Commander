import audioop
import ctypes
import difflib
import gc
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from ctypes import wintypes
from pathlib import Path

# pythonw.exe(콘솔 없는 실행)에서는 stdout/stderr가 None이라 print()가 죽는다.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import numpy as np
import pystray
import sounddevice as sd
from faster_whisper import WhisperModel
from PIL import Image, ImageDraw

BASE_DIR = Path(__file__).resolve().parent
COMMANDS_PATH = BASE_DIR / "commands.json"

WHISPER_SIZE = "small"
WHISPER_SAMPLE_RATE = 16000
CHUNK_MS = 30
SILENCE_DURATION = 0.8
MIN_SPEECH_DURATION = 0.3
MAX_SPEECH_DURATION = 8.0
COOLDOWN_SECONDS = 1.5
PRE_ROLL_MS = 300  # 발화 감지 직전 오디오를 미리 버퍼링해서 초성 잘림 방지
AWAKE_TIMEOUT = 6.0  # 호출어만 부른 뒤 명령을 기다리는 시간(초)
GAME_CHECK_INTERVAL = 3.0  # 전체화면/게임 프로세스 감지 주기(초)

STEAMAPPS_DIRS = [
    Path("C:/Program Files (x86)/Steam/steamapps"),
    Path("C:/Program Files/Steam/steamapps"),
]
START_MENU_DIRS = [
    Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
    Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
]

ICON_COLORS = {
    "idle": (120, 120, 120),
    "listening": (60, 200, 100),
    "processing": (240, 190, 60),
    "awake": (170, 90, 220),
    "executed": (70, 130, 240),
    "no_match": (220, 90, 90),
    "paused": (50, 50, 55),
}


def trim_working_set():
    """del/gc.collect()만으로는 OS에 메모리가 반환되지 않아 Windows에 직접 반환을 요청."""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetProcessWorkingSetSize(kernel32.GetCurrentProcess(), -1, -1)
    except Exception:
        pass


def is_fullscreen_foreground():
    """포그라운드 창이 화면 전체를 덮고 있으면(전체화면 게임/영상) True."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False

        class_name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_name, 256)
        if class_name.value in ("Progman", "WorkerW", ""):
            return False  # 바탕화면

        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        win_w = rect.right - rect.left
        win_h = rect.bottom - rect.top

        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)

        return win_w >= screen_w and win_h >= screen_h
    except Exception:
        return False


def load_commands():
    with open(COMMANDS_PATH, encoding="utf-8") as f:
        return json.load(f)


def build_app_index():
    """설치된 Steam 게임 + 시작 메뉴 바로가기를 모아 별칭 검색용 색인을 만든다."""
    index = []

    for steamapps in STEAMAPPS_DIRS:
        if not steamapps.exists():
            continue
        for acf in steamapps.glob("appmanifest_*.acf"):
            try:
                content = acf.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name_match = re.search(r'"name"\s*"([^"]+)"', content)
            appid_match = re.search(r'"appid"\s*"(\d+)"', content)
            if name_match and appid_match:
                index.append({"name": name_match.group(1), "kind": "steam", "target": appid_match.group(1)})

    for programs_dir in START_MENU_DIRS:
        if not programs_dir.exists():
            continue
        for lnk in programs_dir.rglob("*.lnk"):
            index.append({"name": lnk.stem, "kind": "shortcut", "target": str(lnk)})

    return index


def find_best_app(query, index, cutoff=0.55):
    if not query or not index:
        return None
    q = query.lower().strip()
    lowered = [e["name"].lower() for e in index]
    matches = difflib.get_close_matches(q, lowered, n=1, cutoff=cutoff)
    if matches:
        return index[lowered.index(matches[0])]
    for entry, low in zip(index, lowered):
        if q in low or low in q:
            return entry
    return None


def launch_app_entry(entry):
    if entry["kind"] == "steam":
        os.startfile(f"steam://rungameid/{entry['target']}")
    else:
        os.startfile(entry["target"])


def run_program(path):
    try:
        os.startfile(path)
    except OSError as e:
        print(f"  실행 실패: {e}")


def open_website(url):
    webbrowser.open(url)


def find_action(text, commands):
    for keyword, path in commands.get("programs", {}).items():
        if keyword in text:
            return f"프로그램 실행: {keyword}", lambda p=path: run_program(p)
    for keyword, url in commands.get("websites", {}).items():
        if keyword in text:
            return f"웹사이트 열기: {keyword}", lambda u=url: open_website(u)
    return None, None


def make_icon_image(state):
    color = ICON_COLORS.get(state, ICON_COLORS["idle"])
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = 6
    draw.ellipse((margin, margin, size - margin, size - margin), fill=color)
    return img


def calibrate_noise_floor(device_rate, chunk_frames, seconds=1.0):
    print("주변 소음 측정 중...")
    levels = []
    with sd.InputStream(samplerate=device_rate, channels=1, dtype="int16", blocksize=chunk_frames) as stream:
        n_chunks = max(1, int(seconds * device_rate / chunk_frames))
        for _ in range(n_chunks):
            data, _ = stream.read(chunk_frames)
            levels.append(audioop.rms(bytes(data), 2))
    levels = levels[1:] or levels  # 스트림 시작 직후 첫 청크의 팝 노이즈 제외
    floor = sorted(levels)[len(levels) // 2] if levels else 50  # 중앙값
    threshold = max(floor * 4, 300)
    print(f"소음 기준치: {floor}, 감지 임계값: {threshold}")
    return threshold


def transcribe(model, pcm_bytes_16k, vocab_prompt):
    audio = np.frombuffer(pcm_bytes_16k, dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = model.transcribe(
        audio,
        language="ko",
        beam_size=5,
        vad_filter=False,
        initial_prompt=vocab_prompt,
    )
    return "".join(seg.text for seg in segments).strip()


def record_utterance(stream, chunk_frames, device_rate, threshold, on_listening, is_running, on_idle_tick=None):
    pre_roll_frames = max(1, PRE_ROLL_MS // CHUNK_MS)
    pre_roll = deque(maxlen=pre_roll_frames)
    buffer = bytearray()
    silence_time = 0.0
    speech_time = 0.0
    recording = False

    while True:
        if not is_running():
            return None
        data, _ = stream.read(chunk_frames)
        data = bytes(data)
        level = audioop.rms(data, 2)

        if not recording:
            if level > threshold:
                recording = True
                silence_time = 0.0
                on_listening()
                for old_chunk in pre_roll:
                    buffer.extend(old_chunk)
                    speech_time += CHUNK_MS / 1000
                buffer.extend(data)
                speech_time += CHUNK_MS / 1000
            else:
                pre_roll.append(data)
                if on_idle_tick:
                    on_idle_tick()
                continue
        else:
            buffer.extend(data)
            speech_time += CHUNK_MS / 1000
            if level > threshold:
                silence_time = 0.0
            else:
                silence_time += CHUNK_MS / 1000
                if silence_time >= SILENCE_DURATION:
                    break

        if speech_time >= MAX_SPEECH_DURATION:
            break

    if not recording or speech_time < MIN_SPEECH_DURATION:
        return None

    pcm_16k, _ = audioop.ratecv(bytes(buffer), 2, 1, device_rate, WHISPER_SAMPLE_RATE, None)
    return pcm_16k


class VoiceCommander:
    def __init__(self):
        self.commands = load_commands()
        self.wake_words = [w for w in self.commands.get("wake_words", []) if w]
        self.game_processes = [p.lower() for p in self.commands.get("game_processes", [])]
        self.aliases = self.commands.get("aliases", {})
        self.app_index = []
        self.last_text = "(아직 없음)"
        self.running = True
        self.game_active = False

    def menu(self):
        return pystray.Menu(
            pystray.MenuItem(lambda item: f"마지막 인식: {self.last_text}", None, enabled=False),
            pystray.MenuItem(
                lambda item: "상태: 게임 중(일시정지)" if self.game_active else "상태: 듣는 중",
                None, enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("종료", self.quit),
        )

    def quit(self, icon, item):
        self.running = False
        icon.stop()

    def set_state(self, icon, state):
        icon.icon = make_icon_image(state)

    def _explicit_game_running(self):
        if not self.game_processes:
            return False
        try:
            result = subprocess.run(
                ["tasklist"], capture_output=True, text=True, timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            running = result.stdout.lower()
        except Exception:
            return False
        return any(p in running for p in self.game_processes)

    def game_monitor(self):
        while self.running:
            active = is_fullscreen_foreground() or self._explicit_game_running()
            if active != self.game_active:
                print("게임/전체화면 감지됨 - 일시정지" if active else "게임 종료 감지됨 - 재개")
            self.game_active = active
            time.sleep(GAME_CHECK_INTERVAL)

    def run(self, icon):
        icon.icon = make_icon_image("idle")
        icon.visible = True

        threading.Thread(target=self.game_monitor, daemon=True).start()

        print("설치된 프로그램/Steam 게임 목록 스캔 중...")
        self.app_index = build_app_index()
        print(f"색인된 항목 수: {len(self.app_index)}, 별칭: {list(self.aliases.keys())}")

        device_info = sd.query_devices(None, "input")
        device_rate = int(device_info["default_samplerate"])
        chunk_frames = int(device_rate * CHUNK_MS / 1000)

        all_keywords = list(self.commands.get("programs", {}).keys()) + list(self.commands.get("websites", {}).keys())
        vocab_prompt = ", ".join(self.wake_words + all_keywords + list(self.aliases.keys()))
        print(f"호출어: {self.wake_words}")
        print(f"등록된 명령어: {all_keywords}")

        model = None
        threshold = None
        last_trigger = 0.0
        awake_until = 0.0

        def try_execute(candidate_text):
            label, action = find_action(candidate_text, self.commands)
            if action:
                print(f"  -> {label}")
                action()
                self.set_state(icon, "executed")
                icon.notify(label, "음성 명령 실행됨")
                return True

            alias_hit = next((a for a in self.aliases if a in candidate_text), None)
            if alias_hit:
                entry = find_best_app(self.aliases[alias_hit], self.app_index)
                if entry:
                    print(f"  -> 별칭 실행: {alias_hit} -> {entry['name']}")
                    launch_app_entry(entry)
                    self.set_state(icon, "executed")
                    icon.notify(f"{entry['name']} 실행", "음성 명령 실행됨")
                    return True
                print(f"  -> 별칭 '{alias_hit}'에 매칭되는 설치된 프로그램을 못 찾음")

            self.set_state(icon, "no_match")
            return False

        def check_awake_timeout():
            nonlocal awake_until
            if awake_until and time.time() >= awake_until:
                awake_until = 0.0
                self.set_state(icon, "idle")

        while self.running:
            if self.game_active:
                if model is not None:
                    print("모델 메모리 해제")
                    del model
                    model = None
                    gc.collect()
                    trim_working_set()
                self.set_state(icon, "paused")
                icon.update_menu()
                time.sleep(1.0)
                continue

            if model is None:
                print("Whisper 모델 로딩 중...")
                model = WhisperModel(WHISPER_SIZE, device="cpu", compute_type="int8")
                icon.update_menu()

            if threshold is None:
                threshold = calibrate_noise_floor(device_rate, chunk_frames)
                print("듣는 중입니다.")

            self.set_state(icon, "idle")

            with sd.InputStream(samplerate=device_rate, channels=1, dtype="int16", blocksize=chunk_frames) as stream:
                while self.running and not self.game_active:
                    pcm_16k = record_utterance(
                        stream, chunk_frames, device_rate, threshold,
                        on_listening=lambda: self.set_state(icon, "listening"),
                        is_running=lambda: self.running and not self.game_active,
                        on_idle_tick=check_awake_timeout,
                    )
                    if not self.running or self.game_active:
                        break
                    if pcm_16k is None:
                        self.set_state(icon, "idle")
                        continue

                    self.set_state(icon, "processing")
                    text = transcribe(model, pcm_16k, vocab_prompt).replace(" ", "")
                    if not text:
                        self.set_state(icon, "idle")
                        continue

                    print(f"인식: {text}")
                    self.last_text = text
                    icon.update_menu()

                    now = time.time()
                    if now - last_trigger < COOLDOWN_SECONDS:
                        self.set_state(icon, "idle")
                        continue

                    if not self.wake_words:
                        # 호출어 미설정 시 예전처럼 모든 문장에서 바로 명령 탐색
                        if try_execute(text):
                            last_trigger = now
                        time.sleep(0.4)
                        self.set_state(icon, "idle")
                        continue

                    wake_hit = next((w for w in self.wake_words if w in text), None)
                    matched = False

                    if wake_hit:
                        remainder = text.replace(wake_hit, "").strip()
                        if remainder and try_execute(remainder):
                            matched = True
                        else:
                            awake_until = now + AWAKE_TIMEOUT
                            self.set_state(icon, "awake")
                            icon.notify("네, 말씀하세요", self.wake_words[0])
                    elif now < awake_until:
                        matched = try_execute(text)
                        awake_until = 0.0
                    else:
                        # 호출어 없이 한 말: 명령으로 취급하지 않고 무시
                        self.set_state(icon, "idle")

                    if matched:
                        last_trigger = now

                    time.sleep(0.4)
                    if now >= awake_until:
                        self.set_state(icon, "idle")


def main():
    commander = VoiceCommander()
    icon = pystray.Icon("voice_commander", make_icon_image("idle"), "Voice Commander", commander.menu())
    icon.run(setup=commander.run)


if __name__ == "__main__":
    main()
