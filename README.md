# Freepik Veo Bot & Tryon Bot

Repo ini sekarang berisi **dua bot Telegram** independen:

1. **Freepik Veo 3.1 Fast Bot** (`freepik_veo_bot`) — foto + prompt →
   video 1080p ber-audio.
2. **Mannequin Tryon & Hanger Bot** (`freepik_tryon_bot`) — outfit
   replacement pada gambar referensi (mannequin atau gantungan baju)
   dengan sistem token. Lihat detail di
   [HANDOFF.md](HANDOFF.md) dan tutorial untuk user akhir di
   `docs/tutorial_tryon_bot.pdf` (di-build via
   `python scripts/build_tutorial_pdf.py`).

Jalankan masing-masing dengan `python -m freepik_veo_bot` atau
`python -m freepik_tryon_bot`. Konfigurasi via `.env` — lihat
`.env.example`. Variabel kunci untuk tryon bot:
`TELEGRAM_BOT_TOKEN`, `FREEPIK_API_KEYS` (comma-separated untuk
rotasi), `ADMIN_USER_IDS`, `DB_PATH`.

---

# Freepik Veo 3.1 Fast Bot

Bot Telegram yang mengubah **satu foto + text prompt** menjadi video
**1080p dengan audio** menggunakan model
[Google Veo 3.1 Fast](https://docs.freepik.com/api-reference/image-to-video/veo-3-1/overview)
lewat Freepik API.

- **Input**: foto (JPG/PNG/WEBP, ≤20 MB) dengan caption berisi prompt.
- **Output**: video MP4 1080p, 4/6/8 detik, aspect ratio 16:9 atau 9:16,
  **dengan audio built-in dari Veo 3.1**.
- **Per-user API key** — user dapat menyimpan API key Freepik mereka sendiri
  lewat `/setkey`. Kalau ada `FREEPIK_API_KEY` di env, itu jadi fallback
  bersama.
- **Whitelist** — hanya user yang didaftarkan admin yang bisa pakai.
  User pertama yang `/start` otomatis jadi admin (mode bootstrap).

## Perintah

| Perintah                | Akses         | Fungsi                                          |
|------------------------|---------------|-------------------------------------------------|
| `/start`               | semua         | Welcome. User pertama jadi admin otomatis.     |
| `/help`                | user          | Tips prompt + batasan.                         |
| `/myid`                | semua         | Lihat user_id Telegram Anda.                   |
| `/status`              | user          | Cek role & status API key.                     |
| `/setkey <api_key>`    | user          | Simpan API key Freepik (pesan dihapus).        |
| `/clearkey`            | user          | Hapus API key milik sendiri.                   |
| `/adduser <user_id>`   | admin         | Daftarkan user baru.                           |
| `/removeuser <user_id>`| admin         | Hapus user.                                    |
| `/listusers`           | admin         | Daftar semua user + status key.                |

## Cara pakai (end user)

1. Admin jalankan `/adduser <user_id>` untuk Anda (Anda kasih ID pakai `/myid`).
2. Jalankan `/start`, lalu `/setkey FPSX...` kalau pakai key sendiri.
3. Tap **🎬 Generate Video**.
4. Kirim foto, tulis prompt di caption foto.
5. Pilih durasi (4/6/8 detik) + aspect ratio (16:9 / 9:16).
6. Tunggu ±2–3 menit — bot kirim video MP4 1080p dengan audio.

## Setup lokal

Prasyarat:

- Python 3.11+
- Token bot Telegram dari [@BotFather](https://t.me/BotFather)
- API key Freepik dari [freepik.com/api](https://www.freepik.com/api)

```bash
git clone https://github.com/bunskiipai-netizen/freepik-veo-bot.git
cd freepik-veo-bot
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# isi TELEGRAM_BOT_TOKEN (dan optionally FREEPIK_API_KEY)

python -m freepik_veo_bot
```

### Variabel environment

| Nama                  | Wajib | Default              | Keterangan                                              |
|-----------------------|-------|----------------------|---------------------------------------------------------|
| `TELEGRAM_BOT_TOKEN`  | ya    | —                    | Token dari BotFather.                                   |
| `ADMIN_USER_IDS`      | tidak | (kosong)             | Daftar user_id admin, dipisah koma. Kosong = bootstrap. |
| `FREEPIK_API_KEY`     | tidak | (kosong)             | Fallback key bersama kalau user belum `/setkey`.        |
| `DB_PATH`             | tidak | `data/bot.sqlite3`   | Path file SQLite.                                       |
| `LOG_LEVEL`           | tidak | `INFO`               | `DEBUG` / `INFO` / `WARNING` / `ERROR`.                 |
| `POLL_INTERVAL`       | tidak | `5`                  | Detik antar polling status Freepik.                     |
| `POLL_TIMEOUT`        | tidak | `600`                | Detik maks menunggu video selesai.                      |

## Deploy

### Docker (VPS)

```bash
docker build -t freepik-veo-bot .
docker run -d --restart=always \
    -e TELEGRAM_BOT_TOKEN=xxxxxxxx \
    -v "$PWD/data:/app/data" \
    --name freepik-veo-bot \
    freepik-veo-bot
```

### Fly.io

```bash
fly launch --no-deploy
fly volumes create veo_data --size 1 --region sin
fly secrets set TELEGRAM_BOT_TOKEN=xxxxxxxx
fly deploy
fly logs
```

### Railway

1. Buat project baru → *Deploy from GitHub repo*.
2. Tambahkan variabel `TELEGRAM_BOT_TOKEN` di tab *Variables*.
3. Tambahkan *Persistent Volume* dan mount ke `/app/data`.
4. `railway.json` sudah mengarahkan Railway untuk build via Dockerfile dan
   menjalankan `python -m freepik_veo_bot`.

## Struktur project

```
freepik_veo_bot/
├── __init__.py
├── __main__.py     # entrypoint: python -m freepik_veo_bot
├── bot.py          # Telegram handler + conversation flow
├── config.py       # loader env vars
├── freepik.py      # async client Veo 3.1 Fast
└── storage.py      # SQLite: users + per-user API keys
tests/
├── test_freepik.py
└── test_storage.py
Dockerfile
fly.toml
railway.json
```

## Catatan API

Bot memanggil `POST https://api.freepik.com/v1/ai/image-to-video/veo-3-1-fast`
dengan body:

```json
{
  "image": "<public URL from Telegram>",
  "prompt": "<caption dari foto>",
  "duration": 8,
  "resolution": "1080p",
  "aspect_ratio": "16:9",
  "generate_audio": true
}
```

Lalu polling `GET .../veo-3-1-fast/{task_id}` sampai status `COMPLETED`
(atau `FAILED`/timeout), dan mengunduh URL video pertama yang
dikembalikan untuk dikirim ke Telegram. Detail schema:
https://docs.freepik.com/api-reference/image-to-video/post-veo-3-1-fast

## Lisensi

MIT
