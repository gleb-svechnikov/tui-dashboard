# tui-dashboard

`HOMELAB//M8`: a cyberpunk-styled console dashboard (Python + curses) for a small home server
running a local voice-assistant stack in Docker.

## What it shows

- **System:** CPU, GPU, RAM, VRAM and disk gauges with temperatures, load and history sparklines
- **Network:** LAN and Tailscale addresses, live download/upload rates
- **Services:** Docker containers (STT, TTS, LLM, voice-assistant server) with state, CPU and memory
- **Voice pipeline:** active speech-to-text engine, LLM model and text-to-speech voice
- **Hermes agent:** model, route, gateway, sessions, skills, memories, last log line
- **Event stream:** recent container log lines, colour-coded for errors and warnings
- **Ask Qwen:** press `a` to ask the local LLM (llama.cpp, OpenAI API on `:8080`) a question about the
  current status; the status snapshot is sent along with the question

The layout adapts to the terminal: 3 columns at ≥150 columns, 2 at ≥100, otherwise 1.

## Keys

| Key | Action |
|---|---|
| `a` | ask the local LLM about the status |
| `x` | close the answer |
| `l` | show / hide the bottom panel |
| `q` | quit |

## Install

```sh
cp dashboard.py ~/.local/bin/dashboard
chmod +x ~/.local/bin/dashboard
dashboard
```

Needs Python 3, Docker CLI access, and Linux `/proc` + `/sys` (AMD GPU stats come from
`/sys/class/drm/card1`). It reads service settings from `~/stt/.env`, `~/tts/.env`, `~/llm/.env`
and Hermes state from `~/.hermes`; missing files just show `?`.

The glyphs are limited to what the Linux console font Uni3-Terminus can draw, so it also works on
the physical console, not only over SSH.
