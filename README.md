# 💬 TeleCopy - Telegram Message Copier & Archiver

![Python](https://img.shields.io/badge/Python-3.9%2B-blue.svg)
![Status](https://img.shields.io/badge/status-active-brightgreen.svg)


```
 _________  _______   ___       _______   ________  ________  ________  ___    ___ 
|\___   ___\\  ___ \ |\  \     |\  ___ \ |\   ____\|\   __  \|\   __  \|\  \  /  /|
\|___ \  \_\ \   __/|\ \  \    \ \   __/|\ \  \___|\ \  \|\  \ \  \|\  \ \  \/  / /
     \ \  \ \ \  \_|/_\ \  \    \ \  \_|/_\ \  \    \ \  \\\  \ \   ____\ \    / / 
      \ \  \ \ \  \_|\ \ \  \____\ \  \_|\ \ \  \____\ \  \\\  \ \  \___|\/  /  /  
       \ \__\ \ \_______\ \_______\ \_______\ \_______\ \_______\ \__\ __/  / /    
        \|__|  \|_______|\|_______|\|_______|\|_______|\|_______|\|__||\___/ /     
                                                                      \|___|/      
                                                                                   By HanuTyagi
```



## 🔧 Features

- 📤 Copy **Past Messages** from one Telegram chat to another
- 📅 **Custom UTC date-range** filtering (`YYYY-MM-DD`) for selective cloning
- 🔄 **Live Forwarding** of new messages as they arrive
- 🖥️ **Interactive Status Dashboard** showing connection state, active chat pair, copy counts, and rate-control settings
- 🔢 **Numbered Chat Picker** displaying main & archived chats with type labels (`Channel`, `Supergroup`, `Group`, `Private`) — select by `#number` or raw chat ID
- 📁 Supports all media types, polls, and grouped media albums (`media_album_id`) in **both** historical copy and live monitoring
- 💾 WAL-mode SQLite persistence (`data/telecopy.db`) per `(source, destination)` chat pair with automatic migration from legacy `data/copy_map.json`
- 🧼 Resets session cleanly when API credentials change and restricts secret file permissions (`0600` on POSIX)
- 📝 Structured logging to console and rotating `telecopy.log` (5 MB × 3 backups)
- 🔁 **Resilient Rate-Limit Handling**: honors full server-requested `FloodWait` durations (whether 30s or 300s+), flushes progress before pausing, shares cooldown state, batches non-album forwards (`BATCH_SIZE`), applies adaptive pacing (`COPY_DELAY`), and aborts cleanly on fatal chat errors instead of spamming logs


---

## 🚀 Getting Started

### 1. Clone the Repository
```bash
git clone https://github.com/HanuTyagi/TeleCopy.git
cd TeleCopy
```

### 2. Create Virtual Environment
```bash
python -m venv .venv
```

### 3. Activate Virtual Environment
```bash
source .venv/bin/activate
```

### 4. Install Dependencies
```bash
pip install -r requirements.txt
```

### 5. Configure Environment Variables
Copy `.env.example` to `.env` and fill in your credentials:
```bash
cp .env.example .env
```
Or simply run the script — it will prompt you for any missing values on first launch (and can auto-generate `DB_PASSWORD`).

### 6. Start TeleCopy
```bash
python main.py
```

---

### Note
For `TeleCopy` to work, you need an `API_ID` and `API_HASH`.

You can get your own `API_ID` and `API_HASH` at [my.telegram.org/apps](https://my.telegram.org/auth?to=apps).

Log in with your Telegram number, choose an app name, and copy the credentials into `.env`.

Also, when setting `PHONE`, include your country code (e.g. `+12025551234`).

---
#### 🔎 Restarting Instructions
Each time you restart the terminal, activate the virtual environment first:
```bash
source .venv/bin/activate
python main.py
```
---
### 🔥 Interactive Interface
```text
┌──────────────────────────────────────────────────────────┐
  TeleCopy   ● Connected
├──────────────────────────────────────────────────────────┤
  Account   : *******1234
  Chat Pair : Source Channel (-1001) -> Archive (-1002) (142 copied)
  Mode      : copy (strip header)
  Rate Ctrl : batch=10 | delay=1.0s | max_wait=unlimited
├──────────────────────────────────────────────────────────┤
  0. Connect to Telegram
  1. Set source and destination
  2. Copy full history
  3. Live monitoring (auto-forward)
  4. Copy by date range
  5. Update API credentials & settings
  6. Advanced settings
  7. Exit
└──────────────────────────────────────────────────────────┘
```
- Set `NO_COLOR=1` to disable ANSI terminal colors.
- When choosing source and destination chats (option `1`), enter either a raw chat ID (e.g. `-1001234567890`) or the `#number` shown in the list (e.g. `#1`).

---

### ⚙️ Configuration Reference (`.env`)

| Variable | Required | Description |
|---|---|---|
| `PHONE` | ✅ | Your Telegram phone number with country code |
| `API_ID` | ✅ | From my.telegram.org/apps |
| `API_HASH` | ✅ | From my.telegram.org/apps |
| `SOURCE` | ✅* | Source chat ID |
| `DESTINATION` | ✅* | Destination chat ID |
| `DB_PASSWORD` | ✅ | Encryption key for the local TDLib database (auto-generated on first launch if left blank) |
| `FILES_DIRECTORY` | ❌ | Where TDLib stores downloaded media (default: `data/tdlib_files`) |
| `SEND_COPY` | ❌ | `true` strips "Forwarded from" header; `false` preserves it (default: `true`) |
| `BATCH_SIZE` | ❌ | Non-album messages forwarded per call (`1-100`, default: `10`) |
| `COPY_DELAY` | ❌ | Base delay in seconds between forwarded batches (default: `1.0`) |
| `MAX_FLOOD_WAIT` | ❌ | Optional max FloodWait seconds before saving & stopping (`0` = always wait full server duration, default: `0`) |
| `PROXY_URL` | ❌ | Single proxy URL (`socks5://user:pass@host:port` or `http://user:pass@host:port`) |
| `PROXY_TYPE` | ❌ | `proxyTypeMtproto`, `proxyTypeHttp`, or `proxyTypeSocks5` |
| `PROXY_SERVER` | ❌ | Proxy hostname |
| `PROXY_PORT` | ❌ | Proxy port (`1-65535`) |
| `PROXY_SECRET` | ❌ | MTProto proxy secret (required for `proxyTypeMtproto`) |
| `PROXY_USERNAME` | ❌ | Proxy username (optional for HTTP/SOCKS5) |
| `PROXY_PASSWORD` | ❌ | Proxy password (optional for HTTP/SOCKS5) |

\* Set interactively via menu option 1 after connecting.

---

### 🗂️ Project Structure
```text
TeleCopy/
├── main.py                  # CLI entrypoint, rotating log setup, compatibility exports
├── telecopy/
│   ├── __init__.py          # Package exports
│   ├── config.py            # Constants, env validation, proxy & secret helpers
│   ├── copier.py            # TeleCopy workflows (connect, chat picker, copy, live monitor)
│   ├── exceptions.py        # Domain error types for rate limits & fatal/item failures
│   ├── rate_limiter.py      # Shared cooldowns, FloodWait handling, adaptive pacing & retries
│   ├── storage.py           # SQLite WAL copy-record store, legacy migration & atomic JSON
│   └── ui.py                # Terminal banner, status dashboard & formatting helpers
├── tests/
│   └── test_telecopy.py     # Unit & contract test suite
├── pyproject.toml           # pytest, ruff, and mypy configuration
├── requirements.txt
└── .env.example
```

---

### 🧪 Running Tests
```bash
pip install pytest
pytest -v
```

---
### 🚧 Platform Notes
`python-telegram >= 2.0.0` bundles `libtdjson` wheels for **Linux** (`x86_64`, `aarch64`) and **macOS** (`arm64`, `x86_64`), and does not bundle a native Windows `libtdjson` binary.

### 🛠️ Windows Workaround
Use **WSL** (Windows Subsystem for Linux) to run TeleCopy on Windows, or point `PYTHON_TELEGRAM_TDLIB_PATH` to a custom-built `tdjson.dll`.

Once WSL is set up, follow the setup steps above inside the WSL terminal.

### ⛔ OpenSSL Error
```
ImportError: libssl.so.1.1: cannot open shared object file: No such file or directory
```

If you encounter this error, run:
```bash
wget http://nz2.archive.ubuntu.com/ubuntu/pool/main/o/openssl/libssl1.1_1.1.1f-1ubuntu2_amd64.deb
sudo dpkg -i libssl1.1_1.1.1f-1ubuntu2_amd64.deb
```
---

### 📦 Dependencies
`python-telegram>=2.0.0`, `python-dotenv`, `tqdm`, `setuptools`

### 🤝 Contributions
Contributions, issues and feature requests are welcome!
Feel free to submit a PR or open an issue.

# Enjoy using TeleCopy! 🚀
