# Channel Reporter

Module Python độc lập tự động thu thập số liệu YouTube & TikTok Studio CSV, lưu snapshot hằng ngày vào SQLite để so sánh tăng trưởng **24h & 7d**, phân tích bằng **Gemini API** (< 3500 ký tự) và gửi báo cáo **Telegram lúc 20:00 hằng ngày** cho 3 kênh:

- **Trạm Ăn** (`tram_an`) — Food Review
- **Mê Phim** (`me_phim`) — AI Short Films
- **Chiến Thần Beta** (`chien_than_beta`) — Gaming / FPS - Delta Force

## 1. Cấu trúc thư mục

```text
channel_reporter/
├── config/
│   └── channels.json              # Danh sách 3 kênh, alias, đường dẫn token & CSV
├── inbox_stats/
│   └── tiktok/                    # Thả file CSV xuất tay từ TikTok Studio vào đây
├── tokens/                        # Chứa token_<slug>.json sau khi chạy auth_youtube.py
├── data/
│   └── history.db                 # SQLite tự tạo khi chạy lần đầu
├── src/
│   ├── config.py                  # Đọc .env và config/channels.json
│   ├── storage.py                 # SQLite snapshot + so sánh 24h & 7d
│   ├── yt_fetcher.py              # YouTube Data API v3 + Analytics API v2 (auto refresh)
│   ├── tiktok_csv_parser.py       # Đọc CSV mới nhất, chuẩn hóa cột EN/VI
│   ├── gemini_analyzer.py         # Gọi Gemini API tóm tắt < 3500 ký tự
│   └── telegram_sender.py         # Gửi HTML/Markdown an toàn, tự chia chunk
├── scripts/
│   ├── run_daily.sh               # Wrapper chạy cron cho Linux/WSL/VPS
│   ├── crontab.example            # Mẫu crontab 20:00 hằng ngày
│   ├── run_daily.ps1              # Wrapper chạy cho Windows
│   └── register_windows_task.ps1  # Script đăng ký Windows Task Scheduler 20:00
├── auth_youtube.py                # CLI OAuth login 1 lần cho từng kênh
├── main.py                        # Pipeline chính (--dry-run, --test-tg, --no-ai)
├── .env.example
├── requirements.txt
└── README.md
```

## 2. Cài đặt nhanh

```powershell
cd channel_reporter
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Sau đó mở `.env` và điền các biến bí mật (không bao giờ commit `.env`):
- `GEMINI_API_KEY`
- `TG_BOT_TOKEN`
- `TG_CHAT_ID`

## 3. Xác thực YouTube OAuth (1 lần cho mỗi kênh)

1. Vào Google Cloud Console, bật **YouTube Data API v3** và **YouTube Analytics API**.
2. Tạo **OAuth 2.0 Client ID** loại **Desktop App**, tải file JSON và lưu thành `config/client_secret.json`.
3. Chạy OAuth cho từng kênh (nếu kênh chưa có token, pipeline sẽ tự bỏ qua nhẹ nhàng không crash):

```powershell
python auth_youtube.py --channel tram_an
python auth_youtube.py --channel me_phim
python auth_youtube.py --channel chien_than_beta
# Hoặc chạy cả 3 lần lượt:
python auth_youtube.py --all
```

Token sẽ tự lưu vào `tokens/token_<slug>.json` và tự động refresh khi hết hạn.

## 4. Nhập file CSV TikTok Studio

Xuất file `.csv` từ TikTok Studio (tiếng Anh hoặc tiếng Việt đều được hỗ trợ) rồi đặt vào 1 trong 2 vị trí:
- Thư mục riêng từng kênh: `inbox_stats/tiktok/tram_an/`, `inbox_stats/tiktok/me_phim/`, `inbox_stats/tiktok/chien_than_beta/`
- Hoặc thả trực tiếp vào `inbox_stats/tiktok/` với tên file có chứa slug/alias của kênh (vd: `tram_an_2026-12-26.csv`).

Parser sẽ tự lấy file `.csv` mới nhất và chuẩn hóa các cột `views`, `likes`, `comments`, `shares`, `retention` (nếu có).

## 5. Lệnh chạy & kiểm tra nhanh

```powershell
# 1. Test kết nối Telegram Bot
python main.py --test-tg

# 2. Chạy thử toàn bộ pipeline (in báo cáo ra terminal, KHÔNG gửi Telegram)
python main.py --dry-run

# 3. Chạy thử không cần GEMINI_API_KEY (dùng bộ định dạng local)
python main.py --dry-run --no-ai

# 4. Chạy thật (lưu SQLite + phân tích Gemini + gửi Telegram)
python main.py
```

## 6. Lập lịch chạy tự động lúc 20:00 hằng ngày

### Windows (PowerShell + Task Scheduler)
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\register_windows_task.ps1
```

### Linux / WSL / VPS (Cron)
```bash
chmod +x scripts/run_daily.sh
crontab -e
```
Thêm 2 dòng (xem mẫu trong `scripts/crontab.example`):
```cron
CRON_TZ=Asia/Ho_Chi_Minh
0 20 * * * /bin/bash /path/to/channel_reporter/scripts/run_daily.sh
```
