#!/usr/bin/env python3
"""HOMELAB//M8 — cyberpunk console dashboard.

Layout adapts to the screen: 3 columns when wide (>=150 cols), 2 when >=100, else 1.
Keys: a ask the local LLM about the status · x close answer · l bottom panel · q quit
Only uses glyphs Uni3-Terminus can draw (checked against its unicode table):
  ok: █ ▒ ░ ■ · ▼ ▲ ↓ ↑ ═ ║ ╔ ╗ ╚ ╝ ╡ ╞ °   missing: ▓ □ ► ▁-▇ ○ ▪ ◆
"""
import curses
import glob
import json
import os
import re
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

HOME = Path.home()
REFRESH = 1.5
SPARK = " ·░▒█"  # the console font has no ▁▂▃ steps

# container -> (short tag, role, port)
SERVICES = {
    "stt-active": ("STT>", "speech-to-text endpoint", "10300"),
    "stt-parakeet": ("PARA", "Parakeet v3 (sherpa)", "10302"),
    "stt-whisper": ("WHSP", "Whisper turbo", "10301"),
    "tts-piper": ("TTS ", "Piper", "10200"),
    "llm-llamacpp": ("LLM ", "llama.cpp Vulkan", "8080"),
    "xiaozhi-esp32-server": ("ECHO", "EchoEar server", "8000"),
    "xiaozhi-adapter": ("ADPT", "OpenAI<>Wyoming", "10400"),
}
# Ask-the-LLM state (key: a)
ASK = {"mode": False, "buf": "", "q": "", "a": "", "busy": False, "t": 0.0, "secs": 0.0}
SNAP = {"text": ""}
LLM_URL = "http://127.0.0.1:8080/v1/chat/completions"
ASK_SYSTEM = (
    "You are the status assistant of a home server called homelab (GMKtec M8, Ubuntu). "
    "Answer the question using only the status snapshot below. Be brief: at most 5 short lines, plain text, "
    "no markdown. Point out anything unhealthy, hot or nearly full. Answer in the language of the question."
)


def ask_llm(question):
    """Runs in a thread: send the status snapshot + question to the local LLM."""
    import urllib.request
    ASK.update(busy=True, q=question, a="", t=time.monotonic())
    body = json.dumps({
        "model": "local",
        "messages": [
            {"role": "system", "content": ASK_SYSTEM + "\n\nSTATUS SNAPSHOT:\n" + SNAP["text"]},
            {"role": "user", "content": question},
        ],
        "max_tokens": 220,
        "temperature": 0.3,
    }).encode()
    try:
        req = urllib.request.Request(LLM_URL, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.load(resp)
        answer = data["choices"][0]["message"].get("content", "").strip()
    except Exception as e:
        answer = f"[LLM error] {e}"
    ASK.update(busy=False, a=answer or "(empty answer)", secs=time.monotonic() - ASK["t"])


NOISE = re.compile(r"httpx|HTTP Request|huggingface|HF_TOKEN|Fetching \d+ files|it/s\]|GET /health|slot update|n_past")


def run(cmd, timeout=5):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout + p.stderr
    except Exception:
        return ""


def read(path, default=""):
    try:
        return Path(path).read_text().strip()
    except Exception:
        return default


def env_value(path, key, default="?"):
    for line in read(path).splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1] or default
    return default


def hwmon(name, file="temp1_input"):
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read(f"{d}/name") == name:
            v = read(f"{d}/{file}")
            return int(v) / 1000 if v.isdigit() else None
    return None


def human(n):
    for unit in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024:
            return f"{n:.0f}{unit}" if unit in ("B", "K") else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}P"


def spark(values, width):
    vals = list(values)[-width:]
    if not vals:
        return ""
    top = max(max(vals), 1e-9)
    return "".join(SPARK[min(4, int(v / top * 4.999))] for v in vals).rjust(width, " ")


def hermes_procs():
    """(pid, real CLI args) of every running Hermes process.

    The launcher is `python3 -I -c '<long inline script that mentions hermes_cli>' ARGS...`,
    so grepping the command line matches every Hermes process; read argv instead."""
    procs = []
    for path in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            argv = Path(path).read_bytes().decode(errors="replace").split("\0")[:-1]
        except OSError:
            continue
        if "-c" not in argv:
            continue
        i = argv.index("-c")
        if i + 1 < len(argv) and "hermes_cli.main" in argv[i + 1] and "/.hermes/" in argv[0]:
            procs.append((int(path.split("/")[2]), argv[i + 2:]))
    return procs


def hermes_info():
    """Read Hermes state from ~/.hermes without starting it."""
    h = HOME / ".hermes"
    info = {"provider": "?", "model": "?", "base_url": "", "sessions": 0, "skills": 0,
            "memories": 0, "cron": 0, "gateway": False, "running": False, "updating": False,
            "last": "", "error": ""}
    in_model = False
    for line in read(h / "config.yaml").splitlines():
        if line.startswith("model:"):
            in_model = True
            continue
        if in_model and line and not line.startswith(" "):
            break
        if in_model:
            m = re.match(r"\s+(provider|default|base_url):\s*\"?([^\"#]*)", line)
            if m:
                key = {"default": "model"}.get(m.group(1), m.group(1))
                info[key] = m.group(2).strip()
    info["sessions"] = len(list((h / "sessions").glob("*"))) if (h / "sessions").exists() else 0
    info["skills"] = sum(1 for _ in (h / "skills").rglob("SKILL.md")) if (h / "skills").exists() else 0
    info["memories"] = len(list((h / "memories").glob("*"))) if (h / "memories").exists() else 0
    info["cron"] = len(list((h / "cron").glob("*"))) if (h / "cron").exists() else 0
    procs = hermes_procs()
    gw_pids = {pid for pid, args in procs if args[:1] == ["gateway"]}
    info["gateway"] = bool(gw_pids)
    # A terminal session: `hermes` (no args = TUI), `hermes chat`, `hermes -z ...`
    info["cli"] = sum(1 for _, args in procs if not args or "chat" in args or "-z" in args or "--tui" in args)
    # Telegram turns in progress, from the gateway's own status file (only if that gateway is alive)
    info["active"], info["platforms"] = 0, {}
    try:
        gs = json.loads(read(h / "gateway_state.json") or "{}")
        if gs.get("pid") in gw_pids:
            info["active"] = int(gs.get("active_agents") or 0)
            info["platforms"] = {k: v.get("state", "?") for k, v in (gs.get("platforms") or {}).items()}
    except Exception:
        pass
    info["running"] = info["active"] > 0
    info["updating"] = (h / ".hermes-update-in-progress.lock").exists() and bool(run(["pgrep", "-f", "hermes.*update"]).strip())
    for name, key in (("agent.log", "last"), ("errors.log", "error")):
        lines = [l for l in read(h / "logs" / name).splitlines() if l.strip()]
        info[key] = re.sub(r"\s+", " ", lines[-1])[:200] if lines else ""
    return info


class Collector:
    """Slow data (docker, tailscale, hermes) gathered in a background thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.containers, self.stats, self.events = {}, {}, []
        self.hermes = "?"
        self.hinfo = {}
        self.tailscale = "?"
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            containers, stats, events = {}, {}, []
            for line in run(["docker", "ps", "-a", "--format", "{{json .}}"]).splitlines():
                try:
                    c = json.loads(line)
                    containers[c["Names"]] = c
                except Exception:
                    pass
            running = [n for n, c in containers.items() if c.get("State") == "running"]
            if running:
                for line in run(["docker", "stats", "--no-stream", "--format", "{{json .}}"] + running, 15).splitlines():
                    try:
                        s = json.loads(line)
                        stats[s["Name"]] = s
                    except Exception:
                        pass
            for name in containers:
                out = run(["docker", "logs", "--timestamps", "--since", "30m", "--tail", "6", name])
                for line in out.splitlines():
                    if not line.strip() or NOISE.search(line):
                        continue
                    ts, _, msg = line.partition(" ")
                    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg).strip()
                    if msg:
                        events.append((ts, name, msg))
            events.sort()
            if run(["pgrep", "-f", "hermes-install"]).strip():
                hermes = "installing..."
            elif (HOME / ".local/bin/hermes").exists():
                v = run([str(HOME / ".local/bin/hermes"), "--version"], 10).strip().splitlines()
                hermes = v[0][:40] if v else "installed"
            else:
                hermes = "not installed"
            hinfo = hermes_info()
            ts_ip = run(["tailscale", "ip", "-4"]).strip().splitlines()
            with self.lock:
                self.containers, self.stats, self.events = containers, stats, events[-60:]
                self.hermes = hermes
                self.hinfo = hinfo
                self.tailscale = ts_ip[0] if ts_ip and ts_ip[0][0].isdigit() else "offline"
            time.sleep(3)


class Meter:
    """CPU %, network rates and their history."""

    def __init__(self):
        self.prev = (self.cpu_times(), self.net_bytes(), time.monotonic())
        self.cpu_hist, self.rx_hist, self.tx_hist, self.gpu_hist = (deque(maxlen=200) for _ in range(4))

    @staticmethod
    def cpu_times():
        v = list(map(int, read("/proc/stat").splitlines()[0].split()[1:]))
        return sum(v), v[3] + v[4]

    @staticmethod
    def net_bytes():
        rx = tx = 0
        for line in read("/proc/net/dev").splitlines()[2:]:
            name, data = line.split(":", 1)
            name = name.strip()
            if name == "lo" or name.startswith(("docker", "br-", "veth", "tailscale")):
                continue
            d = data.split()
            rx, tx = rx + int(d[0]), tx + int(d[8])
        return rx, tx

    def sample(self, gpu):
        (t0, i0), (rx0, tx0), m0 = self.prev
        t1, i1 = self.cpu_times()
        rx1, tx1 = self.net_bytes()
        m1 = time.monotonic()
        dt = max(m1 - m0, 1e-3)
        cpu = 100.0 * (1 - (i1 - i0) / (t1 - t0)) if t1 != t0 else 0.0
        rxr, txr = (rx1 - rx0) / dt, (tx1 - tx0) / dt
        self.prev = ((t1, i1), (rx1, tx1), m1)
        self.cpu_hist.append(cpu)
        self.rx_hist.append(rxr)
        self.tx_hist.append(txr)
        self.gpu_hist.append(gpu)
        return cpu, rxr, txr


class Screen:
    def __init__(self, stdscr):
        self.s = stdscr
        curses.start_color()
        curses.use_default_colors()
        pairs = {
            "cyan": curses.COLOR_CYAN,
            "mag": curses.COLOR_MAGENTA,
            "green": curses.COLOR_GREEN,
            "yellow": curses.COLOR_YELLOW,
            "red": curses.COLOR_RED,
            "blue": curses.COLOR_BLUE,
            "white": curses.COLOR_WHITE,
        }
        self.c = {}
        for i, (k, v) in enumerate(pairs.items(), start=1):
            curses.init_pair(i, v, -1)
            self.c[k] = curses.color_pair(i)
        curses.init_pair(20, curses.COLOR_BLACK, curses.COLOR_MAGENTA)
        curses.init_pair(21, curses.COLOR_BLACK, curses.COLOR_CYAN)
        self.c["bar_mag"] = curses.color_pair(20) | curses.A_BOLD
        self.c["bar_cyan"] = curses.color_pair(21) | curses.A_BOLD
        self.B = curses.A_BOLD

    def put(self, y, x, text, attr=0, maxw=None):
        h, w = self.s.getmaxyx()
        if not (0 <= y < h) or x >= w - 1:
            return
        room = w - x - 1 if maxw is None else min(maxw, w - x - 1)
        if room <= 0:
            return
        try:
            self.s.addnstr(y, x, text, room, attr)
        except curses.error:
            pass

    def panel(self, y, x, w, h, title, accent="mag"):
        """Neon box with a title tab; returns the inner (y, x, w, h)."""
        a = self.c[accent] | self.B
        self.put(y, x, "╔" + "═" * (w - 2) + "╗", a)
        for r in range(1, h - 1):
            self.put(y + r, x, "║", a)
            self.put(y + r, x + w - 1, "║", a)
        self.put(y + h - 1, x, "╚" + "═" * (w - 2) + "╝", a)
        tab = f"╡ {title} ╞"
        self.put(y, x + 2, tab, a)
        self.put(y, x + 4, title, self.c["cyan"] | self.B)
        return y + 1, x + 2, w - 4, h - 2

    def gauge(self, y, x, w, label, pct, value_text, warn=75, crit=90):
        pct = max(0.0, min(100.0, pct))
        color = self.c["red"] if pct >= crit else self.c["yellow"] if pct >= warn else self.c["green"]
        bw = max(6, w - len(label) - len(value_text) - 3)
        filled = int(round(bw * pct / 100))
        self.put(y, x, label, self.c["cyan"] | self.B)
        self.put(y, x + len(label) + 1, "█" * filled, color | self.B)
        self.put(y, x + len(label) + 1 + filled, "░" * (bw - filled), self.c["blue"])
        self.put(y, x + len(label) + 2 + bw, value_text, color | self.B)


def draw(scr, meter, data, show_logs, frame):
    s = scr.s
    s.erase()
    H, W = s.getmaxyx()
    c, B = scr.c, scr.B

    # ── gather fast data ──
    gpu_busy = float(read("/sys/class/drm/card1/device/gpu_busy_percent", "0") or 0)
    cpu, rxr, txr = meter.sample(gpu_busy)
    up = float(read("/proc/uptime", "0").split()[0])
    load = " ".join(read("/proc/loadavg").split()[:3])
    mem = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in read("/proc/meminfo").splitlines() if l.split()[1:2]}
    mem_used = mem["MemTotal"] - mem["MemAvailable"]
    vram_u = int(read("/sys/class/drm/card1/device/mem_info_vram_used", "0"))
    vram_t = int(read("/sys/class/drm/card1/device/mem_info_vram_total", "1"))
    st = os.statvfs("/")
    disk_t, disk_f = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    t_cpu, t_gpu, t_ssd = hwmon("k10temp"), hwmon("amdgpu"), hwmon("nvme")
    with data.lock:
        containers, stats, events = dict(data.containers), dict(data.stats), list(data.events)
        hermes, ts_ip = data.hermes, data.tailscale
    lan = "offline"
    for line in run(["ip", "-4", "-br", "addr"], 2).splitlines():
        p = line.split()
        if len(p) > 2 and p[1] == "UP" and p[0].startswith(("wl", "en")):
            lan = f"{p[0]} {p[2].split('/')[0]}"
            break

    # ── header ──
    glitch = "█▒░" if frame % 6 else "░▒█"
    left = f" {glitch} HOMELAB//M8 {glitch[::-1]}  {socket.gethostname()}  "
    right = f"  UPLINK {lan}  ·  TS {ts_ip}  ·  UP {int(up // 86400)}d{int(up % 86400 // 3600):02d}h{int(up % 3600 // 60):02d}m  ·  {time.strftime('%H:%M:%S')} "
    scr.put(0, 0, " " * (W - 1), c["bar_cyan"])
    scr.put(0, 0, left, c["bar_cyan"])
    scr.put(0, max(len(left), W - len(right) - 1), right, c["bar_cyan"])

    # ── layout ──
    ncols = 3 if W >= 150 else 2 if W >= 100 else 1
    top, bottom = 1, H - 1
    colw = (W - 1) // ncols
    xs = [i * colw for i in range(ncols)]
    avail = bottom - top

    # services rows
    order = [n for n in SERVICES if n in containers] + sorted(n for n in containers if n not in SERVICES)

    snap = [
        f"time {time.strftime('%Y-%m-%d %H:%M')}, uptime {int(up // 3600)}h, load {load}",
        f"CPU {cpu:.0f}% {t_cpu or 0:.0f}C; GPU {gpu_busy:.0f}% {t_gpu or 0:.0f}C; "
        f"RAM {human(mem_used)}/{human(mem['MemTotal'])}; VRAM {human(vram_u)}/{human(vram_t)}; "
        f"disk free {human(disk_f)} of {human(disk_t)}; SSD {t_ssd or 0:.0f}C",
        f"network: LAN {lan}, tailscale {ts_ip}, down {human(rxr)}/s up {human(txr)}/s",
        "services:",
    ]
    for _n in order:
        _c = containers[_n]
        _st = stats.get(_n, {})
        snap.append(f"- {_n} ({SERVICES.get(_n, ('', _n, '-'))[1]}, port {SERVICES.get(_n, ('', '', '-'))[2]}): "
                    f"{_c.get('Status', '')}, CPU {_st.get('CPUPerc', '?')}, MEM {_st.get('MemUsage', '?')}")
    snap.append(f"settings: STT engine {env_value(HOME / 'stt/.env', 'STT_ACTIVE')}, "
                f"TTS voice {env_value(HOME / 'tts/.env', 'PIPER_VOICE')}, "
                f"LLM {env_value(HOME / 'llm/.env', 'LLM_MODEL')} on {'iGPU' if env_value(HOME / 'llm/.env', 'LLM_NGL', '99') != '0' else 'CPU'}")
    with data.lock:
        _hi = dict(data.hinfo)
    snap.append(f"hermes: {hermes}; model {_hi.get('provider')}/{_hi.get('model')}; gateway {'on' if _hi.get('gateway') else 'off'}; "
                f"last error: {_hi.get('error', '') or 'none'}")
    snap.append("recent events:")
    snap += [f"  {ts[11:19]} {name}: {msg[:160]}" for ts, name, msg in events[-15:]]
    SNAP["text"] = "\n".join(snap)

    def svc_state(name):
        cdata = containers[name]
        status, state = cdata.get("Status", ""), cdata.get("State", "")
        if "unhealthy" in status:
            return "FAULT", c["red"] | B, "■"
        if "health: starting" in status:
            return "BOOT", c["yellow"] | B, "■" if frame % 2 else "·"
        if state == "running":
            return "ONLINE", c["green"] | B, "■"
        return state.upper()[:7] or "?", c["red"] | B, "·"

    # ── panel builders (each draws into a box) ──
    def p_system(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, "SYSTEM", "mag")
        mp = 100 * mem_used / mem["MemTotal"]
        rows = [
            ("CPU ", cpu, f"{cpu:5.1f}% {t_cpu or 0:3.0f}°C"),
            ("GPU ", gpu_busy, f"{gpu_busy:5.1f}% {t_gpu or 0:3.0f}°C"),
            ("RAM ", mp, f"{human(mem_used):>6}/{human(mem['MemTotal'])}"),
            ("VRAM", 100 * vram_u / max(vram_t, 1), f"{human(vram_u):>6}/{human(vram_t)}"),
            ("DISK", 100 * (1 - disk_f / disk_t), f"{human(disk_f):>6} free"),
        ]
        for i, (label, pct, txt) in enumerate(rows):
            if i < ih:
                scr.gauge(iy + i, ix, iw, label, pct, txt)
        if ih > len(rows) + 1:
            scr.put(iy + len(rows) + 1, ix, f"LOAD {load}   SSD {t_ssd or 0:.0f}°C", c["cyan"])

    def p_net(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, "NETWORK", "cyan")
        scr.put(iy, ix, "LAN ", c["cyan"] | B)
        scr.put(iy, ix + 4, lan, c["green"] | B)
        scr.put(iy + 1, ix, "TS  ", c["cyan"] | B)
        scr.put(iy + 1, ix + 4, f"{ts_ip}  homelab", c["green"] | B)
        sw = max(8, iw - 14)
        if ih > 3:
            scr.put(iy + 2, ix, f"↓ {human(rxr):>7}/s ", c["cyan"] | B)
            scr.put(iy + 2, ix + 13, spark(meter.rx_hist, sw), c["mag"] | B)
        if ih > 3:
            scr.put(iy + 3, ix, f"↑ {human(txr):>7}/s ", c["cyan"] | B)
            scr.put(iy + 3, ix + 13, spark(meter.tx_hist, sw), c["mag"])

    def p_load(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, "LOAD HISTORY", "cyan")
        sw = iw - 5
        scr.put(iy, ix, "CPU ", c["cyan"] | B)
        scr.put(iy, ix + 5, spark(meter.cpu_hist, sw), c["green"] | B)
        if ih > 1:
            scr.put(iy + 1, ix, "GPU ", c["cyan"] | B)
            scr.put(iy + 1, ix + 5, spark(meter.gpu_hist, sw), c["mag"] | B)

    def p_services(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, f"SERVICES [{sum(1 for n in containers if containers[n].get('State') == 'running')}/{len(containers)}]", "mag")
        scr.put(iy, ix, f"{'':2}{'TAG':<5}{'PORT':<7}{'STATE':<8}{'CPU':>7}{'MEM':>9}  ROLE", c["blue"] | B)
        r = 1
        for name in order:
            if r >= ih - 1:
                break
            tag, role, port = SERVICES.get(name, (name[:4].upper(), name, "-"))
            label, attr, glyph = svc_state(name)
            st_ = stats.get(name, {})
            cpu_s = st_.get("CPUPerc", "--")
            mem_s = st_.get("MemUsage", "--").split("/")[0].strip().replace("iB", "")
            scr.put(iy + r, ix, glyph, attr)
            scr.put(iy + r, ix + 2, f"{tag:<5}", c["cyan"] | B)
            scr.put(iy + r, ix + 7, f"{port:<7}", c["white"])
            scr.put(iy + r, ix + 14, f"{label:<8}", attr)
            scr.put(iy + r, ix + 22, f"{cpu_s:>7}{mem_s:>9}", c["green"])
            scr.put(iy + r, ix + 40, role, c["blue"], iw - 40)
            r += 1
        if r < ih:
            hattr = c["yellow"] | B if "install" in hermes else c["green"] | B if hermes not in ("not installed", "?") else c["red"] | B
            scr.put(iy + r, ix, "■", hattr)
            scr.put(iy + r, ix + 2, "HRMS ", c["cyan"] | B)
            scr.put(iy + r, ix + 7, "-      ", c["white"])
            scr.put(iy + r, ix + 14, hermes, hattr, iw - 14)

    def p_pipeline(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, "VOICE PIPELINE", "cyan")
        stt = env_value(HOME / "stt/.env", "STT_ACTIVE")
        voice = env_value(HOME / "tts/.env", "PIPER_VOICE")
        model = env_value(HOME / "llm/.env", "LLM_MODEL").split("/")[-1].replace("-GGUF", "")
        ngl = env_value(HOME / "llm/.env", "LLM_NGL", "99")
        echo_on = "xiaozhi-esp32-server" in containers and containers["xiaozhi-esp32-server"].get("State") == "running"
        pulse = "▼" if frame % 2 else "↓"
        chain = [
            ("ECHOEAR", "online" if echo_on else "cloud", c["green"] if echo_on else c["yellow"]),
            ("STT", stt, c["green"]),
            ("LLM", f"{model} @{'iGPU' if ngl != '0' else 'CPU'}", c["green"]),
            ("TTS", voice, c["green"]),
        ]
        for i, (k, v, col) in enumerate(chain):
            if i * 2 >= ih:
                break
            scr.put(iy + i * 2, ix, f"{k:<8}", c["mag"] | B)
            scr.put(iy + i * 2, ix + 8, v, col | B, iw - 8)
            if i < len(chain) - 1 and i * 2 + 1 < ih:
                scr.put(iy + i * 2 + 1, ix + 3, pulse, c["cyan"] | B)
        if ih > 8:
            scr.put(iy + ih - 1, ix, "stt use · tts voice · llm gpu|cpu", c["blue"])

    def p_hermes(y, x, w, h):
        with data.lock:
            hi = dict(data.hinfo)
        iy, ix, iw, ih = scr.panel(y, x, w, h, "HERMES AGENT", "mag")
        if not hi:
            scr.put(iy, ix, "scanning...", c["blue"])
            return
        state = "INSTALLING" if "install" in hermes else "OFFLINE" if hermes in ("not installed", "?") else "IDLE"
        sattr = c["yellow"] | B if state == "INSTALLING" else c["red"] | B if state == "OFFLINE" else c["green"] | B
        with data.lock:
            svg_job = data.containers.get("svg-llamacpp", {}).get("State") == "running"
        dots = "." * (frame % 3 + 1)
        if svg_job:
            state, sattr = f"SVG JOB{dots}  (chat LLM swapped out)", c["yellow"] | B
        elif hi.get("running"):
            n = hi.get("active", 1)
            state, sattr = f"THINKING{dots}  ({n} Telegram turn{'s' if n > 1 else ''})", c["mag"] | B
        elif hi.get("cli"):
            state, sattr = "CHAT OPEN  (terminal session)", c["cyan"] | B
        local = "127.0.0.1:8080" in hi.get("base_url", "") or "localhost:8080" in hi.get("base_url", "")
        rows = [
            ("STATE", state, sattr),
            ("BUILD", hermes.replace("Hermes Agent ", ""), c["green"] | B),
            ("BRAIN", f"{hi.get('provider')} / {hi.get('model')}", c["green"] | B),
            ("ROUTE", "local llama.cpp :8080" if local else (hi.get("base_url") or "-"), c["cyan"] if local else c["yellow"]),
            ("GATEWAY", ("online  " + " ".join(f"{k}:{v}" for k, v in hi.get("platforms", {}).items())).strip()
             if hi.get("gateway") else "off  (hermes gateway install)",
             c["green"] if hi.get("gateway") and all(v == "connected" for v in hi.get("platforms", {}).values())
             else c["yellow"] if hi.get("gateway") else c["blue"]),
            ("", "", 0),
            ("SESSIONS", str(hi.get("sessions", 0)), c["green"] | B),
            ("SKILLS", str(hi.get("skills", 0)), c["green"] | B),
            ("MEMORIES", str(hi.get("memories", 0)), c["green"] | B),
            ("CRON", str(hi.get("cron", 0)), c["green"] | B),
        ]
        r = 0
        for k, v, attr in rows:
            if r >= ih:
                break
            if k:
                scr.put(iy + r, ix, f"{k:<9}", c["cyan"] | B)
                scr.put(iy + r, ix + 9, v, attr, iw - 9)
            r += 1
        if r + 2 < ih:
            scr.put(iy + r, ix, "LAST", c["cyan"] | B)
            scr.put(iy + r + 1, ix, hi.get("last", "")[: iw * 2][:iw], c["green"], iw)
            r += 2
        if hi.get("error") and r + 2 < ih:
            scr.put(iy + r, ix, "ERROR", c["red"] | B)
            scr.put(iy + r + 1, ix, hi["error"][:iw], c["red"], iw)
            r += 2
        if r < ih:
            scr.put(iy + ih - 1, ix, "chat: hermes   model: hermes model", c["blue"], iw)

    def p_ask(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, "ASK QWEN // local LLM", "cyan")
        if ASK["mode"]:
            cursor = "█" if frame % 2 else " "
            scr.put(iy, ix, "> ", c["mag"] | B)
            scr.put(iy, ix + 2, ASK["buf"][-(iw - 4):] + cursor, c["white"] | B, iw - 2)
            scr.put(iy + 1, ix, "Enter ask · Esc cancel · the current status is sent along with the question", c["blue"], iw)
            return
        scr.put(iy, ix, "Q ", c["mag"] | B)
        scr.put(iy, ix + 2, ASK["q"], c["white"] | B, iw - 2)
        if ASK["busy"]:
            dots = "." * (frame % 4)
            scr.put(iy + 1, ix, f"thinking{dots:<3} {time.monotonic() - ASK['t']:4.0f}s", c["yellow"] | B)
            return
        lines = []
        for para in ASK["a"].splitlines():
            while len(para) > iw - 2:
                cut = para.rfind(" ", 0, iw - 2)
                cut = cut if cut > 0 else iw - 2
                lines.append(para[:cut])
                para = para[cut:].lstrip()
            lines.append(para)
        for i, line in enumerate(lines[: ih - 2]):
            scr.put(iy + 1 + i, ix + 2, line, c["green"] | B, iw - 2)
        scr.put(iy + ih - 1, ix, f"answered in {ASK['secs']:.1f}s · [A] ask again · [X] close", c["blue"], iw)

    def p_log(y, x, w, h):
        iy, ix, iw, ih = scr.panel(y, x, w, h, "EVENT STREAM", "mag")
        lines = events[-ih:]
        for i, (ts, name, msg) in enumerate(lines):
            tag = SERVICES.get(name, (name[:4].upper(),))[0]
            hhmm = ts[11:19] if len(ts) > 19 else ""
            low = msg.lower()
            col = c["red"] if ("error" in low or "fail" in low or "traceback" in low) else c["yellow"] if "warn" in low else c["green"]
            scr.put(iy + i, ix, hhmm, c["blue"])
            scr.put(iy + i, ix + 9, tag, c["cyan"] | B)
            scr.put(iy + i, ix + 14, msg, col, iw - 14)
        if not lines:
            scr.put(iy, ix, "no recent events", c["blue"])

    # ── place panels: columns on top, event stream full-width at the bottom ──
    log_h = max(6, avail * 30 // 100) if show_logs else 0
    top_h = avail - log_h
    if ncols >= 2:
        ncol = 3 if W >= 150 else 2
        colw = (W - 1) // ncol
        x0 = 0
        x1 = colw
        x2 = 2 * colw if ncol == 3 else None
        right_x = x2 if ncol == 3 else x1
        right_w = W - 1 - right_x
        h_sys, h_net = 9, 6
        h_svc = min(len(order) + 5, max(8, top_h // 2 + 2))
        if ncol == 3:
            p_system(top, x0, colw, h_sys)
            p_net(top + h_sys, x0, colw, h_net)
            if top_h - h_sys - h_net >= 4:
                p_load(top + h_sys + h_net, x0, colw, top_h - h_sys - h_net)
            p_services(top, x1, colw, h_svc)
            p_pipeline(top + h_svc, x1, colw, top_h - h_svc)
            p_hermes(top, x2, right_w, top_h)
        else:
            p_system(top, x0, colw, h_sys)
            rest = top_h - h_sys
            if rest >= 12:
                p_net(top + h_sys, x0, colw, h_net)
                p_pipeline(top + h_sys + h_net, x0, colw, rest - h_net)
            else:
                p_pipeline(top + h_sys, x0, colw, rest)
            h_svc = min(len(order) + 5, top_h - 8)
            p_services(top, x1, right_w, h_svc)
            p_hermes(top + h_svc, x1, right_w, top_h - h_svc)
        if show_logs:
            if ASK["mode"] or ASK["q"]:
                p_ask(top + top_h, 0, W - 1, log_h)
            else:
                p_log(top + top_h, 0, W - 1, log_h)
    else:
        h_sys = 9
        p_system(top, 0, W - 1, h_sys)
        h_svc = min(len(order) + 5, avail - h_sys)
        p_services(top + h_sys, 0, W - 1, h_svc)
        if show_logs and avail - h_sys - h_svc > 3:
            p_log(top + h_sys + h_svc, 0, W - 1, avail - h_sys - h_svc)

    footer = " [A] ASK QWEN  [X] CLOSE ANSWER  [L] BOTTOM PANEL  [Q] QUIT  ·  stt / tts / llm status for details "
    scr.put(H - 1, 0, " " * (W - 1), c["bar_cyan"])
    scr.put(H - 1, 0, footer, c["bar_cyan"])
    s.refresh()


def main(stdscr):
    curses.curs_set(0)
    stdscr.timeout(int(REFRESH * 1000))
    stdscr.keypad(True)
    scr, meter, data = Screen(stdscr), Meter(), Collector()
    show_logs, frame = True, 0
    while True:
        draw(scr, meter, data, show_logs, frame)
        frame += 1
        stdscr.timeout(250 if (ASK["mode"] or ASK["busy"]) else int(REFRESH * 1000))
        try:
            key = stdscr.get_wch()
        except curses.error:
            continue
        if ASK["mode"]:
            if key in ("\n", "\r", curses.KEY_ENTER):
                q = ASK["buf"].strip()
                ASK.update(mode=False, buf="")
                if q:
                    threading.Thread(target=ask_llm, args=(q,), daemon=True).start()
            elif key == "\x1b":
                ASK.update(mode=False, buf="")
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                ASK["buf"] = ASK["buf"][:-1]
            elif isinstance(key, str) and key.isprintable():
                ASK["buf"] += key
            continue
        if key in ("q", "Q"):
            break
        if key in ("a", "A", "?") and not ASK["busy"]:
            ASK.update(mode=True, buf="")
            show_logs = True
        elif key in ("x", "X", "\x1b"):
            ASK.update(q="", a="")
        elif key in ("l", "L"):
            show_logs = not show_logs


if __name__ == "__main__":
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
